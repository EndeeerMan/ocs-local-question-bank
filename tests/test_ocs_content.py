import copy
import unittest

from ocs_content import user_content


URL = "data:image/jpeg;base64,/9j/AA=="
IMAGES = {
    "chat": {"type": "image_url", "image_url": {"url": URL}},
    "responses": {"type": "input_image", "image_url": URL},
    "anthropic": {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "/9j/AA=="}},
    "genai": {"inlineData": {"mimeType": "image/jpeg", "data": "/9j/AA=="}},
}


def parts(protocol):
    def text(s):
        if protocol == "genai":
            return {"text": s}
        return {"type": "input_text" if protocol == "responses" else "text", "text": s}
    return [text("题目\n"), IMAGES[protocol], text("选项")]


def request(protocol, content):
    field = {"responses": "input", "genai": "contents"}.get(protocol, "messages")
    key = "parts" if protocol == "genai" else "content"
    return {field: [
        {"role": "system", key: "旧提示词"},
        {"role": "user", key: "旧题目"},
        {"role": "user", key: content},
        {"role": "model" if protocol == "genai" else "assistant", key: "历史答复"},
    ]}


class OCSContent(unittest.TestCase):
    def test_all_protocol_pairs_last_user_only(self):
        for source in IMAGES:
            for target in IMAGES:
                with self.subTest(source=source, target=target):
                    payload = request(source, parts(source))
                    before = copy.deepcopy(payload)
                    self.assertEqual(user_content(payload, source, target), parts(target))
                    self.assertEqual(payload, before)

    def test_plain_text_and_image_only(self):
        expected = [{"text": "题目"}]
        for source in ("chat", "anthropic", "responses"):
            self.assertEqual(user_content(request(source, "题目"), source, "genai"), expected)
        self.assertEqual(user_content({"input": "题目"}, "responses", "genai"), expected)
        for source in IMAGES:
            self.assertEqual(user_content(request(source, [IMAGES[source]]), source, "chat"), [IMAGES["chat"]])
        gemini = {"contents": {"role": "user", "parts": [
            {"text": "  "}, {"inline_data": {"mime_type": "image/jpeg", "data": "/9j/AA=="}}]}}
        self.assertEqual(user_content(gemini, "genai", "responses"), [IMAGES["responses"]])

    def test_detail_and_extra_fields(self):
        part = {"type": "image_url", "image_url": {"url": URL, "detail": "high"}, "extra": "旧字段"}
        result = user_content(request("chat", [part]), "chat", "responses")
        self.assertEqual(result, [{**IMAGES["responses"], "detail": "high"}])

    def test_bad_or_empty_last_message_does_not_fall_back_or_leak(self):
        secret = "private-example"
        cases = [
            ("chat", {"messages": [{"role": "system", "content": secret}]}),
            ("chat", request("chat", [])),
            ("chat", request("chat", None)),
            ("chat", request("chat", "\n  ")),
            ("chat", request("chat", [secret])),
            ("chat", request("chat", [{"type": "text", "text": [secret]}])),
            ("chat", request("chat", [{"type": "image_url", "image_url": {"url": "https://" + secret}}])),
            ("responses", request("responses", [{"type": "input_image", "file_id": secret}])),
            ("anthropic", request("anthropic", [{"type": "image", "source": {"type": "url", "url": secret}}])),
            ("genai", request("genai", [{"inlineData": {"mimeType": "image/png", "data": secret}}])),
            ("genai", request("genai", [{"inlineData": {"mimeType": "text/plain", "data": "/9j/"}}])),
            (secret, {}),
        ]
        for source, payload in cases:
            with self.subTest(source=source, payload=payload), self.assertRaises(ValueError) as caught:
                user_content(payload, source, "chat")
            self.assertNotIn(secret, str(caught.exception))
            self.assertRegex(str(caught.exception), "[一-鿿]")
        with self.assertRaises(ValueError):
            user_content(request("chat", "题目"), "chat", secret)


if __name__ == "__main__":
    unittest.main()
