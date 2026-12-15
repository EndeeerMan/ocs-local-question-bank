"""OCS 非流式图文转换。两个入口都以 source 表示客户端、target 表示上游。"""
import re
import time
import uuid

from .tokens import reply_tokens


def _items(value):
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError("消息或内容块格式错误，需要对象数组。")
    return value


def _text(text, target):
    if not isinstance(text, str):
        raise ValueError("文本内容需要字符串。")
    if target == "genai":
        return {"text": text}
    return {"type": "input_text" if target == "responses" else "text", "text": text}


def _image(block, target):
    image = block.get("image_url")
    detail = (image if isinstance(image, dict) else block).get("detail")
    url = image.get("url") if isinstance(image, dict) else image
    if not isinstance(url, str):
        raise ValueError("跨协议图片需要图像数据，不能直接传递文件 ID。")
    match = re.match(r"data:(image/[\w.+-]+);base64,", url, re.I)
    if not match or len(url) == match.end():
        raise ValueError("跨协议图片需要非空的 Base64 图片地址。")
    if target == "anthropic":
        return {"type": "image", "source": {
            "type": "base64", "media_type": match[1].lower(), "data": url[match.end():]
        }}
    if target == "genai":
        return {"inlineData": {"mimeType": match[1].lower(), "data": url[match.end():]}}
    options = {"detail": detail} if detail else {}
    if target == "chat":
        return {"type": "image_url", "image_url": {"url": url, **options}}
    return {"type": "input_image", "image_url": url, **options}


def _conversation(payload, source, target):
    system, turns = [], []
    if source == "responses":
        if payload.get("instructions"):
            system.append(_text(payload["instructions"], target)["text"])
        messages = payload.get("input")
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
    else:
        messages = payload.get("messages")
    for message in _items(messages):
        role = message.get("role")
        if (message.get("type", "message") != "message" or message.get("tool_calls")
                or role not in ("user", "assistant", "system", "developer")):
            raise ValueError("跨协议仅支持普通图文对话，工具和其他消息请使用同协议接口。")
        content = message.get("content")
        parts = []
        if isinstance(content, str):
            parts.append(_text(content, target))
        else:
            for block in _items(content):
                kind = block.get("type")
                if kind in ("input_text", "output_text", "text"):
                    parts.append(_text(block.get("text"), target))
                elif kind in ("image_url", "input_image") and role == "user":
                    parts.append(_image(block, target))
                else:
                    raise ValueError("跨协议仅支持文本以及用户消息中的图片。")
        if not parts:
            raise ValueError("消息没有可用的图文内容，请检查图片地址。")
        if role in ("system", "developer"):
            system.extend(part["text"] for part in parts)
        elif target == "genai":
            turns.append({"role": "model" if role == "assistant" else "user", "parts": parts})
        elif role == "assistant":
            turns.append({"role": role, "content": "".join(part["text"] for part in parts)})
        else:
            turns.append({"role": role, "content": parts})
    if not turns:
        raise ValueError("跨协议请求需要对话内容。")
    return "\n\n".join(system), turns


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    if source not in ("chat", "responses") or target not in ("chat", "responses", "anthropic", "genai"):
        raise ValueError("代理不支持这组跨协议转换。")
    if (payload.get("n", 1) != 1 or any(payload.get(k) for k in (
            "tools", "functions", "previous_response_id", "conversation", "prompt",
            "response_format", "text", "audio", "modalities", "reasoning", "reasoning_effort",
            "frequency_penalty", "presence_penalty", "logprobs", "logit_bias"))):
        raise ValueError("跨协议仅支持单条图文回复和常用采样参数，高级参数请使用同协议接口。")
    system, turns = _conversation(payload, source, target)
    limit = next((payload[k] for k in ("max_completion_tokens", "max_output_tokens", "max_tokens")
                  if payload.get(k) is not None), None)
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError("输出上限需要填正整数。")
    stop = payload.get("stop")
    if isinstance(stop, str):
        stop = [stop]
    if stop and (not isinstance(stop, list) or not all(isinstance(s, str) for s in stop)):
        raise ValueError("停止词需要字符串或字符串数组。")
    params = {k: payload[k] for k in ("temperature", "top_p") if payload.get(k) is not None}
    if target == "genai":
        result = {"contents": turns}
        if system:
            result["systemInstruction"] = {"parts": [{"text": system}]}
        if "top_p" in params:
            params["topP"] = params.pop("top_p")
        if limit:
            params["maxOutputTokens"] = limit
        if stop:
            params["stopSequences"] = stop
        if params:
            result["generationConfig"] = params
        return result
    result = {"model": model, **params}
    if target == "responses":
        if stop:
            raise ValueError("Responses 不支持停止词，请移除 stop 参数。")
        result["input"] = turns
        if system:
            result["instructions"] = system
        if limit:
            result["max_output_tokens"] = limit
        if payload.get("store") is not None:
            result["store"] = payload["store"]
    else:
        result["messages"] = turns
        if target == "anthropic":
            result["max_tokens"] = limit or 4096
            if system:
                result["system"] = system
        else:
            if system:
                turns.insert(0, {"role": "system", "content": system})
            if limit:
                result["max_completion_tokens"] = limit
        if stop:
            result["stop_sequences" if target == "anthropic" else "stop"] = stop
    return result


def _extract(data, target):
    if data.get("error") or data.get("status") in ("failed", "cancelled"):
        raise ValueError("上游返回错误，请检查服务商设置和模型权限。")
    if target == "chat":
        choice = _items(data.get("choices"))[0]
        content = choice["message"]["content"]
        if isinstance(content, str):
            return content, choice.get("finish_reason")
        blocks, kind, reason = content, "text", choice.get("finish_reason")
    elif target == "responses":
        blocks = [part for msg in _items(data.get("output", [])) if msg.get("type") == "message"
                  for part in _items(msg.get("content"))]
        reason = (data.get("incomplete_details") or {}).get("reason")
        if not blocks:
            return data.get("output_text"), reason
        kind = "output_text"
    elif target == "anthropic":
        blocks, kind, reason = data.get("content"), "text", data.get("stop_reason")
    elif target == "genai":
        candidate = _items(data.get("candidates"))[0]
        blocks = candidate["content"]["parts"]
        kind, reason = None, candidate.get("finishReason")
    else:
        raise ValueError("无法解析该上游协议。")
    text = "".join(b["text"] for b in _items(blocks)
                   if b.get("type") == kind and not b.get("thought") and "text" in b)
    return text, reason


def reply_text(data: dict, target: str):
    try:
        text, reason = _extract(data, target)
    except (KeyError, IndexError, TypeError, AttributeError):
        raise ValueError("上游响应格式有误或没有返回文字，请检查上游协议。") from None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("上游没有返回可用文字，请检查模型输出或内容限制。")
    return text, reason


def _require_complete(data, target, reason):
    allowed = {"chat": ("stop",), "responses": (), "anthropic": ("end_turn", "stop_sequence"),
               "genai": ("STOP",)}
    if reason and reason not in allowed[target]:
        raise ValueError("模型未完整作答，请检查输出上限或模型限制。")
    if target == "responses" and (data.get("status", "completed") != "completed" or any(
        item.get("type") == "message" and item.get("status", "completed") != "completed"
        for item in data.get("output", [])
    )):
        raise ValueError("模型尚未生成完整答案。")


def complete_text(data, target):
    """题库和连接测试需要完整回复。报告仍可通过 reply_text 展示可见片段。"""
    text, reason = reply_text(data, target)
    _require_complete(data, target, reason)
    return text


def convert_response(data: dict, source: str, target: str, model: str) -> dict:
    text, reason = reply_text(data, target)
    truncated = reason in ("length", "max_tokens", "MAX_TOKENS", "max_output_tokens")
    filtered = reason in ("content_filter", "SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT")
    # 可以准确映射的截断和过滤原因随正文传回，其他未完成状态不能改写成正常结束。
    if not truncated and not filtered:
        _require_complete(data, target, reason)
    token, now = uuid.uuid4().hex, int(time.time())
    if source == "chat":
        result = {"id": "chatcmpl-" + token, "object": "chat.completion", "created": now,
                  "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                  "finish_reason": "length" if truncated else "content_filter" if filtered else "stop"}]}
        input_key, output_key = "prompt_tokens", "completion_tokens"
    elif source == "responses":
        status = "incomplete" if truncated or filtered else "completed"
        message = {"type": "message", "id": "msg_" + token, "role": "assistant", "status": status,
                   "content": [{"type": "output_text", "text": text, "annotations": []}]}
        result = {"id": "resp_" + token, "object": "response", "created_at": now,
                  "model": model, "output": [message], "status": status, "output_text": text}
        if truncated or filtered:
            result["incomplete_details"] = {"reason": "max_output_tokens" if truncated else "content_filter"}
        input_key, output_key = "input_tokens", "output_tokens"
    else:
        raise ValueError("无法生成该客户端协议的回复。")
    counts = reply_tokens(data, target)
    usage = {input_key: counts.input, output_key: counts.output, "total_tokens": counts.total}
    known = {key: value for key, value in usage.items() if value is not None}
    if known:
        result["usage"] = known
    return result
