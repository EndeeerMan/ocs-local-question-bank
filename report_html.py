"""将单次 OCS 请求快照导出为无需联网或脚本的 HTML。"""
from base64 import b64encode
from html import escape

from app_info import APP_NAME


_PROTOCOLS = {
    "chat": "OpenAI Chat Completions",
    "responses": "OpenAI Responses",
    "anthropic": "Anthropic Messages",
    "genai": "Google GenAI",
}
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
        ("OCS 入口协议", _PROTOCOLS.get(report.source, report.source), True),
        ("上游协议", _PROTOCOLS.get(report.protocol, report.protocol), True),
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
{history}
<h2>请求与响应</h2>
<p class="hint">JSON 已脱敏，图片数据已缩写。报告保留题目、实际发送的图片与答案，分享前请检查内容。</p>
<details open><summary>实际请求 JSON</summary><pre>{_text(report.request_json)}</pre></details>
<details open><summary>返回 OCS 的响应 JSON</summary><pre>{_text(report.response_json)}</pre></details>
{digest}
</main>
</body>
</html>"""
