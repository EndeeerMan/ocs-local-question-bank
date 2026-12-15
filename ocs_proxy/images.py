"""Convert remote image blocks in place. Never send provider credentials to image hosts."""
import base64
import http.client
import ipaddress
import socket
import time
from urllib.parse import quote, urljoin, urlsplit

from . import CONTENT_FIELDS


MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 24 * 1024 * 1024
MAX_IMAGES = 12
MAX_REDIRECTS = 3


def get_image_mime(data: bytes) -> str | None:
    if len(data) < 16:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _public(address):
    ip = ipaddress.ip_address(address)
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    if ip.version == 6:
        return not (ip.is_site_local or ip.ipv4_mapped or ip.sixtofour or ip.teredo)
    return True


def _connect_public(address, timeout, source_address=None):
    """Connect directly to a checked sockaddr. HTTP Host and TLS SNI keep the original name."""
    until = time.monotonic() + timeout
    addresses = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    timed_out = False
    for family, kind, proto, _, sockaddr in addresses:
        if not _public(sockaddr[0]):
            continue
        remaining = _remaining(until)
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(remaining)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            timed_out |= isinstance(exc, TimeoutError)
    if timed_out:
        raise TimeoutError("下载图片超时")
    raise OSError("图片地址不能连接或不在公网")


def _remaining(until):
    left = until - time.monotonic()
    if left <= 0:
        raise TimeoutError("下载图片超时")
    return min(left, 5.0)


def _read_image(response, until):
    if response.length is not None and response.length > MAX_IMAGE_BYTES:
        raise ValueError("图片过大")
    data = bytearray()
    while len(data) <= MAX_IMAGE_BYTES:
        _remaining(until)
        chunk = response.read1(65536)
        if not chunk:
            if response.length:
                raise ValueError("图片不完整")
            mime = get_image_mime(data)
            if mime:
                return mime, bytes(data)
            raise ValueError("不支持的图片格式")
        data.extend(chunk)
    raise ValueError("图片过大")


def download_image(url: str, referer: str, *, deadline: float | None = None) -> tuple[str, bytes]:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if referer:
        headers["Referer"] = referer
    until = time.monotonic() + 8
    if deadline is not None:
        until = min(until, deadline)
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or "%" in parts.hostname or parts.port == 0):
            raise ValueError("无效的图片地址")
        host = parts.hostname.encode("idna").decode("ascii")
        cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = cls(host, parts.port or cls.default_port, timeout=_remaining(until))
        # http.client normally resolves the hostname while connecting. Pin every hop instead.
        conn._create_connection = _connect_public
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parts.query:
            path += "?" + quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
        try:
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                if response.status == 200:
                    return _read_image(response, until)
                location = response.getheader("Location")
                if response.status not in (301, 302, 303, 307, 308) or not location:
                    raise ValueError(f"下载图片失败，HTTP {response.status}")
                url = urljoin(url, location)
        finally:
            conn.close()
    raise ValueError("图片重定向次数过多")


def _content_lists(payload, protocol):
    field, key = CONTENT_FIELDS[protocol]
    messages = payload.get(field)
    if isinstance(messages, dict) and protocol == "genai":
        messages = [messages]
    if not isinstance(messages, list):
        return
    for message in messages:
        content = message.get(key) if isinstance(message, dict) else None
        if isinstance(content, list):
            yield content
            if protocol == "anthropic":
                for part in content:
                    if (isinstance(part, dict) and part.get("type") == "tool_result"
                            and isinstance(part.get("content"), list)):
                        yield part["content"]


def _image_url(part, protocol):
    """None means pass through. An empty string marks an invalid image block."""
    if not isinstance(part, dict):
        return None
    kind = part.get("type")
    if protocol == "chat" and kind == "image_url":
        image = part.get("image_url")
        url = image.get("url") if isinstance(image, dict) else None
    elif protocol == "responses" and kind == "input_image":
        url = part.get("image_url")
        if url is None:
            return None  # file_id
    elif protocol == "anthropic" and kind == "image":
        source = part.get("source")
        if not isinstance(source, dict) or source.get("type") != "url":
            return None
        url = source.get("url")
    elif protocol == "genai":
        file = part.get("fileData", part.get("file_data"))
        if not isinstance(file, dict):
            return None
        mime = file.get("mimeType", file.get("mime_type"))
        url = file.get("fileUri", file.get("file_uri"))
        if mime and not str(mime).lower().startswith("image/"):
            return None
        if not isinstance(url, str) or not url.lower().startswith(("http:", "https:")):
            return None  # Cloud Storage or another native file reference
        parsed = urlsplit(url)
        if parsed.hostname == "generativelanguage.googleapis.com" and "/files/" in parsed.path:
            return None
    else:
        return None
    if not isinstance(url, str):
        return ""
    return None if url.lower().startswith("data:") else url


def _embed(part, protocol, mime, raw):
    data = base64.b64encode(raw).decode("ascii")
    if protocol == "chat":
        part["image_url"]["url"] = f"data:{mime};base64,{data}"
    elif protocol == "responses":
        part["image_url"] = f"data:{mime};base64,{data}"
    elif protocol == "anthropic":
        part["source"] = {"type": "base64", "media_type": mime, "data": data}
    elif "fileData" in part:
        del part["fileData"]
        part["inlineData"] = {"mimeType": mime, "data": data}
    else:
        del part["file_data"]
        part["inline_data"] = {"mime_type": mime, "data": data}


def prepare_images(payload: dict, protocol: str, referer: str, *, fetch=download_image) -> tuple[int, int]:
    """Return (converted, skipped), keeping text, embedded images and file references intact."""
    converted = skipped = attempted = total = 0
    until = time.monotonic() + 20
    for content in _content_lists(payload, protocol):
        kept = []
        for part in content:
            try:
                url = _image_url(part, protocol)
                if url is not None:
                    if (not url.lower().startswith(("http://", "https://"))
                            or attempted >= MAX_IMAGES or total >= MAX_TOTAL_BYTES
                            or time.monotonic() >= until):
                        skipped += 1
                        continue
                    attempted += 1
                    mime, raw = fetch(url, referer)
                    if len(raw) > MAX_IMAGE_BYTES or total + len(raw) > MAX_TOTAL_BYTES:
                        skipped += 1
                        continue
                    total += len(raw)
                    _embed(part, protocol, mime, raw)
                    converted += 1
            except Exception:
                # One bad or unreachable image must not discard other images or question text.
                skipped += 1
                continue
            kept.append(part)
        content[:] = kept
    return converted, skipped
