"""生成脱敏的题目快照，支持内存浏览和离线 HTML 导出。"""
import base64
import json
import re
import sys
from base64 import b64encode
from collections import OrderedDict
from dataclasses import dataclass, fields
from html import escape
from threading import Lock
from urllib.parse import parse_qsl, urlsplit

from . import APP_NAME, CONTENT_FIELDS, PROTOCOLS
from .bridge import reply_text
from .tokens import reply_tokens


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
    diagnostics: str = ""
    warnings: str = ""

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

    def capacity(self):
        with self._lock:
            return len(self._rows), self._used, self.limit, self.budget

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
    field, key = CONTENT_FIELDS[protocol]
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


def _usage(reply, protocol):
    counts = reply_tokens(reply, protocol)
    fields = (("输入", counts.input), ("输出", counts.output), ("合计", counts.total))
    values = [f"{name} {value:,}" for name, value in fields if value is not None]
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
    diagnostics: str = ""
    warnings: str = ""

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
                              result, images, clean(error), _usage(self.raw_reply or {}, provider.protocol),
                              skipped, self.digest,
                              retries=clean(self.retries), diagnostics=clean(self.diagnostics),
                              warnings=clean(self.warnings))


_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_STYLE = """
*{box-sizing:border-box}
body{margin:auto;max-width:1024px;padding:32px 24px 48px;background:#f3f6fc;color:#172538;
  font:16px/1.7 "Segoe UI","Microsoft YaHei",sans-serif;overflow-wrap:anywhere}
header,.row,figcaption{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
header{color:#627086;font-size:14px;border-bottom:1px solid #e2e8f0;padding-bottom:12px}
header strong{color:#3268d5;font-size:18px}
h1,h2,p,dl,dd,figure,pre{margin:0}
h1{font-size:clamp(23px,4vw,29px);line-height:1.3}
.row{margin:23px 0 16px}
.status{font-size:14px;font-weight:600;border-radius:20px;padding:3px 13px;background:#d9f2e9;color:#00634f}
.failed{background:#ffe4df;color:#982d22}
h2,summary{font-size:18px;line-height:1.5;font-weight:600}
h2{margin:25px 0 10px}
dl,.paper,figure,details,aside{background:#fff;border:1px solid #e2e8f0;border-radius:20px}
dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px 22px;padding:18px 20px}
dt,small,figcaption,.hint{color:#627086;font-size:14px}
dd{font-weight:600;font-variant-numeric:tabular-nums}
.wide{grid-column:span 2}
.paper,aside{padding:16px 20px;white-space:pre-wrap}
.question{font-size:17px}
aside{margin-top:14px;color:#923526;border-color:#ebc1b7;background:#fff7f4}
.gallery{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(210px,100%),1fr));gap:12px}
figure{padding:14px;min-width:0;break-inside:avoid}
figure:first-child,.stem{grid-column:1/-1}
figcaption{font-weight:600;color:#245bc5}
img{display:block;max-width:100%;height:auto;margin:12px auto 0}
.result{border-color:#cceadf;color:#047857;font-size:18px;font-weight:600}
.hint{margin:10px 0}
details{margin:12px 0}
summary{padding:14px 20px;cursor:pointer;color:#245bc5}
pre{white-space:pre-wrap;overflow-wrap:anywhere;padding:16px 20px;border-top:1px solid #e1eaee;
  font:14px/1.65 Consolas,"Microsoft YaHei",monospace}
small{display:block;margin-top:15px}
@media(max-width:720px){body{padding:16px 12px}dl{grid-template-columns:repeat(2,minmax(0,1fr))}
  dl,.paper,summary,pre,aside{padding:12px 14px}.gallery{grid-template-columns:1fr}}
@media print{body{background:white;padding:0}h2,summary{break-after:avoid}}
"""


def _text(value):
    return escape(str(value)) if value != "" else "未记录"


def _figure(picture):
    label = _text(picture.label)
    mime = picture.mime.lower()
    if mime in _IMAGE_TYPES and picture.data:
        data = b64encode(picture.data).decode("ascii")
        content = f'<img src="data:{escape(mime)};base64,{data}" alt="{label}">'
    else:
        content = '<p class="hint">此图片无法预览。</p>'
    layout = ' class="stem"' if "题干" in picture.label else ""
    return f'<figure{layout}><figcaption>{label}</figcaption>{content}</figure>'


def render_html(report) -> str:
    """仅在调用时生成页面，直接使用快照中已脱敏的 JSON，不写入文件。"""
    upstream = report.upstream_status
    ok = (not report.error and 200 <= report.status < 300
          and (upstream is None or 200 <= upstream < 300))
    status = '<span class="status">请求成功</span>' if ok else '<span class="status failed">请求失败</span>'
    fields = [
        ("服务商", report.provider, True), ("模型", report.model, True),
        ("OCS 入口协议", PROTOCOLS.get(report.source, report.source), True),
        ("上游协议", PROTOCOLS.get(report.protocol, report.protocol), True),
        ("本地服务状态", f"HTTP {report.status}", False),
        ("上游状态", f"HTTP {upstream}" if upstream is not None else "未记录", False),
        ("总耗时", f"{report.elapsed:.3f} 秒", False),
        ("图片", f"{len(report.images)} 张，跳过 {report.skipped} 张", False),
    ]
    if report.usage:
        fields.append(("用量", report.usage, True))
    metadata = "".join(
        f'<div class="{"wide" if wide else "item"}"><dt>{label}</dt><dd>{_text(value)}</dd></div>'
        for label, value, wide in fields
    )
    error = f'<aside><strong>失败提示</strong>\n{_text(report.error)}</aside>' if report.error else ""
    retries = getattr(report, "retries", "")
    warnings = getattr(report, "warnings", "")
    diagnostics = getattr(report, "diagnostics", "")
    if warnings:
        error += f'<aside><strong>需要核对</strong>\n{_text(warnings)}</aside>'
    breakdown = f'<h2>耗时与费用</h2><div class="paper">{_text(diagnostics)}</div>' if diagnostics else ""
    history = f'<h2>重试记录</h2><div class="paper">{_text(retries)}</div>' if retries else ""
    figures = "".join(_figure(picture) for picture in report.images)
    gallery = f'<h2>附图 · 按发送顺序</h2><div class="gallery">{figures}</div>' if figures else ""
    digest = f'<small>请求体 SHA-256　{_text(report.digest)}</small>' if report.digest else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(APP_NAME)} · 图文请求实测报告 · {_text(report.started)}</title>
<style>{_STYLE}</style>
</head>
<body>
<header><strong>{escape(APP_NAME)}</strong><span>开始时间　{_text(report.started)}</span></header>
<main>
<div class="row"><h1>图文请求实测报告</h1>{status}</div>
<dl>{metadata}</dl>
{error}
<h2>发给模型的题目</h2>
<div class="paper question">{_text(report.question)}</div>
{gallery}
<h2>模型原文</h2>
<div class="paper">{_text(report.answer)}</div>
<h2>返回 OCS 的答案</h2>
<div class="paper result">{_text(report.ocs_answer)}</div>
{breakdown}
{history}
<h2>请求与响应</h2>
<p class="hint">JSON 已脱敏，图片数据已缩写。报告保留题目、实际发送的图片与答案，分享前请检查内容。</p>
<details open><summary>实际请求 JSON</summary><pre>{_text(report.request_json)}</pre></details>
<details open><summary>返回 OCS 的响应 JSON</summary><pre>{_text(report.response_json)}</pre></details>
{digest}
</main>
</body>
</html>"""
