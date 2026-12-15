"""验证模型参数解析，以及通过本机代理和模拟服务商发出的请求。"""
import json
import unittest

from ocs_proxy.model_params import apply_model_params, parse_params
from ocs_proxy.questions import make_request
from ocs_proxy.settings import Provider
import test_native_ocs
import test_proxy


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


PARAMS = {
    protocol: {"temperature": 0.2, "top_p": 0.9, "max_tokens": 321}
    for protocol in ("chat", "responses", "genai")
}
PARAMS["anthropic"] = {"max_tokens": 321, "stop": ["END"]}
CASES = {
    "chat": (test_proxy.CHAT, test_proxy.QUESTION,
             {"temperature": 0.2, "top_p": 0.9, "max_completion_tokens": 321}),
    "responses": (test_proxy.RESP, {"input": "问题"},
                  {"temperature": 0.2, "top_p": 0.9, "max_output_tokens": 321}),
    "anthropic": (test_proxy.CLAUDE, test_proxy.QUESTION,
                  {"max_tokens": 321, "stop_sequences": ["END"]}),
    "genai": (test_proxy.GEMINI, {"contents": [{"role": "user", "parts": [{"text": "问题"}]}]},
              {"temperature": 0.2, "topP": 0.9, "maxOutputTokens": 321}),
}
PARAM_KEYS = {key for _, _, expected in CASES.values() for key in expected} | {"metadata", "thinkingConfig"}


def wrap(protocol, fields):
    return {"generationConfig": fields} if protocol == "genai" else fields


class ModelParamsHTTP(unittest.TestCase):
    def setUp(self):
        self.http = test_proxy.ProxyTests()
        self.addCleanup(self.http.doClassCleanups)
        self.http.setUpClass()
        self.http.setUp()

    def assert_sent(self, protocol, expected):
        self.assertEqual(len(self.http.up.received), 1)
        sent = self.http.up.received.pop()[2]
        params = sent["generationConfig"] if protocol == "genai" else sent
        self.assertEqual(PARAM_KEYS & params.keys(), PARAM_KEYS & expected.keys())
        for key, value in expected.items():
            self.assertEqual(params.get(key), value, key)
        self.assertNotIn("model_params", sent)
        self.assertNotIn("token_field", params)
        if protocol == "genai":
            self.assertFalse(PARAM_KEYS & sent.keys())

    def test_provider_switch_ocs_probe_and_native(self):
        for protocol, (path, body, expected) in CASES.items():
            with self.subTest(protocol=protocol):
                self.http.up.received.clear()
                # 同一份旧版 Chat 题库依次切换四个服务商。
                extra = {"thinkingConfig": {"thinkingBudget": 128}} if protocol == "genai" else {
                    "metadata": {"user_id": "test"}}
                values = {"stop_sequences": ["OTHER"], "temperature": 0, "top_p": 0.5, "topP": 0.5}
                override = {key: values.get(key, 50) for key in expected}
                provider = self.http.use(protocol, model_params=PARAMS,
                                         ocs_bodies={protocol: wrap(protocol, {**override, **extra})})
                self.http.up.reply = 200, test_native_ocs.reply(protocol, "A"), "application/json"
                self.assertEqual(self.http.call(body={**test_proxy.QUESTION, "model": "ocs-local"})[0], 200)
                self.assert_sent(protocol, {**expected, **extra})

                test_proxy.check_provider(provider, 5)
                self.assert_sent(protocol, expected)
                self.assertEqual(self.http.call(path, body)[0], 200)
                self.assert_sent(protocol, expected)
                self.assertEqual(self.http.call(path, {**body, **wrap(protocol, override)})[0], 200)
                self.assert_sent(protocol, override)

    def test_responses_limit_uses_the_selected_chat_gateway_field(self):
        for field in ("max_tokens", "max_completion_tokens"):
            self.http.use(model_params={"chat": {"max_tokens": 321, "token_field": field}})
            for options, expected in (({}, 321), ({"max_output_tokens": 73}, 73)):
                with self.subTest(field=field, options=options):
                    code, result = self.http.call(test_proxy.RESP, {"input": "问题", **options})
                    self.assertEqual(code, 200, result)
                    self.assert_sent("chat", {field: expected})

    def test_chat_legacy_limit_and_zero(self):
        self.http.use(model_params={"chat": {"temperature": 0, "max_tokens": 321, "token_field": "max_tokens"}})
        self.assertEqual(self.http.call()[0], 200)
        self.assert_sent("chat", {"temperature": 0, "max_tokens": 321})
        self.assertEqual(self.http.call(body={**test_proxy.QUESTION, "max_completion_tokens": 73})[0], 200)
        self.assert_sent("chat", {"temperature": 0, "max_completion_tokens": 73})
