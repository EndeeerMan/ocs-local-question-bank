import copy
import json
import unittest

from ocs_request import format_reply, make_request
from settings import Provider


def request(kind, title, options="", markers=(), **context):
    parts = [{"type": "text", "text": "\n".join(filter(None, (kind, title, options)))}]
    for marker in markers:
        parts.append({"type": "text", "text": f"[图片{abs(marker)}]"})
        if marker > 0:
            parts.append({"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}})
    data = {"messages": [{"role": "user", "content": parts}],
            "ocs_context": dict(type=kind, title=title, options=options, **context)}
    before = copy.deepcopy(data)
    body, as_array, count, _ = make_request(Provider(), "chat", data)
    if data != before:
        raise AssertionError("不应改动 OCS 原始数据")
    return body["messages"][-1]["content"], as_array, count


def decode(text, as_array, count):
    reply = format_reply({"output_text": text}, "responses", "responses", as_array, count)
    return json.loads(reply["output_text"])


class LayoutTests(unittest.TestCase):
    def test_shared_and_reordered_images(self):
        parts, as_array, count = request("single", "参考 [图片2]", "Ａ、[图片1] [图片2]\n（B）[图片1]\nC. 无", [1, 2])
        self.assertIn("A. [图片1] [图片2]\nB. [图片1]\nC. 无", parts[0]["text"])
        self.assertEqual(parts[1]["text"], "选项 A、选项 B [图片1]")
        self.assertEqual(parts[3]["text"], "题干、选项 A [图片2]")
        self.assertEqual((as_array, count), (False, None))

    def test_labelled_multiline_and_failed_download(self):
        parts, *_ = request("multiple", "题目", "A. 甲\n[图片1]\nB. 乙\n[图片2]", [-1, 2])
        self.assertNotIn("C.", parts[0]["text"])
        self.assertIn("未能加载", parts[1]["text"])
        self.assertEqual(parts[2]["text"], "选项 B [图片2]")
        self.assertIn("image_url", parts[3])

    def test_legacy_request_without_context(self):
        old = {"messages": [{"role": "user", "content": "single\n选择\n甲\n乙"}]}
        body, *_ = make_request(Provider(), "chat", old)
        self.assertIn("A. 甲\nB. 乙", body["messages"][-1]["content"][0]["text"])

    def test_labels_with_spaces_and_english_articles(self):
        parts, *_ = request("single", "哪张？", "A [图片1]\nB 其他", [1])
        self.assertIn("A. [图片1]\nB. 其他", parts[0]["text"])
        parts, *_ = request("single", "选择正确的短语", "A good day\nA rainy day")
        self.assertIn("A. A good day\nB. A rainy day", parts[0]["text"])

    def test_blank_numbering_preserves_repeats_and_pictures(self):
        parts, arr, count = request("completion", "___、（　）和＿＿，参考 [图片1]", markers=[1])
        self.assertEqual((arr, count), (True, 3))
        self.assertIn("___〔第1空〕、（　）〔第2空〕和＿＿〔第3空〕", parts[0]["text"])
        self.assertEqual(parts[1]["text"], "题干 [图片1]")
        self.assertEqual(decode('["甲","乙","甲"]', arr, count), ["甲", "乙", "甲"])

    def test_count_override_does_not_number_incomplete_markers(self):
        parts, arr, count = request("completion", "先看 [图片1]，再填 ___", markers=[1], blank_count=3)
        self.assertEqual((arr, count), (True, 3))
        self.assertIn("答题框共 3 个", parts[0]["text"])
        self.assertNotIn("第1空", parts[0]["text"])

    def test_short_answer_paragraphs_survive_as_one_value(self):
        text = "1. 先比较 A 和 B；再分析。\n2. 结论包含 C# 和 x|y。"
        for kind in ("completion", "short_answer", "unknown"):
            with self.subTest(kind=kind):
                parts, arr, count = request(kind, "简述 [图片1] 中的 sum() 和 __name__。", markers=[1])
                self.assertIn("【简答题】", parts[0]["text"])
                self.assertEqual((arr, count), (True, 1))
                self.assertEqual(parts[1]["text"], "题干 [图片1]")
                self.assertEqual(decode(text, arr, count), [text])
                self.assertEqual(decode(json.dumps([text]), arr, count), [text])

    def test_picture_only_completion_does_not_assume_one_blank(self):
        parts, arr, count = request("completion", "[图片1]", markers=[1])
        self.assertEqual((arr, count), (True, None))
        self.assertIn("填空或简答", parts[0]["text"])
        self.assertEqual(decode('["一","二"]', arr, count), ["一", "二"])
        self.assertEqual(decode('["第一段\\n第二段"]', arr, count), ["第一段\n第二段"])

    def test_other_types_are_not_reclassified(self):
        for kind in ("unknown", "judgement", "line", "fill", "reader"):
            parts, arr, count = request(kind, "题干", "甲\n乙")
            self.assertEqual((arr, count), (False, None))
            self.assertEqual(parts[0]["text"], f"{kind}\n题干\n甲\n乙")
