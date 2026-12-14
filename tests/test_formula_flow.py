"""离线检查 OCS 小公式图在四种原生请求与答题报告中的归属和顺序。"""
import base64
from io import BytesIO
import unittest

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = None

from ocs_proxy.questions import default_body, make_request
from ocs_proxy.report import QuestionTrace
from ocs_proxy.settings import PROTOCOLS, Provider, Settings


def formula(n):
    image = Image.new("RGB", (180, 38), "white")
    draw = ImageDraw.Draw(image)
    draw.text((4, 12), "f(x) =", fill="black")
    draw.text((49, 1), f"x + {n}", fill="black")
    draw.line((43, 17, 83, 17), fill="black")
    draw.text((49, 19), "x - 2", fill="black")
    draw.text((90, 12), f"+ 0.{n}5, x > 2", fill="black")
    buf = BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def keys(protocol):
    return ({"responses": "input", "genai": "contents"}.get(protocol, "messages"),
            "parts" if protocol == "genai" else "content")


def image_part(protocol, raw, detail=None):
    encoded = base64.b64encode(raw).decode()
    url = "data:image/png;base64," + encoded
    extra = {"detail": detail} if detail else {}
    if protocol == "chat":
        return {"type": "image_url", "image_url": {"url": url, **extra}}
    if protocol == "responses":
        return {"type": "input_image", "image_url": url, **extra}
    if protocol == "anthropic":
        return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": encoded}}
    return {"inlineData": {"mimeType": "image/png", "data": encoded}}


def question(protocol, images, title="根据 [图片1] 选择"):
    def text(value):
        if protocol == "genai":
            return {"text": value}
        return {"type": "input_text" if protocol == "responses" else "text", "text": value}

    context = {"type": "single", "title": title, "options": "甲\n[图片2]"}
    parts = [text("\n".join(context.values()))]
    for i, raw in enumerate(images, 1):
        parts.append(text(f"[图片{i}]"))
        if raw is not None:
            parts.append(image_part(protocol, raw, "low"))
    field, key = keys(protocol)
    return {"ocs_context": context, field: [{"role": "user", key: parts}]}


def single_result(raw):
    """单张发送作为参照，能发现多图处理时图片内容对调。"""
    data = question("genai", [raw])
    body, _, _, _ = make_request(Provider(protocol="genai"), "genai", data)
    return base64.b64decode(body["contents"][-1]["parts"][2]["inlineData"]["data"])


@unittest.skipUnless(Image, "需要 Pillow 合成公式图")
class FormulaFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = (formula(1), formula(3))
        cls.expected = [single_result(raw) for raw in cls.images]

    def test_four_protocols_custom_template_and_report(self):
        for source in PROTOCOLS:
            data = question(source, self.images)
            for target in PROTOCOLS:
                with self.subTest(source=source, target=target):
                    custom = default_body(target)
                    custom["example"] = ["{{title}}", "{{options}}", "{{prompt}}"]
                    params = {target: {"detail": "high"}} if target in ("chat", "responses") else {}
                    p = Provider(protocol=target, model="vision", ocs_prompt="读图 {{type}}",
                                 ocs_bodies={target: custom}, model_params=params)
                    body, array, count, images = make_request(p, source, data)
                    self.assertEqual((array, count, images), (False, None, 2))
                    self.assertEqual(body["example"], ["根据 [图片1] 选择", "甲\n[图片2]", "读图 single"])
                    field, key = keys(target)
                    parts = body[field][-1][key]
                    self.assertEqual(len(parts), 5)
                    labels = ["题干 [图片1]", "选项 B [图片2]"]
                    self.assertEqual([x["text"] for x in parts[1::2]], labels)
                    trace = QuestionTrace("2026-01-01 12:00:00", data["ocs_context"], payload=body)
                    report = trace.finish(Settings([p]), source, 200, 0.1, "", 0)
                    self.assertEqual(report.question, parts[0]["text"])
                    self.assertEqual([pic.label for pic in report.images], labels)
                    self.assertEqual([pic.data for pic in report.images], self.expected)
                    for pic, part in zip(report.images, parts[2::2], strict=True):
                        with Image.open(BytesIO(pic.data)) as larger:
                            self.assertEqual(larger.format, "PNG")
                            self.assertGreater(larger.width, 180)
                            self.assertGreater(larger.height, 38)
                            larger.load()
                        self.assertEqual(pic.mime, "image/png")
                        self.assertEqual(part, image_part(target, pic.data, "high"))
                        self.assertNotIn(base64.b64encode(pic.data).decode(), report.request_json)

    def test_missing_first_and_shared_second_keep_numbers(self):
        data = question("chat", [None, self.images[1]], "比较 [图片1] 和 [图片2]")
        body, _, _, images = make_request(Provider(protocol="genai"), "chat", data)
        parts = body["contents"][-1]["parts"]
        self.assertEqual((images, len(parts)), (1, 4))
        self.assertEqual(parts[1]["text"], "题干 [图片1]（未能加载）")
        self.assertEqual(parts[2]["text"], "题干、选项 B [图片2]")
        self.assertEqual(parts[3], image_part("genai", self.expected[1]))
