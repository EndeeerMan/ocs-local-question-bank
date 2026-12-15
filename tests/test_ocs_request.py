import json
import unittest

from ocs_proxy.questions import default_body, format_reply, make_request, validate_template
from ocs_proxy.settings import Provider, PROTOCOLS

SAMPLE = {
    "messages": [
        {"role": "system", "content": "OLD-PROMPT"},
        {"role": "user", "content": [
            {"type": "text", "text": "completion\n___ 和 ___\n[图片1]"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AABB"}}
        ]}
    ],
    "ocs_context": {"type": "completion", "title": '___ 和 ___ "{{model}}"', "options": "文字\n[图片1]"}
}


class OCSRequestTests(unittest.TestCase):
    def test_full_template_is_typed_and_single_pass(self):
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                custom = default_body(protocol)
                custom["example"] = ["{{type}}", "{{blank_count}}", "{{options}}", "{{question}}", 0.8, False]
                p = Provider(model="local.model", protocol=protocol, ocs_prompt="阅读 {{title}}",
                             ocs_bodies={protocol: custom})
                body, blank, count, images = make_request(p, "chat", SAMPLE)
                self.assertEqual((blank, count, images), (True, 2, 1))
                self.assertEqual(body["example"], ["completion", "2", "文字\n[图片1]", "completion\n___ 和 ___\n[图片1]", 0.8, False])
                self.assertIn('阅读 ___ 和 ___ "{{model}}"', str(body))
                self.assertNotIn("OLD-PROMPT", str(body))
                self.assertIn("AABB", str(body))
                self.assertNotIn("ocs_context", body)
                self.assertNotIn("{{content}}", str(body))
                if protocol != "genai":
                    self.assertEqual(body["model"], "local.model")

    def test_legacy_chat_detects_completion_and_preserves_images(self):
        legacy = {"model": "ocs-local", "messages": SAMPLE["messages"]}
        p = Provider(protocol="anthropic", ocs_prompt="", ocs_bodies={"anthropic": {"max_tokens": 120}})
        body, blank, count, images = make_request(p, "chat", legacy)
        self.assertEqual((blank, count, images), (True, 2, 1))
        self.assertEqual(body["max_tokens"], 120)
        self.assertNotIn("system", body)
        self.assertEqual(body["messages"][0]["content"][-1]["source"]["data"], "AABB")

    def test_invalid_custom_templates_blocked(self):
        for custom in ([{}], {"model": "override"}, {"stream": True}, {"ocs_context": {}},
                       {"messages": [{"role": "user", "content": "丢失题目"}]}, {"n": float("nan")}):
            with self.subTest(custom=custom), self.assertRaises(ValueError):
                validate_template("chat", custom)

    def test_truncation_and_incomplete_data_not_accepted(self):
        with self.assertRaises(ValueError):
            format_reply({"output_text": "答案", "status": "incomplete"}, "chat", "responses", True, 2)
        with self.assertRaises(ValueError):
            format_reply({"choices": [{"message": {"content": '["1"]'}, "finish_reason": "length"}]},
                         "genai", "chat", True, 2)

    def test_completion_array_after_answer_prefix(self):
        for prefix in ("答案是：", "正确答案为 ", "**答案：** ", "**答案**："):
            with self.subTest(prefix=prefix):
                reply = format_reply({"output_text": prefix + '["甲","乙"]'}, "responses", "responses", True, 2)
                self.assertEqual(json.loads(reply["output_text"]), ["甲", "乙"])
                with self.assertRaisesRegex(ValueError, "JSON"):
                    format_reply({"output_text": prefix + '["甲",'}, "responses", "responses", True, 2)
        for raw in ("[1,,2]", '[null,"乙"'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "JSON"):
                format_reply({"output_text": raw}, "responses", "responses", True, 2)

    def test_bold_json_preserves_math_operators(self):
        for raw in ('**答案：["x**2","y"]**', '答案：**["x**2","y"]**', '**["x**2","y"]**'):
            with self.subTest(raw=raw):
                reply = format_reply({"output_text": raw}, "responses", "responses", True, 2)
                self.assertEqual(json.loads(reply["output_text"]), ["x**2", "y"])

    def test_unknown_completion_and_single_answer_with_punctuation(self):
        data = {"messages": [{"role": "user", "content": "unknown\n填空题 ___"}]}
        _, blank, count, _ = make_request(Provider(), "chat", data)
        self.assertEqual((blank, count), (True, 1))
        reply = format_reply({"output_text": "C#; Java"}, "chat", "responses", blank, count)
        self.assertEqual(json.loads(reply["choices"][0]["message"]["content"]), ["C#; Java"])
