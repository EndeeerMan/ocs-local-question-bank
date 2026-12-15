"""只读的题目与图片视图。所有图片均来自当前请求的内存快照。"""
import io
import math
import re
import struct
import tkinter as tk
from tkinter import ttk

from .ui_controls import ACCENT, DANGER, FIELD, FONT, INK, MUTED, SUCCESS, WHITE


WARNING = "#945309"
QUESTION_HEADER = re.compile(r"^【(?:单选|多选|判断|填空|简答|填空或简答)题】\r?\n(?=题干  )")


try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None


class PreviewError(ValueError):
    pass


def _check_size(width, height, zoom=1):
    if (min(width, height) < 1 or max(width, height) * zoom > 16384
            or width * height * zoom * zoom > 12_000_000):
        raise PreviewError("图片尺寸过大或无效，已跳过预览。")


def _photo(master, picture, bounds=None, zoom=1):
    """只解码首帧。先检查源尺寸，再为当前显示大小创建 Tk 图片。"""
    data = picture.data
    if not data or len(data) > 20 * 1024 * 1024:
        raise PreviewError("图片为空或超过 20 MiB，已跳过预览。")
    try:
        if Image is not None:
            with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as im:
                original = im.size
                _check_size(*original, zoom)
                if bounds:
                    im.thumbnail(bounds)
                if zoom > 1:
                    with im.resize((im.width * zoom, im.height * zoom)) as enlarged:
                        return ImageTk.PhotoImage(enlarged, master=master)
                photo = ImageTk.PhotoImage(im, master=master)
                photo.native_size = original if im.size == original else None
                return photo

        # Tk 会立即解码整张图，先从 PNG 或 GIF 的文件头读取尺寸。
        if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
            fmt, size = "png", struct.unpack_from(">II", data, 16)
        elif data.startswith((b"GIF87a", b"GIF89a")):
            fmt, size = "gif", struct.unpack_from("<HH", data, 6)
        else:
            raise PreviewError("此格式需要 Pillow，当前仅支持 PNG 和 GIF。")
        _check_size(*size, zoom)
        photo = tk.PhotoImage(master=master, data=data, format=fmt)
        if bounds:
            ratio = math.ceil(max(size[0] / bounds[0], size[1] / bounds[1]))
            if ratio > 1:
                photo = photo.subsample(ratio)
                photo.native_size = None
                return photo
            photo.native_size = size
        return photo.zoom(zoom) if zoom > 1 else photo
    except PreviewError:
        raise
    except Exception:
        # 不把解码器错误、二进制数据或路径带入界面。
        raise PreviewError("无法读取这张图片，可能是格式不支持或数据不完整。") from None


def _release_slots(slots):
    # 控件可能还被回调引用，在 Tk 主线程解除图片引用，避免后台 GC 尝试调用 Tcl。
    for _, slot in slots:
        slot.photo = None
        slot.destroy()
    slots.clear()


class QuestionView(tk.Frame):
    def __init__(self, parent, px=int):
        super().__init__(parent, bg=WHITE)
        self._slots = []
        self._pending = self._close_zoom = None
        self._width = 520
        self.text = text = tk.Text(self, width=1, height=1, bg=WHITE, fg=INK, font=(FONT, 10),
                                   bd=0, highlightthickness=0, wrap="char", padx=px(6), pady=px(4),
                                   spacing2=px(3), spacing3=px(4), state="disabled", cursor="xterm")
        bar = ttk.Scrollbar(self, command=text.yview)
        bar.pack(side="right", fill="y")
        text.config(yscrollcommand=bar.set)
        text.pack(fill="both", expand=True)
        text.tag_configure("heading", font=(FONT, 9, "bold"), foreground=MUTED,
                           spacing1=px(12), spacing3=px(5))
        text.tag_configure("kind", font=(FONT, 10, "bold"), foreground=ACCENT,
                           spacing1=px(8), spacing3=px(6))
        text.tag_configure("stem", font=(FONT, 11, "bold"), foreground=INK)
        text.tag_configure("hint", foreground=MUTED, font=(FONT, 9))
        for tag, fg, bg in (("answer", SUCCESS, "#e9f8f1"), ("error", DANGER, "#fff1f0"),
                            ("warning", WARNING, "#fff6e3"), ("missing", MUTED, FIELD)):
            text.tag_configure(tag, foreground=fg, background=bg, lmargin1=px(10), lmargin2=px(10),
                               rmargin=px(10), spacing1=px(6), spacing3=px(6),
                               font=(FONT, 12, "bold") if tag == "answer" else (FONT, 10))
        text.tag_raise("sel")
        text.bind("<Configure>", self._resize)

    def _cancel(self):
        if self._pending is not None:
            self.after_cancel(self._pending)
            self._pending = None

    def destroy(self):
        self._cancel()
        if self._close_zoom:
            self._close_zoom()
        _release_slots(self._slots)
        super().destroy()

    def show(self, report, *, details=""):
        self._cancel()
        if self._close_zoom:
            self._close_zoom()
        _release_slots(self._slots)
        text = self.text
        text.config(state="normal")
        text.delete("1.0", "end")
        if report is not None:
            # 仅给题库生成的固定格式分层，保留原文和换行，方便选中后直接复制。
            question = (report.question or "未记录").replace("\r\n", "\n")
            header = QUESTION_HEADER.match(question)
            if header:
                text.insert("end", header[0], "kind")
                stem, sep, rest = question[header.end():].partition("\n")
                text.insert("end", stem + "\n", "stem")
                if sep:
                    text.insert("end", rest + "\n", "body")
            else:
                text.insert("end", "题目\n", "kind")
                text.insert("end", question + "\n", "body")
            warning = getattr(report, "warnings", "")
            if not warning and getattr(report, "skipped", 0):
                warning = f"有 {report.skipped} 张图片未发送，请核对题目内容。"
            answer = "error" if report.error else "warning" if warning else "answer"
            for title, value, tag in (
                ("模型原文", report.answer, "body"),
                ("返回给 OCS 的答案", report.ocs_answer, answer if report.ocs_answer else "missing"),
                ("错误提示", report.error, "error"),
                ("需要核对", warning, "warning"),
                ("耗时与费用", getattr(report, "diagnostics", ""), "hint"),
                ("重试记录", getattr(report, "retries", ""), "hint"),
                ("请求详情", details, "hint"),
            ):
                if tag in ("error", "warning", "hint") and not value:
                    continue
                text.insert("end", title + "\n", "heading")
                text.insert("end", (value or "未记录").replace("\r\n", "\n") + "\n", tag)
            if report.images:
                text.insert("end", f"图片（{len(report.images)} 张）", "heading")
                text.insert("end", "  点击查看实际发送的图片或放大\n", "hint")
            for number, picture in enumerate(report.images, 1):
                text.insert("end", (picture.label or f"图片 {number}") + "\n", "heading")
                slot = tk.Label(text, text="加载中…", bg=WHITE, fg=MUTED, bd=0, padx=0, pady=0)
                slot.photo = slot.bounds = None
                slot.bind("<Button-1>", lambda event, pic=picture: event.widget.photo and self._open(pic))
                slot.bind("<MouseWheel>", lambda e: text.event_generate("<MouseWheel>", delta=e.delta))
                text.window_create("end", window=slot, pady=2)
                text.insert("end", "\n")
                self._slots.append((picture, slot))
        text.config(state="disabled")
        text.yview_moveto(0)
        if self._slots:
            self._pending = self.after_idle(self._load, 0)

    def _resize(self, event):
        if event.width <= 1:
            return
        width = min(900, max(1, event.width - max(32, 2 * int(self.text["padx"]) + 4)))
        if width != self._width:
            self._width = width
            if self._slots:
                self._cancel()
                self._pending = self.after(150, self._load, 0)

    def _load(self, index):
        self._pending = None
        # 分批解码，只保留缩略图。整组缩略图合计最多约 400 万像素。
        w, h = self._width, 340
        scale = min(1, math.sqrt(4_000_000 / (len(self._slots) * w * h)))
        bounds = max(1, int(w * scale)), max(1, int(h * scale))
        # 每个位置只保留当前图片。已缩小的图不能当原图复用，尤其是 Tk 的整数倍采样。
        while index < len(self._slots):
            picture, slot = self._slots[index]
            native = slot.photo.native_size if slot.photo else None
            if slot.bounds != bounds and not (native and native[0] <= bounds[0] and native[1] <= bounds[1]):
                break
            index += 1
        else:
            return
        try:
            slot.photo = _photo(slot, picture, bounds)
            slot.config(image=slot.photo, cursor="hand2")
            slot.bounds = bounds
        except PreviewError as e:
            slot.config(image="", text=str(e), cursor="", wraplength=w)
            slot.photo = slot.bounds = None
        if index + 1 < len(self._slots):
            self._pending = self.after_idle(self._load, index + 1)

    def _open(self, picture):
        if self._close_zoom:
            self._close_zoom()
        previous = self.grab_current()
        win = tk.Toplevel(self, bg=WHITE)
        win.transient(self.winfo_toplevel())
        win.title(picture.label or "查看原图")
        win.grid_columnconfigure(0, weight=1)
        win.grid_rowconfigure(1, weight=1)
        tools = tk.Frame(win, bg=WHITE)
        tools.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=8)
        canvas = tk.Canvas(win, bg=FIELD, highlightthickness=0,
                           width=min(850, win.winfo_screenwidth() * 3 // 4),
                           height=min(590, win.winfo_screenheight() * 2 // 3))
        canvas.grid(row=1, column=0, sticky="nsew")
        x = ttk.Scrollbar(win, orient="horizontal", command=canvas.xview)
        y = ttk.Scrollbar(win, orient="vertical", command=canvas.yview)
        x.grid(row=2, column=0, sticky="ew")
        y.grid(row=1, column=1, sticky="ns")
        canvas.config(xscrollcommand=x.set, yscrollcommand=y.set)
        canvas.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        canvas.bind("<ButtonPress-1>", lambda e: canvas.scan_mark(e.x, e.y))
        canvas.bind("<B1-Motion>", lambda e: canvas.scan_dragto(e.x, e.y, gain=1))
        status = tk.Label(tools, bg=WHITE, fg=MUTED, font=(FONT, 9))
        zoom_buttons = {}

        def offset(before, after):
            # 每个轴独立处理。贴边时保留该边，整幅可见或位于中间时保留阅读中心。
            start, end = before
            span = after[1] - after[0]
            if span >= 1 or (start == 0 and end < 1):
                return 0
            if start > 0 and end == 1:
                return 1 - span
            return min(1 - span, max(0, (start + end - span) / 2))

        def display(zoom):
            try:
                photo = _photo(canvas, picture, zoom=zoom)
            except PreviewError as e:
                status.config(text=str(e), fg=DANGER)
                return
            previous_view = (canvas.xview(), canvas.yview()) if hasattr(canvas, "photo") else None
            canvas.delete("all")
            canvas.photo = photo
            canvas.create_image(0, 0, anchor="nw", image=photo)
            canvas.config(scrollregion=canvas.bbox("all"))
            if previous_view:
                canvas.xview_moveto(offset(previous_view[0], canvas.xview()))
                canvas.yview_moveto(offset(previous_view[1], canvas.yview()))
            status.config(text=f"{zoom * 100}%  ·  拖动查看", fg=MUTED)
            for factor, button in zoom_buttons.items():
                button.configure(style="Soft.TButton" if factor == zoom else "TButton")

        def close(*_):
            self._close_zoom = None
            canvas.photo = None
            win.destroy()
            if previous and previous.winfo_exists():
                previous.grab_set()

        self._close_zoom = close
        for factor, name in ((1, "原图"), (2, "2 倍"), (4, "4 倍")):
            zoom_buttons[factor] = ttk.Button(tools, text=name, command=lambda z=factor: display(z))
            zoom_buttons[factor].pack(side="left", padx=3)
        status.pack(side="left", padx=10)
        win.bind("<Escape>", close)
        win.protocol("WM_DELETE_WINDOW", close)
        win.grab_set()
        win.focus_set()
        display(1)
