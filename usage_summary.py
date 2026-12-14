"""按本地请求时间汇总用量。缺失的计量值保持未知，缓存命中不重复计入输入。"""
from collections import defaultdict
from dataclasses import dataclass
import math

from usage_store import Usage


PERIODS = (("近 24 小时", 24, 3600), ("近 7 天", 7, 86400), ("近 30 天", 30, 86400))
METRICS = ("总成本", "总请求数", "消耗 Tokens", "缓存命中率")


@dataclass
class Totals:
    requests: int = 0
    success: int = 0
    elapsed: float = 0
    cost: float = 0
    priced: int = 0
    estimated: int = 0
    tokens: int = 0
    metered: int = 0
    cache_hits: int = 0
    cache_input: int = 0
    cache_known: int = 0

    def add(self, row, cost):
        self.requests += 1
        self.success += 200 <= row.status < 300
        self.elapsed += row.elapsed
        if cost is not None:
            self.priced += 1
            self.estimated += row.cost_usd is None
            self.cost += cost
        if row.total_tokens is not None:
            self.metered += 1
            self.tokens += row.total_tokens
        # 命中率按可配对的输入量加权，不能把未披露缓存的请求当成全未命中。
        if row.input_tokens is not None and row.cached_tokens is not None and row.cached_tokens <= row.input_tokens:
            self.cache_known += 1
            self.cache_hits += row.cached_tokens
            self.cache_input += row.input_tokens

    @property
    def values(self):
        return (self.cost if self.priced and math.isfinite(self.cost) else None, self.requests,
                self.tokens if self.metered else None,
                self.cache_hits / self.cache_input if self.cache_input else None)

    @property
    def coverage(self):
        return self.priced, self.requests, self.metered, self.cache_known


@dataclass
class Summary:
    since: float
    interval: int
    choices: tuple
    rows: list[Usage]
    costs: list[float | None]
    by_provider: list
    by_model: list
    total: Totals
    buckets: list[Totals]


def summarize(records, now, period=0, provider=None, model=None, status=None, estimate=None):
    _, count, interval = PERIODS[period]
    since = now - count * interval
    buckets = [Totals() for _ in range(count)]
    total, rows, costs = Totals(), [], []
    providers, models = defaultdict(Totals), defaultdict(Totals)
    names, ids, codes = set(), set(), set()
    for row in records:
        if not since <= row.started <= now:
            continue
        names.add(row.provider)
        ids.add(row.model)
        codes.add(row.status)
        if (provider is not None and provider != row.provider) or (model is not None and model != row.model):
            continue
        if status is not None and status != row.status:
            continue
        cost = row.cost_usd
        if cost is None and estimate is not None:
            cost = estimate(row)
        rows.append(row)
        costs.append(cost)
        total.add(row, cost)
        providers[row.provider].add(row, cost)
        models[row.model].add(row, cost)
        bucket = min(int((row.started - since) / interval), count - 1)
        buckets[bucket].add(row, cost)

    def ranked(groups):
        return sorted(groups.items(), key=lambda pair: (-pair[1].requests, pair[0]))

    choices = (sorted(names), sorted(ids), sorted(codes))
    return Summary(since, interval, choices, rows, costs, ranked(providers), ranked(models), total, buckets)
