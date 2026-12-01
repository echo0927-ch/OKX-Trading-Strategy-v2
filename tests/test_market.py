"""行情层单元测试：K线解析（只留已收盘/去重/升序）与 tickers 筛选"""
from src import market


def test_parse_closed_candles():
    rows = [
        ["2000", "1", "2", "0.5", "1.5", "10", "10", "15", "0"],   # 未收盘 → 丢弃
        ["1000", "1", "2", "0.5", "1.5", "10", "10", "15", "1"],
        ["1000", "9", "9", "9", "9", "9", "9", "9", "1"],           # 重复 ts → 去重
        ["1500", "1.5", "2.5", "1", "2", "5", "5", "7", "1"],
    ]
    candles = market.parse_closed_candles(rows)
    assert [c.ts for c in candles] == [1000, 1500]
    assert candles[0].open == 1.0 and candles[1].close == 2.0


def test_parse_closed_candles_short_rows():
    assert market.parse_closed_candles([["1", "2"], []]) == []


def test_parse_tickers_filters_and_sort():
    rows = [
        {"instId": "BTC-USDT-SWAP", "last": "100", "open24h": "95", "volCcy24h": "1000"},
        {"instId": "TEST01-USDT-SWAP", "last": "10", "open24h": "10", "volCcy24h": "1"},
        {"instId": "USDC-USDT-SWAP", "last": "1", "open24h": "1", "volCcy24h": "99"},
        {"instId": "BTC-USDC-SWAP", "last": "100", "open24h": "95", "volCcy24h": "1000"},
        {"instId": "ETH-USDT-SWAP", "last": "50", "open24h": "60", "volCcy24h": "3000"},
        {"instId": "BAD-USDT-SWAP"},
    ]
    out = market.parse_tickers(rows)
    # 只有 BTC/ETH 通过过滤；ETH 成交额 3000×50=15万 > BTC 1000×100=10万 → ETH 在前
    assert [c.inst_id for c in out] == ["ETH-USDT-SWAP", "BTC-USDT-SWAP"]
    btc = out[1]
    assert abs(btc.turnover_usdt - 100_000.0) < 1e-6
    assert abs(btc.change_pct - (100.0 / 95.0 - 1.0) * 100.0) < 1e-9


def test_split_pools():
    from src.config import load_config

    cfg = load_config()
    cfg.screen["min_turnover_usdt"] = 100_000
    cfg.screen["long_change_min_pct"] = 3.0
    cfg.screen["short_change_min_pct"] = 3.0
    cands = [
        market.Candidate("A-USDT-SWAP", 1, 1, 5.0, 200_000),    # 多头池
        market.Candidate("B-USDT-SWAP", 1, 1, -4.0, 200_000),   # 空头池
        market.Candidate("C-USDT-SWAP", 1, 1, 1.0, 200_000),    # 都不进
        market.Candidate("D-USDT-SWAP", 1, 1, 6.0, 50_000),     # 成交额不足
    ]
    liquid, longs, shorts = market.split_pools(cands, cfg)
    assert [c.inst_id for c in liquid] == ["A-USDT-SWAP", "B-USDT-SWAP", "C-USDT-SWAP"]
    assert [c.inst_id for c in longs] == ["A-USDT-SWAP"]
    assert [c.inst_id for c in shorts] == ["B-USDT-SWAP"]


def test_candle_cache_boundary():
    cache = market.CandleCache(market.BAR_MS["4H"])
    now = 1_700_000_000_000
    candles = [market.Candle(now, 1, 1, 1, 1)]
    cache.put("X-USDT-SWAP", candles, now_ms=now)
    # 同一根 K 线周期内命中
    assert cache.get("X-USDT-SWAP", now_ms=now + 1000) is candles
    # 越过 4H 边界后失效
    bar_ms = market.BAR_MS["4H"]
    boundary = (now // bar_ms + 1) * bar_ms
    assert cache.get("X-USDT-SWAP", now_ms=boundary + 1000) is None
