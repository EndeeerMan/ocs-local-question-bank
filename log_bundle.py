"""从一致的本机日志快照导出离线报告，不读取服务商配置或原始请求。"""
from datetime import datetime
from html import escape
from itertools import count
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED

from app_info import APP_NAME
from log_archive import Archive
from report_html import render_html


_HEADER = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{app_name} · 日志目录</title>
<style>
*{box-sizing:border-box}
body{font:16px/1.65 "Segoe UI","Microsoft YaHei",sans-serif;color:#172538;background:#f3f6fc;
     margin:auto;max-width:1100px;padding:30px 22px;overflow-wrap:anywhere}
h1{font-size:26px;margin:0 0 12px}
p,time,small{color:#627086}
p{font-size:14px;margin:8px 0}
a{color:#245bc5;text-underline-offset:3px}
main{background:white;border:1px solid #e2e8f0;border-radius:24px;margin-top:24px;overflow:hidden}
article{display:grid;grid-template-columns:168px minmax(0,1fr) 24%;gap:18px;padding:14px 20px}
article+article{border-top:1px solid #e2e8f0}
article:hover,article:focus-within{background:#edf2fc}
time{display:block;font-size:14px}
strong{font-weight:600}
.failed{color:#a23434}
@media(max-width:720px){article{grid-template-columns:1fr;gap:5px}time{display:inline;margin-left:12px}}
</style>
</head>
<body>
<h1>{app_name} · 日志目录</h1>
"""


def _pages(read, total):
    """offset 从最新一条起算。先读取最早的一页，最后一页可能少于 100 条。"""
    while total:
        size = min(total, 100)
        total -= size
        _, page = read(offset=total, limit=size)
        if len(page) != size:
            raise ValueError("日志快照不完整，未生成压缩包。")
        yield page


def _brief(text, length):
    value = " ".join(text[:length + 1].split())
    return escape(value[:length] + ("…" if len(text) > length else ""))


def _write_bundle(snapshot, index, bundle):
    reports, _ = snapshot.list_reports(limit=1)
    messages, _ = snapshot.list_messages(limit=1)
    with bundle.open("runtime.log", "w", force_zip64=True) as log:
        for page in _pages(snapshot.list_messages, messages):
            # 运行记录在同一页内已经是正序。
            for line in page:
                log.write((line + "\n").encode("utf-8"))

    with index.open("x", encoding="utf-8", newline="\n") as html:
        html.write(_HEADER.replace("{app_name}", escape(APP_NAME)))
        html.write(f'<strong>{reports:,} 份题目报告</strong>　<a href="runtime.log">查看 {messages:,} 条运行记录</a>\n')
        html.write("<p>报告按保存时间从早到晚排列。完整解压后，点击题目查看实际发送的图片、模型原文和返回给 OCS 的答案。</p>\n"
                   f"<p>也可以在 {escape(APP_NAME)} 中打开解压后的日志目录，读取其中的 ocs-history.sqlite3。"
                   "压缩包含有题目、图片和作答记录，分享前请检查内容。</p>\n")
        html.write("<main>\n" if reports else "<p>未保存题目报告。</p>\n")
        number = 0
        for page in _pages(snapshot.list_reports, reports):
            for row_id, summary in reversed(page):
                number += 1
                path = f"reports/{number:06d}.html"
                report = snapshot.get(row_id)
                if report is None:
                    raise ValueError("日志快照缺少题目详情，未生成压缩包。")
                bundle.writestr(path, render_html(report))
                del report  # 下一次读取原图前释放本题。
                title = _brief(summary.question, 160) or "查看题目"
                result = (f'<span class="failed">失败 · {_brief(summary.error, 60)}</span>'
                          if summary.error else f'<span>{_brief(summary.ocs_answer, 60) or "未记录答案"}</span>')
                html.write(f'<article><div><small>第 {number} 题</small><time>{escape(summary.started)}</time></div>'
                           f'<a href="{path}">{title}</a>{result}</article>\n')
        if reports:
            html.write("</main>\n")
        html.write("</body></html>\n")
    bundle.write(index, "index.html")


def _publish(path, directory):
    # 使用同一文件系统的独占操作，避免两个并行导出互相覆盖。
    stem = datetime.now().strftime("OCS-日志-%Y%m%d-%H%M%S")
    for n in count(1):
        target = directory / (f"{stem}.zip" if n == 1 else f"{stem}-{n}.zip")
        try:
            if os.name == "nt":
                path.rename(target)  # Windows 的 rename 拒绝覆盖已有目标。
            else:
                os.link(path, target)
            return target
        except FileExistsError:
            continue


def export_bundle(archive, directory) -> Path:
    """只打包指定快照、静态页面和运行日志。失败时不留下半成品。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ocs-export-", dir=directory) as work:
        folder = Path(work)
        db = folder / "ocs-history.sqlite3"
        archive.backup_to(db)
        path = folder / "bundle.zip"
        with ZipFile(path, "x", compression=ZIP_DEFLATED, compresslevel=3) as bundle:
            bundle.write(db, db.name)
            _write_bundle(Archive(folder), folder / "index.html", bundle)
        return _publish(path, directory)
