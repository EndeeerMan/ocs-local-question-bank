"""把填空答案整理成 OCS splitAnswer 优先识别的 JSON 字符串数组。"""
import json
import re

_PREFIX = re.compile(r"^(?:参考答案|正确答案|填空答案|答案|回答|答案为|答|answers?)\s*[:：]\s*", re.I)
_LABEL = re.compile(
    r"(?:^|(?<=\s))(?:(?:第\s*([0-9]+)\s*空|空\s*([0-9]+))\s*[:：、.]?"
    r"|[（(](\d+)[)）]\s*[:：]?|(\d+)(?:[、)）:：]|\.(?!\d))|([①②③④⑤⑥⑦⑧⑨⑩]))\s*"
)


def _numbered(text):
    # 允许“1、甲2、乙”和“（1）甲（2）乙”这样的紧连编号。
    text = re.sub(r"(?<=[^\s\d.])(?=\d+、|[（(]\d+[)）]|[①②③④⑤⑥⑦⑧⑨⑩])", " ", text)
    matches = list(_LABEL.finditer(text))
    if not matches or matches[0].start():
        return None
    pieces = []
    for i, match in enumerate(matches, 1):
        label = next(group for group in match.groups() if group)
        index = ord(label) - ord("①") + 1 if label in "①②③④⑤⑥⑦⑧⑨⑩" else int(label)
        if i != index:
            return None
        end = matches[i].start() if i < len(matches) else len(text)
        pieces.append(text[match.end():end].strip())
    return pieces


def _plain(text, expected):
    if expected == 1:
        # 简答的分点、段落、标点均属于同一输入框，保留原有编号。
        return [re.sub(r"^(?:第\s*1\s*空|空\s*1)\s*[:：、.]\s*", "", text)]
    numbered = _numbered(text)
    if numbered and len(numbered) > 1:
        return numbered
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    if len(lines) > 1:
        return [re.sub(r"^[-*•]\s+", "", line) for line in lines]
    for sep in ("###", "===", "---", "#", "；", ";", "|"):
        if sep in text and not (sep == "#" and "C#" in text):
            parts = [s.strip() for s in text.split(sep)]
            if all(parts) and (expected is None or len(parts) == expected):
                return parts
    if expected and expected > 1:
        for pattern in (r"[、，,]", r"\s+"):
            parts = re.split(pattern, text)
            if len(parts) == expected and all(p.strip() for p in parts):
                return parts
    return numbered if numbered and numbered[0] else [text]


def normalize_completion(text: str, expected: int | None = None) -> str:
    text = _PREFIX.sub("", text.strip()).strip()
    fence = re.fullmatch(r"\x60{3}(?:json|text)?\s*\n(.*?)\n?\x60{3}", text, re.I | re.S)
    if fence:
        text = fence[1].strip()
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if isinstance(value, dict):
        value = next((value[k] for k in ("answers", "answer", "答案") if k in value), None)
    if isinstance(value, list):
        parts = value
    elif isinstance(value, str):
        parts = [value]
    else:
        parts = _plain(text, expected)
    if not parts or any(type(p) not in (str, int, float) or not str(p).strip() for p in parts):
        raise ValueError("填空答案缺少有效内容，已跳过以免错位。")
    answers = [str(p).strip() for p in parts]
    if any(re.search(r"<[a-z!/][^>]*>", part, re.I) for part in answers):
        raise ValueError("填空答案含 HTML，已跳过。")
    return json.dumps(answers, ensure_ascii=False, separators=(",", ":"))
