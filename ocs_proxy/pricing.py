"""读取各厂商的标准价目，缓存可用价格并估算请求费用。"""
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


def _rows(text, section):
    """只解析指定标题下的表。按列名定位，避免引入相邻的加速、批量或工具价格。"""
    active, header = False, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            active = line.lstrip("#").strip().lower() == section
        if not active or not line.startswith("|") or not line.endswith("|"):
            header = None
            continue
        cells = [cell.strip().strip("*`") for cell in line[1:-1].split("|")]
        if header is None:
            fields = [" ".join(cell.lower().split()) for cell in cells]
            if "model" in fields and len(set(fields)) == len(fields):
                header = fields
        elif len(cells) == len(header) and not re.fullmatch(r":?-+:?", cells[0]):
            yield dict(zip(header, cells))


def _prices(row, columns, prefix=""):
    result = {}
    for name, title in columns.items():
        value = row.get(prefix + title, "")
        match = re.fullmatch(r"\$\s*(\d{1,9}(?:\.\d+)?)\s*(?:USD\s*)?(?:/\s*MTok)?(?:<sup>\d+</sup>)?",
                             value, re.I)
        if match:
            result[name] = float(match[1])
    return result if "input" in result and "output" in result else None


def _tokens(amount):
    match = re.fullmatch(r"(\d{1,9}|\d{1,3}(?:,\d{3}){1,2})([KM]?)", amount.upper())
    if match:
        return int(match[1].replace(",", "")) * {"": 1, "K": 1000, "M": 1000000}[match[2]]


def openai_rates(text: str) -> dict[str, dict]:
    columns = {"input": "input", "cached": "cached input", "output": "output"}
    # 页面将通用上下文分界说明置于多个速度档之后，部分模型还在名称旁标明分界。
    limits = {_tokens(value) for value in re.findall(
        r"\blong context:\s*>\s*([\d,]+[km]?)\s+input tokens\b", text, re.I)}
    common = next(iter(limits)) if len(limits) == 1 else None
    rates = {}
    for row in _rows(text, "standard pricing data"):
        match = re.fullmatch(r"([a-z0-9][a-z0-9_.-]*)(?:\s*\([<≤]\s*([\d,]+[km]?) context length\))?",
                             row["model"], re.I)
        if not match:
            continue
        split = "short context input" in row
        entry = _prices(row, columns, "short context " if split else "")
        if not entry:
            continue
        if split:
            long = _prices(row, columns, "long context ")
            threshold = _tokens(match[2]) if match[2] else common
            if not long or not threshold:
                continue  # 两档不全时不把短档套用到长请求。
            entry.update(threshold=threshold, long=long)
        rates[match[1].lower()] = entry
    # 专用模型另列在 Standard 分组表中，其后还会有同名的加速档。
    grouped = r"(?m)^Standard\s+(### Grouped Pricing Table data\s+(?:^\|[^\n]+(?:\n|$))+)"
    for section in re.findall(grouped, text):
        for row in _rows(section, "grouped pricing table data"):
            if row.get("category") in ("Codex", "ChatGPT", "Search"):
                entry = _prices(row, columns)
                if entry and re.fullmatch(r"[a-z0-9.-]+", row["model"]):
                    rates.setdefault(row["model"], entry)
    return rates


def claude_rates(text: str) -> dict[str, dict]:
    columns = {"input": "base input tokens", "cached": "cache hits and refreshes",
               "output": "output tokens", "write": "5m cache writes", "write_1h": "1h cache writes"}
    rates, tiers = {}, {}
    for row in _rows(text, "model pricing"):
        match = re.fullmatch(r"Claude ([a-z]+) (\d+(?:\.\d+)*)(?: \((.*)\))?", row["model"], re.I)
        entry = _prices(row, columns)
        if not match or not entry:
            continue
        model = "claude-" + match[1].lower() + "-" + match[2].replace(".", "-")
        note = (match[3] or "").lower()
        if not note or note.startswith("[limited availability]"):
            rates[model] = entry
            continue
        # 带日期、已退役或其他平台专属的行不能覆盖标准价。
        tier = re.fullmatch(r"for prompts (up to|over) ([\d,]+[km]?) tokens", note)
        if tier and (limit := _tokens(tier[2])):
            tiers.setdefault((model, limit), {})[tier[1]] = entry
    for (model, limit), pair in tiers.items():
        if "up to" in pair and "over" in pair:
            rates[model] = {**pair["up to"], "threshold": limit, "long": pair["over"]}
    return rates


_PRICE = r"\$(\d{1,8}(?:\.\d{1,12})?)"
_MONTHS = "january february march april may june july august september october november december".split()


def _google_cell(cell, today):
    # 一个付费单元格可能同时列出文本、音频、存储、长上下文和未来价格。
    values = {}
    for part in cell.lower().split("$")[1:]:
        match = re.match(_PRICE + r"(?=[,\s(]|$)", "$" + part)
        if not match:
            continue
        price = float(match[1])
        note = " ".join(part[len(match[1]):].split()).strip("\\ ,.")
        media = re.match(r"\(([^)]+)\)", note)
        if media:
            if not re.search(r"\btext\b", media[1]):
                continue
            note = note[media.end():].strip()
        when = re.fullmatch(r"(through|starting) ([a-z]+) (\d{1,2}), (\d{4})", note)
        if when:
            try:
                boundary = date(int(when[4]), _MONTHS.index(when[2]) + 1, int(when[3]))
            except ValueError:
                return None
            if (when[1] == "through" and today > boundary) or (when[1] == "starting" and today < boundary):
                continue
            note = ""
        tier = re.fullmatch(r"prompts?\s*(<=|≤|>)\s*([\d,]{1,10})(k?)(?: tokens)?", note)
        if tier:
            limit = tier[2].replace(",", "")
            if not limit.isdecimal():
                return None
            key = ("long" if tier[1] == ">" else "short", int(limit) * (1000 if tier[3] else 1))
        elif not note or note.startswith("implicit caching only"):
            key = ("flat", 0)
        else:
            continue
        if key in values:
            return None
        values[key] = price
    if len(values) == 1 and ("flat", 0) in values:
        return values["flat", 0], 0, None
    for kind, limit in values:
        if kind == "short" and limit and len(values) == 2 and ("long", limit) in values:
            return values[kind, limit], limit, values["long", limit]
    return None


def google_rates(text: str) -> dict[str, dict]:
    today = datetime.now(timezone.utc).date()
    rates = {}
    for section in re.split(r"(?m)^##[ \t]+", unescape(text))[1:]:
        header, _, standard = section.partition('{% tab title="Standard" %}')
        table, end, _ = standard.partition("{% /table %}")
        if not end or "{% /tab %}" in table or "Paid Tier, per 1M tokens in USD" not in table:
            continue
        # 仅模型标题栏中的正式 ID 及同价别名，避免把正文中推荐的替代模型也算进来。
        ids = re.findall(r"`(gemini-[a-z0-9.-]+)`", header.split("{% hr")[0])
        if not ids:
            ids = re.findall(r'id="(gemini-[a-z0-9.-]+)"', header.partition("\n")[0])
        fields = {}
        for row in re.split(r"(?m)^[ \t]*---[ \t]*$", table)[1:]:
            cells = re.split(r"(?m)^[ \t]*\*[ \t]+", row)[1:]
            if len(cells) != 3:
                continue
            label = re.match(r"(Input|Output|Context caching) price\b", cells[0])
            if not label or (re.search(r"\b(audio|videos?|images?)\b", cells[0], re.I)
                             and not re.search(r"\btext\b", cells[0], re.I)):
                continue
            key = "cached" if label[1] == "Context caching" else label[1].lower()
            value = _google_cell(cells[2], today)
            if value:
                fields[key] = value
        if not {"input", "output"} <= fields.keys() or fields["input"][1] != fields["output"][1]:
            continue
        threshold = fields["input"][1]
        price = {k: v[0] for k, v in fields.items() if v[1] == threshold}
        if threshold:
            price.update(threshold=threshold, long={k: fields[k][2] for k in price})
        rates.update((name, price) for name in ids)
    return rates


def _plain(html):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).lower().split())


def _peak_hours(text):
    hours = []
    match = re.search(r"peak hours are ([^.;]{1,120}) utc\b(?![+-])", _plain(text))
    if match:
        for part in re.split(r",\s*|\s+and\s+", match[1]):
            span = re.fullmatch(r"(\d{1,2}):00\s*[-–]\s*(\d{1,2}):00", part)
            if not span or not 0 <= int(span[1]) < int(span[2]) <= 24:
                return []
            hours.append([int(span[1]), int(span[2])])
    return hours


def deepseek_rates(text: str) -> dict[str, dict]:
    rates = {}
    labels = {"1m input tokens (cache hit)": "cached", "1m input tokens (cache miss)": "input",
              "1m output tokens": "output"}
    for table in re.findall(r"<table\b[^>]*>(.*?)</table>", text, re.I | re.S):
        models, key, split = [], None, False
        rows = {}
        table = re.sub(r"<sup\b[^>]*>.*?</sup>", "", table, flags=re.I | re.S)
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.I | re.S):
            cells = [_plain(c) for c in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row, re.I | re.S)]
            if cells[:1] == ["model"] and all(re.fullmatch(r"deepseek-[a-z0-9.-]+", c) for c in cells[1:]):
                models = cells[1:]
            if not models or len(cells) <= len(models):
                continue
            head = cells[:-len(models)]
            period = head.pop() if head[-1] in ("off-peak", "peak") else ""
            if head:
                key = labels.get(head[-1])
            if not key:
                continue
            split |= bool(period)
            for name, cell in zip(models, cells[-len(models):]):
                match = re.fullmatch(_PRICE, cell)
                if match:
                    rows.setdefault((name, period), {})[key] = float(match[1])
        hours = _peak_hours(text) if split else []
        for name in models:
            base = rows.get((name, "off-peak" if split else ""), {})
            peak = rows.get((name, "peak"), {})
            required = {"input", "output"}
            if required <= base.keys() and (not split or (hours and required <= peak.keys())):
                rates[name] = dict(base, peak=peak, hours=hours) if split else base
    for paragraph in re.findall(r"<p\b[^>]*>(.*?)</p>", text, re.I | re.S):
        if "legacy names" in paragraph.lower() and "billed at the flash price" in paragraph.lower():
            names = re.findall(r"<code>(deepseek-[a-z0-9.-]+)</code>", paragraph)
            if names and names[0] in rates:
                for alias in names[1:]:
                    rates.setdefault(alias, rates[names[0]])
    return rates


SOURCES = {
    "OpenAI": ("https://developers.openai.com/api/docs/pricing.md", openai_rates),
    "Claude": ("https://platform.claude.com/docs/en/about-claude/pricing.md", claude_rates),
    "Gemini": ("https://aistudio.google.com/docs/pricing.md", google_rates),
    "DeepSeek": ("https://api-docs.deepseek.com/quick_start/pricing/", deepseek_rates),
}
_ALTERNATES = {"Gemini": ("https://ai.google.dev/gemini-api/docs/pricing?hl=en",)}
_HOSTS = {urlsplit(url).netloc for url, _ in SOURCES.values()} | {"ai.google.dev"}
_LIMIT = 3 * 1024 * 1024


class _OfficialOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        address = urlsplit(newurl)
        if address.scheme != "https" or address.netloc not in _HOSTS:
            raise ValueError("定价页重定向到非官方站点")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url):
    request = Request(url, headers={"Accept-Language": "en", "User-Agent": "OCSLocalQuestionBank/1.0"})
    with build_opener(_OfficialOnly()).open(request, timeout=12) as response:
        raw = response.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("定价页过大")
    return raw.decode("utf-8-sig")


def _valid(rate):
    units = {"input", "output", "cached", "write", "write_1h"}

    def tier(prices, extra=()):
        return (isinstance(prices, dict) and {"input", "output"} <= prices.keys()
                and prices.keys() <= units.union(extra)
                and all(type(prices[k]) in (float, int) and 0 <= prices[k] < 1e6
                        for k in units.intersection(prices)))

    if not tier(rate, ("threshold", "long", "peak", "hours")):
        return False
    if "long" in rate or "threshold" in rate:
        if not tier(rate.get("long")) or type(rate.get("threshold")) is not int or rate["threshold"] <= 0:
            return False
    if "peak" in rate or "hours" in rate:
        hours = rate.get("hours")
        return (tier(rate.get("peak")) and isinstance(hours, list) and bool(hours)
                and all(isinstance(pair, list) and len(pair) == 2 and all(type(v) is int for v in pair)
                        and 0 <= pair[0] < pair[1] <= 24 for pair in hours))
    return True


def _lookup(rates, model):
    # 仅匹配已知厂商命名空间和日期快照。私有部署名称不做模糊匹配。
    name = model.casefold().strip()
    name = re.sub(r"^(?:openai|anthropic|google|deepseek|models)/", "", name)
    if name.startswith("claude-"):
        name = name.replace(".", "-")
    return rates.get(name) or rates.get(re.sub(r"-(?:20\d\d-\d\d-\d\d|20\d{6})$", "", name))


class Pricing:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._rates = {}
        self._pending = set()
        self._sources = {}
        self._write_error = False
        self.version = 0

    def start(self):
        """正式启动时调用一次。文件和网络操作均不在 Tk 线程执行。"""
        self._pending = set(SOURCES)
        worker = threading.Thread(target=self._refresh, name="OCS-prices", daemon=True)
        worker.start()
        return worker

    def _refresh(self):
        rates = {}
        try:
            if self.path.stat().st_size <= _LIMIT:
                cached = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and cached.get("version") == 1:
                    for model, entry in cached["models"].items():
                        if (isinstance(entry, dict) and entry.keys() == {"source", "time", "rate"}
                                and isinstance(entry["source"], str) and entry["source"] in SOURCES
                                and type(entry["time"]) is int and 0 < entry["time"] < 2**34
                                and _valid(entry.get("rate"))):
                            rates[model] = entry
        except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
            pass
        self._rates = rates
        self.version += 1
        threads = [threading.Thread(target=self._source, args=(name,), daemon=True) for name in SOURCES]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _source(self, name):
        url, parse = SOURCES[name]
        prices = {}
        for page in (url, *_ALTERNATES.get(name, ())):
            try:
                prices = {m: r for m, r in parse(_download(page)).items() if _valid(r)}
                if prices:
                    break
            except Exception:
                # 网络异常或厂商调整页面结构时保留已验证的旧数据。
                continue
        with self._lock:
            self._pending.discard(name)
            self._sources[name] = len(prices)
            if prices:
                stamp = int(time.time())
                self._rates = {**self._rates, **{
                    model: {"rate": price, "source": name, "time": stamp} for model, price in prices.items()}}
                try:
                    self._save()
                    self._write_error = False
                except (OSError, ValueError):
                    self._write_error = True
            self.version += 1

    def _save(self):
        file = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode="w", encoding="utf-8")
        try:
            with file:
                json.dump({"version": 1, "models": self._rates}, file, allow_nan=False)
            os.replace(file.name, self.path)
        finally:
            Path(file.name).unlink(missing_ok=True)

    @property
    def status(self):
        if self._pending:
            return "正在更新官方定价"
        if self._write_error:
            return "定价缓存写入失败，本次价格仍可用"
        if not self._rates:
            return "暂无官方价格"
        if not all(self._sources.get(name) for name in SOURCES):
            return "部分官网未更新，有缓存的模型沿用旧价"
        return "官方定价已更新"

    @property
    def details(self):
        rates = self._rates
        lines = []
        for name in SOURCES:
            values = [r["time"] for r in rates.values() if r["source"] == name]
            state = "刷新中" if name in self._pending else "已更新" if self._sources.get(name) else "沿用缓存"
            when = time.strftime("%m-%d %H:%M", time.localtime(max(values))) if values else ""
            lines.append(f"{name}　{state} {when} · {len(values)} 个模型" if values else f"{name}　暂无定价")
        return "\n".join(lines) + "\n按最近有效标准价估算。DeepSeek 分时按工作日计算，未扣除节假日。"

    def cost(self, row):
        if row.cost_usd is not None:
            return row.cost_usd
        match = _lookup(self._rates, row.model)
        inp, out = row.input_tokens, row.output_tokens
        if not match or inp is None or out is None:
            return None
        price = match["rate"]
        if "long" in price and inp > price["threshold"]:
            price = price["long"]
        if "peak" in price:
            clock = time.gmtime(row.started)
            if clock.tm_wday < 5 and any(a <= clock.tm_hour < b for a, b in price["hours"]):
                price = price["peak"]
        hit, write, hour = row.cached_tokens or 0, row.cache_write_tokens or 0, row.cache_write_1h_tokens or 0
        counts = {"input": inp - hit - write, "output": out, "cached": hit,
                  "write": write - hour, "write_1h": hour}
        if any(n < 0 or (n and key not in price) for key, n in counts.items()):
            return None
        return math.fsum(price[k] * n for k, n in counts.items() if n) / 1_000_000
