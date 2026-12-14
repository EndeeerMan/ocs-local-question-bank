"""每次上游尝试只保留累计用量。解析复用转发已读取的数据，不额外请求或读取。"""
import json
import math
import time
from urllib.parse import unquote

from question_report import clean_message
from usage_store import Usage
from usage_tokens import token_totals, update_counts


MAX_EVENT = 256 * 1024


def _object(value):
    return value if isinstance(value, dict) else {}


def _dollars(data):
    for key in ("cost_usd", "total_cost_usd", "costUsd", "totalCostUsd", "cost", "total_cost"):
        if key in ("cost", "total_cost") and data.get("currency") not in ("USD", "usd"):
            continue
        value = data.get(key)
        if type(value) not in (int, float, str) or isinstance(value, str) and len(value) > 64:
            continue
        try:
            amount = float(value)
        except (ValueError, OverflowError):
            continue
        if math.isfinite(amount) and amount >= 0:
            return amount


def _label(config, value):
    # 模型还可能来自客户端输入。只接受短的单行标识，隐藏带有认证信息的整个标签。
    if not value or len(value) > 160:
        return "[已隐藏]"
    for text in (value, unquote(value)):
        if (not text.isprintable() or "://" in text or clean_message(config, text) != text
                or any(s and s in text for s in (config.token, config.current.key))):
            return "[已隐藏]"
    return value


class UsageCapture:
    def __init__(self, protocol):
        self.protocol = protocol
        self.started, self.clock = time.time(), time.monotonic()
        self.status = self.cost = None
        self.counts = {}
        self.line, self.data = bytearray(), bytearray()
        self.skip = False

    def observe(self, reply):
        # SSE 的用量是累计快照。Anthropic 的输入通常在 message_start，输出在 message_delta。
        if not isinstance(reply, dict):
            return
        nested = {"responses": "response", "anthropic": "message"}.get(self.protocol)
        body = _object(reply.get(nested)) or reply
        usage = _object(body.get("usageMetadata" if self.protocol == "genai" else "usage"))
        for data in (usage, body, reply):
            cost = _dollars(data)
            if cost is not None:
                self.cost = cost
                break
        if usage:
            update_counts(self.counts, self.protocol, usage)

    def feed(self, chunk, sse=True):
        """只旁路观察已写给客户端的字节。超限丢弃该事件，后续事件仍可正常计数。"""
        if not sse:  # 少数网关在要求流式时仍返回完整 JSON。
            if len(self.data) + len(chunk) > MAX_EVENT:
                self.skip = True
            elif not self.skip:
                self.data.extend(chunk)
            return
        for index, part in enumerate(chunk.split(b"\n")):
            if index:
                if self.line.endswith(b"\r"):
                    self.line.pop()
                if not self.line:
                    self._parse()
                elif not self.skip and self.line.startswith(b"data:"):
                    self.data.extend(self.line[5:])
                    self.data.append(10)
                self.line.clear()
            if len(self.line) + len(self.data) + len(part) > MAX_EVENT:
                self.skip = True
                self.line[:] = b"!"  # 超长行仍是一行，直到下一个空行才恢复解析。
            else:
                self.line.extend(part)

    def _parse(self):
        if not self.skip and (b"usage" in self.data or b"cost" in self.data):
            try:
                self.observe(json.loads(self.data))
            except (ValueError, RecursionError):
                pass
        self.skip = False
        self.data.clear()

    def finish(self, config, model, source):
        elapsed = time.monotonic() - self.clock
        if self.data or self.line:
            self.feed(b"\n\n")
        inp, out, cache, total, write, hour = token_totals(self.counts, self.protocol)
        return Usage(self.started, _label(config, config.current.name), _label(config, model),
                     source, self.status or 502, elapsed, input_tokens=inp, output_tokens=out,
                     cached_tokens=cache, total_tokens=total, cost_usd=self.cost, protocol=self.protocol,
                     cache_write_tokens=write, cache_write_1h_tokens=hour)
