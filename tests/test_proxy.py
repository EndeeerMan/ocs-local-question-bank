"""真实回环 HTTP 测试。服务商、令牌和响应均由本文件提供。"""

import http.client
import json
import socket
import threading
import unittest
from unittest.mock import Mock, patch
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ocs_proxy.question_images import prepare_ocs_images
from ocs_proxy.proxy import Proxy, check_provider
from ocs_proxy.settings import Provider, Settings

CHAT = "/v1/chat/completions"
RESP = "/v1/responses"
CLAUDE = "/v1/messages"
GEMINI = "/v1beta/models/client:generateContent"
LOCAL = {"Authorization": "Bearer local-token"}
QUESTION = {"model": "client", "messages": [{"role": "user", "content": "问题"}]}
ANSWER = {"choices": [{"message": {"content": "答案"}}]}


class FakeProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.received.append((self.path, headers, body))
        status, reply, mime = self.server.reply
        if self.path.startswith("/hold/"):
            self.server.waiting.set()
            self.server.resume.wait(4)
        raw = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def loopback_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider)
        cls.base = f"http://127.0.0.1:{cls.up.server_port}"
        threading.Thread(target=cls.up.serve_forever, args=(0.05,), daemon=True).start()
        cls.addClassCleanup(cls.up.server_close)
        cls.addClassCleanup(cls.up.shutdown)
        cls.port = loopback_port()
        cls.logs = []
        cls.proxy = Proxy(cls.logs.append)
        cls.addClassCleanup(cls.proxy.stop)

    def setUp(self):
        self.up.received = []
        self.up.reply = 200, ANSWER, "application/json"
        self.use()

    def use(self, protocol="chat", **options):
        p = replace(Provider(protocol=protocol, model="fixed", url=self.base + "/gateway", key="up+secret"),
                    **options)
        self.proxy.apply(Settings([p], port=self.port, token="local-token", timeout=5))
        return p

    def call(self, path=CHAT, body=QUESTION, headers=LOCAL, method="POST"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            data = json.dumps(body).encode() if method == "POST" else None
            conn.request(method, path, data, {"Content-Type": "application/json", **headers})
            with conn.getresponse() as resp:
                raw = resp.read()
                mime = resp.getheader("Content-Type", "")
                return resp.status, json.loads(raw) if raw and "json" in mime else raw
        finally:
            conn.close()

    def test_four_native_routes_and_connection_check(self):
        cases = [
            ("chat", CHAT, QUESTION, LOCAL, "authorization", ANSWER),
            ("responses", RESP, {"input": "问题"}, {"x-api-key": "local-token"}, "authorization",
             {"output_text": "答案"}),
            ("anthropic", CLAUDE, {**QUESTION, "max_tokens": 30}, {"x-goog-api-key": "local-token"},
             "x-api-key", {"content": [{"type": "text", "text": "答案"}]}),
            ("genai", GEMINI, {"contents": [{"parts": [{"text": "问题"}]}]}, {}, "x-goog-api-key",
             {"candidates": [{"content": {"parts": [{"text": "答案"}]}}]}),
        ]
        for protocol, path, body, local, key, reply in cases:
            with self.subTest(protocol=protocol):
                p = self.use(protocol)
                self.up.reply = 200, reply, "application/json"
                url = path if local else path + "?key=local-token"
                self.assertEqual(self.call(url, body, local), (200, reply))
                sent_path, headers, sent = self.up.received[-1]
                self.assertEqual(sent_path, "/gateway" + path.replace("client", "fixed"))
                self.assertEqual(sent, body if protocol == "genai" else {**body, "model": "fixed"})
                self.assertEqual(headers[key], ("Bearer " if key == "authorization" else "") + "up+secret")
                self.assertNotIn("local-token", str(headers))
                if protocol == "anthropic":
                    self.assertEqual(headers["anthropic-version"], "2023-06-01")
                check_provider(p, 5)

    def test_reserved_model_cannot_start_or_contact_provider(self):
        p = replace(self.proxy.server.config.current, model="ocs-local")
        with self.assertRaisesRegex(ValueError, "模型名"):
            check_provider(p, 5)
        self.assertFalse(self.up.received)
        with self.assertRaisesRegex(ValueError, "模型名"):
            self.proxy.apply(replace(self.proxy.server.config, providers=[p]))
        self.assertEqual(self.proxy.server.config.current.model, "fixed")

    def test_custom_gateway(self):
        for auth in ("api-key", "query", "none"):
            self.use(url=self.base + "/deploy/{model}?ver=9", exact=True, auth=auth,
                     headers={"X-Team": "unit"}, model="")
            self.assertEqual(self.call()[0], 200)
            path, headers, body = self.up.received[-1]
            self.assertEqual(path, "/deploy/client?ver=9" + ("&key=up%2Bsecret" if auth == "query" else ""))
            self.assertEqual(headers.get("api-key"), "up+secret" if auth == "api-key" else None)
            self.assertEqual(headers["x-team"], "unit")
            self.assertNotIn("authorization", headers)
            self.assertEqual(body, QUESTION)

    def test_probes_and_local_rejections_never_forward(self):
        for path in (CHAT, RESP, CLAUDE, GEMINI):
            self.assertEqual(self.call(path + "?t=123", headers={}, method="HEAD"), (204, b""))
        self.assertEqual(self.call("/health", headers={}, method="GET"), (200, {"ok": True}))
        self.assertEqual(self.call(headers={})[0], 401)
        self.assertEqual(self.call(headers={**LOCAL, "Host": "other.invalid"})[0], 403)
        self.assertEqual(self.call(headers={**LOCAL, "Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.call(body=[])[0], 400)
        self.assertEqual(self.call("/invalid")[0], 404)
        self.assertEqual(self.call(CLAUDE)[0], 400)
        self.assertEqual(self.call(RESP, {"input": "问题", "stream": True})[0], 400)
        self.assertFalse(self.up.received)

    def test_rejected_large_body_returns_json_error_without_forwarding(self):
        # 数据超过套接字缓冲区，Windows 在提前关闭连接时可能丢弃错误响应。
        body = {"data": "x" * (512 * 1024)}
        for headers, expected in (({}, 401), ({**LOCAL, "Content-Type": "text/plain"}, 415)):
            with self.subTest(status=expected):
                status, reply = self.call(body=body, headers=headers)
                self.assertEqual((status, reply["error"]["code"]), (expected, expected))
        self.assertFalse(self.up.received)

    def test_short_body_is_rejected_even_if_the_received_json_is_valid(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        body = json.dumps(QUESTION).encode()
        conn.request("POST", CHAT, body, {**LOCAL, "Content-Type": "application/json",
                                         "Content-Length": str(len(body) + 1)})
        conn.sock.shutdown(socket.SHUT_WR)
        with conn.getresponse() as response:
            self.assertEqual(response.status, 400)
            self.assertEqual(json.loads(response.read())["error"]["code"], 400)
        self.assertFalse(self.up.received)

    def test_cross_protocol_images(self):
        url = "data:image/jpeg;base64,/9j/"
        self.use("anthropic")
        self.up.reply = 200, {"content": [{"type": "text", "text": "答案"}]}, "application/json"
        chat = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "图片"}, {"type": "image_url", "image_url": {"url": url}},
        ]}]}
        status, reply = self.call(CHAT, chat)
        self.assertEqual(status, 200)
        self.assertEqual(reply["choices"][0]["message"]["content"], "答案")
        sent = self.up.received[-1][2]["messages"][0]["content"]
        self.assertEqual(sent[1]["source"]["data"], "/9j/")
        self.use("genai")
        self.up.reply = 200, {"candidates": [{"content": {"parts": [{"text": "答案"}]}}]}, "application/json"
        data = {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": url}]}]}
        self.assertEqual(self.call(RESP, data)[1]["output_text"], "答案")
        self.assertEqual(self.up.received[-1][2]["contents"][0]["parts"][0]["inlineData"]["data"], "/9j/")

    def test_native_sse(self):
        events = 'data: {"text":"答案"}\n\ndata: [DONE]\n\n'.encode()
        self.up.reply = 200, events, "text/event-stream; charset=utf-8"
        self.assertEqual(self.call(CHAT, {**QUESTION, "stream": True}), (200, events))
        self.use("genai", model="")
        path = "/v1beta/models/client:streamGenerateContent"
        self.assertEqual(self.call(path, {"contents": []}), (200, events))
        sent, headers, _ = self.up.received[-1]
        self.assertEqual(sent, "/gateway" + path + "?alt=sse")
        self.assertEqual(headers["accept"], "text/event-stream")

    def test_ocs_remote_image_switches_with_provider(self):
        url = "https://example.test/signed.png"
        req = {"model": "ocs-local", "stream": False, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "图片"},
             {"type": "image_url", "image_url": {"url": url}}]}]}
        fetch = Mock(return_value=("image/png", b"\x89PNG\r\n\x1a\n" + bytes(8)))
        cases = [
            ("chat", ANSWER, "image_url"),
            ("responses", {"output_text": "答案"}, "input_image"),
            ("anthropic", {"content": [{"type": "text", "text": "答案"}]}, "media_type"),
            ("genai", {"candidates": [{"content": {"parts": [{"text": "答案"}]}}]}, "inlineData"),
        ]
        with patch("ocs_proxy.proxy.prepare_ocs_images", partial(prepare_ocs_images, fetch=fetch)):
            for protocol, result, marker in cases:
                with self.subTest(protocol=protocol):
                    self.use(protocol)
                    self.up.reply = 200, result, "application/json"
                    code, body = self.call(CHAT, req)
                    self.assertEqual(code, 200)
                    self.assertEqual(body["choices"][0]["message"]["content"], "答案")
                    sent = str(self.up.received[-1][2])
                    self.assertIn(marker, sent)
                    self.assertIn("iVBORw0KGgo", sent)
                    self.assertNotIn(url, sent)
                    self.assertNotIn("ocs-local", sent)
        self.assertEqual(fetch.call_count, 4)

    def test_upstream_errors_are_sanitized(self):
        for status, expected in ((401, 401), (429, 429), (302, 502), (200, 502)):
            self.up.reply = status, b"<html>up+secret</html>", "text/html"
            code, body = self.call()
            self.assertEqual(code, expected)
            self.assertEqual(body["error"]["code"], expected)
            self.assertNotIn("up+secret", str(body))
        self.assertNotIn("up+secret", str(self.logs))

    def test_summary_redacts_provider_name_before_delivery_to_the_ui(self):
        from queue import Queue
        # 响应发完后才写摘要。隔离回调，防止收到共享代理上一个请求的迟到日志。
        received = Queue()
        self.proxy = Proxy(received.put)
        self.addCleanup(self.proxy.stop)
        self.port = loopback_port()
        self.use(name="备用 up+secret", key="up+secret")
        self.assertEqual(self.call()[0], 200)
        message = received.get(timeout=3)
        self.assertTrue(message.startswith("200 "))
        self.assertIn("备用", message)
        self.assertNotIn("up+secret", message)

    def test_switch_during_request(self):
        self.up.waiting, self.up.resume = threading.Event(), threading.Event()
        self.use(url=self.base + "/hold")
        server = self.proxy.server
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.call)
            try:
                self.assertTrue(self.up.waiting.wait(3))
                self.use("responses")
                self.assertIs(self.proxy.server, server)
                self.up.reply = 200, {"output_text": "新回复"}, "application/json"
                self.assertEqual(self.call()[1]["choices"][0]["message"]["content"], "新回复")
            finally:
                self.up.resume.set()
            self.assertEqual(first.result(), (200, ANSWER))
