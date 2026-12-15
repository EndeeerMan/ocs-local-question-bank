"""OCS 的连接时限、重试策略、并发合并和单题计量。"""
import errno
import http.client
import math
import random
import socket
import ssl
import threading
import time
from concurrent.futures import Future, InvalidStateError
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from threading import Event, Lock


_SLOTS = threading.BoundedSemaphore(8)


def _close(conn):
    # 调用方也会在 finally 关闭。迟到时可能已经关过一次，或刚建立了新套接字。
    with suppress(Exception):
        conn.close()


def connect_before(conn, deadline):
    """成功后由调用线程接管连接。后台只建连，不接收请求头或正文。"""
    now = time.monotonic()
    end = min(deadline, now + conn.timeout)
    slots = _SLOTS
    if end <= now or not slots.acquire(timeout=end - now):
        raise TimeoutError
    result = Future()

    def connect():
        try:
            error = None
            try:
                remaining = end - time.monotonic()
                if remaining <= 0 or result.cancelled():
                    raise TimeoutError
                conn.timeout = remaining
                conn.connect()
            except BaseException as exc:
                error = exc
            try:
                # 只有调用线程可以取消交接。异常作为结果传递，以区分连接本身的
                # TimeoutError 与等待超时，并原样保留 DNS、证书等异常类型。
                result.set_result(error)
            except InvalidStateError:
                _close(conn)
        finally:
            # 阻塞在系统解析器的旧任务仍占并发名额，直到实际退出。
            slots.release()

    try:
        threading.Thread(target=connect, name="OCS-connect", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    try:
        error = result.result(timeout=max(0, end - time.monotonic()))
    except TimeoutError:
        if not result.cancel():
            _close(conn)  # 恰好在超时和取消之间完成了交接。
        raise
    if time.monotonic() >= end:
        _close(conn)
        raise TimeoutError
    if error is not None:
        raise error


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _expire(sock, expired):
    # 套接字超时只限制相邻两次读写，无法终止持续滴流的响应头或正文。
    expired.set()
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


@contextmanager
def response_before(conn, method, path, headers, deadline, body=None):
    """非流式请求共用建连、收发时限。流式请求只使用原有的读写超时。"""
    timer = None
    expired = Event() if deadline is not None else None

    def overdue():
        return deadline is not None and (expired.is_set() or time.monotonic() >= deadline)

    try:
        if deadline is not None:
            connect_before(conn, deadline)
            conn.sock.settimeout(remaining(deadline))
            timer = threading.Timer(remaining(deadline), _expire, args=(conn.sock, expired))
            timer.daemon = True
            timer.start()
        conn.request(method, path, body=body, headers=headers)
        # 收到 Connection: close 后连接会由响应对象单独持有。
        sock = conn.sock
        if deadline is not None:
            sock.settimeout(remaining(deadline))
        with conn.getresponse() as resp:
            if overdue():
                raise TimeoutError
            yield resp, sock
    except (OSError, http.client.HTTPException):
        # 定时关闭可能表现为连接重置、远端断开或传输不完整。
        if overdue():
            raise TimeoutError from None
        raise
    finally:
        if timer:
            timer.cancel()
        conn.close()


def read_body(resp, sock, deadline, limit):
    """最多读取上限加一字节，由调用方给出相应的超限提示。"""
    raw = bytearray()
    while not resp.isclosed() and resp.length != 0 and len(raw) <= limit:
        sock.settimeout(remaining(deadline))
        chunk = resp.read1(min(65536, limit + 1 - len(raw)))
        if not chunk:
            break
        raw.extend(chunk)
    remaining(deadline)
    if len(raw) <= limit and resp.length:
        raise http.client.IncompleteRead(raw, resp.length)
    return raw


RETRY_STATUS = {408, 429, 500, 502, 503, 504, 529}


def transient(error):
    if isinstance(error, ssl.SSLCertVerificationError):
        return False
    if isinstance(error, ssl.SSLError):
        return (isinstance(error, (ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError))
                or getattr(error, "reason", None) in (
                    None, "UNEXPECTED_EOF_WHILE_READING", "TLSV1_ALERT_INTERNAL_ERROR"))
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_AGAIN
    return (isinstance(error, (ConnectionError, TimeoutError, http.client.IncompleteRead))
            or getattr(error, "errno", None) in (errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH,
                                                errno.ETIMEDOUT, 10050, 10051, 10060, 10065))


def _retry_after(value):
    if not value:
        return 0
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return int(value) if len(value) < 10 else float("inf")
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp() - time.time())
    except (TypeError, ValueError, OSError, OverflowError):
        return 0


def retry_delay(number, retry_after=None):
    # 并发题目错开重连，服务商指定的最短等待时间优先。
    backoff = min(0.5 * 2 ** (number - 1), 5) + random.uniform(0, 0.2)
    return max(backoff, _retry_after(retry_after))


class Activity:
    """退出时先暂停接收，再等已经接收的工作完成，包括写入报告的回调。"""

    def __init__(self):
        self._lock = Lock()
        self._count = 0
        self._paused = False

    def enter(self):
        with self._lock:
            if self._paused:
                return False
            self._count += 1
            return True

    def leave(self):
        with self._lock:
            self._count -= 1

    def pause(self):
        with self._lock:
            self._paused = True
            return self._count

    def resume(self):
        with self._lock:
            self._paused = False


@dataclass(repr=False)
class Flight:
    owner: int
    done: Event = field(default_factory=Event)
    waiting: dict = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)
    result: tuple | None = None
    error: tuple | None = None
    upstream_status: int | None = None
    retries: str = ""
    retry_count: int = 0

    def has_waiters(self):
        with self.lock:
            return any(not gone() for gone in self.waiting.values())

    def leave(self, number):
        with self.lock:
            self.waiting.pop(number, None)


class InProgress:
    def __init__(self):
        self._lock = Lock()
        self._entries = {}

    def join(self, key, number, gone):
        with self._lock:
            flight = self._entries.get(key)
            if flight is None:
                self._entries[key] = flight = Flight(number)
            else:
                with flight.lock:
                    flight.waiting[number] = gone
            return flight

    def finish(self, key):
        # 先移除，确保后续主动重答不会复用已完成的结果。
        with self._lock:
            self._entries.pop(key).done.set()


def _usd(value, estimated):
    if value is None:
        return "费用未知"
    amount = f"{value:.8f}".rstrip("0").rstrip(".") if value >= 1e-8 else f"{value:.5g}"
    return ("≈ " if estimated else "") + "$" + amount


@dataclass
class QuestionMetrics:
    number: int
    download: float = 0
    prepare: float = 0
    backoff: float = 0
    shared_from: int | None = None
    shared_wait: float = 0
    attempts: list = field(default_factory=list)

    def describe(self, delivered, estimate):
        outcome = "已向 OCS 返回答案" if delivered else "未向 OCS 返回答案"
        lines = [f"请求 {self.number} · {outcome}",
                 f"图片检查与下载 {self.download:.3f} 秒 · 图文组装 {self.prepare:.3f} 秒"]
        if self.shared_from is not None:
            lines.append(f"合并到请求 {self.shared_from} · 等待 {self.shared_wait:.3f} 秒"
                         " · 本次未另发请求，费用计入原请求")
            return "\n".join(lines)
        if not self.attempts:
            return "\n".join(lines + ["没有上游调用记录"])
        lines.append(f"上游共 {len(self.attempts)} 次 · 模型请求 {sum(r.elapsed for r, _ in self.attempts):.3f} 秒"
                     f" · 等待重试 {self.backoff:.3f} 秒")
        known, estimated = [], False
        for i, (row, status) in enumerate(self.attempts, 1):
            cost = row.cost_usd
            if cost is None and estimate:
                try:
                    value = estimate(row)
                    if value is not None and math.isfinite(value) and value >= 0:
                        cost = value
                except Exception:
                    pass  # 估价失败也保留各次尝试的耗时和状态。
            approx = cost is not None and row.cost_usd is None
            if cost is not None:
                known.append(cost)
                estimated |= approx
            label = f"HTTP {status}" if status is not None else f"未收到响应（{row.status}）"
            lines.append(f"第 {i} 次 · {label} · {row.elapsed:.3f} 秒 · {_usd(cost, approx)}")
        total = sum(known)
        missing = len(self.attempts) - len(known)
        if not known or not math.isfinite(total):
            lines.append("合计费用未知")
        else:
            prefix = "已知小计" if missing else "合计"
            suffix = f" · 另有 {missing} 次费用未知" if missing else ""
            lines.append(f"{prefix} {_usd(total, estimated)}{suffix}")
        return "\n".join(lines)
