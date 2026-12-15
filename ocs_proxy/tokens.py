"""跨协议响应、题目报告和本地统计共用的 Token 计数规则。"""
from typing import NamedTuple


MAX_COUNT = (1 << 63) - 1


class TokenTotals(NamedTuple):
    input: int | None
    output: int | None
    cached: int | None
    total: int | None
    written: int | None
    written_1h: int | None


def _object(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return type(value) is int and 0 <= value <= MAX_COUNT


def usage_sources(reply, protocol):
    """先读网关外层，再用原生事件内的有效字段覆盖同名计数。"""
    key = "usageMetadata" if protocol == "genai" else "usage"
    yield reply, _object(reply.get(key))
    wrapper = {"responses": "response", "anthropic": "message"}.get(protocol)
    if wrapper and isinstance(body := reply.get(wrapper), dict):
        yield body, _object(body.get(key))


def update_counts(counts, protocol, usage):
    """把上游的累计快照合入本次请求，保留流式响应先前事件中的字段。"""
    def put(key, *values):
        for value in values:
            if _count(value):
                counts[key] = value
                break

    if protocol == "genai":
        put("input", usage.get("promptTokenCount"))
        put("tool", usage.get("toolUsePromptTokenCount"))
        put("output", usage.get("candidatesTokenCount"))
        put("thoughts", usage.get("thoughtsTokenCount"))
        put("cache", usage.get("cachedContentTokenCount"))
        put("total", usage.get("totalTokenCount"))
    elif protocol == "anthropic":
        put("input", usage.get("input_tokens"))
        put("output", usage.get("output_tokens"))
        put("cache", usage.get("cache_read_input_tokens"))
        put("write", usage.get("cache_creation_input_tokens"))
        creation = _object(usage.get("cache_creation"))
        put("1h", creation.get("ephemeral_1h_input_tokens"))
        put("5m", creation.get("ephemeral_5m_input_tokens"))
        put("total", usage.get("total_tokens"))
    else:
        # OpenAI 两种接口的总输入已经包括缓存命中，推理量也包含在总输出内。
        preferred, alternate = ("prompt", "completion"), ("input", "output")
        if protocol == "responses":
            preferred, alternate = alternate, preferred
        put("input", usage.get(preferred[0] + "_tokens"), usage.get(alternate[0] + "_tokens"))
        put("output", usage.get(preferred[1] + "_tokens"), usage.get(alternate[1] + "_tokens"))
        put("cache", _object(usage.get(preferred[0] + "_tokens_details")).get("cached_tokens"),
            _object(usage.get(alternate[0] + "_tokens_details")).get("cached_tokens"),
            usage.get("prompt_cache_hit_tokens"), usage.get("cached_tokens"))
        put("total", usage.get("total_tokens"))


def token_totals(c, protocol):
    inp, out, cache = c.get("input"), c.get("output"), c.get("cache")
    write, hour = c.get("write"), c.get("1h")
    if write is None and hour is not None and "5m" in c:
        write = hour + c["5m"]
    if hour is not None and write is not None and hour > write:
        hour = None
    if inp is not None:
        if protocol == "anthropic":
            inp += (cache or 0) + (write or 0)
        inp += c.get("tool", 0)
        if cache is not None and cache > inp:
            cache = None
    if out is not None:
        out += c.get("thoughts", 0)
    total = c.get("total")
    if total is None and inp is not None and out is not None:
        total = inp + out
    counts = (inp, out, cache, total, write, hour)
    return TokenTotals(*(n if _count(n) else None for n in counts))


def reply_tokens(reply, protocol):
    counts = {}
    for _, usage in usage_sources(reply, protocol):
        if usage:
            update_counts(counts, protocol, usage)
    return token_totals(counts, protocol)
