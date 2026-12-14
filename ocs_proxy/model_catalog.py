"""手动读取当前服务商的首批模型，不发送对话或跟随重定向。"""
import http.client
import json
import re
from urllib.parse import urlsplit

from .proxy import ProxyError, network_tip, status_tip
from .settings import PATHS, Provider


MAX_BYTES = 4 * 1024 * 1024


def _models_path(path, p):
    # 只替换已知端点，避免猜测自定义网关的路径或回退到官方站点。
    suffix = (r"/models/[^/]+:(?:streamGenerateContent|generateContent)" if p.protocol == "genai"
              else "/" + PATHS[p.protocol])
    endpoint = re.compile(suffix + r"/?$")
    match = endpoint.search(path)
    if not match or "{model}" in endpoint.sub("", urlsplit(p.url).path):
        raise ValueError("无法从完整接口地址确定模型列表地址，请手动填写模型名。")
    return path[:match.start()] + "/models"


def _names(data, p):
    if isinstance(data, dict):
        data = data.get("data", data)
    by_name = isinstance(data, dict) and "models" in data
    if by_name:
        data = data["models"]
    names = {}
    first, second = ("name", "id") if by_name else ("id", "name")
    for entry in data if isinstance(data, list) else ():
        name = entry
        if isinstance(entry, dict):
            name = entry.get(first) or entry.get(second)
        if not isinstance(name, str):
            continue
        name = name.strip()
        if by_name or p.protocol == "genai":
            name = name.removeprefix("models/")
        if not name or not name.isprintable() or len(name) > 512 or name in (".", ".."):
            continue
        if p.key and (name == p.key or len(p.key) >= 8 and p.key in name):
            continue
        names[name] = None
    if not names:
        raise ValueError("服务商未返回可用的模型列表，请手动填写模型名。")
    return list(names)


def list_models(p: Provider, timeout: int) -> list[str]:
    p.validate()
    url, headers = p.request_info(p.model or "model")
    parts = urlsplit(url)
    path = _models_path(parts.path, p)
    if parts.query:
        path += "?" + parts.query
    connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = connection(parts.hostname, parts.port, timeout=min(timeout, 15))
    try:
        conn.request("GET", path, headers=headers)
        with conn.getresponse() as response:
            if 300 <= response.status < 400:
                raise ProxyError(response.status, "模型列表发生重定向，请检查接口地址或手动填写模型名。")
            if not 200 <= response.status < 300:
                raise ProxyError(response.status, status_tip(response.status) + "，也可手动填写模型名。")
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ProxyError(502, "模型列表过大，请手动填写模型名。")
            data = json.loads(raw)
    except (OSError, http.client.HTTPException) as exc:
        raise ProxyError(*network_tip(exc)) from None
    except (ValueError, RecursionError):
        raise ValueError("无法读取模型列表，请检查服务商地址或手动填写模型名。") from None
    finally:
        conn.close()
    return _names(data, p)
