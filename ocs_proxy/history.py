"""日志的 SQLite 存储、离线打包和有序后台写入。"""
import os
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields
from datetime import datetime
from html import escape
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from . import APP_NAME
from .report import Picture, QuestionReport, ReportStore, render_html


_APPLICATION_ID = 0x4F43534C  # OCSL
_VERSION = 3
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
    skipped INTEGER NOT NULL, digest TEXT NOT NULL, retries TEXT NOT NULL DEFAULT '',
    diagnostics TEXT NOT NULL DEFAULT '', warnings TEXT NOT NULL DEFAULT ''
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
    if version not in (1, 2, _VERSION):
        raise ValueError("不支持此日志库版本。")
    objects = set(db.execute("SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"))
    if objects != {("table", "reports"), ("table", "pictures"), ("table", "messages")}:
        raise ValueError("日志库结构与当前版本不符。")
    columns = {row[1] for row in db.execute("PRAGMA table_info(reports)")}
    expected = {"id", "uid", *_FIELDS}
    if version == 1:
        expected.remove("retries")
    if version < 3:
        expected.difference_update(("diagnostics", "warnings"))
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
            if create and version < _VERSION:
                if version == 1:
                    db.execute("ALTER TABLE reports ADD COLUMN retries TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE reports ADD COLUMN diagnostics TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE reports ADD COLUMN warnings TEXT NOT NULL DEFAULT ''")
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
            # 旧库没有耗时明细、警告或重试记录时，使用报告的默认值。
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


_HEADER = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{app_name} · 日志目录</title>
<style>
*{box-sizing:border-box}
body{font:16px/1.65 "Segoe UI","Microsoft YaHei",sans-serif;color:#172538;background:#f3f6fc;
     margin:auto;max-width:1100px;padding:30px 22px;overflow-wrap:anywhere}
h1{font-size:26px;margin:0 0 12px}
p,time,small{color:#627086}
p{font-size:14px;margin:8px 0}
a{color:#245bc5;text-underline-offset:3px}
main{background:white;border:1px solid #e2e8f0;border-radius:24px;margin-top:24px;overflow:hidden}
article{display:grid;grid-template-columns:168px minmax(0,1fr) 24%;gap:18px;padding:14px 20px}
article+article{border-top:1px solid #e2e8f0}
article:hover,article:focus-within{background:#edf2fc}
time{display:block;font-size:14px}
strong{font-weight:600}
.failed{color:#a23434}
@media(max-width:720px){article{grid-template-columns:1fr;gap:5px}time{display:inline;margin-left:12px}}
</style>
</head>
<body>
<h1>{app_name} · 日志目录</h1>
"""


def _pages(read, total):
    """offset 从最新一条起算。先读取最早的一页，最后一页可能少于 100 条。"""
    while total:
        size = min(total, 100)
        total -= size
        _, page = read(offset=total, limit=size)
        if len(page) != size:
            raise ValueError("日志快照不完整，未生成压缩包。")
        yield page


def _brief(text, length):
    value = " ".join(text[:length + 1].split())
    return escape(value[:length] + ("…" if len(text) > length else ""))


def _write_bundle(snapshot, index, bundle):
    reports, _ = snapshot.list_reports(limit=1)
    messages, _ = snapshot.list_messages(limit=1)
    with bundle.open("runtime.log", "w", force_zip64=True) as log:
        for page in _pages(snapshot.list_messages, messages):
            # 运行记录在同一页内已经是正序。
            for line in page:
                log.write((line + "\n").encode("utf-8"))

    with index.open("x", encoding="utf-8", newline="\n") as html:
        html.write(_HEADER.replace("{app_name}", escape(APP_NAME)))
        html.write(f'<strong>{reports:,} 份题目报告</strong>　<a href="runtime.log">查看 {messages:,} 条运行记录</a>\n')
        html.write("<p>报告按保存时间从早到晚排列。完整解压后，点击题目查看实际发送的图片、模型原文和返回给 OCS 的答案。</p>\n"
                   f"<p>也可以在 {escape(APP_NAME)} 中打开解压后的日志目录，读取其中的 ocs-history.sqlite3。"
                   "压缩包含有题目、图片和作答记录，分享前请检查内容。</p>\n")
        html.write("<main>\n" if reports else "<p>未保存题目报告。</p>\n")
        number = 0
        for page in _pages(snapshot.list_reports, reports):
            for row_id, summary in reversed(page):
                number += 1
                path = f"reports/{number:06d}.html"
                report = snapshot.get(row_id)
                if report is None:
                    raise ValueError("日志快照缺少题目详情，未生成压缩包。")
                bundle.writestr(path, render_html(report))
                del report  # 下一次读取原图前释放本题。
                title = _brief(summary.question, 160) or "查看题目"
                result = (f'<span class="failed">失败 · {_brief(summary.error, 60)}</span>'
                          if summary.error else f'<span>{_brief(summary.ocs_answer, 60) or "未记录答案"}</span>')
                html.write(f'<article><div><small>第 {number} 题</small><time>{escape(summary.started)}</time></div>'
                           f'<a href="{path}">{title}</a>{result}</article>\n')
        if reports:
            html.write("</main>\n")
        html.write("</body></html>\n")
    bundle.write(index, "index.html")


def _publish(path, directory):
    # 使用同一文件系统的独占操作，避免两个并行导出互相覆盖。
    stem = datetime.now().strftime("OCS-日志-%Y%m%d-%H%M%S")
    for n in count(1):
        target = directory / (f"{stem}.zip" if n == 1 else f"{stem}-{n}.zip")
        try:
            if os.name == "nt":
                path.rename(target)  # Windows 的 rename 拒绝覆盖已有目标。
            else:
                os.link(path, target)
            return target
        except FileExistsError:
            continue


def export_bundle(archive, directory) -> Path:
    """只打包指定快照、静态页面和运行日志。失败时不留下半成品。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ocs-export-", dir=directory) as work:
        folder = Path(work)
        db = folder / "ocs-history.sqlite3"
        archive.backup_to(db)
        path = folder / "bundle.zip"
        with ZipFile(path, "x", compression=ZIP_DEFLATED, compresslevel=3) as bundle:
            bundle.write(db, db.name)
            _write_bundle(Archive(folder), folder / "index.html", bundle)
        return _publish(path, directory)


class LogSession:
    def __init__(self, config):
        self.reports = ReportStore()
        self.history = deque(maxlen=200)
        self.archive = Archive(config.history_folder)
        self.auto = config.auto_save_logs
        self._prefix = uuid4().hex
        self._saved = set()
        self._lock = Lock()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="OCS-log")
        self._line = self.version = self.pending = 0
        self.evicted_questions = 0
        self.closed = False
        self.notice = self.error = ""

    def configure(self, config):
        with self._lock:
            if config.history_folder != self.archive.path.parent:
                self.archive = Archive(config.history_folder)
                self._saved.clear()
                self.notice = self.error = ""
                self.version += 1
            self.auto = config.auto_save_logs

    def record_question(self, report):
        with self._lock:
            before = self.reports.capacity()[0]
            number = self.reports.add(report)
            # 只统计因容量离开内存的题数。它们可能已保存，或仍在后台写入。
            self.evicted_questions += before + 1 - self.reports.capacity()[0]
            if self.auto:
                self._submit("auto", ((f"{self._prefix}:{number}", report),), ())

    def record_message(self, message):
        with self._lock:
            self.history.append(message)
            self._line += 1
            if self.auto:
                self._submit("auto", (), ((f"{self._prefix}:{self._line}", message),))

    def save(self, bundle_directory=None):
        with self._lock:
            _, rows = self.reports.snapshot()
            reports = tuple((f"{self._prefix}:{n}", r) for n, r in reversed(rows))
            start = self._line - len(self.history) + 1
            messages = tuple((f"{self._prefix}:{n}", s) for n, s in enumerate(self.history, start))
            return self._submit("bundle" if bundle_directory else "save", reports, messages, bundle_directory)

    def clear_local(self):
        with self._lock:
            return self._submit("clear")

    def clear_memory(self, *, reports_only=False):
        with self._lock:
            self.reports.clear()
            self.evicted_questions = 0
            if not reports_only:
                self.history.clear()
            self._saved.clear()

    def capacity_warning(self):
        """仅在手动模式有旧题将被挤出时提示。已保存的最旧一段可安全淘汰。"""
        with self._lock:
            if self.auto:
                return ""
            count, used, limit, budget = self.reports.capacity()
            warn_count, warn_size = limit * 0.8, budget * 0.8
            if count < warn_count and used < warn_size:
                return ""
            remaining, size = count, used
            for n, report in reversed(self.reports.snapshot()[1]):
                if n not in self._saved:
                    return (f"日志接近上限（{count}/{limit} 题，{used / 2**20:.1f}/{budget / 2**20:g} MiB），"
                            "请在日志窗口点“保存本次”。")
                remaining -= 1
                size -= report.size
                if remaining < warn_count and size < warn_size:
                    break
            return ""

    def unsaved_questions(self):
        with self._lock:
            return sum(n not in self._saved for n, _ in self.reports.snapshot()[1])

    def _submit(self, action, reports=(), messages=(), directory=None):
        if self.closed:
            return
        self.pending += 1
        return self._worker.submit(self._run, self.archive, action, reports, messages, directory)

    def _run(self, archive, action, reports, messages, directory):
        message = error = ""
        saved = False
        try:
            if action == "clear":
                archive.clear()
                message = "本地历史已清空"
            else:
                nr, nm = archive.save(reports, messages)
                saved = True
                if action == "bundle":
                    path = export_bundle(archive, Path(directory))
                    message = f"已打包到 {path}"
                elif action == "save":
                    message = f"已保存，新增 {nr} 题、{nm} 条运行记录"
        except Exception:
            # 不把数据库报错或用户的请求内容拼入日志。
            error = ("本地已保存，ZIP 打包失败。请检查输出目录。" if saved else
                     "清空失败，请检查本地日志库。" if action == "clear" else
                     "日志未保存，请检查目录权限、剩余空间及日志库格式。")
        finally:
            with self._lock:
                self.pending -= 1
                if archive is self.archive:
                    if saved and reports:
                        self._saved.update(int(uid.rsplit(":", 1)[1]) for uid, _ in reports)
                        if len(self._saved) > self.reports.limit:
                            self._saved.intersection_update(n for n, _ in self.reports.snapshot()[1])
                    if action == "clear" and not error:
                        self._saved.clear()
                    self.version += 1
                    if action != "auto" or error:
                        self.notice, self.error = message, error
        return not error

    def close(self):
        with self._lock:
            self.closed = True
        self._worker.shutdown(wait=True)
