"""小型合成定价页，特意改变列顺序、价格和上下文分界。"""
import unittest

from pricing_core import claude_rates, openai_rates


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
