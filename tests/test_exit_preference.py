"""退出询问与自动保存相互独立。配置和历史文件只使用临时目录。"""
from dataclasses import replace
import gc
import json
from pathlib import Path
from queue import Queue
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

from ocs_proxy.history import LogSession
from ocs_proxy.transport import Activity
from ocs_proxy.settings import Provider, Settings, _protect, load, save
from test_log_window import example
from ocs_proxy.ui import App


class ExitPreference(unittest.TestCase):
    def test_default_and_strict_boolean(self):
        self.assertIs(Settings().ask_save_logs_on_exit, True)
        for value in (0, 1, None, "false", [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Settings(ask_save_logs_on_exit=value).validate()

    @unittest.skipUnless(sys.platform == "win32", "旧版 Windows 加密配置")
    def test_upgrade_keeps_old_auto_mode_and_does_not_rewrite(self):
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / "legacy.dpapi"
        for auto in (False, True):
            raw = _protect(json.dumps({"providers": [], "auto_save_logs": auto}).encode())
            path.write_bytes(raw)
            self.assertEqual(load(path), Settings(auto_save_logs=auto, ask_save_logs_on_exit=True))
            self.assertEqual(path.read_bytes(), raw)
        path.write_bytes(_protect(b'{"providers":[],"ask_save_logs_on_exit":"false"}'))
        with self.assertRaises(ValueError):
            load(path)

    @unittest.skipUnless(sys.platform == "win32", "本地设置与 Windows 加密配置")
    def test_settings_switch_persists_across_reopening_and_cancel_is_ignored(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        path = home / "test.dpapi"
        self.enterContext(patch("ocs_proxy.ui.HOME", home))
        self.enterContext(patch("ocs_proxy.ui.save", side_effect=lambda config: save(config, path)))
        errors = self.enterContext(patch("ocs_proxy.ui.messagebox.showerror"))
        initial = Settings(log_directory=str(home / "logs"), auto_save_logs=True, ocs_retries=3)
        save(initial, path)
        for expected in (True, False):
            root = tk.Tk()
            root.withdraw()
            app = App(root, load(path))
            dialog = switch = None
            try:
                for cancel in (True, False):
                    app.local_settings()
                    dialog = root.grab_current()
                    switch = next(w for w in dialog.winfo_children()
                                  if isinstance(w, ttk.Checkbutton) and "退出" in w["text"])
                    self.assertEqual(switch.instate(["selected"]), expected)
                    switch.invoke()
                    if cancel:
                        dialog.destroy()
                        self.assertEqual(load(path), app.config)
                        self.assertIs(app.config.ask_save_logs_on_exit, expected)
                        continue
                    next(w for w in dialog.winfo_children()
                         if isinstance(w, ttk.Button) and w["text"] == "保存设置").invoke()
                    self.assertEqual(app.config, replace(initial, ask_save_logs_on_exit=not expected))
                    self.assertEqual(load(path), app.config)
                    self.assertTrue(app.journal.auto)
            finally:
                app.journal.close()
                app.usage.close()
                for timer in root.tk.call("after", "info"):
                    root.after_cancel(timer)
                root.destroy()
                del app, root, dialog, switch
                gc.collect()
        errors.assert_not_called()


class ExitBehavior(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        app = self.app = App.__new__(App)
        app.config = Settings(log_directory=directory)
        app.journal = LogSession(app.config)
        self.addCleanup(app.journal.close)
        self.archive = app.journal.archive
        self.report = example()
        app._closing = False
        app.root, app.last, app.proxy, app.usage = Mock(), Mock(), Mock(), Mock()
        app.proxy.activity = Activity()
        app.events = Queue()
        app.original = Provider()
        app._provider = Mock(return_value=app.original)
        self.ask = self.enterContext(patch("ocs_proxy.ui.messagebox.askyesnocancel", return_value=None))
        self.discard = self.enterContext(patch("ocs_proxy.ui.messagebox.askyesno", return_value=False))
        self.error = self.enterContext(patch("ocs_proxy.ui.messagebox.showerror"))

    def configure(self, ask, auto=False):
        self.app.config = replace(self.app.config, ask_save_logs_on_exit=ask, auto_save_logs=auto)
        self.app.journal.configure(self.app.config)

    def settle(self):
        # 驱动真实退出回调，允许后台 SQLite 写入完成，不运行可见窗口或真实服务。
        timer = self.app.root.after
        deadline = time.monotonic() + 5
        while timer.called:
            self.assertLess(time.monotonic(), deadline)
            _, callback, *args = timer.call_args.args
            timer.reset_mock()
            time.sleep(0.01)
            callback(*args)

    def assert_closed(self):
        self.app.proxy.stop.assert_called_once()
        self.assertTrue(self.app.journal.closed)
        self.app.usage.close.assert_called_once()
        self.app.root.destroy.assert_called_once()
        self.error.assert_not_called()

    def test_no_pending_questions_does_not_prompt(self):
        self.app.journal.record_message("仅有运行记录")
        self.app.close()
        self.ask.assert_not_called()
        self.assert_closed()

    def test_wait_for_last_request_before_asking_to_save(self):
        active = self.app.proxy.activity
        self.assertTrue(active.enter())
        self.ask.return_value = True
        self.app.close()
        self.assertFalse(active.enter())
        self.app.root.destroy.assert_not_called()
        self.app.journal.record_question(self.report)
        self.app.events.put("本次请求处理完成")
        active.leave()
        self.settle()
        self.assertEqual(self.ask.call_count, 2)
        self.assertEqual(self.archive.get(1), self.report)
        self.assertIn("本次请求处理完成", self.archive.list_messages()[1][0])
        self.assert_closed()

    def test_cancel_exit_resumes_accepting_requests(self):
        active = self.app.proxy.activity
        self.assertTrue(active.enter())
        self.app.close()
        self.assertFalse(self.app._closing)
        self.assertTrue(active.enter())
        active.leave()
        active.leave()
        self.app.close()
        self.assert_closed()

    def test_wait_can_be_interrupted(self):
        active = self.app.proxy.activity
        self.assertTrue(active.enter())
        self.ask.side_effect = [True, False]
        self.app.close()
        self.app.root.after.reset_mock()
        self.app._wait_requests(0)
        self.assert_closed()
        active.leave()

    def test_new_edits_during_wait_are_not_discarded(self):
        active = self.app.proxy.activity
        self.assertTrue(active.enter())
        self.ask.return_value = True
        self.app.close()
        self.app._provider.return_value = replace(self.app.original, name="新编辑")
        active.leave()
        self.settle()
        self.assertFalse(self.app._closing)
        self.app.root.destroy.assert_not_called()
        self.discard.assert_called_once()
        self.assertTrue(active.enter())
        active.leave()

    def test_default_cancel_preserves_report_then_yes_waits_and_saves_once(self):
        self.app.journal.record_question(self.report)
        self.app.close()
        self.ask.assert_called_once()
        self.assertFalse(self.app._closing)
        self.app.proxy.stop.assert_not_called()
        self.assertEqual(self.app.journal.unsaved_questions(), 1)
        self.assertFalse(self.archive.path.exists())
        self.ask.return_value = True
        self.app.close()
        self.app.root.destroy.assert_not_called()
        self.settle()
        self.assertEqual(self.ask.call_count, 2)
        self.assertEqual(self.archive.list_reports()[0], 1)
        self.assertEqual(self.archive.get(1), self.report)
        self.assert_closed()

    def test_no_discards_only_unsaved_reports(self):
        self.app.journal.record_question(self.report)
        self.assertTrue(self.app.journal.save().result(timeout=5))
        self.app.journal.record_question(replace(self.report, answer="未保存"))
        self.ask.return_value = False
        self.app.close()
        self.ask.assert_called_once()
        self.assert_closed()
        self.assertEqual(self.archive.list_reports()[0], 1)
        self.assertEqual(self.archive.get(1), self.report)

    def test_disabled_in_manual_mode_quits_directly_without_writing(self):
        self.configure(False)
        self.app.journal.record_question(self.report)
        self.app.close()
        self.ask.assert_not_called()
        self.app.root.after.assert_not_called()
        self.assertFalse(self.archive.path.exists())
        self.assert_closed()

    def test_disabled_in_auto_mode_waits_for_pending_write(self):
        self.configure(False, auto=True)
        started, release = Event(), Event()
        save_report = self.archive.save

        def wait_then_save(*args):
            started.set()
            release.wait(5)
            return save_report(*args)

        with patch.object(self.archive, "save", side_effect=wait_then_save):
            self.app.journal.record_question(self.report)
            try:
                self.assertTrue(started.wait(2))
                self.app.close()
                self.app.root.after.assert_called_once()
                self.app.root.destroy.assert_not_called()
            finally:
                release.set()
            self.settle()
        self.ask.assert_not_called()
        self.assert_closed()
        self.assertEqual(self.archive.get(1), self.report)

    def test_enabled_in_auto_mode_does_not_ask_again_for_saved_reports(self):
        self.configure(True, auto=True)
        self.app.journal.record_question(self.report)
        self.app.close()
        self.settle()
        self.ask.assert_not_called()
        self.assert_closed()
        self.assertEqual(self.archive.get(1), self.report)

    def test_disabled_still_confirms_unsaved_provider_changes(self):
        self.configure(False)
        self.app.journal.record_question(self.report)
        self.app._provider.return_value = replace(self.app.original, name="尚未保存")
        self.app.close()
        self.discard.assert_called_once()
        self.assertFalse(self.app._closing)
        self.app.proxy.stop.assert_not_called()
        self.app.root.destroy.assert_not_called()
        self.discard.return_value = True
        self.app.close()
        self.assertEqual(self.discard.call_count, 2)
        self.ask.assert_not_called()
        self.assert_closed()

    def test_failed_save_keeps_session_open(self):
        self.ask.return_value = True
        self.app.journal.record_question(self.report)
        with patch.object(self.archive, "save", side_effect=OSError("模拟写入失败")):
            self.app.close()
            self.settle()
        self.error.assert_called_once()
        self.assertFalse(self.app._closing)
        self.app.root.destroy.assert_not_called()
        self.assertEqual(self.app.journal.unsaved_questions(), 1)
