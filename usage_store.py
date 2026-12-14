"""最近 30 天的本机用量统计。独立存储，不包含题目、请求或响应内容。"""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, fields
import math
from pathlib import Path
import sqlite3
from threading import Lock
import time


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
