"""三条并行 OCS 请求各自重试，全部网络通信限制在回环地址。"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from queue import Empty, Queue
import re
import socket
from threading import Barrier, Event, Lock, Thread
import unittest

from ocs_proxy.proxy import Proxy
from ocs_proxy.settings import Provider, Settings


def question_id(text):
    return re.search(r"并发题-([ABC])", text)[1]


class ConcurrentRetryTests(unittest.TestCase):
    def test_three_questions_have_independent_retry_budgets(self):
        counts = Counter()
        lock = Lock()
        a_retry, release_a, c_retry = Event(), Event(), Event()
        reports = Queue()

        class ProviderHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                key = question_id(payload["messages"][-1]["content"][0]["text"])
                with lock:
                    counts[key] += 1
                    attempt = counts[key]
                if key == "A" and attempt == 2:
                    a_retry.set()
                    release_a.wait(4)
                if key == "C" and attempt == 2:
                    c_retry.set()
                if key == "C" or (key == "A" and attempt == 1):
                    code, result = 503, {"error": {"message": "暂不可用"}}
                else:
                    answer = {"A": "B", "B": "A"}[key]
                    code, result = 200, {"choices": [{"message": {"role": "assistant", "content": answer}}]}
                raw = json.dumps(result).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler)
        Thread(target=upstream.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        provider = Provider(url=f"http://127.0.0.1:{upstream.server_port}", model="demo", auth="none")
        config = Settings([provider], port=port, timeout=5)
        self.assertEqual(config.ocs_retries, 2)
        proxy = Proxy(report=lambda _: None, on_question=reports.put)
        self.addCleanup(proxy.stop)
        proxy.apply(config)

        start_bc = Barrier(2, timeout=2)

        def ask(key):
            title = f"并发题-{key}"
            data = {
                "model": "ocs-local",
                "ocs_context": {"type": "single", "title": title, "options": "甲\n乙"},
                "messages": [{"role": "user", "content": f"single\n{title}\n甲\n乙"}],
            }
            if key != "A":
                start_bc.wait()
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("POST", "/v1/chat/completions", json.dumps(data).encode(),
                             {"Content-Type": "application/json"})
                with conn.getresponse() as response:
                    return response.status, json.loads(response.read())
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(ask, "A")
            try:
                # 保持 A 的重试连接未完成，验证 B 已经返回、C 也在独立重试。
                self.assertTrue(a_retry.wait(2), "A 未发出第二次请求")
                second, third = pool.submit(ask, "B"), pool.submit(ask, "C")
                self.assertTrue(c_retry.wait(2), "A 阻塞了 C 的重试")
                b = second.result(timeout=1)
                self.assertFalse(first.done())
            finally:
                release_a.set()
            responses = {"A": first.result(timeout=3), "B": b, "C": third.result(timeout=4)}

        self.assertEqual(counts, {"A": 2, "B": 1, "C": 3})
        rows = [reports.get(timeout=2) for _ in range(3)]
        with self.assertRaises(Empty):
            reports.get(timeout=0.1)
        by_id = {question_id(r.question): r for r in rows}
        self.assertEqual(set(by_id), {"A", "B", "C"})
        for key, (status, body) in responses.items():
            report = by_id[key]
            self.assertEqual((report.status, report.upstream_status), (status, status))
            self.assertEqual(json.loads(report.response_json), body)
            self.assertIsInstance(report.retries, str)
            if key == "C":
                self.assertEqual(status, 503)
                self.assertTrue(report.error)
                self.assertEqual((report.answer, report.ocs_answer), ("", ""))
            else:
                expected = {"A": "B", "B": "A"}[key]
                self.assertEqual(status, 200)
                self.assertEqual(body["choices"][0]["message"]["content"], expected)
                self.assertEqual((report.answer, report.ocs_answer, report.error), (expected, expected, ""))
        self.assertFalse(by_id["B"].retries)
        self.assertTrue(by_id["A"].retries)
        self.assertTrue(by_id["C"].retries)
        self.assertNotEqual(by_id["A"].retries, by_id["C"].retries)
