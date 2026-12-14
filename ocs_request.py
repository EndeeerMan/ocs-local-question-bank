"""在本机将 OCS 图文、服务商提示词和 JSON 模板合并为原生请求。"""
import json
import re

from bridge import reply_text
from completion import normalize_completion
from model_params import apply_model_params
from ocs_content import user_content
from question_layout import layout_question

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
_FIELDS = {"chat": "messages", "responses": "input", "anthropic": "messages", "genai": "contents"}
_CHAPTER_LABELS = {"single": "单选题", "multiple": "多选题", "judgement": "判断题",
                   "fill_blank": "填空题", "short_answer": "简答题", "completion": None}
_PENDING = "〔待核字〕"


def default_body(protocol):
    user = {"role": "user", "parts" if protocol == "genai" else "content": "{{content}}"}
    if protocol == "genai":
        return {"systemInstruction": {"parts": [{"text": "{{prompt}}"}]}, "contents": [user]}
    body = {"model": "{{model}}", "stream": False, _FIELDS[protocol]: [user]}
    if protocol == "chat":
        body["messages"].insert(0, {"role": "system", "content": "{{prompt}}"})
    elif protocol == "responses":
        body["instructions"] = "{{prompt}}"
    else:
        body.update(system="{{prompt}}", max_tokens=4096)
    return body


def validate_template(protocol, custom):
    if protocol not in _FIELDS or not isinstance(custom, dict):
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
    field = _FIELDS[protocol]
    if field in custom:
        key = "parts" if protocol == "genai" else "content"
        turns = custom[field]
        if not isinstance(turns, list) or not any(
            isinstance(turn, dict) and turn.get("role") == "user" and turn.get(key) == "{{content}}"
            for turn in turns
        ):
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


def context_for(data, content, target):
    context = data.get("ocs_context") or {}
    if not isinstance(context, dict):
        raise ValueError("OCS 题目信息格式错误。")
    question = next((p["text"] for p in content if "text" in p), "")
    kind, _, rest = question.partition("\n")
    if kind not in ("completion", "single", "multiple", "judgement", "unknown", "short_answer", "fill_blank"):
        kind, rest = "unknown", question
    info = {"type": kind, "title": rest, "options": ""}
    for key in info:
        value = context.get(key, info[key])
        if not isinstance(value, str):
            raise ValueError("OCS 题目信息应为文本。")
        info[key] = value
    info["question"] = question
    if "type" in context and "title" in context:
        _clean_chapter_header(info, content)
    if "options" not in context and "title" not in context and kind in ("single", "multiple"):
        # 早期题库只发「题型、单行题干、逐行选项」。
        info["title"], _, info["options"] = rest.partition("\n")
    as_array, count = layout_question(info, content, context.get("blank_count"), target)
    return info, as_array, count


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


def format_reply(data, source, target, as_array, count):
    """旧版题库和切换前复制的题库都按它们原先的协议收到最终文字。"""
    text, reason = reply_text(data, target)
    allowed = {"chat": ("stop",), "responses": (), "anthropic": ("end_turn", "stop_sequence"),
               "genai": ("STOP",)}
    if reason and reason not in allowed[target]:
        raise ValueError("模型未完整作答，请检查输出上限或模型限制。")
    if target == "responses" and (data.get("status", "completed") != "completed" or any(
        isinstance(item, dict) and item.get("type") == "message" and item.get("status", "completed") != "completed"
        for item in (data.get("output") or [])
    )):
        raise ValueError("模型尚未生成完整答案。")
    if as_array:
        text = normalize_completion(text, count)
    if source == "chat":
        return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
    if source == "responses":
        return {"status": "completed", "output_text": text, "output": [
            {"role": "assistant", "type": "message", "content": [{"type": "output_text", "text": text}]}]}
    if source == "anthropic":
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}
    return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": text}]}}]}
