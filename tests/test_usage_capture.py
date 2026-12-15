"""用量采集只用合成响应与回环服务商，不访问个人配置。"""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from queue import Empty, Queue
from threading import Event
import unittest
from unittest.mock import Mock, patch

from ocs_proxy.proxy import Proxy, ProxyError, check_provider
from ocs_proxy.settings import Provider, Settings
from ocs_proxy.tokens import reply_tokens
from test_native_ocs import reply
import test_proxy
from test_retry_http import Replies, UNAVAILABLE
from ocs_proxy.usage import MAX_EVENT, UsageCapture


def counts(row):
    return row.input_tokens, row.output_tokens, row.cached_tokens, row.total_tokens


def capture(protocol, *events):
    meter = UsageCapture(protocol)
    meter.status = 200
    for event in events:
        meter.observe(event)
    return meter.finish(Settings([Provider(protocol=protocol)]), "demo", "API")


class UsageParsing(unittest.TestCase):
    def test_envelope_does_not_hide_top_level_usage_or_cost(self):
        for protocol, wrapper in (("responses", "response"), ("anthropic", "message")):
            for nested in (None, {}, {"output_tokens": 5}):
                with self.subTest(protocol=protocol, nested=nested):
                    data = {wrapper: {"id": "demo", "usage": nested},
                            "usage": {"input_tokens": 2, "output_tokens": 5, "cost_usd": 0.125}}
                    row = capture(protocol, data)
                    self.assertEqual(counts(row), (2, 5, None, 7))
                    self.assertEqual(row.cost_usd, 0.125)
                    self.assertEqual(reply_tokens(data, protocol)[:4], counts(row))

    def test_sse_and_reports_use_one_snapshot_with_nested_fields_taking_priority(self):
        for protocol, wrapper in (("responses", "response"), ("anthropic", "message")):
            with self.subTest(protocol=protocol):
                meter = UsageCapture(protocol)
                data = {"usage": {"input_tokens": 17, "output_tokens": 10, "cost_usd": 0.1},
                        wrapper: {"usage": {"output_tokens": 3, "cost_usd": 0}}}
                event = b"data: " + json.dumps(data).encode() + b"\n\n"
                meter.feed(event + event)
                row = meter.finish(Settings([Provider()]), "demo", "API")
                self.assertEqual(counts(row), (17, 3, None, 20))
                self.assertEqual(row.cost_usd, 0)
                self.assertEqual(reply_tokens(data, protocol)[:4], counts(row))

    def test_openai_aliases_and_subtotals_are_not_added_twice(self):
        chat = capture("chat", {"usage": {
            "prompt_tokens": 12, "input_tokens": 12, "completion_tokens": 7, "output_tokens": 7,
            "completion_tokens_details": {"reasoning_tokens": 3}, "prompt_tokens_details": {"cached_tokens": 8},
            "prompt_cache_hit_tokens": 8, "total_tokens": 20, "cost": 3.1}})
        self.assertEqual(counts(chat), (12, 7, 8, 20))
        self.assertIsNone(chat.cost_usd)
        result = capture("responses", {"response": {"usage": {
            "input_tokens": 50, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 8},
            "output_tokens_details": {"reasoning_tokens": 1}, "cost_usd": "0.003"}}})
        self.assertEqual(counts(result), (50, 2, 8, 52))
        self.assertEqual(result.cost_usd, 0.003)

    def test_anthropic_partial_cumulative_sse(self):
        start = {"message": {"usage": {"input_tokens": 7, "cache_read_input_tokens": 10,
                  "cache_creation_input_tokens": 12, "cache_creation": {
                      "ephemeral_1h_input_tokens": 3, "ephemeral_5m_input_tokens": 9}, "output_tokens": 1}}}
        final = {"usage": {"output_tokens": 8}}
        data = b"".join(b"event: message\r\ndata: " + json.dumps(item).encode() + b"\r\n\r\n"
                        for item in (start, {"usage": {"output_tokens": 5}}, final, final))
        meter = UsageCapture("anthropic")
        for byte in data:
            meter.feed(bytes([byte]))
        row = meter.finish(Settings([Provider()]), "demo", "API")
        self.assertEqual(counts(row), (29, 8, 10, 37))
        self.assertEqual((row.cache_write_tokens, row.cache_write_1h_tokens), (12, 3))

    def test_gemini_cached_prompt_thoughts_and_tool_inputs(self):
        row = capture("genai", {"usageMetadata": {"promptTokenCount": 90, "cachedContentTokenCount": 80,
                      "toolUsePromptTokenCount": 3, "candidatesTokenCount": 5, "thoughtsTokenCount": 4,
                      "totalTokenCount": 102}, "cost": 0.0, "currency": "USD"})
        self.assertEqual(counts(row), (93, 9, 80, 102))
        self.assertEqual(row.cost_usd, 0)

    def test_missing_invalid_and_zero_counts(self):
        for usage in (None, {}, [], {"total_tokens": 2**65, "prompt_tokens": True, "completion_tokens": -2,
                                     "prompt_tokens_details": [], "cost_usd": "NaN", "cost": 3, "currency": "EUR"}):
            row = capture("chat", {"usage": usage})
            self.assertEqual(counts(row), (None,) * 4)
            self.assertIsNone(row.cost_usd)
        partial = capture("chat", {"usage": {"prompt_tokens": 0, "prompt_cache_hit_tokens": 0}})
        self.assertEqual(counts(partial), (0, None, 0, None))

    def test_stream_budget_recovers_for_later_events(self):
        meter = UsageCapture("responses")
        meter.feed(b'data: {"usage":{"total_tokens":900},"text":"')
        for _ in range(10):
            meter.feed(b"x" * 65536)
            self.assertLessEqual(len(meter.data) + len(meter.line), MAX_EVENT)
        meter.feed(b'"}\n\ndata: {"usage":broken}\n\ndata: {"response":\ndata: {"usage":{"total_tokens":8}}}')
        row = meter.finish(Settings([Provider()]), "demo", "API")
        self.assertEqual(counts(row), (None, None, None, 8))
        self.assertFalse(meter.data or meter.line)

    def test_sse_bom_and_line_endings_across_chunks(self):
        for bom, end in ((b"\xef\xbb\xbf", b"\n"), (b"", b"\r"), (b"\xef\xbb\xbf", b"\r\n")):
            with self.subTest(bom=bom, end=end):
                stream = bom + end.join([
                    b'data: {"usage":{"input_tokens":7}}', b"",
                    b'data: {"usage":', b'data: {"output_tokens":4}}', b"", b"",
                ])
                meter = UsageCapture("anthropic")
                for byte in stream:
                    meter.feed(bytes([byte]))
                row = meter.finish(Settings([Provider()]), "demo", "API")
                self.assertEqual(counts(row), (7, 4, None, 11))

    def test_cost_only_event_and_json_fallback_keep_actual_total(self):
        for sse in (True, False):
            with self.subTest(sse=sse):
                meter = UsageCapture("chat")
                amount = b'{"totalCostUsd":0.125}'
                meter.feed(b"data: " + amount + b"\n\n" if sse else amount, sse)
                row = meter.finish(Settings([Provider()]), "demo", "API")
                self.assertEqual(row.cost_usd, 0.125)
                self.assertIsNone(row.total_tokens)

    def test_stream_returning_json_and_label_privacy(self):
        config = Settings([Provider(name="测试 local-pass", key="up+secret",
                                    headers={"X-Test": "private-header"})], token="local-pass")
        for model in ("up%2Bsecret", "private-header", "Bearer abcdefg", "https://example/?value=abc",
                      "data\nline", "x" * 1000):
            meter = UsageCapture("chat")
            meter.feed(b'{"usage":{"total_tokens":1}}', False)
            row = meter.finish(config, model, "API")
            self.assertEqual((row.provider, row.model), ("[已隐藏]", "[已隐藏]"))
            self.assertEqual(row.total_tokens, 1)


class UsageHTTP(unittest.TestCase):
    def setUp(self):
        self.http = test_proxy.ProxyTests()
        self.addCleanup(self.http.doClassCleanups)
        self.http.setUpClass()
        self.events = Queue()
        self.http.proxy = Proxy(self.http.logs.append, on_usage=self.events.put)
        self.addCleanup(self.http.proxy.stop)
        self.http.setUp()

    def event(self, source, status=200):
        row = self.events.get(timeout=2)
        self.assertEqual((row.source, row.status), (source, status))
        self.assertGreater(row.started, 0)
        self.assertGreaterEqual(row.elapsed, 0)
        return row

    def test_cross_protocol_uses_raw_usage_and_connection_check_has_its_own_source(self):
        p = self.http.use("anthropic", name="服务商 up+secret", model="custom-up%2Bsecret")
        body = {**reply("anthropic", "应答"), "usage": {"input_tokens": 10, "output_tokens": 5,
                "cache_creation_input_tokens": 2, "cache_read_input_tokens": 80, "cost_usd": 0.002}}
        self.http.up.reply = 200, body, "application/json"
        status, result = self.http.call()
        self.assertEqual((status, result["choices"][0]["message"]["content"]), (200, "应答"))
        check_provider(p, 5, on_usage=self.events.put)
        for source in ("API", "测试"):
            row = self.event(source)
            self.assertEqual((row.protocol, row.cost_usd), ("anthropic", 0.002))
            self.assertEqual(counts(row), (92, 5, 80, 97))
            self.assertEqual((row.provider, row.model), ("[已隐藏]", "[已隐藏]"))
            for secret in ("up+secret", "up%2Bsecret", "应答", "问题", "local-token"):
                self.assertNotIn(secret, repr(row))
        self.assertTrue(self.events.empty())

    def test_sse_unchanged_and_original_request_unchanged(self):
        stream = ('data: {"choices":[{"delta":{"content":"原样传输"}}]}\n\n'
                  'data: {"usage":{"prompt_tokens":14,"completion_tokens":8}}\n\ndata: [DONE]\n\n').encode()
        self.http.use("chat", model="")
        self.http.up.reply = 200, stream, "text/event-stream"
        body = {**test_proxy.QUESTION, "stream": True}
        self.assertEqual(self.http.call(body=body), (200, stream))
        self.assertEqual(self.http.up.received[0][2], body)
        row = self.event("API")
        self.assertEqual((row.model, counts(row)), ("client", (14, 8, None, 22)))

    def test_unsaved_connection_check_masks_local_token_in_labels(self):
        p = Provider(name="未保存 local-only", model="model-up%2Bsecret", key="up+secret",
                     url=self.http.base)
        check_provider(p, 5, on_usage=self.events.put, token="local-only")
        row = self.event("测试")
        self.assertEqual((row.provider, row.model), ("[已隐藏]", "[已隐藏]"))
        self.assertNotIn("local-only", str(self.http.up.received))
        self.assertNotEqual(self.http.proxy.server.config.current, p)

    def test_ocs_attempts_and_no_events_for_local_rejections(self):
        self.assertEqual(self.http.call("/health", method="GET")[0], 200)
        self.assertEqual(self.http.call(headers={})[0], 401)
        self.assertEqual(self.http.call(body={"model": "ocs-local", "stream": True})[0], 400)
        with self.assertRaises(Empty):
            self.events.get_nowait()
        response = {**test_proxy.ANSWER, "usage": {"total_tokens": 34}}
        self.http.up.reply = Replies(UNAVAILABLE, (200, response, "application/json"))
        with patch("ocs_proxy.proxy.retry_delay", return_value=0):
            code, result = self.http.call(body={**test_proxy.QUESTION, "model": "ocs-local"})
        self.assertEqual(code, 200, result)
        self.assertEqual(counts(self.event("OCS", 503)), (None,) * 4)
        self.assertEqual(self.event("OCS").total_tokens, 34)
        self.assertEqual(len(self.http.up.received), 2)
        self.assertTrue(self.events.empty())

    def test_network_failure_and_http_status_preserved(self):
        p = self.http.use()
        for exc, status in ((TimeoutError, 504), (ConnectionRefusedError, 502)):
            with patch.object(http.client.HTTPConnection, "connect", side_effect=exc):
                with self.assertRaises(exc):
                    check_provider(p, 5, on_usage=self.events.put)
            self.assertEqual(counts(self.event("测试", status)), (None,) * 4)
        self.http.up.reply = 401, {"error": "private"}, "application/json"
        with self.assertRaises(ProxyError):
            check_provider(p, 5, on_usage=self.events.put)
        self.assertNotIn("private", repr(self.event("测试", 401)))
        self.http.up.reply = 200, b"not json", "text/plain"
        self.assertEqual(self.http.call()[0], 502)
        self.assertEqual(counts(self.event("API", 200)), (None,) * 4)

    def test_switch_while_waiting_uses_original_snapshot(self):
        self.http.up.waiting, self.http.up.resume = Event(), Event()
        self.http.use(url=self.http.base + "/hold", name="原服务商", model="原模型")
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.http.call)
            try:
                self.assertTrue(self.http.up.waiting.wait(2))
                self.http.use("responses", name="新服务商")
            finally:
                self.http.up.resume.set()
            self.assertEqual(pending.result(), (200, test_proxy.ANSWER))
        row = self.event("API")
        self.assertEqual((row.provider, row.model, row.protocol), ("原服务商", "原模型", "chat"))

    def test_reporting_failures_do_not_change_forwarding(self):
        p = self.http.use()
        callback = Mock(side_effect=OSError("不可写"))
        with patch.object(UsageCapture, "observe", side_effect=ValueError("格式错误")):
            self.assertEqual(self.http.call(), (200, test_proxy.ANSWER))
            check_provider(p, 5, on_usage=callback)
        callback.assert_called_once()
        self.assertEqual(counts(self.event("API")), (None,) * 4)
        with patch("ocs_proxy.proxy.UsageCapture", side_effect=RuntimeError):
            self.assertEqual(self.http.call(), (200, test_proxy.ANSWER))
        self.assertEqual(len(self.http.up.received), 3)
