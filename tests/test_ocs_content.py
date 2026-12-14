"""检查 OCS 最后一条用户消息的跨协议转换与小图增强。"""
import base64
import copy
from io import BytesIO
import unittest
from unittest.mock import patch

from ocs_proxy.content import Image, MAX_INPUT_BYTES, improve_small_image, user_content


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


def encoded(image, fmt="PNG", **options):
    buf = BytesIO()
    image.save(buf, fmt, **options)
    return buf.getvalue()


@unittest.skipUnless(Image, "需要 Pillow 测试低分辨率题图")
class Clarity(unittest.TestCase):
    def test_subpixel_strokes_and_color_annotation(self):
        # 模拟带 RGB 子像素抗锯齿的细笔画。放大后每个符号仍是单独的暗区。
        rgb = Image.new("RGB", (180, 34), "white")
        for x in (15, 23, 31, 90, 98):
            rgb.paste((255, 173, 96), (x, 7, x + 1, 14))
            rgb.paste("black", (x + 1, 7, x + 2, 14))
            rgb.paste((96, 173, 255), (x + 2, 7, x + 3, 14))
        with Image.open(BytesIO(improve_small_image(encoded(rgb)))) as result:
            self.assertEqual((result.mode, result.size), ("L", (540, 102)))
            row = [result.getpixel((x, 30)) < 110 for x in range(540)]
            count = lambda line: sum(b and not a for a, b in zip(line, line[1:]))
            self.assertEqual((count(row[:180]), count(row[180:])), (3, 2))
        rgb.paste("red", (105, 7, 107, 15))
        with Image.open(BytesIO(improve_small_image(encoded(rgb)))) as result:
            self.assertEqual(result.mode, "RGB")
            self.assertEqual(result.getpixel((317, 30)), (255, 0, 0))

    def test_alpha_and_jpeg_geometry(self):
        for mode, bg, fmt, size, factor in (
            ("RGBA", (0, 0, 0, 0), "PNG", (185, 30), 3),
            ("RGB", "white", "JPEG", (300, 119), 2),
        ):
            image = Image.new(mode, size, bg)
            image.paste("black", (0, 5, 7, 11))
            image.paste("black", (size[0] - 7, 5, size[0], 11))
            with Image.open(BytesIO(improve_small_image(encoded(image, fmt)))) as result:
                self.assertEqual(result.format, "PNG")
                self.assertEqual(result.size, (size[0] * factor, size[1] * factor))
                gray = result.convert("L")
                self.assertGreater(gray.getpixel((90, 2)), 240)
                self.assertLess(gray.getpixel((0, 8 * factor)), 50)
                self.assertLess(gray.getpixel((gray.width - 1, 8 * factor)), 50)

    def test_unsupported_blank_large_or_animated(self):
        photo = Image.new("RGB", (120, 30), "orange")
        large = Image.new("RGB", (1300, 500), "white")
        large.paste("black", (50, 5, 160, 60))
        blank = Image.new("RGB", (120, 30), "white")
        animation = encoded(blank, "GIF", save_all=True, append_images=[photo])
        for raw in (b"invalid", encoded(photo), encoded(large), encoded(blank), animation,
                    encoded(large)[:45], b"X" * (MAX_INPUT_BYTES + 1)):
            self.assertIsNone(improve_small_image(raw))

    def test_no_pillow_or_not_enough_room_keeps_both_originals(self):
        pic = Image.new("RGB", (80, 40), "white")
        pic.paste("black", (4, 5, 21, 20))
        raw = encoded(pic)
        self.assertGreater(len(improve_small_image(raw)), len(raw))
        url = "data:image/png;base64," + base64.b64encode(raw).decode()
        parts = [{"type": "input_image", "image_url": url, "detail": "high"}] * 2
        payload = {"input": [{"role": "user", "content": parts}]}
        for context in (patch("ocs_proxy.content.Image", None), patch("ocs_proxy.content.MAX_TOTAL_BYTES", 2 * len(raw) + 1)):
            with context:
                self.assertEqual(user_content(payload, "responses", "responses"), parts)


if __name__ == "__main__":
    unittest.main()
