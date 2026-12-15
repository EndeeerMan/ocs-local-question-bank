"""OCS 原生图文块的读取、格式转换和小图增强。"""
import base64
import re
from io import BytesIO

from . import CONTENT_FIELDS
from .images import MAX_IMAGES, MAX_TOTAL_BYTES


try:
    from PIL import Image, ImageChops, ImageFilter, ImageOps
except ImportError:
    Image = None

MAX_INPUT_BYTES = 1024 * 1024


def _text_pixels(rgb):
    """黑白文字截图的彩边可能包含亚像素信息，直接缩放会把紧邻的细笔画糊在一起。"""
    r, g, b = rgb.split()
    # 保留图表、批注中有意义的颜色，包括只占几个像素的彩色标记。
    if any(ImageChops.difference(x, y).getextrema()[1] > 200 for x, y in ((r, g), (g, b), (r, b))):
        return rgb
    data = rgb.tobytes()
    edges = matches = 0
    step = max(1, rgb.width * rgb.height // 8192)
    for i in range(3, len(data) - 3, 3 * step):
        if i // 3 % rgb.width in (0, rgb.width - 1):
            continue
        diff = data[i] - data[i + 2]
        if abs(diff) > 40:
            edges += 1
            # 只有红蓝差与左右相邻像素的亮度变化高度一致时才按 RGB 顺序展开。
            if diff * (data[i - 2] - data[i + 4]) > 1600:
                matches += 1
    if edges >= 20 and matches >= 0.8 * edges:
        return Image.frombytes("L", (rgb.width * 3, rgb.height), data)
    return rgb


def improve_small_image(raw):
    """返回等比例放大的 PNG，或返回 None 以继续使用未经修改的原始字节。"""
    if Image is None or len(raw) > MAX_INPUT_BYTES:
        return None
    try:
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG", "GIF", "WEBP")) as source:
            short, long = sorted(source.size)
            if not (8 <= short <= 200 and 16 <= long <= 960 and short * long <= 96_000):
                return None
            if getattr(source, "is_animated", False):
                return None
            rgba = ImageOps.exif_transpose(source).convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            hist = rgb.convert("L").histogram()
            # 仅处理浅底深字的小图，跳过纯色占位、常规照片和大图。
            if sum(hist[240:]) < 0.55 * short * long or sum(hist[:220]) < 5:
                return None
            if sum(hist[:2]) + sum(hist[254:]) == short * long and short > 96:
                return None  # 较大的纯黑白线图不再锐化
            scale = 3 if short <= 96 and long <= 640 else 2
            pixels = _text_pixels(rgb)
            large = pixels.resize((rgb.width * scale, rgb.height * scale), Image.Resampling.BICUBIC)
            sharp = large.filter(ImageFilter.UnsharpMask(radius=scale * 0.4, percent=125, threshold=4))
            output = BytesIO()
            sharp.save(output, "PNG")
            return output.getvalue()
    except Exception:
        # 解码失败、格式缺失或异常图片都不应影响本题的其他内容。
        return None


_INVALID = "OCS 用户消息格式错误，仅支持文字和已内嵌的图片。"


def _last_user(data, source):
    field, content_key = CONTENT_FIELDS[source]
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


def _is_text_part(part, protocol):
    if protocol == "genai":
        return "text" in part
    return part.get("type") == ("input_text" if protocol == "responses" else "text")


def user_content(data: dict, source: str, target: str) -> list[dict]:
    """返回目标协议的图文块数组。仅处理已由 prepare_images 下载过的 OCS 请求。"""
    if not isinstance(data, dict) or source not in CONTENT_FIELDS or target not in CONTENT_FIELDS:
        raise ValueError("OCS 请求或协议格式错误。")
    content = _last_user(data, source)
    if isinstance(content, str):
        content = [text_part(content, source)]
    if not isinstance(content, list):
        raise ValueError(_INVALID)
    result, candidates = [], []
    budget = MAX_TOTAL_BYTES
    for part in content:
        if not isinstance(part, dict):
            raise ValueError(_INVALID)
        if not _is_text_part(part, source):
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
