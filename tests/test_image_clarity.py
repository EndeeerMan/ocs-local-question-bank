import base64
from io import BytesIO
import unittest
from unittest.mock import patch

import image_clarity
from image_clarity import Image, improve_small_image
from ocs_content import user_content


def encoded(image, fmt="PNG", **options):
    buf = BytesIO()
    image.save(buf, fmt, **options)
    return buf.getvalue()


@unittest.skipUnless(Image, "需要 Pillow 测试低分辨率题图")
class Clarity(unittest.TestCase):
    def test_subpixel_strokes_and_color_annotation(self):
        # 模拟带 RGB 子像素抗锯齿的细笔画。放大后每个符号仍是单独的暗区。
        rgb = Image.new("RGB", (180, 34), "white")
        for x in (15, 23, 31, 90, 98):
            rgb.paste((255, 173, 96), (x, 7, x + 1, 14))
            rgb.paste("black", (x + 1, 7, x + 2, 14))
            rgb.paste((96, 173, 255), (x + 2, 7, x + 3, 14))
        with Image.open(BytesIO(improve_small_image(encoded(rgb)))) as result:
            self.assertEqual((result.mode, result.size), ("L", (540, 102)))
            row = [result.getpixel((x, 30)) < 110 for x in range(540)]
            count = lambda line: sum(b and not a for a, b in zip(line, line[1:]))
            self.assertEqual((count(row[:180]), count(row[180:])), (3, 2))
        rgb.paste("red", (105, 7, 107, 15))
        with Image.open(BytesIO(improve_small_image(encoded(rgb)))) as result:
            self.assertEqual(result.mode, "RGB")
            self.assertEqual(result.getpixel((317, 30)), (255, 0, 0))

    def test_alpha_and_jpeg_geometry(self):
        for mode, bg, fmt, size, factor in (
            ("RGBA", (0, 0, 0, 0), "PNG", (185, 30), 3),
            ("RGB", "white", "JPEG", (300, 119), 2),
        ):
            image = Image.new(mode, size, bg)
            image.paste("black", (0, 5, 7, 11))
            image.paste("black", (size[0] - 7, 5, size[0], 11))
            with Image.open(BytesIO(improve_small_image(encoded(image, fmt)))) as result:
                self.assertEqual(result.format, "PNG")
                self.assertEqual(result.size, (size[0] * factor, size[1] * factor))
                gray = result.convert("L")
                self.assertGreater(gray.getpixel((90, 2)), 240)
                self.assertLess(gray.getpixel((0, 8 * factor)), 50)
                self.assertLess(gray.getpixel((gray.width - 1, 8 * factor)), 50)

    def test_unsupported_blank_large_or_animated(self):
        photo = Image.new("RGB", (120, 30), "orange")
        large = Image.new("RGB", (1300, 500), "white")
        large.paste("black", (50, 5, 160, 60))
        blank = Image.new("RGB", (120, 30), "white")
        animation = encoded(blank, "GIF", save_all=True, append_images=[photo])
        for raw in (b"invalid", encoded(photo), encoded(large), encoded(blank), animation,
                    encoded(large)[:45], b"X" * (image_clarity.MAX_INPUT_BYTES + 1)):
            self.assertIsNone(improve_small_image(raw))

    def test_no_pillow_or_not_enough_room_keeps_both_originals(self):
        pic = Image.new("RGB", (80, 40), "white")
        pic.paste("black", (4, 5, 21, 20))
        raw = encoded(pic)
        self.assertGreater(len(improve_small_image(raw)), len(raw))
        url = "data:image/png;base64," + base64.b64encode(raw).decode()
        parts = [{"type": "input_image", "image_url": url, "detail": "high"}] * 2
        payload = {"input": [{"role": "user", "content": parts}]}
        for context in (patch("image_clarity.Image", None), patch("ocs_content.MAX_TOTAL_BYTES", 2 * len(raw) + 1)):
            with context:
                self.assertEqual(user_content(payload, "responses", "responses"), parts)
