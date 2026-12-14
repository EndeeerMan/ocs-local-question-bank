"""通过本机代理和模拟服务商，检查模型面板参数在实际请求中的优先级。"""
import unittest

import test_native_ocs
import test_proxy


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

    def test_chat_legacy_limit_and_zero(self):
        self.http.use(model_params={"chat": {"temperature": 0, "max_tokens": 321, "token_field": "max_tokens"}})
        self.assertEqual(self.http.call()[0], 200)
        self.assert_sent("chat", {"temperature": 0, "max_tokens": 321})
        self.assertEqual(self.http.call(body={**test_proxy.QUESTION, "max_completion_tokens": 73})[0], 200)
        self.assert_sent("chat", {"temperature": 0, "max_completion_tokens": 73})
