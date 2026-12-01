"""历史回放回测：用与实盘完全相同的策略代码（strategy.evaluate_entry/evaluate_exit），
在真实历史 4H K 线上逐根重放信号并模拟成交，输出统计与逐笔记录。

用法：
    .venv/bin/python -m src.backtest --days 45                # 回放最近 45 天
    .venv/bin/python -m src.backtest --days 120 --symbols 30  # 更长样本
    .venv/bin/python -m src.backtest --days 120 --sweep       # 参数扫描（抓一次数据，多组参数各回放一遍）
    .venv/bin/python -m src.backtest --indicators INJ-USDT-SWAP  # 打印指标数值（人工与图表对照）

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

from . import indicators as ind
from . import market, strategy
from .config import NS, load_config
from .okx_client import OkxApiError, OkxClient

TAKER_FEE = 0.0005  # 单边手续费（taker）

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


def fetch_dataset(cfg: NS, days: int, max_symbols: int, logger):
    """抓取币池历史数据，返回 (symbols, replay_ts)。"""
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
    print(f"数据就绪：{len(symbols)} 个币，回放 {len(replay_ts)} 根 K 线 "
          f"（{fmt_day(replay_ts[0])} ~ {fmt_day(replay_ts[-1])}）")
    return symbols, replay_ts


# ---------------- 回放 ----------------

def replay(cfg: NS, symbols: dict[str, SymbolData], replay_ts: list[int]) -> list[Trade]:
    """在已抓取数据上回放组合逻辑（与实盘同一套策略代码），返回逐笔记录。"""
    bar_ms = market.BAR_MS[cfg.general.bar]
    positions: dict[str, dict] = {}
    pending: list[dict] = []
    cooldown: dict[str, int] = {}
    trades: list[Trade] = []
    lev = cfg.risk.leverage
    max_pos = int(cfg.risk.max_positions)
    fee_pct = 2 * TAKER_FEE * lev * 100

    def close_trade(inst: str, pos: dict, exit_px: float, exit_ts: int, reason: str) -> None:
        sign = 1.0 if pos["direction"] == "long" else -1.0
        raw = (exit_px / pos["entry"] - 1.0) * sign * lev * 100.0
        bars_held = max(1, (exit_ts - pos["entry_ts"]) // bar_ms)
        trades.append(Trade(inst, pos["direction"], pos["entry_ts"], pos["entry"],
                            exit_ts, exit_px, reason, raw - fee_pct, bars_held))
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
                                           "entry_ts": ts, "candle_ts": p["candle_ts"]}
        pending = still_pending

        # 2) 持仓：止损/止盈（盘中）与出场信号（收盘）
        for inst in list(positions):
            sd = symbols.get(inst)
            idx = sd.index_by_ts.get(ts) if sd else None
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
            ex = strategy.evaluate_exit(pos["direction"], sd.candles[: idx + 1], cfg,
                                        bars_held=bars_held)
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
        for c, direction in pool[: cfg.screen.scan_max_evaluate]:
            if len(positions) + len(pending) >= max_pos:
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
            pending.append({"inst_id": c.inst_id, "direction": direction,
                            "sl_price": sig["sl_price"], "tp_price": sig["tp_price"],
                            "candle_ts": ts})
    return trades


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
    }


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
    print(f"累计盈亏: {s['total']:+.1f}%（每笔按 {margin}U 保证金计）| 盈亏比(总): {s['pf']:.2f}")
    print(f"最大回撤（逐笔累加口径）: {s['max_dd']:.1f}%")
    print("出场分布: " + "，".join(f"{k}×{v}" for k, v in
                                   sorted(reason_dist.items(), key=lambda x: -x[1])))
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


def apply_variant(cfg: NS, changes: dict) -> NS:
    c = copy.deepcopy(cfg)
    for path, value in changes.items():
        section, key = path.split(".", 1)
        c[section][key] = value
    return c


def run_backtest(cfg: NS, days: int, max_symbols: int, logger) -> int:
    print(f"== 历史回放回测 ==  周期 {cfg.general.bar} | 最近 {days} 天 | "
          f"单笔 {cfg.risk.margin_per_trade_usdt}U × {cfg.risk.leverage}x | "
          f"最多 {cfg.risk.max_positions} 仓 | 止损 {cfg.risk.atr_mult_sl}×ATR")
    try:
        symbols, replay_ts = fetch_dataset(cfg, days, max_symbols, logger)
    except RuntimeError as e:
        print(f"❌ {e}")
        return 2
    trades = replay(cfg, symbols, replay_ts)
    print()
    print_report(cfg, trades)
    if trades:
        out = Path(cfg._root) / "logs" / "backtest_trades.csv"
        write_trades_csv(out, trades)
        print()
        print(f"逐笔明细已写入: {out}")
    print("⚠️ 回测结果仅供参考：假设了理想成交、无滑点/资金费，且币池有幸存者偏差。")
    return 0


def run_sweep(cfg: NS, days: int, max_symbols: int, logger) -> int:
    print(f"== 参数扫描 ==  周期 {cfg.general.bar} | 最近 {days} 天 | "
          f"单笔 {cfg.risk.margin_per_trade_usdt}U × {cfg.risk.leverage}x")
    try:
        symbols, replay_ts = fetch_dataset(cfg, days, max_symbols, logger)
    except RuntimeError as e:
        print(f"❌ {e}")
        return 2

    results: list[tuple[str, dict, list[Trade]]] = []
    for i, (name, changes) in enumerate(SWEEP_VARIANTS, 1):
        variant_cfg = apply_variant(cfg, changes)
        print(f"[{i}/{len(SWEEP_VARIANTS)}] 回放：{name} …", flush=True)
        trades = replay(variant_cfg, symbols, replay_ts)
        results.append((name, summarize(trades), trades))

    results.sort(key=lambda x: -(x[1].get("total") or 0))
    print()
    print("===== 参数扫描结果（按累计盈亏排序，保证金口径，已扣手续费）=====")
    print(f"  {'参数组合':<32}{'笔数':>5}{'多/空':>8}{'胜率%':>7}{'总盈亏%':>9}"
          f"{'盈亏比':>7}{'回撤%':>7}{'均持仓':>7}")
    for name, s, _ in results:
        if not s.get("n"):
            print(f"  {name:<32}{'0':>5}  （无交易）")
            continue
        pf = s["pf"] if s["pf"] != float("inf") else 99.0
        print(f"  {name:<32}{s['n']:>5}"
              f"{str(s['long_n']) + '/' + str(s['n'] - s['long_n']):>8}"
              f"{s['win_rate']:>7.1f}{s['total']:>+9.1f}"
              f"{pf:>7.2f}{s['max_dd']:>7.1f}{s['avg_hold']:>7.1f}")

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
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    logger = logging.getLogger("backtest")
    if args.indicators:
        return print_indicators(cfg, args.indicators, args.bars, logger)
    if args.sweep:
        return run_sweep(cfg, args.days, args.symbols, logger)
    return run_backtest(cfg, args.days, args.symbols, logger)


if __name__ == "__main__":
    sys.exit(main())
