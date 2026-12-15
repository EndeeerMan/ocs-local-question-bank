import json
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from ocs_proxy.model_catalog import list_models
from ocs_proxy.proxy import ProxyError
from ocs_proxy.settings import Provider


class CatalogHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        status, value = self.server.reply
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/must-not-follow?key=dummy-secret")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class ModelCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), CatalogHandler)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/team"
        threading.Thread(target=cls.server.serve_forever, args=(0.05,), daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.p = Provider(url=self.base, key="dummy-secret", headers={"X-Project": "test"})
        self.server.calls = []
        self.server.reply = 200, {"data": [{"id": "team/model"}, {"id": "b"}, {"id": "team/model"}]}

    def test_prefix_version_and_complete_url(self):
        cases = [
            ("chat", "v1", "chat/completions", "authorization"),
            ("responses", "v1", "responses", "authorization"),
            ("anthropic", "v1", "messages", "x-api-key"),
            ("genai", "v1beta", "models/{model}:generateContent", "x-goog-api-key"),
        ]
        for protocol, version, endpoint, header in cases:
            full = f"/{version}/{endpoint}"
            for suffix, exact in (("", False), ("/" + version, False), (full, False), (full + "/", True)):
                with self.subTest(protocol=protocol, suffix=suffix):
                    p = replace(self.p, protocol=protocol, exact=exact, url=self.base + suffix + "?region=a%20b")
                    self.assertEqual(list_models(p, 5), ["team/model", "b"])
                    path, headers = self.server.calls[-1]
                    self.assertEqual(path, f"/team/{version}/models?region=a%20b")
                    self.assertEqual(headers[header], ("Bearer " if header == "authorization" else "") + p.key)
                    self.assertEqual(headers["x-project"], "test")
                    if protocol == "anthropic":
                        self.assertEqual(headers["anthropic-version"], "2023-06-01")

    def test_genai_first_page_query_auth_and_gateway_formats(self):
        p = replace(self.p, protocol="genai", auth="query", key="a+b&c",
                    url=self.base + "/v1alpha/models/demo:streamGenerateContent?region=hk&alt=sse")
        self.server.reply = 200, {"models": [{"name": "models/a"}, {"name": "models/ocs-local"}, {"name": "models/b"}],
                                  "nextPageToken": "unused"}
        self.assertEqual(list_models(p, 5), ["a", "b"])
        (path, headers), = self.server.calls
        self.assertEqual(path, "/team/v1alpha/models?region=hk&key=a%2Bb%26c")
        self.assertNotIn("x-goog-api-key", headers)
        for payload in (["a", "b"], {"data": {"models": ["a", {"id": "b"}]}},
                        {"data": [None, {"name": "a"}, {"id": " b "}, {"id": self.p.key}]}):
            self.server.reply = 200, payload
            self.assertEqual(list_models(self.p, 5), ["a", "b"])

    def test_no_guess_redirect_or_error_echo(self):
        for suffix in ("/deploy/{model}/infer", "/deploy/{model}/chat/completions"):
            with self.assertRaisesRegex(ValueError, "手动"):
                list_models(replace(self.p, exact=True, url=self.base + suffix), 5)
        self.assertFalse(self.server.calls)
        for status, body in ((302, b""), (401, b"dummy-secret"), (200, b"dummy-secret"), (200, {"data": []})):
            with self.subTest(status=status, body=body):
                self.server.reply = status, body
                self.server.calls.clear()
                with self.assertRaises((ValueError, ProxyError)) as error:
                    list_models(replace(self.p, auth="query"), 5)
                self.assertNotIn(self.p.key, str(error.exception))
                self.assertEqual(len(self.server.calls), 1)
        with patch("ocs_proxy.model_catalog.MAX_BYTES", 4), self.assertRaisesRegex(ProxyError, "过大"):
            list_models(self.p, 5)

    def test_incomplete_and_slow_lists_are_not_accepted(self):
        def partial(handler):
            raw = b'["model"]'
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(raw) + 12))
            handler.end_headers()
            try:
                if slow:
                    for _ in range(12):
                        handler.wfile.write(b" ")
                        time.sleep(0.05)
                handler.wfile.write(raw)
            except OSError:
                pass

        with patch.object(CatalogHandler, "do_GET", partial):
            for slow, code in ((False, 502), (True, 504)):
                with self.subTest(slow=slow):
                    with self.assertRaises(ProxyError) as raised:
                        list_models(self.p, 0.25)
                    self.assertEqual(raised.exception.status, code)
