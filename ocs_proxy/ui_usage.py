"""本地用量面板。查询和汇总均在后台完成，Tk 只绘制当前页。"""
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import messagebox, ttk

from . import APP_NAME
from .ui_controls import (ACCENT, DANGER, FIELD, FONT, INK, LINE, MUTED, PANEL, ResizeHost, SELECTED, SUCCESS,
                          TINT, WHITE, icon, outline)
from .usage import METRICS, PERIODS, summarize


PAGE = 100
TABS = ("请求日志", "服务商", "模型")
METRIC_ICONS = ("\ue8c7", "\ue8ab", "\ue9d9", "\ue8b1")
BAR = "#73a6fa"


def _clock(timestamp, fmt="%H:%M:%S"):
    return time.strftime(fmt, time.localtime(timestamp))


def _value(metric, value, compact=False):
    if value is None:
        return "—"
    if metric == 3:
        return f"{value:.1%}"
    if metric == 0 and value >= 1e12:
        return "$" + format(value, ".3g")
    if compact and (metric == 2 or value >= 1_000_000):
        for scale, suffix in ((10**9, "B"), (10**6, "M"), (10**3, "K")):
            if value >= scale:
                digits = f"{value / scale:.2f}".rstrip("0").rstrip(".")
                return ("$" if metric == 0 else "") + digits + suffix
    if metric == 0:
        if 0 < value < 0.000001:
            return "<$0.000001"
        decimals = 2 if compact and value >= 1 else 4 if compact and value >= .01 else 6
        whole, decimal = f"{value:,.{decimals}f}".split(".")
        return "$" + whole + "." + decimal.rstrip("0").ljust(2, "0")
    return f"{value:,}"


def _metric(totals, metric, compact=False):
    text = _value(metric, totals.values[metric], compact)
    if text == "—":
        return text
    if metric == 0 and totals.estimated:
        text = "≈" + text
    return text + ("*" if totals.coverage[metric] < totals.requests else "")


def _label(parent, text="", size=10, color=MUTED, bold=False, **kw):
    return tk.Label(parent, text=text, font=(FONT, size, "bold" if bold else "normal"),
                    bg=WHITE, fg=color, bd=0, anchor="w", **kw)


def _combo(parent, choices, width, action):
    combo = ttk.Combobox(parent, state="readonly", values=choices, width=width, height=14,
                         style="Usage.TCombobox")
    combo.current(0)
    combo.bind("<<ComboboxSelected>>", lambda _: action())
    combo.bind("<MouseWheel>", lambda _: "break")
    return combo


def _load(snapshot, now, period, filters, estimate):
    return summarize(snapshot.result(), now, period, *filters, estimate=estimate)


class UsageWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root, bg=PANEL)
        px = self.px = app.px
        self.store, self.pricing = app.usage, app.pricing
        self.title("用量统计 · " + APP_NAME)
        self.bind("<Escape>", lambda _: self.destroy())
        self.bind("<F5>", lambda _: self.refresh())
        width = min(px(1120), self.winfo_screenwidth() - px(24))
        height = min(px(760), self.winfo_screenheight() - px(90))
        self.minsize(min(width, px(825)), min(height, px(500)))
        self.geometry(f"{width}x{height}")
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="OCS-stats")
        self.pending = self.clearing = self.timer = self.query = None
        self.summary, self.rows = None, []
        self._visible = {}
        self.metric, self.tab, self.page = 2, 0, 0
        self._styles()
        page = ResizeHost(self).content
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=4)
        page.rowconfigure(2, weight=6)
        self._header(page)
        self._overview(page)
        self._table(page)
        self.compact = False
        page.bind("<Configure>", self._layout)
        self.refresh()
        self._poll()

    def _layout(self, event):
        compact = event.height < self.px(575)
        if compact == self.compact:
            return
        self.compact = compact
        px = self.px
        self.header.configure(pady=px(4 if compact else 11))
        self.filters.pack_configure(pady=px(4 if compact else 10))
        self.metric_strip.pack_configure(pady=px(4 if compact else 10))
        self.chart.configure(height=px(58 if compact else 80))
        self.chart.pack_configure(pady=px(3 if compact else 7))
        style = ttk.Style(self)
        style.configure("Usage.Treeview", rowheight=px(27 if compact else 34))
        style.configure("UsageTab.TButton", padding=(px(12), px(4 if compact else 8)))
        style.configure("UsageMetric.TButton", padding=(px(12), 0, px(12), px(2 if compact else 6)))
        for b in self.metrics:
            b.title.pack_configure(pady=(px(2 if compact else 6), 0))
        gap = px(6 if compact else 14)
        self.overview.grid_configure(pady=(gap, 0))
        self.table_box.grid_configure(pady=gap)

    def _styles(self):
        px, style = self.px, ttk.Style(self)
        style.configure("Usage.TCombobox", padding=(px(10), px(5)), font=(FONT, 9))
        style.configure("Usage.TButton", padding=(px(10), px(5)), font=(FONT, 9))
        style.configure("Usage.Soft.TButton", padding=(px(11), px(5)), font=(FONT, 9))
        style.configure("Usage.Delete.TButton", padding=(px(10), px(5)), font=(FONT, 9))
        for kind, size in (("Metric", 16), ("Tab", 10)):
            key = "Usage" + kind + ".TButton"
            style.layout(key, [("Button.padding", {"sticky": "nsew", "children": [
                ("Button.label", {"sticky": "nsew"})]})])
            base = FIELD if kind == "Metric" else WHITE
            padding = (px(12), 0, px(12), px(6)) if kind == "Metric" else (px(12), px(8))
            style.configure(key, anchor="w", width=1 if kind == "Metric" else 0, padding=padding,
                            font=(FONT, size, "bold"), foreground=MUTED, background=base)
            selected = SELECTED if kind == "Metric" else WHITE
            style.map(key, background=[("focus", TINT), ("selected", selected),
                                       ("active", PANEL), ("!active", base)],
                      foreground=[("selected", ACCENT), ("active", INK),
                                  ("!selected", INK if kind == "Metric" else MUTED)])
        style.configure("Usage.Treeview", rowheight=px(34), borderwidth=0, background=WHITE,
                        fieldbackground=WHITE, bordercolor=WHITE, font=(FONT, 9))
        style.configure("Usage.Treeview.Heading", background=FIELD, foreground=MUTED,
                        font=(FONT, 9, "bold"), padding=(px(5), px(5)), borderwidth=0, relief="flat")
        style.map("Usage.Treeview", background=[("selected", SELECTED)], foreground=[("selected", INK)])

    def _header(self, page):
        px = self.px
        top = self.header = tk.Frame(page, bg=WHITE, padx=px(18), pady=px(11))
        top.grid(row=0, sticky="ew")
        symbol = icon(self.master, "\ue9d2", ACCENT, px(20))
        _label(top, "  用量统计", 14, INK, True, image=symbol, compound="left").pack(side="left")
        self.clear_btn = ttk.Button(top, text="清空统计", command=self._clear, state="disabled",
                                    style="Usage.Delete.TButton")
        self.clear_btn.pack(side="right")
        self.sync = ttk.Button(top, text="刷新", image=icon(self.master, "\ue72c", ACCENT, px(14), px(5)),
                               compound="left", command=self.refresh, style="Usage.Soft.TButton")
        self.sync.pack(side="right", padx=px(8))
        self.updated = _label(top, size=9)
        self.updated.pack(side="right", padx=px(4))
        ttk.Button(top, text="统计说明", style="Usage.TButton", command=self._help).pack(side="left", padx=px(12))
        self.notice = _label(top, size=9, width=1)
        self.notice.pack(side="left", fill="x", expand=True)
        tk.Frame(page, height=1, bg=LINE).grid(row=0, sticky="sew")

    def _filters(self, parent):
        px = self.px
        bar = self.filters = tk.Frame(parent, bg=WHITE)
        bar.pack(fill="x", padx=px(14), pady=px(10))
        self.period = _combo(bar, [label for label, *_ in PERIODS], 11, self._range_changed)
        self.period.pack(side="left")
        self.status = _combo(bar, ["全部状态"], 10, self._filter)
        self.status.pack(side="right")
        self.model = _combo(bar, ["全部模型"], 20, self._filter)
        self.model.pack(side="right", padx=px(8))
        self.provider = _combo(bar, ["全部服务商"], 17, self._filter)
        self.provider.pack(side="right")
        self.reset = ttk.Button(bar, text="重置筛选", command=self._range_changed, style="Usage.Soft.TButton")

    def _buttons(self, parent, names, action, large):
        px, buttons = self.px, []
        for i, name in enumerate(names):
            box = tk.Frame(parent, bg=FIELD if large else WHITE)
            if large:
                parent.columnconfigure(i, weight=1, uniform="metrics")
                box.grid(row=0, column=i, sticky="ew", padx=px(4))
            else:
                box.pack(side="left", fill="both")
            b = ttk.Button(box, text="—" if large else name, cursor="hand2",
                           style="UsageMetric.TButton" if large else "UsageTab.TButton",
                           command=lambda i=i: action(i))
            if large:
                b.title = _label(box, name, 9, cursor="hand2", compound="left")
                b.title.pack(fill="x", padx=px(12), pady=(px(6), 0))
                b.title.bind("<Button-1>", lambda _, button=b: button.invoke())
            b.pack(fill="both", expand=True)
            b.underline = tk.Frame(box, bg=WHITE, height=px(2))
            b.underline.pack(fill="x")
            buttons.append(b)
        return buttons

    def _overview(self, page):
        px = self.px
        box = self.overview = outline(page, px, edge=LINE, radius=12)
        box.grid(row=1, sticky="nsew", padx=px(18), pady=(px(14), 0))
        self._filters(box)
        top = self.metric_strip = tk.Frame(box, bg=WHITE)
        top.pack(fill="x", padx=px(10), pady=px(10))
        self.metrics = self._buttons(top, METRICS, self._metric_select, True)
        line = tk.Frame(box, bg=WHITE)
        line.pack(fill="x", padx=px(14))
        self.caption = _label(line, size=9, bold=True, color=INK)
        self.caption.pack(side="left")
        self.peak = _label(line, size=9, color=ACCENT)
        self.detail = _label(line, size=9)
        self.detail.pack(side="right")
        self.chart = c = tk.Canvas(box, bg=WHITE, bd=0, highlightthickness=0, height=px(80), width=1)
        c.pack(fill="both", expand=True, padx=px(14), pady=px(7))
        c.bind("<Configure>", lambda _: self._draw())
        c.bind("<Motion>", self._hover)
        c.bind("<Leave>", lambda _: self._hover(None))
        self._metric_select(2)

    def _table(self, page):
        px = self.px
        box = self.table_box = outline(page, px, edge=LINE, radius=12)
        box.grid(row=2, sticky="nsew", padx=px(18), pady=px(14))
        tabs = tk.Frame(box, bg=WHITE)
        tabs.pack(fill="x", padx=px(8), pady=(px(2), 0))
        self.tabs = self._buttons(tabs, TABS, self._tab_select, False)
        self.failures = _label(tabs, size=9, color=DANGER, bold=True)
        self.failures.pack(side="right", padx=(0, px(8)))
        self.successes = _label(tabs, size=9, color=SUCCESS, bold=True)
        self.successes.pack(side="right")
        foot = tk.Frame(box, bg=WHITE)
        foot.pack(side="bottom", fill="x", padx=px(12), pady=px(3))
        self.pager = tk.Frame(foot, bg=WHITE)
        self.next = ttk.Button(self.pager, text="下一页", style="Usage.TButton", command=lambda: self._turn(1))
        self.next.pack(side="right")
        self.position = _label(self.pager, size=9)
        self.position.pack(side="right", padx=px(8))
        self.prev = ttk.Button(self.pager, text="上一页", style="Usage.TButton", command=lambda: self._turn(-1))
        self.prev.pack(side="right")
        self.footnote = _label(foot, size=9, width=1)
        self.footnote.pack(side="left", fill="x", expand=True)
        tk.Frame(box, bg=LINE, height=1).pack(side="bottom", fill="x")
        self.tree = tree = ttk.Treeview(box, show="headings", style="Usage.Treeview", height=1, selectmode="browse")
        scroll = ttk.Scrollbar(box, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        tree.tag_configure("alternate", background=FIELD)
        tree.tag_configure("failed", foreground=DANGER, background="#fff2f1")
        tree.bind("<Double-Button-1>", self._details)
        tree.bind("<Return>", self._details)
        self.empty = _label(tree, "正在读取统计…")
        self._tab_select(0)

    def _reset_filters(self):
        for box in (self.provider, self.model, self.status):
            box.current(0)

    def _range_changed(self):
        self._reset_filters()
        self._filter()

    def _filter(self):
        self.page = 0
        self._visible.clear()
        self.tree.yview_moveto(0)
        self.refresh()

    def _query(self):
        provider, model, status = (box.get() if box.current() > 0 else None
                                   for box in (self.provider, self.model, self.status))
        return self.store.directory, self.period.current(), provider, model, int(status) if status else None

    def refresh(self):
        if self.query and self.query[0] != self.store.directory:
            # 手动刷新可能早于轮询。旧目录的清空操作已经绑定原路径，不再等它更新界面。
            self.clearing = None
            self.clear_btn.configure(state="disabled")
            self.updated.configure(text="")
            self._reset_filters()
            self._show(summarize([], time.time(), self.period.current()))
            self.empty.configure(text="正在读取统计…")
        if self.clearing:
            return
        if self.pending:
            self.pending.cancel()
        now = time.time()
        self.query = self._query()
        _, period, *filters = self.query
        if any(value is not None for value in filters):
            self.reset.pack(side="left", padx=self.px(8))
        else:
            self.reset.pack_forget()
        _, count, seconds = PERIODS[period]
        self.version = self.store.version, self.pricing.version
        self.last_refresh = time.monotonic()
        snapshot = self.store.snapshot(now - count * seconds)
        self.pending = self.worker.submit(_load, snapshot, now, period, filters, self.pricing.cost)
        self.sync.configure(text="刷新中…", state="disabled")
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = self.after(40, self._poll)

    def _poll(self):
        self.timer = None
        if self.query[0] != self.store.directory:
            self.refresh()
        if self.clearing and self.clearing.done():
            ok = self.clearing.result()
            self.clearing = None
            self.clear_btn.configure(state="normal")
            if ok:
                self._range_changed()
            else:
                self.notice.configure(text=self.store.error or "无法清空用量统计", fg=DANGER)
        if not self.clearing and self.pending and self.pending.done():
            job, self.pending = self.pending, None
            if self._query() != self.query:
                self._range_changed()
            else:
                self.sync.configure(text="刷新", state="normal")
                if job.exception():
                    self.updated.configure(text="")
                    self._show(summarize([], time.time(), self.period.current()))
                    self.notice.configure(text="用量统计暂时无法加载，请刷新。", fg=DANGER)
                else:
                    self.updated.configure(text="更新于 " + _clock(time.time()))
                    self._show(job.result())
                    self.clear_btn.configure(state="normal")
        if not self.clearing and not self.pending:
            elapsed = time.monotonic() - self.last_refresh
            changed = self.version != (self.store.version, self.pricing.version)
            if (changed and elapsed >= 1) or elapsed >= 60:
                self.refresh()
        self.timer = self.after(60 if self.pending or self.clearing else 500, self._poll)

    def _show(self, result):
        self.summary, self.rows = result, result.rows
        self.notice.configure(text=self.store.error or self.pricing.status,
                              fg=DANGER if self.store.error else MUTED)
        for box, choices in zip((self.provider, self.model, self.status), result.choices):
            items, selected = list(map(str, choices)), box.get()
            if box.current() > 0 and selected not in items:
                items.append(selected)
            box.configure(values=(box["values"][0], *items))
        for i, button in enumerate(self.metrics):
            button.configure(text=_metric(result.total, i, True))
        for i, items in enumerate((result.rows, result.by_provider, result.by_model)):
            self.tabs[i].configure(text=f"{TABS[i]}   {len(items):,}")
        success, total = result.total.success, result.total.requests
        self.successes.configure(text=f"成功  {success:,}" if total else "")
        self.failures.configure(text=f"    失败  {total - success:,}" if total > success else "")
        self.footnote.configure(text="成功按上游 HTTP 状态统计    ≈ 官方价估算    * 数据不全    — 未知    双击查看明细")
        self._draw()
        self._page(preserve=True)

    def _highlight(self, buttons, selected):
        for i, b in enumerate(buttons):
            b.state(["selected" if i == selected else "!selected"])
            if buttons is self.metrics:
                color = ACCENT if i == selected else MUTED
                bg = SELECTED if i == selected else FIELD
                b.master.configure(bg=bg)
                b.title.configure(fg=color, bg=bg, image=icon(self.master, METRIC_ICONS[i], color,
                                                              self.px(14), self.px(6)))
            b.underline.configure(bg=ACCENT if i == selected else b.master["bg"])

    def _metric_select(self, metric):
        self.metric = metric
        self._highlight(self.metrics, metric)
        self._draw()

    def _draw(self):
        c, px, result, metric = self.chart, self.px, self.summary, self.metric
        c.delete("all")
        self.peak.pack_forget()
        self._axis = None
        if result is None:
            return
        interval = "小时" if result.interval == 3600 else "天"
        self.caption.configure(text=f"{METRICS[metric]}  ·  每{interval}")
        self._hover(None)
        width, height = c.winfo_width(), c.winfo_height()
        values = [b.values[metric] for b in result.buckets]
        maximum = max((v for v in values if v is not None), default=0)
        fmt = "%H:%M" if result.interval == 3600 else "%m/%d"
        top, bottom = px(10), height - px(22)
        if bottom <= top or width <= px(100):
            return
        start = px(78 if metric == 0 else 50)
        step = (width - start) / len(values)
        ticks = 4 if bottom - top >= px(115) else 2 if bottom - top >= px(48) else 1
        empty = not result.rows or result.total.values[metric] is None
        peak = values.index(maximum) if maximum and not empty else None
        if peak is not None:
            stamp = _clock(result.since + peak * result.interval, fmt)
            self.peak.configure(text=f"峰值  {_metric(result.buckets[peak], metric, True)}  ·  {stamp}")
            self.peak.pack(side="left", padx=px(16))
        if metric == 3:
            maximum = next((v for v in (.05, .1, .25, .5) if 0 < maximum <= v), 1)
        elif metric in (1, 2):
            ticks = max(1, min(ticks, maximum))
            maximum = max(1, ((maximum + ticks - 1) // ticks) * ticks)
        elif maximum < .00001:
            ticks = 1
        if empty:
            ticks = 1
        else:
            self._axis = start, step, top, bottom
            c.create_rectangle(0, 0, 0, 0, fill=SELECTED, outline="", state="hidden", tags="bucket")
        for t in range(ticks + 1):
            y = bottom - (bottom - top) * t / ticks
            c.create_line(start, y, width, y, fill=LINE, dash=(px(3), px(3)) if t else ())
            if not empty and (t == 0 or maximum > 0):
                value = maximum * (t / ticks)
                label = _value(metric, int(value) if metric in (1, 2) else value, True)
                c.create_text(start - px(7), y, anchor="e", fill=MUTED, font=(FONT, 8), text=label)
        if empty:
            if result.rows:
                message = "当前请求没有可用的" + METRICS[metric] + "数据"
            else:
                message = "暂无匹配的请求" if any(result.choices) else "该时段暂无请求"
            c.create_text(width / 2, (top + bottom) / 2, font=(FONT, 10), text=message, fill=MUTED)
        stride = int(px(47) / step) + 1
        for i, v in enumerate(values):
            x = start + (i + 0.5) * step
            # 右端始终有最新刻度，窄屏上的末尾时间不能越出画布。
            if (len(values) - 1 - i) % stride == 0:
                c.create_text(min(x, width - px(20)), bottom + px(13),
                              text=_clock(result.since + i * result.interval, fmt),
                              font=(FONT, 8), fill=MUTED, tags="time")
            if empty or not result.buckets[i].requests:
                continue
            if v is None:
                c.create_text(x, bottom - px(7), text="—", fill=MUTED, font=(FONT, 9), tags="unknown")
            elif v == 0:
                c.create_line(x - px(4), bottom, x + px(4), bottom, width=px(2), fill=ACCENT, tags="zero")
            else:
                half = min(step * .29, px(28))
                y = bottom - max(2, (bottom - top) * (v / maximum))
                left, right = x - half, x + half
                r = min(px(5), bottom - y, half)
                c.create_polygon(left, bottom, left, bottom, left, y + r, left, y, left + r, y,
                                 right - r, y, right, y, right, y + r, right, bottom, right, bottom,
                                 smooth=True, fill=ACCENT if i == peak else BAR,
                                 tags=(f"b{i}", "peak" if i == peak else "bar"))

    def _hover(self, event):
        result, metric = self.summary, self.metric
        if not result:
            return
        self.chart.itemconfigure("current_bar", fill=BAR)
        self.chart.itemconfigure("peak", fill=ACCENT)
        self.chart.dtag("current_bar")
        self.chart.itemconfigure("bucket", state="hidden")
        if event and self._axis:
            start, step, top, bottom = self._axis
            i = int((event.x - start) // step)
            if 0 <= i < len(result.buckets):
                x = start + i * step
                self.chart.coords("bucket", x, top, x + step, bottom)
                self.chart.itemconfigure("bucket", state="normal")
                self.chart.addtag_withtag("current_bar", f"b{i}")
                self.chart.itemconfigure("current_bar", fill="#1849a4")
                start = result.since + i * result.interval
                end = start + result.interval
                fmt = "%m/%d %H:%M"
                bucket = result.buckets[i]
                value = f"{METRICS[metric]}   {_metric(bucket, metric)}" if bucket.requests else "无请求"
                self.detail.configure(text=f"{_clock(start, fmt)} – {_clock(end, fmt)}     {value}",
                                      fg=ACCENT)
                return
        known = result.total.coverage[metric]
        coverage = f"      数据覆盖  {known:,} / {result.total.requests:,} 次请求" if metric != 1 else ""
        label = "整体命中率" if metric == 3 else "合计"
        self.detail.configure(text=f"{label}  {_metric(result.total, metric)}{coverage}" if result.rows else "",
                              fg=MUTED)

    def _tab_select(self, tab):
        self.tab, self.page = tab, 0
        self._highlight(self.tabs, tab)
        fields = ([(TABS[tab], 145), ("请求数", 85), ("成功率", 84), ("总成本", 100),
                   ("Tokens", 96), ("缓存命中率", 90), ("平均耗时", 82)] if tab else
                  [("时间", 101), ("来源", 44), ("服务商", 88), ("模型", 122), ("状态", 48),
                   ("成本", 98), ("输入", 64), ("输出", 55), ("缓存命中", 73), ("耗时", 61)])
        self.tree.configure(columns=[name for name, _ in fields])
        for i, (name, width) in enumerate(fields):
            align = "w" if i == 0 or name in ("服务商", "模型", "来源") else "e"
            self.tree.heading(name, text=name, anchor=align)
            self.tree.column(name, width=self.px(width), minwidth=self.px(min(width, 50)), anchor=align)
        self._page()
        self.tree.yview_moveto(0)

    def _turn(self, delta):
        self.page += delta
        self._page()
        self.tree.yview_moveto(0)

    def _page(self, *, preserve=False):
        tree, data = self.tree, self.summary
        if not data:
            self.empty.place(relx=.5, rely=.65, anchor="center")
            return
        items = (self.rows, data.by_provider, data.by_model)[self.tab]
        pages = max(1, (len(items) + PAGE - 1) // PAGE)
        if pages > 1:
            self.pager.pack(side="right", before=self.footnote)
        else:
            self.pager.pack_forget()
        self.page = min(max(0, self.page), pages - 1)
        self.position.configure(text=f"{self.page + 1} / {pages}")
        self.prev.configure(state="normal" if self.page else "disabled")
        self.next.configure(state="normal" if self.page + 1 < pages else "disabled")
        offset = self.page * PAGE
        # 估价和后台请求会自动刷新列表。按请求快照或分组名保留选区，避免新增行挪走阅读位置。
        previous = tree.get_children()
        top = round(tree.yview()[0] * len(previous))
        selection = tree.selection()
        selected = self._visible.get(selection[0]) if preserve and selection else None
        anchor = self._visible.get(previous[top]) if preserve and 0 < top < len(previous) else None
        tree.delete(*previous)
        self._visible.clear()
        if not items:
            self.empty.configure(text="暂无匹配的请求")
            self.empty.place(relx=.5, rely=.65, anchor="center")
            return
        self.empty.place_forget()
        for i, item in enumerate(items[offset:offset + PAGE], offset):
            tags = ("alternate",) if i % 2 else ()
            if self.tab:
                name, stats = item
                key = name
                values = (name, f"{stats.requests:,}", f"{stats.success / stats.requests:.1%}",
                          _metric(stats, 0), _metric(stats, 2), _metric(stats, 3),
                          f"{stats.elapsed / stats.requests:.2f}s")
            else:
                cost = _value(0, data.costs[i])
                if data.costs[i] is not None and item.cost_usd is None:
                    cost = "≈" + cost
                elif data.costs[i] is None and item.total_tokens is not None:
                    cost = "未定价"
                counts = (_value(2, t) for t in (item.input_tokens, item.output_tokens, item.cached_tokens))
                key = item
                values = (_clock(item.started, "%m/%d %H:%M:%S"), item.source, item.provider,
                          item.model, item.status, cost, *counts, f"{item.elapsed:.2f}s")
                if not 200 <= item.status < 300:
                    tags = ("failed",)
            row = tree.insert("", "end", values=values, tags=tags)
            self._visible[row] = key
            if selected == key:
                tree.selection_set(row)
                tree.focus(row)
                selected = None
            if anchor == key:
                top, anchor = i - offset, None
        tree.yview_moveto(top / len(self._visible) if preserve else 0)

    def _details(self, event):
        tree = self.tree
        item = tree.focus() if event.keysym == "Return" else tree.identify_row(event.y)
        if item:
            text = "\n".join(f"{col}　{tree.set(item, col)}" for col in tree["columns"])
            messagebox.showinfo(TABS[self.tab] + "明细", text, parent=self)

    def _clear(self):
        directory = self.store.directory
        if self.query[0] != directory:
            self.refresh()
            return
        if self.clear_btn.instate(["disabled"]):
            return
        if not messagebox.askyesno("清空用量统计", f"永久删除以下目录中全部时段的用量统计？\n{directory}\n"
                                  "此操作不受筛选条件限制，题目报告和运行日志会保留。",
                                  parent=self, default="no"):
            return
        if directory != self.store.directory:
            self._range_changed()
            return
        self.clear_btn.configure(state="disabled")
        self.clearing = self.store.clear()

    def _help(self):
        messagebox.showinfo("统计说明", "上游 HTTP 2xx 计为成功。代理是否成功返回答案请查看题目报告。"
                            "重试和测试连接单独计数，合并请求只计实际调用。按开始时间滚动统计，"
                            "筛选条件对整个页面生效。用量单独保存在当前日志目录，保留近 30 天，不含题目或回答。\n\n"
                            "成本优先采用服务商返回的美元金额。≈ 表示按官方公开标准价估算，可能与渠道实际账单不同。"
                            "* 表示部分请求没有数据，— 表示无法确定。\n\n"
                            "输入已包含缓存命中。缓存命中率只取同时提供命中量和输入量的请求，按输入量加权。\n\n"
                            + self.pricing.status + "\n" + self.pricing.details, parent=self)

    def destroy(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        self.worker.shutdown(wait=False, cancel_futures=True)
        super().destroy()
