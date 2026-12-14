"""模型面板的字段定义、取值校验和四种协议的参数映射。"""
from dataclasses import dataclass
import math
import re


@dataclass(frozen=True)
class Field:
    title: str
    kind: type = str
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple = ()


EFFORT = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
FIELDS = {
    "max_tokens": Field("最大输出 Token · 正整数", int, 1),
    "token_field": Field("输出上限字段 · 兼容旧站点", choices=("max_completion_tokens", "max_tokens")),
    "temperature": Field("温度 Temperature · 0 至 2", float, 0, 2),
    "top_p": Field("核采样 Top P · 0 至 1", float, 0, 1),
    "top_k": Field("候选数 Top K · 正整数", int, 1),
    "frequency_penalty": Field("频率惩罚 · -2 至 2", float, -2, 2),
    "presence_penalty": Field("存在惩罚 · -2 至 2", float, -2, 2),
    "seed": Field("随机种子 Seed · 整数", int, -(2**31), 2**31 - 1),
    "reasoning_effort": Field("推理强度 Effort", choices=EFFORT),
    "verbosity": Field("回答详细程度 Verbosity", choices=("low", "medium", "high")),
    "detail": Field("图片精度 Detail", choices=("auto", "low", "high", "original")),
    "truncation": Field("超长输入处理 Truncation", choices=("auto", "disabled")),
    "thinking": Field("思考模式 Thinking", choices=("adaptive", "enabled", "disabled")),
    "budget_tokens": Field("手动思考预算 · 至少 1024", int, 1024),
    "thinking_level": Field("思考等级 Thinking Level", choices=("MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH")),
    "thinking_budget": Field("思考预算 · -1 自动，0 关闭", int, -1),
    "stop": Field("停止词 · 每行一个，换行符写作 \\n", list),
}
_KEYS = {
    "chat": ("max_tokens", "token_field", "temperature", "top_p", "frequency_penalty", "presence_penalty",
             "reasoning_effort", "verbosity", "detail", "seed", "stop"),
    "responses": ("max_tokens", "detail", "temperature", "top_p", "reasoning_effort", "verbosity", "truncation"),
    "anthropic": ("max_tokens", "reasoning_effort", "thinking", "budget_tokens", "temperature", "top_p",
                  "top_k", "stop"),
    "genai": ("max_tokens", "seed", "temperature", "top_p", "top_k", "frequency_penalty", "thinking_level",
              "thinking_budget", "presence_penalty", "stop"),
}


def fields_for(protocol):
    fields = {k: FIELDS[k] for k in _KEYS[protocol]}
    if protocol == "anthropic":
        fields["reasoning_effort"] = Field("推理强度 Effort", choices=EFFORT[2:])
        fields["temperature"] = Field("温度 Temperature · 0 至 1", float, 0, 1)
    return fields


def validate_params(protocol, params):
    if protocol not in _KEYS or not isinstance(params, dict):
        raise ValueError("模型设置格式错误。")
    fields = fields_for(protocol)
    for key, value in params.items():
        if key not in fields:
            raise ValueError("模型参数与所选协议不匹配。")
        field = fields[key]
        if field.choices:
            if value not in field.choices:
                raise ValueError(f"请选择有效的{field.title}。")
        elif field.kind is list:
            if (not isinstance(value, list) or not value or
                    any(not isinstance(s, str) or not s for s in value)):
                raise ValueError("每个停止词都必须是非空字符串。")
            if protocol in ("chat", "genai") and len(value) > 4:
                raise ValueError("请最多填写 4 个停止词。")
        else:
            if type(value) not in (int, float) or (field.kind is int and type(value) is not int):
                raise ValueError("请检查数值格式 · " + field.title)
            if ((type(value) is float and not math.isfinite(value))
                    or (field.minimum is not None and value < field.minimum)
                    or (field.maximum is not None and value > field.maximum)):
                raise ValueError("参数超出范围 · " + field.title)
    if "token_field" in params and "max_tokens" not in params:
        raise ValueError("选择输出上限字段后，请填写最大输出 Token。")
    if "thinking_budget" in params and "thinking_level" in params:
        raise ValueError("Gemini 思考等级与思考预算只能设置一项。")
    if (params.get("thinking") == "enabled") != ("budget_tokens" in params):
        raise ValueError("手动思考模式 enabled 和手动思考预算需要一起设置。")


def parse_params(protocol, raw):
    """仅保存用户填写的字段。0、-1 和 disabled 都是有效的显式取值。"""
    result = {}
    for key, field in fields_for(protocol).items():
        text = raw.get(key, "").strip()
        if not text:
            continue
        if field.kind is list:
            result[key] = [s.replace(r"\n", "\n") for s in text.splitlines() if s.strip()]
        else:
            try:
                result[key] = field.kind(text)
            except ValueError:
                raise ValueError("请检查数值格式 · " + field.title) from None
    validate_params(protocol, result)
    return result


def _image_detail(body, protocol, value, override):
    turns = body.get("input" if protocol == "responses" else "messages")
    if not isinstance(turns, list):
        return
    for msg in turns:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for part in msg["content"]:
            if not isinstance(part, dict):
                continue
            if protocol == "chat" and part.get("type") == "image_url":
                image = part.get("image_url")
            elif protocol == "responses" and part.get("type") == "input_image":
                image = part
            else:
                continue
            if isinstance(image, dict) and (override or "detail" not in image):
                image["detail"] = value


def _child(body, name):
    if name not in body:
        body[name] = {}
    if not isinstance(body[name], dict):
        raise ValueError(f"请检查请求体，{name} 需要是 JSON 对象。")
    return body[name]


def _gemini(body, params, override):
    snake = "generation_config" in body and "generationConfig" not in body
    config = _child(body, "generation_config" if snake else "generationConfig")

    def write(group, name, value):
        alias = re.sub(r"([A-Z])", r"_\1", name).lower()
        if not override and (name in group or alias in group):
            return
        group.pop(name, None)
        group.pop(alias, None)
        group[alias if snake else name] = value

    for key, name in (("temperature", "temperature"), ("top_p", "topP"), ("top_k", "topK"),
                      ("max_tokens", "maxOutputTokens"), ("seed", "seed"), ("stop", "stopSequences"),
                      ("frequency_penalty", "frequencyPenalty"), ("presence_penalty", "presencePenalty")):
        if key in params:
            write(config, name, params[key])
    if "thinking_budget" in params or "thinking_level" in params:
        thinking = _child(config, "thinking_config" if "thinking_config" in config or
                          (snake and "thinkingConfig" not in config) else "thinkingConfig")
        keys = ("thinkingLevel", "thinkingBudget", "thinking_level", "thinking_budget")
        if not override and any(k in thinking for k in keys):
            return
        for key in keys:
            thinking.pop(key, None)
        if "thinking_level" in params:
            write(thinking, "thinkingLevel", params["thinking_level"])
        else:
            write(thinking, "thinkingBudget", params["thinking_budget"])


def apply_model_params(provider, body, *, override=True):
    """修改单次请求。OCS 和连接测试优先用面板值，普通客户端优先用已有值。"""
    proto = provider.protocol
    params = provider.model_params.get(proto, {})
    if not params:
        return
    validate_params(proto, params)
    if proto == "genai":
        _gemini(body, params, override)
        return

    def put(target, key, value):
        if override or key not in target:
            target[key] = value

    for key in ("temperature", "top_p", "top_k", "seed", "presence_penalty", "frequency_penalty", "truncation"):
        if key in params:
            put(body, key, params[key])
    if "max_tokens" in params:
        if proto == "chat":
            if override or not ("max_tokens" in body or "max_completion_tokens" in body):
                body.pop("max_tokens", None)
                body.pop("max_completion_tokens", None)
                body[params.get("token_field", "max_completion_tokens")] = params["max_tokens"]
        else:
            put(body, "max_output_tokens" if proto == "responses" else "max_tokens", params["max_tokens"])
    if "stop" in params:
        put(body, "stop_sequences" if proto == "anthropic" else "stop", params["stop"])
    if "reasoning_effort" in params:
        if proto == "chat":
            put(body, "reasoning_effort", params["reasoning_effort"])
        else:
            section = "output_config" if proto == "anthropic" else "reasoning"
            put(_child(body, section), "effort", params["reasoning_effort"])
    if "verbosity" in params:
        put(_child(body, "text") if proto == "responses" else body, "verbosity", params["verbosity"])
    if "detail" in params:
        _image_detail(body, proto, params["detail"], override)
    if "thinking" in params and (override or "thinking" not in body):
        thinking = _child(body, "thinking")
        thinking["type"] = params["thinking"]
        thinking.pop("budget_tokens", None)
        if "budget_tokens" in params:
            thinking["budget_tokens"] = params["budget_tokens"]
    if proto == "anthropic" and isinstance(body.get("thinking"), dict):
        budget = body["thinking"].get("budget_tokens")
        limit = body.get("max_tokens")
        if type(budget) is int and type(limit) is int and budget >= limit:
            raise ValueError("手动思考预算必须小于最大输出 Token。")
