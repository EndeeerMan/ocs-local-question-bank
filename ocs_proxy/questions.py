"""从 OCS 题面生成原生请求，并按原入口格式整理模型答案。"""
import json
import math
import re

from . import CONTENT_FIELDS
from .bridge import complete_text
from .content import _last_user, user_content
from .model_params import apply_model_params
from .question_layout import _CHOICES, layout_question, validate_choice


_PREFIX = re.compile(
    r"^(?:参考答案|正确答案|填空答案|答案|回答|答|answers?)"
    r"(?:(?:为|是)?\s*[:：]\s*|(?:为|是)\s*(?=[\[{]))", re.I,
)
_LABEL = re.compile(
    r"(?:^|(?<=\s)|(?<!^)[，,；;、]\s*)(?:(?:第\s*(\d+)\s*空|空\s*(\d+))\s*[:：、.．]?"
    r"|[（(](\d+)[)）]\s*[:：]?|(\d+)(?:[、)）:：]|[.．](?!\d))|([①②③④⑤⑥⑦⑧⑨⑩]))\s*"
)
_BROKEN_ARRAY = "填空答案的 JSON 数组不完整或格式错误，已跳过以免错位。"


def _array_fragment(text, error):
    # 数学区间 [0,1)、[x,y]、代码下标等也可能以方括号开头。
    # 仅识别有字符串元素、显式答案字段或残缺数字列表的 JSON 特征。
    if (isinstance(error, json.JSONDecodeError) and error.msg == "Extra data"
            and re.match(r"\[|\.\w|\(|[+*]", text[error.pos:error.pos + 2])):
        # 例如 ["a", "b"][0] 是完整的表达式。
        return False
    if re.fullmatch(r'\[\s*(?:-?\d|,)[0-9eE+.,\s-]*\]?', text):
        # 闭合的 [1 0] 和 [1+2] 可能是向量、算式。缺右括号或出现空元素才按残缺数组处理。
        return not text.endswith("]") or bool(re.search(r"[\[,]\s*[,\]]", text))
    return (
        re.match(r'^\[[0-9eE+.,\s-]*"', text)
        or re.match(r'^\{\s*"(?:answers?|答案)"\s*:', text)
        or re.match(r'^\[\s*(?:null|true|false)\s*(?:,|$)', text)
        or re.fullmatch(r'"[^"\n]*"(?:\s*,\s*"[^"\n]*")*\s*\]', text)
    )


def _numbered(text):
    # 允许“1、甲2、乙”和“（1）甲（2）乙”这样的紧连编号。
    text = re.sub(r"(?<=[^\s\d.．])(?=\d+、|[（(]\d+[)）]|[①②③④⑤⑥⑦⑧⑨⑩])", " ", text)
    matches = list(_LABEL.finditer(text))
    if not matches or matches[0].start():
        return None
    # “1. 12:30”里的时间和“1:2”这样的比例可能是正文。
    # 仍兼容从 1 开始的连续冒号编号，如“1:123；2:456”。
    ratio = re.compile(r"\d+[:：]\d")
    if not ratio.match(text):
        matches = [m for m in matches if not (m[4] and ratio.match(text, m.start(4)))]
    elif len(matches) == 1:
        return None
    pieces = []
    for i, match in enumerate(matches, 1):
        label = next(group for group in match.groups() if group)
        index = ord(label) - ord("①") + 1 if label in "①②③④⑤⑥⑦⑧⑨⑩" else int(label)
        if i != index:
            # 同一格式从 1 开始却跳号或重复，不能再按行拆分并把后续答案前移。
            if i > 1 and not ratio.match(text) and all(m.lastindex == matches[0].lastindex for m in matches):
                raise ValueError("填空答案编号不连续，已跳过以免错位。")
            return None
        end = matches[i].start() if i < len(matches) else len(text)
        pieces.append(text[match.end():end].strip())
    return pieces


def _plain(text, expected):
    if expected == 1:
        # 简答的分点、段落、标点均属于同一输入框，保留原有编号。
        return [re.sub(r"^(?:第\s*1\s*空|空\s*1)\s*[:：、.]\s*", "", text)]
    # “1、2、3”中的数字本身就是答案，先于“1、甲2、乙”的编号规则处理。
    if "、" in text:
        numbers = [s.strip() for s in text.split("、")]
        if all(re.fullmatch(r"[+\-−]?\d+(?:[.．]\d+)?", n) for n in numbers):
            return numbers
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
    text = text.strip()
    # 只剥掉加粗的答案前缀或整个 JSON 外层，保留字符串中的 ** 运算符。
    if text.startswith("**"):
        label, close, rest = text[2:].partition("**")
        unwrapped = label + rest
        prefix = _PREFIX.match(unwrapped)
        if close and prefix and prefix.end() >= len(label):
            text = unwrapped
    text = _PREFIX.sub("", text).strip()
    if text.startswith("**") and text.endswith("**"):
        inner = _PREFIX.sub("", text[2:-2].strip())
        if inner.startswith(("[", "{")):
            text = inner
    fence = re.fullmatch(r"\x60{3}(?:json|text)?\s*\n(.*?)\n?\x60{3}", text, re.I | re.S)
    if fence:
        text = fence[1].strip()
    elif re.match(r"^\x60{3}(?:json|text)?\s*\n\s*\[", text, re.I):
        raise ValueError(_BROKEN_ARRAY)
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as error:
        if _array_fragment(text, error):
            raise ValueError(_BROKEN_ARRAY) from None
        value = None
    if isinstance(value, dict):
        for key in ("answers", "answer", "答案"):
            if key in value:
                value = value[key]
                if type(value) in (int, float):
                    value = [value]
                elif not isinstance(value, (list, str)):
                    raise ValueError(_BROKEN_ARRAY)
                break
    if isinstance(value, list):
        parts = value
    elif isinstance(value, str):
        parts = [value]
    else:
        parts = _plain(text, expected)
    if not parts or any(type(p) not in (str, int, float) or not str(p).strip()
                        or (type(p) is float and not math.isfinite(p)) for p in parts):
        raise ValueError("填空答案缺少有效内容，已跳过以免错位。")
    answers = [str(p).strip() for p in parts]
    if any(re.search(r"<[a-z!/][^>]*>", part, re.I) for part in answers):
        raise ValueError("填空答案含 HTML，已跳过。")
    # 旧版题库先检查整段 JSON 再解析。避免把不同空的 x<y 和 u>v 连成 HTML 标签。
    return json.dumps(answers, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")


PREVIOUS_PROMPT = """请结合题干、选项和所附图片作答。[图片N] 对应相同编号的图片。
只输出最终答案，不要解释、题号、Markdown 或“答案：”前缀。
单选和多选按选项顺序输出大写字母，如 B 或 AC。判断题只答正确或错误。
填空题（completion）严格按空格顺序输出 JSON 字符串数组，每个空一项，保留重复答案。
根据题面判断空数，文字标记估计的空数为 {{blank_count}}，图片中的空也要计入。
单空示例 ["New York"]，多空示例 ["甲","乙"]。不要合并多个空，不要自行增加空。
如果是简答题，直接输出完整答案。"""

LAYOUT_PROMPT = """结合题干、选项及所有附图作答。[图片N] 只表示附件编号，请按标注的归属读图。
只输出最终答案，不加题号、答案前缀或 Markdown。
单选只输出一个大写选项字母，多选按选项顺序输出大写字母，如 AC。先核对题干和所选项中的符号、上下标及分母，再返回字母。
判断题只答正确或错误。
填空题按题面顺序输出 JSON 字符串数组。每空一项，保留重复答案和短语中的空格。文字估计空数为 {{blank_count}}，还要核对图片中的空。单空示例 ["New York"]，多空示例 ["甲","乙"]。
简答题直接回答问题，保留必要的论据或计算步骤，分点和段落放在同一个 JSON 字符串数组元素中。
若题型为填空或简答题，请根据文字和图片中的实际要求选择上述格式。"""

DEFAULT_PROMPT = LAYOUT_PROMPT.replace(
    "只输出最终答案",
    "读图时注意细小符号的数量和位置，核对撇号、正负号、小数点、上下标和分数线。\n只输出最终答案",
)

_VARIABLE = re.compile(r"\{\{(prompt|model|type|title|options|question|blank_count)\}\}")
_CHAPTER_LABELS = {"single": "单选题", "multiple": "多选题", "judgement": "判断题",
                   "fill_blank": "填空题", "short_answer": "简答题", "completion": None}
_PENDING = "〔待核字〕"


def default_body(protocol):
    field, key = CONTENT_FIELDS[protocol]
    user = {"role": "user", key: "{{content}}"}
    if protocol == "genai":
        return {"systemInstruction": {"parts": [{"text": "{{prompt}}"}]}, "contents": [user]}
    body = {"model": "{{model}}", "stream": False, field: [user]}
    if protocol == "chat":
        body["messages"].insert(0, {"role": "system", "content": "{{prompt}}"})
    elif protocol == "responses":
        body["instructions"] = "{{prompt}}"
    else:
        body.update(system="{{prompt}}", max_tokens=4096)
    return body


def content_turn_index(protocol, custom):
    """定位模板中承载题目的用户消息。渲染后消息顺序不变。"""
    field, key = CONTENT_FIELDS[protocol]
    turns = custom.get(field)
    if isinstance(turns, list):
        return next((i for i, turn in enumerate(turns) if isinstance(turn, dict)
                     and turn.get("role") == "user" and turn.get(key) == "{{content}}"), None)


def validate_template(protocol, custom):
    if protocol not in CONTENT_FIELDS or not isinstance(custom, dict):
        raise ValueError("请求体应为 JSON 对象。")
    try:
        json.dumps(custom, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("请求体含有无效 JSON 值或嵌套过深。") from None
    if custom.get("stream", False) is not False:
        raise ValueError("OCS 需要一次性获取完整回复，请移除 stream 或设为 false。")
    if "model" in custom and (protocol == "genai" or custom["model"] != "{{model}}"):
        raise ValueError("模型名请在主界面设置。GenAI 不填 model，其他协议可用 {{model}}。")
    if "ocs_context" in custom:
        raise ValueError("ocs_context 仅供本机读取题目信息。")
    field, key = CONTENT_FIELDS[protocol]
    if field in custom and content_turn_index(protocol, custom) is None:
        raise ValueError(f'请在 {field} 的 user 消息中保留 "{key}": "{{{{content}}}}"，以便传入全部图文。')


def _clean_chapter_header(info, content):
    """只处理与 OCS 结构化字段完全一致的标题前缀。保留原请求、正文及选项。"""
    kind, title, options = info["type"], info["title"], info["options"]
    if kind not in _CHAPTER_LABELS or _PENDING not in title:
        return
    first, *rest = title.split(maxsplit=1)
    if not rest or not first.startswith("【"):
        return
    suffix = "\n" + options if options else ""
    if content[0].get("text") != kind + "\n" + title + suffix:
        return
    body = rest[0]
    if first == "【" + _PENDING * 3 + "】":
        # 旧助手在无字库时会遮住整个题型。仅当余下全是从 1 开始、
        # 与实际附件逐一对应的图片时，才将这三个标记视为题型。
        for n, token in enumerate(body.split(), 1):
            if (token != f"[图片{n}]" or 2 * n >= len(content)
                    or content[2 * n - 1].get("text") != token or "text" in content[2 * n]):
                return
    else:
        # 首字和末尾的「题」必须明示。completion 不能区分填空和简答。
        label = _CHAPTER_LABELS[kind]
        if not label or first != f"【{label[0]}{_PENDING}题】":
            return
    info["title"] = body
    info["question"] = kind + "\n" + body + suffix
    content[0]["text"] = info["question"]


def question_fields(data, question):
    """图片归属、题面排版与答案校验共用的题型和选项，兼容旧版合并文本。"""
    context = data.get("ocs_context") or {}
    if not isinstance(context, dict):
        raise ValueError("OCS 题目信息格式错误。")
    kind, _, rest = question.replace("\r\n", "\n").partition("\n")
    if kind not in ("completion", "single", "multiple", "judgement", "unknown", "short_answer", "fill_blank"):
        kind, rest = "unknown", question
    info = {"type": kind, "title": rest, "options": ""}
    for key in info:
        value = context.get(key, info[key])
        if not isinstance(value, str):
            raise ValueError("OCS 题目信息应为文本。")
        info[key] = value
    info["question"] = question
    if kind in ("single", "multiple") and _CHOICES.get(info["type"].strip().lower()) == _CHOICES[kind]:
        # 旧题库只发「题型、单行题干、逐行选项」。只给了部分字段时，
        # 必须与合并文本的完整前缀或后缀吻合，才能恢复另一部分。
        if "options" not in context and "title" not in context:
            info["title"], _, info["options"] = rest.partition("\n")
        elif "options" not in context:
            prefix = info["title"].replace("\r\n", "\n") + "\n"
            if rest.startswith(prefix):
                info["options"] = rest[len(prefix):]
        elif "title" not in context and info["options"]:
            info["title"] = rest.removesuffix("\n" + info["options"].replace("\r\n", "\n"))
    return context, info


def context_for(data, content, target):
    question = next((p["text"] for p in content if "text" in p), "")
    context, info = question_fields(data, question)
    if "type" in context and "title" in context and ("options" in context or not info["options"]):
        _clean_chapter_header(info, content)
    as_array, count = layout_question(info, content, context.get("blank_count"), target)
    return info, as_array, count


def validate_answer(data, source, text):
    """只检查明确的选项字母。沿用原题的选项顺序，不重复解码或增强图片。"""
    context = data.get("ocs_context") or {}
    question = ""
    if "type" not in context or "options" not in context:
        content = _last_user(data, source)
        if isinstance(content, str):
            question = content
        elif isinstance(content, list):
            question = next((part["text"] for part in content if isinstance(part, dict)
                             and isinstance(part.get("text"), str) and part["text"].strip()), "")
    _, fields = question_fields(data, question)
    return validate_choice(fields["type"], fields["options"], text) or text


def make_request(provider, source, data):
    target = provider.protocol
    content = user_content(data, source, target)
    fields, as_array, count = context_for(data, content, target)
    fields["model"] = provider.model

    def expand(text):
        return _VARIABLE.sub(lambda m: fields.get(m[1], m[0]), text)

    fields["prompt"] = expand(provider.ocs_prompt)

    def render(value):
        if isinstance(value, str):
            return content if value == "{{content}}" else expand(value)
        if isinstance(value, list):
            return [render(item) for item in value]
        if isinstance(value, dict):
            return {k: render(v) for k, v in value.items()}
        return value

    custom = provider.ocs_bodies.get(target, {})
    validate_template(target, custom)
    body = default_body(target)
    if not fields["prompt"].strip():
        if target == "chat":
            body["messages"].pop(0)
        else:
            for key in ("instructions", "system", "systemInstruction"):
                body.pop(key, None)
    body.update(custom)
    request = render(body)
    apply_model_params(provider, request)
    return request, as_array, count, sum("text" not in part for part in content)


def format_reply(data, source, target, as_array, count, *, request=None):
    """旧版题库和切换前复制的题库都按它们原先的协议收到最终文字。"""
    text = complete_text(data, target)
    if as_array:
        text = normalize_completion(text, count)
    elif request is not None:
        text = validate_answer(request, source, text)
    if source == "chat":
        return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
    if source == "responses":
        return {"status": "completed", "output_text": text, "output": [
            {"role": "assistant", "type": "message", "content": [{"type": "output_text", "text": text}]}]}
    if source == "anthropic":
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}
    return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": text}]}}]}
