"""验证桌面题目预览和独立 HTML 报告的内容与图片显示。"""
import base64
import gc
from html import escape
from html.parser import HTMLParser
import io
import struct
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ocs_proxy.report import render_html
from ocs_proxy import ui_report as view


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def picture(label="题干 [图片1]", data=PNG, mime="image/png"):
    return SimpleNamespace(label=label, data=data, mime=mime)


def report(*images, error=""):
    return SimpleNamespace(question="题干\n选项一\n选项二", answer="甲\r\n乙",
                           ocs_answer='["甲","乙"]', error=error, images=images)


class SafeImageTests(unittest.TestCase):
    def test_extreme_dimensions_rejected_before_tk(self):
        with patch.object(view, "Image", None), patch.object(view.tk, "PhotoImage") as create:
            for w, h in ((0, 1), (20000, 1), (5000, 5000)):
                data = PNG[:16] + struct.pack(">II", w, h) + PNG[24:]
                with self.assertRaises(view.PreviewError):
                    view._photo(None, picture(data=data))
            create.assert_not_called()
        with self.assertRaises(view.PreviewError):
            view._check_size(2000, 2000, 2)

    def test_decode_failure_has_no_raw_data(self):
        for data in (b"", b"private-image-content", b"GIF89a"):
            with self.assertRaises(view.PreviewError) as error:
                view._photo(None, picture(data=data))
            self.assertNotIn("private", str(error.exception))


class QuestionViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except tk.TclError as exc:
            raise unittest.SkipTest("没有可用的 Tk 显示环境") from exc
        cls.root.withdraw()
        cls.addClassCleanup(cls.root.destroy)
        cls.addClassCleanup(gc.collect)

    def setUp(self):
        self.viewer = view.QuestionView(self.root)
        self.addCleanup(self.viewer.destroy)

    def _resize(self, *widths):
        # 保留真实的 Tk 排队和取消机制，用空闲回调代替等待 150ms。
        schedule = self.viewer.after
        with patch.object(self.viewer, "after", side_effect=lambda _, *args: schedule("idle", *args)):
            for width in widths:
                self.viewer._resize(SimpleNamespace(width=width))
            self.root.update_idletasks()

    def test_resize_keeps_native_image_and_caps_width(self):
        panel = self.viewer
        panel.show(report(picture()))
        first = panel._pending
        panel._resize(SimpleNamespace(width=1))
        self.assertEqual(panel._pending, first)
        self.root.update_idletasks()
        photo = panel._slots[0][1].photo
        self.assertIsNotNone(photo)
        with patch.object(view, "_photo", wraps=view._photo) as decode:
            self._resize(360)
            self._resize(932)
            panel._resize(SimpleNamespace(width=1100))
            self.assertIsNone(panel._pending)
            decode.assert_not_called()
        self.assertIs(panel._slots[0][1].photo, photo)

    @patch.object(view, "Image", None)
    def test_resize_reuses_same_bounds_but_replaces_subsampled_photo(self):
        source = tk.PhotoImage(master=self.root, width=66, height=8)
        data = self.root.tk.call(source, "data", "-format", "png")
        panel = self.viewer
        self._resize(64)
        panel.show(report(picture(data=data)))
        self.root.update_idletasks()
        slot = panel._slots[0][1]
        self.assertEqual(slot.photo.width(), 22)
        with patch.object(view, "_photo", wraps=view._photo) as decode:
            self._resize(80, 64)
            decode.assert_not_called()
            self._resize(65)
            self.assertEqual(slot.photo.width(), 33)
            self._resize(100)
            self.assertEqual(slot.photo.width(), 66)
            self._resize(350)
            self.assertEqual(decode.call_count, 2)

    def test_failed_slot_retries_and_report_switch_cancels_resize(self):
        panel = self.viewer
        panel.show(report(picture()))
        with patch.object(view, "_photo", side_effect=view.PreviewError("暂时失败")):
            self.root.update_idletasks()
        slot = panel._slots[0][1]
        self.assertIsNone(slot.photo)
        self._resize(480)
        self.assertIsNotNone(slot.photo)
        panel._resize(SimpleNamespace(width=720))
        pending = panel._pending
        self.assertIsNotNone(pending)
        panel.show(report(picture("新图")))
        self.assertNotIn(pending, self.root.tk.call("after", "info"))
        self.root.update_idletasks()
        self.assertTrue(panel._slots[0][1].photo)
        self.assertFalse(slot.winfo_exists())
        self.assertIsNone(panel._pending)

    def test_readonly_order_and_clear(self):
        panel = self.viewer
        panel.show(report(picture(), picture("选项 B [图片2]"), error="请求中断"))
        self.root.update_idletasks()
        text = panel.text.get("1.0", "end-1c")
        fields = ["题干\n选项一\n选项二", "模型原文", "甲\n乙", "返回给 OCS 的答案",
                  '["甲","乙"]', "请求中断", "题干 [图片1]", "选项 B [图片2]"]
        positions = [text.index(value) for value in fields]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(panel.text["state"], "disabled")
        self.assertTrue(all(slot.photo for _, slot in panel._slots))
        panel.show(None)
        self.assertEqual(panel.text.get("1.0", "end-1c"), "")
        self.assertFalse(panel.text.window_names())
        self.assertFalse(panel._slots)

    @patch.object(view, "Image", None)
    def test_released_widgets_no_longer_hold_tk_images(self):
        # 持有已销毁控件模拟尚未回收的回调引用，不能等到后台线程触发 GC 才删图。
        for action in ("clear", "destroy"):
            with self.subTest(action=action):
                panel = view.QuestionView(self.root)
                panel.show(report(picture()))
                self.root.update_idletasks()
                slot = panel._slots[0][1]
                name = str(slot.photo)
                self.assertIn(name, self.root.tk.call("image", "names"))
                if action == "clear":
                    panel.show(None)
                    self.addCleanup(panel.destroy)
                else:
                    panel.destroy()
                self.assertNotIn(name, self.root.tk.call("image", "names"))
                self.assertIsNone(slot.photo)

    def test_switch_during_load_bad_image_then_good(self):
        panel = self.viewer
        panel.show(report(picture("旧数据")))
        panel.show(report(picture("选项 A", b"bad"), picture("选项 B")))
        self.root.update_idletasks()
        self.assertNotIn("旧数据", panel.text.get("1.0", "end-1c"))
        self.assertFalse(panel._slots[0][1].photo)
        self.assertTrue(panel._slots[1][1].photo)
        self.assertIsNone(panel._pending)

    @patch.object(view, "Image", None)
    def test_tk_png_gif_and_zoom_without_pillow(self):
        gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
        for sample in (picture(), picture(data=gif, mime="image/gif")):
            photo = view._photo(self.viewer, sample, zoom=2)
            self.assertEqual((photo.width(), photo.height()), (2, 2))

    def test_zoom_keeps_each_edge_or_visible_center(self):
        source = tk.PhotoImage(master=self.root, width=800, height=240)
        data = self.root.tk.call(source, "data", "-format", "png")
        self.viewer._open(picture(data=data))
        win = self.viewer.grab_current()
        # 隐藏的父窗口不会给画布分配实际尺寸，单独映射全透明子窗口。
        win.attributes("-alpha", 0)
        win.transient("")
        win.geometry("460x370")
        win.deiconify()
        self.root.update()
        canvas = next(w for w in win.winfo_children() if isinstance(w, tk.Canvas))
        tools = next(w for w in win.winfo_children() if isinstance(w, tk.Frame))
        buttons = {w["text"]: w for w in tools.winfo_children() if isinstance(w, view.ttk.Button)}

        canvas.xview_moveto(1)
        self.assertEqual(canvas.yview(), (0, 1))
        buttons["2 倍"].invoke()
        self.assertEqual(canvas.xview()[1], 1)
        self.assertLess(canvas.yview()[1], 1)
        self.assertAlmostEqual(sum(canvas.yview()) / 2, 0.5, delta=1 / 480)

        canvas.xview_moveto(0.22)
        canvas.yview_moveto(1)
        center = sum(canvas.xview()) / 2
        buttons["4 倍"].invoke()
        self.assertAlmostEqual(sum(canvas.xview()) / 2, center, delta=1 / 3200)
        self.assertEqual(canvas.yview()[1], 1)
        buttons["2 倍"].invoke()
        self.assertAlmostEqual(sum(canvas.xview()) / 2, center, delta=1 / 1600)
        self.assertEqual(canvas.yview()[1], 1)

        canvas.xview_moveto(0)
        canvas.yview_moveto(0)
        buttons["4 倍"].invoke()
        self.assertEqual((canvas.xview()[0], canvas.yview()[0]), (0, 0))

    def test_clearing_closes_zoom_and_restores_grab(self):
        class HiddenWindow(tk.Toplevel):
            def __init__(self, *args, **kw):
                super().__init__(*args, **kw)
                self.withdraw()

        self.root.grab_set()
        self.addCleanup(self.root.grab_release)
        with patch.object(view.tk, "Toplevel", HiddenWindow):
            self.viewer._open(picture())
            self.assertIsInstance(self.viewer.grab_current(), HiddenWindow)
            canvas = next(c for c in self.viewer.grab_current().winfo_children() if isinstance(c, tk.Canvas))
            name = str(canvas.photo)
            self.viewer.show(None)
            self.assertIs(self.root.grab_current(), self.root)
            self.assertNotIn(name, self.root.tk.call("image", "names"))

    @unittest.skipUnless(view.Image, "需要 Pillow")
    def test_adaptive_jpeg_thumbnail_and_original(self):
        buf = io.BytesIO()
        with view.Image.new("RGB", (1024, 512)) as img:
            img.save(buf, "JPEG")
        sample = picture(data=buf.getvalue(), mime="image/jpeg")
        for bounds, zoom, size in (((360, 340), 1, (360, 180)), (None, 1, (1024, 512)), (None, 2, (2048, 1024))):
            photo = view._photo(self.viewer, sample, bounds, zoom)
            self.assertEqual((photo.width(), photo.height()), size)


def snapshot(**changes):
    fields = dict(started="2026-12-14 11:22:33", provider="演示网关", model="demo-vision",
                  protocol="genai", source="chat", status=200, upstream_status=201, elapsed=1.234,
                  question="单选题\n题干 [图片1]\nA. [图片2]\nB. 其他", request_json='{"input":"题目 & 图片"}',
                  answer="选择 A\n", ocs_answer="A", response_json='{"output_text":"A"}', images=(),
                  error="", usage="输入 112，输出 8", skipped=1, digest="a" * 64)
    return SimpleNamespace(**{**fields, **changes})


class Page(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.elements = []
        self.feed(document)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class ReportHTML(unittest.TestCase):
    def test_complete_standalone_report(self):
        pictures = tuple(SimpleNamespace(label=f"[图片{i}] 原图", mime=f"image/{kind}", data=bytes([i, 0, 255]))
                         for i, kind in enumerate(("png", "jpeg", "gif", "webp"), 1))
        report = snapshot(images=pictures)
        html = render_html(report)
        for text in (report.started, report.provider, report.model, report.usage, report.question, report.answer,
                     report.request_json, report.response_json, report.digest, "HTTP 200", "HTTP 201", "请求成功",
                     "OpenAI Chat Completions", "Google GenAI", "1.234 秒", "跳过 1 张"):
            self.assertIn(escape(text), html)
        self.assertIn(">A<", html)
        self.assertIn("Content-Security-Policy", html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("img-src data:", html)
        self.assertIn("width=device-width", html)
        self.assertIn("@media", html)
        page = Page(html)
        images = [attrs for tag, attrs in page.elements if tag == "img"]
        self.assertEqual(len(images), len(pictures))
        for image, picture in zip(images, pictures):
            self.assertIn(f"<figcaption>{picture.label}</figcaption>", html)
            self.assertEqual(image["alt"], picture.label)
            prefix, encoded = image["src"].split(",", 1)
            self.assertEqual(prefix, f"data:{picture.mime};base64")
            self.assertEqual(base64.b64decode(encoded, validate=True), picture.data)

    def test_failure_has_no_fake_answer_or_status(self):
        report = snapshot(source="anthropic", protocol="responses", status=502, upstream_status=None,
                          answer="", ocs_answer="", response_json="", usage="", digest="", error="连接失败")
        html = render_html(report)
        for text in ("请求失败", "连接失败", "HTTP 502", "Anthropic Messages", "OpenAI Responses"):
            self.assertIn(text, html)
        for text in ("HTTP None", "请求成功", "正确答案", "SHA-256", "<img", ">A<"):
            self.assertNotIn(text, html)

    def test_untrusted_text_and_unsupported_images(self):
        attack = """</title></pre><script>alert("x")</script><img src='https://example.test/' onerror="x"> &"""
        values = {name: attack for name, value in vars(snapshot()).items() if isinstance(value, str)}
        pictures = tuple(SimpleNamespace(label=attack, mime=mime, data=b"contents")
                         for mime in ("image/png", "image/svg+xml", 'image/png" onerror="x', "text/html"))
        html = render_html(snapshot(**values, images=pictures))
        self.assertIn(escape(attack), html)
        self.assertNotIn(attack, html)
        page = Page(html)
        self.assertEqual([tag for tag, _ in page.elements].count("img"), 1)
        for tag, attrs in page.elements:
            self.assertNotIn(tag, ("script", "link", "iframe", "object", "embed", "svg", "base", "form"))
            self.assertFalse(any(key.startswith("on") or key == "href" for key in attrs))
            if "src" in attrs:
                self.assertTrue(attrs["src"].startswith("data:image/png;base64,"))
