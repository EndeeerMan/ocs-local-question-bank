"""验证填空答案的 JSON 格式及本地 OCS 源码实际采用的填入顺序。"""

import json
from pathlib import Path
import shutil
import subprocess
import unittest

from completion import normalize_completion


CASES = (
    ('["水","氧气","水"]', ["水", "氧气", "水"]),
    ('["C#","a;b","x|y"]', ["C#", "a;b", "x|y"]),
    ("甲\r\n乙\r\n丙", ["甲", "乙", "丙"]),
    ("1. 第一空\n2. 第二空", ["第一空", "第二空"]),
    ("1、甲2、乙", ["甲", "乙"]),
    ("（1）红色（2）蓝色", ["红色", "蓝色"]),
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
