"""仅用回环 HTTP 模拟服务商。连接故障只注入代理到模拟上游的连接。"""
import base64
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from email.utils import formatdate
from functools import partial
import http.client
import json
from queue import Empty, Queue
import socket
import ssl
from threading import Event
import unittest
from unittest.mock import Mock, patch

from ocs_proxy.question_images import prepare_ocs_images
from ocs_proxy.transport import retry_delay, transient
from ocs_proxy.proxy import Proxy
from test_native_ocs import reply
from test_report_http import PNG, picture_question
import test_proxy


PRIVATE = "up+secret up%2Bsecret local-token private-failure-detail"
UNAVAILABLE = (503, {"error": {"message": PRIVATE}}, "application/json")


class Replies:
    """每个 POST 解包一次响应，超过已安排的次数后重复最后一次。"""
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.last = steps[-1]

    def __iter__(self):
        return iter(next(self.steps, self.last))


class RetryHTTP(unittest.TestCase):
    def setUp(self):
        self.http = test_proxy.ProxyTests()
        self.addCleanup(self.http.doClassCleanups)
        self.http.setUpClass()
        self.reports = Queue()
        self.http.proxy = Proxy(report=self.http.logs.append, on_question=self.reports.put)
        self.addCleanup(self.http.proxy.stop)
        self.http.setUp()

    def fail_first_connect(self, error):
        attempts = []
        original = http.client.HTTPConnection.connect

        def connect(conn):
            if (conn.host, conn.port) == self.http.up.server_address:
                attempts.append(conn)
                if len(attempts) == 1:
                    raise error
            return original(conn)

        self.enterContext(patch.object(http.client.HTTPConnection, "connect", connect))
        return attempts

    def one_report(self, response, status, upstream, *, retried):
        report = self.reports.get(timeout=2)
        self.assertEqual((report.status, report.upstream_status), (status, upstream))
        self.assertIsInstance(report.retries, str)
        if retried:
            self.assertTrue(report.retries.strip())
        self.assertEqual(json.loads(report.response_json), response)
        with self.assertRaises(Empty):
            self.reports.get(timeout=0.05)
        visible = "\n".join([*self.http.logs, report.retries, report.error, report.request_json,
                             report.response_json, report.answer, report.ocs_answer, str(response)])
        for secret in (*PRIVATE.split(), PNG):
            self.assertNotIn(secret, visible)
        return report

    def test_tls_eof_reconnects_with_fresh_connection(self):
        attempts = self.fail_first_connect(ssl.SSLEOFError(ssl.SSL_ERROR_EOF, PRIVATE))
        self.http.up.reply = 200, reply("chat", "B"), "application/json"
        code, body = self.http.call(body=picture_question("chat"))
        self.assertEqual(code, 200, body)
        self.assertEqual(body["choices"][0]["message"]["content"], "B")
        self.assertEqual(len(attempts), 2)
        self.assertIsNot(attempts[0], attempts[1])
        self.assertEqual(len(self.http.up.received), 1)
        report = self.one_report(body, 200, 200, retried=True)
        self.assertEqual((report.error, report.ocs_answer), ("", "B"))

    def test_certificate_verification_is_terminal(self):
        attempts = self.fail_first_connect(ssl.SSLCertVerificationError(1, PRIVATE))
        code, body = self.http.call(body=picture_question("chat"))
        self.assertEqual(code, 502)
        self.assertEqual(len(attempts), 1)
        self.assertFalse(self.http.up.received)
        self.assertTrue(self.one_report(body, 502, None, retried=False).error)

    def test_503_then_single_choice_reuses_prepared_image(self):
        self.http.use("responses", auth="query")
        self.http.up.reply = Replies(UNAVAILABLE, (200, reply("responses", "A"), "application/json"))
        question = deepcopy(picture_question("chat"))
        question["messages"][0]["content"][-1]["image_url"]["url"] = self.http.base + "/test.png"
        fetch = Mock(return_value=("image/png", base64.b64decode(PNG)))
        with patch("ocs_proxy.proxy.prepare_ocs_images", side_effect=partial(prepare_ocs_images, fetch=fetch)) as prepare:
            code, body = self.http.call(body=question)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["choices"][0]["message"]["content"], "A")
        prepare.assert_called_once()
        fetch.assert_called_once()
        first, second = self.http.up.received
        self.assertEqual(first[2], second[2])
        self.assertIn(PNG, str(second[2]))
        report = self.one_report(body, 200, 200, retried=True)
        self.assertEqual(len(report.images), 1)
        self.assertEqual((report.answer, report.ocs_answer, report.error), ("A", "A", ""))

    def test_503_then_completion_preserves_blank_order(self):
        self.http.use("anthropic")
        raw = "1. New York\n2. 春天\n3. New York"
        self.http.up.reply = Replies(UNAVAILABLE, (200, reply("anthropic", raw), "application/json"))
        question = {"model": "ocs-local", "input": "completion\n填空题 __、__、__"}
        code, body = self.http.call(test_proxy.RESP, question)
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body["output_text"]), ["New York", "春天", "New York"])
        first, second = self.http.up.received
        self.assertEqual(first[2], second[2])
        report = self.one_report(body, 200, 200, retried=True)
        self.assertEqual((report.answer, report.ocs_answer), (raw, body["output_text"]))

    def test_default_budget_exhausted(self):
        self.assertEqual(self.http.proxy.server.config.ocs_retries, 2)
        self.http.up.reply = UNAVAILABLE
        code, body = self.http.call(body=picture_question("chat"))  # 本机客户端超时为 5 秒。
        self.assertEqual(code, 503)
        self.assertEqual(len(self.http.up.received), 3)
        report = self.one_report(body, 503, 503, retried=True)
        self.assertTrue(report.error)
        self.assertFalse(report.ocs_answer)

    def test_zero_disables_retries(self):
        self.http.proxy.apply(replace(self.http.proxy.server.config, ocs_retries=0))
        self.http.up.reply = UNAVAILABLE
        code, body = self.http.call(body=picture_question("chat"))
        self.assertEqual(code, 503)
        self.assertEqual(len(self.http.up.received), 1)
        self.one_report(body, 503, 503, retried=False)

    def test_one_retry_without_question_report_hook(self):
        server = self.http.proxy.server
        server.on_question = None
        self.http.proxy.apply(replace(server.config, ocs_retries=1))
        self.http.up.reply = UNAVAILABLE
        code, body = self.http.call(body=picture_question("chat"))
        self.assertEqual(code, 503)
        self.assertEqual(len(self.http.up.received), 2)
        self.assertIn("已重试 1 次", body["error"]["message"])

    def test_real_tls_handshakes_closed_before_response(self):
        # 本机服务在收到 TLS ClientHello 后断开，核实真实 ssl 异常也只回一次 502。
        with socket.socket() as listener, ThreadPoolExecutor(1) as pool:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(3)
            self.http.use(url=f"https://127.0.0.1:{listener.getsockname()[1]}")

            def interrupt():
                for _ in range(3):
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(2)
                        self.assertEqual(conn.recv(8192)[:1], b"\x16")

            task = pool.submit(interrupt)
            with patch("ocs_proxy.proxy.retry_delay", return_value=0.01):
                code, body = self.http.call(body=picture_question("chat"))
            task.result(timeout=4)
        self.assertEqual(code, 502)
        report = self.one_report(body, 502, None, retried=True)
        self.assertEqual(len(report.retries.splitlines()), 2)
        self.assertIn("已重试 2 次", report.error)

    def test_permanent_errors_and_bad_model_output_never_retry(self):
        for status, bad_reply in [(400, {}), (401, {}), (403, {}), (404, {}), (302, {}),
                                  (200, {"error": {"message": PRIVATE}}), (200, b"malformed")]:
            with self.subTest(status=status):
                self.http.up.received.clear()
                self.http.up.reply = status, bad_reply, "application/json"
                code, body = self.http.call(body=picture_question("chat"))
                self.assertGreaterEqual(code, 400)
                self.assertEqual(len(self.http.up.received), 1)
                self.assertFalse(self.one_report(body, code, status, retried=False).retries)

    def test_retry_after_beyond_budget_does_not_send(self):
        self.http.up.reply = UNAVAILABLE
        with patch("ocs_proxy.proxy.retry_delay", return_value=180):
            code, body = self.http.call(body=picture_question("chat"))
        self.assertEqual(code, 503)
        self.assertEqual(len(self.http.up.received), 1)
        self.assertIn("剩余超时", self.one_report(body, code, 503, retried=False).error)

    def test_shutdown_interrupts_pending_retry(self):
        waiting = Event()
        self.http.up.reply = UNAVAILABLE
        self.http.proxy.server.report = lambda line: waiting.set() if "秒后" in line else None
        with patch("ocs_proxy.proxy.retry_delay", return_value=3), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.http.call, body=picture_question("chat"))
            self.assertTrue(waiting.wait(2))
            self.http.proxy.stop()
            code, body = future.result(timeout=1)
        self.assertEqual(code, 503)
        self.assertEqual(len(self.http.up.received), 1)
        self.assertFalse(self.one_report(body, code, 503, retried=False).retries)

    def test_mixed_failures_do_not_retain_stale_http_status(self):
        self.http.up.reply = UNAVAILABLE
        original = http.client.HTTPConnection.connect
        def fail_second(conn):
            if (conn.host, conn.port) == self.http.up.server_address and self.http.up.received:
                raise ConnectionResetError(PRIVATE)
            return original(conn)
        with patch.object(http.client.HTTPConnection, "connect", fail_second), patch("ocs_proxy.proxy.retry_delay", return_value=0):
            code, body = self.http.call(body=picture_question("chat"))
        self.assertEqual(code, 502)
        report = self.one_report(body, code, None, retried=True)
        self.assertEqual(len(report.retries.splitlines()), 2)
        self.assertIn("503", report.retries)

    def test_non_ocs_never_replays(self):
        attempts = self.fail_first_connect(ssl.SSLEOFError(ssl.SSL_ERROR_EOF, PRIVATE))
        self.assertEqual(self.http.call()[0], 502)
        self.assertEqual(len(attempts), 1)
        self.http.up.reply = UNAVAILABLE
        self.assertEqual(self.http.call()[0], 503)
        self.assertEqual(len(self.http.up.received), 1)
        with self.assertRaises(Empty):
            self.reports.get(timeout=0.05)
        for secret in PRIVATE.split():
            self.assertNotIn(secret, str(self.http.logs))


class RetryPolicy(unittest.TestCase):
    def test_transient_errors(self):
        for error in (ssl.SSLError("reset"), ssl.SSLEOFError(), ConnectionResetError(), TimeoutError(),
                      socket.gaierror(socket.EAI_AGAIN, "temporary"), http.client.IncompleteRead(b"x"),
                      http.client.RemoteDisconnected()):
            self.assertTrue(transient(error))
        permanent = ssl.SSLError("wrong protocol")
        permanent.reason = "WRONG_VERSION_NUMBER"
        for error in (permanent, ssl.SSLCertVerificationError(), socket.gaierror(socket.EAI_NONAME, "unknown"),
                      http.client.InvalidURL(), ValueError()):
            self.assertFalse(transient(error))

    def test_backoff_and_retry_after(self):
        with patch("ocs_proxy.transport.random.uniform", return_value=0), patch("ocs_proxy.transport.time.time", return_value=5000):
            self.assertEqual([retry_delay(n) for n in range(1, 6)], [0.5, 1, 2, 4, 5])
            self.assertEqual(retry_delay(1, "5"), 5)
            self.assertEqual(retry_delay(2, formatdate(5020, usegmt=True)), 20)
            self.assertEqual(retry_delay(2, "bad date"), 1)
            self.assertEqual(retry_delay(2, "0"), 1)
