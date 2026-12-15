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
from .questions import content_turn_index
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
    def needs_review(self):
        return not self.error and bool(self.warnings or self.skipped > 0)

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


def _request(payload, provider, clean):
    protocol = provider.protocol
    field, key = CONTENT_FIELDS[protocol]
    question_index = content_turn_index(protocol, provider.ocs_bodies.get(protocol, {}))
    turns, pictures, question = [], [], ""
    for index, turn in enumerate(payload[field]):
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
        if (turn.get("role") == "user" and (question_index is None or index == question_index)
                and parts and isinstance(parts[0], dict)):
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
            question, images, body = _request(self.payload, provider, clean)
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
HTML_BASE_STYLE = """
:root{--ink:#182d49;--muted:#536883;--blue:#1d56b5;--line:#dbe5f2;--soft:#f4f8ff;
  --green:#096445;--red:#a32c36;--amber:#884b06}
*{box-sizing:border-box}
body{margin:auto;max-width:1080px;padding:32px 24px 48px;background:#eff5fd;color:var(--ink);
  font:16px/1.7 "Segoe UI","Microsoft YaHei",sans-serif;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
h1,h2,p,dl,dd,figure,pre{margin:0}
header,.headline{display:flex;align-items:center;justify-content:space-between;gap:8px 16px;flex-wrap:wrap}
header{font-size:14px;color:var(--muted);border-bottom:1px solid var(--line);padding-bottom:12px}
header strong{font-size:17px;color:var(--blue)}
.headline{margin:20px 0 16px}
h1{font-size:clamp(23px,4vw,30px);line-height:1.3}
.card{background:white;border:1px solid var(--line);border-radius:16px}
.hint,small{font-size:14px;color:var(--muted)}
.status{display:inline-block;font-weight:600;font-size:14px;line-height:1.5;padding:4px 12px;border-radius:16px;
  color:var(--green);background:#e0f5eb}
.status.failed{color:var(--red);background:#ffe7e9}
.status.review{color:var(--amber);background:#fff0ce}
:focus-visible{outline:3px solid var(--blue);outline-offset:3px}
@media screen and (max-width:720px){body{padding:16px 12px 28px}.headline{margin:16px 0 12px}}
@media print{
  body{max-width:none;padding:0;background:white;font-size:10pt}
  .headline{margin:10pt 0}h1{font-size:18pt}
  .card{border-radius:0}.status{border:1px solid currentColor;font-size:9pt;padding:1pt 6pt}
  header,small,.hint{font-size:9pt}
}
"""

_STYLE = HTML_BASE_STYLE + """
main,.answers{display:grid;grid-template-columns:minmax(0,1fr);gap:16px}
.card{padding:20px 22px;min-width:0}
dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px 22px}
dt,figcaption{font-size:14px;color:var(--muted)}
dd{font-weight:600}
.wide{grid-column:span 2}
.wide:last-child{grid-column:1/-1;display:flex;align-items:baseline;gap:4px 14px;flex-wrap:wrap;
  border-top:1px solid var(--line);padding-top:12px}
.copy,aside{white-space:pre-wrap}
aside.card{padding:12px 18px;border-left:4px solid currentColor;color:var(--red)}
aside.review{color:var(--amber)}
h2{font-size:17px;line-height:1.5;margin-bottom:10px}
.question,.result{font-size:17px}
.answers{grid-template-columns:repeat(2,minmax(0,1fr))}
.result{color:var(--blue);font-weight:600}
.gallery{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(230px,100%),1fr));gap:12px}
figure{padding:12px;min-width:0;border:1px solid var(--line);border-radius:10px;break-inside:avoid}
figure:only-child,.stem{grid-column:1/-1}
figcaption{font-weight:600;color:var(--blue)}
img{display:block;max-width:100%;height:auto;margin:12px auto 0}
details{margin-top:14px;border:1px solid var(--line);border-radius:10px}
summary{padding:12px 16px;font-weight:600;cursor:pointer;color:var(--blue)}
pre{white-space:pre-wrap;overflow-wrap:anywhere;padding:16px;border-top:1px solid var(--line);
  border-radius:0 0 10px 10px;background:var(--soft);tab-size:2;
  font:14px/1.65 Consolas,"Microsoft YaHei",monospace}
small{display:block;margin-top:14px}
@media screen and (max-width:720px){
  main,.answers{gap:12px}.answers,.gallery{grid-template-columns:minmax(0,1fr)}
  dl{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
  .card,aside.card{padding:14px}summary,pre{padding:10px}
}
@media print{
  main,.answers,.gallery{display:block}
  .card,aside.card,figure{padding:9pt;margin-bottom:8pt}
  dl{break-inside:avoid;gap:6pt 10pt}
  h2,summary,figcaption{break-after:avoid}
  h2,.question,.result{font-size:11pt}dt,pre,figcaption{font-size:9pt}
  img{max-height:190mm;object-fit:contain}summary,pre{padding:6pt}
}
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


def html_status(report, *, compact=False):
    """单题页和目录共用状态。旧日志没有警告字段，仍可按跳过的图片数提醒。"""
    upstream = report.upstream_status
    if report.error or not 200 <= report.status < 300 or (upstream is not None and not 200 <= upstream < 300):
        return '<span class="status failed">请求失败</span>'
    if getattr(report, "warnings", "") or report.skipped > 0:
        label = "需核对" if compact else "请求成功 · 需核对"
        return f'<span class="status review">{label}</span>'
    return '<span class="status">请求成功</span>'


def _section(title, value, style=""):
    classes = f"copy {style}" if style else "copy"
    return f'<section class="card"><h2>{title}</h2><div class="{classes}">{_text(value)}</div></section>'


def render_html(report) -> str:
    """仅在调用时生成页面，直接使用快照中已脱敏的 JSON，不写入文件。"""
    upstream = report.upstream_status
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
    error = f'<aside class="card"><strong>失败提示</strong>\n{_text(report.error)}</aside>' if report.error else ""
    retries = getattr(report, "retries", "")
    warnings = getattr(report, "warnings", "")
    diagnostics = getattr(report, "diagnostics", "")
    if warnings:
        error += f'<aside class="card review"><strong>需要核对</strong>\n{_text(warnings)}</aside>'
    breakdown = _section("耗时与费用", diagnostics) if diagnostics else ""
    history = _section("重试记录", retries) if retries else ""
    figures = "".join(_figure(picture) for picture in report.images)
    gallery = (f'<section class="card"><h2>附图 · 按发送顺序</h2><div class="gallery">{figures}</div></section>'
               if figures else "")
    digest = f'<small>请求体 SHA-256　<code>{_text(report.digest)}</code></small>' if report.digest else ""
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
<div class="headline"><h1>图文请求实测报告</h1>{html_status(report)}</div>
<main>
<dl class="card">{metadata}</dl>
{error}
{_section("发给模型的题目", report.question, "question")}
{gallery}
<div class="answers">
{_section("模型原文", report.answer)}
{_section("返回 OCS 的答案", report.ocs_answer, "result" if report.ocs_answer else "")}
</div>
{breakdown}
{history}
<section class="card">
<h2>请求与响应</h2>
<p class="hint">JSON 已脱敏，图片数据已缩写。报告保留题目、实际发送的图片与答案，分享前请检查内容。</p>
<details open><summary>实际请求 JSON</summary><pre>{_text(report.request_json)}</pre></details>
<details open><summary>返回 OCS 的响应 JSON</summary><pre>{_text(report.response_json)}</pre></details>
{digest}
</section>
</main>
</body>
</html>"""
