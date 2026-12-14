"""每次 OCS 调用独立生成的只读报告。历史记录不持有服务商配置或原始响应。"""
import base64
from collections import OrderedDict
from dataclasses import dataclass, fields
import json
import re
import sys
from threading import Lock
from urllib.parse import parse_qsl, urlsplit

from bridge import reply_text


@dataclass(frozen=True, slots=True, repr=False)
class Picture:
    label: str
    mime: str
    data: bytes


@dataclass(frozen=True, slots=True, repr=False)
class QuestionReport:
    started: str
    provider: str
    model: str
    protocol: str
    source: str
    status: int
    upstream_status: int | None
    elapsed: float
    question: str
    request_json: str
    answer: str
    ocs_answer: str
    response_json: str
    images: tuple[Picture, ...]
    error: str
    usage: str
    skipped: int
    digest: str
    retries: str = ""

    @property
    def size(self):
        return (sum(sys.getsizeof(getattr(self, f.name)) for f in fields(self)) +
                sum(sys.getsizeof(i.data) + sys.getsizeof(i.label) + 160 for i in self.images))


class ReportStore:
    """按完成顺序编号。限制题数和内存，防止多图题占满内存。"""
    def __init__(self, limit=200, budget=128 * 1024 * 1024):
        self.limit, self.budget = limit, budget
        self._rows = OrderedDict()
        self._revision = self._serial = self._used = 0
        self._lock = Lock()

    def add(self, report):
        with self._lock:
            self._serial += 1
            self._rows[self._serial] = report
            self._used += report.size
            while len(self._rows) > 1 and (len(self._rows) > self.limit or self._used > self.budget):
                self._used -= self._rows.popitem(last=False)[1].size
            self._revision += 1
            return self._serial

    def get(self, number):
        with self._lock:
            return self._rows.get(number)

    def snapshot(self, revision=None):
        with self._lock:
            if self._revision != revision:
                return self._revision, tuple(reversed(self._rows.items()))

    def clear(self):
        with self._lock:
            self._rows.clear()
            self._used = 0
            self._revision += 1


_PRIVATE = re.compile(r"authorization|api[_-]?key|secret|password|cookie|headers|(?:^|[_-])key$|"
                      r"(?:^|access|refresh|auth|session|local|bearer|[_-])[_-]?token$", re.I)
_AUTH = re.compile(r"(?i)\b(?:bearer\s+|sk-)[a-z0-9_.+/=-]{5,}")
_URL_QUERY = re.compile(r"""(https?://[^\s?#"'<>]+)\?[^\s"'<>]*""", re.I)
_DATA = re.compile(r"^data:(image/(?:png|jpeg|gif|webp));base64,", re.I)


def _cleaner(config):
    p = config.current
    values = {p.key, config.token, *p.headers.values(), *(v for _, v in parse_qsl(urlsplit(p.url).query))}
    private = sorted((s for s in values if s), key=len, reverse=True)

    def clean(value):
        for secret in private:
            if len(secret) >= 4 or value == secret:
                value = value.replace(secret, "[已隐藏]")
        return _URL_QUERY.sub(r"\1?[已隐藏]", _AUTH.sub("[已隐藏]", value))

    return clean


def clean_message(config, message):
    """运行摘要也会随日志保存，去除认证信息和查询参数。"""
    if config.providers:
        return _cleaner(config)(message)
    return _URL_QUERY.sub(r"\1?[已隐藏]", _AUTH.sub("[已隐藏]", message))


def _redact(value, clean):
    if isinstance(value, dict):
        def item(key, val):
            if _PRIVATE.search(key):
                return "[已隐藏]"
            if key == "data" and any(field in value for field in ("media_type", "mime_type", "mimeType")):
                if not isinstance(val, str) or not val.startswith("〔附图 "):
                    return "[内嵌数据]"
            return _redact(val, clean)
        return {clean(k): item(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, clean) for v in value]
    if isinstance(value, str):
        if value.lower().startswith("data:") and not re.fullmatch(r"data:image/\w+;base64,〔附图 \d+，\d+ 字节〕", value):
            return "[内嵌数据]"
        return clean(value)
    return value


def _picture(part, label, index):
    """从已组装的原生图片块取出数据，返回新预览块，绝不修改发给服务商的对象。"""
    key = next((k for k in ("image_url", "source", "inlineData", "inline_data") if k in part), None)
    if not key:
        return None
    block = part[key]
    if key == "image_url":
        url = block.get("url") if isinstance(block, dict) else block
        match = _DATA.match(url) if isinstance(url, str) else None
        if not match:
            return None
        mime, encoded = match[1].lower(), url[match.end():]
    else:
        if not isinstance(block, dict):
            return None
        mime = block.get("mimeType") or block.get("media_type") or block.get("mime_type")
        encoded = block.get("data")
        if mime not in ("image/png", "image/jpeg", "image/gif", "image/webp") or not isinstance(encoded, str):
            return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    marker = f"〔附图 {index}，{len(raw)} 字节〕"
    if key == "image_url":
        value = f"data:{mime};base64,{marker}"
        if isinstance(block, dict):
            value = {**block, "url": value}
    else:
        value = {**block, "data": marker}
    return Picture(label or f"附图 {index}", mime, raw), {**part, key: value}


def _request(payload, protocol, clean):
    field = {"chat": "messages", "anthropic": "messages", "responses": "input", "genai": "contents"}[protocol]
    key = "parts" if protocol == "genai" else "content"
    turns, pictures, question = [], [], ""
    for turn in payload[field]:
        if not isinstance(turn, dict) or not isinstance(turn.get(key), list):
            turns.append(turn)
            continue
        parts, previous = [], ""
        for part in turn[key]:
            label = previous if len(previous) <= 150 and re.search(r"\[图片\d+\]$", previous) else ""
            image = _picture(part, clean(label), len(pictures) + 1) if isinstance(part, dict) else None
            if image:
                pic, part = image
                pictures.append(pic)
            parts.append(part)
            text = part.get("text") if isinstance(part, dict) else None
            previous = text.strip() if isinstance(text, str) else ""
        if turn.get("role") == "user" and parts and isinstance(parts[0], dict):
            question = clean(str(parts[0].get("text", "")))
        turns.append({**turn, key: parts})
    preview = _redact({**payload, field: turns}, clean)
    return question, tuple(pictures), json.dumps(preview, ensure_ascii=False, indent=2)


def _visible(reply, protocol, clean):
    if reply:
        try:
            return clean(reply_text(reply, protocol)[0])
        except ValueError:
            pass
    return ""


def _usage(reply):
    counts = reply.get("usage") or reply.get("usageMetadata")
    if not isinstance(counts, dict):
        return ""
    values = []
    for name, keys in (("输入", ("input_tokens", "prompt_tokens", "promptTokenCount")),
                       ("输出", ("output_tokens", "completion_tokens", "candidatesTokenCount")),
                       ("合计", ("total_tokens", "totalTokenCount"))):
        value = next((counts[k] for k in keys if type(counts.get(k)) is int), None)
        if value is not None:
            values.append(f"{name} {value:,}")
    return " · ".join(values) + " Token" if values else ""


@dataclass(repr=False)
class QuestionTrace:
    """随当前 HTTP 请求销毁。只把 finish 返回的脱敏报告交给历史记录。"""
    started: str
    context: dict
    payload: dict | None = None
    upstream_status: int | None = None
    raw_reply: dict | None = None
    result: dict | None = None
    digest: str = ""
    retries: str = ""

    def finish(self, config, source, status, elapsed, error, skipped):
        provider = config.current
        clean = _cleaner(config)
        question, images, body = "", (), ""
        if self.payload is not None:
            question, images, body = _request(self.payload, provider.protocol, clean)
        if not question and isinstance(self.context, dict):
            question = clean("\n".join(v for k in ("type", "title", "options")
                                       if isinstance(v := self.context.get(k), str)))
        result = json.dumps(_redact(self.result, clean), ensure_ascii=False, indent=2) if self.result else ""
        return QuestionReport(self.started, clean(provider.name), clean(provider.model), provider.protocol,
                              source, status, self.upstream_status, elapsed, question, body,
                              _visible(self.raw_reply, provider.protocol, clean), _visible(self.result, source, clean),
                              result, images, clean(error), _usage(self.raw_reply or {}), skipped, self.digest,
                              retries=clean(self.retries))
