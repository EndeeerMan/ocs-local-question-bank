"""Execute exported OCS field and response handlers offline, using synthetic data."""

import json
import shutil
import subprocess
import unittest

from ocs_proxy.template import build_template


ROUTES = {
    "chat": ("/v1/chat/completions", "authorization", "Bearer test-token"),
    "responses": ("/v1/responses", "authorization", "Bearer test-token"),
    "anthropic": ("/v1/messages", "x-api-key", "test-token"),
    "genai": ("/v1beta/models/demo-model:generateContent", "x-goog-api-key", "test-token"),
}
URL = "https://cdn.example/option.png?x=1&y=2"
JPEG = "/9j/AA=="
INLINE = "data:image/jpeg;base64," + JPEG


def reply(protocol, text, truncated=False):
    if protocol == "chat":
        return {"choices": [{"message": {"content": text}, "finish_reason": "length" if truncated else "stop"}]}
    if protocol == "responses":
        return {"status": "incomplete" if truncated else "completed", "output": [
            {"type": "reasoning", "summary": [{"text": "隐藏"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}]}
    if protocol == "anthropic":
        return {"stop_reason": "max_tokens" if truncated else "end_turn", "content": [
            {"type": "thinking", "thinking": "隐藏"}, {"type": "text", "text": text}]}
    return {"candidates": [{"finishReason": "MAX_TOKENS" if truncated else "STOP",
                            "content": {"parts": [{"thought": True, "text": "隐藏"}, {"text": text}]}}]}


def run_wrapper(item, replies, env=None):
    if env is None:
        env = {"suggestion_title": "题干 [图片1]", "images": ["data:image/png;base64," + JPEG],
               "options": "A " + URL, "type": "single"}
    script = """
      const [item, env, replies] = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
      const body = {};
      for (const [k, v] of Object.entries(item.data)) body[k] = v?.handler ? Function(v.handler)()(env) : v;
      const handle = Function(item.handler)();
      process.stdout.write(JSON.stringify([body, replies.map(r => handle(r))]));
    """
    result = subprocess.run(["node", "-e", script], input=json.dumps([item, env, replies]),
                            capture_output=True, encoding="utf-8", timeout=10, check=True)
    return json.loads(result.stdout)


class NativeOCS(unittest.TestCase):
    def test_protocol_routes_and_optional_local_auth(self):
        for protocol, (path, key, value) in ROUTES.items():
            for token in ("", "test-token"):
                with self.subTest(protocol=protocol, auth=bool(token)):
                    item, = json.loads(build_template(8312, token, protocol, "demo-model"))
                    self.assertEqual(item["url"], "http://127.0.0.1:8312" + path)
                    self.assertEqual((item["method"], item["type"], item["responseType"]),
                                     ("post", "GM_xmlhttpRequest", "json"))
                    headers = {k.lower(): v for k, v in item.get("headers", {}).items()}
                    auth = {k: headers[k] for k in ("authorization", "x-api-key", "x-goog-api-key") if k in headers}
                    self.assertEqual(auth, {key: value} if token else {})
                    if protocol == "genai":
                        self.assertEqual(headers["x-ocs-proxy"], "1")
                    self.assertNotIn("test-token", json.dumps(item["data"]))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行 OCS JavaScript 解析器")
    def test_native_content_and_answer_filters(self):
        for protocol in ROUTES:
            with self.subTest(protocol=protocol):
                item, = json.loads(build_template(8312, "", protocol, "demo-model"))
                replies = [reply(protocol, s) for s in (" A\n", " \n", "<img src=x>", URL)]
                replies.extend([reply(protocol, "A", truncated=True), {**reply(protocol, "A"), "error": {}}, {}])
                body, answers = run_wrapper(item, replies)
                self.assertEqual(answers, [["", "A", {"ai": True}]] + [None] * 6)
                self.assertFalse(body.get("stream"))
                self.assertFalse({"system", "instructions", "systemInstruction"} & body.keys())
                field = {"responses": "input", "genai": "contents"}.get(protocol, "messages")
                user, = body[field]
                self.assertEqual(user["role"], "user")
                parts = user["parts" if protocol == "genai" else "content"]
                context = body["ocs_context"]
                self.assertEqual(context, {"type": "single", "title": "题干 [图片1]", "options": "A  [图片2] "})
                self.assertEqual(parts[0]["text"], "\n".join(context[k] for k in ("type", "title", "options")))
                if protocol == "genai":
                    self.assertNotIn("model", body)
                    self.assertEqual([p["inlineData"] for p in parts if "inlineData" in p],
                                     [{"mimeType": "image/jpeg", "data": JPEG}])
                    self.assertEqual([p["fileData"]["fileUri"] for p in parts if "fileData" in p], [URL])
                    continue
                self.assertEqual(body["model"], "ocs-local")
                self.assertEqual(parts[0]["type"], "input_text" if protocol == "responses" else "text")
                if protocol == "anthropic":
                    self.assertEqual(body["max_tokens"], 4096)
                    self.assertEqual([p["source"] for p in parts if p["type"] == "image"], [
                        {"type": "base64", "media_type": "image/jpeg", "data": JPEG},
                        {"type": "url", "url": URL}])
                else:
                    kind = "input_image" if protocol == "responses" else "image_url"
                    images = [p["image_url"] for p in parts if p["type"] == kind]
                    self.assertEqual(images, [INLINE, URL] if protocol == "responses"
                                     else [{"url": INLINE}, {"url": URL}])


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
        item, = json.loads(build_template(8000, ""))
        if field == "answer":
            return run_wrapper(item, cases)[1]
        return [run_wrapper(item, [], env)[0][field] for env in cases]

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
        cases = [reply("chat", value) for value in (" AC\n", "", None)]
        cases.extend([reply("chat", "A", truncated=True), reply("chat", "<img src=x>"),
                      reply("chat", "https://cdn.example/a.jpg"), {"error": {}}])
        answers = self.run_js("answer", *cases)
        self.assertEqual(answers, [["", "AC", {"ai": True}]] + [None] * 6)
