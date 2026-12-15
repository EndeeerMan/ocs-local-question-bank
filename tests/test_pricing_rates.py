"""用合成定价页验证四家服务商的价格解析，不依赖网络或运行时缓存。"""
from datetime import datetime, timezone
from html import escape
import unittest
from unittest.mock import patch

from ocs_proxy.pricing import claude_rates, deepseek_rates, google_rates, openai_rates


class OfficialTables(unittest.TestCase):
    def test_grouped_standard_does_not_take_priority_pricing(self):
        source = """Standard

### Grouped Pricing Table data

| Category | Model | Input | Output | Cached input |
| --- | --- | --- | --- | --- |
| Codex | gpt-example | $2 | $8 | $0.20 |

Fast

### Grouped Pricing Table data

| Category | Model | Input | Output | Cached input |
| --- | --- | --- | --- | --- |
| Codex | gpt-example | $5 | $20 | $0.50 |
"""
        self.assertEqual(openai_rates(source)["gpt-example"], {"input": 2, "output": 8, "cached": 0.2})

    def test_openai_uses_standard_named_columns_and_shared_threshold(self):
        text = """
### Fast pricing data
| Model | Input | Output |
| --- | --- | --- |
| gpt-4o | $30 | $120 |

### Standard pricing data
| Model | Long context output | Short context output | Short context cached input | Long context input | Short context input | Long context cached input | Short context 30m write |
| --- | --- | --- | --- | --- | --- | --- | --- |
| gpt-6.3-astra | $42 | $27.10 | $0.135 | $7.80 | $2.70 | $0.27 | $4.20 |
| gpt-5.5-pro (<272K context length) | $95 | $60 | - | $25 | $15 | - | - |

| Model | Cached input | Output | Input |
| --- | --- | --- | --- |
| gpt-4o | $0.50 | $5 | $1 |
| gpt-no-cache | - | $7 | $2 |
| gpt-future (from Jan 2027) | $1 | $18 | $3 |

### Batch pricing data
| Model | Input | Output |
| --- | --- | --- |
| gpt-4o | $0.50 | $2.50 |
| batch-only | $1 | $1 |

Short context: ≤320K input tokens. Long context: >320K input tokens.
"""
        rates = openai_rates(text)
        self.assertEqual(set(rates), {"gpt-6.3-astra", "gpt-5.5-pro", "gpt-4o", "gpt-no-cache"})
        self.assertEqual(rates["gpt-6.3-astra"], {"input": 2.7, "output": 27.1, "cached": 0.135,
                         "threshold": 320000, "long": {"input": 7.8, "output": 42, "cached": 0.27}})
        self.assertEqual(rates["gpt-5.5-pro"], {"input": 15, "output": 60, "threshold": 272000,
                         "long": {"input": 25, "output": 95}})
        self.assertEqual(rates["gpt-4o"], {"input": 1, "output": 5, "cached": 0.5})
        self.assertEqual(rates["gpt-no-cache"], {"input": 2, "output": 7})

    def test_claude_tiers_footnotes_and_write_durations(self):
        rows = """
## Model pricing
| Model | Output tokens | 1h cache writes | Base input tokens | Cache hits and refreshes | 5m cache writes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Claude Sonnet 4.6 | $16 / MTok | $5 / MTok | $3 / MTok | $0.20 / MTok<sup>2</sup> | $4 / MTok |
| Claude Opus 5.5 | $18 / MTok | - | $4 / MTok<sup>3</sup> | - | - |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $2.50 / MTok | $1 / MTok | $0.50 / MTok | $0.05 / MTok | $0.625 / MTok |
| Claude Haiku 5.5 (for prompts up to 100,000 tokens) | $0.50 / MTok | $0.20 / MTok | $0.10 / MTok | $0.01 / MTok | $0.125 / MTok |
| Claude Opus 5.5 (starting 2027) | $15 / MTok | - | $3 / MTok | - | - |
| Claude Opus 4 ([retired](https://example.test)) | $15 / MTok | - | $3 / MTok | - | - |

### Fast mode pricing
| Model | Base input tokens | Output tokens |
| :--- | :--- | :--- |
| Claude Sonnet 4.6 | $9 / MTok | $90 / MTok |
"""
        rates = claude_rates(rows)
        self.assertEqual(set(rates), {"claude-opus-5-5", "claude-sonnet-4-6", "claude-haiku-5-5"})
        self.assertEqual(rates["claude-opus-5-5"], {"input": 4, "output": 18})
        self.assertEqual(rates["claude-sonnet-4-6"], {"input": 3, "output": 16, "cached": 0.2,
                         "write": 4, "write_1h": 5})
        self.assertEqual(rates["claude-haiku-5-5"], {"input": 0.1, "output": 0.5, "cached": 0.01,
                         "write": 0.125, "write_1h": 0.2, "threshold": 100000,
                         "long": {"input": 0.5, "output": 2.5, "cached": 0.05, "write": 0.625, "write_1h": 1}})

    def test_unknown_units_incomplete_tiers_and_broken_columns_are_skipped(self):
        self.assertEqual(openai_rates("""
### Standard pricing data
| Model | Input | Output |
| --- | --- | --- |
| gpt-a | $1 / 1K | $2 / 1K |
| gpt-b | $1 | - |
| gpt-c | $0.5 | $4 | $2 |

| Model | Short context input | Short context output | Long context input | Long context output |
| --- | --- | --- | --- | --- |
| gpt-d | $1 | $4 | $2 | $6 |
"""), {})
        self.assertEqual(claude_rates("""
## Model pricing
| Model | Base input tokens | Output tokens |
| --- | --- | --- |
| Claude Haiku 5.5 (for prompts up to 200,000 tokens) | $1 / MTok | $5 / MTok |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $2 / MTok | $10 / MTok |
"""), {})


def google_table(incoming, outgoing, cached="Not available", tier="Standard"):
    rows = [f'{{% tab title="{tier}" %}}\n{{% table %}}\n'
            '* Feature\n* Free Tier\n* Paid Tier, per 1M tokens in USD']
    for name, cell in (("Input price", incoming), ("Output price (including thinking tokens)", outgoing),
                       ("Context caching price", cached)):
        rows.append(f"  * {name}\n  * Free of charge\n  * {cell}")
    return "\n  ---\n".join(rows) + "\n{% /table %}\n{% /tab %}\n"


HEADER = '## Gemini Test {% id="gemini-test" %}\n'
DEEP = """
<table>
<tr><td colspan="3">MODEL</td><td>deepseek-flash<sup>(1)</sup></td><td>deepseek-test</td></tr>
<tr><td rowspan="6">PRICING</td><td rowspan="2">1M INPUT TOKENS<br>(CACHE HIT)</td>
<td>OFF-PEAK</td><td>$0.04</td><td>Unavailable</td></tr>
<tr><td>PEAK</td><td>$0.08</td><td>Unavailable</td></tr>
<tr><td rowspan="2">1M INPUT TOKENS<br>(CACHE MISS)</td><td>OFF-PEAK</td><td>$0.4</td><td>$0.8</td></tr>
<tr><td>PEAK</td><td>$0.7</td><td>$1.6</td></tr>
<tr><td rowspan="2">1M OUTPUT TOKENS</td><td>OFF-PEAK</td><td>$2</td><td>$3</td></tr>
<tr><td>PEAK</td><td>$4</td><td>$6</td></tr>
</table>
<p>Use <code>deepseek-flash</code>. The legacy names <code>deepseek-old</code> are billed at the Flash price.</p>
<p>Peak hours are 02:00 - 05:00 and 08:00 - 11:00 UTC, Monday through Friday.</p>
<table><tr><td>Search</td><td>$55</td></tr></table>
"""


class GoogleRatesTests(unittest.TestCase):
    def test_non_text_rows_do_not_replace_or_supply_text_rates(self):
        table = HEADER + google_table("$1", "$4", "$0.10")
        expected = {"gemini-test": {"input": 1, "output": 4, "cached": 0.1}}
        for medium in ("images", "Image", "videos", "audio"):
            with self.subTest(medium=medium):
                extra = "".join(f"  ---\n  * {name} price ({medium})\n  * Free of charge\n  * $120\n"
                                for name in ("Output", "Input", "Context caching"))
                self.assertEqual(google_rates(table.replace("{% /table %}", extra + "{% /table %}")), expected)
                self.assertEqual(google_rates(table.replace("including thinking tokens", medium)), {})
        self.assertEqual(google_rates(table.replace("including thinking tokens", "text / image")), expected)
        self.assertEqual(google_rates(HEADER + google_table("$1", "$99 (image context)")), {})

    def test_standard_text_only_and_html_entities(self):
        page = HEADER + google_table("$0.01", "$0.02", tier="Batch")
        page += google_table("$8 (audio)\n $0.22 (text / image / video)",
                             "$2.05 (text)\n $18 (video)", "$0.03\n $2 / 1,000,000 tokens per hour")
        page += google_table("$600", "$700", tier="Priority")
        self.assertEqual(google_rates(escape(page)),
                         {"gemini-test": {"input": 0.22, "output": 2.05, "cached": 0.03}})

    def test_short_long_and_only_declared_aliases(self):
        header = HEADER + "`gemini-demo` and `gemini-demo-tools`\n{% hr /%}\nSee `gemini-other`.\n"
        page = header + google_table("$1, prompts <= 128k tokens\n $3, prompts > 128k",
                                     "$4, prompts ≤ 128k tokens\n $9, prompts > 128k tokens",
                                     "$0.1, prompts <= 128k\n $0.3, prompts > 128k")
        rates = google_rates(page)
        self.assertEqual(set(rates), {"gemini-demo", "gemini-demo-tools"})
        self.assertEqual(rates["gemini-demo"], {"input": 1, "output": 4, "cached": 0.1, "threshold": 128000,
                                                "long": {"input": 3, "output": 9, "cached": 0.3}})
        self.assertEqual(google_rates(page.replace("$9, prompts > 128k", "$9, prompts > 64k")), {})

    def test_date_boundary(self):
        page = HEADER + google_table("$2 through January 31, 2027.\n $3 starting February 1, 2027.", "$7")
        with patch("ocs_proxy.pricing.datetime") as clock:
            for month, day, amount in ((1, 31, 2), (2, 1, 3)):
                clock.now.return_value = datetime(2027, month, day, tzinfo=timezone.utc)
                self.assertEqual(google_rates(page)["gemini-test"], {"input": amount, "output": 7})

    def test_no_guess_for_unsupported_prices(self):
        for page in ("", "## Missing", HEADER + google_table("$1", "$2", tier="Batch"),
                     HEADER + google_table("$2 (audio)", "$1 (text)"),
                     HEADER + google_table("$1", "$2 per image"),
                     HEADER + google_table("$1", "$2").replace("1M tokens", "1K tokens")):
            self.assertEqual(google_rates(page), {})


class DeepSeekRatesTests(unittest.TestCase):
    def test_prices_and_hours_come_from_table(self):
        rates = deepseek_rates(DEEP)
        self.assertEqual(rates["deepseek-flash"], {
            "input": 0.4, "output": 2, "cached": 0.04, "hours": [[2, 5], [8, 11]],
            "peak": {"input": 0.7, "output": 4, "cached": 0.08},
        })
        self.assertEqual(rates["deepseek-old"], rates["deepseek-flash"])
        self.assertNotIn("cached", rates["deepseek-test"])
        self.assertEqual(rates["deepseek-test"]["peak"], {"input": 1.6, "output": 6})

    def test_incomplete_and_non_utc_prices(self):
        for page in ("", DEEP.replace("UTC", "UTC+8"), DEEP.replace("02:00", "02:30"),
                     DEEP.replace("1M OUTPUT TOKENS", "1K OUTPUT TOKENS")):
            self.assertEqual(deepseek_rates(page), {})
        partial = deepseek_rates(DEEP.replace("$0.7", "N/A"))
        self.assertEqual(set(partial), {"deepseek-test"})


if __name__ == "__main__":
    unittest.main()
