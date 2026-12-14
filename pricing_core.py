"""从官方 Markdown 的标准模型表读取美元 / 百万 token 单价。"""
import re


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
