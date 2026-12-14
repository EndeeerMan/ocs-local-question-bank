"""只下载厂商的公开标准价格表。缓存按模型合并，部分站点故障不会清空其他模型的价格。"""
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pricing_core import claude_rates, openai_rates
from pricing_extra import deepseek_rates, google_rates


SOURCES = {
    "OpenAI": ("https://developers.openai.com/api/docs/pricing.md", openai_rates),
    "Claude": ("https://platform.claude.com/docs/en/about-claude/pricing.md", claude_rates),
    "Gemini": ("https://aistudio.google.com/docs/pricing.md", google_rates),
    "DeepSeek": ("https://api-docs.deepseek.com/quick_start/pricing/", deepseek_rates),
}
_ALTERNATES = {"Gemini": ("https://ai.google.dev/gemini-api/docs/pricing?hl=en",)}
_HOSTS = {urlsplit(url).netloc for url, _ in SOURCES.values()} | {"ai.google.dev"}
_LIMIT = 3 * 1024 * 1024


class _OfficialOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        address = urlsplit(newurl)
        if address.scheme != "https" or address.netloc not in _HOSTS:
            raise ValueError("定价页重定向到非官方站点")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url):
    request = Request(url, headers={"Accept-Language": "en", "User-Agent": "OCSLocalQuestionBank/1.0"})
    with build_opener(_OfficialOnly()).open(request, timeout=12) as response:
        raw = response.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("定价页过大")
    return raw.decode("utf-8-sig")


def _valid(rate):
    units = {"input", "output", "cached", "write", "write_1h"}

    def tier(prices, extra=()):
        return (isinstance(prices, dict) and {"input", "output"} <= prices.keys()
                and prices.keys() <= units.union(extra)
                and all(type(prices[k]) in (float, int) and 0 <= prices[k] < 1e6
                        for k in units.intersection(prices)))

    if not tier(rate, ("threshold", "long", "peak", "hours")):
        return False
    if "long" in rate or "threshold" in rate:
        if not tier(rate.get("long")) or type(rate.get("threshold")) is not int or rate["threshold"] <= 0:
            return False
    if "peak" in rate or "hours" in rate:
        hours = rate.get("hours")
        return (tier(rate.get("peak")) and isinstance(hours, list) and bool(hours)
                and all(isinstance(pair, list) and len(pair) == 2 and all(type(v) is int for v in pair)
                        and 0 <= pair[0] < pair[1] <= 24 for pair in hours))
    return True


def _lookup(rates, model):
    # 仅匹配已知厂商命名空间和日期快照。私有部署名称不做模糊匹配。
    name = model.casefold().strip()
    name = re.sub(r"^(?:openai|anthropic|google|deepseek|models)/", "", name)
    if name.startswith("claude-"):
        name = name.replace(".", "-")
    return rates.get(name) or rates.get(re.sub(r"-(?:20\d\d-\d\d-\d\d|20\d{6})$", "", name))


class Pricing:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._rates = {}
        self._pending = set()
        self._sources = {}
        self._write_error = False
        self.version = 0

    def start(self):
        """正式启动时调用一次。文件和网络操作均不在 Tk 线程执行。"""
        self._pending = set(SOURCES)
        worker = threading.Thread(target=self._refresh, name="OCS-prices", daemon=True)
        worker.start()
        return worker

    def _refresh(self):
        rates = {}
        try:
            if self.path.stat().st_size <= _LIMIT:
                cached = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and cached.get("version") == 1:
                    for model, entry in cached["models"].items():
                        if (isinstance(entry, dict) and entry.keys() == {"source", "time", "rate"}
                                and isinstance(entry["source"], str) and entry["source"] in SOURCES
                                and type(entry["time"]) is int and 0 < entry["time"] < 2**34
                                and _valid(entry.get("rate"))):
                            rates[model] = entry
        except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
            pass
        self._rates = rates
        self.version += 1
        threads = [threading.Thread(target=self._source, args=(name,), daemon=True) for name in SOURCES]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _source(self, name):
        url, parse = SOURCES[name]
        prices = {}
        for page in (url, *_ALTERNATES.get(name, ())):
            try:
                prices = {m: r for m, r in parse(_download(page)).items() if _valid(r)}
                if prices:
                    break
            except Exception:
                # 网络异常或厂商调整页面结构时保留已验证的旧数据。
                continue
        with self._lock:
            self._pending.discard(name)
            self._sources[name] = len(prices)
            if prices:
                stamp = int(time.time())
                self._rates = {**self._rates, **{
                    model: {"rate": price, "source": name, "time": stamp} for model, price in prices.items()}}
                try:
                    self._save()
                    self._write_error = False
                except (OSError, ValueError):
                    self._write_error = True
            self.version += 1

    def _save(self):
        file = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode="w", encoding="utf-8")
        try:
            with file:
                json.dump({"version": 1, "models": self._rates}, file, allow_nan=False)
            os.replace(file.name, self.path)
        finally:
            Path(file.name).unlink(missing_ok=True)

    @property
    def status(self):
        if self._pending:
            return "正在更新官方定价"
        if self._write_error:
            return "定价缓存写入失败，本次价格仍可用"
        if not self._rates:
            return "暂无官方价格"
        if not all(self._sources.get(name) for name in SOURCES):
            return "部分官网未更新，有缓存的模型沿用旧价"
        return "官方定价已更新"

    @property
    def details(self):
        rates = self._rates
        lines = []
        for name in SOURCES:
            values = [r["time"] for r in rates.values() if r["source"] == name]
            state = "刷新中" if name in self._pending else "已更新" if self._sources.get(name) else "沿用缓存"
            when = time.strftime("%m-%d %H:%M", time.localtime(max(values))) if values else ""
            lines.append(f"{name}　{state} {when} · {len(values)} 个模型" if values else f"{name}　暂无定价")
        return "\n".join(lines) + "\n按最近有效标准价估算。DeepSeek 分时按工作日计算，未扣除节假日。"

    def cost(self, row):
        if row.cost_usd is not None:
            return row.cost_usd
        match = _lookup(self._rates, row.model)
        inp, out = row.input_tokens, row.output_tokens
        if not match or inp is None or out is None:
            return None
        price = match["rate"]
        if "long" in price and inp > price["threshold"]:
            price = price["long"]
        if "peak" in price:
            clock = time.gmtime(row.started)
            if clock.tm_wday < 5 and any(a <= clock.tm_hour < b for a, b in price["hours"]):
                price = price["peak"]
        hit, write, hour = row.cached_tokens or 0, row.cache_write_tokens or 0, row.cache_write_1h_tokens or 0
        counts = {"input": inp - hit - write, "output": out, "cached": hit,
                  "write": write - hour, "write_1h": hour}
        if any(n < 0 or (n and key not in price) for key, n in counts.items()):
            return None
        return math.fsum(price[k] * n for k, n in counts.items() if n) / 1_000_000
