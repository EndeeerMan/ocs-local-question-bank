import json
import shutil
import subprocess
import unittest

from ocs_template import build_template


class OCSTemplate(unittest.TestCase):
    def test_local_chat_contract(self):
        item, = json.loads(build_template(8088, "local-token"))
        self.assertEqual(item["url"], "http://127.0.0.1:8088/v1/chat/completions")
        self.assertEqual(item["headers"], {"Authorization": "Bearer local-token"})
        self.assertEqual(item["method"], "post")
        self.assertEqual(item["type"], "GM_xmlhttpRequest")
        self.assertEqual(item["responseType"], "json")
        self.assertIs(item["data"]["stream"], False)
        self.assertEqual(item["data"]["model"], "ocs-local")
        self.assertEqual(json.loads(build_template(8000, ""))[0]["headers"], {})
        with self.assertRaises(ValueError):
            build_template(8000, "token\r\nmore")
        with self.assertRaises(ValueError):
            build_template(65536, "")


@unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行 OCS JavaScript 解析器")
class OCSHandlers(unittest.TestCase):
    def run_js(self, field, *cases):
        # Match OCS's Function(handler)()(env) invocation, entirely offline.
        item, = json.loads(build_template(8000, ""))
        source = item["handler"] if field == "answer" else item["data"]["messages"]["handler"]
        script = """
          const [source, cases] = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
          const handle = Function(source)();
          process.stdout.write(JSON.stringify(cases.map(c => handle(c))));
        """
        result = subprocess.run(["node", "-e", script], input=json.dumps([source, cases]),
                                capture_output=True, encoding="utf-8", timeout=10, check=True)
        return json.loads(result.stdout)

    def test_optimized_and_plain(self):
        png = "data:image/png;base64,iVBORw0KGgo="
        images = [png, "data:image/png;base64,/9j/AA==", png]
        plain, optimized = self.run_js(
            "messages", {"title": "题干", "options": "甲\n乙", "images": []},
            {"title": "原题", "options": "原选项", "images": images,
             "suggestion_title": "[图片1]", "suggestion_options": "[图片2]\n[图片3]"})
        self.assertEqual(plain[-1]["content"], [{"type": "text", "text": "题干\n甲\n乙"}])
        parts = optimized[-1]["content"]
        self.assertEqual(parts[0]["text"], "[图片1]\n[图片2]\n[图片3]")
        self.assertEqual([p["image_url"]["url"] for p in parts if p["type"] == "image_url"],
                         [png, "data:image/jpeg;base64,/9j/AA==", png])

    def test_remote_order_deduplication_and_query(self):
        a = "https://cdn.example/a.PNG?x=1&y=2"
        b = "http://cdn.example/b.webp"
        messages, = self.run_js("messages", {
            "title": f"题干{a}，参见 https://example.org/?link=a.png",
            "options": f"甲（{b}）\n乙 {a}\n丙 https://example.org/a.jpg.html",
        })
        parts = messages[-1]["content"]
        self.assertEqual([p["image_url"]["url"] for p in parts if p["type"] == "image_url"], [a, b])
        self.assertEqual(parts[0]["text"].count("[图片1]"), 2)
        self.assertIn("[图片2]", parts[0]["text"])
        self.assertNotIn("x=1", parts[0]["text"])
        self.assertIn("a.jpg.html", parts[0]["text"])

    def test_mixed_optimized_and_extensionless_images(self):
        link = "https://p.ananas.chaoxing.com/star3/origin/abc123?param=ok"
        inline = "data:image/png;base64,iVBORw0KGgo="
        messages, = self.run_js("messages", {
            "suggestion_title": "题干 [图片1]", "images": [inline], "options": "A " + link
        })
        content = messages[-1]["content"]
        self.assertIn("A  [图片2]", content[0]["text"])
        self.assertEqual([p["image_url"]["url"] for p in content if p["type"] == "image_url"],
                         [inline, link])

    def test_answer(self):
        def response(content, finish="stop"):
            return {"choices": [{"message": {"content": content}, "finish_reason": finish}]}
        answers = self.run_js("answer", response(" AC\n"), response(""), response(None),
                              response("A", "length"), response("<img src=x>"),
                              response("https://cdn.example/a.jpg"), {"error": {}})
        self.assertEqual(answers, [["", "AC", {"ai": True}]] + [None] * 6)
