"""最小化的结构样例，不依赖网络、账户或运行时缓存。"""
from datetime import datetime, timezone
from html import escape
import unittest
from unittest.mock import patch

from pricing_extra import deepseek_rates, google_rates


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
        with patch("pricing_extra.datetime") as clock:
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
