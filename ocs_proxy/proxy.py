"""只监听回环地址。每次请求固定使用开始时的配置快照。"""
import contextlib
import hashlib
import hmac
import http.client
import json
import re
import select
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from urllib.parse import parse_qs, unquote, urlsplit

from . import HTTP_PRODUCT
from .bridge import convert_request, convert_response, reply_text
from .images import prepare_images
from .model_params import apply_model_params
from .question_images import prepare_ocs_images
from .questions import format_reply, make_request, validate_answer
from .report import QuestionTrace
from .settings import PATHS, Provider, Settings, genai_path
from .transport import (Activity, InProgress, QuestionMetrics, RETRY_STATUS, connect_before, retry_delay,
                        transient)
from .usage import UsageCapture


MAX_REQUEST = 40 * 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
GEMINI = re.compile(r"/(?:v1beta|v1|v1alpha)/models/([^/]+):(generateContent|streamGenerateContent)")


class ProxyError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def route(path):
    path = path.rstrip("/")
    for name, suffix in PATHS.items():
        if path == "/v1/" + suffix:
            return name, "", False
    match = GEMINI.fullmatch(path)
    if match:
        return "genai", unquote(match[1]), match[2] == "streamGenerateContent"
    raise ProxyError(404, "接口地址不匹配，请复制本地接口地址。")


def local_url(port, protocol="chat", model=""):
    suffix = ("v1beta/" + genai_path(model or "MODEL")) if protocol == "genai" else "v1/" + PATHS[protocol]
    return f"http://127.0.0.1:{port}/{suffix}"


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _expire(sock):
    # 套接字超时限制相邻两次读写，无法终止持续滴流的响应。
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _error_usage(resp, usage, sock, deadline):
    # 只从有明确长度的小型 JSON 错误中提取计费。不记录正文，避免慢响应耗尽重试时间。
    if (usage is None or resp.length is None or not 0 < resp.length <= 65536
            or "json" not in resp.getheader("Content-Type", "").lower()):
        return
    with contextlib.suppress(ProxyError, OSError, http.client.HTTPException):
        read_json(resp, usage, sock=sock, deadline=min(time.monotonic() + 0.2, deadline))


@contextlib.contextmanager
def upstream(provider, model, payload, stream, timeout, *, trace=None, deadline=None,
             on_usage=None, source="API", config=None):
    url, headers = provider.request_info(model, stream)
    parts = urlsplit(url)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=timeout)
    path = parts.path + (("?" + parts.query) if parts.query else "")
    usage = None
    timer = None
    try:
        body = payload if isinstance(payload, bytes) else encode(payload)
        if trace is not None and not trace.digest:
            trace.digest = hashlib.sha256(body).hexdigest()
        # 只在实际尝试连接时计一次。OCS 重试各自创建记录，不依赖题目报告。
        if on_usage is not None:
            with contextlib.suppress(Exception):
                usage = UsageCapture(provider.protocol)
        if deadline is not None:
            # 单独限制建连和 TLS 握手时间，为后续重连留出余量。
            conn.timeout = min(timeout, 10)
            connect_before(conn, deadline)
            conn.sock.settimeout(_remaining(deadline))
            timer = threading.Timer(_remaining(deadline), _expire, args=(conn.sock,))
            timer.daemon = True
            timer.start()
        conn.request("POST", path, body=body, headers=headers)
        if deadline is not None:
            conn.sock.settimeout(_remaining(deadline))
        # HTTP/1.0 收到响应头后连接可能已交由响应对象单独持有。
        sock = conn.sock
        with conn.getresponse() as resp:
            if usage is not None:
                usage.status = resp.status
            if trace is not None:
                trace.upstream_status = resp.status
            if 300 <= resp.status < 400:
                raise ProxyError(502, "上游返回重定向，请填最终接口地址。")
            if resp.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ProxyError(502, "上游未按请求返回未压缩的内容。")
            if deadline is not None and resp.status >= 400:
                _error_usage(resp, usage, sock, deadline)
            yield resp, usage, sock
    except TimeoutError:
        if usage is not None and usage.status is None:
            usage.status = 504
        raise
    finally:
        if timer:
            timer.cancel()
        conn.close()
        if usage is not None:
            if deadline is not None and usage.status is None and time.monotonic() >= deadline:
                usage.status = 504
            # 统计失败不参与重试，不改变网络错误或代理已发出的响应。
            with contextlib.suppress(Exception):
                on_usage(usage.finish(config or Settings([provider]), model, source))


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    return remaining


def read_json(resp, usage=None, *, sock=None, deadline=None):
    if deadline is None:
        raw = resp.read(MAX_RESPONSE + 1)
    else:
        raw = bytearray()
        while not resp.isclosed() and resp.length != 0 and len(raw) <= MAX_RESPONSE:
            sock.settimeout(_remaining(deadline))
            chunk = resp.read1(min(65536, MAX_RESPONSE + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        _remaining(deadline)
    if len(raw) > MAX_RESPONSE:
        raise ProxyError(502, "上游响应过大。")
    if resp.length:
        raise http.client.IncompleteRead(raw, resp.length)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        if usage is not None:
            with contextlib.suppress(Exception):
                usage.observe(data)
        return data
    except (ValueError, RecursionError):
        raise ProxyError(502, "上游未返回 JSON 对象，请确认 API 地址和协议。") from None


def check_provider(p: Provider, timeout, *, on_usage=None, token=""):
    """由用户主动发起一次非流式小请求，验证实际接口及响应结构。"""
    p.validate()
    if not p.model:
        raise ValueError("测试前请先填写模型名。")
    data = {"messages": [{"role": "user", "content": "Reply only with OK."}]}
    if p.protocol == "chat":
        data["model"] = p.model
    else:
        data = convert_request(data, "chat", p.protocol, p.model)
    if p.protocol == "anthropic" and "budget_tokens" in p.model_params.get("anthropic", {}):
        # 手动思考的预算可能以题库 JSON 里的较大输出上限为前提。
        limit = p.ocs_bodies.get("anthropic", {}).get("max_tokens")
        if type(limit) is int:
            data["max_tokens"] = limit
    apply_model_params(p, data)
    with upstream(p, p.model, data, False, timeout, on_usage=on_usage, source="测试",
                  config=Settings([p], token=token)) as (resp, usage, _):
        if not 200 <= resp.status < 300:
            raise ProxyError(resp.status, status_tip(resp.status))
        reply = read_json(resp, usage)
        convert_response(reply, "responses" if p.protocol == "chat" else "chat", p.protocol, p.model)


def status_tip(status):
    return {400: "请检查模型和请求参数", 401: "请检查密钥和认证方式", 403: "请检查访问权限",
            404: "请检查上游地址、协议和模型", 429: "请求受限，请检查额度或频率"}.get(status, "上游请求失败")


def network_tip(error):
    if isinstance(error, TimeoutError):
        return 504, "上游请求超时"
    if isinstance(error, ssl.SSLCertVerificationError):
        return 502, "TLS 证书验证失败，请检查证书和域名"
    if isinstance(error, ssl.SSLError):
        return 502, "TLS 连接中断" if transient(error) else "TLS 连接失败，请检查服务商的协议与地址"
    if isinstance(error, socket.gaierror):
        return 502, "无法解析上游域名"
    return 502, "无法连接上游或连接已中断，请检查地址和网络"


class Handler(BaseHTTPRequestHandler):
    server_version = HTTP_PRODUCT
    sys_version = ""
    timeout = 20

    def log_message(self, *args):
        pass  # 禁用原始 URL、查询参数和请求行日志

    def _reply(self, code, data=None, *, cors=False):
        body = encode(data) if data is not None else b""
        self.started = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if cors:
            self._cors()
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _cors(self):
        if self.headers.get("Origin") and self.config.token:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Authorization, X-API-Key, X-Goog-Api-Key, Anthropic-Version, X-OCS-Proxy")

    def _check_host(self):
        port = self.server.server_port
        if self.headers.get("Host", "").lower() not in (
                f"127.0.0.1:{port}", f"localhost:{port}", "localhost", "127.0.0.1"):
            raise ProxyError(403, "只允许本机访问。")

    def _probe(self):
        try:
            self.config = self.server.config
            self._check_host()
            path = urlsplit(self.path).path
            if path == "/health":
                self._reply(200, {"ok": True})
                return
            route(path)
            self._reply(204, cors=True)
        except (ProxyError, ValueError):
            self._reply(404)

    do_HEAD = do_GET = do_OPTIONS = _probe

    def _read(self):
        if self.headers.get_content_type() != "application/json":
            raise ProxyError(415, "需要 Content-Type: application/json。")
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            raise ProxyError(411, "需要明确的 JSON 请求长度。")
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= MAX_REQUEST:
                raise ProxyError(413, "请求体为空或超过 40 MiB。")
            raw = self.rfile.read(size)
            self.body_read = True
            if len(raw) != size:
                raise ProxyError(400, "请求体传输不完整。")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            if self.config.merge_ocs:
                self.input_digest = hashlib.sha256(raw).digest()
            return data
        except (ValueError, RecursionError):
            raise ProxyError(400, "请求体必须是有效的 JSON 对象。") from None

    def _discard_unread_body(self):
        # Windows 在仍有入站数据时关闭套接字可能重置连接，导致客户端收不到错误。
        # 错误响应已发出。只限时丢弃长度明确的剩余字节，不解码或转发。
        if self.body_read or self.headers.get("Transfer-Encoding"):
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            return
        remaining = min(int(lengths[0]), MAX_REQUEST)
        deadline = time.monotonic() + 0.2
        while remaining:
            self.connection.settimeout(_remaining(deadline))
            chunk = self.rfile.read1(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    def _authorize(self, query):
        if not self.config.token:
            return
        bearer = self.headers.get("Authorization", "")
        candidates = [self.headers.get("x-api-key", ""), self.headers.get("x-goog-api-key", ""),
                      parse_qs(query).get("key", [""])[0]]
        if bearer.lower().startswith("bearer "):
            candidates.append(bearer[7:])
        if not any(hmac.compare_digest(self.config.token.encode(), s.encode()) for s in candidates):
            raise ProxyError(401, "本地令牌缺失或错误。请检查 OCS 中的认证配置。")

    def _record_attempt(self, row):
        if self.trace is not None:
            self.metrics.attempts.append((row, self.trace.upstream_status))
        if self.server.on_usage:
            self.server.on_usage(row)

    def _ocs_reply(self, provider, model, data):
        body = encode(data)
        deadline = self.request_start + self.config.timeout
        if not self.config.merge_ocs:
            return self._attempts(provider, model, body, deadline)
        # 配置快照由每个请求持有。启用项或设置变化后，即使站点、模型同名也不会共用。
        digest = hashlib.sha256(body)
        key = (id(self.config), self.source, self.input_digest, digest.digest())
        if self.trace is not None:
            self.trace.digest = digest.hexdigest()
        group = self.server.in_progress
        flight = group.join(key, self.ocs_id, self._client_gone)
        if flight.owner != self.ocs_id:
            self.metrics.shared_from = flight.owner
            self.ocs_info += f" · 合并到请求 {flight.owner}"
            start = time.monotonic()
            try:
                while not flight.done.wait(min(0.2, _remaining(deadline))):
                    if self._client_gone():
                        raise ProxyError(502, "等待合并请求时客户端已断开。")
            except TimeoutError:
                raise ProxyError(504, "等待合并请求超时。") from None
            finally:
                flight.leave(self.ocs_id)
                self.metrics.shared_wait = time.monotonic() - start
            if self.trace is not None:
                self.trace.upstream_status = flight.upstream_status
                self.trace.retries = flight.retries
            self.retry_count = flight.retry_count
            if flight.error:
                raise ProxyError(*flight.error)
            return flight.result
        try:
            flight.result = self._attempts(provider, model, body, deadline, flight)
            return flight.result
        except ProxyError as e:
            flight.error = (e.status, str(e))
            raise
        except (OSError, http.client.HTTPException) as e:
            flight.error = network_tip(e)
            raise
        finally:
            if flight.result is None and flight.error is None:
                flight.error = (500, "合并请求处理失败。")
            if self.trace is not None:
                flight.upstream_status = self.trace.upstream_status
                flight.retries = self.trace.retries
            flight.retry_count = self.retry_count
            group.finish(key)

    def _attempts(self, provider, model, body, deadline, flight=None):
        """只重试上游传输，题图处理、答案解析和向 OCS 写入各执行一次。"""
        limit = self.config.ocs_retries
        for attempt in range(limit + 1):
            if self.trace is not None:
                self.trace.upstream_status = None
            retry_after = None
            try:
                with upstream(provider, model, body, False, _remaining(deadline),
                              trace=self.trace, deadline=deadline, config=self.config,
                              on_usage=self._record_attempt, source="OCS") as (resp, usage, sock):
                    if 200 <= resp.status < 300:
                        result = read_json(resp, usage, sock=sock, deadline=deadline)
                        if result.get("error"):
                            raise ProxyError(502, "上游返回错误，请检查模型、服务商配置与额度。")
                        return resp.status, result
                    failure = ProxyError(resp.status, status_tip(resp.status))
                    if resp.status not in RETRY_STATUS:
                        raise failure
                    reason = f"上游 HTTP {resp.status}"
                    retry_after = resp.getheader("Retry-After")
            except (OSError, http.client.HTTPException, ProxyError) as exc:
                if time.monotonic() >= deadline:
                    raise ProxyError(504, "本题上游请求超时") from None
                if isinstance(exc, ProxyError):
                    raise
                if not transient(exc):
                    raise
                failure = ProxyError(*network_tip(exc))
                reason = str(failure)
            if attempt >= limit:
                raise failure
            delay = retry_delay(attempt + 1, retry_after)
            if time.monotonic() + delay + 0.5 >= deadline:
                raise ProxyError(failure.status, f"{reason}，剩余超时时间不足以重试")
            note = f"{reason}，{delay:.1f} 秒后第 {attempt + 1}/{limit} 次重试"
            self.server.report(f"OCS 请求 {self.ocs_id} · {note}")
            start = time.monotonic()
            stopped = self.server.stopping.wait(delay)
            self.metrics.backoff += time.monotonic() - start
            if stopped or (self._client_gone() and not (flight and flight.has_waiters())):
                raise ProxyError(failure.status, f"{reason}，代理已停止或客户端已断开")
            if self.trace is not None:
                self.trace.retries = (self.trace.retries + "\n" + note).strip()
            self.retry_count = attempt + 1

    def _client_gone(self):
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def _forward(self):
        self._check_host()
        uri = urlsplit(self.path)
        source, route_model, streaming = route(uri.path)
        self.source = source
        self._authorize(uri.query)
        p = self.config.current
        cross = source != p.protocol
        data = self._read()
        ocs = (data.get("model") == "ocs-local" or "ocs_context" in data
               or self.headers.get("X-OCS-Proxy") == "1")
        if ocs:
            self.ocs_id = next(self.server.ocs_ids)
            self.ocs_info = f"OCS 请求 {self.ocs_id}"
            self.metrics = QuestionMetrics(self.ocs_id)
        if ocs and self.server.on_question:
            self.trace = QuestionTrace(self.request_time, data.get("ocs_context", {}))
        if cross and not ocs and source not in ("chat", "responses"):
            raise ProxyError(400, "此原生入口需要选用相同协议的服务商。")
        streaming = streaming or data.get("stream") is True
        if ocs and streaming:
            raise ProxyError(400, "OCS 题库仅支持非流式请求。")
        if cross and streaming:
            raise ProxyError(400, "跨协议仅支持非流式图文请求，请设 stream=false。")
        model = p.model if ocs else p.model or route_model or data.get("model")
        if not isinstance(model, str) or not model.strip() or model == "ocs-local":
            raise ProxyError(400, "请在服务商设置中填写模型名，或在请求中指定模型。")
        if ocs:
            return self._forward_ocs(p, model, source, data)

        self.images = prepare_images(data, source, self.config.referer)
        return self._forward_api(p, model, source, data, cross, streaming)

    def _forward_ocs(self, p, model, source, data):
        started = time.monotonic()
        deadline = self.request_start + self.config.timeout
        try:
            batch = prepare_ocs_images(data, source, self.config.referer, deadline=deadline)
        except ValueError as e:
            raise ProxyError(400, str(e)) from None
        finally:
            self.metrics.download = time.monotonic() - started
        self.images = batch.converted, batch.skipped
        if self.trace is not None:
            self.trace.warnings = "\n".join(batch.issues)
        policy = self.config.missing_images
        if batch.skipped and (policy == "any" or (policy == "all" and not batch.available)):
            raise ProxyError(422, f"缺图保护已停止本题，{batch.skipped} 张图片未加载，未请求模型。")
        started = time.monotonic()
        try:
            payload, as_array, count, pictures = make_request(p, source, data)
        except ValueError as e:
            raise ProxyError(400, str(e)) from None
        finally:
            self.metrics.prepare = time.monotonic() - started
        if self.trace is not None:
            self.trace.payload = payload
        self.ocs_info += f" · 图文请求含 {pictures} 张图"
        status, raw = self._ocs_reply(p, model, payload)
        if self.trace is not None:
            self.trace.raw_reply = raw
        try:
            reply = format_reply(raw, source, p.protocol, as_array, count)
            if as_array:
                answers, _ = reply_text(reply, source)
                n = len(json.loads(answers))
                self.ocs_info += f" · 作答 {n} 项"
                if count and count != n:
                    context = data.get("ocs_context") or {}
                    hint = context.get("blank_count")
                    if (type(hint) is int and 1 <= hint <= 100 and hint == count
                            and context.get("type") in ("completion", "fill_blank")):
                        raise ValueError(f"答题框为 {count} 个，模型给出 {n} 项，已停止返回以免错位。")
                    note = f"题面估计 {count} 项，模型给出 {n} 项，请核对。"
                    self.ocs_info += f"（{note}）"
                    if self.trace is not None:
                        self.trace.warnings = (self.trace.warnings + "\n" + note).strip()
            else:
                validate_answer(data, source, reply_text(raw, p.protocol)[0])
        except ValueError as e:
            raise ProxyError(502, str(e)) from None
        self._reply(status, reply, cors=True)
        if self.trace is not None:
            self.trace.result = reply
        return status

    def _forward_api(self, p, model, source, data, cross, streaming):
        try:
            if cross:
                limit_missing = all(data.get(key) is None for key in (
                    "max_tokens", "max_output_tokens", "max_completion_tokens"))
                data = convert_request(data, source, p.protocol, model)
                if p.protocol == "anthropic" and limit_missing:
                    # 转换器自动补的 4096 不代表客户端指定了上限。
                    data["max_tokens"] = p.model_params.get("anthropic", {}).get("max_tokens", 4096)
            elif source != "genai":
                data["model"] = model
            apply_model_params(p, data, override=False)
        except ValueError as e:
            raise ProxyError(400, str(e)) from None

        with upstream(p, model, data, streaming, self.config.timeout, config=self.config,
                      on_usage=self.server.on_usage) as (resp, usage, _):
            if not 200 <= resp.status < 300:
                # 网关的错误体有时包含密钥、图片或原始请求。只回传状态和操作提示。
                raise ProxyError(resp.status, status_tip(resp.status))
            if streaming:
                return self._stream(resp, usage)
            reply = read_json(resp, usage)
            if reply.get("error"):
                raise ProxyError(502, "上游返回错误，请检查模型、服务商配置与额度。")
            if cross:
                try:
                    reply = convert_response(reply, source, p.protocol, model)
                except ValueError as e:
                    raise ProxyError(502, str(e)) from None
            self._reply(resp.status, reply, cors=True)
            return resp.status

    def _stream(self, resp, usage):
        self.started = True
        self.send_response(resp.status)
        self._cors()
        event = "text/event-stream" in resp.getheader("Content-Type", "").lower()
        self.send_header("Content-Type", "text/event-stream" if event else "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        while chunk := resp.read1(65536):
            self.wfile.write(chunk)
            if usage is not None:
                with contextlib.suppress(Exception):
                    usage.feed(chunk, event)
        return resp.status

    def do_POST(self):
        self.config = self.server.config
        self.body_read = False
        self.trace = None
        self.request_time = time.strftime("%Y-%m-%d %H:%M:%S")
        self.ocs_info = ""
        self.started, self.source, self.images = False, "HTTP", (0, 0)
        self.request_start, detail = time.monotonic(), ""
        self.retry_count = 0
        try:
            status = self._forward()
        except ProxyError as e:
            status, detail = e.status, str(e)
        except (OSError, http.client.HTTPException) as e:
            status, detail = network_tip(e)
        except (TypeError, ValueError, RecursionError, OverflowError):
            status, detail = 400, "请求内容或接口地址无效。"
        except Exception:
            status, detail = 500, "代理处理异常，请检查请求格式。"
        if self.retry_count:
            self.ocs_info += f" · 重试 {self.retry_count} 次"
            if detail:
                detail += f"（已重试 {self.retry_count} 次）"
        if detail and not self.started:
            with contextlib.suppress(OSError):
                failure = {"error": {"message": detail, "code": status}}
                self._reply(status, failure, cors=True)
                self._discard_unread_body()
                if self.trace is not None:
                    self.trace.result = failure
        elapsed = time.monotonic() - self.request_start
        if self.trace is not None:
            try:
                self.trace.diagnostics = self.metrics.describe(not detail and 200 <= status < 300,
                                                               self.server.estimate)
                report = self.trace.finish(self.config, self.source, status, elapsed, detail, self.images[1])
                self.server.on_question(report)
            except Exception:
                # 日志处理不改变已发送的答案，也不打印含私人内容的异常。
                self.server.report("未能生成本题报告，请查看本次请求的运行日志。")
            finally:
                self.trace = None
        self.server.report(f"{status}   {self.source} → {self.config.current.name}    "
                           f"{elapsed:.2f} s    {self.ocs_info}  转换 {self.images[0]} · 跳过 {self.images[1]}  {detail}")


class Server(ThreadingHTTPServer):
    allow_reuse_address = False
    request_queue_size = 16

    def __init__(self, config: Settings, report, on_question=None, on_usage=None, *, activity=None, estimate=None):
        self.config, self.report, self.on_question = config, report, on_question
        self.on_usage = on_usage
        self.estimate = estimate
        self.activity = activity or Activity()
        self.in_progress = InProgress()
        self.slots = threading.BoundedSemaphore(8)
        self.ocs_ids = count(1)
        self.stopping = threading.Event()
        super().__init__(("127.0.0.1", config.port), Handler)

    def process_request(self, request, client_address):
        acquired = self.slots.acquire(blocking=False)
        if not acquired or not self.activity.enter():
            if acquired:
                self.slots.release()
            # Windows 上若在请求头抵达前直接关闭，客户端可能只能看到连接重置。
            # 先等首批字节，再发 503 并短暂排空。拒绝路径不解码、转发或记录请求。
            with contextlib.suppress(OSError):
                deadline = time.monotonic() + 0.05
                request.settimeout(0.05)
                request.recv(65536)
                request.sendall(b"HTTP/1.0 503 Busy\r\nContent-Length: 0\r\n\r\n")
                request.shutdown(socket.SHUT_WR)
                while True:
                    request.settimeout(_remaining(deadline))
                    if not request.recv(65536):
                        break
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.activity.leave()
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()
            self.activity.leave()

    def handle_error(self, request, client_address):
        self.report("本地请求异常或客户端中途断开。")


class Proxy:
    server = None

    def __init__(self, report=print, on_question=None, on_usage=None, *, estimate=None):
        self.report = report
        self.on_question = on_question
        self.on_usage = on_usage
        self.estimate = estimate
        self.activity = Activity()

    def apply(self, config: Settings):
        config.validate()
        if not config.providers:
            raise ValueError("请先添加服务商。")
        if self.server and self.server.server_port == config.port:
            self.server.config = config
            return
        new = Server(config, self.report, self.on_question, self.on_usage,
                     activity=self.activity, estimate=self.estimate)
        threading.Thread(target=new.serve_forever, args=(0.1,), daemon=True).start()
        self.stop()
        self.server = new

    def stop(self):
        if self.server:
            self.server.stopping.set()
            self.server.shutdown()
            self.server.server_close()
            self.server = None
