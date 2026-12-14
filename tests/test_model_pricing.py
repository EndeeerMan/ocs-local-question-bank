"""官方定价的离线刷新与费用换算。下载器与缓存均隔离。"""
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ocs_proxy import pricing as model_pricing
from ocs_proxy.usage import Usage


BASE = {"input": 2, "output": 8}
ENTRY = {"source": "OpenAI", "time": 1_700_000_000, "rate": BASE}
ROW = Usage(1_700_000_000, "示例服务", "gpt-demo", "ocs", 200, 0.25, 1_000_000, 0)


class PricingTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "model-prices.json"
        self.enterContext(patch.object(model_pricing, "SOURCES", {
            "OpenAI": ("https://example.invalid/a", json.loads),
            "Claude": ("https://example.invalid/b", json.loads),
        }))

    def refresh(self, a=None, b=None):
        def download(url):
            value = {"https://example.invalid/a": a, "https://example.invalid/b": b}[url]
            if value is None:
                raise TimeoutError("offline")
            return value if isinstance(value, str) else json.dumps(value)

        with patch.object(model_pricing, "_download", side_effect=download) as get, \
                patch("threading.excepthook") as unhandled:
            pricing = model_pricing.Pricing(self.path)
            worker = pricing.start()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            unhandled.assert_not_called()
            self.assertEqual(get.call_count, 2)
            self.assertGreater(pricing.version, 0)
            return pricing

    def cache(self, models):
        self.path.write_text(json.dumps({"version": 1, "models": models}), encoding="utf-8")

    def test_restart_and_partial_refresh_keep_previous_models(self):
        old = self.refresh({"gpt-demo": BASE, "gpt-old": BASE},
                           {"claude-test-1": {"input": 3, "output": 4}})
        self.assertEqual(old.cost(ROW), 2)
        self.assertIn("已更新", old.status)
        original = self.path.read_bytes()
        self.assertEqual(set(json.loads(original)["models"]), {"gpt-demo", "gpt-old", "claude-test-1"})
        offline = self.refresh()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIn("沿用", offline.details)
        self.assertEqual(offline.cost(ROW), 2)
        other = replace(ROW, model="claude-test-1")
        updated = self.refresh({"gpt-demo": {"input": 7, "output": 8}}, "<html>changed</html>")
        self.assertEqual(updated.cost(ROW), 7)
        self.assertEqual(updated.cost(other), 3)
        self.assertIn("沿用", updated.status)
        restarted = self.refresh()
        self.assertEqual(restarted.cost(ROW), 7)
        self.assertEqual(restarted.cost(other), 3)
        self.assertEqual(restarted.cost(replace(ROW, model="gpt-old")), 2)

    def test_readonly_destination_keeps_file_and_uses_new_prices_in_memory(self):
        self.cache({"gpt-demo": ENTRY})
        original = self.path.read_bytes()
        with patch.object(model_pricing.os, "replace", side_effect=PermissionError("private path")):
            prices = self.refresh({"gpt-demo": {"input": 11, "output": 30}})
        self.assertEqual(prices.cost(ROW), 11)
        self.assertIn("失败", prices.status)
        self.assertNotIn("private", prices.status)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.refresh().cost(ROW), 2)

    def test_invalid_cache_is_not_a_price_and_can_recover(self):
        for content in (b"\xff", b"{", b"[]", b'{"version":1,"models":[]}',
                        json.dumps({"version": 99, "models": {"gpt-demo": ENTRY}}).encode()):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                self.assertIsNone(self.refresh().cost(ROW))
                self.assertEqual(self.path.read_bytes(), content)
        self.assertEqual(self.refresh({"gpt-demo": BASE}).cost(ROW), 2)

    def test_invalid_entries_do_not_hide_following_prices(self):
        self.cache({
            "broken-source": dict(ENTRY, source=[]),
            "broken-time": dict(ENTRY, time=True),
            "broken-price": dict(ENTRY, rate=dict(BASE, input=-3)),
            "broken-peak": dict(ENTRY, rate=dict(BASE, peak=BASE, hours=[[4, 1]])),
            "broken-limit": dict(ENTRY, rate=dict(BASE, threshold=100)),
            "gpt-demo": ENTRY,
        })
        prices = self.refresh()
        self.assertEqual(prices.cost(ROW), 2)
        for item in ("source", "time", "price", "peak", "limit"):
            self.assertIsNone(prices.cost(replace(ROW, model="broken-" + item)))

    def test_nonfinite_extra_cache_data_cannot_block_valid_update(self):
        self.cache({"tainted": dict(ENTRY, rate=dict(BASE, unknown=float("nan")))})
        updated = self.refresh({"gpt-demo": BASE})
        self.assertEqual(updated.cost(ROW), 2)
        self.assertNotIn(b"NaN", self.path.read_bytes())
        self.assertEqual(self.refresh().cost(ROW), 2)

    def test_long_threshold_uses_total_input_and_correct_cache_price(self):
        price = dict(BASE, cached=0.5, threshold=200_000, long={"input": 4, "output": 17, "cached": 1})
        prices = self.refresh({"gemini-sample": price})
        short = replace(ROW, model="models/gemini-sample", input_tokens=200_000,
                        cached_tokens=100_000, output_tokens=10_000)
        self.assertAlmostEqual(prices.cost(short), 0.33)
        self.assertAlmostEqual(prices.cost(replace(short, input_tokens=200_001)), 0.670004)

    def test_anthropic_read_write_and_hour_are_disjoint(self):
        price = {"input": 2, "output": 10, "cached": 0.2, "write": 3, "write_1h": 5}
        prices = self.refresh(b={"claude-test-4-5": price})
        row = replace(ROW, model="anthropic/claude-test-4.5-20261214", protocol="anthropic",
                      output_tokens=40_000, cached_tokens=300_000, cache_write_tokens=200_000,
                      cache_write_1h_tokens=50_000)
        self.assertAlmostEqual(prices.cost(row), 1.0 + 0.4 + 0.06 + 0.45 + 0.25)
        self.assertIsNone(prices.cost(replace(row, cache_write_1h_tokens=200_001)))
        self.assertIsNone(prices.cost(replace(row, cached_tokens=800_001)))

    def test_utc_weekdays_and_half_open_peak_hours(self):
        price = dict(BASE, peak={"input": 4, "output": 16}, hours=[[1, 4], [6, 10]])
        prices = self.refresh({"deepseek-test": price})
        for day, hour, expected in ((14, 0, 2), (14, 1, 4), (14, 4, 2), (14, 6, 4),
                                    (14, 9, 4), (14, 10, 2), (19, 1, 2), (20, 6, 2)):
            with self.subTest(day=day, hour=hour):
                utc = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
                row = replace(ROW, model="deepseek-test", started=utc.timestamp())
                self.assertEqual(prices.cost(row), expected)

    def test_explicit_cost_precedes_estimates_and_unknowns_stay_unknown(self):
        prices = self.refresh({"gpt-demo": BASE})
        self.assertEqual(prices.cost(replace(ROW, model=" OpenAI/GPT-DEMO-2026-12-14 ")), 2)
        self.assertEqual(prices.cost(replace(ROW, cost_usd=0)), 0)
        self.assertEqual(prices.cost(replace(ROW, model="private", input_tokens=None, cost_usd=1.25)), 1.25)
        for change in ({"model": "private/gpt-demo"}, {"model": "gpt-demo-extended"},
                       {"input_tokens": None}, {"output_tokens": None}, {"cached_tokens": 1},
                       {"cache_write_tokens": 1}):
            self.assertIsNone(prices.cost(replace(ROW, **change)))


if __name__ == "__main__":
    unittest.main()
