from dataclasses import replace
import gc
import json
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from ocs_proxy.questions import make_request
from ocs_proxy.report import QuestionTrace, ReportStore
from ocs_proxy.settings import Provider, Settings
from test_report_http import PNG, picture_question
from ocs_proxy.ui import App


def example():
    p = Provider(protocol="responses", model="vision")
    body, *_ = make_request(p, "chat", picture_question("chat"))
    trace = QuestionTrace("2026-01-01 10:01:20", {}, body, 200, {"output_text": "A"},
                          {"choices": [{"message": {"content": "A"}}]})
    return trace.finish(Settings([p]), "chat", 200, 1.2, "", 0)


class ReportStoreTests(unittest.TestCase):
    def test_fifo_size_cap_and_clear(self):
        item = example()
        for store in (ReportStore(limit=2), ReportStore(budget=2*item.size)):
            for _ in range(3):
                store.add(item)
            version, rows = store.snapshot()
            self.assertIsNone(store.snapshot(version))
            self.assertEqual([k for k, _ in rows], [3, 2])
            self.assertIsNone(store.get(1))
            store.clear()
            self.assertEqual(store.snapshot(version)[1], ())
            self.assertIsNone(store.get(2))
            store.add(item)
            self.assertEqual(store.get(4), item)

    def test_malformed_output_keeps_original_visible_text(self):
        trace = QuestionTrace("2026-01-01 10:01:20", {}, upstream_status=200,
                              raw_reply={"content": [{"type": "thinking", "thinking": "private"},
                                                     {"type": "text", "text": "partial"}]},
                              result={"error": {"code": 502}})
        r = trace.finish(Settings([Provider(protocol="anthropic")]), "chat", 502, .25, "模型未完整作答", 0)
        self.assertEqual(r.answer, "partial")
        self.assertEqual(r.ocs_answer, "")
        self.assertNotIn("private", r.response_json)


class LogWindowTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        # 在下一批 HTTP 工作线程启动之前，在主线程回收测试中的 Tk 根窗口。
        gc.collect()

    def setUp(self):
        try:
            root = tk.Tk()
        except tk.TclError as ex:
            self.skipTest(str(ex))
        root.withdraw()
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        # 默认目录可能已有真实历史，打开日志时会自动切换到本地记录。
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.app = App(root, Settings(log_directory=folder))
        self.addCleanup(self.app.journal.close)
        self.addCleanup(self.app.usage.close)
        self.app.logs()
        self.win = self.app.log_window
        self.win.withdraw()
        self.report = example()

    def test_live_filter_navigation_and_clear(self):
        win, app = self.win, self.app
        self.assertIsNone(win.current)
        app.reports.add(self.report)
        win._refresh()
        app.root.update_idletasks()
        self.assertEqual(win.current, 1)
        self.assertIn("题干 [图片1]", win.view.text.get("1.0", "end"))
        self.assertTrue(win.view._slots[0][1].photo)
        self.assertIn("vision", json.loads(win.request.get("1.0", "end"))["model"])
        self.assertIn("choices", json.loads(win.response.get("1.0", "end")))
        self.assertNotIn(PNG, win.request.get("1.0", "end"))
        app.reports.add(replace(self.report, question="第二题", error="连接失败", status=502))
        win._refresh()
        self.assertEqual(win.current, 1)
        win.filter.current(2)
        win._filter()
        self.assertEqual(win.current, 2)
        win.query.set("不匹配")
        self.assertIsNone(win.current)
        win.filter.current(0)
        win.query.set("看图判断")
        self.assertEqual(win.current, 1)
        with patch("ocs_proxy.ui_history.messagebox.askyesno", return_value=True):
            win.clear()
        self.assertIsNone(win.current)
        self.assertFalse(win.view._slots)
        self.assertFalse(win.request.get("1.0", "end-1c"))
        self.assertTrue(win.activity.get("1.0", "end-1c"))

    def test_export_selected_report_and_reopen(self):
        app, win = self.app, self.win
        app.reports.add(self.report)
        win._refresh()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.html"
            with patch("ocs_proxy.ui_history.filedialog.asksaveasfilename", return_value=str(path)):
                win.export_button.invoke()
            html = path.read_text(encoding="utf8")
            self.assertIn(PNG, html)
            self.assertIn("看图判断", html)
            self.assertIn("模型原文", html)
        win.destroy()
        app.logs()
        app.log_window.withdraw()
        self.assertEqual(app.log_window.current, 1)

    def test_warning_save_and_clear_reports_keeps_messages(self):
        app, win = self.app, self.win
        log = app.journal
        log.reports.limit = 5
        for _ in range(6):
            log.record_question(self.report)
        win._refresh()
        win._status()
        self.assertIn("保存本次", win.status["text"])
        self.assertIn("已淘汰 1 题", win.status["text"])
        self.assertFalse(log.archive.path.exists())
        win.save_button.invoke()
        self.assertTrue(win._action.result(timeout=5))
        win._status()
        self.assertFalse(log.capacity_warning())
        self.assertFalse(log.auto)
        self.assertEqual(log.archive.list_reports()[0], 5)
        with patch("ocs_proxy.ui_history.messagebox.askyesno", return_value=True):
            win.clear()
        self.assertEqual(log.evicted_questions, 0)
        self.assertNotIn("淘汰", win.status["text"])
        self.assertTrue(log.history)
        self.assertEqual(log.archive.list_reports()[0], 5)
