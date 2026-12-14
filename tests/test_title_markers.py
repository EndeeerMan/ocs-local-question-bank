from copy import deepcopy
import unittest

from ocs_content import text_part
from ocs_request import make_request
from settings import Provider
from test_report_http import ROUTES  # 四种协议的合成图像块


MASK = "【〔待核字〕〔待核字〕〔待核字〕】"
SINGLE = "【单〔待核字〕题】"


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
