"""报告来自经本机代理实际发送的请求。服务商、图片和令牌均为测试数据。"""
import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from queue import Empty, Queue
import threading
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from ocs_proxy.history import Archive, export_bundle
from ocs_proxy.proxy import Proxy, encode
from test_native_ocs import reply
import test_proxy


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
URI = "data:image/png;base64," + PNG
ROUTES = {
    "chat": (test_proxy.CHAT, "messages", "content", {"type": "image_url", "image_url": {"url": URI}}),
    "responses": (test_proxy.RESP, "input", "content", {"type": "input_image", "image_url": URI}),
    "anthropic": (test_proxy.CLAUDE, "messages", "content",
                  {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}),
    "genai": (test_proxy.GEMINI, "contents", "parts", {"inlineData": {"mimeType": "image/png", "data": PNG}}),
}


def picture_question(source):
    _, field, key, image = ROUTES[source]
    context = {"type": "single", "title": "看图判断 [图片1]", "options": "甲\n乙"}
    parts = [{"text": "single\n看图判断 [图片1]\n甲\n乙"}, {"text": "[图片1]"}]
    if source != "genai":
        for part in parts:
            part["type"] = "input_text" if source == "responses" else "text"
    return {"ocs_context": context, field: [{"role": "user", key: [*parts, image]}]}


class ReportHTTP(unittest.TestCase):
    def setUp(self):
        self.http = test_proxy.ProxyTests()
        self.addCleanup(self.http.doClassCleanups)
        self.http.setUpClass()
        self.reports = Queue()
        self.http.proxy = Proxy(report=self.http.logs.append, on_question=self.reports.put)
        self.addCleanup(self.http.proxy.stop)
        self.http.setUp()

    def receive(self, code, response, upstream=200):
        report = self.reports.get(timeout=3)
        self.assertEqual((report.status, report.upstream_status), (code, upstream))
        self.assertEqual(json.loads(report.response_json), response)
        self.assertIsInstance(report.started, str)
        self.assertTrue(report.started)
        self.assertIsInstance(report.elapsed, float)
        self.assertGreaterEqual(report.elapsed, 0)
        fields = (report.request_json, report.response_json, report.question, report.answer,
                  report.ocs_answer, report.error, report.usage)
        for secret in ("up+secret", "up%2Bsecret", "local-token", "private-header", "private-body", PNG):
            self.assertNotIn(secret, "\n".join(fields))
        return report

    def test_four_sources_and_targets(self):
        for source, (path, _, _, _) in ROUTES.items():
            for target, (_, field, key, _) in ROUTES.items():
                with self.subTest(source=source, target=target):
                    provider = self.http.use(target, name="网关 " + target, ocs_prompt="只给选项",
                                             model_params={target: {"max_tokens": 321}})
                    self.http.up.reply = 200, reply(target, "B"), "application/json"
                    code, response = self.http.call(path, picture_question(source))
                    self.assertEqual(code, 200, response)
                    r = self.receive(code, response)
                    self.assertEqual((r.source, r.protocol, r.provider, r.model),
                                     (source, target, provider.name, provider.model))
                    sent = self.http.up.received[-1][2]
                    self.assertEqual(r.digest, sha256(encode(sent)).hexdigest())
                    preview = json.loads(r.request_json)
                    self.assertNotIn("ocs_context", preview)
                    self.assertIn("只给选项", str(preview))
                    params = preview.get("generationConfig", preview)
                    limit = {"chat": "max_completion_tokens", "responses": "max_output_tokens",
                             "anthropic": "max_tokens", "genai": "maxOutputTokens"}[target]
                    self.assertEqual(params[limit], 321)
                    question = sent[field][-1][key][0]["text"]
                    self.assertEqual(preview[field][-1][key][0]["text"], question)
                    self.assertIn(question, r.question)
                    self.assertIsInstance(r.images, tuple)
                    picture, = r.images
                    self.assertIn("[图片1]", picture.label)
                    self.assertEqual((picture.mime, picture.data), ("image/png", base64.b64decode(PNG)))
                    self.assertEqual((r.answer, r.ocs_answer, r.error, r.skipped), ("B", "B", "", 0))
        with self.assertRaises(Empty):
            self.reports.get(timeout=0.1)

    def test_custom_follow_up_does_not_replace_the_question_in_reports_or_export(self):
        folder = self.enterContext(TemporaryDirectory())
        archive = Archive(folder)
        for protocol, (path, field, key, _) in ROUTES.items():
            with self.subTest(protocol=protocol):
                def instruction(text):
                    part = {"text": text}
                    if protocol != "genai":
                        part["type"] = "input_text" if protocol == "responses" else "text"
                    return {"role": "user", key: [part]}

                turns = [instruction("答题示范"), {"role": "user", key: "{{content}}"},
                         instruction("请仅返回单个字母")]
                self.http.use(protocol, ocs_bodies={protocol: {field: turns}})
                self.http.up.reply = 200, reply(protocol, "B"), "application/json"
                code, response = self.http.call(path, picture_question(protocol))
                self.assertEqual(code, 200, response)
                report = self.receive(code, response)
                self.assertEqual(report.question, self.http.up.received[-1][2][field][1][key][0]["text"])
                self.assertIn("看图判断", report.question)
                self.assertEqual(len(report.images), 1)
                self.assertIn("请仅返回单个字母", report.request_json)
                archive.save([(protocol, report)], [])
        self.assertEqual(archive.list_reports("看图判断")[0], len(ROUTES))
        with ZipFile(export_bundle(archive, folder)) as bundle:
            index = bundle.read("index.html").decode()
            self.assertEqual(index.count("看图判断"), len(ROUTES))
            self.assertNotIn("请仅返回单个字母", index)

    def test_chapter_header_in_actual_request_and_report(self):
        self.http.use("responses", ocs_prompt="{{title}}")
        self.http.up.reply = 200, reply("responses", "B"), "application/json"
        mask = "【〔待核字〕〔待核字〕〔待核字〕】"
        title = mask + "  [图片1]"
        options = f"[图片2]\n{mask} [图片3]\n[图片4]\n[图片5]〔待核字〕"
        parts = [{"type": "input_text", "text": f"single\n{title}\n{options}"}]
        path, _, _, image = ROUTES["responses"]
        for i in range(1, 6):
            parts.extend(({"type": "input_text", "text": f"[图片{i}]"}, image))
        code, response = self.http.call(path, {
            "ocs_context": {"type": "single", "title": title, "options": options},
            "input": [{"role": "user", "content": parts}],
        })
        self.assertEqual(code, 200, response)
        report = self.receive(code, response)
        sent = self.http.up.received[-1][2]
        self.assertEqual(sent["instructions"], "[图片1]")
        self.assertEqual(report.question, sent["input"][-1]["content"][0]["text"])
        self.assertIn("题干  [图片1]", report.question)
        self.assertIn("B. " + mask + " [图片3]", report.question)
        self.assertEqual(report.question.count("〔待核字〕"), 4)
        self.assertEqual([p.label for p in report.images],
                         ["题干 [图片1]"] + [f"选项 {c} [图片{i}]" for i, c in enumerate("ABCD", 2)])

    def test_report_usage_includes_cache_and_generated_tokens(self):
        for protocol, fields, expected in (
            ("anthropic", {"usage": {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 2,
                                     "cache_read_input_tokens": 80}}, "输入 92 · 输出 5 · 合计 97 Token"),
            ("genai", {"usageMetadata": {"promptTokenCount": 90, "toolUsePromptTokenCount": 3,
                                         "candidatesTokenCount": 5, "thoughtsTokenCount": 4,
                                         "totalTokenCount": 102}}, "输入 93 · 输出 9 · 合计 102 Token"),
        ):
            with self.subTest(protocol=protocol):
                self.http.use(protocol)
                self.http.up.reply = 200, {**reply(protocol, "B"), **fields}, "application/json"
                code, response = self.http.call(test_proxy.CHAT, picture_question("chat"))
                self.assertEqual(code, 200)
                self.assertEqual(self.receive(code, response).usage, expected)

    def test_completion_and_sanitized_custom_request(self):
        self.http.use(auth="query", headers={"X-Token": "private-header"},
                      ocs_bodies={"chat": {"metadata": {"api_key": "private-body"}}})
        raw = "1. 春天\n2. 秋天"
        result = reply("chat", raw)
        result["usage"] = {"prompt_tokens": 37, "completion_tokens": 12, "total_tokens": 49}
        self.http.up.reply = 200, result, "application/json"
        body = {"model": "ocs-local", "messages": [{"role": "user", "content": [
            {"type": "text", "text": "completion\n填写 __ 和 __"},
            {"type": "image_url", "image_url": {"url": "invalid"}},
        ]}]}
        code, response = self.http.call(body=body)
        self.assertEqual(code, 200, response)
        r = self.receive(code, response)
        self.assertEqual(r.answer, raw)
        self.assertEqual(json.loads(r.ocs_answer), ["春天", "秋天"])
        self.assertEqual(response["choices"][0]["message"]["content"], r.ocs_answer)
        self.assertEqual((r.images, r.skipped), ((), 1))
        self.assertIn("37", r.usage)
        self.assertIn("12", r.usage)
        self.assertEqual(r.digest, sha256(encode(self.http.up.received[-1][2])).hexdigest())

    def test_local_and_upstream_failures_exclude_normal_and_unauthorized_calls(self):
        body = picture_question("chat")
        self.assertEqual(self.http.call()[0], 200)
        self.assertEqual(self.http.call(body=body, headers={})[0], 401)
        self.assertEqual(self.http.call(method="HEAD", headers={})[0], 204)
        self.http.use(model="")
        code, response = self.http.call(body=body)
        self.assertEqual(code, 400)
        self.assertTrue(self.receive(code, response, None).error)
        self.assertEqual(len(self.http.up.received), 1)
        self.http.use()
        for upstream, status in [(429, 429), (302, 502), (200, 502)]:
            with self.subTest(upstream=upstream):
                self.http.up.reply = upstream, b"<html>up+secret private-header</html>", "text/html"
                code, response = self.http.call(body=body)
                self.assertEqual(code, status)
                self.assertTrue(self.receive(code, response, upstream).error)
        with self.assertRaises(Empty):
            self.reports.get(timeout=0.1)

    def test_provider_echo_does_not_leak_into_report(self):
        self.http.use(headers={"X-Token": "private-header"})
        echo = "答复 up+secret private-header local-token https://example.test/a?signature=private-query"
        self.http.up.reply = 200, reply("chat", echo), "application/json"
        code, response = self.http.call(body=picture_question("chat"))
        self.assertEqual(code, 200)
        self.assertIn("答复", response["choices"][0]["message"]["content"])
        report = self.reports.get(timeout=3)
        for field in (report.answer, report.ocs_answer, report.response_json):
            self.assertIn("答复", field)
            for secret in ("up+secret", "private-header", "local-token", "private-query"):
                self.assertNotIn(secret, field)

    def test_in_flight_reports_use_their_own_snapshot(self):
        self.http.up.waiting, self.http.up.resume = threading.Event(), threading.Event()
        self.http.use(name="原服务商", url=self.http.base + "/hold")
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.http.call, body=picture_question("chat"))
            try:
                self.assertTrue(self.http.up.waiting.wait(3))
                self.http.use("genai", name="新服务商")
                self.http.up.reply = 200, reply("genai", "B"), "application/json"
                current = self.receive(*self.http.call(body=picture_question("chat")))
                self.assertEqual((current.provider, current.answer), ("新服务商", "B"))
            finally:
                self.http.up.resume.set()
            old = self.receive(*first.result(timeout=5))
            self.assertEqual((old.provider, old.answer), ("原服务商", "答案"))
            self.assertNotEqual(current.digest, old.digest)
