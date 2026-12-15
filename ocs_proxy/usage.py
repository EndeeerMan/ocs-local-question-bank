"""每次上游尝试的用量采集、本地存储与分时汇总。"""
import json
import math
import sqlite3
import time
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, fields
from pathlib import Path
from threading import Lock
from urllib.parse import unquote

from .report import clean_message
from .tokens import token_totals, update_counts, usage_sources


@dataclass(frozen=True, slots=True)
class Usage:
    started: float
    provider: str
    model: str
    source: str
    status: int
    elapsed: float
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    protocol: str = ""
    cache_write_tokens: int | None = None
    cache_write_1h_tokens: int | None = None


_APP_ID = 0x4F435355  # OCSU
_VERSION = 1
_RETENTION = 30 * 86400
_INIT_LOCK = Lock()
_TABLE = """CREATE TABLE usage (
    started REAL NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, source TEXT NOT NULL,
    status INTEGER NOT NULL, elapsed REAL NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
    cached_tokens INTEGER, total_tokens INTEGER, cost_usd REAL,
    protocol TEXT NOT NULL, cache_write_tokens INTEGER, cache_write_1h_tokens INTEGER
) STRICT"""
_INDEX = "CREATE INDEX usage_started ON usage(started)"
_NAMES = tuple(f.name for f in fields(Usage))
_INSERT = f"INSERT INTO usage ({', '.join(_NAMES)}) VALUES ({', '.join('?' for _ in _NAMES)})"
_ERRORS = {
    "record": "用量统计未保存，请检查目录权限、剩余空间或统计库格式。",
    "snapshot": "无法读取用量统计，请检查目录和统计库。",
    "clear": "无法清空用量统计，请检查目录权限和统计库。",
}


def _validate(item):
    if type(item) is not Usage or not all(isinstance(v, str) for v in (
            item.provider, item.model, item.source, item.protocol)):
        raise ValueError
    for value in (item.started, item.elapsed, item.cost_usd if item.cost_usd is not None else 0):
        if not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
            raise ValueError
    if not isinstance(item.status, int):
        raise ValueError
    for count in (item.input_tokens, item.output_tokens, item.cached_tokens, item.total_tokens,
                  item.cache_write_tokens, item.cache_write_1h_tokens):
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError


def _open(path, create):
    # 只初始化本次独占创建的文件。已有空文件、其他应用的库和未知版本一律保留。
    uri = path.absolute().as_uri() + "?mode=rw"
    with _INIT_LOCK:
        if path.is_symlink():
            raise ValueError
        if not path.exists():
            if not create:
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=False)
            with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(f"PRAGMA application_id = {_APP_ID}")
                db.execute(f"PRAGMA user_version = {_VERSION}")
                db.execute(_TABLE)
                db.execute(_INDEX)
    return sqlite3.connect(uri, uri=True, timeout=0.5)


def _execute(path, action, value):
    cutoff = time.time() - _RETENTION
    if action == "record":
        _validate(value)
    db = _open(path, action == "record" and value.started >= cutoff)
    if db is None:
        return [] if action == "snapshot" else True
    with closing(db), db:
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA secure_delete = ON")
        db.execute("BEGIN" if action == "snapshot" else "BEGIN IMMEDIATE")
        if (db.execute("PRAGMA application_id").fetchone()[0] != _APP_ID
                or db.execute("PRAGMA user_version").fetchone()[0] != _VERSION
                or set(db.execute("SELECT type, sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"))
                != {("table", _TABLE), ("index", _INDEX)}):
            raise ValueError
        if action == "clear":
            db.execute("DELETE FROM usage")
            return True
        if action == "snapshot":
            # 仅有过期记录时才需要写锁。查询下界不能越过保留期限。
            if db.execute("SELECT 1 FROM usage WHERE started < ? LIMIT 1", (cutoff,)).fetchone():
                db.execute("DELETE FROM usage WHERE started < ?", (cutoff,))
            rows = db.execute("SELECT * FROM usage WHERE started >= ? ORDER BY started DESC, rowid DESC",
                              (max(cutoff, value),))
            result = []
            for row in rows:
                item = Usage(*row)
                _validate(item)
                result.append(item)
            return result
        db.execute("DELETE FROM usage WHERE started < ?", (cutoff,))
        if value.started >= cutoff:
            db.execute(_INSERT, tuple(getattr(value, key) for key in _NAMES))
        return True


class UsageStore:
    """每次入队时固定目标目录，切换目录不会把待写入的数据带到新目录。"""

    def __init__(self, directory: Path):
        self._path = Path(directory) / "ocs-usage.sqlite3"
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="OCS-usage")
        self._lock = Lock()
        self._closed = False
        self.version = 0
        self.error = ""

    @property
    def directory(self) -> Path:
        return self._path.parent

    def configure(self, directory: Path):
        path = Path(directory) / "ocs-usage.sqlite3"
        with self._lock:
            if not self._closed and path != self._path:
                self._path = path
                self.error = ""
                self.version += 1

    def record(self, usage: Usage) -> None:
        self._submit("record", usage)

    def snapshot(self, since: float) -> Future[list[Usage]]:
        return self._submit("snapshot", since)

    def clear(self) -> Future[bool]:
        return self._submit("clear")

    def _submit(self, action, value=None):
        with self._lock:
            if not self._closed:
                return self._worker.submit(self._run, self._path, action, value)
        done = Future()
        done.set_result([] if action == "snapshot" else False)
        return done

    def _run(self, path, action, value):
        error = ""
        try:
            result = _execute(path, action, value)
        except Exception:
            # 不把文件名、SQLite 细节或输入带入界面。
            result = [] if action == "snapshot" else False
            error = _ERRORS[action]
        with self._lock:
            # 即使 A → B → A，前一轮任务的错误也不覆盖当前目录状态。
            if path is self._path:
                if action == "snapshot" and not error and self.error != _ERRORS["snapshot"]:
                    return result
                if action != "snapshot" or self.error != error:
                    self.error = error
                    self.version += 1
        return result

    def close(self):
        with self._lock:
            self._closed = True
        self._worker.shutdown(wait=True)


MAX_EVENT = 256 * 1024


def _dollars(data):
    for key in ("cost_usd", "total_cost_usd", "costUsd", "totalCostUsd", "cost", "total_cost"):
        if key in ("cost", "total_cost") and data.get("currency") not in ("USD", "usd"):
            continue
        value = data.get(key)
        if type(value) not in (int, float, str) or isinstance(value, str) and len(value) > 64:
            continue
        try:
            amount = float(value)
        except (ValueError, OverflowError):
            continue
        if math.isfinite(amount) and amount >= 0:
            return amount


def _label(config, value):
    # 模型还可能来自客户端输入。只接受短的单行标识，隐藏带有认证信息的整个标签。
    if not value or len(value) > 160:
        return "[已隐藏]"
    for text in (value, unquote(value)):
        if (not text.isprintable() or "://" in text or clean_message(config, text) != text
                or any(s and s in text for s in (config.token, config.current.key))):
            return "[已隐藏]"
    return value


class UsageCapture:
    def __init__(self, protocol):
        self.protocol = protocol
        self.started, self.clock = time.time(), time.monotonic()
        self.status = self.cost = None
        self.counts = {}
        self.line, self.data = bytearray(), bytearray()
        self.skip = False
        self._first_line = True
        self._after_cr = False

    def observe(self, reply):
        # SSE 的用量是累计快照。Anthropic 的输入通常在 message_start，输出在 message_delta。
        if not isinstance(reply, dict):
            return
        for body, usage in usage_sources(reply, self.protocol):
            if usage:
                update_counts(self.counts, self.protocol, usage)
            cost = _dollars(usage)
            if cost is None:
                cost = _dollars(body)
            if cost is not None:
                self.cost = cost

    def feed(self, chunk, sse=True):
        """只旁路观察已写给客户端的字节。超限丢弃该事件，后续事件仍可正常计数。"""
        if not chunk:
            return
        if not sse:  # 少数网关在要求流式时仍返回完整 JSON。
            if len(self.data) + len(chunk) > MAX_EVENT:
                self.skip = True
            elif not self.skip:
                self.data.extend(chunk)
            return
        # SSE 支持 CR、LF 和 CRLF。跨块的 CRLF 只能算一次换行。
        if self._after_cr:
            chunk = chunk.removeprefix(b"\n")
        self._after_cr = chunk.endswith(b"\r")
        chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        for index, part in enumerate(chunk.split(b"\n")):
            if index:
                if self._first_line:
                    self._first_line = False
                    self.line = self.line.removeprefix(b"\xef\xbb\xbf")
                if not self.line:
                    self._parse()
                elif not self.skip and self.line.startswith(b"data:"):
                    self.data.extend(self.line[5:])
                    self.data.append(10)
                self.line.clear()
            if len(self.line) + len(self.data) + len(part) > MAX_EVENT:
                self.skip = True
                self.line[:] = b"!"  # 超长行仍是一行，直到下一个空行才恢复解析。
            else:
                self.line.extend(part)

    def _parse(self):
        if not self.skip and (b"usage" in self.data or b"cost" in self.data or b"totalCostUsd" in self.data):
            try:
                self.observe(json.loads(self.data))
            except (ValueError, RecursionError):
                pass
        self.skip = False
        self.data.clear()

    def finish(self, config, model, source):
        elapsed = time.monotonic() - self.clock
        if self.data or self.line:
            self.feed(b"\n\n")
        inp, out, cache, total, write, hour = token_totals(self.counts, self.protocol)
        return Usage(self.started, _label(config, config.current.name), _label(config, model),
                     source, self.status or 502, elapsed, input_tokens=inp, output_tokens=out,
                     cached_tokens=cache, total_tokens=total, cost_usd=self.cost, protocol=self.protocol,
                     cache_write_tokens=write, cache_write_1h_tokens=hour)


PERIODS = (("近 24 小时", 24, 3600), ("近 7 天", 7, 86400), ("近 30 天", 30, 86400))
METRICS = ("总成本", "总请求数", "消耗 Tokens", "缓存命中率")


@dataclass
class Totals:
    requests: int = 0
    success: int = 0
    elapsed: float = 0
    cost: float = 0
    priced: int = 0
    estimated: int = 0
    tokens: int = 0
    metered: int = 0
    cache_hits: int = 0
    cache_input: int = 0
    cache_known: int = 0

    def add(self, row, cost):
        self.requests += 1
        self.success += 200 <= row.status < 300
        self.elapsed += row.elapsed
        if cost is not None:
            self.priced += 1
            self.estimated += row.cost_usd is None
            self.cost += cost
        if row.total_tokens is not None:
            self.metered += 1
            self.tokens += row.total_tokens
        # 命中率按可配对的输入量加权，不能把未披露缓存的请求当成全未命中。
        if row.input_tokens is not None and row.cached_tokens is not None and row.cached_tokens <= row.input_tokens:
            self.cache_known += 1
            self.cache_hits += row.cached_tokens
            self.cache_input += row.input_tokens

    @property
    def values(self):
        return (self.cost if self.priced and math.isfinite(self.cost) else None, self.requests,
                self.tokens if self.metered else None,
                self.cache_hits / self.cache_input if self.cache_input else None)

    @property
    def coverage(self):
        return self.priced, self.requests, self.metered, self.cache_known


@dataclass
class Summary:
    since: float
    interval: int
    choices: tuple
    rows: list[Usage]
    costs: list[float | None]
    by_provider: list
    by_model: list
    total: Totals
    buckets: list[Totals]


def summarize(records, now, period=0, provider=None, model=None, status=None, estimate=None):
    _, count, interval = PERIODS[period]
    since = now - count * interval
    buckets = [Totals() for _ in range(count)]
    total, rows, costs = Totals(), [], []
    providers, models = defaultdict(Totals), defaultdict(Totals)
    names, ids, codes = set(), set(), set()
    for row in records:
        if not since <= row.started <= now:
            continue
        names.add(row.provider)
        ids.add(row.model)
        codes.add(row.status)
        if (provider is not None and provider != row.provider) or (model is not None and model != row.model):
            continue
        if status is not None and status != row.status:
            continue
        cost = row.cost_usd
        if cost is None and estimate is not None:
            cost = estimate(row)
        rows.append(row)
        costs.append(cost)
        total.add(row, cost)
        providers[row.provider].add(row, cost)
        models[row.model].add(row, cost)
        bucket = min(int((row.started - since) / interval), count - 1)
        buckets[bucket].add(row, cost)

    def ranked(groups):
        return sorted(groups.items(), key=lambda pair: (-pair[1].requests, pair[0]))

    choices = (sorted(names), sorted(ids), sorted(codes))
    return Summary(since, interval, choices, rows, costs, ranked(providers), ranked(models), total, buckets)
