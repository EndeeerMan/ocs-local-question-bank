"""Execute exported OCS field and response handlers offline, using synthetic data."""

import json
import shutil
import subprocess
import unittest

from ocs_template import build_template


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
