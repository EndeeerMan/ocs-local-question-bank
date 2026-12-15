"""通过真实的回环服务器检查并发、缺图、逐次费用与报告。不连接外部服务。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from queue import Queue
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

from ocs_proxy.proxy import Handler, Proxy, ProxyError, check_provider
from ocs_proxy.report import render_html
from test_native_ocs import reply
from test_report_http import picture_question
from test_retry_http import Replies, UNAVAILABLE
import test_proxy


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.http = test_proxy.ProxyTests()
        self.addCleanup(self.http.doClassCleanups)
        self.http.setUpClass()
        self.reports, self.usage = Queue(), Queue()
        self.estimate = Mock(return_value=None)
        self.proxy = self.http.proxy = Proxy(self.http.logs.append, self.reports.put, self.usage.put,
                                              estimate=self.estimate)
        self.addCleanup(self.proxy.stop)
        self.http.setUp()
        self.question = picture_question("chat")
        self.http.up.reply = 200, reply("chat", "B"), "application/json"

    def configure(self, **settings):
        self.proxy.apply(replace(self.proxy.server.config, **settings))

    def test_wrapped_choice_keeps_original_answer_in_report(self):
        for kind, raw, expected in (
            ("single", "答案：B", "B"), ("single", "**Ｂ**", "B"), ("单选题", "（ｂ）", "B"),
            ("multiple", '["A","C"]', "AC"), ("multiple", "ＡＣ", "AC"),
            ("multiple", "c；a", "AC"), ("multiple", "参考答案为 **A、C**。", "AC"),
            ("single", "春季", "春季"), ("single", "B 代表夏季。", "B 代表夏季。"),
            ("judgement", "答案：B", "答案：B"),
        ):
            with self.subTest(kind=kind, raw=raw):
                self.question["ocs_context"].update(type=kind, options="春季\n夏季\n秋季\n冬季")
                self.http.up.reply = 200, reply("chat", raw), "application/json"
                status, result = self.ask()
                self.assertEqual(status, 200, result)
                report = self.reports.get(timeout=2)
                self.assertEqual(report.answer, raw)
                self.assertEqual(report.ocs_answer, expected)
                self.assertEqual(result["choices"][0]["message"]["content"], expected)

    def test_preserve_literal_choice_text_and_ambiguous_labels(self):
        for options, raw in (("A. 甲\nC. 乙", "答案：C"), ("X\nY\nZ", '["X","Y"]'),
                             ("B\nA\nC", '["A","C"]'), ("（Ｂ）\nC\nD", "（Ｂ）"),
                             ("甲\n乙\n丙\n丁", "bad"), ("甲\n乙\n丙\n丁", "AAB")):
            with self.subTest(options=options, raw=raw):
                self.question["ocs_context"].update(type="multiple", options=options)
                self.http.up.reply = 200, reply("chat", raw), "application/json"
                self.assertEqual(self.ask()[0], 200)
                self.assertEqual(self.reports.get(timeout=2).ocs_answer, raw)

    def test_check_provider_does_not_report_partial_text_as_success(self):
        for protocol in ("chat", "responses", "anthropic", "genai"):
            with self.subTest(protocol=protocol):
                provider = self.http.use(protocol)
                self.http.up.reply = 200, reply(protocol, "private-fragment", truncated=True), "application/json"
                with self.assertRaises(ValueError) as error:
                    check_provider(provider, 5, on_usage=self.usage.put)
                self.assertNotIn("private-fragment", str(error.exception))
                row = self.usage.get(timeout=2)
                self.assertEqual((row.status, row.source), (200, "测试"))
        self.assertEqual(len(self.http.up.received), 4)

    def test_incomplete_response_is_not_completed_during_protocol_switch(self):
        self.http.use("responses")
        partial = reply("responses", "片段", truncated=True)
        self.http.up.reply = 200, partial, "application/json"
        status, body = self.http.call()
        self.assertEqual(status, 502)
        self.assertNotIn("片段", str(body))
        self.assertEqual(self.http.call(test_proxy.RESP, {"input": "问题"}), (200, partial))
        self.assertEqual(self.ask()[0], 502)
        report = self.reports.get(timeout=2)
        self.assertEqual((report.answer, report.ocs_answer, report.upstream_status), ("片段", "", 200))
        self.assertEqual(len(self.http.up.received), 3)

    def ask(self):
        return self.http.call(body=self.question)

    def test_strict_image_policy_accepts_legacy_pictures_separated_by_blank_text(self):
        self.configure(missing_images="any")
        self.question["ocs_context"]["options"] = "甲\n[图片2]"
        parts = self.question["messages"][0]["content"]
        parts[1:] = [parts[-1], {"type": "text", "text": "\n "}, parts[-1]]
        self.assertEqual(self.ask()[0], 200)
        report = self.reports.get(timeout=2)
        self.assertEqual([image.label for image in report.images], ["题干 [图片1]", "选项 B [图片2]"])
        self.assertEqual(report.skipped, 0)
        parts.pop()
        self.assertEqual(self.ask()[0], 422)
        self.assertEqual(len(self.http.up.received), 1)

    def test_missing_image_policies_and_unavailable_option(self):
        self.question["ocs_context"]["options"] = "甲\n[图片2]"
        for policy, status in [("continue", 200), ("any", 422), ("all", 200)]:
            self.configure(missing_images=policy)
            self.assertEqual(self.ask()[0], status)
            report = self.reports.get(timeout=2)
            self.assertEqual(report.skipped, 1)
            self.assertIn("选项 B [图片2]", report.warnings)
            self.assertIn(report.warnings, render_html(report))
            self.assertEqual(report.upstream_status, 200 if status == 200 else None)
        self.question["messages"][0]["content"].pop()
        self.assertEqual(self.ask()[0], 422)
        blocked = self.reports.get(timeout=2)
        self.assertEqual(blocked.skipped, 2)
        self.assertIn("题干 [图片1]", blocked.warnings)
        self.assertIn("未请求模型", blocked.error)
        self.assertFalse(blocked.digest)
        self.assertEqual((len(self.http.up.received), self.usage.qsize()), (2, 2))
        self.assertEqual(self.http.call(body={**test_proxy.QUESTION, "model": "ocs-local"})[0], 200)

    def test_retry_breakdown_amounts_and_answer_failure(self):
        failure = 503, {"usage": {"cost_usd": "0.002"}, "error": "private-detail"}, "application/json"
        success = 200, {**reply("chat", "AB"), "usage": {"total_tokens": 7}}, "application/json"
        self.http.up.reply = Replies(failure, UNAVAILABLE, success)
        self.estimate.side_effect = lambda row: 0.003 if row.total_tokens == 7 else None
        with patch("ocs_proxy.proxy.retry_delay", return_value=0.01):
            self.assertEqual(self.ask()[0], 502)
        report = self.reports.get(timeout=2)
        self.assertEqual((report.upstream_status, report.status, report.answer), (200, 502, "AB"))
        for detail in ("未向 OCS 返回答案", "上游共 3 次", "第 1 次 · HTTP 503", "第 3 次 · HTTP 200",
                       "另有 1 次费用未知", "已知小计 ≈ $0.005", "图片检查与下载", "等待重试", "模型请求"):
            self.assertIn(detail, report.diagnostics)
            self.assertIn(detail, render_html(report))
        self.assertNotIn("private-detail", render_html(report))
        self.assertEqual([self.usage.get(timeout=2).cost_usd for _ in range(3)], [0.002, None, None])
        self.assertTrue(self.usage.empty())

    def test_unknown_and_explicit_zero_are_different(self):
        self.estimate.side_effect = RuntimeError
        self.assertEqual(self.ask()[0], 200)
        self.assertIn("合计费用未知", self.reports.get(timeout=2).diagnostics)
        self.http.up.reply = 200, {**reply("chat", "A"), "cost_usd": 0}, "application/json"
        self.assertEqual(self.ask()[0], 200)
        self.assertIn("合计 $0", self.reports.get(timeout=2).diagnostics)

    def test_slow_error_body_does_not_block_retry(self):
        pending, release = Event(), Event()
        serve = test_proxy.FakeProvider.do_POST

        def slow_first(handler):
            if pending.is_set():
                return serve(handler)
            pending.set()
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(503)
            handler.send_header("Content-Length", "200")
            handler.send_header("Content-Type", "application/json")
            handler.end_headers()
            release.wait(3)

        with patch.object(test_proxy.FakeProvider, "do_POST", slow_first), patch("ocs_proxy.proxy.retry_delay", return_value=0):
            try:
                start = time.monotonic()
                self.assertEqual(self.ask()[0], 200)
                self.assertLess(time.monotonic() - start, 2)
            finally:
                release.set()
        self.assertEqual([self.usage.get(timeout=2).status for _ in range(2)], [503, 200])

    def test_continuous_stream_of_bytes_does_not_extend_deadline(self):
        release = Event()
        call = Handler._ocs_reply

        def short_deadline(handler, *args):
            handler.request_start = time.monotonic() - handler.config.timeout + 0.4
            return call(handler, *args)

        def trickle(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            try:
                for b in b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n{}":
                    handler.wfile.write(bytes([b]))
                    if release.wait(0.08):
                        break
            except OSError:
                pass

        with patch.object(test_proxy.FakeProvider, "do_POST", trickle), patch.object(Handler, "_ocs_reply", short_deadline):
            try:
                start = time.monotonic()
                self.assertEqual(self.ask()[0], 504)
                self.assertLess(time.monotonic() - start, 2)
            finally:
                release.set()
        self.assertEqual(self.usage.get(timeout=2).status, 504)
        self.assertIn("未收到响应", self.reports.get(timeout=2).diagnostics)

    def test_slow_body_is_bounded_for_connection_checks_and_non_streaming_api(self):
        def trickle(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            raw = b'{"choices":[{"message":{"content":"OK"}}]}'
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(raw) + 12))
            handler.end_headers()
            try:
                for _ in range(12):
                    handler.wfile.write(b" ")
                    time.sleep(0.05)
                handler.wfile.write(raw)
            except OSError:
                pass

        server = self.proxy.server
        server.config = replace(server.config, timeout=0.25)
        with patch.object(test_proxy.FakeProvider, "do_POST", trickle):
            with self.subTest(source="测试"), self.assertRaises(TimeoutError):
                check_provider(server.config.current, 0.25, on_usage=self.usage.put)
            with self.subTest(source="API"):
                self.assertEqual(self.http.call()[0], 504)
        # 已收到了 200 响应头，统计保留上游状态。普通 API 和连接测试都只调用一次。
        rows = [self.usage.get(timeout=2) for _ in range(2)]
        self.assertEqual([(row.source, row.status) for row in rows], [("测试", 200), ("API", 200)])
        self.assertTrue(self.usage.empty())

    def test_stream_can_run_longer_than_idle_timeout(self):
        event = b'data: {"usage":{"total_tokens":9}}\r\r'

        def stream(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            for _ in range(8):
                handler.wfile.write(event)
                time.sleep(0.05)

        server = self.proxy.server
        server.config = replace(server.config, timeout=0.25)
        with patch.object(test_proxy.FakeProvider, "do_POST", stream):
            response = self.http.call(body={**test_proxy.QUESTION, "stream": True})
        self.assertEqual(response, (200, event * 8))
        self.assertEqual(self.usage.get(timeout=2).total_tokens, 9)

    def test_small_error_usage_for_api_and_connection_check(self):
        self.http.up.reply = 429, {"usage": {"cost_usd": 0.002}, "error": "hidden"}, "application/json"
        with self.assertRaises(ProxyError):
            check_provider(self.proxy.server.config.current, 5, on_usage=self.usage.put)
        status, result = self.http.call()
        self.assertEqual(status, 429)
        self.assertNotIn("hidden", str(result))
        rows = [self.usage.get(timeout=2) for _ in range(2)]
        self.assertEqual([(row.status, row.cost_usd) for row in rows], [(429, 0.002)] * 2)
        self.assertTrue(self.usage.empty())

    def hold(self):
        self.http.use(url=self.http.base + "/hold")
        self.http.up.waiting, self.http.up.resume = Event(), Event()
        self.configure(merge_ocs=True, ocs_retries=0)

    def pair(self):
        joined = Event()
        group = self.proxy.server.in_progress
        original = group.join

        def join(key, number, gone):
            flight = original(key, number, gone)
            if flight.owner != number:
                joined.set()
            return flight

        with patch.object(group, "join", side_effect=join), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.ask)
            try:
                self.assertTrue(self.http.up.waiting.wait(2))
                second = pool.submit(self.ask)
                self.assertTrue(joined.wait(2))
            finally:
                self.http.up.resume.set()
            self.assertEqual(first.result(3), second.result(3))
        self.assertEqual(len(self.http.up.received), 1)
        self.assertEqual(self.usage.qsize(), 1)
        reports = [self.reports.get(timeout=2) for _ in range(2)]
        self.assertEqual(reports[0].digest, reports[1].digest)
        self.assertEqual(sum("合并到请求" in r.diagnostics for r in reports), 1)
        self.assertEqual(sum("上游共 1 次" in r.diagnostics for r in reports), 1)
        return reports

    def test_in_progress_only_and_separate_reports(self):
        self.hold()
        self.http.up.reply = 200, {**reply("chat", "B"), "cost_usd": 0.123}, "application/json"
        reports = self.pair()
        self.assertEqual(sum("$0.123" in r.diagnostics for r in reports), 1)
        self.assertTrue(all(r.ocs_answer == "B" and r.status == 200 for r in reports))
        self.assertEqual(self.ask()[0], 200)
        self.assertEqual(len(self.http.up.received), 2)

    def test_failed_call_not_cached_and_failed_reports_match(self):
        self.hold()
        self.http.up.reply = UNAVAILABLE
        reports = self.pair()
        self.assertTrue(all(r.status == r.upstream_status == 503 and r.error for r in reports))
        self.http.up.reply = 200, reply("chat", "B"), "application/json"
        self.assertEqual(self.ask()[0], 200)
        self.assertEqual(len(self.http.up.received), 2)

    def test_different_snapshot_or_payload_not_merged(self):
        self.hold()
        group = self.proxy.server.in_progress
        original = group.join
        started = Event()
        keys = []

        def join(key, number, gone):
            flight = original(key, number, gone)
            keys.append(key)
            if len(keys) == 3:
                started.set()
            return flight

        with patch.object(group, "join", side_effect=join), ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.ask)
            try:
                self.assertTrue(self.http.up.waiting.wait(2))
                # 只改入站 JSON 的一个前端字段，最终模型请求仍相同。
                second = pool.submit(self.http.call, body={**self.question, "extra": 1})
                self.configure(ocs_retries=1)
                third = pool.submit(self.ask)
                self.assertTrue(started.wait(2))
                self.assertEqual(len(set(keys)), 3)
            finally:
                self.http.up.resume.set()
            for task in (first, second, third):
                self.assertEqual(task.result(3)[0], 200)
        self.assertEqual(len(self.http.up.received), 3)

    def test_exit_guard_lasts_through_report_callback(self):
        ready, release = Event(), Event()

        def notify(report):
            ready.set()
            release.wait(3)

        self.proxy.server.on_question = notify
        try:
            self.assertEqual(self.ask()[0], 200)
            self.assertTrue(ready.wait(2))
            self.assertEqual(self.proxy.activity.pause(), 1)
            self.assertEqual(self.http.call("/health", method="GET")[0], 503)
            self.proxy.activity.resume()
            self.assertEqual(self.http.call("/health", method="GET")[0], 200)
        finally:
            release.set()
