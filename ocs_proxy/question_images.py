"""只处理 OCS 最后一条用户消息。下载可以并行，图片取舍严格按原始顺序。"""
import http.client
import re
import socket
import ssl
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass

from .content import _image_fields, _is_text_part, _last_user, text_part
from .images import MAX_IMAGES, MAX_IMAGE_BYTES, MAX_TOTAL_BYTES, _embed, _image_url, download_image
from .question_layout import _CHOICES, _IMAGE, _options
from .questions import question_fields


_PER_QUESTION = 3
_DOWNLOADS = threading.BoundedSemaphore(8)
_TIMEOUT = "图片下载超时"
_TOTAL_LIMIT = "超过网络图片总大小上限"
_MAX_DETAILS = 32


@dataclass(frozen=True)
class PreparedImages:
    converted: int
    skipped: int
    issues: tuple[str, ...]
    available: int


def _failure(exc):
    # 只使用已知的固定提示或 HTTP 状态码。异常文本可能包含签名链接或用户数据。
    if isinstance(exc, TimeoutError):
        return _TIMEOUT
    if isinstance(exc, ssl.SSLError):
        return "图片服务器 TLS 连接失败"
    if isinstance(exc, socket.gaierror):
        return "图片域名解析失败"
    if isinstance(exc, http.client.IncompleteRead):
        return "图片不完整"
    if isinstance(exc, OSError):
        return "图片地址不在公网或连接失败"
    if isinstance(exc, ValueError):
        message = str(exc)
        if message in ("图片过大", "图片不完整", "不支持的图片格式", "无效的图片地址", "图片重定向次数过多"):
            return message
        if re.fullmatch(r"下载图片失败，HTTP [0-9]{3}", message):
            return message
    return "图片下载失败"


def _start(url, referer, until, fetch, local_slots):
    # DNS 查询不受 socket 超时控制。守护线程只拿到地址，不持有或修改题目。
    # 若调用方已不再等待，迟到的结果会随线程释放，不阻塞代理退出。
    result = Future()
    end = min(until, time.monotonic() + 8)
    limits = (local_slots, _DOWNLOADS)

    def worker():
        acquired = []
        try:
            # 已被调用方判为超时的 DNS 任务仍占用名额，直到真正结束。
            for slots in limits:
                if not slots.acquire(timeout=max(0, end - time.monotonic())):
                    raise TimeoutError
                acquired.append(slots)
            if time.monotonic() >= end:
                raise TimeoutError
            if fetch is None:
                mime, raw = download_image(url, referer, deadline=end)
            else:
                mime, raw = fetch(url, referer)
            if time.monotonic() >= end:
                raise TimeoutError
            result.set_result((mime, raw, ""))
        except Exception as exc:
            result.set_result((None, None, _failure(exc)))
        finally:
            for slots in reversed(acquired):
                slots.release()

    threading.Thread(target=worker, name="OCS-image", daemon=True).start()
    return end, result


def _downloads(urls, referer, until, fetch):
    # 先完成的小图可以让出下载槽，不必等第一张慢图。给每个在途任务预留
    # 一张大图的空间，待处理的原图加在途任务合计最多占 3 × 8 MiB。
    pending, ready = {}, {}
    local_slots = threading.BoundedSemaphore(_PER_QUESTION)
    sent = received = buffered = 0
    while received < len(urls):
        while (sent < len(urls) and time.monotonic() < until
               and buffered + (len(pending) + 1) * MAX_IMAGE_BYTES <= _PER_QUESTION * MAX_IMAGE_BYTES):
            index, url = urls[sent]
            end, result = _start(url, referer, until, fetch, local_slots)
            pending[result] = index, end
            sent += 1
        if not pending:
            # 剩余地址未曾开始，或先前的任务已经耗尽全部下载时间。
            for index, _ in urls[received:]:
                yield index, ready.pop(index, (None, None, _TIMEOUT))
            return
        first_deadline = min(end for _, end in pending.values())
        wait(pending, timeout=max(0, first_deadline - time.monotonic()), return_when=FIRST_COMPLETED)
        for result, (index, end) in list(pending.items()):
            if result.done():
                ready[index] = result.result()
                buffered += len(ready[index][1] or b"")
            elif time.monotonic() >= end:
                ready[index] = (None, None, _TIMEOUT)
            else:
                continue
            del pending[result]
        while received < sent and urls[received][0] in ready:
            index = urls[received][0]
            value = ready.pop(index)
            buffered -= len(value[1] or b"")
            received += 1
            yield index, value


def _owners(info):
    """与题面排版共用选项拆分规则。绝不直接把第 N 张图当作第 N 个选项。"""
    owners = {}

    def record(text, owner):
        for match in _IMAGE.finditer(text):
            labels = owners.setdefault(match[0], [])
            if owner not in labels:
                labels.append(owner)

    kind, options = info["type"].strip().lower(), info["options"]
    record(info["title"], "题干")
    if options and "[图片" in options:
        items = _options(options, strict=True) if kind in _CHOICES else []
        if 1 < len(items) <= 26:
            for number, item in enumerate(items):
                record(item, f"选项 {chr(65 + number)}")
        else:
            record(options, "选项" if kind in _CHOICES else "补充材料")
    return owners


def _restore_labels(content, source, context, fields, owners):
    """下载前按原始附件检查旧题库，不能用删去坏图后的数量反推编号。"""
    if not owners or not content:
        return

    # 和 user_content 使用同样的文字块判定，空白排版不参与旧版附件计数。
    content[:] = [p for p in content if not (
        isinstance(p, dict) and _is_text_part(p, source) and isinstance(p.get("text"), str)
        and not p["text"].strip()
    )]

    def header():
        return text_part("\n".join(fields[key] for key in ("type", "title", "options") if fields[key]), source)

    # 只有附件和结构化题面时，先恢复题面，避免首个标签被当成题面覆盖。
    question = fields["question"].strip()
    if not question:
        content.insert(0, header())

    # 题干本身也可能就是 [图片1]。已有的其他编号不能改成 [图片1]。
    marker = _IMAGE.fullmatch(question)
    if (len(content) == len(owners) + 1 and (not marker or question == "[图片1]")
            and isinstance(content[0], dict) and "text" in content[0]
            and all(isinstance(p, dict) and "text" not in p for p in content[1:])
            and all(f"[图片{n}]" in owners for n in range(1, len(owners) + 1))):
        content[1:] = [part for n, image in enumerate(content[1:], 1)
                       for part in (text_part(f"[图片{n}]", source), image)]
    elif marker and "title" in context:
        content.insert(0, header())


def prepare_ocs_images(data, source, referer, *, deadline, fetch=None):
    """按题目绝对截止时间分配网络图下载时间，至少给模型留出剩余时间的一半。"""
    now = time.monotonic()
    until = now + min(20, (deadline - now) / 2)
    content = _last_user(data, source)
    if isinstance(content, str):
        content = [text_part(content, source)]
    if not isinstance(content, list):
        raise ValueError("OCS 用户消息格式错误。")

    question = next((p["text"] for p in content if isinstance(p, dict)
                     and isinstance(p.get("text"), str) and p["text"].strip()), "")
    context, fields = question_fields(data, question)
    owners = _owners(fields)
    _restore_labels(content, source, context, fields, owners)

    labels, errors, urls = {}, {}, []
    attached = set()
    marker = ""
    for index, part in enumerate(content):
        if not isinstance(part, dict):
            raise ValueError("OCS 用户消息格式错误。")
        if isinstance(part.get("text"), str):
            value = part["text"].strip()
            if value:
                marker = value if _IMAGE.fullmatch(value) else ""
                for match in _IMAGE.finditer(value):
                    owners.setdefault(match[0], [])
            continue
        if marker:
            attached.add(marker)
        labels[index] = marker or f"附件 {len(labels) + 1}"
        marker = ""
        try:
            url = _image_url(part, source)
        except ValueError:
            url = ""
        if url is None:
            _image_fields(part, source)  # 内嵌图仍由 user_content 校验 Base64 并按需增强。
        elif not url.lower().startswith(("http://", "https://")):
            errors[index] = "无效的图片地址"
        elif len(urls) >= MAX_IMAGES:
            errors[index] = "超过网络图片数量上限"
        else:
            urls.append((index, url))

    converted = total = 0
    for pos, (index, (mime, raw, error)) in enumerate(_downloads(urls, referer, until, fetch)):
        if error:
            errors[index] = error
        elif len(raw) > MAX_IMAGE_BYTES:
            errors[index] = "图片过大"
        elif total + len(raw) > MAX_TOTAL_BYTES:
            errors[index] = _TOTAL_LIMIT
        else:
            total += len(raw)
            _embed(content[index], source, mime, raw)
            converted += 1
            if total >= MAX_TOTAL_BYTES:
                for rest, _ in urls[pos + 1:]:
                    errors[rest] = _TOTAL_LIMIT
                break
    if errors:
        kept = []
        for index, part in enumerate(content):
            if index in errors:
                continue
            # 删除坏图后，无编号的余图既不能继承前一张的标签，也不能因
            # 剩余数量恰好吻合而在排版时被重新编号。
            if owners and index in labels and labels[index] not in owners:
                kept.append(text_part("附图（原编号不明）", source))
            kept.append(part)
        content[:] = kept

    issues = []
    skipped = 0

    def issue(label, reason):
        nonlocal skipped
        skipped += 1
        if len(issues) < _MAX_DETAILS:
            owner = "、".join(owners.get(label, ()))
            if len(label) > 20:
                label = "[图片编号过长]"
            issues.append(f"{owner} {label} · {reason}".strip())

    for index in sorted(errors):
        issue(labels[index], errors[index])
    for label in owners:
        if label not in attached:
            issue(label, "题面有图片标记但未收到附件")
    if skipped > len(issues):
        issues.append(f"另有 {skipped - len(issues)} 张未加载")
    return PreparedImages(converted, skipped, tuple(issues), len(labels) - len(errors))
