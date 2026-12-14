"""本次运行与本地历史。由同一个后台写入线程按顺序执行保存、打包和清空。"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from uuid import uuid4

from log_archive import Archive
from log_bundle import export_bundle
from question_report import ReportStore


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
            number = self.reports.add(report)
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

    def clear_memory(self):
        with self._lock:
            self.reports.clear()
            self.history.clear()
            self._saved.clear()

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
