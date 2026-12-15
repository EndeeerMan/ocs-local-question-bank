"""OCS本地题库的 Windows 桌面界面。所有联网操作都在工作线程中执行。"""
import json
import queue
import secrets
import threading
import time
import tkinter as tk
from dataclasses import replace
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from . import APP_NAME
from .history import LogSession
from .model_catalog import list_models
from .model_params import fields_for, parse_params
from .pricing import Pricing
from .proxy import Proxy, ProxyError, check_provider, local_url, network_tip
from .questions import DEFAULT_PROMPT, default_body, make_request, validate_template
from .report import clean_message
from .settings import (AUTH, BASES, HOME, MISSING_IMAGE_POLICIES, PROTOCOLS, Provider, Settings, check_headers,
                       save)
from .template import build_template
from .ui_controls import (ACCENT, CONTROL, DANGER, FIELD, FONT, INK, LINE, MUTED, NAV_LINE, NAV_MUTED,
                          NAV_TEXT, PANEL, RAIL, TINT, WHITE, ResizeHost, app_icon, card, configure, icon,
                          outline, protocol_icon)
from .ui_history import LogWindow
from .ui_providers import PROTOCOL_LABELS, ProviderList, popup, shorten, tool, tooltip
from .ui_usage import UsageWindow
from .usage import UsageStore


def label(parent, caption="", *, size=10, bold=False, color=INK, **kw):
    return tk.Label(parent, text=caption, font=(FONT, size, "bold" if bold else "normal"),
                    bg=parent["bg"], fg=color, anchor="w", bd=0, **kw)


def button(parent, caption, action, style="TButton", image=""):
    return ttk.Button(parent, text=caption, style=style, command=action, cursor="hand2",
                      image=image, compound="left")


def line(parent):
    tk.Frame(parent, bg=LINE, height=1).pack(fill="x")


class App:
    def __init__(self, root, config: Settings):
        self.root, self.config = root, config
        root.title(APP_NAME)
        self.scale = max(1, root.winfo_fpixels("1i") / 96)
        # 在小屏高缩放下为设置表单和标题栏留出空间。只调整本程序的 Tk 字体和间距。
        limit = max(1, min(root.winfo_screenwidth() / 854, root.winfo_screenheight() / 512))
        if self.scale > limit:
            self.scale = limit
            root.tk.call("tk", "scaling", self.scale * 96 / 72)
        self.px = lambda n: round(n * self.scale)
        configure(root, self.px)
        self.events = queue.Queue()
        self.journal = LogSession(config)
        self.usage = UsageStore(config.history_folder)
        self.pricing = Pricing(HOME / "model-prices.json")
        self._closing = False
        self.reports, self.history = self.journal.reports, self.journal.history
        self.log_window = self.stats_window = None
        self.proxy = Proxy(self.events.put, on_question=self.journal.record_question,
                           on_usage=self.usage.record, estimate=self.pricing.cost)
        self.editing = False
        self.index = None
        self.header_data = {}
        self.catalog = []
        self.catalog_generation = 0
        self.protocol, self.name, self.url, self.key, self.model, self.auth = (tk.StringVar() for _ in range(6))
        self.exact = tk.BooleanVar()
        self.page = ResizeHost(root).content
        self.page.columnconfigure(1, weight=1)
        self.page.rowconfigure(1, weight=1)
        self.compact = self.narrow = False
        self.stacked = self.wide_editor = False
        self.page.bind("<Configure>", self._layout)
        self.cards = ProviderList(self.page, self)
        self._list_position = 0
        self._sidebar()
        self._top()
        self._body()
        self._bottom()
        self._select(config.active if config.providers else None)
        self.note("添加服务商后即可启动本地题库。" if not config.providers else "已读取配置，点击「启动服务」即可使用。")
        root.bind("<Control-s>", lambda _: self.commit(False) if self.editing else None)
        root.bind("<Control-f>", lambda _: self.open_search())
        root.bind("<Escape>", lambda _: self.back() if self.editing else self.close_search())
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._poll_job = root.after(100, self._poll)
        self.page.bind("<Destroy>", lambda _: root.after_cancel(self._poll_job))
        root.update_idletasks()
        available_w = root.winfo_screenwidth() - self.px(24)
        available_h = root.winfo_screenheight() - self.px(90)
        root.minsize(min(self.px(720), available_w), min(self.px(490), available_h))
        root.geometry(f"{min(self.px(1100), available_w)}x{min(self.px(710), available_h)}")

    def _layout(self, event):
        px = self.px
        narrow = event.width < px(820) or event.height < px(390)
        if self.narrow != narrow:
            self.narrow = narrow
            self._list_heading()
            if narrow:
                self.sidebar.grid_remove()
                self.nav_menu.pack(side="left", before=self.list_title, padx=(0, px(8)))
            else:
                self.nav_menu.pack_forget()
                if not self.editing:
                    self.sidebar.grid()
        stacked = event.width - (0 if narrow else px(196)) < px(784)
        if self.stacked != stacked:
            self.stacked = stacked
            self._place_toggle()
        wide = event.width >= px(930) and event.height >= px(595)
        if wide != self.wide_editor:
            self.wide_editor = wide
            self._place_advanced()
        compact = event.height < px(655)
        if compact == self.compact:
            return
        self.compact = compact
        self.toolbar.configure(pady=px(8 if compact else 14))
        self.cards.configure(pady=px(10 if compact else 18))
        self.connection_row.configure(pady=px(6 if compact else 11))
        self.footer.grid_configure(pady=px(4 if compact else 7))
        self.brand.configure(pady=px(10 if compact else 17))
        self.group.configure(pady=px(2 if compact else 9))
        self.form_card.pack_configure(pady=px(9 if compact else 18))
        if self.wide_editor:
            self.advanced_card.pack_configure(pady=px(9 if compact else 18))
        self._place_summary()

    def _icon(self, glyph, color=ACCENT, size=16, gap=0):
        return icon(self.root, glyph, color, self.px(size), self.px(gap))

    def _list_heading(self, *_):
        selected = self.cards.protocol.get()
        self.list_title.config(text=PROTOCOL_LABELS[selected] if self.narrow and selected else "服务商")

    def _sidebar(self):
        px = self.px
        self.sidebar = rail = tk.Frame(self.page, bg=RAIL, width=px(196))
        rail.grid(row=0, column=0, rowspan=4, sticky="ns")
        rail.pack_propagate(False)
        tk.Frame(rail, bg=NAV_LINE, width=1).pack(side="right", fill="y")
        self.brand = brand = tk.Frame(rail, bg=RAIL, padx=px(18), pady=px(17))
        brand.pack(fill="x")
        logo = app_icon(self.root, px(30))
        if logo:
            label(brand, image=logo).pack(side="left", padx=(0, px(9)))
        label(brand, APP_NAME, size=12, color=WHITE, bold=True).pack(side="left")
        tk.Frame(rail, bg=NAV_LINE, height=1).pack(fill="x", padx=px(18))
        self.group = group = tk.Frame(rail, bg=RAIL, padx=px(10), pady=px(9))
        group.pack(fill="x")
        label(group, "接口协议", size=9, color=NAV_MUTED).pack(anchor="w", padx=px(12), pady=px(6))
        # 显示器可用空间不足时，把侧栏的同一组操作放到标题菜单。
        self.compact_menu = menu = tk.Menu(self.page, tearoff=False)
        for key, title in (("", "全部服务商"), *PROTOCOL_LABELS.items()):
            art = (protocol_icon(self.root, key, px(17), px(9), dark=True) if key else
                   self._icon("\ue80a", WHITE, 17, 9))
            ttk.Radiobutton(group, text=title, image=art, compound="left", style="Nav.TRadiobutton",
                            value=key, variable=self.cards.protocol, cursor="hand2").pack(fill="x", pady=px(1))
            menu.add_radiobutton(label=title, value=key, variable=self.cards.protocol)

        links = tk.Frame(rail, bg=RAIL, padx=px(10), pady=px(10))
        links.pack(side="bottom", fill="x")
        menu.add_separator()

        def link(text, action, glyph):
            entry = button(links, text, action, "Nav.TButton", self._icon(glyph, NAV_TEXT, 17, 9))
            entry.pack(fill="x")
            menu.add_command(label=text, command=action)
            return entry

        self.stats_btn = link("用量统计", self.show_usage, "\ue9d2")
        link("查看日志", self.logs, "\ue8a5")
        tk.Frame(links, bg=NAV_LINE, height=1).pack(fill="x", padx=px(9), pady=px(7))
        link("本地设置", self.local_settings, "\ue713")

    def _top(self):
        px = self.px
        self.header = head = tk.Frame(self.page, bg=WHITE)
        head.grid(row=0, column=1, sticky="ew")
        self.toolbar = bar = tk.Frame(head, bg=WHITE, padx=px(22), pady=px(14))
        bar.pack(fill="x")
        line(head)
        self.home_bar = home = tk.Frame(bar, bg=WHITE)
        home.pack(fill="x")
        self.nav_menu = tool(home, self, "\ue700", "导航菜单", lambda: popup(self.compact_menu, self.nav_menu))
        self.list_title = label(home, "服务商", size=14, bold=True)
        self.list_title.pack(side="left")
        self.cards.protocol.trace_add("write", self._list_heading)
        count = outline(home, px, radius=8, fill=TINT, edge=TINT, padx=px(7))
        count.pack(side="left", padx=px(9))
        label(count, textvariable=self.cards.count, size=9, color=ACCENT, bold=True).pack()
        self.add_btn = button(home, "添加服务商", self.new, "Add.TButton", self._icon("\ue710", WHITE, 14, 5))
        self.add_btn.pack(side="right")
        self._search_bar(home)
        self.options = tk.Frame(bar, bg=WHITE)
        tool(self.options, self, "\ue72b", "返回列表", self.back).pack(side="left")
        self.heading = label(self.options, size=13, bold=True)
        self.heading.pack(side="left", padx=px(14))
        self.draft_status = label(self.options, size=9, color="#945309", bold=True)
        self.draft_status.pack(side="left")
        self.save_hint = label(self.options, "Ctrl+S  仅保存", size=9, color=MUTED)

    def _search_bar(self, parent):
        px = self.px
        self.search = entry = ttk.Entry(parent, textvariable=self.cards.query, width=23, style="Search.TEntry")
        entry.pack(side="right", padx=px(12))
        art = self._icon("\ue721", MUTED, 14)
        if art:
            lens = tk.Label(entry, image=art, bg=FIELD, bd=0)
            lens.place(x=px(11), rely=.5, anchor="w")
            lens.bind("<Button-1>", lambda _: self.open_search())
        hint = tk.Label(entry, text="搜索名称、模型或地址", font=(FONT, 9), fg=MUTED, bg=FIELD, bd=0)
        key = tk.Label(entry, text="Ctrl+F", font=(FONT, 8), fg=MUTED, bg=WHITE, padx=px(4), bd=0,
                       highlightthickness=1, highlightbackground=LINE)
        for part in (hint, key):
            part.bind("<Button-1>", lambda _: self.open_search())
        clear = tool(entry, self, "\ue711", "清除搜索", self.close_search, fallback="×")

        def sync(*_):
            key.place_forget()
            if self.cards.query.get():
                hint.place_forget()
                clear.place(relx=1, x=-px(3), rely=.5, anchor="e")
            else:
                clear.place_forget()
                if self.root.focus_get() is entry:
                    hint.place_forget()
                else:
                    hint.place(x=px(32 if art else 10), rely=.5, anchor="w")
                    if entry.winfo_width() >= hint.winfo_reqwidth() + key.winfo_reqwidth() + px(55):
                        key.place(relx=1, x=-px(9), rely=.5, anchor="e")

        self.cards.query.trace_add("write", sync)
        entry.bind("<FocusIn>", sync)
        entry.bind("<FocusOut>", sync)
        entry.bind("<Configure>", sync)
        sync()

    def _bottom(self):
        px = self.px
        self.connect = card(self.page, px, padx=15, pady=1)
        self.connect.grid(row=2, column=1, sticky="ew", padx=px(20))
        self.connection_row = block = tk.Frame(self.connect, bg=WHITE, pady=px(11))
        block.pack(fill="x")
        self.summary = summary = tk.Frame(block, bg=WHITE)
        summary.pack(fill="x", pady=(0, px(8)))
        label(summary, "OCS 接入", size=11, bold=True, image=self._icon("\ue71b", ACCENT, 17, 7),
              compound="left").pack(side="left")
        self.status = ttk.Label(summary)
        self.status.pack(side="left", padx=px(10))
        self.current_name = label(summary, size=9, color=MUTED)
        self.current_name.pack(side="left")
        self.address_row = addr = tk.Frame(block, bg=WHITE)
        addr.pack(fill="x")
        self.ocs_label = ttk.Label(addr, text="预览", style="Preview.TLabel")
        self.toggle_btn = button(block, "启动服务", self.toggle, "Main.TButton")
        self.copy_config = button(addr, "复制题库配置", self.copy_ocs, "Soft.TButton", self._icon("\ue8c8", gap=5))
        self.copy_config.pack(side="right")
        tooltip(self.copy_config, self, lambda: self.copy_hint)
        self.copy_address = button(addr, "复制地址", self.copy_native)
        self.copy_address.pack(side="right", padx=px(8))
        self.address = tk.StringVar()
        self.address_entry = ttk.Entry(addr, textvariable=self.address, state="readonly", style="Address.TEntry",
                                       width=1, font=("Consolas", 10))
        self.address_entry.pack(side="left", fill="x", expand=True)
        tooltip(self.address_entry, self, lambda: self.address.get() if self.address_entry.xview() != (0, 1) else "")
        self.footer = row = tk.Frame(self.page, bg=PANEL)
        row.grid(row=3, column=1, sticky="ew", padx=px(23), pady=px(7))
        label(row, image=self._icon("\ue9d9", MUTED, 14, 6)).pack(side="left")
        self.log_link = tk.Label(row, text="查看日志  ›", fg=ACCENT, bg=PANEL, font=(FONT, 9),
                                 bd=0, cursor="hand2", takefocus=1, highlightcolor=ACCENT,
                                 highlightbackground=PANEL, highlightthickness=1)
        self.log_link.pack(side="right", padx=(px(8), 0))
        for event in ("<Button-1>", "<Return>", "<space>"):
            self.log_link.bind(event, lambda _: self.logs())
        self.last = label(row, size=9, color=MUTED, width=1)
        self.last.pack(side="left", fill="x", expand=True)
        tooltip(self.last, self, lambda: self.last["text"] if
                self.cards.small.measure(self.last["text"]) > self.last.winfo_width() else "")

    def _place_toggle(self):
        # 窄窗把启动按钮移到状态行，为下方地址保留整行宽度。
        self.toggle_btn.pack_forget()
        if not self.editing:
            if self.stacked:
                self.toggle_btn.pack(in_=self.summary, side="right")
            else:
                self.toggle_btn.pack(in_=self.address_row, side="right", before=self.copy_config,
                                     padx=(self.px(10), 0))

    def _place_summary(self):
        if self.editing and self.compact:
            self.summary.pack_forget()
        elif not self.summary.winfo_manager():
            self.summary.pack(fill="x", before=self.address_row, pady=(0, self.px(8)))

    def _body(self):
        px = self.px
        self.cards.configure(pady=px(18))
        self.cards.grid(row=1, column=1, sticky="nsew", padx=px(20))
        self.editor = editor = tk.Frame(self.page, bg=PANEL, padx=px(20))
        self.form_card = box = card(editor, px, padx=20, pady=13)
        box.pack(fill="both", expand=True, pady=px(18))
        self.form_title = title = tk.Frame(box, bg=WHITE)
        label(title, "连接配置", size=12, bold=True).pack(side="left")
        self.protocol_badge = label(title, size=9, color=MUTED, compound="left")
        self.protocol_badge.pack(side="right")
        actions = tk.Frame(box, bg=WHITE)
        actions.pack(side="bottom", fill="x", pady=(px(12), 0))
        self.test_btn = button(actions, "测试连接", self.test, "Soft.TButton", self._icon("\ue774", gap=5))
        self.test_btn.pack(side="left")
        self.primary = button(actions, "保存并启动", lambda: self.commit(True), "Main.TButton",
                              self._icon("\ue74e", WHITE, 14, 6))
        self.primary.pack(side="right")
        button(actions, "仅保存", lambda: self.commit(False)).pack(side="right", padx=px(9))
        self._form_area(box)
        self._advanced_panel()

    def _advanced_panel(self):
        px = self.px
        self.advanced_card = side = card(self.editor, px, padx=18, pady=19)
        label(side, "高级设置", size=12, bold=True).pack(anchor="w", pady=(0, px(9)))
        self._advanced_rows = []
        for title, glyph, command, hint in (
            ("模型设置", "\ue9e9", self.edit_model, "配置输出上限、温度与推理参数"),
            ("题库提示词与请求体", "\ue943", self.edit_ocs, "修改提示词或预览图文请求"),
            ("附加请求头", "\ue8de", self.edit_headers, "为当前服务商添加自定义请求头"),
        ):
            if self._advanced_rows:
                line(side)
            slot = tk.Frame(side, bg=WHITE)
            slot.pack(fill="x", expand=True)
            # 同一个按钮在窄窗口移到顶栏，保留焦点、命令及已配置的项目数。
            action = button(self.page, title, command)
            label(slot, hint, size=9, color=MUTED).pack(side="bottom", anchor="w", pady=(px(8), px(8)))
            self._advanced_rows.append((action, slot, glyph))
        self.params_btn, self.prompt_btn, self.advanced = (row[0] for row in self._advanced_rows)
        self._place_advanced()

    def _place_advanced(self):
        px = self.px
        if self.wide_editor:
            self.save_hint.pack(side="right")
            self.form_title.pack(side="top", fill="x", before=self.viewport, pady=(px(6), px(3)))
            self.advanced_card.pack(side="right", fill="y", before=self.form_card,
                                    padx=(px(14), 0), pady=px(9 if self.compact else 18))
        else:
            self.save_hint.pack_forget()
            self.form_title.pack_forget()
            self.advanced_card.pack_forget()
        for action, slot, glyph in reversed(self._advanced_rows):
            action.pack_forget()
            if self.wide_editor:
                action.configure(image=self._icon(glyph, ACCENT, 16, 8), style="Soft.TButton")
                action.pack(in_=slot, fill="x", ipadx=px(18), pady=(px(8), 0))
            else:
                action.configure(image="", style="TButton")
                action.pack(in_=self.options, side="right", padx=(px(7), 0))
            action.lift()
        self._draft_hint()

    def _draft_hint(self, *_):
        if not self.editing:
            return
        try:
            changed = self.original != self._provider()
        except StopIteration:  # 来回切换时，组合框可能还未完成赋值。
            return
        self.draft_status.configure(text=("●  未保存修改" if self.wide_editor else "● 未保存") if changed else "")

    def open_search(self):
        if self.editing:
            return
        self.search.focus_set()
        self.search.selection_range(0, "end")

    def close_search(self):
        self.cards.query.set("")
        self.root.focus_set()

    def edit_provider(self, index):
        if self.editing and not self._discard():
            return
        if not self.editing:
            self._list_position = self.cards.position()
        self.editing = True
        self.sidebar.grid_remove()
        self.cards.grid_remove()
        self.home_bar.pack_forget()
        self.options.pack(fill="x")
        self.editor.grid(row=1, column=1, sticky="nsew")
        self._select(index)
        self.viewport.yview_moveto(0)
        self.name_entry.focus_set()
        self.name_entry.selection_range(0, "end")

    def _home(self, reveal=None):
        self.editing = False
        self.editor.grid_remove()
        if not self.narrow:
            self.sidebar.grid()
        self.options.pack_forget()
        self.home_bar.pack(fill="x")
        self.cards.grid()
        self._select(self.config.active if self.config.providers else None)
        self.root.focus_set()
        self.cards.restore(self._list_position, reveal)

    def back(self):
        if self._discard():
            self._home()

    def show_usage(self):
        if self.stats_window is None or not self.stats_window.winfo_exists():
            self.stats_window = UsageWindow(self)
        else:
            self.stats_window.deiconify()
            self.stats_window.lift()

    def _form_area(self, parent):
        # 小屏或高缩放下只滚动表单，顶部设置和底部保存操作始终可见。
        self.viewport = viewport = tk.Canvas(parent, bg=WHITE, bd=0, highlightthickness=0, width=1, height=1)
        scroll = ttk.Scrollbar(parent, command=viewport.yview)
        viewport.configure(yscrollcommand=scroll.set)
        viewport.pack(fill="both", expand=True)
        form = tk.Frame(viewport, bg=WHITE)
        window = viewport.create_window(0, 0, anchor="nw", window=form)

        previous = None

        def resize(_):
            nonlocal previous
            width, height = viewport.winfo_width(), viewport.winfo_height()
            content = max(height, form.winfo_reqheight())
            layout = width, content, content > height
            if layout == previous:
                return
            if previous is None or previous[2] != layout[2]:
                if content > height:
                    scroll.pack(side="right", fill="y", before=viewport, padx=(self.px(6), 0))
                elif previous is not None:
                    scroll.pack_forget()
                    viewport.yview_moveto(0)
            previous = layout
            viewport.itemconfigure(window, width=width, height=content)
            viewport.configure(scrollregion=(0, 0, width, content))

        def reveal(event):
            widget = event.widget
            if not scroll.winfo_manager() or not str(widget).startswith(str(form) + "."):
                return
            top = widget.winfo_rooty() - viewport.winfo_rooty() - self.px(24)
            bottom = top + widget.winfo_height() + self.px(32) - viewport.winfo_height()
            if top < 0 or bottom > 0:
                viewport.yview_moveto((viewport.canvasy(0) + (top if top < 0 else bottom)) / form.winfo_height())

        def wheel(event):
            if str(event.widget).startswith(str(viewport)):
                if scroll.winfo_manager() and event.delta:
                    viewport.yview_scroll(-2 if event.delta > 0 else 2, "units")
                return "break"

        # 无需滚动的窗口也要阻止组合框默认切换选项。展开的列表有独立的滚轮绑定。
        for combo in self._fields(form):
            combo.bind("<MouseWheel>", wheel)
        viewport.bind("<Configure>", resize)
        form.bind("<Configure>", resize)
        self.root.bind("<FocusIn>", reveal, add="+")
        self.root.bind("<MouseWheel>", wheel, add="+")

    def _fields(self, form):
        px = self.px
        form.columnconfigure((0, 1), weight=1, uniform="columns")
        for row in range(4):
            form.rowconfigure(row, weight=1)

        def field(row, col, title, span=1, hint=""):
            gap = px(9)
            cell = tk.Frame(form, bg=WHITE)
            cell.grid(row=row, column=col, sticky="ew", columnspan=span, pady=(px(10), 0),
                      padx=(gap if col else 0, gap if col == 0 and span == 1 else 0))
            cap = tk.Frame(cell, bg=WHITE)
            cap.pack(fill="x", pady=(0, px(5)))
            label(cap, title, size=10, bold=True).pack(side="left", padx=(px(2), 0))
            if hint:
                label(cap, hint, size=9, color=MUTED).pack(side="left", padx=px(8))
            return cell, cap

        cell, _ = field(0, 0, "服务商名称")
        self.name_entry = ttk.Entry(cell, textvariable=self.name, width=1)
        self.name_entry.pack(fill="x")
        cell, _ = field(0, 1, "上游接口协议")
        proto = ttk.Combobox(cell, textvariable=self.protocol, state="readonly", width=1, values=list(PROTOCOLS.values()))
        proto.pack(fill="x")
        proto.bind("<<ComboboxSelected>>", self._protocol_changed)
        cell, cap = field(1, 0, "API 地址", 2, "Base URL")
        ttk.Checkbutton(cap, text="使用完整地址", variable=self.exact).pack(side="right")
        ttk.Entry(cell, textvariable=self.url).pack(fill="x")
        self.preview = label(cell, color=MUTED, size=9, width=1)
        self.preview.pack(fill="x", pady=(px(4), 0), padx=px(2))
        cell, _ = field(2, 0, "API Key", 2, "由 Windows 加密保存")
        self.reveal = button(cell, "显示", self.toggle_key)
        self.reveal.pack(side="right", padx=(px(8), 0))
        self.key_entry = ttk.Entry(cell, textvariable=self.key, show="●")
        self.key_entry.pack(side="left", fill="x", expand=True)
        cell, _ = field(3, 0, "模型名", hint="可手填，接入题库时必填")
        self.fetch_btn = button(cell, "获取列表", self.fetch_models, image=self._icon("\ue72c", CONTROL, 13, 5))
        self.fetch_btn.pack(side="right", padx=(px(6), 0))
        self.model_box = ttk.Combobox(cell, textvariable=self.model, width=1, height=12)
        self.model_box.pack(side="left", fill="x", expand=True)
        self.model_box.bind("<KeyRelease>", self._filter_models)
        cell, _ = field(3, 1, "认证方式")
        auth = ttk.Combobox(cell, textvariable=self.auth, width=1, values=list(AUTH.values()), state="readonly")
        auth.pack(fill="x")
        for var in (self.url, self.model, self.protocol, self.exact):
            var.trace_add("write", self._preview)
        for var in (self.url, self.protocol, self.exact, self.auth, self.key):
            var.trace_add("write", self._clear_models)
        for var in (self.name, self.url, self.model, self.protocol, self.exact, self.auth, self.key):
            var.trace_add("write", self._draft_hint)
        return proto, self.model_box, auth

    def _provider(self):
        protocol = next(k for k, v in PROTOCOLS.items() if v == self.protocol.get())
        auth = next(k for k, v in AUTH.items() if v == self.auth.get())
        return Provider(name=self.name.get().strip(), protocol=protocol, url=self.url.get().strip(),
                        key=self.key.get().strip(), model=self.model.get().strip(), auth=auth,
                        exact=self.exact.get(), headers=self.header_data, ocs_prompt=self.ocs_prompt,
                        ocs_bodies=self.ocs_bodies, model_params=self.model_params)

    def _ocs_address(self):
        p = self._provider()
        self.protocol_badge.configure(text=PROTOCOL_LABELS[p.protocol],
                                      image=protocol_icon(self.root, p.protocol, self.px(17), self.px(6)))
        count = len(p.model_params.get(p.protocol, {}))
        self.params_btn.configure(text=f"模型设置 · {count}" if count else "模型设置")
        self.ocs_active = (self.index == self.config.active and bool(self.config.providers)
                           and p.protocol == self.config.current.protocol and p.model == self.config.current.model)
        try:
            p.validate_model()
            self.copy_hint = "" if self.ocs_active else "请先保存并启用此服务商。"
        except ValueError as error:
            self.copy_hint = str(error)
        self.copy_config.configure(state="disabled" if self.copy_hint else "normal")
        if self.ocs_active or not self.editing:
            self.ocs_label.pack_forget()
        elif not self.ocs_label.winfo_manager():
            self.ocs_label.pack(side="left", before=self.address_entry, padx=(0, self.px(8)))
        try:
            self.address.set(local_url(self.config.port, p.protocol, p.model))
        except ValueError:
            self.address.set("")
        available = self.address.get() and (self.editing or self.config.providers)
        self.copy_address.configure(state="normal" if available else "disabled")

    def _preview(self, *_):
        try:
            self._ocs_address()
            p = self._provider()
            p.validate_model(required=False)
            uri = urlsplit(p.endpoint(p.model or "MODEL"))
            value = "请求至  " + uri._replace(query="").geturl()
            color = MUTED
        except ValueError as error:
            value, color = str(error), DANGER
        except (StopIteration, tk.TclError):
            value = "请填写服务商提供的 HTTP(S) 地址。"
            color = DANGER
        self.preview.configure(text=value, fg=color)

    def _protocol_changed(self, _):
        current = self.url.get().strip().rstrip("/")
        new_base = BASES[self._provider().protocol]
        if current in BASES.values() and current != new_base and (self.key.get() or self.header_data):
            if not messagebox.askyesno("切换官方地址", f"要将地址改为 {new_base} 并沿用现有密钥和请求头吗？\n"
                                       "选择“否”会保留现有地址。"):
                return
        if not current or current in BASES.values():
            self.url.set(new_base)
            self.exact.set(False)

    def _select(self, index):
        if index != self.index:
            self.viewport.yview_moveto(0)
        self.index = index
        if index is None:
            protocol = self.cards.protocol.get() or "chat"
            p = Provider(protocol=protocol, url=BASES[protocol])
        else:
            p = self.config.providers[index]
        self.original = p
        self.header_data = p.headers
        self.ocs_prompt, self.ocs_bodies = p.ocs_prompt, p.ocs_bodies
        self.model_params = p.model_params
        for var, value in ((self.name, p.name), (self.auth, AUTH[p.auth]), (self.protocol, PROTOCOLS[p.protocol]),
                           (self.key, p.key), (self.url, p.url), (self.model, p.model), (self.exact, p.exact)):
            var.set(value)
        self.toggle_key(hide=True)
        self._refresh()

    def _refresh(self):
        running = self.proxy.server is not None
        has = bool(self.config.providers)
        px = self.px
        self.status.config(text="●  运行中" if running else "●  已停止",
                           style="Live.TLabel" if running else "Idle.TLabel")
        name = "当前服务商  " + self.config.current.name if has else "未选择服务商"
        self.current_name.config(text=shorten(name, self.cards.small, px(275)))
        self.toggle_btn.config(text="停止服务" if running else "启动服务",
                               style="Delete.TButton" if running else "Main.TButton",
                               image=self._icon("\ue71a", DANGER, 13, 5) if running else
                               self._icon("\ue768", WHITE if has else MUTED, 14, 5),
                               state="normal" if has else "disabled")
        self._place_summary()
        self._place_toggle()
        self.primary.config(text="保存并启用" if running else "保存并启动")
        self._ocs_address()
        self._draft_hint()
        self.heading.config(text="添加服务商" if self.index is None else "编辑服务商")
        self.advanced.config(text=f"附加请求头  {len(self.header_data)}" if self.header_data else "附加请求头")
        self.cards.refresh()

    def _discard(self):
        return self.original == self._provider() or messagebox.askyesno(
            "尚未保存", "放弃当前编辑的内容吗？", parent=self.root)

    def new(self):
        self.edit_provider(None)

    def toggle_key(self, hide=False):
        visible = bool(self.key_entry["show"]) and not hide
        self.key_entry.config(show="" if visible else "●")
        self.reveal.config(text="隐藏" if visible else "显示")

    def note(self, message):
        entry = time.strftime("%Y-%m-%d %H:%M:%S") + "    " + clean_message(self.config, message)
        self.journal.record_message(entry)
        self.last.configure(text=entry, fg=MUTED)

    def _drain_events(self):
        while not self.events.empty():
            item = self.events.get_nowait()
            if callable(item):
                item()
            elif isinstance(item, tuple):
                self.test_btn.config(state="normal", text="测试连接")
                self.note(item[0])
            else:
                self.note(item)

    def _poll(self):
        self._drain_events()
        if not self._closing:
            warning = self.journal.error or self.journal.capacity_warning()
            value = warning or (self.history[-1] if self.history else "")
            color = DANGER if warning else MUTED
            if self.last["text"] != value or self.last["fg"] != color:
                self.last.configure(text=value, fg=color)
        self._poll_job = self.root.after(100, self._poll)

    def _error(self, error):
        messagebox.showerror(APP_NAME, str(error), parent=self.root)

    def _save(self, config, *, start=False, stop=False, recheck_history=False):
        try:
            if config.providers and not stop and (self.proxy.server or start):
                self.proxy.apply(config, persist=save)
            else:
                save(config)
        except (ValueError, OSError, RuntimeError) as e:
            self._error(e)
            return False
        if stop or not config.providers:
            self.proxy.stop()
        # 已入队的运行记录仍属于旧目录和旧保存模式，不等下一次界面轮询。
        self._drain_events()
        self.config = config
        self.journal.configure(config, recheck=recheck_history)
        self.usage.configure(config.history_folder)
        self._refresh()
        return True

    def _confirm_destination(self, p, *, saved=False):
        if (p.key or p.headers) and urlsplit(p.url).scheme == "http" and urlsplit(p.url).hostname not in (
                "localhost", "127.0.0.1", "::1"):
            if not messagebox.askyesno("明文连接", "此站点使用 HTTP，密钥和请求内容会明文传输。确定继续吗？"):
                return False
        if not saved and self.index is not None and urlsplit(p.url).netloc != urlsplit(self.original.url).netloc:
            if (p.key and self.original.key == p.key) or (p.headers and p.headers == self.original.headers):
                return messagebox.askyesno("服务商地址已更改", "确认向新站点沿用原密钥或附加请求头吗？\n" + urlsplit(p.url).netloc)
        return True

    def commit(self, start):
        p = self._provider()
        try:
            p.validate()
            p.validate_model(required=False)
        except ValueError as e:
            return self._error(e)
        if not self._confirm_destination(p):
            return
        items = self.config.providers.copy()
        index = self.index
        if index is None:
            index = len(items)
            items.append(p)
        else:
            items[index] = p
        active = index if start else self.config.active
        if self._save(replace(self.config, providers=items, active=active), start=start):
            self.cards.query.set("")
            if self.cards.protocol.get() and self.cards.protocol.get() != p.protocol:
                self.cards.protocol.set("")
            self._home(reveal=index)
            # 保存备用项时，note 仍按当前启用项脱敏，先去除刚保存的服务商自身的凭据。
            name = clean_message(replace(self.config, active=index), p.name)
            self.note("已启用 " + name + "，可复制题库配置接入 OCS。" if start else "已保存 " + name + "。")

    def activate(self, index):
        if self.editing or index == self.config.active:
            return
        position = self.cards.position()
        if self._save(replace(self.config, active=index)):
            self._select(index)
            self.cards.restore(position, index)
            self.note("当前服务商已切换至 " + self.config.current.name + "。")

    def delete(self, i):
        if self.editing:
            return
        active = self.config.active
        hint = "\n本地服务会停止，请手动启动下一家服务商。" if i == active and self.proxy.server else ""
        if not messagebox.askyesno("删除服务商", f"确认删除「{self.config.providers[i].name}」及其密钥吗？" + hint):
            return
        items = self.config.providers.copy()
        del items[i]
        # 持久化成功后才停止当前服务，不能提前切到列表中的下一家。
        removing_active = i == active
        active = max(0, min(len(items) - 1, active - (i < active)))
        if self._save(replace(self.config, providers=items, active=active), stop=removing_active):
            if not items:
                self.cards.clear_filters()
            self._select(active if items else None)
            self.note("服务商已删除。")
        else:
            self._refresh()

    def toggle(self):
        if self.proxy.server:
            self.proxy.stop()
            self.note("本地服务已停止接收新请求。")
        else:
            if self.original != self._provider():
                return self._error("当前有未保存的修改，请点「保存并启动」。")
            try:
                self.proxy.apply(self.config)
                self.note("已启动 " + self.config.current.name + "，仅监听本机。")
            except (ValueError, OSError) as e:
                self._error(e)
        self._refresh()

    def _clear_models(self, *_):
        self.catalog_generation += 1
        self.catalog = []
        self.model_box.configure(values=())
        self.fetch_btn.configure(text="获取列表", state="normal")

    def _filter_models(self, event):
        if self.catalog and event.keysym not in ("Up", "Down", "Return", "Tab", "Escape"):
            query = self.model.get().strip().casefold()
            matches = [name for name in self.catalog if query in name.casefold()]
            self.model_box.configure(values=matches or self.catalog)

    def fetch_models(self):
        p, timeout = self._provider(), self.config.timeout
        try:
            p.validate()
        except ValueError as e:
            return self._error(e)
        if not self._confirm_destination(p):
            return
        version = self.catalog_generation
        self.fetch_btn.configure(text="获取中…", state="disabled")

        def complete(names, error):
            if version != self.catalog_generation:
                return
            self.fetch_btn.configure(text="获取列表", state="normal")
            if error:
                self.note("模型列表获取失败 · " + error)
                return
            self.catalog = names
            self.model_box.configure(values=names)
            self.note(f"已获取 {len(names)} 个模型。点击模型名右侧的下拉箭头，或输入关键词筛选。")

        def worker():
            names, error = [], ""
            try:
                names = list_models(p, timeout)
            except (ValueError, ProxyError) as e:
                error = str(e)
            except Exception as e:
                error = network_tip(e)[1]
            self.events.put(lambda: complete(names, error))

        try:
            threading.Thread(target=worker, daemon=True).start()
        except (RuntimeError, OSError):
            self.fetch_btn.configure(text="获取列表", state="normal")
            self._error("无法启动获取模型列表的任务，请稍后重试。")

    def test(self, index=None):
        if self.test_btn.instate(["disabled"]):
            return self.note("正在测试连接，请稍候。")
        p = self._provider() if index is None else self.config.providers[index]
        timeout, token = self.config.timeout, self.config.token
        try:
            p.validate()
            p.validate_model()
        except ValueError as e:
            return self._error(e)
        if not self._confirm_destination(p, saved=index is not None):
            return
        if not messagebox.askokcancel("测试连接", "向 " + urlsplit(p.url).netloc +
                                      " 发送一条简短文本测试请求，可能消耗少量额度。"):
            return
        if not self.proxy.activity.enter():
            return
        self.test_btn.config(state="disabled", text="测试中…")

        def worker():
            start = time.monotonic()
            try:
                check_provider(p, timeout, on_usage=self.usage.record, token=token)
                result = f"连接成功，用时 {time.monotonic() - start:.2f} 秒。"
            except ProxyError as e:
                result = f"HTTP {e.status}  {e}"
            except ValueError as e:
                result = str(e)
            except Exception as e:
                result = network_tip(e)[1]
            # 测试对象可能是未保存的草稿或备用服务商，主窗口此时可能已切换。
            message = clean_message(Settings([p], token=token), p.name + "  ·  " + result)
            self.events.put((message,))

        def run_test():
            try:
                worker()
            finally:
                self.proxy.activity.leave()

        try:
            threading.Thread(target=run_test, daemon=True).start()
        except (RuntimeError, OSError):
            self.proxy.activity.leave()
            self.test_btn.configure(state="normal", text="测试连接")
            self._error("无法启动连接测试，请稍后重试。")

    def copy(self, value, message):
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self.note(message)

    def copy_ocs(self):
        if not self.ocs_active or not self.config.current.model:
            return self._error("请先填写模型名，保存并启用当前服务商，再复制题库配置。")
        p = self.config.current
        try:
            p.validate_model()
            template = build_template(self.config.port, self.config.token, p.protocol, p.model)
        except ValueError as e:
            return self._error(e)
        self.copy(template,
                  f"已复制 {PROTOCOLS[p.protocol]} 题库配置，请粘贴到 OCS。" +
                  (" 含本地令牌，请勿分享。" if self.config.token else ""))

    def copy_native(self):
        address = self.address.get()
        if not address:
            return self._error("请检查当前的模型名。")
        self.copy(address, "已复制 " + self.protocol.get() + " 本地地址。" +
                  (" 当前仅预览，启用后生效。" if not self.ocs_active else "") +
                  (" 请把 MODEL 替换为模型名。" if address.endswith("/MODEL:generateContent") else ""))

    def _dialog(self, title):
        dlg = tk.Toplevel(self.root, bg=WHITE, padx=self.px(22), pady=self.px(16))
        dlg.withdraw()
        dlg.title(title)
        dlg.transient(self.root)
        dlg.bind("<Escape>", lambda _: dlg.destroy())
        return dlg

    def _show_dialog(self, dlg):
        owner = dlg.master
        dlg.update_idletasks()
        width = min(dlg.winfo_reqwidth(), dlg.winfo_screenwidth() - self.px(24))
        height = min(dlg.winfo_reqheight(), dlg.winfo_screenheight() - self.px(90))
        x = owner.winfo_rootx() + (owner.winfo_width() - width) // 2
        y = owner.winfo_rooty() + (owner.winfo_height() - height) // 2
        x = max(0, min(x, dlg.winfo_screenwidth() - width - self.px(16)))
        y = max(0, min(y, dlg.winfo_screenheight() - height - self.px(90)))
        dlg.minsize(width, height)
        dlg.geometry(f"{width}x{height}+{x}+{y}")
        if owner.winfo_viewable():
            dlg.deiconify()
        dlg.grab_set()

    def local_settings(self):
        dlg = self._dialog("本地服务设置")
        dlg.columnconfigure((0, 1), weight=1, uniform="columns")
        label(dlg, "本地服务设置", size=13, bold=True).grid(row=0, column=0, columnspan=2, sticky="w")
        fields = {}
        for name, key, pos, col, span in (
            ("监听端口 · 仅限 127.0.0.1", "port", 1, 0, 1),
            ("上游超时（秒）", "timeout", 1, 1, 1),
            ("OCS 最多重试次数 · 0 至 5 次", "ocs_retries", 3, 0, 1),
            ("图片下载 Referer · 留空不发送", "referer", 6, 0, 2),
            ("本地令牌 · 留空免验证", "token", 8, 0, 2),
        ):
            layout = dict(column=col, columnspan=span, sticky="ew",
                          padx=(self.px(8) if col else 0, self.px(8) if not col and span == 1 else 0))
            label(dlg, name).grid(row=pos, pady=(self.px(9), self.px(4)), **layout)
            row = tk.Frame(dlg, bg=WHITE)
            row.grid(row=pos + 1, **layout)
            value = fields[key] = tk.StringVar(value=str(getattr(self.config, key)))
            if key == "token":
                button(row, "生成", lambda: fields["token"].set(secrets.token_urlsafe(24))).pack(side="right", padx=(8, 0))
                button(row, "复制", lambda: self.copy(fields["token"].get(), "已复制本地令牌，请勿分享。")).pack(side="right", padx=(8, 0))
            ttk.Entry(row, textvariable=value, width=52 if span == 2 else 24, show="●" if key == "token" else "").pack(
                side="left", fill="x", expand=True)
            if key == "ocs_retries":
                label(dlg, "首次请求不计次数。重试共用超时时间，重新发送可能重复计费。",
                      size=9, color=MUTED).grid(row=5, sticky="w", columnspan=2, pady=(4, 0))
        label(dlg, "OCS 缺图处理").grid(row=3, column=1, sticky="w", padx=(self.px(8), 0),
                                        pady=(self.px(9), self.px(4)))
        missing = ttk.Combobox(dlg, values=tuple(MISSING_IMAGE_POLICIES.values()), state="readonly", width=22)
        missing.bind("<MouseWheel>", lambda _: "break")
        missing.set(MISSING_IMAGE_POLICIES[self.config.missing_images])
        missing.grid(row=4, column=1, sticky="ew", padx=(self.px(8), 0))
        merge = tk.BooleanVar(dlg, self.config.merge_ocs)
        merge_switch = ttk.Checkbutton(dlg, text="合并同时到达的相同 OCS 请求", variable=merge)
        merge_switch.grid(row=10, column=1, sticky="w", padx=(self.px(8), 0), pady=(self.px(10), 0))
        tooltip(merge_switch, self, lambda: "同一配置和题目请求共用进行中的模型调用。完成后不缓存答案。")
        ask_save = tk.BooleanVar(dlg, self.config.ask_save_logs_on_exit)
        ttk.Checkbutton(dlg, text="退出时询问是否保存日志", variable=ask_save).grid(
            row=10, column=0, sticky="w", pady=(self.px(10), 0))
        label(dlg, "更换端口或令牌后，请重新复制 OCS 题库配置。", size=9, color=ACCENT).grid(
            row=11, sticky="w", column=0, columnspan=2, pady=(self.px(10), 0))

        def accept():
            values = {k: v.get().strip() for k, v in fields.items()}
            try:
                values.update(port=int(values["port"]), timeout=int(values["timeout"]),
                              ocs_retries=int(values["ocs_retries"]))
            except ValueError:
                return messagebox.showerror("无法保存", "端口、超时和重试次数需要填写整数。", parent=dlg)
            if self._save(replace(self.config, ask_save_logs_on_exit=ask_save.get(),
                                  merge_ocs=merge.get(), missing_images=tuple(MISSING_IMAGE_POLICIES)[missing.current()],
                                  **values)):
                dlg.destroy()
                self.note("已更新本地设置。")

        button(dlg, "保存设置", accept, "Main.TButton").grid(row=11, column=1, sticky="e", pady=(self.px(10), 0))
        self._show_dialog(dlg)

    def edit_model(self):
        p = self._provider()
        proto = p.protocol
        dlg = self._dialog("模型设置 · " + PROTOCOLS[proto])
        label(dlg, p.model or "使用请求中的模型", size=12, bold=True, width=42).pack(fill="x")
        label(dlg, "留空沿用原配置。填写的参数优先于题库 JSON 同名字段，支持范围取决于具体模型。",
              color=MUTED, size=9).pack(fill="x", pady=(4, 5))
        hints = {
            "chat": "输出上限默认用 max_completion_tokens。部分中转站需要选择 max_tokens。",
            "responses": "推理强度与回答详细程度独立设置。图片精度只应用于图片块。",
            "anthropic": "enabled 需要手动预算。温度、Top P、Top K 仅适用于支持采样的模型或兼容站点。",
            "genai": "思考等级和预算二选一。部分模型会忽略采样参数。",
        }
        label(dlg, hints[proto], color=ACCENT, size=9).pack(fill="x", pady=(0, 3))
        form = tk.Frame(dlg, bg=WHITE)
        form.pack(fill="both", expand=True)
        columns = 3 if dlg.winfo_screenheight() < self.px(670) and dlg.winfo_screenwidth() >= self.px(850) else 2
        form.columnconfigure(tuple(range(columns)), weight=1, uniform="columns")
        previous = p.model_params.get(proto, {})
        controls = {}
        for index, (key, field) in enumerate(fields_for(proto).items()):
            wide = field.kind is list
            row, col = divmod(index, columns)
            # 停止词是各协议的最后一项。至少占两列，宽屏时可用完末行空位。
            if wide and col == columns - 1:
                row, col = row + 1, 0
            cell = tk.Frame(form, bg=WHITE)
            cell.grid(row=row, column=col, columnspan=columns-col if wide else 1, sticky="ew",
                      padx=(8 if col else 0, 0 if wide or col == columns - 1 else 8), pady=(9, 0))
            label(cell, field.title, color=MUTED, size=9).pack(fill="x", pady=(0, 3))
            value = previous.get(key, "")
            if wide:
                control = tk.Text(cell, width=45, height=2, font=(FONT, 10), relief="flat", bd=0,
                                  bg=FIELD, fg=INK, padx=8, pady=4, highlightthickness=1, highlightbackground=LINE,
                                  highlightcolor=ACCENT, undo=True)
                control.insert("1.0", "\n".join(v.replace("\n", r"\n") for v in value))
            elif field.choices:
                control = ttk.Combobox(cell, state="readonly", values=("默认", *field.choices), width=26)
                control.bind("<MouseWheel>", lambda _: "break")
                control.set(value or "默认")
            else:
                control = ttk.Entry(cell, width=26)
                control.insert(0, str(value))
            control.pack(fill="x")
            controls[key] = control

        def reset():
            for widget in controls.values():
                if isinstance(widget, tk.Text):
                    widget.delete("1.0", "end")
                elif isinstance(widget, ttk.Combobox):
                    widget.current(0)
                else:
                    widget.delete(0, "end")

        def apply(preview=False):
            values = {}
            for key, widget in controls.items():
                if isinstance(widget, tk.Text):
                    values[key] = widget.get("1.0", "end-1c")
                elif widget.get() != "默认":
                    values[key] = widget.get()
            try:
                options = parse_params(proto, values)
                drafts = dict(p.model_params)
                if options:
                    drafts[proto] = options
                else:
                    drafts.pop(proto, None)
                draft = replace(p, model_params=drafts)
                if preview:
                    self._sample(dlg, draft)
                    return
                self._sample_request(draft)
            except ValueError as e:
                return messagebox.showerror("模型参数有误", str(e), parent=dlg)
            self.model_params = drafts
            self._refresh()
            self.note("模型设置已应用到表单，保存服务商后生效。")
            dlg.destroy()

        footer = tk.Frame(dlg, bg=WHITE)
        footer.pack(fill="x", pady=(16, 0))
        button(footer, "恢复默认", reset).pack(side="left")
        button(footer, "应用到表单", apply, "Main.TButton").pack(side="right")
        button(footer, "预览图文请求", lambda: apply(True), "Soft.TButton").pack(side="right", padx=8)
        self._show_dialog(dlg)

    def edit_ocs(self):
        p = self._provider()
        proto = p.protocol
        dlg = self._dialog("题库提示词与请求体 · " + PROTOCOLS[proto])
        label(dlg, "系统提示词", size=12, bold=True).pack(fill="x")
        label(dlg, "可用变量  {{type}}  {{title}}  {{options}}  {{question}}  {{blank_count}}",
              color=MUTED, size=9).pack(fill="x", pady=(4, 6))

        def editor(height, font):
            box = tk.Frame(dlg, bg=FIELD)
            box.pack(fill="both", expand=True)
            text = tk.Text(box, width=74, height=height, font=font, wrap="char", undo=True,
                           bg=FIELD, fg=INK, bd=0, padx=10, pady=8, highlightthickness=1,
                           highlightbackground=LINE, highlightcolor=ACCENT)
            bar = ttk.Scrollbar(box, command=text.yview)
            bar.pack(side="right", fill="y")
            text.configure(yscrollcommand=bar.set)
            text.pack(fill="both", expand=True)
            return text

        def write(text, value):
            text.delete("1.0", "end")
            text.insert("1.0", value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2))

        prompt = editor(6, (FONT, 10))
        write(prompt, p.ocs_prompt)
        row = tk.Frame(dlg, bg=WHITE)
        row.pack(fill="x", pady=(12, 4))
        label(row, "请求体 JSON · " + PROTOCOLS[proto], bold=True).pack(side="left")
        button(row, "填入完整模板", lambda: write(body, default_body(proto))).pack(side="right")
        label(dlg, "填 {} 使用默认请求。{{content}} 包含完整图文。模型设置中已填写的参数优先。",
              color=MUTED, size=9).pack(fill="x", pady=(0, 6))
        body = editor(10 if dlg.winfo_screenheight() >= self.px(630) else 6, ("Consolas", 10))
        write(body, p.ocs_bodies.get(proto, {}))
        footer = tk.Frame(dlg, bg=WHITE)
        footer.pack(side="bottom", fill="x", pady=(14, 0), before=prompt.master)

        def apply(preview=False):
            try:
                custom = json.loads(body.get("1.0", "end-1c").strip() or "{}")
                validate_template(proto, custom)
                drafts = dict(p.ocs_bodies)
                if custom:
                    drafts[proto] = custom
                else:
                    drafts.pop(proto, None)
                draft = replace(p, ocs_prompt=prompt.get("1.0", "end-1c").strip(), ocs_bodies=drafts)
                if preview:
                    self._sample(dlg, draft)
                    return
            except json.JSONDecodeError as e:
                return messagebox.showerror("JSON 格式错误", f"请检查第 {e.lineno} 行、第 {e.colno} 列。", parent=dlg)
            except (ValueError, RecursionError) as e:
                return messagebox.showerror("请求体配置有误", str(e), parent=dlg)
            self.ocs_prompt, self.ocs_bodies = draft.ocs_prompt, drafts
            self._draft_hint()
            self.note("已应用到表单，请保存服务商。已接入的 OCS 题库无需重新复制。")
            dlg.destroy()

        def reset():
            write(prompt, DEFAULT_PROMPT)
            write(body, {})

        button(footer, "恢复默认", reset).pack(side="left")
        button(footer, "应用到表单", apply, "Main.TButton").pack(side="right")
        button(footer, "预览图文请求", lambda: apply(True), "Soft.TButton").pack(side="right", padx=8)
        self._show_dialog(dlg)

    @staticmethod
    def _sample_request(p, kind="single"):
        title, options = {
            "single": ("[图片1] 中问号处应填入哪个图形？", "[图片2]\n[图片3]\n[图片4]\n[图片5]"),
            "multiple": ("以下哪些图形与 [图片1] 全等？",
                         "原图向右平移两格\n旋转后的图形 [图片2]\n原图放大到两倍\n镜像后的图形 [图片3]"),
            "completion": ("图中有 ___ 个圆和 ___ 个三角形。[图片1]", ""),
            "short_answer": ("请描述 [图片1] 中图形的排列规律。", ""),
        }[kind]
        question = "\n".join(filter(None, (kind, title, options)))
        content = [{"type": "text", "text": question}]
        images = ["data:image/png;base64,iVBORw0KGgo="]
        images.extend("data:image/jpeg;base64," + data for data in ("/9j/4A==", "/9j/4Q==", "/9j/4g==", "/9j/4w=="))
        for index, url in enumerate(images[:question.count("[图片")], 1):
            content.append({"type": "text", "text": f"[图片{index}]"})
            content.append({"type": "image_url", "image_url": {"url": url}})
        sample = {"ocs_context": {"type": kind, "title": title, "options": options},
                  "messages": [{"role": "user", "content": content}]}
        body, *_ = make_request(replace(p, model=p.model or "MODEL"), "chat", sample)
        return body

    def _sample(self, parent, p):
        first = self._sample_request(p)
        win = tk.Toplevel(parent, bg=WHITE, padx=16, pady=16)
        win.withdraw()
        win.transient(parent)
        win.title("本地示例 · 不发起网络请求")
        row = tk.Frame(win, bg=WHITE)
        row.pack(fill="x", pady=(0, 8))
        label(row, "示例题型", bold=True).pack(side="left", padx=(0, 14))
        kind = tk.StringVar(win, value="single")
        label(win, "示例题目和图片仅供检查格式，图片数据已缩写。", color=MUTED).pack(fill="x", pady=(0, 10))
        text = tk.Text(win, width=74, height=22, font=("Consolas", 10), wrap="char", bg=FIELD, fg=INK,
                       relief="flat", padx=10, pady=10)
        bar = ttk.Scrollbar(win, command=text.yview)
        bar.pack(side="right", fill="y")
        text.configure(yscrollcommand=bar.set)
        text.pack(fill="both", expand=True)

        def display(body):
            text.config(state="normal")
            text.delete("1.0", "end")
            text.insert("1.0", json.dumps(body, ensure_ascii=False, indent=2))
            text.config(state="disabled")
            text.yview_moveto(0)

        def select():
            display(self._sample_request(p, kind.get()))

        for key, name in (("single", "单选"), ("multiple", "多选"), ("completion", "填空"), ("short_answer", "简答")):
            ttk.Radiobutton(row, text=name, variable=kind, value=key, command=select).pack(side="left", padx=(0, 14))
        display(first)

        def close(*_):
            win.destroy()
            parent.grab_set()

        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", close)
        self._show_dialog(win)

    def edit_headers(self):
        dlg = self._dialog("附加请求头")
        label(dlg, "附加请求头", size=13, bold=True).pack(fill="x", pady=(0, 6))
        label(dlg, '填写 JSON 对象，例如 {"X-Client": "OCS"}。同名字段会覆盖默认值。', color=MUTED).pack(fill="x")
        text = tk.Text(dlg, width=66, height=12, font=("Consolas", 10), bg=FIELD, fg=INK, bd=0,
                       padx=10, pady=8, highlightthickness=1, highlightbackground=LINE,
                       highlightcolor=ACCENT, undo=True)
        text.pack(fill="both", expand=True, pady=12)
        text.insert("1.0", json.dumps(self.header_data, indent=2, ensure_ascii=False))

        def accept():
            try:
                headers = json.loads(text.get("1.0", "end").strip() or "{}")
                check_headers(headers)
            except ValueError as e:
                return messagebox.showerror("请求头格式有误", str(e), parent=dlg)
            self.header_data = headers
            self._clear_models()
            self._refresh()
            dlg.destroy()

        button(dlg, "应用到表单", accept, "Main.TButton").pack(anchor="e")
        self._show_dialog(dlg)

    def logs(self):
        if self.log_window is None or not self.log_window.winfo_exists():
            self.log_window = LogWindow(self)
        else:
            self.log_window.deiconify()
            self.log_window.lift()

    def close(self):
        if self._closing or not self._discard():
            return
        self._closing_provider = self._provider()
        self._closing = True
        self._wait_requests()

    def _cancel_close(self):
        self.proxy.activity.resume()
        self._closing_provider = None
        self._closing = False

    def _wait_requests(self, next_prompt=0):
        active = self.proxy.activity.pause()
        if active:
            if time.monotonic() >= next_prompt:
                choice = messagebox.askyesnocancel(
                    "仍有请求正在处理", f"还有 {active} 个连接或测试正在处理。要等它们完成再退出吗？\n"
                    "选择“是”将暂停接收新请求，等待期间每 15 秒可重新选择。\n"
                    "选择“否”可能中断作答并遗漏报告或用量。取消将恢复接收请求。", parent=self.root)
                if choice is None:
                    return self._cancel_close()
                if not choice:
                    return self._finish_close()
                next_prompt = time.monotonic() + 15
            self.last.configure(text=f"正在等候 {active} 个请求完成，随后退出…")
            self.root.after(100, self._wait_requests, next_prompt)
            return
        self._finish_close()

    def _finish_close(self, saving=None):
        self._drain_events()
        if self.journal.pending:
            self.last.configure(text="正在完成日志保存，随后退出…")
            self.root.after(100, self._finish_close, saving)
            return
        if saving is not None and not saving.result():
            self._cancel_close()
            self._error(self.journal.error)
            return
        if self._provider() != self._closing_provider:
            if not self._discard():
                return self._cancel_close()
            self._closing_provider = self._provider()
        unsaved = self.journal.unsaved_questions()
        if unsaved and self.config.ask_save_logs_on_exit:
            choice = messagebox.askyesnocancel(
                "未保存的题目报告", f"有 {unsaved} 道题未存入当前日志目录，退出前保存本次记录吗？\n"
                f"{self.journal.archive.path.parent}\n选择“否”会丢弃未保存的记录。", parent=self.root)
            if choice is None:
                return self._cancel_close()
            if choice:
                self.root.after(100, self._finish_close, self.journal.save())
                return
        self.proxy.stop()
        while not self.events.empty():
            event = self.events.get_nowait()
            if isinstance(event, str):
                self.note(event)
        self.journal.close()
        self.usage.close()
        self.root.destroy()
