"""导出的 OCS 模板 → 本机代理 → 模拟服务商 → OCS 选项字母。"""
import base64
import json
import shutil
import unittest
from urllib.parse import urlsplit

from ocs_template import build_template
import test_native_ocs as native
import test_proxy


# 模拟 OCS 优化后的五张图片，用不同的内容检测错位和重复。
IMAGES = ["data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes([n]) * 8).decode()
          for n in range(1, 6)]


def image_url(protocol, part):
    if protocol == "chat":
        return part["image_url"]["url"]
    if protocol == "responses":
        return part["image_url"]
    if protocol == "anthropic":
        source = part["source"]
        return f"data:{source['media_type']};base64,{source['data']}"
    blob = part["inlineData"]
    return f"data:{blob['mimeType']};base64,{blob['data']}"


def compact(text):
    return "".join(text.split())


@unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行导出的 OCS 模板")
class QuestionImagesFlow(unittest.TestCase):
    def setUp(self):
        self.http = test_proxy.ProxyTests()
        self.addCleanup(self.http.doClassCleanups)
        self.http.setUpClass()
        self.http.setUp()

    def check_upstream(self, target, body, title, options, owners):
        field = {"responses": "input", "genai": "contents"}.get(target, "messages")
        user = body[field][-1]
        self.assertEqual(user["role"], "user")
        parts = user["parts" if target == "genai" else "content"]
        question = compact(parts[0]["text"])
        fragments = ["题干", title, *(f"{letter}. {value}" for letter, value in zip("ABCD", options))]
        offset = 0
        for fragment in fragments:
            text = compact(fragment)
            self.assertIn(text, question[offset:])
            offset = question.index(text, offset) + len(text)

        indexes = [i for i, part in enumerate(parts) if "text" not in part]
        self.assertEqual([image_url(target, parts[i]) for i in indexes], IMAGES)
        for number, (index, owner) in enumerate(zip(indexes, owners, strict=True), 1):
            self.assertGreater(index, 1)
            label = compact(parts[index - 1]["text"])
            self.assertIn(f"[图片{number}]", label)
            self.assertIn(compact(owner), label)

    def exercise(self, kind, title, options, owners, answer):
        env = {"type": kind, "suggestion_title": title, "suggestion_options": "\n".join(options), "images": IMAGES}
        for source in native.ROUTES:
            item, = json.loads(build_template(self.http.port, "local-token", source, "demo-model"))
            body, _ = native.run_wrapper(item, [], env)
            replies = []
            for target in native.ROUTES:
                with self.subTest(source=source, target=target):
                    self.http.use(target)
                    self.http.up.reply = 200, native.reply(target, answer), "application/json"
                    code, reply = self.http.call(urlsplit(item["url"]).path, body, item["headers"])
                    self.assertEqual(code, 200, reply)
                    replies.append(reply)
                    self.check_upstream(target, self.http.up.received[-1][2], title, options, owners)
            with self.subTest(source=source):
                _, decoded = native.run_wrapper(item, replies, env)
                self.assertEqual(decoded, [["", answer, {"ai": True}]] * len(native.ROUTES))

    def test_picture_only_single(self):
        self.exercise("single", " [图片1] ", [" [图片2] ", " [图片3] ", " [图片4] ", " [图片5] "],
                      ["题干", "选项 A", "选项 B", "选项 C", "选项 D"], "B")

    def test_mixed_multiple(self):
        self.exercise("multiple", "比较 [图片1] 和 [图片2]，选择相符的图形",
                      ["[图片3]", "都不相符", "旋转后 [图片4]", "[图片5]"],
                      ["题干", "题干", "选项 A", "选项 C", "选项 D"], "AC")
