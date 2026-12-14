"""首页的服务商卡片。筛选只改变显示顺序，不改变设置中的编号。"""
import re
import tkinter as tk
from tkinter import font, ttk
from urllib.parse import urlsplit

from campus_ui import BLUE, CONTROL, FONT, INK, MUTED, SELECTED, WHITE, icon, outline
from settings import PROTOCOLS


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


def tool(parent, app, glyph, caption, command, *, selected=False):
    """图标按钮可通过 Tab 和空格操作。缺少图标字体时直接显示文字。"""
    art = icon(app.root, glyph, CONTROL, app.px(16))
    button = ttk.Button(parent, image=art, text=caption, compound="image" if art else "text",
                        cursor="hand2", command=command,
                        style="Selected.Tool.TButton" if selected else "Tool.TButton")
    if not art:
        return button
    timer = tip = None

    def show():
        nonlocal timer, tip
        timer = None
        if not button.winfo_viewable():
            return
        tip = tk.Toplevel(button, takefocus=False)
        tip.withdraw()
        tip.overrideredirect(True)
        tk.Label(tip, text=caption, bg=INK, fg=WHITE, font=(FONT, 9),
                 padx=app.px(9), pady=app.px(4)).pack()
        tip.update_idletasks()
        x = button.winfo_rootx() + (button.winfo_width() - tip.winfo_reqwidth()) // 2
        y = button.winfo_rooty() + button.winfo_height() + app.px(3)
        tip.geometry(f"+{x}+{y}")
        tip.deiconify()

    def hide(_):
        nonlocal timer, tip
        if timer:
            button.after_cancel(timer)
            timer = None
        if tip:
            tip.destroy()
            tip = None

    def hover(event):
        nonlocal timer
        hide(event)
        timer = button.after(500, show)

    button.bind("<Enter>", hover)
    for sequence in ("<Leave>", "<ButtonPress>", "<Unmap>", "<Destroy>"):
        button.bind(sequence, hide)
    return button


def popup(menu, anchor):
    menu.tk_popup(anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height())


class ProviderList(tk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, bg=WHITE)
        self.app = app
        self.query = tk.StringVar(self)
        self.query.trace_add("write", self._filter)
        self.names = font.Font(root=app.root, family=FONT, size=11, weight="bold")
        self.normal = font.Font(root=app.root, family=FONT, size=10)
        self.rows = {}
        self.signature = None
        self.bar = ttk.Scrollbar(self)
        self.canvas = canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=WHITE, width=1, height=1,
                                         yscrollcommand=self.bar.set, yscrollincrement=app.px(18))
        self.bar.configure(command=canvas.yview)
        canvas.pack(fill="both", expand=True)
        self.inner = tk.Frame(canvas, bg=WHITE)
        self.slot = canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._resize)
        canvas.bind("<Configure>", self._resize)
        self.empty = tk.Frame(self, bg=WHITE)
        self.empty_title = tk.Label(self.empty, font=(FONT, 14, "bold"), bg=WHITE, fg=INK)
        self.empty_title.pack()
        self.empty_action = ttk.Button(self.empty, style="Soft.TButton")
        self.empty_action.pack(pady=(app.px(14), 0))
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
        if self.bar.winfo_manager() and str(event.widget).startswith(str(self) + "."):
            self.canvas.yview_scroll(-3 if event.delta > 0 else 3, "units")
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
        if y < top or y + row.winfo_height() > top + height:
            self.canvas.yview_moveto(max(0, y - self.app.px(12)) / max(1, self.inner.winfo_height()))

    def _filter(self, *_):
        self.canvas.yview_moveto(0)
        self.refresh()

    def refresh(self):
        config = self.app.config
        query = self.query.get().strip().casefold()
        entries = [(i, p.name, endpoint_label(p.url), p.model, p.protocol) for i, p in enumerate(config.providers)]
        signature = (entries, config.active, query)
        if self.signature == signature:
            return
        self.signature = signature
        for row in self.rows.values():
            row.destroy()
        self.rows.clear()
        for index, name, url, model, protocol in entries:
            if query and query not in " ".join((name, url, model, PROTOCOLS[protocol])).casefold():
                continue
            self.rows[index] = self._row(index, name, url, model, index == config.active)
        if self.rows:
            self.empty.place_forget()
        else:
            self.bar.pack_forget()
            self.empty_title.configure(text="没有匹配的服务商" if query else "还没有服务商")
            self.empty_action.configure(text="清除搜索" if query else "添加第一家服务商",
                                        command=self.app.close_search if query else self.app.new)
            self.empty.place(relx=0.5, rely=0.43, anchor="center")

    def _row(self, index, name, url, model, active):
        app, px = self.app, self.app.px
        bg = SELECTED if active else WHITE
        row = outline(self.inner, px, fill=bg, edge=BLUE if active else "#dfe3eb", radius=11,
                      padx=px(15), pady=px(10))
        row.pack(fill="x", pady=(0, px(9)))
        badge = outline(row, px, fill=bg, radius=8, width=px(36), height=px(36))
        badge.pack(side="left", padx=(px(8), px(13)))
        monogram = tk.Label(badge, text=name.strip()[:1].upper(), font=(FONT, 11, "bold"), bg=bg, fg=CONTROL)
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
        more = tool(row, app, "\ue712", "更多操作", lambda: popup(menu, more), selected=active)
        more.pack(side="right")
        for glyph, title, action in (("\ue70f", "编辑服务商", edit), ("\ue756", "测试连接", test)):
            tool(row, app, glyph, title, action, selected=active).pack(side="right", padx=(0, px(6)))
        if active:
            tk.Label(row, text="使用中", bg=bg, fg=INK, font=(FONT, 10)).pack(side="right", padx=(0, px(13)))
            tk.Label(row, text="●", bg=bg, fg=BLUE, font=(FONT, 9)).pack(side="right", padx=(0, px(3)))
        else:
            tool(row, app, "\ue768", "启用此服务商", activate).pack(side="right", padx=(0, px(6)))

        info = tk.Frame(row, bg=bg)
        info.pack(side="left", fill="x", expand=True, pady=px(1))
        heading = tk.Frame(info, bg=bg)
        heading.pack(fill="x")
        title = tk.Label(heading, text=name, font=self.names, bg=bg, fg=INK, bd=0, padx=0, pady=0)
        title.pack(side="left")
        if model:
            chip = outline(heading, px, fill=bg, edge="#cfd7e2", radius=8, padx=px(7))
            chip.pack(side="left", padx=px(9))
            tk.Label(chip, text=shorten(model, self.normal, px(178)), bg=bg, fg=MUTED,
                     font=(FONT, 9), bd=0, padx=0, pady=0).pack()
        site = tk.Label(info, text=url, bg=bg, fg="#51647d", anchor="w", font=self.normal, bd=0, padx=0, pady=0)
        site.pack(fill="x", pady=(px(3), 0))

        def fit(event):
            space = event.width - (chip.winfo_reqwidth() + px(23) if model else 0)
            title.configure(text=shorten(name, self.names, max(px(50), space)))
            site.configure(text=shorten(url, self.normal, event.width))

        info.bind("<Configure>", fit)
        for target in (row, badge, monogram, info, heading, site, title):
            target.bind("<Double-Button-1>", lambda _: activate())
            target.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))
        return row
