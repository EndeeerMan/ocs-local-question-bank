import base64
from html import escape
from html.parser import HTMLParser
from types import SimpleNamespace
import unittest

from report_html import render_html


def snapshot(**changes):
    fields = dict(started="2026-12-14 11:22:33", provider="演示网关", model="demo-vision",
                  protocol="genai", source="chat", status=200, upstream_status=201, elapsed=1.234,
                  question="单选题\n题干 [图片1]\nA. [图片2]\nB. 其他", request_json='{"input":"题目 & 图片"}',
                  answer="选择 A\n", ocs_answer="A", response_json='{"output_text":"A"}', images=(),
                  error="", usage="输入 112，输出 8", skipped=1, digest="a" * 64)
    return SimpleNamespace(**{**fields, **changes})


class Page(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.elements = []
        self.feed(document)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class ReportHTML(unittest.TestCase):
    def test_complete_standalone_report(self):
        pictures = tuple(SimpleNamespace(label=f"[图片{i}] 原图", mime=f"image/{kind}", data=bytes([i, 0, 255]))
                         for i, kind in enumerate(("png", "jpeg", "gif", "webp"), 1))
        report = snapshot(images=pictures)
        html = render_html(report)
        for text in (report.started, report.provider, report.model, report.usage, report.question, report.answer,
                     report.request_json, report.response_json, report.digest, "HTTP 200", "HTTP 201", "请求成功",
                     "OpenAI Chat Completions", "Google GenAI", "1.234 秒", "跳过 1 张"):
            self.assertIn(escape(text), html)
        self.assertIn(">A<", html)
        self.assertIn("Content-Security-Policy", html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("img-src data:", html)
        self.assertIn("width=device-width", html)
        self.assertIn("@media", html)
        page = Page(html)
        images = [attrs for tag, attrs in page.elements if tag == "img"]
        self.assertEqual(len(images), len(pictures))
        for image, picture in zip(images, pictures):
            self.assertIn(f"<figcaption>{picture.label}</figcaption>", html)
            self.assertEqual(image["alt"], picture.label)
            prefix, encoded = image["src"].split(",", 1)
            self.assertEqual(prefix, f"data:{picture.mime};base64")
            self.assertEqual(base64.b64decode(encoded, validate=True), picture.data)

    def test_failure_has_no_fake_answer_or_status(self):
        report = snapshot(source="anthropic", protocol="responses", status=502, upstream_status=None,
                          answer="", ocs_answer="", response_json="", usage="", digest="", error="连接失败")
        html = render_html(report)
        for text in ("请求失败", "连接失败", "HTTP 502", "Anthropic Messages", "OpenAI Responses"):
            self.assertIn(text, html)
        for text in ("HTTP None", "请求成功", "正确答案", "SHA-256", "<img", ">A<"):
            self.assertNotIn(text, html)

    def test_untrusted_text_and_unsupported_images(self):
        attack = """</title></pre><script>alert("x")</script><img src='https://example.test/' onerror="x"> &"""
        values = {name: attack for name, value in vars(snapshot()).items() if isinstance(value, str)}
        pictures = tuple(SimpleNamespace(label=attack, mime=mime, data=b"contents")
                         for mime in ("image/png", "image/svg+xml", 'image/png" onerror="x', "text/html"))
        html = render_html(snapshot(**values, images=pictures))
        self.assertIn(escape(attack), html)
        self.assertNotIn(attack, html)
        page = Page(html)
        self.assertEqual([tag for tag, _ in page.elements].count("img"), 1)
        for tag, attrs in page.elements:
            self.assertNotIn(tag, ("script", "link", "iframe", "object", "embed", "svg", "base", "form"))
            self.assertFalse(any(key.startswith("on") or key == "href" for key in attrs))
            if "src" in attrs:
                self.assertTrue(attrs["src"].startswith("data:image/png;base64,"))
