"""研究用回测：在 src/backtest.py 的基础上加入 R 口径、轮次上下文与按评分选币。

边界（重要）：
- 本文件是**离线研究**的独立脚本，`src/` 下任何生产模块都不 import 它；
- 它只读 `src.strategy` / `src.market` / `src.risk` 的现有函数，不修改任何生产行为；
- 研究结论不自动变成待实现代码，要落地必须单独立项、双窗口验证、单独征得同意。

用法：
    .venv/bin/python -m research.backtest_research --days 240 --research          # 逐笔写 state/research.db
    .venv/bin/python -m research.backtest_research --days 240 --sweep             # 参数扫描（含 R/笔 列）
    .venv/bin/python -m research.backtest_research --days 240 --selection score --research  # 按评分选币
    .venv/bin/python -m research.backtest_research --indicators INJ-USDT-SWAP     # 打印指标数值

回测假设（均为保守近似，结果仅供参考，历史≠未来）：
- 信号在 K 线收盘触发；开仓按「下一根开盘价」成交（无滑点）
- 止损按触发价成交（若开盘已跳空穿过止损，按开盘价成交）
- 出场信号按信号 K 线收盘价成交；手续费按双边 taker 0.05% × 名义额（含杠杆）计提
- 保证金固定单笔、杠杆/最大仓位数/冷却 等参数与 config.toml 完全一致
- 币池按“当前”成交额取前 N（存在幸存者偏差，统计口径请知悉）
"""
from __future__ import annotations

import argparse
import copy
import csv
import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from src import indicators as ind
from src import market, strategy
from src.config import NS, load_config
from src.okx_client import OkxApiError, OkxClient

TAKER_FEE = 0.0005  # 单边手续费（taker）
FUNDING_RATE_8H = 0.0001  # 资金费率近似（8小时一收，多头付/空头收为主流常态，保守全额计提成本）
BTC_INST = "BTC-USDT-SWAP"

# 参数扫描组合：(名称, {配置路径: 新值}) —— 围绕"卖在最高柱/持仓1~2天"的手工经验设计
SWEEP_VARIANTS: list[tuple[str, dict]] = [
    ("基准(柱缩≥2根出场)", {}),
    ("最高柱就卖(柱缩≥1根)", {"strategy.exit_hist_shrink_bars": 1}),
    ("柱缩1+最长持有6根(1天)", {"strategy.exit_hist_shrink_bars": 1,
                                "strategy.max_hold_bars": 6}),
    ("柱缩1+最长持有12根(2天)", {"strategy.exit_hist_shrink_bars": 1,
                                 "strategy.max_hold_bars": 12}),
    ("柱缩2+最长持有12根(2天)", {"strategy.max_hold_bars": 12}),
    ("柱缩1+止盈2R", {"strategy.exit_hist_shrink_bars": 1,
                      "risk.tp_mode": "rr", "risk.tp_rr": 2.0}),
    ("柱缩1+最长12根+止盈2R", {"strategy.exit_hist_shrink_bars": 1,
                               "strategy.max_hold_bars": 12,
                               "risk.tp_mode": "rr", "risk.tp_rr": 2.0}),
    ("柱缩3+最长持有12根(2天)", {"strategy.exit_hist_shrink_bars": 3,
                                 "strategy.max_hold_bars": 12}),
    # ---- 短线止盈对照（2~3 根内可达口径，N×ATR）----
    ("短线止盈1.0×ATR", {"risk.tp_mode": "bars", "risk.tp_bars_mult": 1.0}),
    ("短线止盈1.5×ATR", {"risk.tp_mode": "bars", "risk.tp_bars_mult": 1.5}),
    ("短线止盈2.0×ATR", {"risk.tp_mode": "bars", "risk.tp_bars_mult": 2.0}),
    ("短线止盈1.5×ATR+最长6根", {"risk.tp_mode": "bars", "risk.tp_bars_mult": 1.5,
                                   "strategy.max_hold_bars": 6}),
    # ---- 放宽入场到第1根（用户要求，验证新止盈口径下是否仍为负期望）----
    ("放宽到第1根", {"strategy.hist_run_min": 1}),
    ("放宽到第1根+最长12根", {"strategy.hist_run_min": 1, "strategy.max_hold_bars": 12}),
    ("只做第1根", {"strategy.hist_run_min": 1, "strategy.hist_run_max": 1}),
    # ---- 成交额门槛对照（用户要求 ≥2000 万）----
    ("成交额≥20M", {"screen.min_turnover_usdt": 20_000_000}),
    ("成交额≥50M", {"screen.min_turnover_usdt": 50_000_000}),
    # ---- 撑压空间加宽（用户要求"撑压线宽广支撑涨跌幅"）----
    ("对侧空间≥6%", {"strategy.min_room_pct": 6.0}),
    ("对侧空间≥8%", {"strategy.min_room_pct": 8.0}),
    # ---- P3：选币机制对照（仅回测，不参与实盘决策）。"_selection" 是保留键，不进配置 ----
    ("按评分选币", {"_selection": "score"}),
]


@dataclass
class Bar:
    ts: int
    open: float
    high: float
    low: float
    close: float
    vol_quote: float


@dataclass
class SymbolData:
    inst_id: str
    bars: list[Bar]
    candles: list[market.Candle]
    index_by_ts: dict[int, int] = field(default_factory=dict)


@dataclass
class Trade:
    inst_id: str
    direction: str
    entry_ts: int
    entry_px: float
    exit_ts: int
    exit_px: float
    reason: str
    pnl_pct: float      # 按保证金口径（含双边手续费）
    hold_bars: int
    # ---- P1：R 口径（研究/统计的唯一推荐口径）----
    sl_px: float | None = None           # 信号止损价（真实风险单位，不再依赖 1.5×ATR 假设）
    tp_px: float | None = None           # 信号止盈价
    r_unit_pct: float | None = None      # 1R = |入场-止损|/入场 ×100 × 杠杆（保证金口径）
    r_mult: float | None = None          # R 倍数 = 净盈亏% / 1R%
    # ---- P0：扫描轮次上下文（修选择偏差 / 拥挤度因子）----
    round_ts: int = 0                    # 本轮 K 线开盘时间戳（=扫描轮次 ID）
    round_pool_n: int = 0                # 本轮初筛候选池大小
    round_pass_n: int = 0                # 本轮通过全部入场条件的信号数
    round_same_side_n: int = 0           # 本轮与本人同向的通过数（拥挤度代理）
    rank_in_round: int = 0               # 按潜力评分在本轮的名次（1=最高）
    selection_mode: str = ""             # sequential=顺序占位 / score=按评分排序
    selected: int = 1                    # 1=被选中成交 / 0=通过但被挤掉（未成交样本）
    reject_reason: str = ""              # 未成交原因（outranked/slot_full/...）
    # ---- 研究字段（--research 模式填充，用于因子分析）----
    atr_pct: float = 0.0
    hist_over_atr: float | None = None   # |柱体|/ATR 透支度
    turnover: float = 0.0                # 入场时 24h 成交额（USDT）
    bar_index: int = 0                   # 入场柱序
    score: float = 0.0                   # 潜力评分
    mfe2_pct: float | None = None        # 入场后 2 根内最大有利偏移 %
    mfe3_pct: float | None = None        # 入场后 3 根内最大有利偏移 %
    mae_pct: float | None = None         # 持仓期间最大逆向偏移 %（强平研究的核心输入）
    btc_chg24: float | None = None       # 入场时 BTC 24h 涨跌 %
    btc_hist_sign: int | None = None     # 入场时 BTC 柱体方向 +1/0/-1
    funding_pct: float = 0.0             # 资金费成本近似（保证金口径 %）
    pnl_net: float = 0.0                 # 含费+资金费的净盈亏 %


# ---------------- 数据抓取 ----------------

def fetch_symbol_bars(client: OkxClient, inst_id: str, bar: str, need: int) -> list[Bar]:
    """抓取最近 need 根已收盘 K 线（不足则用 history-candles 向前分页）。"""
    rows = list(client.get_candles(inst_id, bar, 300))
    guard = 0
    while len(rows) < need and guard < 15:
        oldest = int(rows[-1][0]) if rows else None
        older = client.get_history_candles(inst_id, bar, after=oldest, limit=100)
        if not older:
            break
        rows.extend(older)
        guard += 1
    seen: set[int] = set()
    bars: list[Bar] = []
    for r in rows:
        if len(r) < 9 or str(r[8]) != "1":
            continue
        try:
            ts = int(r[0])
            if ts in seen:
                continue
            seen.add(ts)
            bars.append(Bar(ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                            float(r[7])))  # r[7] = volCcyQuote（计价币成交额）
        except (TypeError, ValueError):
            continue
    bars.sort(key=lambda b: b.ts)
    return bars


def build_btc_ctx(client: OkxClient, cfg: NS, days: int) -> dict[int, dict]:
    """抓 BTC 4H 历史并按时间戳建立上下文：24h 涨跌幅 + MACD 柱体方向 + BTC 自身 ATR%。

    用于检验"BTC 状态对山寨币信号收益的影响"——先有数据背书，再决定是否进评分。
    """
    st = cfg.strategy
    bars = fetch_symbol_bars(client, BTC_INST, cfg.general.bar, days * 6 + 160)
    if len(bars) < 160:
        return {}
    closes = [b.close for b in bars]
    highs = [b.high for b in bars]
    lows = [b.low for b in bars]
    macd = ind.compute_macd(closes, st.macd_fast, st.macd_slow, st.macd_signal)
    atrs = ind.atr(highs, lows, closes, st.atr_period)
    ctx: dict[int, dict] = {}
    for k, b in enumerate(bars):
        h = macd["hist"][k]
        atr_k = atrs[k]
        if k < 6 or h is None or atr_k is None:
            continue
        ctx[b.ts] = {
            "chg24": (b.close / bars[k - 6].close - 1.0) * 100.0,
            "hist_sign": 1 if h > 0 else (-1 if h < 0 else 0),
            "atr_pct": atr_k / b.close * 100.0,
        }
    return ctx


def fetch_dataset(cfg: NS, days: int, max_symbols: int, logger):
    """抓取币池历史数据，返回 (symbols, replay_ts, btc_ctx)。"""
    bar = cfg.general.bar
    bar_ms = market.BAR_MS[bar]
    need = days * 6 + 140
    keys = cfg["api_keys"]
    client = OkxClient(api_key=keys.get("OKX_API_KEY", ""), api_secret="", passphrase="",
                       demo=(cfg.general.env == "demo"), proxy=cfg.general.proxy, logger=logger)
    if not client.ping():
        raise RuntimeError("无法连接 OKX（检查代理）")

    candidates = market.screen_universe(client, cfg)
    liquid, _, _ = market.split_pools(candidates, cfg)
    universe = (liquid or candidates)[:max_symbols]
    print(f"币池 {len(universe)} 个（成交额降序），开始抓取历史 K 线…")

    symbols: dict[str, SymbolData] = {}
    for i, c in enumerate(universe, 1):
        try:
            bars = fetch_symbol_bars(client, c.inst_id, bar, need)
        except OkxApiError as e:
            print(f"  [{i}/{len(universe)}] {c.inst_id} 抓取失败: {e.code}，跳过")
            continue
        if len(bars) < 160:
            continue
        candles = [market.Candle(b.ts, b.open, b.high, b.low, b.close) for b in bars]
        symbols[c.inst_id] = SymbolData(c.inst_id, bars, candles,
                                        {b.ts: k for k, b in enumerate(bars)})
        if i % 10 == 0 or i == len(universe):
            print(f"  已抓取 {i}/{len(universe)}")
    if not symbols:
        raise RuntimeError("没有可用数据")

    all_ts = sorted({b.ts for sd in symbols.values() for b in sd.bars})
    start_ts = all_ts[-1] - days * 86_400_000
    replay_ts = [ts for ts in all_ts if ts >= start_ts]
    btc_ctx: dict[int, dict] = {}
    try:
        btc_ctx = build_btc_ctx(client, cfg, days)
        print(f"BTC 上下文就绪：{len(btc_ctx)} 根（24h涨跌 + 柱体方向）")
    except OkxApiError as e:
        print(f"⚠️ BTC 数据抓取失败（{e.code}），研究字段 btc_* 将为空")
    print(f"数据就绪：{len(symbols)} 个币，回放 {len(replay_ts)} 根 K 线 "
          f"（{fmt_day(replay_ts[0])} ~ {fmt_day(replay_ts[-1])}）")
    return symbols, replay_ts, btc_ctx


# ---------------- 回放 ----------------

def replay(cfg: NS, symbols: dict[str, SymbolData], replay_ts: list[int],
           btc_ctx: dict[int, dict] | None = None,
           selection_mode: str = "sequential",
           record_rejected: bool = False,
           exit_hook: Callable | None = None) -> tuple[list[Trade], list[Trade]]:
    """在已抓取数据上回放组合逻辑（与实盘同一套策略代码）。

    selection_mode：
      - "sequential"（默认，与历史口径完全一致）：按成交额降序遍历，凑够单仓名额就停。
        这是旧回测的口径，**它从未检验过"用评分选币"**（MEMORY 八点五 8.5.7）。
      - "score"：先评估本轮所有候选，再按潜力评分降序取前 N——实盘 pick_best_only 的镜像。

    record_rejected：是否把"通过入场条件但没抢到仓位"的信号也记下来（selected=0，无盈亏）。
    这是修选择偏差（range restriction）的原料；默认关闭以免研究库膨胀。

    exit_hook(inst, pos, sd, idx, ts, cfg) -> dict | None：可选的自定义出场（返回与
    strategy.evaluate_exit 同形的 {reason, candle_ts, close}，None=继续持有）；用于出场规则研究
    （如 user_edge_test 的"浮亏快跑/浮盈追踪"），默认 None = 走策略自己的 evaluate_exit。

    返回 (已成交交易, 未成交信号)。
    """
    bar_ms = market.BAR_MS[cfg.general.bar]
    positions: dict[str, dict] = {}
    pending: list[dict] = []
    cooldown: dict[str, int] = {}
    trades: list[Trade] = []
    rejected: list[Trade] = []
    mode = selection_mode if selection_mode in ("score", "sequential") else "sequential"
    lev = cfg.risk.leverage
    max_pos = int(cfg.risk.max_positions)
    fee_pct = 2 * TAKER_FEE * lev * 100
    btc_ctx = btc_ctx or {}

    def close_trade(inst: str, pos: dict, exit_px: float, exit_ts: int, reason: str) -> None:
        sign = 1.0 if pos["direction"] == "long" else -1.0
        raw = (exit_px / pos["entry"] - 1.0) * sign * lev * 100.0
        bars_held = max(1, (exit_ts - pos["entry_ts"]) // bar_ms)
        pnl = raw - fee_pct
        # 资金费成本近似：每 8 小时一收（4H 下 2 根一收），保守全额按成本计提
        funding = FUNDING_RATE_8H * (bars_held / 2.0) * lev * 100.0
        feat = pos.get("feat") or {}
        btc = btc_ctx.get(pos["entry_ts"]) or {}
        ctx = pos.get("ctx") or {}
        # P1：真实风险单位——用信号止损价，不再假设 1.5×ATR
        r_unit = None
        sl_price = pos.get("sl")
        if sl_price and pos["entry"] > 0:
            dist_pct = abs(pos["entry"] - float(sl_price)) / pos["entry"] * 100.0
            if dist_pct > 0:
                r_unit = dist_pct * lev          # 转成保证金口径（与 pnl 同尺度）
        trades.append(Trade(
            inst, pos["direction"], pos["entry_ts"], pos["entry"],
            exit_ts, exit_px, reason, pnl, bars_held,
            sl_px=(float(sl_price) if sl_price else None),
            tp_px=(float(pos["tp"]) if pos.get("tp") else None),
            r_unit_pct=(round(r_unit, 4) if r_unit else None),
            r_mult=(round(pnl / r_unit, 4) if r_unit else None),
            round_ts=int(ctx.get("round_ts") or 0),
            round_pool_n=int(ctx.get("pool_n") or 0),
            round_pass_n=int(ctx.get("pass_n") or 0),
            round_same_side_n=int(ctx.get("same_side_n") or 0),
            rank_in_round=int(ctx.get("rank") or 0),
            selection_mode=str(ctx.get("mode") or ""),
            atr_pct=float(feat.get("atr_pct") or 0.0),
            hist_over_atr=(float(feat["hist_over_atr"])
                           if feat.get("hist_over_atr") is not None else None),
            turnover=float(feat.get("turnover") or 0.0),
            bar_index=int(feat.get("bar_index") or 0),
            score=float(feat.get("score") or 0.0),
            btc_chg24=btc.get("chg24"),
            btc_hist_sign=btc.get("hist_sign"),
            funding_pct=round(funding, 4),
            pnl_net=round(pnl - funding, 4),
        ))
        positions.pop(inst, None)
        cooldown[inst] = exit_ts + bar_ms * int(cfg.strategy.cooldown_bars)

    for ts in replay_ts:
        # 1) 执行上一根排队的入场（本根开盘价）
        still_pending = []
        for p in pending:
            sd = symbols[p["inst_id"]]
            idx = sd.index_by_ts.get(ts)
            if idx is None:
                still_pending.append(p)
                continue
            px = sd.bars[idx].open
            if px > 0:
                positions[p["inst_id"]] = {"direction": p["direction"], "entry": px,
                                           "sl": p["sl_price"], "tp": p["tp_price"],
                                           "entry_ts": ts, "candle_ts": p["candle_ts"],
                                           "feat": p.get("feat") or {},
                                           "ctx": p.get("ctx") or {}}
        pending = still_pending

        # 2) 持仓：止损/止盈（盘中）与出场信号（收盘）
        for inst in list(positions):
            sd = symbols.get(inst)
            if sd is None:
                continue
            idx = sd.index_by_ts.get(ts)
            if idx is None:
                continue
            b = sd.bars[idx]
            pos = positions[inst]
            if pos["direction"] == "long":
                if b.open <= pos["sl"]:
                    close_trade(inst, pos, b.open, ts, "止损(跳空)")
                    continue
                if b.low <= pos["sl"]:
                    close_trade(inst, pos, pos["sl"], ts, "止损")
                    continue
                if pos.get("tp") and b.high >= pos["tp"]:
                    close_trade(inst, pos, pos["tp"], ts, "止盈")
                    continue
            else:
                if b.open >= pos["sl"]:
                    close_trade(inst, pos, b.open, ts, "止损(跳空)")
                    continue
                if b.high >= pos["sl"]:
                    close_trade(inst, pos, pos["sl"], ts, "止损")
                    continue
                if pos.get("tp") and b.low <= pos["tp"]:
                    close_trade(inst, pos, pos["tp"], ts, "止盈")
                    continue
            bars_held = max(1, (ts - pos["entry_ts"]) // bar_ms)
            ex = (exit_hook(inst, pos, sd, idx, ts, cfg) if exit_hook else
                  strategy.evaluate_exit(pos["direction"], sd.candles[: idx + 1], cfg,
                                         bars_held=bars_held))
            if ex:
                close_trade(inst, pos, b.close, ts, ex["reason"])

        # 3) 选币 + 入场评估（与实盘同一套代码）
        if len(positions) + len(pending) >= max_pos:
            continue
        pool: list[tuple[market.Candidate, str]] = []
        for inst, sd in symbols.items():
            idx = sd.index_by_ts.get(ts)
            if idx is None or idx < max(cfg.general.min_bars, 7):
                continue
            bars = sd.bars
            turnover = sum(bars[j].vol_quote for j in range(idx - 5, idx + 1))  # 24h = 6 根
            if turnover < cfg.screen.min_turnover_usdt:
                continue
            change = (bars[idx].close / bars[idx - 6].close - 1.0) * 100.0
            if change >= cfg.screen.long_change_min_pct:
                pool.append((market.Candidate(inst, bars[idx].close, 0, change, turnover), "long"))
            elif change <= -cfg.screen.short_change_min_pct:
                pool.append((market.Candidate(inst, bars[idx].close, 0, change, turnover), "short"))
        pool.sort(key=lambda x: x[0].turnover_usdt, reverse=True)

        slot = max_pos - len(positions) - len(pending)
        pool_n = len(pool)
        cands: list[dict] = []
        # 全扫条件：按评分选币必须看完所有候选；要记录"被挤掉的信号"时也得全扫。
        # 其余情况保留旧版的"凑够名额即停"，逐笔结果与历史口径完全一致且不拖慢回测。
        full_scan = (mode == "score") or record_rejected
        for c, direction in pool[: cfg.screen.scan_max_evaluate]:
            if len(cands) >= slot and not full_scan:
                break
            if c.inst_id in positions or any(p["inst_id"] == c.inst_id for p in pending):
                continue
            cd = cooldown.get(c.inst_id)
            if cd and ts < cd:
                continue
            sd = symbols[c.inst_id]
            idx = sd.index_by_ts[ts]
            res = strategy.evaluate_entry(sd.candles[: idx + 1], direction, cfg)
            if not res.passed:
                continue
            sig = strategy.make_signal(c.inst_id, res, cfg)
            m = res.metrics
            hist_atr = (abs(m["hist"]) / m["atr"]) if m.get("atr") else None
            score_v = float((sig.get("potential") or {}).get("score") or 0.0)
            cands.append({
                "inst_id": c.inst_id, "direction": direction,
                "sl_price": sig["sl_price"], "tp_price": sig["tp_price"],
                "candle_ts": ts, "close": c.last, "score": score_v,
                "feat": {
                    "atr_pct": m.get("atr_pct"),
                    "hist_over_atr": hist_atr,
                    "turnover": c.turnover_usdt,
                    "bar_index": m.get("hist_run"),
                    "score": score_v,
                },
            })
        if not cands:
            continue

        # 名次始终计算：即使跑 sequential，也能事后用同一份数据评估"若按评分选会怎样"
        by_score = sorted(cands, key=lambda x: -x["score"])
        rank_of = {id(x): i for i, x in enumerate(by_score, 1)}
        same_side: dict[str, int] = {}
        for x in cands:
            same_side[x["direction"]] = same_side.get(x["direction"], 0) + 1
        chosen = by_score[:slot] if mode == "score" else cands[:slot]
        chosen_ids = {id(x) for x in chosen}

        for x in cands:
            ctx = {"round_ts": ts, "pool_n": pool_n, "pass_n": len(cands),
                   "same_side_n": same_side.get(x["direction"], 0),
                   "rank": rank_of[id(x)], "mode": mode}
            if id(x) in chosen_ids:
                pending.append({"inst_id": x["inst_id"], "direction": x["direction"],
                                "sl_price": x["sl_price"], "tp_price": x["tp_price"],
                                "candle_ts": ts, "feat": x["feat"], "ctx": ctx})
            elif record_rejected:
                rejected.append(Trade(
                    x["inst_id"], x["direction"], ts, x["close"], 0, 0.0, "未成交", 0.0, 0,
                    sl_px=x["sl_price"], tp_px=x["tp_price"],
                    round_ts=ts, round_pool_n=pool_n, round_pass_n=len(cands),
                    round_same_side_n=ctx["same_side_n"], rank_in_round=ctx["rank"],
                    selection_mode=mode, selected=0,
                    reject_reason=("outranked" if ctx["rank"] > slot else "slot_full"),
                    atr_pct=float(x["feat"].get("atr_pct") or 0.0),
                    hist_over_atr=x["feat"].get("hist_over_atr"),
                    turnover=float(x["feat"].get("turnover") or 0.0),
                    bar_index=int(x["feat"].get("bar_index") or 0),
                    score=x["score"],
                ))
    annotate_excursions(trades, symbols)
    return trades, rejected


def annotate_excursions(trades: list[Trade], symbols: dict[str, SymbolData]) -> None:
    """给每笔交易补记价格偏移：
    - MFE2/MFE3：入场后 N 根内（含入场当根）最大有利偏移 %（校准止盈用）
    - MAE：整个持仓期间最大逆向偏移 %（校准杠杆/强平用——这是"持仓期最坏能坏到什么程度"）
    """
    for t in trades:
        sd = symbols.get(t.inst_id)
        if not sd:
            continue
        i0 = sd.index_by_ts.get(t.entry_ts)
        i1 = sd.index_by_ts.get(t.exit_ts, i0)
        if i0 is None or i1 is None or t.entry_px <= 0:
            continue
        long = t.direction == "long"
        for n, attr in ((2, "mfe2_pct"), (3, "mfe3_pct")):
            extreme = None
            for j in range(i0, min(i0 + n, len(sd.bars))):
                b = sd.bars[j]
                extreme = (b.high if long else b.low) if extreme is None else (
                    max(extreme, b.high) if long else min(extreme, b.low))
            if extreme is None:
                continue
            mfe = ((extreme / t.entry_px - 1.0) if long
                   else (1.0 - extreme / t.entry_px)) * 100.0
            setattr(t, attr, round(max(mfe, 0.0), 3))
        # MAE：持仓期（含出场当根）逆向极值
        worst = None
        for j in range(i0, min(i1 + 1, len(sd.bars))):
            b = sd.bars[j]
            worst = (b.low if long else b.high) if worst is None else (
                min(worst, b.low) if long else max(worst, b.high))
        if worst is not None:
            mae = ((1.0 - worst / t.entry_px) if long
                   else (worst / t.entry_px - 1.0)) * 100.0
            t.mae_pct = round(max(mae, 0.0), 3)


# ---------------- 统计与输出 ----------------

def summarize(trades: list[Trade]) -> dict:
    if not trades:
        return {"n": 0}
    wins = [t for t in trades if t.pnl_pct > 0]
    losses = [t for t in trades if t.pnl_pct <= 0]
    gross_win = sum(t.pnl_pct for t in wins)
    gross_loss = -sum(t.pnl_pct for t in losses)
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for t in trades:
        equity += t.pnl_pct
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    r_stats = r_summary([t.r_mult for t in trades])
    return {
        "n": len(trades),
        "long_n": sum(1 for t in trades if t.direction == "long"),
        "win_rate": len(wins) / len(trades) * 100,
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (-gross_loss / len(losses)) if losses else 0.0,
        "total": sum(t.pnl_pct for t in trades),
        "pf": (gross_win / gross_loss) if gross_loss > 0 else float("inf"),
        "max_dd": max_dd,
        "avg_hold": sum(t.hold_bars for t in trades) / len(trades),
        **r_stats,
    }


def r_summary(rs: list[float | None]) -> dict:
    """R 口径汇总：均值/标准差/t 值/累计/集中度（MEMORY 八点五的核心口径）。

    t = mean / (sd/√n)。厚尾系统请再按"有效样本（尾部事件数）"复算一遍：
    见 concentration()——若 top20 占比 >90%，真实自由度远小于 n。
    """
    vals = [float(x) for x in rs if x is not None]
    n = len(vals)
    if n == 0:
        return {"r_n": 0, "r_mean": None, "r_sd": None, "r_t": None,
                "r_total": None, "top20_share": None}
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / n
    sd = var ** 0.5
    t = mean / (sd / (n ** 0.5)) if sd > 0 else None
    top = sum(sorted(vals, reverse=True)[:20])
    total = sum(vals)
    return {
        "r_n": n,
        "r_mean": mean,
        "r_sd": sd,
        "r_t": t,
        "r_total": total,
        "top20_share": (top / total * 100.0) if total > 0 else None,
    }


def _quantile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    k = min(int(q * (len(s) - 1)), len(s) - 1)
    return s[k]


def print_report(cfg: NS, trades: list[Trade]) -> None:
    s = summarize(trades)
    if s["n"] == 0:
        print("回放结束：区间内没有产生任何交易（可能是阈值过严或行情不匹配）")
        return
    margin = cfg.risk.margin_per_trade_usdt
    reason_dist: dict[str, int] = {}
    for t in trades:
        reason_dist[t.reason] = reason_dist.get(t.reason, 0) + 1
    print("===== 回测统计（每笔保证金口径，已扣双边手续费）=====")
    print(f"交易笔数: {s['n']}（多 {s['long_n']} / 空 {s['n'] - s['long_n']}）"
          f"| 平均持仓 {s['avg_hold']:.1f} 根 4H")
    print(f"胜率: {s['win_rate']:.1f}% | 平均盈利 {s['avg_win']:+.2f}% | 平均亏损 {s['avg_loss']:+.2f}%")
    print(f"累计盈亏: {s['total']:+.1f}%（每笔按 {margin}U 保证金计，约 {s['total'] * margin / 100:+.0f} USDT）"
          f"| 盈亏比(总): {s['pf']:.2f}")
    print(f"最大回撤（逐笔累加口径）: {s['max_dd']:.1f}%")
    print("出场分布: " + "，".join(f"{k}×{v}" for k, v in
                                   sorted(reason_dist.items(), key=lambda x: -x[1])))

    # ---- 多空分组对照（验证空头侧是否与多头同等有效）----
    for d in ("long", "short"):
        sub = [t for t in trades if t.direction == d]
        if not sub:
            continue
        ss = summarize(sub)
        pf = ss["pf"] if ss["pf"] != float("inf") else 99.0
        print(f"  {'多头' if d == 'long' else '空头'}: {ss['n']} 笔 | 胜率 {ss['win_rate']:.1f}%"
              f" | 总 {ss['total']:+.1f}% | PF {pf:.2f} | 均持仓 {ss['avg_hold']:.1f} 根")

    # ---- 资金费影响 ----
    fund_total = sum(t.funding_pct for t in trades)
    net_total = sum(t.pnl_net for t in trades)
    if fund_total > 0:
        print(f"资金费（近似 0.01%/8h 全额计提）: 合计 -{fund_total:.1f}% | "
              f"净盈亏（含资金费）: {net_total:+.1f}% vs 毛 {s['total']:+.1f}%")

    # ---- R 口径（研究推荐口径：1R = 真实止损距离×杠杆，已剥离波动率）----
    if s.get("r_n"):
        print(f"R 口径: 均值 {s['r_mean']:+.4f}R/笔 | 标准差 {s['r_sd']:.3f}R | "
              f"t={s['r_t']:.2f}（n={s['r_n']}）| 累计 {s['r_total']:+.1f}R")
        if s.get("top20_share") is not None:
            warn = ("  ⚠️ 厚尾警告：有效样本≈20，t 值须按 20 复算，"
                    "不能按 n 复算（MEMORY 八点五 8.5.8）"
                    if s["top20_share"] > 90 else "")
            print(f"  收益集中度：最好 20 笔占总 R 的 {s['top20_share']:.1f}%{warn}")

    # ---- MFE 分位数（短线止盈定价依据）----
    m2 = [t.mfe2_pct for t in trades if t.mfe2_pct is not None]
    m3 = [t.mfe3_pct for t in trades if t.mfe3_pct is not None]
    if m2:
        q = [25, 50, 70, 85]
        print(f"入场后2根内最大有利偏移%: " + " ".join(
            f"p{v}={_quantile(m2, v / 100):.2f}" for v in q))
        print(f"入场后3根内最大有利偏移%: " + " ".join(
            f"p{v}={_quantile(m3, v / 100):.2f}" for v in q if m3))

    # ---- 持仓期最大逆向偏移（MAE）与强平概率：回答"持仓短是否就碰不到强平" ----
    mae = [t.mae_pct for t in trades if t.mae_pct is not None]
    if mae:
        print("持仓期最大逆向偏移%: " + " ".join(
            f"p{v}={_quantile(mae, v / 100):.1f}" for v in (50, 75, 90, 95)))
        for L in (5, 10, 20, 50):
            liq_line = 100.0 / L - 0.5      # 强平距离≈100/L−维持保证金0.5%
            hit = sum(1 for v in mae if v >= liq_line)
            print(f"  {L}x 强平线≈{liq_line:.1f}%逆向 → 持仓期内先于止损/止盈被强平: "
                  f"{hit}/{len(mae)} = {hit / len(mae) * 100:.0f}%")

    # ---- BTC 上下文分组（同向/反向/中性）----
    aligned = [t for t in trades if t.btc_hist_sign is not None
               and ((t.direction == "long" and t.btc_hist_sign > 0)
                    or (t.direction == "short" and t.btc_hist_sign < 0))]
    against = [t for t in trades if t.btc_hist_sign is not None
               and ((t.direction == "long" and t.btc_hist_sign < 0)
                    or (t.direction == "short" and t.btc_hist_sign > 0))]
    if aligned and against:
        sa, sg = summarize(aligned), summarize(against)
        print(f"BTC柱同向: {sa['n']} 笔 均{sa['total'] / sa['n']:+.2f}%/笔 胜率{sa['win_rate']:.0f}% | "
              f"BTC柱反向: {sg['n']} 笔 均{sg['total'] / sg['n']:+.2f}%/笔 胜率{sg['win_rate']:.0f}%")

    print()
    print("最近 15 笔：")
    print(f"  {'时间':<12}{'合约':<20}{'方向':<6}{'入场':>12}{'出场':>12}{'持仓':>5}{'盈亏%':>8}  原因")
    for t in trades[-15:]:
        print(f"  {fmt_day(t.entry_ts):<12}{t.inst_id:<20}{t.direction:<6}"
              f"{t.entry_px:>12.6g}{t.exit_px:>12.6g}{t.hold_bars:>5}{t.pnl_pct:>+8.2f}  {t.reason}")


def write_trades_csv(path: Path, trades: list[Trade]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["inst_id", "direction", "entry_time", "entry_px", "exit_time",
                    "exit_px", "hold_bars", "pnl_pct_margin", "reason"])
        for t in trades:
            w.writerow([t.inst_id, t.direction, fmt_full(t.entry_ts), t.entry_px,
                        fmt_full(t.exit_ts), t.exit_px, t.hold_bars,
                        round(t.pnl_pct, 4), t.reason])


# ---------------- 研究库 ----------------

_RESEARCH_COLS = [
    ("mfe2_pct", "REAL"), ("mfe3_pct", "REAL"), ("btc_chg24_pct", "REAL"),
    ("btc_hist_sign", "INTEGER"), ("funding_pct", "REAL"), ("pnl_net", "REAL"),
    ("hold_bars", "INTEGER"), ("dif_slope", "REAL"), ("mae_pct", "REAL"),
    # P1：R 口径（研究推荐口径，剥离波动率）
    ("r_unit_pct", "REAL"), ("r_mult", "REAL"),
    # P0：扫描轮次上下文（修选择偏差 / 拥挤度因子 / pick_best_only 评估）
    ("round_ts", "INTEGER"), ("round_pool_n", "INTEGER"), ("round_pass_n", "INTEGER"),
    ("round_same_side_n", "INTEGER"), ("rank_in_round", "INTEGER"),
    ("selection_mode", "TEXT"), ("selected", "INTEGER"), ("reject_reason", "TEXT"),
]

# 与 _RESEARCH_COLS 保持同步：改列名必须同时改这里和下面的 VALUES 占位符数量
_INSERT_SQL = """INSERT INTO signals (
    ts, inst_id, direction, bar_index, entry_px, sl_px, tp_px, exit_px, exit_ts,
    exit_reason, pnl_pct, atr_pct, hist_over_atr, turnover_usdt, dif_slope, score,
    window_days, mfe2_pct, mfe3_pct, btc_chg24_pct, btc_hist_sign, funding_pct,
    pnl_net, hold_bars, mae_pct, r_unit_pct, r_mult, round_ts, round_pool_n,
    round_pass_n, round_same_side_n, rank_in_round, selection_mode, selected,
    reject_reason)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def _research_row(t: Trade, window_days: int) -> tuple:
    """把一笔交易（或一条未成交信号）摊平成 signals 表的一行。"""
    return (
        fmt_full(t.entry_ts), t.inst_id, t.direction, t.bar_index,
        t.entry_px, t.sl_px, t.tp_px,
        (t.exit_px if t.exit_px else None),
        (fmt_full(t.exit_ts) if t.exit_ts else None), t.reason,
        round(t.pnl_net, 4), round(t.atr_pct, 4),
        (round(t.hist_over_atr, 4) if t.hist_over_atr is not None else None),
        round(t.turnover, 0), None, round(t.score, 1), window_days,
        t.mfe2_pct, t.mfe3_pct,
        (round(t.btc_chg24, 3) if t.btc_chg24 is not None else None),
        t.btc_hist_sign, t.funding_pct, round(t.pnl_net, 4), t.hold_bars,
        t.mae_pct, t.r_unit_pct, t.r_mult,
        (t.round_ts or None), (t.round_pool_n or None), (t.round_pass_n or None),
        (t.round_same_side_n or None), (t.rank_in_round or None),
        (t.selection_mode or None), t.selected, (t.reject_reason or None),
    )


def write_research_db(cfg: NS, trades: list[Trade], window_days: int,
                      rejected: list[Trade] | None = None) -> int:
    """把回测逐笔记录写入 state/research.db 的 signals 表。

    - 同一 window_days 重复跑会先清空旧记录再写入（可复现，不累积重复样本）。
    - rejected：通过入场条件但没抢到仓位的信号（selected=0），用于修选择偏差。
      它们没有盈亏，只贡献"本轮候选结构"信息（评分名次、同向数、池子大小）。
    """
    import sqlite3

    db_path = Path(cfg._root) / "state" / "research.db"
    con = sqlite3.connect(db_path)
    try:
        for col, typ in _RESEARCH_COLS:
            try:
                con.execute(f"ALTER TABLE signals ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:
                pass  # 列已存在
        con.execute("DELETE FROM signals WHERE window_days = ?", (window_days,))
        rows = [_research_row(t, window_days) for t in trades]
        rows += [_research_row(t, window_days) for t in (rejected or [])]
        con.executemany(_INSERT_SQL, rows)
        con.commit()
        return len(rows)
    finally:
        con.close()


def apply_variant(cfg: NS, changes: dict) -> NS:
    c = copy.deepcopy(cfg)
    for path, value in changes.items():
        section, key = path.split(".", 1)
        c[section][key] = value
    return c


def run_backtest(cfg: NS, days: int, max_symbols: int, logger,
                 research: bool = False, selection_mode: str = "sequential",
                 record_rejected: bool = False) -> int:
    sel_desc = "按评分排序（镜像实盘 pick_best_only）" if selection_mode == "score" \
        else "顺序占位（历史口径，非实盘行为）"
    print(f"== 历史回放回测 ==  周期 {cfg.general.bar} | 最近 {days} 天 | "
          f"单笔 {cfg.risk.margin_per_trade_usdt}U × {cfg.risk.leverage}x | "
          f"最多 {cfg.risk.max_positions} 仓 | 止损 {cfg.risk.atr_mult_sl}×ATR | "
          f"选币 {sel_desc}")
    try:
        symbols, replay_ts, btc_ctx = fetch_dataset(cfg, days, max_symbols, logger)
    except RuntimeError as e:
        print(f"❌ {e}")
        return 2
    trades, rejected = replay(cfg, symbols, replay_ts, btc_ctx,
                              selection_mode=selection_mode,
                              record_rejected=record_rejected)
    print()
    print_report(cfg, trades)
    if rejected:
        print(f"\n未成交候选：{len(rejected)} 条（通过入场条件但没抢到仓位，"
              f"按评分名次 best={(min(x.rank_in_round for x in rejected) if rejected else 0)}）")
    if research:
        n = write_research_db(cfg, trades, window_days=days, rejected=rejected)
        print(f"\n🔬 研究模式：{n} 条已写入 state/research.db（window_days={days}；"
              f"成交 {len(trades)} + 未成交 {len(rejected)}；含 R 口径/轮次上下文/MFE/BTC）")
    if trades:
        out = Path(cfg._root) / "logs" / "backtest_trades.csv"
        write_trades_csv(out, trades)
        print()
        print(f"逐笔明细已写入: {out}")
    print("⚠️ 回测结果仅供参考：假设了理想成交、无滑点（资金费已按近似值计提），且币池有幸存者偏差。")
    return 0


def run_sweep(cfg: NS, days: int, max_symbols: int, logger) -> int:
    print(f"== 参数扫描 ==  周期 {cfg.general.bar} | 最近 {days} 天 | "
          f"单笔 {cfg.risk.margin_per_trade_usdt}U × {cfg.risk.leverage}x")
    try:
        symbols, replay_ts, btc_ctx = fetch_dataset(cfg, days, max_symbols, logger)
    except RuntimeError as e:
        print(f"❌ {e}")
        return 2

    results: list[tuple[str, dict, list[Trade]]] = []
    total = len(SWEEP_VARIANTS)
    for i, (name, changes) in enumerate(SWEEP_VARIANTS, 1):
        # "_selection" 是保留键（选币模式），不写入配置
        sel = str(changes.get("_selection", "sequential"))
        cfg_changes = {k: v for k, v in changes.items() if not k.startswith("_")}
        variant_cfg = apply_variant(cfg, cfg_changes)
        print(f"[{i}/{total}] 回放：{name}…", flush=True)
        trades, _ = replay(variant_cfg, symbols, replay_ts, btc_ctx, selection_mode=sel)
        results.append((name, summarize(trades), trades))

    results.sort(key=lambda x: -(x[1].get("total") or 0))
    print()
    print("===== 参数扫描结果（按累计盈亏排序，保证金口径，已扣手续费）=====")
    print(f"  {'参数组合':<32}{'笔数':>5}{'多/空':>8}{'胜率%':>7}{'总盈亏%':>9}"
          f"{'盈亏比':>7}{'回撤%':>7}{'均持仓':>7}{'R/笔':>7}{'t(R)':>6}")
    for name, s, _ in results:
        if not s.get("n"):
            print(f"  {name:<32}{'0':>5}  （无交易）")
            continue
        pf = s["pf"] if s["pf"] != float("inf") else 99.0
        r_mean = s.get("r_mean")
        r_t = s.get("r_t")
        print(f"  {name:<32}{s['n']:>5}"
              f"{str(s['long_n']) + '/' + str(s['n'] - s['long_n']):>8}"
              f"{s['win_rate']:>7.1f}{s['total']:>+9.1f}"
              f"{pf:>7.2f}{s['max_dd']:>7.1f}{s['avg_hold']:>7.1f}"
              f"{(f'{r_mean:+.3f}' if r_mean is not None else '-'):>7}"
              f"{(f'{r_t:.2f}' if r_t is not None else '-'):>6}")
    print("  排序仍按「总盈亏%」——那是带杠杆的绝对口径；决策请优先看 R/笔 与 t(R)，"
          "它们已剥离波动率（MEMORY 八点五）。")

    best_name, _, best_trades = results[0]
    if best_trades:
        out = Path(cfg._root) / "logs" / "backtest_best_trades.csv"
        write_trades_csv(out, best_trades)
        print()
        print(f"最优组合【{best_name}】逐笔明细已写入: {out}")
        print("提示：把最优组合的参数抄进 config.toml 对应项即可生效。")
    print("⚠️ 扫描结果存在过拟合风险：样本有限，建议挑选「逻辑上也讲得通」的组合，并用模拟盘复核。")
    return 0


def fmt_day(ts: int) -> str:
    return datetime.fromtimestamp(ts / 1000).strftime("%m-%d %H:%M")


def fmt_full(ts: int) -> str:
    return datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d %H:%M")


def print_indicators(cfg: NS, inst_id: str, bars_n: int, logger) -> int:
    """打印最近几根 K 线的指标数值，用于与 OKX 图表人工对照。"""
    client = OkxClient(proxy=cfg.general.proxy, demo=(cfg.general.env == "demo"), logger=logger)
    if not client.ping():
        print("❌ 无法连接 OKX（检查代理）")
        return 2
    st = cfg.strategy
    bars = fetch_symbol_bars(client, inst_id, cfg.general.bar, 200)
    closes = [b.close for b in bars]
    highs = [b.high for b in bars]
    lows = [b.low for b in bars]
    macd = ind.compute_macd(closes, st.macd_fast, st.macd_slow, st.macd_signal)
    atrs = ind.atr(highs, lows, closes, st.atr_period)
    print(f"{inst_id} 最近 {bars_n} 根已收盘 4H K 线（标准 MACD 12/26/9 口径）：")
    print(f"  {'收盘时间':<14}{'收盘价':>12}{'DIF':>12}{'DEA':>12}{'柱(HIST)':>12}"
          f"{'柱第几根':>8}{'DIF斜率%':>9}{'通道p':>7}{'ATR':>10}")
    for k in range(len(bars) - bars_n, len(bars)):
        ts = bars[k].ts + market.BAR_MS[cfg.general.bar]
        dif, dea, hist = macd["dif"][k], macd["dea"][k], macd["hist"][k]
        run_l = ind.hist_run(macd["hist"][: k + 1], "long")
        run_s = ind.hist_run(macd["hist"][: k + 1], "short")
        run = run_l if run_l >= run_s else -run_s
        slope = ind.dif_slope(macd["dif"][: k + 1], closes[: k + 1],
                              st.dif_slope_window, st.dif_slope_mode, atrs[k])
        donch = ind.donchian_position(highs[: k + 1], lows[: k + 1], closes[k], st.donchian_n)
        p_str = f"{donch['p']:.2f}" if donch else "-"
        print(f"  {fmt_full(ts):<14}{bars[k].close:>12.6g}"
              f"{(f'{dif:.6g}' if dif is not None else '-'):>12}"
              f"{(f'{dea:.6g}' if dea is not None else '-'):>12}"
              f"{(f'{hist:.6g}' if hist is not None else '-'):>12}"
              f"{run:>8}"
              f"{(f'{slope:.3f}' if slope is not None else '-'):>9}"
              f"{p_str:>7}"
              f"{(f'{atrs[k]:.6g}' if atrs[k] is not None else '-'):>10}")
    print("说明：柱第几根=连续放大为正、连续缩短为负；可在 OKX App 的 4H 图上对照曲线形状。")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(prog="backtest", description="历史回放回测（与实盘同一套策略代码）")
    parser.add_argument("--days", type=int, default=45, help="回放最近多少天（默认 45）")
    parser.add_argument("--symbols", type=int, default=40,
                        help="币池数量上限（按当前成交额降序，默认 40）")
    parser.add_argument("--sweep", action="store_true",
                        help="参数扫描：抓一次数据，多组参数各回放一遍并对比")
    parser.add_argument("--indicators", metavar="INST_ID", default=None,
                        help="只打印某合约的指标数值（人工与图表对照），如 INJ-USDT-SWAP")
    parser.add_argument("--bars", type=int, default=8, help="--indicators 模式打印多少根（默认 8）")
    parser.add_argument("--research", action="store_true",
                        help="研究模式：逐笔写入 state/research.db（含 R 口径/轮次上下文/MFE/BTC）")
    parser.add_argument("--selection", choices=["sequential", "score"], default="sequential",
                        help="选币模式：sequential=顺序占位（历史口径，非实盘行为，默认）/ "
                             "score=按潜力评分排序（镜像实盘 pick_best_only）")
    parser.add_argument("--record-rejected", action="store_true",
                        help="研究模式附加项：把'通过入场条件但没抢到仓位'的信号也写库"
                             "（selected=0，无盈亏；修选择偏差用）")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    logger = logging.getLogger("backtest")
    if args.indicators:
        return print_indicators(cfg, args.indicators, args.bars, logger)
    if args.sweep:
        return run_sweep(cfg, args.days, args.symbols, logger)
    return run_backtest(cfg, args.days, args.symbols, logger,
                        research=args.research,
                        selection_mode=args.selection,
                        record_rejected=args.record_rejected)


if __name__ == "__main__":
    sys.exit(main())
