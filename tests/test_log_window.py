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

    def test_review_filter_and_summary_keep_original_question(self):
        app, win = self.app, self.win
        for changes in ({}, {"warnings": "模糊字形"}, {"skipped": 2},
                        {"warnings": "模糊字形", "status": 502, "error": "连接超时"}):
            app.reports.add(replace(self.report, **changes))
        win._refresh()
        self.assertEqual([label["text"].strip() for label in win.counts.values()],
                         ["正常  1", "需核对  2", "失败  1"])
        self.assertIn("失败", win.badge["text"])
        self.assertTrue(win.view.text.tag_ranges("error"))
        win.filter.set("需核对")
        win._filter()
        self.assertEqual(win.rows.get_children(), ("3", "2"))
        self.assertIn("需核对", win.badge["text"])
        self.assertIn("有 2 张图片未发送", win.view.text.get("1.0", "end"))
        win.query.set("模糊字形")
        self.assertEqual(win.current, 2)
        self.assertIn("review", win.rows.item("2", "tags"))
        self.assertIn("看图判断", win.rows.set("2", "title"))
        self.assertNotIn("【单选题】", win.rows.set("2", "title"))
        self.assertIn(self.report.question, win.view.text.get("1.0", "end"))
        self.assertTrue(win.view.text.tag_ranges("warning"))
        win.query.set("")
        win.filter.set("成功")
        win._filter()
        self.assertEqual(win.rows.get_children(), ("3", "2", "1"))

    def test_list_preserves_viewport_and_measures_only_new_entries(self):
        win, app = self.win, self.app
        win.attributes("-alpha", 0)
        win.deiconify()
        for n in range(200):
            app.reports.add(replace(self.report, question=f"题号 {n}", images=()))
        win._refresh()
        app.root.update()
        tree = win.rows
        tree.yview_moveto(.48)
        app.root.update()
        top = tree.get_children()[round(tree.yview()[0] * 200)]
        app.reports.add(replace(self.report, question="【〔待核字〕】需要保留的内容"))
        with patch.object(win, "_row_values", wraps=win._row_values) as measure:
            win._refresh()
            measure.assert_called_once_with("201")
        app.root.update()
        self.assertEqual(tree.get_children()[round(tree.yview()[0] * 200)], top)
        self.assertEqual(win.current, 200)
        self.assertIn("〔待核字〕", tree.set("201", "title"))
        self.assertFalse(tree.exists("1"))
        for box in (win.filter, win.scope):
            box.event_generate("<MouseWheel>", delta=-120)
            self.assertEqual(box.current(), 0)
        self.assertFalse(win.local)

    def test_activity_scroll_selection_and_original_text_survive_eviction(self):
        win, app = self.win, self.app
        win.attributes("-alpha", 0)
        win.deiconify()
        win.pages.select(1)
        for i in range(200):
            app.history.append(f"消息 {i}" if i else "首条\n跨行消息")
        win._messages()
        app.root.update()
        text = win.activity
        text.yview_moveto(.4)
        text.tag_add("sel", "86.0", "86.end")
        app.root.update()
        first = text.get("@0,0 linestart", "@0,0 lineend")
        selected = text.get("sel.first", "sel.last")
        for status, dropped in ((200, 0), (200, 1), (502, 0)):
            app.history.append(f"2026-12-01 10:20:00    {status}   chat → 模拟站点    1.23 s    转换 2 · 跳过 {dropped}")
        win._messages()
        app.root.update()
        self.assertEqual(text.get("@0,0 linestart", "@0,0 lineend"), first)
        self.assertEqual(text.get("sel.first", "sel.last"), selected)
        self.assertEqual(text.get("1.0", "end-1c"), "\n".join(app.history))
        for tag in ("ok", "failed", "review", "stamp", "time"):
            self.assertTrue(text.tag_ranges(tag), tag)
        win.latest.invoke()
        app.root.update()
        app.history.append("最新消息")
        win._messages()
        app.root.update()
        self.assertEqual(text.yview()[1], 1)
        self.assertEqual(text["state"], "disabled")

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
