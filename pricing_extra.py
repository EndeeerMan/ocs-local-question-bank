"""只读取公开价目中的标准文本单价，单位为美元 / 百万 token。"""
from datetime import date, datetime, timezone
from html import unescape
import re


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
            if "text" not in media[1]:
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
            if not label or (re.search(r"\b(audio|video)\b", cells[0], re.I)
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
