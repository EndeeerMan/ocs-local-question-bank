"""校园工具的浅色桌面样式。保留 ttk 控件原有的键盘、焦点和输入行为。"""
import ctypes
import sys
import threading
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk

try:
    from PIL import Image, ImageDraw, ImageFont, ImageTk
except ImportError:
    Image = None


FONT = "Microsoft YaHei UI"
INK, MUTED, ACCENT, TINT = "#172538", "#627086", "#3268d5", "#edf2fc"
PANEL, WHITE, FIELD, LINE = "#f3f6fc", "#ffffff", "#f5f7fa", "#e2e8f0"
SUCCESS, DANGER = "#047857", "#bc363c"
NEUTRAL, DISABLED = "#f3f5f8", "#edf0f4"
SELECTED, BLUE, CONTROL = "#eaf3ff", "#1685ff", "#485061"
_GUI_INMOVESIZE = 0x0002


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


def _in_size_move(window):
    """只检查本线程正在拖动的顶层窗口，Tk 的客户区和系统边框有不同的句柄。"""
    if sys.platform != "win32":
        return False
    info = _GuiThreadInfo(ctypes.sizeof(_GuiThreadInfo))
    if not ctypes.windll.user32.GetGUIThreadInfo(threading.get_native_id(), ctypes.byref(info)):
        return False
    return bool(info.flags & _GUI_INMOVESIZE) and info.hwndMoveSize == int(window.wm_frame(), 0)


class ResizeHost(tk.Frame):
    """交互缩放时只调整外框，结束后用实际可用尺寸排版一次。"""

    def __init__(self, parent):
        super().__init__(parent, bg=PANEL)
        self.content = tk.Frame(self, bg=PANEL)
        self._size = None
        self._job = None
        self.bind("<Configure>", self._resize)
        self.pack(fill="both", expand=True)

    def _resize(self, event):
        if event.width <= 1 or event.height <= 1:
            return
        if self._job is not None or self._size == (event.width, event.height):
            return
        if self._size is None:
            self._apply()
        else:
            self._job = self.after(12, self._check_resize)

    def _check_resize(self, dragging=False):
        # 拖动中即使短暂停住也不重排。松手、Esc 或失去捕获时可能没有新 Configure。
        if _in_size_move(self.master):
            self._job = self.after(16, self._check_resize, True)
        elif dragging:
            # Windows 退出交互模式时，Tk 可能还在分发最后一次尺寸变化。
            self._job = self.after(12, self._check_resize)
        else:
            self._job = None
            self._apply()

    def _apply(self):
        size = self.winfo_width(), self.winfo_height()
        if min(size) > 1 and size != self._size:
            self._size = size
            self.content.place(x=0, y=0, width=size[0], height=size[1])

    def destroy(self):
        if self._job is not None:
            self.after_cancel(self._job)
            self._job = None
        super().destroy()


def icon(root, glyph, color=ACCENT, size=16):
    """使用 Windows 随附的图标字体，文字标签始终保留。"""
    if not Image:
        return ""
    key = glyph, color, size
    cache = root._campus_images
    if key not in cache:
        try:
            font = ImageFont.truetype("segmdl2.ttf", size * 4)
        except OSError:
            return ""
        left, top, right, bottom = font.getbbox(glyph)
        image = Image.new("RGBA", (size * 4, size * 4))
        ImageDraw.Draw(image).text(((size * 4 - right - left) // 2, (size * 4 - bottom - top) // 2),
                                   glyph, fill=color, font=font)
        cache[key] = ImageTk.PhotoImage(image.resize((size, size), Image.Resampling.LANCZOS), master=root)
    return cache[key]


def card(parent, px, *, padx=18, pady=16):
    # 白底和细边交给 Tk 填充。只在四角放固定大小的图片，不随窗口面积平铺。
    box = tk.Frame(parent, bg=WHITE, highlightbackground="#e3e8f0", highlightthickness=1,
                   padx=px(padx) - 1, pady=px(pady) - 1)
    if Image:
        for anchor, image in box._root()._card_corners.items():
            corner = tk.Label(box, image=image, bg=WHITE, bd=0, highlightthickness=0)
            corner.place(relx=int("e" in anchor), rely=int("s" in anchor), anchor=anchor, bordermode="outside")
    return box


def outline(parent, px, *, fill=WHITE, edge="#e0e3eb", radius=10, **kw):
    """白底列表和统计面板共用边框。只缓存固定大小的四角，宽度由布局决定。"""
    box = tk.Frame(parent, bg=fill, highlightbackground=edge, highlightthickness=1, **kw)
    if not Image:
        return box
    r = px(radius)
    cache = box._root()._campus_images
    for anchor in ("nw", "ne", "sw", "se"):
        key = ("corner", anchor, r, parent["bg"], fill, edge)
        if key not in cache:
            size = r * 4
            art = Image.new("RGB", (size * 2, size * 2), parent["bg"])
            ImageDraw.Draw(art).ellipse((0, 0, 2 * size - 1, 2 * size - 1), fill, edge, width=4)
            x = size if "e" in anchor else 0
            y = size if "s" in anchor else 0
            corner = art.crop((x, y, x + size, y + size)).resize((r, r), Image.Resampling.LANCZOS)
            cache[key] = ImageTk.PhotoImage(corner, master=box)
        corner = tk.Label(box, image=cache[key], bg=fill, bd=0, highlightthickness=0)
        corner.place(relx=int("e" in anchor), rely=int("s" in anchor), anchor=anchor, bordermode="outside")
    return box


def _images(root, style, px):
    # 每个 Tk 解释器只生成一组可拉伸的小图。窗口缩放时只延展中间的纯色区域。
    cache = root._campus_images = {}

    def photo(key, source, w, h, background=WHITE):
        # 在生成样式时一次性合成底色，避免 Windows Tk 每次重绘逐块混合透明像素。
        pixels = source.resize((w, h), Image.Resampling.LANCZOS)
        opaque = Image.new("RGB", pixels.size, background)
        opaque.paste(pixels, mask=pixels.getchannel("A"))
        cache[key] = ImageTk.PhotoImage(opaque, master=root)
        return cache[key]

    def tile(radius, fill, edge, background):
        key = radius, fill, edge, background
        if key not in cache:
            r = px(radius)
            # 长输入框用更宽的中段，减少水平平铺次数。
            width = 2 * r + (384 if fill == FIELD else 128) + 2
            height = 2 * r + px(16) + 2
            image = Image.new("RGBA", (width * 4, height * 4))
            ImageDraw.Draw(image).rounded_rectangle((0, 0, width * 4 - 1, height * 4 - 1),
                                                    r * 4, fill, edge, width=4)
            photo(key, image, width, height, background)
        return cache[key]

    def rounded(name, radius, base, *states, background=WHITE):
        def shape(fill, edge=None):
            return tile(radius, fill, edge, background)
        style.element_create(name, "image", shape(*base),
                             *((state, shape(*colors)) for state, colors in states),
                             border=px(radius) + 1, padding=0, sticky="nsew",
                             width=px(radius) * 2 + 2, height=px(radius) * 2 + 2)

    radius = px(24)
    sample = Image.new("RGBA", (8 * radius, 8 * radius))
    ImageDraw.Draw(sample).rounded_rectangle((0, 0, 8 * radius - 1, 8 * radius - 1),
                                            4 * radius, WHITE, "#e3e8f0", width=4)
    root._card_corners = {}
    for anchor in ("nw", "ne", "sw", "se"):
        x = 4 * radius if "e" in anchor else 0
        y = 4 * radius if "s" in anchor else 0
        corner = sample.crop((x, y, x + 4 * radius, y + 4 * radius))
        root._card_corners[anchor] = photo(anchor, corner, radius, radius, PANEL)
    rounded("Campus.logo", 14, (ACCENT,), background=PANEL)
    style.layout("Logo.TLabel", [("Campus.logo", {"sticky": "nsew", "children": [
        ("Label.padding", {"children": [("Label.label", {"sticky": ""})]})]})])
    rounded("Campus.Segment", 12, (WHITE,), ("selected", (TINT,)),
            ("focus", (WHITE, ACCENT)), ("active", (FIELD,)))
    for name, color in (("Idle", "#e5ebf4"), ("Live", "#daf6e9"), ("Preview", "#fff3da")):
        rounded(name + ".pill", 12, (color,), background=WHITE if name == "Preview" else PANEL)
        style.layout(name + ".TLabel", [(name + ".pill", {"sticky": "nsew", "children": [
            ("Label.padding", {"sticky": "nsew", "children": [("Label.label", {"sticky": ""})]})]})])

    rounded("Campus.field", 14, (FIELD, LINE), ("disabled", (DISABLED,)),
            ("focus", (FIELD, ACCENT)), ("active", (FIELD, "#c4d1e6")))
    w, h = px(20), px(12)
    arrow = Image.new("RGBA", (w * 4, h * 4))
    ImageDraw.Draw(arrow).line([(0, h), (w, h * 3), (2 * w, h)], MUTED, px(6), joint="curve")
    style.element_create("Campus.downarrow", "image", photo("arrow", arrow, w, h, FIELD))
    for kind in ("Entry", "Combobox"):
        inner = [(kind + ".padding", {"sticky": "nsew", "children": [
            (kind + ".textarea", {"sticky": "nsew"})]})]
        if kind == "Combobox":
            inner.insert(0, ("Campus.downarrow", {"side": "right", "sticky": ""}))
        style.layout("T" + kind, [("Campus.field", {"sticky": "nsew", "children": inner})])

    def switch(on):
        w, h = px(34), px(20)
        im = Image.new("RGBA", (4 * w, 4 * h))
        draw = ImageDraw.Draw(im)
        draw.rounded_rectangle((0, 0, w * 4 - 1, h * 4 - 1), 2 * h, "#3977df" if on else "#a5b3c7")
        x, m = (w - h) * 4 if on else 0, px(10)
        draw.ellipse((x + m, m, x + h * 4 - m - 1, h * 4 - m - 1), WHITE)
        return photo(("switch", on), im, w, h)

    style.element_create("Campus.switch", "image", switch(False), ("selected", switch(True)))
    style.layout("TCheckbutton", [("Checkbutton.focus", {"sticky": "nsew", "children": [
        ("Campus.switch", {"side": "right", "sticky": ""}),
        ("Checkbutton.padding", {"side": "left", "children": [("Checkbutton.label", {"sticky": ""})]})
    ]})])
    return rounded


def configure(root, px):
    root.configure(bg=PANEL)
    root.option_add("*Font", (FONT, 10))
    root.option_add("*TCombobox*Listbox.font", (FONT, 10))
    root.option_add("*TCombobox*Listbox.selectBackground", TINT)
    root.option_add("*TCombobox*Listbox.selectForeground", ACCENT)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", font=(FONT, 10), foreground=INK, background=WHITE,
                    bordercolor=LINE, lightcolor=WHITE, darkcolor=WHITE, focuscolor=ACCENT)
    rounded = _images(root, style, px) if Image else None
    if not rounded:
        # 源码版可仅用标准库运行。
        style.element_create("Campus.Segment", "from", "clam", "Notebook.tab")
    # clam 会在禁用、悬停或只读时改绘整块矩形底色。圆角以外始终露出父容器。
    def outside(name, color):
        style.configure(name, background=color)
        style.map(name, background=[("disabled", color), ("!disabled", color)])

    style.configure("Logo.TLabel", background=PANEL if rounded else ACCENT, foreground=WHITE,
                    font=("Segoe MDL2 Assets", 17), padding=px(10))
    for name, fg, bg in (("Idle", "#53647b", PANEL), ("Live", SUCCESS, PANEL), ("Preview", "#935b09", WHITE)):
        style.configure(name + ".TLabel", foreground=fg, background=bg,
                        font=(FONT, 9, "bold"), padding=(px(10), px(4)))
    for name, bg, hover, pressed, fg in (
        ("TButton", NEUTRAL, "#e9eef5", "#dce4ef", INK),
        ("Main.TButton", ACCENT, "#285cc5", "#1f4ca9", WHITE),
        ("Add.TButton", "#fa7315", "#ec640b", "#ce5000", WHITE),
        ("Soft.TButton", TINT, "#dfeafe", "#d1e1fc", "#245bc5"),
        ("Delete.TButton", "#fff2f1", "#ffe5e3", "#fbd6d5", DANGER),
        ("Header.TButton", WHITE, TINT, "#dfeafe", INK),
        ("LogLink.TButton", PANEL, "#e6edfa", "#dce7fa", ACCENT),
    ):
        style.configure(name, padding=(px(13), px(8)), background=bg, foreground=fg,
                        anchor="center", borderwidth=0, width=0)
        style.map(name, foreground=[("disabled", "#79869a")])
        if rounded:
            names = (name, "Top." + name) if name in ("Main.TButton", "Delete.TButton") else (name,)
            for variant in names:
                backdrop = PANEL if variant.startswith(("Top.", "Header.", "LogLink.")) else WHITE
                element = "Campus." + variant
                rounded(element, 8 if name == "Add.TButton" else 16, (bg, LINE if bg == NEUTRAL else None),
                        ("disabled", (DISABLED,)), ("pressed", (pressed,)),
                        ("focus", (bg, "#91baff" if bg == ACCENT else ACCENT)), ("active", (hover,)),
                        background=backdrop)
                style.layout(variant, [(element, {"sticky": "nsew", "children": [
                    ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": ""})]})
                ]})])
                outside(variant, backdrop)
        else:
            style.map(name, background=[("disabled", DISABLED), ("pressed", pressed), ("active", hover)])
    style.configure("Main.TButton", font=(FONT, 10, "bold"), padding=(px(18), px(9)))
    style.configure("Add.TButton", font=(FONT, 10, "bold"), padding=(px(15), px(8)))
    for name, bg, hover in (("Tool.TButton", WHITE, FIELD), ("Selected.Tool.TButton", SELECTED, "#d5e8ff")):
        style.layout(name, [("Button.padding", {"sticky": "nsew", "children": [
            ("Button.label", {"sticky": ""})]})])
        style.configure(name, background=bg, foreground=CONTROL, padding=px(8), width=0, anchor="center")
        style.map(name, background=[("pressed", "#cde1fa"), ("active", hover), ("focus", hover)])
    for name in ("TEntry", "TCombobox"):
        if rounded:
            outside(name, WHITE)
        style.configure(name, padding=(px(12), px(8)), fieldbackground=FIELD,
                        arrowcolor=MUTED, arrowsize=px(14), insertcolor=INK, selectbackground=ACCENT,
                        selectforeground=WHITE)
        style.map(name, bordercolor=[("focus", ACCENT)], fieldbackground=[("readonly", FIELD)],
                  selectbackground=[("!focus", "#dce8fc")], selectforeground=[("!focus", INK)])
    style.map("TCombobox", selectbackground=[("readonly", FIELD), ("!focus", "#dce8fc")],
              selectforeground=[("readonly", INK), ("!focus", INK)])
    style.configure("TCheckbutton", padding=(0, 0, px(7), 0), font=(FONT, 9), foreground=MUTED)
    for name in ("TCheckbutton", "TRadiobutton"):
        style.map(name, background=[("active", WHITE)], foreground=[("active", ACCENT)])
    style.configure("Vertical.TScrollbar", troughcolor=FIELD, background="#d3dceb",
                    arrowsize=px(12), borderwidth=0, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", "#a3b4d0")])
