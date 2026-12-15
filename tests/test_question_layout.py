"""检查题面排版、图片归属、空位编号与旧版题型前缀。"""
from copy import deepcopy
import json
import unittest

from ocs_proxy.content import text_part
from ocs_proxy import question_layout
from ocs_proxy.questions import format_reply, make_request, validate_answer
from ocs_proxy.settings import Provider
from test_report_http import ROUTES  # 四种协议的合成图像块


MASK = "【〔待核字〕〔待核字〕〔待核字〕】"
SINGLE = "【单〔待核字〕题】"


def request(kind, title, options="", markers=(), **context):
    parts = [{"type": "text", "text": "\n".join(filter(None, (kind, title, options)))}]
    for marker in markers:
        parts.append({"type": "text", "text": f"[图片{abs(marker)}]"})
        if marker > 0:
            parts.append({"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}})
    data = {"messages": [{"role": "user", "content": parts}],
            "ocs_context": dict(type=kind, title=title, options=options, **context)}
    before = deepcopy(data)
    body, as_array, count, _ = make_request(Provider(), "chat", data)
    if data != before:
        raise AssertionError("不应改动 OCS 原始数据")
    return body["messages"][-1]["content"], as_array, count


def decode(text, as_array, count):
    reply = format_reply({"output_text": text}, "responses", "responses", as_array, count)
    return json.loads(reply["output_text"])


class LayoutTests(unittest.TestCase):
    def test_broken_option_sequence_keeps_the_printed_letters_and_image(self):
        for options in ("A. 甲\nC. [图片1]", "（Ｂ）[图片1]\n（Ａ）甲", "A、甲\nA、[图片1]"):
            for marker in (1, -1):
                with self.subTest(options=options, marker=marker):
                    parts, *_ = request("single", "选择", options, [marker])
                    self.assertTrue(parts[0]["text"].endswith("选项\n" + options))
                    self.assertEqual(parts[1]["text"], "选项 [图片1]" + ("（未能加载）" if marker < 0 else ""))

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

    def test_legacy_crlf_and_partial_context_use_the_same_option_boundaries(self):
        for context in ({}, {"type": "single", "title": "选择"}, {"type": "single", "options": "甲\n乙"}):
            with self.subTest(context=context):
                data = {"input": "single\r\n选择\r\n甲\r\n乙", "ocs_context": context}
                body, *_ = make_request(Provider(), "responses", data)
                sent = body["messages"][-1]["content"][0]["text"]
                self.assertEqual(sent, "【单选题】\n题干  选择\n\n选项\nA. 甲\nB. 乙")
                with self.assertRaisesRegex(ValueError, "范围"):
                    validate_answer(data, "responses", "C")

    def test_unrelated_legacy_text_does_not_add_options(self):
        data = {"input": "single\n旧题\n甲\n乙", "ocs_context": {"type": "single", "title": "新题"}}
        body, *_ = make_request(Provider(), "responses", data)
        self.assertEqual(body["messages"][-1]["content"][0]["text"], "【单选题】\n题干  新题")
        validate_answer(data, "responses", "C")

    def test_multiple_choice_keeps_exact_option_text(self):
        data = {"ocs_context": {"type": "multiple", "options": "A. X\nB. Y\nC. Z"}}
        for raw in ('["X", "Y"]', '["ｘ", "Ｚ"]', 'X # Y', 'X；Z'):
            with self.subTest(raw=raw):
                validate_answer(data, "chat", raw)
        for raw in ('["X", "W"]', "A # D"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "范围"):
                validate_answer(data, "chat", raw)

    def test_labels_with_spaces_and_english_articles(self):
        parts, *_ = request("single", "哪张？", "A [图片1]\nB 其他", [1])
        self.assertIn("A. [图片1]\nB. 其他", parts[0]["text"])
        parts, *_ = request("single", "选择正确的短语", "A good day\nA rainy day")
        self.assertIn("A. A good day\nB. A rainy day", parts[0]["text"])

    def test_expressions_starting_with_letters_are_not_labels(self):
        for options in ("A > B\nB > A\n二者相等\n无法判断", "A ∩ B\nB ∪ A", "A 项成立\nB 项成立\n都成立\n都不成立"):
            with self.subTest(options=options):
                parts, *_ = request("single", "判断", options)
                for letter, line in zip("ABCD", options.splitlines()):
                    self.assertIn(f"{letter}. {line}", parts[0]["text"])
        data = {"input": "single\n判断\nA > B\nB > A\n二者相等\n无法判断"}
        validate_answer(data, "responses", "C")
        validate_answer(data, "responses", "D")

    def test_spaced_labels_with_image_continuations_keep_ownership(self):
        parts, *_ = request("single", "请选择", "A 甲\n[图片1]\nB 乙\n[图片2]", [1, 2])
        self.assertNotIn("C.", parts[0]["text"])
        self.assertEqual([p["text"] for p in parts[1:] if "text" in p], ["选项 A [图片1]", "选项 B [图片2]"])

    def test_legacy_type_aliases_use_matching_option_boundaries(self):
        for legacy, alias in (("single", "单选题"), ("multiple", " Multiple ")):
            with self.subTest(alias=alias):
                data = {"input": f"{legacy}\n选择\n甲\n乙", "ocs_context": {"type": alias}}
                body, *_ = make_request(Provider(), "responses", data)
                self.assertIn("A. 甲\nB. 乙", body["messages"][-1]["content"][0]["text"])
                with self.assertRaisesRegex(ValueError, "范围"):
                    validate_answer(data, "responses", "C")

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

    def test_explicit_blank_count_matches_supported_fill_types_only(self):
        check = question_layout.has_explicit_blank_count
        for kind in ("completion", " FILL_IN_BLANK ", "fill_blank", "填空", "填空题"):
            self.assertTrue(check({"type": kind, "blank_count": 2}, 2))
        for kind in ("unknown", "short_answer", "multiple", None):
            self.assertFalse(check({"type": kind, "blank_count": 2}, 2))
        for hint in (True, 0, 1.0, "1", None, 101):
            self.assertFalse(check({"type": "completion", "blank_count": hint}, hint))
        self.assertFalse(check({"type": "completion", "blank_count": 2}, 1))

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


class TitleMarkerTests(unittest.TestCase):
    def check_title(self, kind, title, expected=None, *, options="", images=0, missing=None,
                    first_image=1, extra_text=""):
        expected = title if expected is None else expected
        context = {"type": kind, "title": title, "options": options}
        context.pop(missing, None)

        def question(value):
            return "\n".join(filter(None, (kind, value, options)))

        for protocol, (_, field, key, picture) in ROUTES.items():
            with self.subTest(protocol=protocol, kind=kind, title=title, missing=missing):
                parts = [text_part(question(title) + extra_text, protocol)]
                for n in range(first_image, first_image + images):
                    parts.extend((text_part(f"[图片{n}]", protocol), picture))
                data = {"ocs_context": context.copy(), field: [{"role": "user", key: parts}]}
                original = deepcopy(data)
                custom = {"check": ["{{title}}", "{{question}}", "{{options}}"]}
                p = Provider(protocol=protocol, ocs_bodies={protocol: custom})
                body, _, _, count = make_request(p, protocol, data)
                self.assertEqual(data, original)
                self.assertEqual(body["check"], [expected, question(expected) + extra_text, options])
                sent = body[field][-1][key][0]["text"]
                self.assertIn(expected.strip(), sent)
                self.assertEqual(sent.count("〔待核字〕"), (expected + options).count("〔待核字〕"))
                self.assertEqual(count, images)

    def test_image_only_title(self):
        for kind in ("single", "multiple", "judgement", "completion"):
            self.check_title(kind, MASK + "  [图片1]", "[图片1]", images=1)
        self.check_title("single", MASK + " [图片1] [图片2]", "[图片1] [图片2]", images=2)
        self.check_title("single", "  " + MASK + "\n[图片1] ", "[图片1] ", images=5,
                         options="[图片2]\n" + MASK + " [图片3]\n[图片4]\n[图片5]〔待核字〕")

    def test_remove_only_first_matching_prefix(self):
        self.check_title("single", SINGLE + " 选择正确的答案", "选择正确的答案")
        rest = SINGLE + " 正文〔待核字〕"
        self.check_title("single", SINGLE + " " + rest, rest, options=SINGLE + " 甲\n乙〔待核字〕")

    def test_preserve_uncertain_or_nonleading_text(self):
        self.check_title("single", MASK + " [图片1]")
        self.check_title("multiple", SINGLE + " 正文")
        self.check_title("unknown", MASK + " [图片1]", images=1)
        self.check_title("single", "【〔待核字〕】 [图片1]", images=1)
        self.check_title("single", "正文 " + SINGLE + " 结尾")
        self.check_title("single", MASK + " 普通文本")
        self.check_title("single", "【单选题】 " + MASK + " [图片1]", images=1)
        self.check_title("single", MASK + " [图片1] 〔待核字〕", images=1)
        self.check_title("single", MASK + " [图片1]", images=1, first_image=2)
        self.check_title("single", MASK + " [图片1] [图片2]", images=1)
        self.check_title("single", MASK + " [图片1]", images=1, extra_text=" 附加文字")
        self.check_title("single", MASK + "[图片1]", images=1)
        self.check_title("single", "【〔待核字〕选题】 [图片1]", images=1)
        self.check_title("completion", "【填〔待核字〕题】 写出〔待核字〕")
        self.check_title("single", SINGLE)
        for key in ("type", "title"):
            self.check_title("single", MASK + " [图片1]", images=1, missing=key)
