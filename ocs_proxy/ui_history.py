"""本次记录和本地历史共用同一个只读报告视图。"""
import re
import sqlite3
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from . import APP_NAME
from .report import render_html
from .settings import PROTOCOLS
from .ui_controls import (ACCENT, DANGER, FIELD, FONT, INK, LINE, MUTED, PANEL, ResizeHost, SUCCESS, TINT,
                          WHITE, card, icon)
from .ui_providers import shorten, tool
from .ui_report import QUESTION_HEADER, WARNING, QuestionView


_READ_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError)
_STAMP = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d    ")
_REQUEST = re.compile(r"([1-5]\d\d)   (\S+ → [^\n]+?)    (\d+\.\d+ s)    ")


def _styles(window, px):
    style = ttk.Style(window)
    style.configure("Log.Treeview", rowheight=px(37), font=(FONT, 9), borderwidth=0,
                    background=WHITE, fieldbackground=WHITE, bordercolor=WHITE)
    style.map("Log.Treeview", background=[("selected", TINT)], foreground=[("selected", ACCENT)])
    style.configure("Log.Treeview.Heading", font=(FONT, 9, "bold"), foreground=MUTED,
                    background=FIELD, borderwidth=0, relief="flat", padding=(px(3), px(7)))
    style.configure("Log.TNotebook", background=WHITE, borderwidth=0, bordercolor=WHITE,
                    darkcolor=WHITE, lightcolor=WHITE, tabmargins=0)
    tab = "Log.TNotebook.Tab"
    style.layout(tab, [("Campus.Segment", {"sticky": "nsew", "children": [
        ("Notebook.padding", {"sticky": "nsew", "children": [("Notebook.label", {"sticky": ""})]})
    ]})])
    inset = (px(16), px(7))
    style.configure(tab, font=(FONT, 10, "bold"), foreground=MUTED, padding=inset)
    style.map(tab, foreground=[("selected", ACCENT), ("active", INK)], padding=[("selected", inset)],
              background=[("selected", WHITE), ("!selected", WHITE)])
    style.configure("Log.TMenubutton", foreground=DANGER, arrowcolor=DANGER, background=WHITE,
                    padding=(px(8), px(7)), width=0, borderwidth=0, relief="flat")
    style.map("Log.TMenubutton", background=[("active", FIELD)])


def _text(parent, px):
    box = ttk.Frame(parent)
    box.pack(fill="both", expand=True)
    text = tk.Text(box, width=1, height=1, font=("Consolas", 10), wrap="char", bd=0,
                   padx=px(12), pady=px(10), spacing3=px(3), highlightthickness=0,
                   bg=FIELD, fg=INK, state="disabled")
    bar = ttk.Scrollbar(box, command=text.yview)
    bar.pack(side="right", fill="y")
    text.configure(yscrollcommand=bar.set)
    text.pack(fill="both", expand=True)
    return text


def _write(text, value):
    text.configure(state="normal")
    text.delete("1.0", "end")
    text.insert("1.0", value)
    text.configure(state="disabled")
    text.yview_moveto(0)


def _excerpt(question):
    # 列表只省略固定题型前缀。搜索、右侧正文和导出均保留完整内容。
    sample = question[:300]
    header = QUESTION_HEADER.match(sample)
    if header:
        sample = sample[header.end():].removeprefix("题干  ").partition("\n\n")[0]
    return " ".join(sample.split())


def _read_page(fetch, page, size, *args):
    total, rows = fetch(*args, offset=page * size)
    if page and not rows:
        page = 0
        total, rows = fetch(*args)
    return page, total, rows


class LogWindow(tk.Toplevel):
    def __init__(self, app):
        px = app.px
        super().__init__(app.root, bg=PANEL, padx=px(14), pady=px(12))
        self.store, self.history = app.reports, app.history
        self.app, self.journal = app, app.journal
        self.local = not self.store.snapshot()[1] and self.journal.archive.path.is_file()
        self.page = self.msg_page = self.total = self.msg_total = 0
        self.msg_revision = None
        self._read_errors = {}
        self._reader = ThreadPoolExecutor(max_workers=2, thread_name_prefix="OCS-history")
        self._reads = {}
        self._read_timer = self._search_timer = self._clearing = None
        self._displayed = None
        self.current = self.revision = self.timer = None
        self.copy_timers = {}
        self._width_jobs = {}
        self._last_status = None
        self._row_text = {}
        self._row_font = font.Font(self, family=FONT, size=9)
        self._model_font = font.Font(self, family=FONT, size=12, weight="bold")
        self.last_history = ()
        self._activity_size = None
        self.title(f"运行日志 · {APP_NAME}")
        self.bind("<Escape>", self._escape)
        width, height = min(px(1080), self.winfo_screenwidth()-30), min(px(800), self.winfo_screenheight()-90)
        self.minsize(min(width, px(845)), min(height, px(570)))
        self.geometry(f"{width}x{height}")
        _styles(self, px)
        content = ResizeHost(self).content
        self._toolbar(content)
        body = card(content, px, padx=16, pady=12)
        body.pack(fill="both", expand=True)
        self.pages = ttk.Notebook(body, style="Log.TNotebook")
        reports = ttk.Frame(self.pages, padding=(0, px(12), 0, 0))
        activity = ttk.Frame(self.pages, padding=(0, px(12), 0, 0))
        self.pages.add(reports, text="题目报告")
        self.pages.add(activity, text="运行记录")
        self._activity_panel(activity)
        self.pages.bind("<<NotebookTabChanged>>", self._change_tab)

        left = ttk.Frame(reports, width=px(352))
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        tk.Frame(reports, width=1, bg=LINE).pack(side="left", fill="y", padx=px(14))
        right = ttk.Frame(reports)
        right.pack(fill="both", expand=True)

        row = ttk.Frame(left)
        row.pack(fill="x", pady=(0, px(10)))
        self.filter = ttk.Combobox(row, values=("全部", "成功", "失败", "需核对"), state="readonly", width=6)
        self.filter.current(0)
        self.filter.pack(side="right", padx=(px(8), 0))
        self.filter.bind("<<ComboboxSelected>>", self._filter)
        self.filter.bind("<MouseWheel>", lambda _: "break")
        self._search_bar(row)

        bottom = ttk.Frame(left)
        bottom.pack(side="bottom", fill="x", pady=(px(8), 0))
        self.clear_button = ttk.Button(bottom, text="清空本次报告", command=self.clear, style="Delete.TButton")
        if not self.local:
            self.clear_button.pack(side="right")
        self.counter = ttk.Label(bottom, foreground=MUTED, font=(FONT, 9))
        self.counter.pack(side="left")
        tree = self.rows = ttk.Treeview(left, columns=("time", "title", "answer"), show="headings",
                                        selectmode="browse", style="Log.Treeview")
        self._row_icons = {state: icon(app.root, glyph, color, px(13)) for state, glyph, color in
                           (("ok", "\ue73e", SUCCESS), ("failed", "\ue783", DANGER),
                            ("review", "\ue7ba", WARNING))}
        self.summary = ttk.Frame(self.pages)
        self.counts = {}
        ttk.Label(self.summary, text="本页", font=(FONT, 9), foreground=MUTED).pack(side="left")
        for state, color in (("ok", SUCCESS), ("review", WARNING), ("failed", DANGER)):
            label = ttk.Label(self.summary, foreground=color, font=(FONT, 9, "bold"),
                              image=self._row_icons[state], compound="left")
            label.pack(side="left", padx=(px(16), 0))
            self.counts[state] = label
        if all(self._row_icons.values()):
            tree.configure(show="tree headings")
            tree.column("#0", width=px(24), minwidth=px(24), stretch=False)
            ttk.Style(self).layout("Log.Treeview.Item", [
                ("Treeitem.padding", {"sticky": "nswe", "children": [
                    ("Treeitem.image", {"sticky": ""})]})])
        for name, text, w in (("time", "时间", 68), ("title", "题目", 140), ("answer", "答案", 68)):
            anchor = "center" if name == "answer" else "w"
            tree.heading(name, text=text, anchor=anchor)
            tree.column(name, width=px(w), minwidth=px(35), stretch=name == "title", anchor=anchor)
        tree.tag_configure("failed", foreground=DANGER)
        tree.tag_configure("review", foreground=WARNING)
        tree.tag_configure("stripe", background="#f7f9fc")
        bar = ttk.Scrollbar(left, command=tree.yview)
        bar.pack(side="right", fill="y")
        tree.configure(yscrollcommand=bar.set)
        tree.pack(fill="both", expand=True)
        tree.bind("<<TreeviewSelect>>", self._select)
        self._fit_rows()
        tree.bind("<ButtonRelease-1>", self._schedule_fit)
        tree.bind("<Configure>", self._schedule_fit)
        self.details = ttk.Frame(right)
        head = ttk.Frame(self.details)
        head.pack(fill="x")
        self.export_button = ttk.Button(head, text="导出 HTML", command=self.export, style="Soft.TButton",
                                        image=app._icon("\ue896", ACCENT, 14, 6), compound="left")
        self.export_button.pack(side="right")
        self.badge = tk.Label(head, bd=0, font=(FONT, 9, "bold"), padx=px(9), pady=px(4))
        self.badge.pack(side="left", padx=(0, px(9)))
        self.heading = ttk.Label(head, width=1, font=self._model_font, foreground=INK)
        self.heading.pack(fill="x", expand=True, side="left")
        self._watch_width(self.heading, lambda _: self._report_header())
        self.info = ttk.Label(self.details, foreground=MUTED, font=(FONT, 9), justify="left", width=1)
        self.info.pack(fill="x", pady=(px(3), px(9)))
        self._watch_width(self.info, lambda _: self._report_header())
        tk.Frame(self.details, bg=LINE, height=1).pack(fill="x", pady=(0, px(8)))
        self.tabs = ttk.Notebook(self.details, style="Log.TNotebook")
        self.tabs.pack(fill="both", expand=True)
        self.view = QuestionView(self.tabs, px)
        self.tabs.add(self.view, text="题目与答案")
        self.request = self._json_tab("实际请求", "图片数据已缩写，发送的图片见“题目与答案”。")
        self.response = self._json_tab("返回 OCS", "本地题库返回给 OCS 的响应内容。")
        self.empty = ttk.Frame(right)
        empty_icon = icon(app.root, "\ue8a5", "#809acb", px(36))
        if empty_icon:
            ttk.Label(self.empty, image=empty_icon).pack(pady=(0, px(12)))
        self.empty_title = ttk.Label(self.empty, font=(FONT, 13, "bold"), anchor="center")
        self.empty_title.pack(fill="x")
        self.empty_hint = ttk.Label(self.empty, font=(FONT, 10), foreground=MUTED, justify="center",
                                    anchor="center", wraplength=px(340))
        self.empty_hint.pack(fill="x", pady=(px(8), 0))

        foot = ttk.Frame(body)
        foot.pack(side="bottom", fill="x", pady=(px(10), 0))
        self.pages.pack(fill="both", expand=True)
        self.paging = ttk.Frame(foot)
        self.next = ttk.Button(self.paging, text="下一页", command=lambda: self._turn(1), width=6)
        self.next.pack(side="right")
        self.position = ttk.Label(self.paging, foreground=MUTED)
        self.position.pack(side="right", padx=px(8))
        self.prev = ttk.Button(self.paging, text="上一页", command=lambda: self._turn(-1), width=6)
        self.prev.pack(side="right")
        self.status = ttk.Label(foot, font=(FONT, 9), width=1, justify="left")
        self.status.pack(side="left", fill="x", expand=True)
        self._watch_width(self.status, lambda w: self.status.configure(wraplength=max(px(180), w - px(6))))
        self._action = None
        self._show(None)
        self._update()

    def _watch_width(self, widget, apply):
        # 首次显示立即布局。连续拖动时合并宽度变化，忽略重新换行产生的高度变化。
        width = 0

        def flush():
            self._width_jobs.pop(widget, None)
            apply(width)

        def resize(event):
            nonlocal width
            if event.width <= 1 or event.width == width:
                return
            first = not width
            width = event.width
            if first:
                apply(width)
            elif widget not in self._width_jobs:
                self._width_jobs[widget] = self.after(50, flush)

        widget.bind("<Configure>", resize)

    def _search_bar(self, parent):
        px = self.app.px
        self.query = tk.StringVar(self)
        self.search = entry = ttk.Entry(parent, textvariable=self.query, width=8, style="Search.TEntry")
        entry.pack(fill="x", expand=True)
        art = self.app._icon("\ue721", MUTED, 14)
        if art:
            lens = tk.Label(entry, image=art, bg=FIELD, bd=0)
            lens.place(x=px(11), rely=.5, anchor="w")
            lens.bind("<Button-1>", lambda _: entry.focus_set())
        hint = tk.Label(entry, text="搜索题目、答案或模型    Ctrl+F", font=(FONT, 9), fg=MUTED, bg=FIELD, bd=0)
        hint.bind("<Button-1>", lambda _: entry.focus_set())
        clear = tool(entry, self.app, "\ue711", "清空搜索", lambda: self.query.set(""), fallback="×")

        def sync(*_):
            hint.place_forget()
            clear.place_forget()
            if self.query.get():
                clear.place(relx=1, x=-px(3), rely=.5, anchor="e")
            elif self.focus_get() is not entry:
                hint.place(x=px(32 if art else 10), rely=.5, anchor="w")

        def changed(*_):
            sync()
            self._filter(debounce=True)

        def focus(_):
            self.pages.select(0)
            entry.focus_set()
            entry.select_range(0, "end")
            return "break"

        self.query_trace = self.query.trace_add("write", changed)
        entry.bind("<FocusIn>", sync)
        entry.bind("<FocusOut>", sync)
        self.bind("<Control-f>", focus)
        sync()

    def _escape(self, event):
        if event.widget is self.search and self.query.get():
            self.query.set("")
        else:
            self.destroy()
        return "break"

    def _activity_panel(self, parent):
        px = self.app.px
        tools = ttk.Frame(parent)
        tools.pack(fill="x", pady=(0, px(8)))
        self.activity_count = ttk.Label(tools, font=(FONT, 9), foreground=MUTED)
        self.activity_count.pack(side="left")
        self.latest = ttk.Button(tools, text="回到最新", style="Soft.TButton", command=self._latest,
                                 image=self.app._icon("\ue74b", ACCENT, 14, 6), compound="left")
        self.latest.pack(side="right")
        self.activity = text = _text(parent, px)
        text.configure(bg=WHITE, font=(FONT, 10), spacing1=px(8), spacing3=px(8),
                       spacing2=px(4), padx=px(4), pady=0)
        text.tag_configure("stamp", foreground=MUTED, font=("Consolas", 10))
        text.tag_configure("route", foreground=INK, font=(FONT, 10, "bold"))
        text.tag_configure("time", foreground=ACCENT, font=("Consolas", 10))
        for tag, fg in (("ok", SUCCESS), ("failed", DANGER), ("review", WARNING)):
            text.tag_configure(tag, foreground=fg, font=("Consolas", 11, "bold"))
        text.tag_configure("failed_row", background="#fff2f1")
        text.tag_configure("review_row", background="#fff8e7")
        text.tag_configure("stripe", background="#f6f8fc")
        text.tag_lower("stripe")
        text.tag_raise("sel")
        self.activity_empty = tk.Label(text, text="暂无运行记录", bg=WHITE, fg=MUTED, font=(FONT, 11))

    def _latest(self):
        if self.msg_page:
            self._turn(-self.msg_page)
        else:
            self.activity.yview_moveto(1)

    def _toolbar(self, parent):
        px = self.app.px
        tools = card(parent, px, padx=18, pady=12)
        tools.pack(fill="x", pady=(0, px(12)))
        row = ttk.Frame(tools)
        row.pack(fill="x")
        ttk.Label(row, text="运行日志", font=(FONT, 14, "bold"), image=self.app._icon("\ue9d9", ACCENT, 22, 9),
                  compound="left").pack(side="left", padx=(0, px(14)))
        self.scope = ttk.Combobox(row, values=("本次运行", "本地历史"), state="readonly", width=10)
        self.scope.current(int(self.local))
        self.scope.pack(side="left")
        self.scope.bind("<<ComboboxSelected>>", self._switch)
        self.scope.bind("<MouseWheel>", lambda _: "break")
        self.save_button = ttk.Button(row, text="保存本次", command=self.save_now, style="Main.TButton",
                                      image=self.app._icon("\ue74e", WHITE, 15, 6), compound="left")
        self.save_button.pack(side="right")
        self.bundle_button = ttk.Button(row, text="保存并打包 ZIP", command=self.package, style="Soft.TButton")
        self.bundle_button.pack(side="right", padx=px(8))
        self.auto = tk.BooleanVar(self, self.journal.auto)
        self.check = ttk.Checkbutton(row, text="自动保存新记录", variable=self.auto, command=self._auto)
        self.check.pack(side="right", padx=px(8))
        self.paths = paths = ttk.Frame(tools)
        self.paths_button = ttk.Button(row, text="目录与清理", command=self._toggle_paths)
        self._compact = None
        parent.bind("<Configure>", self._layout_tools)
        clear = ttk.Menubutton(paths, text="清空日志", style="Log.TMenubutton")
        menu = tk.Menu(clear, tearoff=False)
        for name, scope in (("仅清空本次运行", "memory"), ("仅清空本地历史", "local"), ("清空本次和本地", "both")):
            menu.add_command(label=name, command=lambda s=scope: self.clear_logs(s))
        clear.configure(menu=menu)
        clear.pack(side="right")
        self.clear_menu = clear
        self.folder_button = ttk.Button(paths, text="选择目录", command=self.choose_folder)
        self.folder_button.pack(side="right", padx=px(8))
        ttk.Label(paths, text="日志目录", foreground=MUTED, image=self.app._icon("\ue838", MUTED, 16, 6),
                  compound="left").pack(side="left", padx=(0, px(10)))
        self.folder = tk.StringVar(self, value=str(self.journal.archive.path.parent))
        self.folder_entry = ttk.Entry(paths, textvariable=self.folder, font=(FONT, 9), foreground=MUTED,
                                      state="readonly", width=1)
        self.folder_entry.pack(fill="x", side="left", expand=True)
        # 长路径优先露出当前目录名，仍可选中并复制完整路径。
        self._watch_width(self.folder_entry, lambda _: self.folder_entry.xview_moveto(1))

    def _layout_tools(self, event):
        compact = event.height < self.app.px(600)
        if self._compact == compact:
            return
        self._compact = compact
        if compact:
            self.paths_button.pack(side="left", padx=self.app.px(8))
        else:
            self.paths_button.pack_forget()
        self._toggle_paths(show=not compact)

    def _toggle_paths(self, *, show=None):
        if show is None:
            show = not self.paths.winfo_manager()
        if show:
            self.paths.pack(fill="x", pady=(self.app.px(6), 0))
        else:
            self.paths.pack_forget()
        self.paths_button.configure(text="收起目录" if show else "目录与清理")

    def _clear_rows(self):
        self.rows.delete(*self.rows.get_children())
        self._row_text.clear()
        self.summary.place_forget()

    def _switch(self, *_):
        self._cancel_search()
        self._cancel_reads()
        self._read_errors.clear()
        self.local = self.scope.current() == 1
        self.page = self.msg_page = self.total = self.msg_total = 0
        self.revision = self.msg_revision = None
        self._clear_rows()
        self._display_messages(())
        if self.local:
            self.clear_button.pack_forget()
            self.counter.configure(text="正在读取…")
        else:
            self.clear_button.pack(side="right")
        self._show(None)
        self._refresh()
        self._messages()

    def _auto(self):
        if not self.app._save(replace(self.app.config, auto_save_logs=self.auto.get())):
            self.auto.set(self.journal.auto)
        self._status()

    def choose_folder(self):
        directory = self.journal.archive.path.parent
        path = filedialog.askdirectory(parent=self, title="选择日志目录，也可以选择已解压的历史目录",
                                        initialdir=directory if directory.is_dir() else directory.parent)
        if not path:
            return
        config = replace(self.app.config, log_directory=str(Path(path).resolve()))
        if self.app._save(config, recheck_history=True):
            self.folder.set(str(self.journal.archive.path.parent))
            self.folder_entry.xview_moveto(1)
            self.scope.current(int(self.journal.archive.path.is_file()))
            self._switch()
            self._status()

    def save_now(self):
        self.app._drain_events()
        self._action = self.journal.save()
        self._status()

    def package(self):
        path = filedialog.askdirectory(parent=self, title="选择 ZIP 输出目录（包含本次记录及当前目录的全部历史）")
        if path:
            self.app._drain_events()
            self._action = self.journal.save(path)
            self._status()

    def clear_logs(self, scope):
        memory, local = scope != "local", scope != "memory"
        target = {"memory": "本次运行的题目和运行记录", "local": "当前日志目录里的全部本地历史",
                  "both": "本次记录及当前日志目录里的全部本地历史"}[scope]
        extra = "" if not local else f"\n{self.journal.archive.path}\n"
        if local and not memory:
            extra += "本次记录会保留，再次手动保存时会重新写入。\n"
        if not messagebox.askyesno("清空日志", f"确认清空{target}？\n{extra}已导出的 HTML、ZIP 和其他文件会保留。", parent=self):
            return
        self.app._drain_events()
        if memory:
            self.journal.clear_memory()
            self.app.last.configure(text="")
        if local:
            self._action = self._clearing = self.journal.clear_local()
        self._switch()
        self._status()

    def _change_tab(self, *_):
        if self.pages.index("current") == 0 and self._row_text:
            self.summary.place(relx=1, y=self.app.px(17), anchor="e")
        else:
            self.summary.place_forget()
        self._pager()

    def _pager(self):
        if self.pages.index("current") == 0:
            page, total, size = self.page, self.total, 100
        else:
            page, total, size = self.msg_page, self.msg_total, 200
        pages = max(1, (total + size - 1) // size) if self.local else 1
        position = f"{page + 1} / {pages}"
        if self.position["text"] != position:
            self.position.configure(text=position)
            self.prev.configure(state="normal" if page else "disabled")
            self.next.configure(state="normal" if page + 1 < pages else "disabled")
            if pages > 1:
                self.paging.pack(side="right", before=self.status)
            else:
                self.paging.pack_forget()

    def _turn(self, delta):
        if self.pages.index("current") == 0:
            self.page += delta
            self.revision = None
            self._cancel_reads("reports")
            self._clear_rows()
            self.counter.configure(text="正在读取…")
            self._show(None)
            self._refresh()
        else:
            self.msg_page += delta
            self.msg_revision = None
            self._cancel_reads("messages")
            self._display_messages(())
            self._messages()
        self._pager()

    def _status(self):
        busy = self._action is not None and not self._action.done()
        # 轮询时保持未变化的控件，避免重复绘制整组按钮。
        if self.save_button.instate(["disabled"]) != busy:
            for button in (self.save_button, self.bundle_button, self.clear_menu, self.folder_button, self.check):
                button.configure(state="disabled" if busy else "normal")
        error = next(iter(self._read_errors.values()), "") or self.journal.error
        unsaved = self.journal.unsaved_questions()
        hint = "自动保存新记录已开启。" if self.journal.auto else "手动保存。"
        note = self.journal.notice or hint + " 本地文件含题图和答案，未加密。"
        if unsaved:
            note = f"待保存 {unsaved} 题　·　{hint} 本次最多保留 {self.store.limit} 题，约 128 MiB。"
        warning = self.journal.capacity_warning()
        if warning:
            note = warning
        if self.journal.evicted_questions:
            note = f"内存已淘汰 {self.journal.evicted_questions} 题　·　{note}"
        if busy or self.journal.pending:
            note = "正在处理日志，请稍候…"
        status = error or note, DANGER if error else WARNING if warning else MUTED
        if status != self._last_status:
            self.status.configure(text=status[0], foreground=status[1])
            self._last_status = status

    def _json_tab(self, title, hint):
        tab = ttk.Frame(self.tabs, padding=(0, self.app.px(8), 0, 0))
        self.tabs.add(tab, text=title)
        tools = ttk.Frame(tab)
        tools.pack(fill="x", pady=(0, 6))
        def copy():
            value = text.get("1.0", "end-1c")
            if value:
                self.clipboard_clear()
                self.clipboard_append(value)
                caption.configure(text="已复制脱敏后的 JSON")
                if tab in self.copy_timers:
                    self.after_cancel(self.copy_timers[tab])
                self.copy_timers[tab] = self.after(1600, lambda: caption.configure(text=hint))

        ttk.Button(tools, text="复制 JSON", command=copy, style="Soft.TButton").pack(side="right")
        caption = ttk.Label(tools, text=hint, font=(FONT, 9), foreground=MUTED, width=1)
        caption.pack(side="left", expand=True, fill="x")
        text = _text(tab, self.app.px)
        return text

    def _update(self):
        self._refresh()
        self._messages()
        self._status()
        self.timer = self.after(400, self._update)

    @property
    def history_busy(self):
        return bool(self._reads or self._search_timer or (self.local and self._clearing))

    def _cancel_search(self):
        if self._search_timer is not None:
            self.after_cancel(self._search_timer)
            self._search_timer = None

    def _cancel_reads(self, *kinds):
        # 已开始的读取不能强制取消。移除 Future 后，即使晚到也不会再显示。
        for kind in kinds or tuple(self._reads):
            job = self._reads.pop(kind, None)
            if job:
                job.cancel()

    def _read(self, kind, function, *args):
        # 不把窗口、Tk 变量或控件传给工作线程。只在 Tk 线程轮询当前请求。
        self._cancel_reads(kind)
        self._read_errors.pop(kind, None)
        self._reads[kind] = self._reader.submit(function, *args)
        if self._read_timer is None:
            self._read_timer = self.after(30, self._poll_reads)

    def _poll_reads(self):
        self._read_timer = None
        for kind, job in tuple(self._reads.items()):
            if not job.done() or self._reads.get(kind) is not job:
                continue
            del self._reads[kind]
            try:
                result = job.result()
            except _READ_ERRORS:
                self._read_errors[kind] = ("读取该题失败，请检查日志库。" if kind == "detail" else
                                           "无法读取本地历史，请检查日志目录和数据库。")
                result = None if kind == "detail" else (0, 0, ())
            if kind == "detail":
                self._display_report(self.current, result)
            elif kind == "messages":
                self.msg_page, self.msg_total, activity = result
                self._display_messages(activity)
            else:
                self.page, self.total, reports = result
                self._display_rows(reports)
        self._status()
        if self._reads and self._read_timer is None:
            self._read_timer = self.after(30, self._poll_reads)

    def _messages(self):
        if self.local:
            if self._clearing or "messages" in self._reads or self.msg_revision == self.journal.version:
                return
            self.msg_revision = self.journal.version
            self._read("messages", _read_page, self.journal.archive.list_messages, self.msg_page, 200)
            return
        activity = tuple(self.history)
        self.msg_total = len(activity)
        self._display_messages(activity)

    def _display_messages(self, activity):
        size = (len(activity), self.msg_total, self.local)
        if size != self._activity_size:
            self._activity_size = size
            count = f"{len(activity)} 条" if not self.local else f"本页 {len(activity)} 条  /  共 {self.msg_total} 条"
            self.activity_count.configure(text=f"服务状态与请求摘要    ·    {count}")
            self.latest.configure(state="normal" if activity else "disabled")
            if activity:
                self.activity_empty.place_forget()
            else:
                self.activity_empty.place(relx=.5, rely=.45, anchor="center")
        if activity != self.last_history:
            # 只剪掉离开 200 条窗口的记录并追加新行。已有行的选区和阅读位置由 Tk 保留。
            text, old = self.activity, self.last_history
            keep = min(len(old), len(activity))
            while keep and old[-keep:] != activity[:keep]:
                keep -= 1
            follow = not keep or text.yview()[1] >= .9999
            text.configure(state="normal")
            if not keep:
                text.delete("1.0", "end")
            elif keep < len(old):
                lines = sum(item.count("\n") + 1 for item in old[:-keep])
                text.delete("1.0", f"{lines + 1}.0")
            for index in range(keep, len(activity)):
                if index:
                    # 将上一条记录的底色延展到行尾，不写入额外的占位字符。
                    tags = text.tag_names("end-2c")
                    text.insert("end", "\n", tuple(t for t in tags if t in ("stripe", "failed_row", "review_row")))
                self._append_message(activity[index])
            text.configure(state="disabled")
            if follow:
                text.yview_moveto(1)
            self.last_history = activity
        self._pager()

    def _append_message(self, message):
        text = self.activity
        start = text.index("end-1c")
        stripe = ("stripe",) if "stripe" not in text.tag_names("end-2c") else ()
        stamp = _STAMP.match(message)
        if stamp:
            text.insert("end", stamp[0], ("stamp", *stripe))
            message = message[stamp.end():]
        request = _REQUEST.match(message)
        if request:
            status = "ok" if request[1].startswith("2") else "failed"
            if status == "ok" and re.search(r"· 跳过 [1-9]", message):
                status = "review"
            text.insert("end", request[1], (status, *stripe))
            text.insert("end", "   " + request[2], ("route", *stripe))
            text.insert("end", "    " + request[3] + "    ", ("time", *stripe))
            message = message[request.end():]
        text.insert("end", message, stripe)
        if request and status != "ok":
            text.tag_add(status + "_row", start, "end-1c")

    def _filter(self, *_, debounce=False):
        self.page = 0
        self.revision = None
        self._clear_rows()
        if self.local:
            self._cancel_search()
            self._cancel_reads("reports")
            self.total = 0
            self.counter.configure(text="正在搜索…")
            self._pager()
            self._show(None)
            if debounce and self.query.get().strip():
                self._search_timer = self.after(200, self._search)
                return
        self._refresh()

    def _search(self):
        self._search_timer = None
        self._refresh()

    def _refresh(self):
        query, state = self.query.get().strip().casefold(), self.filter.current()
        # 先等清空操作完成，同一轮再恢复两个列表，避免重新读到清空前的记录。
        if self._clearing and self._clearing.done():
            self._clearing = None
        if self.local:
            if (self._clearing or self._search_timer or "reports" in self._reads
                    or self.revision == self.journal.version):
                return
            self.revision = self.journal.version
            self._read("reports", _read_page, self.journal.archive.list_reports, self.page, 100, query, state)
            return
        snapshot = self.store.snapshot(self.revision)
        if snapshot is None:
            return
        self.revision, reports = snapshot
        self.total = len(reports)
        self._display_rows(reports, query, state)

    def _schedule_fit(self, *_):
        # ttk 在 Configure 返回后才分配伸缩列的剩余宽度，切换时间列格式也会触发重排。
        if self.rows not in self._width_jobs:
            self._width_jobs[self.rows] = self.after_idle(self._fit_rows)

    def _fit_rows(self):
        tree = self.rows
        self._width_jobs.pop(tree, None)
        inset = self.app.px(10)
        widths = tree.column("title", "width") - inset, tree.column("answer", "width") - inset
        if widths == getattr(self, "_column_widths", None):
            return
        self._column_widths = widths
        for iid in tree.get_children():
            tree.item(iid, values=self._row_values(iid))

    def _row_values(self, iid):
        stamp, title, answer = self._row_text[iid]
        w, a = self._column_widths
        return stamp, shorten(title, self._row_font, w), shorten(answer, self._row_font, a)

    def _display_rows(self, reports, query="", state=0):
        tree = self.rows
        previous = tree.get_children()
        top = round(tree.yview()[0] * len(previous))
        anchor = previous[top] if 0 < top < len(previous) else None
        if not previous:
            tree.column("time", width=self.app.px(95 if self.local else 68))
            self._schedule_fit()
        old, self._row_text = self._row_text, {}
        counts = dict.fromkeys(self.counts, 0)
        for number, r in reports:
            if not self.local:
                if state and not (True, not r.error, bool(r.error), r.needs_review)[state]:
                    continue
                if query and not any(query in s.casefold() for s in
                                     (r.question, r.ocs_answer, r.answer, r.model, r.provider,
                                      r.error, r.started, r.warnings)):
                    continue
            title = _excerpt(r.question) or f"请求 #{number}"
            answer = "失败" if r.error else " ".join(r.ocs_answer[:100].split()) or "—"
            stamp = r.started[5:16] if self.local else r.started[-8:]
            iid = str(number)
            tag = "failed" if r.error else "review" if r.needs_review else "ok"
            counts[tag] += 1
            tags = (tag, "stripe") if len(self._row_text) % 2 else (tag,)
            self._row_text[iid] = stamp, title, answer
            # 控件测量中英文混排宽度较慢。刷新时复用未变化的行，只给新增、改动的行测宽。
            if iid in old:
                tree.item(iid, tags=tags, image=self._row_icons[tag])
                if old[iid] != self._row_text[iid]:
                    tree.item(iid, values=self._row_values(iid))
            else:
                tree.insert("", "end", iid=iid, values=self._row_values(iid), tags=tags, image=self._row_icons[tag])
        tree.delete(*(old.keys() - self._row_text.keys()))
        choices = tuple(self._row_text)
        tree.set_children("", *choices)
        for tag, label in (("ok", "正常"), ("review", "需核对"), ("failed", "失败")):
            self.counts[tag].configure(text=f"  {label}  {counts[tag]}")
        self.counter.configure(text=f"显示 {len(choices)} / {self.total} 题")
        self.clear_button.configure(state="normal" if reports else "disabled")
        self._change_tab()
        if choices:
            iid = str(self.current) if str(self.current) in choices else choices[0]
            self.rows.selection_set(iid)
            self.rows.focus(iid)
            if anchor in choices:
                tree.yview_moveto(choices.index(anchor) / len(choices))
            elif not previous:
                tree.see(iid)
            else:
                tree.yview_moveto(0)
            self._select()
        else:
            self._show(None)

    def _select(self, *_):
        selection = self.rows.selection()
        if selection and int(selection[0]) != self.current:
            self._show(int(selection[0]))

    def _report(self, number):
        # 导出使用选中时的不可变快照，避免重新读取数据库或误导出其他目录的同号题。
        return self._displayed if number == self.current else None

    def _show(self, number):
        if self.local and number is not None:
            self._read("detail", self.journal.archive.get, number)
            self._display_report(number, None, loading=True)
        else:
            self._cancel_reads("detail")
            self._read_errors.pop("detail", None)
            self._display_report(number, self.store.get(number) if number is not None else None)

    def _report_header(self):
        report = self._displayed
        if report is None:
            return
        model = " ".join((report.model or report.provider).split())
        title = f"#{self.current}   {model}"
        width = self.heading.winfo_width()
        self.heading.configure(text=shorten(title, self._model_font, width - 6) if width > 1 else title)
        meta = [report.started, f"{report.elapsed:.2f} 秒", f"{len(report.images)} 张图"]
        if report.skipped:
            meta.append(f"跳过 {report.skipped} 张")
        separator = "    ·    "
        line = separator.join(meta)
        room = self.info.winfo_width() - self._row_font.measure(line + separator) - self.app.px(8)
        if report.provider and room >= self.app.px(70):
            line += separator + shorten(" ".join(report.provider.split()), self._row_font, room)
        self.info.configure(text=line)

    def _display_report(self, number, report, *, loading=False):
        self.current = number if report or loading else None
        self._displayed = report
        self.export_button.configure(state="normal" if report else "disabled")
        details = ""
        if report:
            self.empty.place_forget()
            self.details.pack(fill="both", expand=True)
            if report.error:
                state, fg, bg = "失败", DANGER, "#fff1f0"
            elif report.needs_review:
                state, fg, bg = "需核对", WARNING, "#fff6e3"
            else:
                state, fg, bg = "成功", SUCCESS, "#e9f8f1"
            self.badge.configure(text=f"{state}  ·  HTTP {report.status}", fg=fg, bg=bg)
            self._report_header()
            # 长名称、路由和用量跟着正文滚动，给低分辨率窗口留下稳定的阅读区。
            route = f"{report.source} → {PROTOCOLS.get(report.protocol, report.protocol)}"
            if report.upstream_status is not None:
                route += f"    ·    上游 HTTP {report.upstream_status}"
            details = f"{report.provider}    ·    {report.model}\n{route}"
            if report.usage:
                details += "\n" + report.usage
        else:
            self.details.pack_forget()
            if loading or (self.local and self.revision is None):
                title, hint = "正在读取本地历史…", ""
            elif self._read_errors or number is not None:
                title, hint = "无法显示报告", next(iter(self._read_errors.values()), "请重新选择题目。")
            elif self.query.get().strip() or self.filter.current():
                title, hint = "没有符合条件的题目", "换个关键词，或将状态切换为“全部”。"
            elif self.local:
                title, hint = "暂无本地历史", "点击“保存本次”将本次的题目与运行记录保存到当前目录。"
            else:
                title, hint = "等待 OCS 题库请求", "题目处理完成后会出现在左侧。\n可按题目、答案、模型或服务商搜索。"
            self.empty_title.configure(text=title)
            self.empty_hint.configure(text=hint)
            self.empty.place(relx=.5, rely=.46, anchor="center", relwidth=1)
        self.view.show(report, details=details)
        _write(self.request, report.request_json if report else "")
        _write(self.response, report.response_json if report else "")

    def export(self):
        report = self._report(self.current)
        if not report:
            return
        name = filedialog.asksaveasfilename(parent=self, title="保存本题报告（含题图和答案）",
                                            initialfile=f"OCS-{report.started.replace(':', '').replace(' ', '-')}-{self.current}.html",
                                            defaultextension=".html", filetypes=[("HTML 报告", "*.html")])
        if name:
            try:
                Path(name).write_text(render_html(report), encoding="utf-8")
            except (OSError, UnicodeError):
                messagebox.showerror("保存失败", "请检查文件名、目录权限和剩余空间。", parent=self)

    def clear(self):
        if messagebox.askyesno("清空题目报告", "清空本次运行保留的全部题目、图片和答案？已导出的文件会保留。", parent=self):
            self.journal.clear_memory(reports_only=True)
            self._refresh()
            self._status()

    def destroy(self):
        self._cancel_search()
        self._cancel_reads()
        if self._read_timer is not None:
            self.after_cancel(self._read_timer)
        self._reader.shutdown(wait=False, cancel_futures=True)
        self._displayed = None
        self._row_text.clear()
        self.last_history = ()
        if self.timer is not None:
            self.after_cancel(self.timer)
        self.query.trace_remove("write", self.query_trace)
        # 小部件可能互相引用。让查询变量在 Tk 线程上释放，避免延迟到请求线程回收。
        self.query = None
        for timer in self.copy_timers.values():
            self.after_cancel(timer)
        self.copy_timers.clear()
        for timer in self._width_jobs.values():
            self.after_cancel(timer)
        self._width_jobs.clear()
        super().destroy()
        self._model_font = self._row_font = None
