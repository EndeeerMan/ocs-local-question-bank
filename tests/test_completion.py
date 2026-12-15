"""验证选择题与填空答案结构、代理返回状态以及 OCS 实际采用的填入顺序。"""

import json
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import unittest

from ocs_proxy.questions import normalize_completion, validate_answer
from ocs_proxy.proxy import Proxy
import test_proxy


CASES = (
    ('["x<y","u>v"]', ["x<y", "u>v"]),
    ('["水","氧气","水"]', ["水", "氧气", "水"]),
    ('["C#","a;b","x|y"]', ["C#", "a;b", "x|y"]),
    ("甲\r\n乙\r\n丙", ["甲", "乙", "丙"]),
    ("1. 第一空\n2. 第二空", ["第一空", "第二空"]),
    ("1、甲2、乙", ["甲", "乙"]),
    ("（1）红色（2）蓝色", ["红色", "蓝色"]),
    ("１．甲\n２．乙", ["甲", "乙"]),
    ("第1空：甲；第2空：乙", ["甲", "乙"]),
    ("（1）红色；（2）蓝色", ["红色", "蓝色"]),
    ("1. 甲； 2. 乙", ["甲", "乙"]),
    ("第１空：-3.14，第２空：9.81", ["-3.14", "9.81"]),
    ("1．New York, USA; 2．London, UK", ["New York, USA", "London, UK"]),
    ("1. 12:30\n2. 15:30", ["12:30", "15:30"]),
    ("1:2\n3:4", ["1:2", "3:4"]),
    ("1:123；2:456", ["123", "456"]),
    ("1、2、3", ["1", "2", "3"]),
    ("1、-2.50、1", ["1", "-2.50", "1"]),
    ("1. check 2. A couple of 3. definitely", ["check", "A couple of", "definitely"]),
    ("第一空 # 第二空 # 第三空", ["第一空", "第二空", "第三空"]),
    ("答案：春天#秋天", ["春天", "秋天"]),
    ("答案：\nNew York\nLos Angeles", ["New York", "Los Angeles"]),
    ("第1空：3.14\n第2空：9.81", ["3.14", "9.81"]),
    ("（1）take care of （2）look forward to", ["take care of", "look forward to"]),
    ('```json\n["New York", "Hong Kong"]\n```', ["New York", "Hong Kong"]),
)

WORKER = Path(__file__).resolve().parents[2] / "ocsjs/packages/core/src/core/worker"
SOURCES = (WORKER / "utils.ts", WORKER / "resolvers/completion.ts")
NODE = shutil.which("node")

# 在内存中合并两个模块。只移除单行 import，保留 OCS 自己的所有拆分和匹配逻辑。
CHECK_OCS = r"""
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
const {source, cases} = JSON.parse(readFileSync(0, 'utf8'));
const code = stripTypeScriptTypes(source.replace(/^import .+;$/gm, ''));
const url = 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const {splitAnswer, resolveCompletion} = await import(url);
const results = cases.map(([text, count]) => [
    splitAnswer(text),
    resolveCompletion([[text]], count)
]);
process.stdout.write(JSON.stringify(results));
"""


class CompletionTests(unittest.TestCase):
    def test_json_answers(self):
        for text, answers in CASES:
            for count in (None, len(answers)):
                with self.subTest(text=text, count=count):
                    result = normalize_completion(text, count)
                    self.assertIsInstance(result, str)
                    self.assertEqual(json.loads(result), answers)

    def test_invalid_items_do_not_shift_later_answers(self):
        for text in ('["甲", "", "丙"]', '["甲", null, "丙"]', '["甲", "<img src=x>", "丙"]'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                normalize_completion(text, 3)

    def test_incomplete_numbered_answers_do_not_shift(self):
        for text in ("第1空：甲；第3空：丙", "1．甲\n1．乙", "（1）甲；（2）；（3）丙", "1. 甲； 2. "):
            with self.subTest(text=text), self.assertRaises(ValueError):
                normalize_completion(text, 2)

    def test_single_box_and_decimal_values_are_not_renumbered(self):
        for text in ("1．甲；2．乙", "1、2、3", "1. 甲\n3. 丙"):
            with self.subTest(text=text):
                self.assertEqual(json.loads(normalize_completion(text, 1)), [text])
        for text in ("1.25\n2.50", "1．25；2．50"):
            with self.subTest(text=text):
                self.assertEqual(json.loads(normalize_completion(text, 2)), text.replace("；", "\n").splitlines())

    @unittest.skipUnless(NODE and all(p.is_file() for p in SOURCES), "需要 Node.js 和本地 OCS 源码")
    def test_real_ocs_split_and_resolve(self):
        source = "\n".join(p.read_text(encoding="utf-8-sig") for p in SOURCES)
        paragraph = "1. 比较 A 和 B；说明原因。\n2. 计算 C# 字符串 x|y 的长度。"
        samples = (*CASES, (paragraph, [paragraph]))
        cases = [[normalize_completion(text, len(answers)), len(answers)] for text, answers in samples]
        run = subprocess.run(
            [NODE, "--input-type=module", "-e", CHECK_OCS],
            input=json.dumps({"source": source, "cases": cases}),
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(run.returncode, 0, run.stderr[:1000])
        for (text, answers), (parts, result) in zip(samples, json.loads(run.stdout), strict=True):
            with self.subTest(text=text):
                self.assertEqual(parts, answers)
                self.assertEqual(result, {"finish": True, "answers": answers})


def question(kind="single", options="甲\n乙\n丙", title="请选择", **context):
    return {
        "ocs_context": dict(type=kind, options=options, title=title, **context),
        "messages": [{"role": "user", "content": f"{kind}\n{title}\n{options}"}],
    }


class ChoiceAnswers(unittest.TestCase):
    def test_out_of_range_and_single_with_multiple_letters(self):
        for kind in ("single", "multiple", "单选题", "多选"):
            for raw in ("D", "答案：Ｚ", "AD", "A、D", "**正确答案为 E**", "（d）", '["A","D"]'):
                with self.subTest(kind=kind, raw=raw), self.assertRaisesRegex(ValueError, "范围"):
                    validate_answer(question(kind), "chat", raw)
        for raw in ("AC", "CB", "A，Ｂ", "a # c", "A\nC", '["B", "A"]'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "单选题"):
                validate_answer(question(), "chat", raw)
            validate_answer(question("multiple"), "chat", raw)

    def test_option_text_custom_output_and_ambiguous_boundaries(self):
        for raw in ("X", "AB", "DNA", "C#", "A good day", "答案：AB", "x + y", "B 代表第二项。"):
            with self.subTest(raw=raw):
                validate_answer(question(options="X\nAB\nDNA\nC#"), "chat", raw)
        for options in ("", "A. 甲 B. 乙 C. 丙", "A. 甲\nC. 丙"):
            validate_answer(question(options=options), "chat", "C")
        for kind in ("completion", "short_answer", "judgement", "unknown"):
            validate_answer(question(kind), "chat", "AZ")

    def test_multiline_labels_and_legacy_input(self):
        body = question(options="（Ａ）甲\n[图片1]\nB. 乙\n[图片2]")
        validate_answer(body, "chat", "B")
        with self.assertRaisesRegex(ValueError, "范围"):
            validate_answer(body, "chat", "C")
        message = "single\n请选择\n甲\n乙"
        for source, data in (
            ("responses", {"input": message}),
            ("chat", {"messages": [{"role": "user", "content": "single\n旧题\n甲\n乙\n丙"},
                                   {"role": "user", "content": message}]}),
            ("genai", {"contents": {"role": "user", "parts": [{"text": message}]}}),
            ("anthropic", {"messages": [{"role": "user", "content": [{"type": "text", "text": message}]}]}),
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "范围"):
                validate_answer(data, source, "C")


class CompletionAnswers(unittest.TestCase):
    def test_damaged_array_is_not_returned_as_plain_text(self):
        for raw in ('["甲", "乙"', '答案：["甲",', '["甲","乙",]', '["甲" "乙"]',
                    '```json\n["甲","乙', '{"answers":["甲"]', '{"answer":null}',
                    '"甲","乙"]', '[1,2', '[1,]', '[1, ,2]', '[,2]', '[NaN]', '[1e999]'):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as failure:
                    normalize_completion(raw, 2)
                self.assertNotIn("甲", str(failure.exception))

    def test_math_code_and_unconfirmed_count(self):
        for raw in ("[0,1)", "[x,y]", "[1 0]", "[1+2]", "[-3 -2]", '["甲", "乙"][0]',
                    "[i for i in range(3)]", "C#; Java"):
            with self.subTest(raw=raw):
                self.assertEqual(json.loads(normalize_completion(raw, 1)), [raw])
        self.assertEqual(json.loads(normalize_completion('["甲","乙","甲"]', 2)), ["甲", "乙", "甲"])
        self.assertEqual(json.loads(normalize_completion('{"answers":[0,-2]}', 2)), ["0", "-2"])


class ValidationHTTP(unittest.TestCase):
    def test_one_attempt_per_bad_answer_and_estimates_only_warn(self):
        http = test_proxy.ProxyTests()
        self.addCleanup(http.doClassCleanups)
        http.setUpClass()
        reports = Queue()
        http.proxy = Proxy(report=http.logs.append, on_question=reports.put)
        self.addCleanup(http.proxy.stop)
        http.setUp()
        for data, raw, expected in (
            (question(), "AC", 502),
            (question("multiple"), "D", 502),
            (question("completion", "", "___ 和 ___"), '["甲",', 502),
            (question("completion", "", "___ 和 ___", blank_count=2), '["甲"]', 502),
            (question(" Completion ", "", "见图", blank_count=2), '["甲"]', 502),
            (question("FILL_IN_BLANK", "", "见图", blank_count=2), '["甲"]', 502),
            (question("填空题", "", "见图", blank_count=2), '["甲"]', 502),
            (question("填空", "", "见图", blank_count=2), '["甲"]', 502),
            (question("填空题", "", "___ 和 ___", blank_count=True), '["甲"]', 200),
            (question("completion", "", "___ 和 ___"), '["甲"]', 200),
        ):
            with self.subTest(data=data, raw=raw):
                http.up.received.clear()
                http.up.reply = 200, {"choices": [{"message": {"content": raw}}]}, "application/json"
                code, body = http.call(body=data)
                self.assertEqual(code, expected, body)
                self.assertEqual(len(http.up.received), 1)
                report = reports.get(timeout=2)
                self.assertEqual((report.upstream_status, report.status, report.answer), (200, expected, raw))
                if expected == 502:
                    self.assertTrue(report.error)
                    self.assertEqual(report.ocs_answer, "")
                    self.assertNotIn(raw, body["error"]["message"])
                else:
                    self.assertEqual(report.ocs_answer, raw)
                    self.assertIn("题面估计", report.warnings)
