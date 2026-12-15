"""桌面配色、导航和通用控件。保留 ttk 原有的键盘、焦点和输入行为。"""
import ctypes
import math
import sys
import threading
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk

from . import APP_ICON


try:
    from PIL import Image, ImageDraw, ImageFont, ImageTk
except ImportError:
    Image = None


FONT = "Microsoft YaHei UI"
INK, MUTED, ACCENT, TINT = "#17243d", "#5e6d83", "#2563eb", "#eaf1ff"
PANEL, WHITE, FIELD, LINE = "#f2f5fa", "#ffffff", "#f7f9fc", "#dce4f0"
SUCCESS, DANGER = "#07826b", "#be3947"
DISABLED, SELECTED, BLUE, CONTROL = "#edf1f7", "#f0f6ff", "#729fff", "#374964"
RAIL, NAV_TEXT, NAV_MUTED, NAV_LINE = "#172641", "#e2ebfa", "#a7bad7", "#304360"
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


def icon(root, glyph, color=ACCENT, size=16, gap=0):
    """使用 Windows 随附的图标字体，文字标签始终保留。"""
    if not Image:
        return ""
    key = glyph, color, size, gap
    cache = root._campus_images
    if key not in cache:
        try:
            font = ImageFont.truetype("segmdl2.ttf", size * 4)
        except OSError:
            return ""
        left, top, right, bottom = font.getbbox(glyph)
        image = Image.new("RGBA", ((size + gap) * 4, size * 4))
        ImageDraw.Draw(image).text(((size * 4 - right - left) // 2, (size * 4 - bottom - top) // 2),
                                   glyph, fill=color, font=font)
        cache[key] = ImageTk.PhotoImage(image.resize((size + gap, size), Image.Resampling.LANCZOS), master=root)
    return cache[key]


def app_icon(root, size):
    if not Image:
        return ""
    try:
        with Image.open(APP_ICON) as source:
            root._brand = ImageTk.PhotoImage(source.resize((size, size), Image.Resampling.LANCZOS), master=root)
    except OSError:
        return ""
    return root._brand


def protocol_icon(root, protocol, size, gap=0, *, dark=False):
    """根据接口类型绘制本地图标，不向用户的站点请求图标。"""
    if not Image:
        return ""
    key = "protocol", protocol, size, gap, dark
    cache = root._campus_images
    if key in cache:
        return cache[key]
    art = Image.new("RGBA", (96, 96))
    draw = ImageDraw.Draw(art)
    if protocol == "chat":
        green = "#4bdec4" if dark else "#0b9a7c"
        draw.rounded_rectangle((3, 8, 92, 77), 25, green)
        draw.polygon([(21, 63), (21, 91), (53, 69)], green)
        for x in (26, 48, 70):
            draw.ellipse((x-5, 38, x+5, 48), RAIL if dark else WHITE)
    elif protocol == "responses":
        draw.rounded_rectangle((3, 7, 92, 88), 22, "#c9dcff" if dark else "#325eaf")
        stroke = RAIL if dark else WHITE
        draw.line([(23, 29), (42, 47), (23, 65)], stroke, 8, joint="curve")
        draw.line([(49, 64), (73, 64)], stroke, 8)
    elif protocol == "anthropic":
        for i in range(12):
            angle = (i+.5) * math.pi / 6
            x, y = math.cos(angle), math.sin(angle)
            draw.line((48, 48, 48+46*x, 48+46*y), "#ffb184" if dark else "#d96732", 9)
    else:  # Gemini
        for y in range(96):
            # 四角星的两边是相切的圆弧。
            w = 48 - math.sqrt(48**2 - min(y, 96-y)**2)
            draw.line((48-w, y, 48+w, y), (143+y, 205-y, 255) if dark else (61+y, 140-y, 242))
    image = Image.new("RGBA", (size + gap, size))
    image.paste(art.resize((size, size), Image.Resampling.LANCZOS))
    cache[key] = ImageTk.PhotoImage(image, master=root)
    return cache[key]


def card(parent, px, *, padx=18, pady=16):
    return outline(parent, px, radius=12, padx=px(padx) - 1, pady=px(pady) - 1)


def outline(parent, px, *, fill=WHITE, edge=LINE, radius=10, **kw):
    """白底列表和统计面板共用边框。只缓存固定大小的四角，宽度由布局决定。"""
    box = tk.Frame(parent, bg=fill, highlightbackground=edge, highlightcolor=edge,
                   highlightthickness=1, **kw)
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

    def photo(key, source, w, h):
        # 在高分辨率底色上绘制后再缩小，消除浅底圆角边缘的白点。
        pixels = source.resize((w, h), Image.Resampling.LANCZOS)
        cache[key] = ImageTk.PhotoImage(pixels, master=root)
        return cache[key]

    def tile(radius, fill, edge, background):
        key = radius, fill, edge, background
        if key not in cache:
            r = px(radius)
            # 长输入框用更宽的中段，减少水平平铺次数。
            width = 2 * r + (384 if fill == FIELD else 128) + 2
            height = 2 * r + px(16) + 2
            image = Image.new("RGB", (width * 4, height * 4), background)
            ImageDraw.Draw(image).rounded_rectangle((0, 0, width * 4 - 1, height * 4 - 1),
                                                    r * 4, fill, edge, width=4)
            photo(key, image, width, height)
        return cache[key]

    def rounded(name, radius, base, *states, background=WHITE):
        def shape(fill, edge=None):
            return tile(radius, fill, edge, background)
        style.element_create(name, "image", shape(*base),
                             *((state, shape(*colors)) for state, colors in states),
                             border=px(radius) + 1, padding=0, sticky="nsew",
                             width=px(radius) * 2 + 2, height=px(radius) * 2 + 2)

    rounded("Campus.Segment", 7, (WHITE,), ("selected", (TINT,)),
            ("focus", (WHITE, ACCENT)), ("active", (FIELD,)))
    for name, color in (("Idle", "#f0f2f5"), ("Live", "#def7ed"), ("Preview", "#fff3da")):
        rounded(name + ".pill", 9, (color,))
        style.layout(name + ".TLabel", [(name + ".pill", {"sticky": "nsew", "children": [
            ("Label.padding", {"sticky": "nsew", "children": [("Label.label", {"sticky": ""})]})]})])

    rounded("Campus.field", 7, (FIELD, LINE), ("disabled", (DISABLED,)),
            ("focus", (FIELD, ACCENT)), ("active", (FIELD, "#c4d1e6")))
    w, h = px(20), px(12)
    arrow = Image.new("RGB", (w * 4, h * 4), FIELD)
    ImageDraw.Draw(arrow).line([(0, h), (w, h * 3), (2 * w, h)], MUTED, px(6), joint="curve")
    style.element_create("Campus.downarrow", "image", photo("arrow", arrow, w, h))
    for kind in ("Entry", "Combobox"):
        inner = [(kind + ".padding", {"sticky": "nsew", "children": [
            (kind + ".textarea", {"sticky": "nsew"})]})]
        if kind == "Combobox":
            inner.insert(0, ("Campus.downarrow", {"side": "right", "sticky": ""}))
        style.layout("T" + kind, [("Campus.field", {"sticky": "nsew", "children": inner})])

    def switch(on):
        w, h = px(34), px(20)
        im = Image.new("RGB", (4 * w, 4 * h), WHITE)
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

    for name, fg in (("Idle", CONTROL), ("Live", SUCCESS), ("Preview", "#935b09")):
        style.configure(name + ".TLabel", foreground=fg, background=WHITE,
                        font=(FONT, 9), padding=(px(9), px(3)))
    for name, bg, hover, pressed, fg, edge in (
        ("TButton", WHITE, PANEL, LINE, CONTROL, "#d7dbe2"),
        ("Main.TButton", ACCENT, "#1c53d2", "#1744b4", WHITE, None),
        ("Add.TButton", ACCENT, "#1c53d2", "#1744b4", WHITE, None),
        ("Soft.TButton", TINT, "#dfeafe", "#d1e1fc", ACCENT, None),
        ("Delete.TButton", "#fff2f1", "#ffe5e3", "#fbd6d5", DANGER, None),
        ("Tool.TButton", WHITE, PANEL, LINE, CONTROL, None),
        ("Selected.Tool.TButton", SELECTED, "#d9ebff", "#c4dfff", CONTROL, None),
    ):
        inset = px(7) if name.endswith("Tool.TButton") else (px(13), px(7))
        style.configure(name, padding=inset, background=bg, foreground=fg,
                        anchor="center", borderwidth=0, width=0)
        style.map(name, foreground=[("disabled", "#79869a")])
        if rounded:
            backdrop = SELECTED if bg == SELECTED else WHITE
            element = "Campus." + name
            rounded(element, 7, (bg, edge), ("disabled", (DISABLED,)), ("pressed", (pressed,)),
                    ("focus", (bg, "#062e76" if bg == ACCENT else ACCENT)), ("active", (hover, edge)),
                    background=backdrop)
            style.layout(name, [(element, {"sticky": "nsew", "children": [
                ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": ""})]})
            ]})])
            outside(name, backdrop)
        else:
            style.map(name, background=[("disabled", DISABLED), ("pressed", pressed), ("active", hover)])
    style.configure("Main.TButton", font=(FONT, 10, "bold"), padding=(px(16), px(8)))
    style.configure("Add.TButton", font=(FONT, 10, "bold"), padding=(px(15), px(8)))
    if rounded:
        rounded("Campus.nav", 9, (RAIL,), ("focus", ("#284579", "#aacbff")),
                ("selected", (ACCENT,)), ("pressed", (NAV_LINE,)), ("active", ("#223657",)),
                background=RAIL)
    for kind in ("Button", "Radiobutton"):
        name = "Nav.T" + kind
        inner = [(kind + ".padding", {"sticky": "nsew", "children": [
            (kind + ".label", {"sticky": "w"})]})]
        style.configure(name, width=0, anchor="w", foreground=NAV_TEXT, background=RAIL,
                        padding=(px(12), px(8)), font=(FONT, 10))
        style.map(name, foreground=[("selected", WHITE), ("active", WHITE)])
        if rounded:
            style.layout(name, [("Campus.nav", {"sticky": "nsew", "children": inner})])
            outside(name, RAIL)
        else:
            style.layout(name, inner)
            style.map(name, background=[("selected", ACCENT), ("focus", NAV_LINE), ("active", NAV_LINE)])
    for name in ("TEntry", "TCombobox"):
        if rounded:
            outside(name, WHITE)
        style.configure(name, padding=(px(11), px(7)), fieldbackground=FIELD,
                        arrowcolor=MUTED, arrowsize=px(14), insertcolor=INK, selectbackground=ACCENT,
                        selectforeground=WHITE)
        style.map(name, bordercolor=[("focus", ACCENT)], fieldbackground=[("readonly", FIELD)],
                  selectbackground=[("!focus", "#dce8fc")], selectforeground=[("!focus", INK)])
    style.configure("Search.TEntry", padding=(px(33 if Image else 11), px(8), px(35), px(8)))
    style.configure("Address.TEntry", padding=(px(11), px(9)))
    style.map("TCombobox", selectbackground=[("readonly", FIELD), ("!focus", "#dce8fc")],
              selectforeground=[("readonly", INK), ("!focus", INK)])
    style.configure("TCheckbutton", padding=(0, 0, px(7), 0), font=(FONT, 9), foreground=MUTED)
    for name in ("TCheckbutton", "TRadiobutton"):
        style.map(name, background=[("active", WHITE)], foreground=[("active", ACCENT)])
    style.configure("Vertical.TScrollbar", troughcolor=FIELD, background="#d3dceb",
                    arrowsize=px(12), borderwidth=0, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", "#a3b4d0")])
