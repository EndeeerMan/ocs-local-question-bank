"""本地 OCS 日志库。每次操作独立连接，列表与详情读取同一事务中的快照。"""
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
import sqlite3
from threading import Lock

from app_info import APP_NAME
from question_report import Picture, QuestionReport


_APPLICATION_ID = 0x4F43534C  # OCSL
_VERSION = 2
_INIT_LOCK = Lock()
_SCHEMA = f"""
PRAGMA auto_vacuum = FULL;
BEGIN IMMEDIATE;
PRAGMA application_id = {_APPLICATION_ID};
PRAGMA user_version = {_VERSION};
CREATE TABLE reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL UNIQUE,
    started TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
    protocol TEXT NOT NULL, source TEXT NOT NULL, status INTEGER NOT NULL,
    upstream_status INTEGER, elapsed REAL NOT NULL, question TEXT NOT NULL,
    request_json TEXT NOT NULL, answer TEXT NOT NULL, ocs_answer TEXT NOT NULL,
    response_json TEXT NOT NULL, error TEXT NOT NULL, usage TEXT NOT NULL,
    skipped INTEGER NOT NULL, digest TEXT NOT NULL, retries TEXT NOT NULL DEFAULT ''
);
CREATE TABLE pictures (
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    position INTEGER NOT NULL, label TEXT NOT NULL, mime TEXT NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY(report_id, position)
) WITHOUT ROWID;
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL UNIQUE, message TEXT NOT NULL
);
COMMIT;
"""
_FIELDS = tuple(f.name for f in fields(QuestionReport) if f.name != "images")
_COLUMNS = ", ".join(_FIELDS)
_INSERT = (f"INSERT INTO reports(uid, {_COLUMNS}) VALUES (?, {', '.join('?' for _ in _FIELDS)}) "
           "ON CONFLICT(uid) DO NOTHING")


@dataclass(frozen=True, slots=True, repr=False)
class Summary:
    started: str
    question: str
    error: str
    ocs_answer: str


def _check(db):
    if db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID:
        raise ValueError(f"该文件不是 {APP_NAME} 的日志库。")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (1, _VERSION):
        raise ValueError("不支持此日志库版本。")
    objects = set(db.execute("SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"))
    if objects != {("table", "reports"), ("table", "pictures"), ("table", "messages")}:
        raise ValueError("日志库结构与当前版本不符。")
    columns = {row[1] for row in db.execute("PRAGMA table_info(reports)")}
    expected = {"id", "uid", *_FIELDS}
    if version == 1:
        expected.remove("retries")
    if columns != expected:
        raise ValueError("日志报告字段与数据库版本不符。")
    return version


class Archive:
    def __init__(self, directory: Path):
        self.path = Path(directory) / "ocs-history.sqlite3"

    @contextmanager
    def _open(self, *, write=False, create=False):
        # 仅新建的文件可以初始化。不能把用户目录中无标识的空文件当成新库。
        uri = self.path.absolute().as_uri()
        with _INIT_LOCK:
            if self.path.is_symlink():
                raise ValueError("日志文件不能是符号链接。")
            if create and not self.path.exists():
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.touch(exist_ok=False)
                with closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as new:
                    new.executescript(_SCHEMA)
            exists = self.path.exists()
        if not exists:
            yield None
            return
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(uri + "?mode=" + mode, uri=True, timeout=30)) as db, db:
            db.execute("PRAGMA trusted_schema = OFF")
            if write:
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = _check(db)
            # 仅 save 可以升级旧库，修改与本次保存一起提交或回滚。
            if create and version == 1:
                db.execute("ALTER TABLE reports ADD COLUMN retries TEXT NOT NULL DEFAULT ''")
                db.execute(f"PRAGMA user_version = {_VERSION}")
            yield db

    def save(self, reports, messages):
        added = 0
        with self._open(write=True, create=True) as db:
            for uid, report in reports:
                row = db.execute(_INSERT, (uid, *(getattr(report, name) for name in _FIELDS)))
                if not row.rowcount:
                    continue
                db.executemany("INSERT INTO pictures VALUES (?, ?, ?, ?, ?)",
                               ((row.lastrowid, i, pic.label, pic.mime, pic.data)
                                for i, pic in enumerate(report.images)))
                added += 1
            count = db.executemany("INSERT INTO messages(uid, message) VALUES (?, ?) "
                                   "ON CONFLICT(uid) DO NOTHING", messages).rowcount
            return added, count

    def list_reports(self, query="", state=0, offset=0, limit=100):
        """搜索完整内容，列表只取每项前 512 个字符，避免分页时加载大量长答案。"""
        if state not in (0, 1, 2):
            raise ValueError("未知的日志筛选状态。")
        where = ("1", "error = ''", "error <> ''")[state]
        args = {"term": query.strip().casefold(), "offset": offset, "limit": limit}
        if args["term"]:
            searchable = ("started", "question", "ocs_answer", "answer", "model", "provider", "error")
            where += " AND (" + " OR ".join(f"instr(fold({col}), :term)" for col in searchable) + ")"
        with self._open() as db:
            if db is None:
                return 0, ()
            db.create_function("fold", 1, str.casefold)
            total = db.execute("SELECT COUNT(*) FROM reports WHERE " + where, args).fetchone()[0]
            rows = db.execute("SELECT id, started, substr(question,1,512), substr(error,1,512), "
                              "substr(ocs_answer,1,512) FROM reports "
                              f"WHERE {where} ORDER BY id DESC LIMIT :limit OFFSET :offset", args)
            return total, tuple((row[0], Summary(*row[1:])) for row in rows)

    def get(self, id):
        with self._open() as db:
            if db is None:
                return None
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM reports WHERE id = ?", (id,)).fetchone()
            if row is None:
                return None
            # v1 未记录重试信息，缺失字段使用 QuestionReport 默认值。
            values = {name: row[name] for name in row.keys() if name in _FIELDS}
            pictures = db.execute("SELECT label, mime, data FROM pictures WHERE report_id = ? "
                                  "ORDER BY position", (id,))
            return QuestionReport(**values, images=tuple(Picture(*pic) for pic in pictures))

    def list_messages(self, offset=0, limit=200):
        with self._open() as db:
            if db is None:
                return 0, ()
            total = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            rows = db.execute("SELECT message FROM messages ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
            return total, tuple(row[0] for row in reversed(rows.fetchall()))

    def clear(self):
        with self._open(write=True) as db:
            if db is not None:
                db.execute("DELETE FROM pictures")
                db.execute("DELETE FROM reports")
                db.execute("DELETE FROM messages")

    def backup_to(self, path):
        """导出到全新的文件，避免覆盖已有文件或原库。"""
        target = Path(path)
        with self._open() as db:
            if db is None:
                raise FileNotFoundError(self.path)
            target.touch(exist_ok=False)
            with closing(sqlite3.connect(target)) as destination:
                db.backup(destination)
