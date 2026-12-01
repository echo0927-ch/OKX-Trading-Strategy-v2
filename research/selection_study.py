"""研究：同一份数据上，「顺序占位」vs「按评分选币」的配对对照。

为什么用配对而不是比总量：
  两种模式只在「同一轮有 ≥2 个信号通过、但名额只有 1 个」的轮次上产生分歧。
  其余轮次两边每一笔完全相同，把它们的盈亏算进总量只会稀释差异、放大噪声。
  因此真正的信息量全部集中在「争议轮」（contested rounds）里。

输出：
  1) 每轮通过信号数分布（选币机制到底多常被触发）
  2) 争议轮的配对差：score 所选这一笔的 R − sequential 所选这一笔的 R
  3) 配对 t 值、胜率、中位数（厚尾下均值不可信时看中位数）
  4) 两种模式的聚合口径（总盈亏、均值、回撤）——只作为旁证

用法：
    .venv/bin/python -m research.selection_study --days 120 --symbols 40
"""
from __future__ import annotations

import argparse
import logging
import math
from collections import Counter
from statistics import mean, median, stdev

from research.backtest_research import fetch_dataset, replay
from src.config import load_config


def r_net(t) -> float | None:
    """净 R：用扣费+资金费后的 pnl_net 除以真实风险单位。"""
    if not t.r_unit_pct:
        return None
    return t.pnl_net / t.r_unit_pct


def index_rounds(trades) -> dict[int, object]:
    """每轮被选中成交的那一笔（selected=1）。"""
    return {t.round_ts: t for t in trades if getattr(t, "selected", 1) == 1}


def max_dd(trades) -> float:
    eq = peak = dd = 0.0
    for t in trades:
        eq += t.pnl_net
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return dd


def describe(trades) -> dict:
    rs = [r for r in (r_net(t) for t in trades) if r is not None]
    return {
        "n": len(trades),
        "total": sum(t.pnl_net for t in trades),
        "avg": mean([t.pnl_net for t in trades]) if trades else 0.0,
        "r_mean": mean(rs) if rs else 0.0,
        "r_median": median(rs) if rs else 0.0,
        "dd": max_dd(trades),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="selection_study",
                                 description="顺序占位 vs 按评分选币（配对对照）")
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--symbols", type=int, default=40)
    ap.add_argument("--config", default=None)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.WARNING)
    cfg = load_config(args.config)
    logger = logging.getLogger("selection_study")

    symbols, replay_ts, btc_ctx = fetch_dataset(cfg, args.days, args.symbols, logger)
    print(f"\n窗口 {args.days} 天 | 币池 {len(symbols)} | 回放 {len(replay_ts)} 根 | "
          f"单仓名额 {cfg.risk.max_positions}")

    # 两种模式都强制全扫，保证 round_pass_n 是真实通过数（否则 sequential 会提前 break 少记）
    seq_trades, _ = replay(cfg, symbols, replay_ts, btc_ctx, "sequential", True)
    sc_trades, _ = replay(cfg, symbols, replay_ts, btc_ctx, "score", True)

    # 每轮通过数分布：选币机制到底多常被触发
    pass_n = Counter()
    for t in seq_trades + sc_trades:
        if t.round_pass_n:
            pass_n[t.round_pass_n] += 1
    total_rounds = sum(pass_n.values())
    print("\n【1】每轮通过信号数分布（两模式合计）")
    for k in sorted(pass_n):
        print(f"  通过 {k} 个: {pass_n[k]:4d} 轮")
    multi = sum(v for k, v in pass_n.items() if k >= 2)
    print(f"  其中「有分歧空间」的轮次: {multi} / {total_rounds} "
          f"({multi / total_rounds * 100:.1f}%)" if total_rounds else "  无数据")

    # 配对
    a, b = index_rounds(seq_trades), index_rounds(sc_trades)
    common = sorted(set(a) & set(b))
    same, diffs, rows = 0, [], []
    for ts in common:
        ta, tb = a[ts], b[ts]
        if ta.round_pass_n < 2:
            continue
        if ta.inst_id == tb.inst_id:
            same += 1
            continue
        ra, rb = r_net(ta), r_net(tb)
        if ra is None or rb is None:
            continue
        diffs.append(rb - ra)
        rows.append((ts, ta.inst_id, ra, tb.inst_id, rb, rb - ra))

    print(f"\n【2】争议轮配对（同轮 ≥2 信号通过、且两模式确实选了不同的币）")
    print(f"  可配对轮次: {len(common)} | 争议轮: {len(diffs) + same} | "
          f"两边选同一个币: {same}")
    if not diffs:
        print("  ⚠️ 没有够格的配对样本，无法下结论（这本身就是一个结论）")
        return 0

    m, sd = mean(diffs), (stdev(diffs) if len(diffs) > 1 else 0.0)
    t = m / (sd / math.sqrt(len(diffs))) if sd else 0.0
    wins = sum(1 for d in diffs if d > 0)
    print(f"  有效配对: {len(diffs)} 笔 | 差(score−seq) 均值 {m:+.3f}R | "
          f"中位 {median(diffs):+.3f}R")
    print(f"  t = {t:+.2f} | score 更优 {wins}/{len(diffs)} = {wins / len(diffs) * 100:.0f}%")

    print("\n  逐轮明细（R 口径，正=score 更好）")
    for ts_ in rows:
        from datetime import datetime
        day = datetime.fromtimestamp(ts_[0] / 1000).strftime("%m-%d %H:%M")
        print(f"    {day}  seq {ts_[1]:<16}{ts_[2]:+6.2f}R   →   "
              f"score {ts_[3]:<16}{ts_[4]:+6.2f}R   Δ {ts_[5]:+6.2f}R")

    print("\n【3】聚合口径（旁证，不作决策依据）")
    for name, tr in (("sequential", seq_trades), ("score", sc_trades)):
        d = describe(tr)
        print(f"  {name:<11} n={d['n']:3d} 总{d['total']:+8.1f}% "
              f"均值{d['avg']:+6.2f}% R均值{d['r_mean']:+6.2f} 中位R{d['r_median']:+6.2f} "
              f"回撤{d['dd']:5.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
