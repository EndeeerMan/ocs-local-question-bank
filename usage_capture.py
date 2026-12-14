"""每次上游尝试只保留累计用量。解析复用转发已读取的数据，不额外请求或读取。"""
import json
import math
import time
from urllib.parse import unquote

from question_report import clean_message
from usage_store import Usage


MAX_EVENT = 256 * 1024
MAX_COUNT = (1 << 63) - 1


def _object(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return type(value) is int and 0 <= value <= MAX_COUNT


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
        if not usage:
            return

        def put(key, *values):
            for value in values:
                if _count(value):
                    self.counts[key] = value
                    break

        if self.protocol == "genai":
            put("input", usage.get("promptTokenCount"))
            put("tool", usage.get("toolUsePromptTokenCount"))
            put("output", usage.get("candidatesTokenCount"))
            put("thoughts", usage.get("thoughtsTokenCount"))
            put("cache", usage.get("cachedContentTokenCount"))
            put("total", usage.get("totalTokenCount"))
        elif self.protocol == "anthropic":
            put("input", usage.get("input_tokens"))
            put("output", usage.get("output_tokens"))
            put("cache", usage.get("cache_read_input_tokens"))
            put("write", usage.get("cache_creation_input_tokens"))
            creation = _object(usage.get("cache_creation"))
            put("1h", creation.get("ephemeral_1h_input_tokens"))
            put("5m", creation.get("ephemeral_5m_input_tokens"))
            put("total", usage.get("total_tokens"))
        else:
            # OpenAI 两种接口的总输入已经包括缓存命中，推理量也包含在总输出内。
            preferred, alternate = ("prompt", "completion"), ("input", "output")
            if self.protocol == "responses":
                preferred, alternate = alternate, preferred
            put("input", usage.get(preferred[0] + "_tokens"), usage.get(alternate[0] + "_tokens"))
            put("output", usage.get(preferred[1] + "_tokens"), usage.get(alternate[1] + "_tokens"))
            put("cache", _object(usage.get(preferred[0] + "_tokens_details")).get("cached_tokens"),
                _object(usage.get(alternate[0] + "_tokens_details")).get("cached_tokens"),
                usage.get("prompt_cache_hit_tokens"), usage.get("cached_tokens"))
            put("total", usage.get("total_tokens"))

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
        c = self.counts
        inp, out, cache = c.get("input"), c.get("output"), c.get("cache")
        write, hour = c.get("write"), c.get("1h")
        if write is None and hour is not None and "5m" in c:
            write = hour + c["5m"]
        if hour is not None and write is not None and hour > write:
            hour = None
        if inp is not None:
            if self.protocol == "anthropic":
                inp += (cache or 0) + (write or 0)
            inp += c.get("tool", 0)
            if cache is not None and cache > inp:
                cache = None
        if out is not None:
            out += c.get("thoughts", 0)
        total = c.get("total")
        if total is None and inp is not None and out is not None:
            total = inp + out
        counts = (inp, out, cache, total, write, hour)
        inp, out, cache, total, write, hour = (n if _count(n) else None for n in counts)
        return Usage(self.started, _label(config, config.current.name), _label(config, model),
                     source, self.status or 502, elapsed, input_tokens=inp, output_tokens=out,
                     cached_tokens=cache, total_tokens=total, cost_usd=self.cost, protocol=self.protocol,
                     cache_write_tokens=write, cache_write_1h_tokens=hour)
