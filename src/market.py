"""行情层：选币筛选 + K 线获取（仅已收盘） + 按 K 线收盘失效的缓存"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .config import NS
from .okx_client import OkxClient

# 常见周期对应的毫秒数（用于缓存失效与缺口检测）
BAR_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1H": 3_600_000, "2H": 7_200_000, "4H": 14_400_000, "6H": 21_600_000,
    "12H": 43_200_000, "1D": 86_400_000,
}

# 排除稳定币类标的（对 USDT 无交易意义）
_STABLE_BASES = {"USDC", "DAI", "TUSD", "USDE", "USD0", "FDUSD", "EURT", "USDT"}


@dataclass
class Candidate:
    inst_id: str
    last: float
    open24h: float
    change_pct: float      # 24h 涨跌幅 %
    turnover_usdt: float   # 24h 成交额（USDT）≈ volCcy24h × last


@dataclass
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float


def parse_tickers(rows: list) -> list[Candidate]:
    """把 tickers 原始行解析成 Candidate 列表（排除稳定币与 TEST 测试合约），按成交额降序。"""
    out: list[Candidate] = []
    for t in rows:
        inst = str(t.get("instId", ""))
        if not inst.endswith("-USDT-SWAP"):
            continue
        base = inst.split("-")[0]
        if base in _STABLE_BASES or base.startswith("TEST"):
            continue
        try:
            last = float(t["last"])
            open24 = float(t["open24h"])
            vol_ccy = float(t["volCcy24h"])  # 币量（USDT 永续：vol24h × ctVal）
        except (KeyError, TypeError, ValueError):
            continue
        if last <= 0 or open24 <= 0:
            continue
        change = (last / open24 - 1.0) * 100.0
        turnover = vol_ccy * last
        out.append(Candidate(inst, last, open24, change, turnover))
    out.sort(key=lambda c: c.turnover_usdt, reverse=True)
    return out


def screen_universe(client: OkxClient, cfg: NS) -> list[Candidate]:
    """一次 tickers 请求选出全部 USDT 永续（排除稳定币/测试合约），按 24h 成交额降序。"""
    return parse_tickers(client.get_tickers("SWAP"))


def split_pools(candidates: list[Candidate], cfg: NS):
    """按成交额/涨跌幅筛选出 (liquid, longs, shorts) 三个列表。"""
    sc = cfg.screen
    liquid = [c for c in candidates if c.turnover_usdt >= sc.min_turnover_usdt]
    longs = [c for c in liquid if c.change_pct >= sc.long_change_min_pct]
    shorts = [c for c in liquid if c.change_pct <= -sc.short_change_min_pct]
    return liquid, longs, shorts


def build_eval_targets(candidates: list[Candidate], cfg: NS) -> list[tuple[Candidate, str]]:
    """待评估列表 [(Candidate, 'long'|'short')]，按成交额降序，截断 scan_max_evaluate。"""
    _, longs, shorts = split_pools(candidates, cfg)
    targets = [(c, "long") for c in longs] + [(c, "short") for c in shorts]
    targets.sort(key=lambda x: x[0].turnover_usdt, reverse=True)
    return targets[: cfg.screen.scan_max_evaluate]


def parse_closed_candles(rows: list) -> list[Candle]:
    """OKX K线行 [ts,o,h,l,c,vol,volCcy,volCcyQuote,confirm] → 仅保留已收盘，去重升序。"""
    seen: set[int] = set()
    candles: list[Candle] = []
    for r in rows:
        if len(r) < 9 or str(r[8]) != "1":
            continue
        try:
            ts = int(r[0])
            if ts in seen:
                continue
            seen.add(ts)
            candles.append(Candle(ts, float(r[1]), float(r[2]), float(r[3]), float(r[4])))
        except (TypeError, ValueError):
            continue
    candles.sort(key=lambda c: c.ts)
    return candles


def count_gaps(candles: list[Candle], bar: str) -> int:
    """相邻 K 线时间戳之间缺失的条数（0 表示连续）。"""
    bar_ms = BAR_MS.get(bar)
    if not bar_ms or len(candles) < 2:
        return 0
    gaps = 0
    for a, b in zip(candles, candles[1:]):
        delta = b.ts - a.ts
        if delta != bar_ms:
            gaps += max(0, int(delta // bar_ms) - 1)
    return gaps


class CandleCache:
    """按 instId 缓存 K 线；下一根同周期 K 线收盘后自动失效。"""

    def __init__(self, bar_ms: int):
        self.bar_ms = bar_ms
        self._store: dict[str, dict] = {}

    def _boundary(self, now_ms: int) -> int:
        return (now_ms // self.bar_ms + 1) * self.bar_ms

    def get(self, inst_id: str, now_ms: int | None = None) -> list[Candle] | None:
        now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        ent = self._store.get(inst_id)
        if ent and ent["boundary"] == self._boundary(now_ms):
            return ent["candles"]
        return None

    def put(self, inst_id: str, candles: list[Candle], now_ms: int | None = None) -> None:
        now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        self._store[inst_id] = {"candles": candles, "boundary": self._boundary(now_ms)}


def get_candles_cached(client: OkxClient, cache: CandleCache, inst_id: str, bar: str,
                       limit: int = 300) -> list[Candle]:
    """读取 K 线（已收盘，升序），命中缓存则不请求 API。"""
    cached = cache.get(inst_id)
    if cached is not None:
        return cached
    rows = client.get_candles(inst_id, bar, limit)
    candles = parse_closed_candles(rows)
    cache.put(inst_id, candles)
    return candles
