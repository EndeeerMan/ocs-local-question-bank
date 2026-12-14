"""模拟请求与本地临时统计库，不读取应用配置，不下载价格。"""
from dataclasses import replace
import gc
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ocs_proxy.ui_controls import configure
from ocs_proxy.usage import Usage, UsageStore, summarize
from ocs_proxy.ui_usage import UsageWindow, _metric


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.row = Usage(self.now, "A", "model", "OCS", 200, 1.5, 100, 10, 0, 110, .005)

    def test_partial_cost_prefers_returned_price_and_cache_is_weighted(self):
        estimate = Mock(side_effect=[.012, None])
        data = [self.row, replace(self.row, input_tokens=900, cached_tokens=800,
                                  total_tokens=910, cost_usd=None),
                Usage(self.now, "B", "m2", "测试", 429, 1)]
        result = summarize(data, self.now, estimate=estimate)
        self.assertEqual(estimate.call_count, 2)
        self.assertEqual(result.costs, [.005, .012, None])
        self.assertEqual(result.total.values, (.017, 3, 1020, .8))
        self.assertEqual(result.total.coverage, (2, 3, 2, 2))
        self.assertEqual(_metric(result.total, 0), "≈$0.017*")
        self.assertEqual(_metric(result.total, 1), "3")
        self.assertEqual(_metric(result.total, 2), "1,020*")
        self.assertEqual(_metric(result.total, 3), "80.0%*")
        self.assertEqual(result.by_provider[0][1].success, 2)
        self.assertEqual(result.by_model[1][1].values, (None, 1, None, None))

    def test_boundaries_filter_and_missing_data(self):
        rows = [self.row, replace(self.row, started=self.now-86400),
                replace(self.row, started=self.now-86401, provider="B", status=403),
                replace(self.row, started=self.now+1)]
        result = summarize(rows, self.now)
        self.assertEqual(result.total.requests, 2)
        self.assertEqual([b.requests for b in result.buckets], [1] + [0] * 22 + [1])
        for period, length in ((1, 7), (2, 30)):
            result = summarize(rows, self.now, period, "B", "model", 403)
            self.assertEqual(len(result.buckets), length)
            self.assertEqual(result.rows, [rows[2]])
            self.assertEqual(result.total.success, 0)
            self.assertEqual(result.total.values[3], 0)
            self.assertEqual(result.choices, (["A", "B"], ["model"], [200, 403]))
        result = summarize(rows, self.now, model="missing")
        self.assertEqual(result.total.values, (None, 0, None, None))
        self.assertEqual(_metric(result.total, 0), "—")

    def test_excessive_upstream_cost_never_creates_infinite_chart_coordinates(self):
        row = replace(self.row, cost_usd=1e308)
        data = summarize([row, row], self.now)
        self.assertIsNone(data.buckets[-1].values[0])
        self.assertEqual(_metric(data.total, 0), "—")
        self.assertEqual(data.total.requests, 2)


@unittest.skipUnless(sys.platform == "win32", "Windows 桌面")
class UsageWindowTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gc.collect)
        folder = Path(self.enterContext(TemporaryDirectory()))
        root = self.root = tk.Tk()
        root.withdraw()
        root.tk.call("tk", "scaling", 2.0)
        self.enterContext(patch.object(tk.Misc, "winfo_screenwidth", return_value=1366))
        self.enterContext(patch.object(tk.Misc, "winfo_screenheight", return_value=768))
        self.store = UsageStore(folder)
        self.addCleanup(self.store.close)
        self.addCleanup(root.destroy)
        self.app = SimpleNamespace(root=root, px=lambda n: round(n*1.5), usage=self.store,
                                   pricing=SimpleNamespace(cost=lambda _: .012, status="离线模拟",
                                                           details="示例来源", version=0))
        configure(root, self.app.px)
        self.row = Usage(time.time()-1, "A", "m", "API", 200, 1.2, 100, 3, 10, 103)

    def _open(self):
        self.win = win = UsageWindow(self.app)
        win.attributes("-alpha", 0)
        self._wait(lambda: win.summary is not None)
        return win

    def _wait(self, predicate):
        stop = time.monotonic() + 5
        while True:
            self.root.update()
            if predicate():
                return
            self.assertLess(time.monotonic(), stop)
            time.sleep(.01)

    def test_filter_chart_group_clear_and_cleanup(self):
        self.store.record(self.row)
        self.store.record(replace(self.row, provider="B", model="m2", status=500))
        win = self._open()
        self.assertEqual(win.metrics[0]["text"], "≈$0.024")
        self.assertEqual(len(win.tree.get_children()), 2)
        self.assertTrue(win.tree.bbox(win.tree.get_children()[0]))
        self.assertGreater(win.chart.winfo_height(), self.app.px(55))
        for control in (win.period, win.provider, win.model, win.status):
            self.assertTrue(control.winfo_ismapped())
            self.assertGreaterEqual(control.winfo_width(), control.winfo_reqwidth())
        self.assertEqual(win.successes["text"].split(), ["成功", "1"])
        self.assertEqual(win.failures["text"].split(), ["失败", "1"])
        win.metrics[3].invoke()
        self.assertEqual(win.metric, 3)
        win.chart.event_generate("<Motion>", x=win.chart.winfo_width()-8, y=5)
        self.assertIn("10.0%", win.detail["text"])
        self.assertEqual(win.chart.itemcget("bucket", "state"), "normal")
        win.chart.event_generate("<Leave>")
        self.assertEqual(win.chart.itemcget("bucket", "state"), "hidden")
        self.assertIn("整体命中率", win.detail["text"])
        win.tabs[1].invoke()
        self.assertEqual(win.tree["columns"][0], "服务商")
        win.provider.current(1)
        win.provider.event_generate("<<ComboboxSelected>>")
        self._wait(lambda: len(win.rows) == 1)
        self.assertEqual(win.rows[0].provider, "A")
        self.assertEqual(win.failures["text"], "")
        win.period.current(1)
        win.period.event_generate("<<ComboboxSelected>>")
        self._wait(lambda: len(win.summary.buckets) == 7)
        self.assertEqual(len(win.rows), 2)
        with patch("ocs_proxy.ui_usage.messagebox.askyesno", return_value=False):
            win.clear_btn.invoke()
            self.assertIsNone(win.clearing)
        with patch("ocs_proxy.ui_usage.messagebox.askyesno", return_value=True):
            win.clear_btn.invoke()
            self._wait(lambda: not win.rows)
        self.assertEqual(win.metrics[0]["text"], "—")
        self.assertEqual(win.successes["text"], "")
        self.assertFalse(win.chart.find_withtag("bucket"))
        timer = win.timer
        win.destroy()
        self.assertNotIn(timer, self.root.tk.call("after", "info"))

    def test_price_refresh_pagination_and_change_directory(self):
        win = self._open()
        # 将模拟的大页结果直接交给视图，避免反复写盘。
        win._show(summarize([self.row] * 110, time.time()))
        self.root.update()
        self.assertEqual(len(win.tree.get_children()), 100)
        self.assertTrue(win.tree.bbox(win.tree.get_children()[0]))
        win.tree.focus(win.tree.get_children()[0])
        with patch("ocs_proxy.ui_usage.messagebox.showinfo") as info:
            win._details(SimpleNamespace(keysym="Return"))
            self.assertIn("模型　m", info.call_args.args[1])
        win.next.invoke()
        self.assertEqual(len(win.tree.get_children()), 10)
        self.store.record(self.row)
        self._wait(lambda: len(win.rows) == 1)
        self.assertEqual(win.page, 0)
        self.app.pricing.cost = lambda _: .25
        self.app.pricing.version += 1
        self._wait(lambda: win.summary.costs == [.25])
        self.store.configure(self.store.directory / "empty")
        self._wait(lambda: not win.rows)
        self.assertEqual(win.summary.total.requests, 0)
