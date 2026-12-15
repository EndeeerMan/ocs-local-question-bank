"""首页的服务商卡片。筛选只改变显示顺序，不改变设置中的编号。"""
import re
import tkinter as tk
from tkinter import font, ttk
from urllib.parse import urlsplit

from .settings import PROTOCOLS
from .ui_controls import (ACCENT, BLUE, CONTROL, FONT, INK, LINE, MUTED, PANEL, SELECTED, WHITE,
                          icon, outline, protocol_icon)


PROTOCOL_LABELS = {
    "chat": "Chat Completions", "responses": "Responses",
    "anthropic": "Anthropic", "genai": "Gemini",
}
_ICON_BG = {"chat": "#ddf6f0", "responses": "#e2ecff", "anthropic": "#ffede2", "genai": "#efeaff"}


def endpoint_label(url):
    # 自定义路径和查询串可能包含凭据，只展示来源和常见版本号。
    uri = urlsplit(url)
    path = uri.path.rstrip("/")
    version = path if re.fullmatch(r"/v\d+(?:alpha\d*|beta\d*)?", path) else ""
    return f"{uri.scheme}://{uri.netloc.rsplit('@', 1)[-1]}{version}"


def shorten(text, face, width):
    if face.measure(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if face.measure(text[:middle] + "…") <= width:
            low = middle
        else:
            high = middle - 1
    return text[:low] + "…"


def tool(parent, app, glyph, caption, command, *, selected=False, fallback=None):
    """图标按钮可通过 Tab 和空格操作。缺少图标字体时直接显示文字。"""
    art = icon(app.root, glyph, CONTROL, app.px(16))
    button = ttk.Button(parent, image=art, text=caption if art else fallback or caption,
                        compound="image" if art else "text",
                        cursor="hand2", command=command,
                        style="Selected.Tool.TButton" if selected else "Tool.TButton")
    if art:
        tooltip(button, app, lambda: caption)
    return button


def tooltip(widget, app, get_text):
    """仅在指针停留且文字有内容时展示提示。"""
    timer = tip = None

    def show():
        nonlocal timer, tip
        timer = None
        if not widget.winfo_viewable():
            return
        text = get_text()
        if not text:
            return
        tip = tk.Toplevel(widget, takefocus=False)
        tip.withdraw()
        tip.overrideredirect(True)
        tk.Label(tip, text=text, bg=INK, fg=WHITE, font=(FONT, 9), wraplength=app.px(440),
                 padx=app.px(9), pady=app.px(4)).pack()
        tip.update_idletasks()
        x = widget.winfo_rootx() + (widget.winfo_width() - tip.winfo_reqwidth()) // 2
        y = widget.winfo_rooty() + widget.winfo_height() + app.px(3)
        x = max(app.root.winfo_rootx(), min(x, app.root.winfo_rootx() + app.root.winfo_width() - tip.winfo_reqwidth()))
        if y + tip.winfo_reqheight() > app.root.winfo_rooty() + app.root.winfo_height():
            y = widget.winfo_rooty() - tip.winfo_reqheight() - app.px(3)
        tip.geometry(f"+{x}+{y}")
        tip.deiconify()

    def hide(_):
        nonlocal timer, tip
        if timer:
            widget.after_cancel(timer)
            timer = None
        if tip:
            tip.destroy()
            tip = None

    def hover(event):
        nonlocal timer
        hide(event)
        timer = widget.after(500, show)

    widget.bind("<Enter>", hover)
    for sequence in ("<Leave>", "<ButtonPress>", "<Unmap>", "<Destroy>"):
        widget.bind(sequence, hide)


def popup(menu, anchor):
    menu.tk_popup(anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height())


class ProviderList(tk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, bg=PANEL)
        self.app = app
        self.query = tk.StringVar(self)
        self.protocol = tk.StringVar(self)
        self.count = tk.StringVar(self)
        self.query.trace_add("write", self._filter)
        self.protocol.trace_add("write", self._filter)
        self.names = font.Font(root=app.root, family=FONT, size=11, weight="bold")
        self.normal = font.Font(root=app.root, family=FONT, size=10)
        self.small = font.Font(root=app.root, family=FONT, size=9)
        self.rows = {}
        self._cards = {}
        self.signature = None
        self.bar = ttk.Scrollbar(self)
        self.canvas = canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=PANEL, width=1, height=1,
                                         yscrollcommand=self.bar.set, yscrollincrement=1)
        self.bar.configure(command=canvas.yview)
        canvas.pack(fill="both", expand=True)
        self.inner = tk.Frame(canvas, bg=PANEL)
        self.inner.columnconfigure(0, weight=1)
        self.slot = canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._resize)
        canvas.bind("<Configure>", self._resize)
        self.empty = outline(self, app.px, radius=14, padx=app.px(32), pady=app.px(20))
        self.empty_icon = tk.Label(self.empty, bg=WHITE, bd=0)
        self.empty_icon.pack(pady=(0, app.px(12)))
        self.empty_title = tk.Label(self.empty, font=(FONT, 13, "bold"), bg=WHITE, fg=INK)
        self.empty_title.pack()
        self.empty_detail = tk.Label(self.empty, font=(FONT, 10), bg=WHITE, fg=MUTED)
        self.empty_detail.pack(pady=(app.px(5), 0))
        self.empty_action = ttk.Button(self.empty, style="Soft.TButton", cursor="hand2")
        self.empty_action.pack(pady=(app.px(16), 0))
        app.root.bind("<MouseWheel>", self._wheel, add=True)
        app.root.bind("<FocusIn>", self._reveal, add=True)

    def _resize(self, _):
        width, height = self.canvas.winfo_width(), self.inner.winfo_reqheight()
        self.canvas.itemconfigure(self.slot, width=width)
        self.canvas.configure(scrollregion=(0, 0, width, height))
        if self.rows and height > self.canvas.winfo_height():
            if not self.bar.winfo_manager():
                self.bar.pack(side="right", fill="y", before=self.canvas, padx=(self.app.px(6), 0))
        elif self.bar.winfo_manager():
            self.bar.pack_forget()
            self.canvas.yview_moveto(0)

    def _wheel(self, event):
        if event.delta and self.bar.winfo_manager() and str(event.widget).startswith(str(self) + "."):
            step = self.app.px(54)
            self.canvas.yview_scroll(-step if event.delta > 0 else step, "units")
            return "break"

    def _reveal(self, event):
        if self.bar.winfo_manager() and str(event.widget).startswith(str(self.inner) + "."):
            row = event.widget
            while row.master is not self.inner:
                row = row.master
            self.see(row)

    def see(self, row):
        top = self.canvas.canvasy(0)
        height = self.canvas.winfo_height()
        y = row.winfo_y()
        bottom = y + row.winfo_height()
        if y < top or bottom > top + height:
            pos = y if y < top else min(y, bottom - height + self.app.px(8))
            self.canvas.yview_moveto(max(0, pos) / max(1, self.inner.winfo_height()))

    def position(self):
        first, last = self.canvas.yview()
        return 1 if first and last == 1 else first

    def restore(self, position, reveal=None):
        # 先让接入栏和替换过的卡片排好，再恢复位置，避免用编辑页的视口高度计算偏移。
        self.update_idletasks()
        self.canvas.yview_moveto(position)
        if reveal in self.rows:
            self.see(self.rows[reveal])

    def _filter(self, *_):
        old = tuple(self.rows)
        self.refresh()
        if old != tuple(self.rows):
            self.canvas.yview_moveto(0)

    def clear_filters(self):
        if self.query.get():
            self.query.set("")
        if self.protocol.get():
            self.protocol.set("")

    def refresh(self):
        config = self.app.config
        query = self.query.get().strip().casefold()
        selected = self.protocol.get()
        entries = [(p.name, endpoint_label(p.url), p.model, p.protocol, i == config.active)
                   for i, p in enumerate(config.providers)]
        visible = tuple(i for i, (name, url, model, protocol, _) in enumerate(entries)
                        if (not selected or protocol == selected) and
                        (not query or query in " ".join((name, url, model, PROTOCOLS[protocol])).casefold()))
        signature = (entries, visible)
        if self.signature == signature:
            return
        # 筛选只隐藏已有行。删除、换序或更换当前服务商时，原编号对应的展示内容可能已变。
        previous = self.signature[0] if self.signature else ()
        self.signature = signature
        for index in tuple(self._cards):
            if index >= len(entries) or previous[index] != entries[index]:
                self._cards.pop(index).destroy()
        for index in self.rows.keys() - set(visible):
            if index in self._cards:
                self._cards[index].grid_remove()
        self.rows.clear()
        for index in visible:
            if index not in self._cards:
                self._cards[index] = self._row(index, *entries[index])
            row = self.rows[index] = self._cards[index]
            if not row.winfo_manager():
                row.grid(row=index, column=0, sticky="ew", pady=(0, self.app.px(10)))
        self.count.set(str(len(self.rows)))
        if self.rows:
            self.empty.place_forget()
            self._resize(None)
        else:
            self.bar.pack_forget()
            filtered = bool(entries)
            self.empty_icon.configure(image=icon(self.app.root, "\ue721" if filtered else "\ue968",
                                                 ACCENT, self.app.px(34)))
            self.empty_title.configure(text="没有匹配的服务商" if filtered else "添加第一家服务商")
            self.empty_detail.configure(text="试试其他协议或搜索词。" if filtered else
                                        "填入接口地址、密钥和模型名后，就可以接入 OCS。")
            self.empty_action.configure(text="清除筛选" if filtered else "添加服务商",
                                        style="Soft.TButton" if filtered else "Main.TButton",
                                        image=self.app._icon("\ue711" if filtered else "\ue710",
                                                             ACCENT if filtered else WHITE, 14, 6), compound="left",
                                        command=self.clear_filters if filtered else self.app.new)
            self.empty.place(relx=0.5, rely=0.46, anchor="center")

    def _row(self, index, name, url, model, protocol, active):
        app, px = self.app, self.app.px
        bg = SELECTED if active else WHITE
        row = outline(self.inner, px, fill=bg, edge=BLUE if active else LINE, radius=11,
                      padx=px(14), pady=px(12))
        tint = _ICON_BG[protocol]
        badge = outline(row, px, radius=11, fill=tint, edge=tint, width=px(42), height=px(42))
        badge.pack(side="left", padx=(px(2), px(13)))
        monogram = tk.Label(badge, image=protocol_icon(app.root, protocol, px(23)),
                            text=name.strip()[:1].upper(), font=(FONT, 11, "bold"), bg=tint, fg=CONTROL, bd=0)
        monogram.place(relx=.5, rely=.5, anchor="center")
        edit = lambda: app.edit_provider(index)
        activate = lambda: app.activate(index)
        test = lambda: app.test(index)
        menu = tk.Menu(row, tearoff=False)
        if not active:
            menu.add_command(label="启用此服务商", command=activate)
        menu.add_command(label="测试连接", command=test)
        menu.add_command(label="编辑服务商", command=edit)
        menu.add_separator()
        menu.add_command(label="删除服务商…", command=lambda: app.delete(index))
        more = tool(row, app, "\ue712", "更多操作", lambda: popup(menu, more), selected=active, fallback="更多")
        more.pack(side="right")
        tool(row, app, "\ue70f", "编辑服务商", edit, selected=active).pack(side="right", padx=(0, px(4)))
        tool(row, app, "\ue774", "测试连接", test, selected=active, fallback="测试").pack(side="right", padx=(0, px(4)))
        if not active:
            tool(row, app, "\ue768", "启用此服务商", activate).pack(side="right", padx=(0, px(4)))
        else:
            tk.Frame(row, bg=bg, width=px(34), height=1).pack(side="right")
        tk.Frame(row, bg=LINE, width=1, height=px(26)).pack(side="right", padx=(0, px(10)))

        info = tk.Frame(row, bg=bg)
        info.pack(side="left", fill="x", expand=True, pady=px(1))
        details = tk.Frame(info, bg=bg)
        details.pack(side="right", padx=(px(10), px(12)))
        model_label = tk.Label(details, bg=bg, fg=INK, font=self.normal, bd=0, padx=0, pady=0)
        model_label.pack(anchor="w")
        api = tk.Label(details, text=PROTOCOL_LABELS[protocol], bg=bg, fg=MUTED,
                       font=self.small, bd=0, padx=0, pady=0)
        api.pack(anchor="w", pady=(px(4), 0))
        details.configure(height=model_label.winfo_reqheight() + api.winfo_reqheight() + px(4))
        details.pack_propagate(False)
        identity = tk.Frame(info, bg=bg)
        identity.pack(fill="x", expand=True)
        heading = tk.Frame(identity, bg=bg)
        heading.pack(fill="x")
        title = tk.Label(heading, text=name, font=self.names, bg=bg, fg=INK, bd=0, padx=0, pady=0)
        title.pack(side="left")
        marker = None
        if active:
            chip = outline(heading, px, fill=ACCENT, edge=ACCENT, radius=8, padx=px(6))
            chip.pack(side="left", padx=(px(9), 0))
            marker = tk.Label(chip, text="使用中", bg=ACCENT, fg=WHITE, font=(FONT, 8, "bold"),
                              image=icon(app.root, "\ue73e", WHITE, px(11), px(4)), compound="left", bd=0)
            marker.pack()
        site = tk.Label(identity, text=url, bg=bg, fg=MUTED, anchor="w", font=self.small, bd=0, padx=0, pady=0)
        site.pack(fill="x", pady=(px(4), 0))

        def fit(event):
            space = event.width - (marker.master.winfo_reqwidth() + px(12) if marker else 0)
            title.configure(text=shorten(name, self.names, max(0, space)))
            site.configure(text=shorten(url, self.small, event.width))

        def fit_model(event):
            width = min(px(245), max(px(112), event.width * 2 // 5))
            details.configure(width=width)
            model_label.configure(text=shorten(model or "跟随请求", self.normal, width))

        info.bind("<Configure>", fit_model)
        identity.bind("<Configure>", fit)
        for target, full in ((title, name), (site, url), (model_label, model)):
            tooltip(target, app, lambda w=target, s=full: s if w["text"] != s else "")
        for target in (row, badge, monogram, info, identity, heading, site, title, details, api, model_label, marker):
            if target is None:
                continue
            target.bind("<Double-Button-1>", lambda _: activate())
            target.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))
        return row
