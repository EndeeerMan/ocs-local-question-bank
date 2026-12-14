"""仅对低分辨率的小幅题图做本地处理，每张仍发送一个完整的图片块。"""
from io import BytesIO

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
