"""用隐藏的 Tk 窗口验证本地历史。所有配置、数据库和导出文件均在临时目录。"""
from dataclasses import replace
import gc
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import time
import tkinter as tk
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from ocs_proxy.settings import Settings, load, save
from test_log_window import example
from ocs_proxy.ui import App


@unittest.skipUnless(sys.platform == "win32", "配置持久化使用 Windows DPAPI")
class LocalHistoryWindowTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.home / "settings.dpapi"
        save(Settings(log_directory=str(self.home / "临时历史")), self.path)
        self.enterContext(patch("ocs_proxy.ui.save", side_effect=lambda config: save(config, self.path)))
        self.errors = self.enterContext(patch("ocs_proxy.ui.messagebox.showerror"))
        self.confirm = self.enterContext(patch("ocs_proxy.ui_history.messagebox.askyesno", return_value=False))
        self.folder = self.enterContext(patch("ocs_proxy.ui_history.filedialog.askdirectory", return_value=""))
        self.report = replace(example(), answer="模型原始回答\n选 A", ocs_answer="A")
        self.app = self.win = None
        self.addCleanup(self._stop)
        self._start()

    def _stop(self):
        if self.app is not None:
            root = self.app.root
            self.app.journal.close()
            self.app.usage.close()
            self.win.destroy()
            for timer in root.tk.call("after", "info"):
                root.after_cancel(timer)
            root.destroy()
            self.app = self.win = None
            # Tk 变量应由主线程回收，避免遗留给下次启动的后台写入线程。
            gc.collect()
        self.errors.assert_not_called()

    def _start(self):
        self._stop()
        config = load(self.path)
        self.assertEqual(config.history_folder.parent, self.home)
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        root.withdraw()
        self.app = App(root, config)
        self.app.logs()
        self.win = self.app.log_window
        self.win.withdraw()
        self._settle()

    def _wait_for(self, done):
        deadline = time.monotonic() + 5
        while not done():
            self.assertLess(time.monotonic(), deadline, "历史读取超时")
            self.app.root.update()
            time.sleep(.005)
        self.app.root.update_idletasks()

    def _settle(self):
        self._wait_for(lambda: not self.win.history_busy)

    def _finish(self):
        self.assertTrue(self.win._action.result(timeout=10), self.app.journal.error)
        self.win._refresh()
        self.win._messages()
        self.win._status()
        self._settle()

    def _select(self, combo, index):
        combo.current(index)
        combo.event_generate("<<ComboboxSelected>>")
        self._settle()

    def _text(self):
        return self.win.view.text.get("1.0", "end-1c")

    def test_save_and_export_include_completed_requests_before_next_poll(self):
        self.app.journal.record_question(self.report)
        self.app.events.put("第一条请求已完成")
        self.win.save_now()
        self._finish()
        self.assertIn("第一条请求已完成", str(self.app.journal.archive.list_messages()))
        self.folder.return_value = str(self.home)
        self.app.events.put("第二条请求已完成")
        self.win.package()
        self._finish()
        package, = self.home.glob("*.zip")
        with ZipFile(package) as bundle:
            self.assertIn("第二条请求已完成", bundle.read("runtime.log").decode())

    def test_clear_does_not_replay_queued_messages(self):
        self.win.check.invoke()
        self.app.events.put("清空前的消息")
        self.confirm.return_value = True
        self.win.clear_logs("both")
        self.app._drain_events()
        self._finish()
        self._wait_for(lambda: not self.app.journal.pending)
        self.assertFalse(self.app.history)
        self.assertEqual(self.app.journal.archive.list_messages()[0], 0)

    def test_pending_messages_use_original_folder_and_save_mode(self):
        self.app.events.put("旧的手动消息")
        self.win.check.invoke()
        self.app.events.put("旧的自动消息")
        old = self.app.journal.archive
        self.folder.return_value = str(self.home / "新目录")
        self.win.choose_folder()
        self.app._drain_events()
        self._wait_for(lambda: not self.app.journal.pending)
        self.assertEqual(old.list_messages()[0], 1)
        self.assertIn("旧的自动消息", old.list_messages()[1][0])
        self.assertEqual(self.app.journal.archive.list_messages()[0], 0)

    def test_manual_save_restart_scope_and_search(self):
        self.assertEqual(self.win.scope.get(), "本次运行")
        self.assertFalse(self.win.auto.get())
        failure = replace(self.report, question="失败的题目", status=502, error="连接中断",
                          answer="", ocs_answer="", images=())
        self.app.journal.record_question(failure)
        self.app.journal.record_question(self.report)
        self.app.note("手动保存前的运行记录")
        self.assertFalse(self.app.journal.archive.path.exists())
        self.win.save_button.invoke()
        self._finish()
        self._start()
        self.assertEqual(self.win.scope.get(), "本地历史")
        self.assertEqual(self.win.rows.get_children(), ("2", "1"))
        self.assertEqual(self.win.current, 2)
        self.assertIn(self.report.question, self._text())
        self.assertIn(self.report.answer, self._text())
        self.assertIn("返回给 OCS 的答案\nA", self._text())
        picture, slot = self.win.view._slots[0]
        self.assertEqual(picture, self.report.images[0])
        self.assertTrue(slot.photo)
        self.assertIn("手动保存前的运行记录", self.win.activity.get("1.0", "end"))

        self.app.journal.record_question(replace(self.report, question="仅在本次内存"))
        self._select(self.win.scope, 0)
        self.assertIn("仅在本次内存", self._text())
        self.assertNotIn("手动保存前的运行记录", self.win.activity.get("1.0", "end"))
        self._select(self.win.scope, 1)
        self._select(self.win.filter, 2)
        self.assertEqual(self.win.rows.get_children(), ("1",))
        self.assertIn("连接中断", self._text())
        self.win.query.set("模型原始回答")
        self._settle()
        self.assertIsNone(self.win.current)
        self.assertFalse(self.win.view._slots)
        self._select(self.win.filter, 0)
        self.assertEqual(self.win.current, 2)

    def test_reselecting_same_folder_rechecks_saved_records_after_external_clear(self):
        journal = self.app.journal
        journal.record_question(self.report)
        self.win.save_button.invoke()
        self._finish()
        self.assertEqual(journal.unsaved_questions(), 0)
        journal.archive.clear()  # 模拟另一个实例清空了同一份日志库。
        self.folder.return_value = str(journal.archive.path.parent)
        self.win.folder_button.invoke()
        self._wait_for(lambda: not journal.pending and not self.win.history_busy)
        self.assertEqual(journal.archive.list_reports()[0], 0)
        self.assertEqual(journal.unsaved_questions(), 1)
        self.win.save_button.invoke()
        self._finish()
        self.assertEqual(journal.unsaved_questions(), 0)
        self.assertEqual(journal.archive.list_reports()[0], 1)

    def test_auto_save_and_folder_survive_restart(self):
        self.win.check.invoke()
        self.assertTrue(self.app.journal.auto)
        self.assertTrue(load(self.path).auto_save_logs)
        original = self.app.journal.archive
        self.app.journal.record_question(self.report)
        self.app.note("自动写入一")
        self._start()  # 关闭会等待已排队的写入。
        self.assertTrue(self.win.auto.get())
        self.assertTrue(self.win.local)
        self.assertIn("自动写入一", self.win.activity.get("1.0", "end"))
        other = self.home / "另一份历史"
        self.folder.return_value = str(other)
        self.win.folder_button.invoke()
        self.assertFalse(self.win.local)
        self.assertEqual(self.app.journal.archive.path.parent, other)
        self.app.journal.record_question(replace(self.report, question="新目录的问题"))
        self._start()
        self.assertEqual(self.app.config.history_folder, other)
        self.assertIn("新目录的问题", self._text())
        self.assertEqual(original.get(1), self.report)
        self.assertEqual(original.list_reports()[0], 1)
        self.win.check.invoke()
        self.app.journal.record_question(self.report)
        self._start()
        self.assertFalse(self.win.auto.get())
        self.assertEqual(self.win.total, 1)

    def test_clear_local_preserves_memory_and_zip(self):
        self.app.journal.record_question(self.report)
        self.app.note("已打包记录")
        self.folder.return_value = str(self.home / "压缩包")
        self.win.bundle_button.invoke()
        self._finish()
        package, = (self.home / "压缩包").glob("*.zip")
        before = package.read_bytes()
        self._select(self.win.scope, 1)
        menu = self.win.nametowidget(str(self.win.clear_menu["menu"]))
        menu.invoke(1)
        self.assertEqual(self.app.journal.archive.list_reports()[0], 1)
        self.confirm.return_value = True
        menu.invoke(1)
        self._finish()
        self.assertIsNone(self.win.current)
        self.assertEqual(self.win.total, 0)
        self.assertEqual(self.win.msg_total, 0)
        self.assertEqual(package.read_bytes(), before)
        self._select(self.win.scope, 0)
        self.assertIn(self.report.question, self._text())
        self.assertIn("已打包记录", self.win.activity.get("1.0", "end"))
        unpacked = self.home / "解压查看"
        with ZipFile(package) as z:
            z.extract("ocs-history.sqlite3", unpacked)
        self.folder.return_value = str(unpacked)
        self.win.folder_button.invoke()
        self._settle()
        self.assertTrue(self.win.local)
        self.assertEqual(self.win.total, 1)
        self.assertEqual(self.win.view._slots[0][0], self.report.images[0])

    def test_paging_reports_and_messages_independently(self):
        self.app.journal.archive.save(
            [(str(i), replace(self.report, question=f"测试题 {i}", images=())) for i in range(101)],
            [(str(i), f"运行记录 {i}") for i in range(201)],
        )
        self._select(self.win.scope, 1)
        self.assertEqual(self.win.current, 101)
        self.assertEqual(len(self.win.rows.get_children()), 100)
        self.win.next.invoke()
        self._settle()
        self.assertEqual(self.win.rows.get_children(), ("1",))
        self.win.pages.select(1)
        self.win.pages.event_generate("<<NotebookTabChanged>>")
        self.win.next.invoke()
        self._settle()
        self.assertEqual(self.win.activity.get("1.0", "end-1c"), "运行记录 0")
        self.win.prev.invoke()
        self._settle()
        self.assertEqual(self.win.activity.get("1.0", "end-1c").splitlines()[-1], "运行记录 200")
        self.assertEqual(self.win.current, 1)

    def test_review_and_warning_search_match_in_memory_and_archive(self):
        win, journal = self.win, self.app.journal
        for record in (self.report, replace(self.report, warnings="选项不清晰"),
                       replace(self.report, skipped=1), replace(self.report, error="失败", skipped=1)):
            journal.record_question(record)
        win.save_now()
        self._finish()
        self._select(win.filter, 3)
        for scope in (0, 1):
            self._select(win.scope, scope)
            self.assertEqual(win.rows.get_children(), ("3", "2"))
            self.assertIn("需核对", win.badge["text"])
            win.query.set("不清晰")
            self._settle()
            self.assertEqual(win.rows.get_children(), ("2",))
            self.assertIn("选项不清晰", self._text())
            win.query.set("")
            self._settle()

    def test_debounce_and_late_query_cannot_overwrite_new_results(self):
        archive = self.app.journal.archive
        archive.save([("one", replace(self.report, question="第一题")),
                      ("two", replace(self.report, question="第二题"))], [])
        self._select(self.win.scope, 1)
        started, release = Event(), Event()
        calls, fetch = [], archive.list_reports

        def slow(query, *args, **kwargs):
            calls.append((query, get_ident()))
            if query == "第一题":
                started.set()
                release.wait(4)
            return fetch(query, *args, **kwargs)

        with patch.object(archive, "list_reports", slow):
            try:
                for text in ("第", "第一", "第一题"):
                    self.win.query.set(text)
                self.assertEqual(calls, [])
                self._wait_for(started.is_set)
                old = self.win._reads["reports"]
                self.win.query.set("第二题")
                self._settle()
                self.assertFalse(old.done())
                self.assertEqual([q for q, _ in calls], ["第一题", "第二题"])
                self.assertTrue(all(t != get_ident() for _, t in calls))
            finally:
                release.set()
            old.result(timeout=3)
            self.app.root.update()
            self.assertEqual(self.win.rows.get_children(), ("2",))
            self.assertIn("第二题", self._text())

    def test_late_picture_cannot_replace_new_selection_or_another_folder(self):
        archive = self.app.journal.archive
        archive.save([("one", replace(self.report, question="延迟题")),
                      ("two", replace(self.report, question="当前题"))], [])
        other = type(archive)(self.home / "另一目录")
        other.save([("one", replace(self.report, question="另一目录的同编号题", images=()))], [])
        self._select(self.win.scope, 1)
        started, release = Event(), Event()
        fetch, threads = archive.get, []

        def slow(number):
            threads.append(get_ident())
            if number == 1:
                started.set()
                release.wait(4)
            return fetch(number)

        with patch.object(archive, "get", slow):
            try:
                self.win.rows.selection_set("1")
                self.win._select()
                self.assertTrue(started.wait(2))
                old = self.win._reads["detail"]
                self.assertTrue(self.win.export_button.instate(["disabled"]))
                self.assertFalse(self.win.view._slots)
                self.win.rows.selection_set("2")
                self.win._select()
                self._settle()
                self.assertTrue(self.win.export_button.instate(["!disabled"]))
                self.assertIn("当前题", self._text())
                self.folder.return_value = str(other.path.parent)
                self.win.folder_button.invoke()
                self._settle()
                self.assertEqual(self.win.current, 1)
                self.assertFalse(old.done())
                self.assertTrue(all(t != get_ident() for t in threads))
            finally:
                release.set()
            old.result(timeout=3)
            self.app.root.update()
            self.assertIn("另一目录的同编号题", self._text())
            self.assertFalse(self.win.view._slots)
            self.assertEqual(self.win._report(1), other.get(1))

    def test_clear_and_close_cancel_pending_reads(self):
        archive = self.app.journal.archive
        archive.save([("one", self.report)], [("line", "一条记录")])
        started, release = Event(), Event()
        fetch, threads = archive.list_messages, []

        def slow(*args, **kwargs):
            result = fetch(*args, **kwargs)
            threads.append(get_ident())
            if len(threads) == 1:
                started.set()
                release.wait(4)
            return result

        with patch.object(archive, "list_messages", slow):
            try:
                self.win.scope.current(1)
                self.win._switch()
                self.assertTrue(started.wait(2))
                old = self.win._reads["messages"]
                self.confirm.return_value = True
                self.win.clear_logs("local")
                self._finish()
                self.assertFalse(old.done())
                self.assertTrue(all(t != get_ident() for t in threads))
                self.assertEqual(self.win.msg_total, 0)
                self.assertFalse(self.win.rows.get_children())
                self.win.query.set("尚未执行的搜索")
                self._stop()
            finally:
                release.set()
            old.result(timeout=3)

    def test_read_error_hides_content_and_recovers_after_filter_or_selection_change(self):
        archive = self.app.journal.archive
        archive.save([("one", replace(self.report, question="第一题")),
                      ("two", replace(self.report, question="第二题"))], [])
        with patch.object(archive, "list_reports", side_effect=OSError("private-path")):
            self._select(self.win.scope, 1)
            self.assertIn("无法读取", self.win.status["text"])
            self.assertNotIn("private-path", self.win.status["text"])
            self.assertFalse(self.win._report(self.win.current))
        self._select(self.win.filter, 1)
        self.assertIn("第二题", self._text())
        self.assertNotIn("无法读取", self.win.status["text"])
        with patch.object(archive, "get", side_effect=ValueError("private-content")):
            self.win.rows.selection_set("1")
            self.win._select()
            self._settle()
            self.assertIn("读取该题失败", self.win.status["text"])
            self.assertNotIn("private-content", self.win.status["text"])
            self.assertFalse(self._text())
            self.assertTrue(self.win.export_button.instate(["disabled"]))
        self.win.rows.selection_set("2")
        self.win._select()
        self._settle()
        self.assertNotIn("读取该题失败", self.win.status["text"])
        self.assertIn("第二题", self._text())
