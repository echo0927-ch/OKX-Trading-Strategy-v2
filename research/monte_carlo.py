"""研究：给"选币"建一条随机基线，回答"评分到底有没有排序信息"。

方法（round-local 反事实）：
  1. 取一次数据，跑一遍回放，拿全每一轮的**全部通过候选**（含被挤掉的，record_rejected）。
  2. 对每个候选，单独模拟"如果当时选它，会怎么出场"（入场=下一根开盘，止损/止盈/出场信号
     与生产同一套 strategy.evaluate_exit，费用与资金费同 backtest 口径）。
     注意：这是"单笔孤立"的反事实，不含组合路径（冷却/占位）的连锁，属于已知简化。
  3. 于是每一轮都有一条候选 R 的横截面 → 随机选币的期望 = 该轮候选 R 的均值。
  4. 把真实选择（评分最高 / 成交额最高 / ATR 最高）放进这个横截面，看它落在第几分位。

判读：
  - 有排序信息 → 平均分位显著 > 50%
  - 无排序信息 → 平均分位在 50% 附近摆动

用法：
    .venv/bin/python -m research.monte_carlo --days 240 --rounds 10000
"""
from __future__ import annotations

import argparse
import logging
import pickle
import random
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median, stdev

from research.backtest_research import FUNDING_RATE_8H, TAKER_FEE, fetch_dataset, replay
from src import market, strategy
from src.config import load_config

CACHE = Path(__file__).parent / "cache"


def simulate_exit(cfg, sd, direction: str, signal_ts: int, sl: float | None, tp: float | None):
    """单笔孤立模拟：返回 (净盈亏%, R, 出场原因, 持仓根数)。

    注意：signal_ts 是信号 K 线；真实入场在**下一根开盘**（与 replay 一致）。
    """
    bar_ms = market.BAR_MS[cfg.general.bar]
    lev = cfg.risk.leverage
    i_sig = sd.index_by_ts.get(signal_ts)
    if i_sig is None or i_sig + 1 >= len(sd.bars):
        return None
    i0 = i_sig + 1
    entry_ts = sd.bars[i0].ts
    entry_px = sd.bars[i0].open
    if not entry_px or not sl:
        return None
    exit_px = exit_ts = None
    reason = ""
    for j in range(i0, len(sd.bars)):
        b = sd.bars[j]
        if direction == "long":
            if b.open <= sl:
                exit_px, reason = b.open, "止损(跳空)"
            elif b.low <= sl:
                exit_px, reason = sl, "止损"
            elif tp and b.high >= tp:
                exit_px, reason = tp, "止盈"
        else:
            if b.open >= sl:
                exit_px, reason = b.open, "止损(跳空)"
            elif b.high >= sl:
                exit_px, reason = sl, "止损"
            elif tp and b.low <= tp:
                exit_px, reason = tp, "止盈"
        if exit_px is not None:
            exit_ts = b.ts
            break
        held = max(1, (b.ts - entry_ts) // bar_ms)
        ex = strategy.evaluate_exit(direction, sd.candles[: j + 1], cfg, bars_held=held)
        if ex:
            exit_px, reason, exit_ts = b.close, ex["reason"], b.ts
            break
    if exit_px is None:
        return None  # 数据末尾仍未出场，剔除

    sign = 1.0 if direction == "long" else -1.0
    raw = (exit_px / entry_px - 1.0) * sign * lev * 100.0
    fee = 2 * TAKER_FEE * lev * 100.0
    held = max(1, (exit_ts - entry_ts) // bar_ms)
    funding = FUNDING_RATE_8H * (held / 2.0) * lev * 100.0
    net = raw - fee - funding
    dist = abs(entry_px - sl) / entry_px * 100.0
    r_unit = dist * lev if dist > 0 else None
    return (net, (net / r_unit if r_unit else None), reason, held)


def load_dataset(cfg, days: int, symbols_n: int, logger):
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / f"dataset_{days}d_{symbols_n}.pkl"
    if f.exists():
        with f.open("rb") as fh:
            print(f"读缓存 {f.name}")
            return pickle.load(fh)
    data = fetch_dataset(cfg, days, symbols_n, logger)
    with f.open("wb") as fh:
        pickle.dump(data, fh)
    return data


def pct_rank(vals: list[float], v: float) -> float:
    """v 在 vals 中的分位（0~100，越大越好）。"""
    below = sum(1 for x in vals if x < v)
    equal = sum(1 for x in vals if x == v)
    return (below + 0.5 * equal) / len(vals) * 100.0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="monte_carlo")
    ap.add_argument("--days", type=int, default=240)
    ap.add_argument("--symbols", type=int, default=40)
    ap.add_argument("--rounds", type=int, default=10000)
    ap.add_argument("--config", default=None)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.WARNING)
    cfg = load_config(args.config)
    logger = logging.getLogger("monte_carlo")
    symbols, replay_ts, btc_ctx = load_dataset(cfg, args.days, args.symbols, logger)

    trades, rejected = replay(cfg, symbols, replay_ts, btc_ctx, "sequential", True)
    print(f"窗口 {args.days} 天 | 币池 {len(symbols)} | 回合 {len(trades)} 笔成交 | "
          f"未成交候选 {len(rejected)}")

    # ---- 自检：模拟器必须能复现已成交笔的净盈亏，否则口径就是错的 ----
    diffs = []
    for t in trades:
        sd = symbols.get(t.inst_id)
        if not sd:
            continue
        out = simulate_exit(cfg, sd, t.direction, t.round_ts, t.sl_px, t.tp_px)
        if out:
            diffs.append(abs(out[0] - t.pnl_net))
    if diffs:
        print(f"【0】自检：{len(diffs)} 笔可复算，模拟净盈亏与回放差 "
              f"均值 {mean(diffs):.3f}pp / 最大 {max(diffs):.3f}pp"
              f"{'  ✅' if max(diffs) < 0.01 else '  ⚠️ 口径不一致'}")
    else:
        print("【0】自检：无可复算样本 ⚠️")

    # 每轮候选池：成交的 + 被挤掉的
    rounds: dict[int, list] = defaultdict(list)
    for t in list(trades) + list(rejected):
        rounds[t.round_ts].append(t)

    rows = []
    for ts, cands in rounds.items():
        if len(cands) < 2:
            continue
        scored = []
        for c in cands:
            sd = symbols.get(c.inst_id)
            if not sd:
                continue
            out = simulate_exit(cfg, sd, c.direction, ts, c.sl_px, c.tp_px)
            if not out or out[1] is None:
                continue
            net, r, reason, held = out
            scored.append({"inst": c.inst_id, "r": r, "net": net, "reason": reason,
                           "score": c.score, "turnover": c.turnover, "atr": c.atr_pct})
        if len(scored) < 2:
            continue
        rows.append({"ts": ts, "cands": scored})

    if not rows:
        print("没有够格的争议轮")
        return 0

    sizes = Counter(len(r["cands"]) for r in rows)
    print(f"\n【1】争议轮 {len(rows)} 轮 | 每轮候选数分布 "
          f"{dict(sorted(sizes.items()))}")

    arms = {"random": [], "score": [], "turnover": [], "atr": []}
    ranks = {"score": [], "turnover": [], "atr": []}
    deltas = {"score": [], "turnover": [], "atr": []}
    for row in rows:
        cs = row["cands"]
        rs = [c["r"] for c in cs]
        arms["random"].append(mean(rs))
        for key, field in (("score", "score"), ("turnover", "turnover"), ("atr", "atr")):
            best = max(cs, key=lambda c: c[field])
            arms[key].append(best["r"])
            ranks[key].append(pct_rank(rs, best["r"]))
            deltas[key].append(best["r"] - mean(rs))

    print("\n【2】平均分位（50% = 与随机无异；>50% 才有排序信息）")
    for key in ("score", "turnover", "atr"):
        rk = ranks[key]
        m = mean(rk)
        se = stdev(rk) / (len(rk) ** 0.5) if len(rk) > 1 else 0.0
        t = (m - 50) / se if se else 0.0
        print(f"  {key:<9} 平均分位 {m:5.1f}%  中位 {median(rk):5.1f}%  "
              f"t(vs 50%) {t:+5.2f}  n={len(rk)}")

    print("\n【3】相对随机基线的每轮差（配对，正=比随机均值更好）")
    for key in ("score", "turnover", "atr"):
        d = deltas[key]
        m, sd = mean(d), (stdev(d) if len(d) > 1 else 0.0)
        t = m / (sd / len(d) ** 0.5) if sd else 0.0
        wins = sum(1 for x in d if x > 0)
        print(f"  {key:<9} 均值 {m:+.3f}R  中位 {median(d):+.3f}R  t {t:+5.2f}  "
              f"优于随机 {wins}/{len(d)} = {wins / len(d) * 100:.0f}%")

    # 蒙特卡洛：每轮均匀随机抽一个候选
    rng = random.Random(20261115)
    totals = []
    for _ in range(args.rounds):
        totals.append(sum(rng.choice(r["cands"])["r"] for r in rows))
    totals.sort()

    def q(p):
        return totals[int(p / 100 * (len(totals) - 1))]

    print(f"\n【4】随机基线总 R 分布（{args.rounds} 次，每轮从候选里等概率抽 1 个）")
    print(f"  p5 {q(5):+7.1f}R | p25 {q(25):+7.1f}R | 中位 {q(50):+7.1f}R | "
          f"p75 {q(75):+7.1f}R | p95 {q(95):+7.1f}R")

    print("\n  各臂总 R 及其分位：")
    for key in ("score", "turnover", "atr"):
        tot = sum(arms[key])
        p = pct_rank(totals, tot)
        print(f"    {key:<9} {tot:+8.1f}R   分位 {p:5.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
