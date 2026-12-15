"""按 OCS 题干和选项中的占位符标注图文，不根据附件序号推测选项。"""
import json
import re
from string import ascii_uppercase
from unicodedata import normalize

from .content import text_part


_IMAGE = re.compile(r"\[图片[1-9]\d*\]")
_BLANK = re.compile(r"(?<![a-zA-Z0-9_])_{2,}(?![a-zA-Z0-9_])|＿{2,}|（[ \t　]*）|(?<![a-zA-Z0-9_])\([ \t　]*\)|【[ \t　]*】")
_CHOICES = {"single": "单选题", "单选": "单选题", "单选题": "单选题",
            "multiple": "多选题", "多选": "多选题", "多选题": "多选题"}
_SHORT_TYPES = {"short_answer", "shortanswer", "short-answer", "essay", "简答", "简答题", "问答题", "论述题"}
_FILL_TYPES = {"fill_blank", "fill_in_blank", "填空", "填空题"}
_SHORT_TASK = re.compile(r"简答题|问答题|论述题|名词解释|简述|简要(?:说明|回答|分析)|试述|论述|阐述|"
                         r"为什么|请(?:说明|分析|描述|解释|举例|谈谈)|谈谈|试分析|如何理解")
_PREFIX = re.compile(r"^(?:[（(]\s*)?([A-Z])(?:\s*([.．、:：)）])\s*|\s+)")
_OPERATOR = re.compile(r"^[=<>≤≥≠≈≡∈∉⊂⊆⊃⊇∩∪→↔∥⊥+*/×÷−-]")
_FULL_WIDTH = str.maketrans("ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ", ascii_uppercase)


def _options(raw, *, strict=False):
    """OCS 默认每行一个选项。若已有连续字母标签，保留各标签下的续行。"""
    lines = [s.strip() for s in raw.splitlines() if s.strip()]
    labels = [_PREFIX.match(line.translate(_FULL_WIDTH)) for line in lines]
    letters = "".join(m[1] for m in labels if m)
    if len(letters) > 1 and labels[0] and ascii_uppercase.startswith(letters):
        # A > B、B > A 中的字母是表达式的一部分。只有空格而没有标点的
        # 标签如果还夹着普通文字行，也无法可靠区分选项与续行。
        spaced = [line[label.end():] for line, label in zip(lines, labels) if label and not label[2]]
        if spaced and (any(_OPERATOR.match(t) for t in spaced) or
                       any(not label and _IMAGE.sub("", line).strip() for line, label in zip(lines, labels))):
            return [] if strict else lines
        choices = []
        for line, label in zip(lines, labels):
            if label:
                choices.append(line[label.end():])
            else:
                choices[-1] += "\n" + line
        return choices
    if any(label and label[2] for label in labels) or (strict and letters):
        # 已有明确标点却跳号、重号或乱序时，不能再套一层从 A 开始的新编号。
        return []
    # 无连续标签时不能把英文句首的冠词 A 当作选项字母删除。
    return lines


def validate_choice(kind, options, text):
    """仅在选项和字母含义明确时返回 OCS 能识别的编号，否则保留原文。"""
    name = _CHOICES.get(kind.strip().lower())
    text = text.strip()
    if not name or not options or len(text) > 128:
        return
    original = normalize("NFKC", text)
    answer = original.strip(" *\t\n\r`")
    answer = re.sub(r"^(?:正确答案|参考答案|答案|答|answers?)\s*(?:为|是|:)+\s*", "", answer, flags=re.I)
    answer = answer.strip(" *\t\n\r`").rstrip("。.").strip(" *\t\n\r`")
    values = None
    if answer.startswith("["):
        try:
            values = json.loads(answer)
        except ValueError:
            return
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            return
        answer = ",".join(values)
    if answer.startswith("(") and answer.endswith(")"):
        answer = answer[1:-1].strip()
    compact = re.fullmatch(r"[A-Za-z]{1,8}", answer)
    if not compact and not re.fullmatch(r"[A-Za-z](?:[\s,、.;#|]+[A-Za-z]){1,25}", answer):
        return
    items = _options(options, strict=True)
    if not 2 <= len(items) <= len(ascii_uppercase):
        return
    # OCS 优先进行选项文本匹配。DNA、AB、X 等可能正是用户要求的原文。
    option_text = {normalize("NFKC", item.strip()).casefold() for item in items}
    if original.casefold() in option_text or answer.casefold() in option_text:
        return
    if name == "多选题":
        # OCS 可按 JSON 数组或分隔符逐项匹配原文。例如 X、Y 是公式中的变量，
        # 分别出现在选项 A 和 B 时，不能把 ["X","Y"] 当作越界的字母编号。
        parts = values if values is not None else re.split(r"[#;|]+", answer)
        if len(parts) > 1 and all(part.strip().casefold() in option_text for part in parts):
            return
    labels = ascii_uppercase[:len(items)]
    letters = re.findall("[A-Z]", answer.upper())
    if any(letter not in labels for letter in letters):
        # 常见的两个选项连写（如 CD）可能全部越界。更长的单词和缩写，
        # 仅在包含本题选项并符合 OCS 有序字母格式时视为选项串。
        pair = len(letters) == 2 and max(letters) <= "H"
        if compact and len(letters) > 1 and not pair and (
                letters[0] not in labels or letters != sorted(set(letters))):
            return
        raise ValueError(f"模型返回的选项超出本题范围（A 至 {labels[-1]}），已跳过。")
    if name == "单选题" and len(letters) > 1:
        raise ValueError("单选题返回了多个选项，已跳过。")
    # OCS 的纯字母回退要求升序、无重复且最多 8 个字母。分隔明确时可以
    # 按选项顺序整理，连写但无序的英文单词则不能擅自拆成多个答案。
    if len(letters) > 8 or len(set(letters)) != len(letters) or (compact and letters != sorted(letters)):
        return
    return "".join(sorted(letters))


def _valid_hint(hint):
    return type(hint) is int and 1 <= hint <= 100


def has_explicit_blank_count(context, count):
    """只有明确的填空类型和有效的答题框数量可用于硬性校验。"""
    kind, hint = context.get("type"), context.get("blank_count")
    if not isinstance(kind, str) or not _valid_hint(hint) or hint != count:
        return False
    kind = kind.strip().lower()
    return kind == "completion" or kind in _FILL_TYPES


def _kind(kind, title, options, hint):
    if kind in _CHOICES:
        return _CHOICES[kind]
    if kind in _SHORT_TYPES:
        return "简答题"
    if kind in _FILL_TYPES:
        return "填空题"
    if kind not in ("completion", "unknown", "") or (kind != "completion" and options):
        return None
    # 超星把填空、简答等都传为 completion，图片题中可能一个文字空位也没有。
    if (hint and hint > 1) or "填空题" in title or _BLANK.search(title):
        return "填空题"
    if _SHORT_TASK.search(title):
        return "简答题"
    if hint:
        return "填空题"
    return "填空或简答题" if kind == "completion" else None


def _label_images(content, owners, target):
    # 旧版纯附件请求没有在图片前重复标签时，仅在数量和编号完全吻合时补上。
    if len(content) > 1 and all("text" not in p for p in content[1:]):
        markers = [f"[图片{i}]" for i in range(1, len(content))]
        if set(markers) == owners.keys():
            content[1:] = [part for label, pic in zip(markers, content[1:]) for part in (text_part(label, target), pic)]
    # 下载失败后原标签可能仍在，绝不能把下一张图顺移到这个编号。
    for i in range(1, len(content)):
        part = content[i]
        marker = part.get("text", "").strip()
        if not _IMAGE.fullmatch(marker):
            continue
        label = "、".join(owners.get(marker, ())) or "附图"
        if i + 1 >= len(content) or "text" in content[i + 1]:
            part["text"] = f"{label} {marker}（未能加载）"
        else:
            part["text"] = f"{label} {marker}"


def layout_question(fields, content, hint, target):
    """原变量留给自定义模板，只改发往上游的用户图文。返回是否按数组回填及预计项数。"""
    kind = fields["type"].strip().lower()
    title, options = fields["title"].strip(), fields["options"].strip()
    if not _valid_hint(hint):
        hint = None
    name = _kind(kind, title, options, hint)
    fields["blank_count"] = "未提供"
    if name is None:
        return False, None

    owners = {}

    def record(text, owner):
        for match in _IMAGE.finditer(text):
            roles = owners.setdefault(match[0], [])
            if owner not in roles:
                roles.append(owner)

    record(title, "题干")
    count = None
    lines = [f"【{name}】", f"题干  {title}"]
    choice = kind in _CHOICES
    if choice and options:
        items = _options(options)
        lines.extend(["", "选项"])
        if 1 < len(items) <= len(ascii_uppercase):
            for letter, item in zip(ascii_uppercase, items):
                record(item, f"选项 {letter}")
                lines.append(f"{letter}. {item}")
        else:
            # 缺少可用的选项分界时保留原文，不能按图片数量硬拆。
            record(options, "选项")
            lines.append(options)
    elif options:
        record(options, "补充材料")
        lines.append(f"补充材料  {options}")

    if name == "填空题":
        markers = sum(1 for _ in _BLANK.finditer(title))
        count = hint or markers or None
        if count:
            fields["blank_count"] = str(count)
        if markers and (not hint or hint == markers):
            numbers = iter(range(1, markers + 1))
            lines[1] = "题干  " + _BLANK.sub(lambda m: f"{m[0]}〔第{next(numbers)}空〕", title)
        if hint:
            lines.append(f"答题框共 {hint} 个。")
        elif count:
            lines.append(f"文字中有 {count} 处空位标记，请结合图片核对实际空数。")
        lines.append("按题面顺序作答，每空一项，保留重复答案。图片编号不代表空号。")
    elif name == "简答题":
        count = 1
        lines.append("结合题干和附图完整作答。分点和段落都属于同一个答案。")
    elif name == "填空或简答题":
        lines.append("结合题干和图片判断题型。填空按顺序每空一项，简答将完整回答放在同一项中。")

    text = "\n".join(lines)
    if "text" in content[0]:
        content[0]["text"] = text
    else:
        # 只有图片的旧请求也保留原始图片块。
        content.insert(0, text_part(text, target))
    _label_images(content, owners, target)
    return not choice, count
