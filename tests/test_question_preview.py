"""在不创建 Tk 窗口、不联网的情况下核验预览生成的请求。"""
import unittest
from unittest.mock import patch

from ocs_proxy.settings import PROTOCOLS, Provider
from ocs_proxy.ui import App


IMAGE_COUNTS = {"single": 5, "multiple": 3, "completion": 1, "short_answer": 1}
SAMPLES = ["iVBORw0KGgo=", "/9j/4A==", "/9j/4Q==", "/9j/4g==", "/9j/4w=="]


class QuestionPreviewTests(unittest.TestCase):
    def test_default_is_single(self):
        provider = Provider()
        self.assertEqual(App._sample_request(provider), App._sample_request(provider, "single"))

    @patch("ocs_proxy.ui.make_request", return_value=({}, False, None, 0))
    def test_sample_matches_ocs_input(self, build):
        for kind, count in IMAGE_COUNTS.items():
            with self.subTest(kind=kind):
                App._sample_request(Provider(), kind)
                provider, source, sample = build.call_args.args
                self.assertEqual((provider.model, source), ("MODEL", "chat"))
                context = sample["ocs_context"]
                self.assertEqual(context["type"], kind)
                title, options = context["title"], context["options"]
                self.assertEqual(bool(options), kind in ("single", "multiple"))
                self.assertIn("[图片1]", title)
                if kind == "single":
                    self.assertEqual(options.splitlines(), ["[图片2]", "[图片3]", "[图片4]", "[图片5]"])
                elif kind == "multiple":
                    rows = options.splitlines()
                    self.assertEqual(len(rows), 4)
                    self.assertNotRegex(options, r"(?m)^[A-D]\.")
                    self.assertNotIn("[图片", rows[0] + rows[2])
                    self.assertRegex(rows[1], r"\S+ \[图片2\]")
                    self.assertRegex(rows[3], r"\S+ \[图片3\]")
                elif kind == "completion":
                    self.assertEqual(title, "图中有 ___ 个圆和 ___ 个三角形。[图片1]")
                content = sample["messages"][0]["content"]
                question = "\n".join(filter(None, (kind, title, options)))
                self.assertEqual(content[0], {"type": "text", "text": question})
                self.assertEqual(len(content), 1 + 2 * count)
                for index in range(1, count + 1):
                    marker = f"[图片{index}]"
                    self.assertEqual(question.count(marker), 1)
                    self.assertEqual(content[2 * index - 1], {"type": "text", "text": marker})
                    url = content[2 * index]["image_url"]["url"]
                    self.assertTrue(url.startswith("data:image/"))
                    self.assertEqual(url.split(",")[1], SAMPLES[index - 1])

    def test_render_with_real_request_builder(self):
        for protocol in PROTOCOLS:
            p = Provider(protocol=protocol, model="demo", ocs_bodies={protocol: {"example": "{{blank_count}}"}})
            for kind, count in IMAGE_COUNTS.items():
                with self.subTest(protocol=protocol, kind=kind):
                    body = App._sample_request(p, kind)
                    self.assertNotIn("ocs_context", body)
                    if kind == "completion":
                        self.assertEqual(body["example"], "2")
                    field = {"responses": "input", "genai": "contents"}.get(protocol, "messages")
                    parts = body[field][-1]["parts" if protocol == "genai" else "content"]
                    images = [part for part in parts if "text" not in part]
                    self.assertEqual(len(images), count)
                    for index, image in enumerate(images):
                        self.assertIn(SAMPLES[index], str(image))
