import json
import unittest

from model_params import apply_model_params, parse_params
from ocs_request import make_request
from settings import Provider


def provider(protocol, **params):
    return Provider(protocol=protocol, model="vision", auth="none", model_params={protocol: params})


class ModelParams(unittest.TestCase):
    def test_blank_and_zero_values(self):
        self.assertEqual(parse_params("chat", {"temperature": " ", "top_p": ""}), {})
        self.assertEqual(parse_params("chat", {
            "temperature": "0", "top_p": "0.85", "seed": "0", "stop": "END\n\\n\\n",
            "presence_penalty": "-1.5", "frequency_penalty": "0",
        }), {"temperature": 0, "top_p": 0.85, "seed": 0, "stop": ["END", "\n\n"],
             "presence_penalty": -1.5, "frequency_penalty": 0})
        self.assertEqual(parse_params("genai", {"thinking_budget": "-1"}), {"thinking_budget": -1})

    def test_errors(self):
        for proto, values in [
            ("chat", {"max_tokens": "0"}), ("responses", {"top_p": "1.1"}),
            ("anthropic", {"temperature": "1.2"}), ("genai", {"seed": "1.3"}),
            ("chat", {"temperature": "NaN"}), ("genai", {"temperature": "inf"}),
            ("chat", {"frequency_penalty": "-3"}), ("responses", {"reasoning_effort": "bogus"}),
            ("chat", {"token_field": "max_tokens"}), ("anthropic", {"thinking": "enabled"}),
            ("anthropic", {"thinking": "adaptive", "budget_tokens": "2048"}),
            ("genai", {"thinking_budget": "0", "thinking_level": "LOW"}),
            ("chat", {"stop": "a\nb\nc\nd\ne"}),
        ]:
            with self.subTest(proto=proto, values=values), self.assertRaises(ValueError):
                parse_params(proto, values)
        with self.assertRaises(ValueError):
            provider("anthropic", thinking="enabled", budget_tokens=4096).validate()

    def test_responses_nested_and_detail(self):
        p = provider("responses", reasoning_effort="low", verbosity="medium",
                     detail="original", truncation="auto")
        body = {"reasoning": {"summary": "auto"}, "text": {"format": {"type": "text"}},
                "input": [{"content": [{"type": "input_text", "text": "a"},
                                       {"type": "input_image", "file_id": "file1"}]}]}
        apply_model_params(p, body)
        self.assertEqual(body["reasoning"], {"effort": "low", "summary": "auto"})
        self.assertEqual(body["text"], {"verbosity": "medium", "format": {"type": "text"}})
        self.assertEqual(body["truncation"], "auto")
        self.assertEqual(body["input"][0]["content"][1]["detail"], "original")
        self.assertNotIn("detail", body["input"][0]["content"][0])

    def test_chat_native_image_and_ocs_precedence(self):
        p = provider("chat", detail="high", reasoning_effort="none", verbosity="low")
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA", "detail": "low"}}
        body = {"messages": [{"role": "user", "content": [image]}]}
        apply_model_params(p, body, override=False)
        self.assertEqual(image["image_url"]["detail"], "low")
        self.assertEqual(body["reasoning_effort"], "none")
        sent, *_ = make_request(p, "chat", body)
        self.assertEqual(sent["messages"][-1]["content"][0]["image_url"]["detail"], "high")
        self.assertEqual(sent["verbosity"], "low")

    def test_genai_nesting_and_conflicting_modes(self):
        p = provider("genai", thinking_level="LOW", top_k=12, seed=0, frequency_penalty=0.3)
        body = {"generationConfig": {"thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False}}}
        apply_model_params(p, body)
        self.assertEqual(body["generationConfig"], {"topK": 12, "seed": 0, "frequencyPenalty": 0.3,
                         "thinkingConfig": {"thinkingLevel": "LOW", "includeThoughts": False}})
        native = {"generation_config": {"top_k": 22, "thinking_config": {"thinking_budget": 0}}}
        apply_model_params(p, native, override=False)
        self.assertEqual(native["generation_config"]["top_k"], 22)
        self.assertEqual(native["generation_config"]["thinking_config"], {"thinking_budget": 0})
        self.assertNotIn("generationConfig", native)

    def test_anthropic_thinking_and_compatibility(self):
        p = provider("anthropic", thinking="enabled", budget_tokens=2048, max_tokens=4096, top_k=21)
        body = {}
        apply_model_params(p, body)
        self.assertEqual(body["thinking"], {"type": "enabled", "budget_tokens": 2048})
        self.assertEqual(body["top_k"], 21)
        p = provider("anthropic", thinking="adaptive", reasoning_effort="high")
        apply_model_params(p, body)
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertEqual(body["output_config"], {"effort": "high"})
        self.assertNotIn("model_params", json.dumps(body))
