"""从 OCS 原生请求中提取本题内容，丢弃模板中的旧提示词和历史消息。"""

import base64
import re

from image_clarity import MAX_INPUT_BYTES, improve_small_image
from images import MAX_IMAGES, MAX_TOTAL_BYTES


_FIELDS = {
    "chat": ("messages", "content"),
    "responses": ("input", "content"),
    "anthropic": ("messages", "content"),
    "genai": ("contents", "parts"),
}
_INVALID = "OCS 用户消息格式错误，仅支持文字和已内嵌的图片。"


def _last_user(data, source):
    field, content_key = _FIELDS[source]
    messages = data.get(field)
    if source == "responses" and isinstance(messages, str):
        return messages
    if source == "genai" and isinstance(messages, dict):
        messages = [messages]
    if isinstance(messages, list):
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                return message.get(content_key)
    raise ValueError("OCS 请求缺少用户消息。")


def _image_fields(part, source):
    detail = None
    if source in ("chat", "responses"):
        expected = "image_url" if source == "chat" else "input_image"
        image = part.get("image_url") if source == "chat" else part
        if part.get("type") != expected or not isinstance(image, dict):
            raise ValueError(_INVALID)
        url = image.get("url" if source == "chat" else "image_url")
        match = re.match(r"data:(image/[\w.+-]+);base64,", url, re.I) if isinstance(url, str) else None
        if not match:
            raise ValueError(_INVALID)
        mime, raw, detail = match[1], url[match.end():], image.get("detail")
    elif source == "anthropic":
        image = part.get("source")
        if part.get("type") != "image" or not isinstance(image, dict) or image.get("type") != "base64":
            raise ValueError(_INVALID)
        mime, raw = image.get("media_type"), image.get("data")
    else:
        image = part.get("inlineData", part.get("inline_data"))
        if not isinstance(image, dict):
            raise ValueError(_INVALID)
        mime, raw = image.get("mimeType", image.get("mime_type")), image.get("data")
    if (not isinstance(mime, str) or not re.fullmatch(r"image/[\w.+-]+", mime, re.I | re.ASCII)
            or not isinstance(raw, str) or not raw
            or (detail is not None and not isinstance(detail, str))):
        raise ValueError(_INVALID)
    return mime.lower(), raw, detail


def _image_part(target, mime, raw, detail):
    if target == "genai":
        return {"inlineData": {"mimeType": mime, "data": raw}}
    if target == "anthropic":
        return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": raw}}
    url = f"data:{mime};base64,{raw}"
    options = {"detail": detail} if detail else {}
    if target == "responses":
        return {"type": "input_image", "image_url": url, **options}
    return {"type": "image_url", "image_url": {"url": url, **options}}


def text_part(text, protocol):
    if protocol == "genai":
        return {"text": text}
    return {"type": "input_text" if protocol == "responses" else "text", "text": text}


def user_content(data: dict, source: str, target: str) -> list[dict]:
    """返回目标协议的图文块数组。仅处理已由 prepare_images 下载过的 OCS 请求。"""
    if not isinstance(data, dict) or source not in tuple(_FIELDS) or target not in tuple(_FIELDS):
        raise ValueError("OCS 请求或协议格式错误。")
    content = _last_user(data, source)
    text_type = "input_text" if source == "responses" else "text"
    if isinstance(content, str):
        content = [{"type": text_type, "text": content}]
    if not isinstance(content, list):
        raise ValueError(_INVALID)
    result, candidates = [], []
    budget = MAX_TOTAL_BYTES
    for part in content:
        if not isinstance(part, dict):
            raise ValueError(_INVALID)
        is_text = "text" in part if source == "genai" else part.get("type") == text_type
        if not is_text:
            mime, encoded, detail = _image_fields(part, source)
            try:
                raw = base64.b64decode(encoded, validate=True)
            except ValueError:
                raise ValueError(_INVALID) from None
            budget -= len(raw)
            if len(candidates) < MAX_IMAGES and len(raw) <= MAX_INPUT_BYTES:
                candidates.append((len(result), raw, detail))
            result.append(_image_part(target, mime, encoded, detail))
            continue
        text = part.get("text")
        if not isinstance(text, str):
            raise ValueError(_INVALID)
        if text.strip():
            result.append(text_part(text, target))
    if not result:
        raise ValueError("OCS 用户消息为空，请检查题目文字和图片地址。")
    # 优先为所有原图预留空间，放大后超出预算则保留该图原始字节。
    for index, raw, detail in candidates:
        if budget <= 0:
            break
        improved = improve_small_image(raw)
        if improved and len(improved) - len(raw) <= budget:
            encoded = base64.b64encode(improved).decode("ascii")
            result[index] = _image_part(target, "image/png", encoded, detail)
            budget -= len(improved) - len(raw)
    return result
