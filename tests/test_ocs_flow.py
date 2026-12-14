"""Exported OCS handlers → local HTTP proxy → switched fake providers → OCS."""

from functools import partial
import json
import shutil
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from images import prepare_images
from ocs_template import build_template
import test_native_ocs as native
import test_proxy


@unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行导出的 OCS 模板")
class OCSFlow(unittest.TestCase):
    def test_exported_templates_after_switching(self):
        http = test_proxy.ProxyTests()
        self.addCleanup(http.doClassCleanups)
        http.setUpClass()
        http.setUp()
        fetch = Mock(return_value=("image/png", b"\x89PNG\r\n\x1a\n" + bytes(8)))
        cases = [
            ("single", "A " + native.URL + "\nB 其他", "A", "A"),
            ("completion", "", "1. 春天\n2. 秋天", '["春天","秋天"]'),
        ]
        with patch("proxy.prepare_images", partial(prepare_images, fetch=fetch)):
            for source in native.ROUTES:
                item, = json.loads(build_template(http.port, "local-token", source, "demo-model"))
                for kind, options, text, expected in cases:
                    title = "选择 [图片1]" if options else "请填写 __ 和 __ [图片1] " + native.URL
                    env = {"type": kind, "suggestion_title": title, "options": options, "images": [native.INLINE]}
                    body, _ = native.run_wrapper(item, [], env)
                    replies = []
                    for target, (path, _, _) in native.ROUTES.items():
                        with self.subTest(source=source, target=target, kind=kind):
                            overlay = {"temperature": 0.1}
                            if target == "genai":
                                overlay = {"generationConfig": overlay}
                            http.use(target, ocs_prompt="测试{{type}}", ocs_bodies={target: overlay})
                            http.up.reply = 200, native.reply(target, text), "application/json"
                            code, reply = http.call(urlsplit(item["url"]).path, body, item["headers"])
                            self.assertEqual(code, 200, reply)
                            replies.append(reply)
                            sent_path, headers, sent = http.up.received[-1]
                            self.assertEqual(sent_path, "/gateway" + path.replace("demo-model", "fixed"))
                            self.assertNotIn("local-token", str(headers))
                            self.assertNotIn("ocs_context", sent)
                            self.assertEqual(sent.get("generationConfig", sent)["temperature"], 0.1)
                            for value in ("测试" + kind, native.JPEG, "iVBORw0KGgo"):
                                self.assertIn(value, str(sent))
                            self.assertNotIn(native.URL, str(sent))
                    with self.subTest(source=source, kind=kind):
                        _, answers = native.run_wrapper(item, replies, env)
                        self.assertEqual(answers, [["", expected, {"ai": True}]] * len(native.ROUTES))
        self.assertEqual(fetch.call_count, len(native.ROUTES) ** 2 * len(cases))
