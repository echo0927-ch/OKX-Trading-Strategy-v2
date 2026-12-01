#!/usr/bin/env python3
"""用户两条赚钱经验的实证检验（2026-11-29）。

用户原话（归纳）：
  ① "DIF 线在 MACD(DIF) 上面走势很强劲的，很好预测，势头强，不用担心局势一下逆转"
  ② "大涨之后就是大跌……下跌是肯定的，只要坚持在它临时上涨的时候不动摇"
  ③ "低胜率：察觉到不对赶紧跑；高收益：拿到了对的就拿住"

数据：research/cache/dataset_240d_40.pkl（240 天 × 40 币 × 4H，2026-02-20 ~ 11-13）。
口径：价格收益（未乘杠杆、未扣费），与影子评测一致。

用法：.venv/bin/python research/user_edge_test.py
"""
from __future__ import annotations

import copy
import pickle
import statistics as S
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from research.backtest_research import replay  # noqa: E402
from src import indicators as ind, strategy  # noqa: E402
from src.config import load_config  # noqa: E402

BAR = 14_400_000
HIST_MIN = 120          # 指标预热


def pct(xs, pred) -> float:
    return sum(1 for x in xs if pred(x)) / len(xs) * 100 if xs else float("nan")


def summ(xs) -> str:
    if not xs:
        return "n=0"
    return (f"n={len(xs):>5} 均值{S.mean(xs):+6.2f}% 中位{S.median(xs):+6.2f}% "
            f"P(负){pct(xs, lambda x: x < 0):3.0f}% P(<-15%){pct(xs, lambda x: x < -15):3.0f}% "
            f"P(>+15%){pct(xs, lambda x: x > 15):3.0f}%")


def pf(rows) -> str:
    w = sum(r for r in rows if r > 0)
    l = sum(r for r in rows if r <= 0)
    return f"{(w / abs(l)) if l else float('inf'):.2f}"


def part1(symbols) -> None:
    print("=" * 110)
    print("【一】无条件横截面：所有币 × 所有已收盘柱（不看策略信号，只看'当下的状态'之后发生了什么）")
    print("=" * 110)

    # ---------- ① 动量强度（DIF-DEA 的扩散 / ATR）× 之后 1~6 根 ----------
    buckets_up: dict[str, dict] = defaultdict(lambda: {"fwd": defaultdict(list), "mae": [], "mfe": []})
    buckets_dn: dict[str, dict] = defaultdict(lambda: {"fwd": defaultdict(list), "mae": [], "mfe": []})
    edges = [(0, 0.25, "|扩散|<0.25 弱"), (0.25, 0.5, "0.25~0.5 中"), (0.5, 1.0, "0.5~1.0 强"), (1.0, 99, "≥1.0 极强")]
    for inst, sd in symbols.items():
        c = sd.candles
        closes = [x.close for x in c]
        highs = [x.high for x in c]
        lows = [x.low for x in c]
        macd = ind.compute_macd(closes, 12, 26, 9)
        atr = ind.atr(highs, lows, closes, 14)
        dif, dea = macd["dif"], macd["dea"]
        for i in range(HIST_MIN, len(c) - 6):
            if atr[i] is None or atr[i] <= 0 or dif[i] is None or dea[i] is None:
                continue
            spread = (dif[i] - dea[i]) / atr[i]
            b = buckets_up if spread > 0 else buckets_dn
            key = next(lab for lo, hi, lab in edges if lo <= abs(spread) < hi)
            sign = 1 if spread > 0 else -1
            for k in (1, 2, 3, 6):
                b[key]["fwd"][k].append((closes[i + k] / closes[i] - 1) * 100 * sign)
            if spread > 0:
                b[key]["mae"].append((min(lows[i + 1:i + 7]) / closes[i] - 1) * 100 / (atr[i] / closes[i] * 100))
                b[key]["mfe"].append((max(highs[i + 1:i + 7]) / closes[i] - 1) * 100 / (atr[i] / closes[i] * 100))
            else:
                b[key]["mae"].append((1 - max(highs[i + 1:i + 7]) / closes[i]) * 100 / (atr[i] / closes[i] * 100))
                b[key]["mfe"].append((1 - min(lows[i + 1:i + 7]) / closes[i]) * 100 / (atr[i] / closes[i] * 100))
    print("\n-- ① 动量强度 × 之后走势（'顺势'方向计收益：上行状态算做多收益，下行状态算做空收益）--")
    print("   MAE/MFE 单位 = ATR；'止损命中' = 6 根内最大不利波动 ≥ 1.5 ATR（策略止损距离）")
    for name, bk in (("上行（DIF>DEA）→ 看做多", buckets_up), ("下行（DIF<DEA）→ 看做空", buckets_dn)):
        print(f"  {name}")
        for _, _, lab in edges:
            d = bk.get(lab)
            if not d or not d["fwd"][3]:
                continue
            print(f"    {lab:<14} 3根后 {summ(d['fwd'][3])}")
            print(f"    {'':<14} 6根后 {summ(d['fwd'][6])}")
            print(f"    {'':<14} 6根内 MAE 中位 {S.median(d['mae']):+.2f} ATR | MFE 中位 {S.median(d['mfe']):+.2f} ATR | "
                  f"止损命中 {pct(d['mae'], lambda x: x >= 1.5):.0f}% | 盈亏比(中位MFE/中位MAE) {S.median(d['mfe']) / S.median(d['mae']):.2f}")

    # ---------- ② 过去 7 天涨幅 × 之后 1/3/7 天 ----------
    pk: dict[str, dict] = defaultdict(lambda: defaultdict(list))
    redges = [(-1e9, -40, "≤-40%"), (-40, -25, "-40~-25"), (-25, -12, "-25~-12"), (-12, -4, "-12~-4"),
              (-4, 4, "-4~+4"), (4, 12, "+4~+12"), (12, 25, "+12~+25"), (25, 40, "+25~+40"), (40, 1e9, "≥+40%")]
    for inst, sd in symbols.items():
        closes = [x.close for x in sd.candles]
        for i in range(HIST_MIN, len(closes) - 42):
            p7 = (closes[i] / closes[i - 42] - 1) * 100
            key = next(lab for lo, hi, lab in redges if lo <= p7 < hi)
            for k, lab in ((6, "1天"), (18, "3天"), (42, "7天")):
                pk[key][lab].append((closes[i + k] / closes[i] - 1) * 100)
    print("\n-- ② 过去 7 天涨幅 × 之后的涨跌（'大涨之后必有大跌'？）--")
    for _, _, key in redges:
        d = pk.get(key)
        if not d or not d["7天"]:
            continue
        print(f"    过去7天 {key:<9} | 之后1天 {summ(d['1天'])}")
        print(f"    {'':<15} | 之后3天 {summ(d['3天'])}")
        print(f"    {'':<15} | 之后7天 {summ(d['7天'])}")

    # ---------- ③ 单根大波动之后的下一根：跌势是否比涨势更"连续" ----------
    print("\n-- ③ 一根 4H 大波动之后的下一根（'跌起来更确定'？）--")
    for thr in (5, 8):
        dn_next, up_next, dn_next2, up_next2 = [], [], [], []
        for inst, sd in symbols.items():
            closes = [x.close for x in sd.candles]
            for i in range(HIST_MIN, len(closes) - 2):
                r = (closes[i] / closes[i - 1] - 1) * 100
                if r <= -thr:
                    dn_next.append((closes[i + 1] / closes[i] - 1) * 100)
                    dn_next2.append((closes[i + 2] / closes[i] - 1) * 100)
                elif r >= thr:
                    up_next.append((closes[i + 1] / closes[i] - 1) * 100)
                    up_next2.append((closes[i + 2] / closes[i] - 1) * 100)
        print(f"    大跌根(≤-{thr}%) n={len(dn_next):>4}: 下一根 均{S.mean(dn_next):+.2f}% 继续跌{pct(dn_next, lambda x: x < 0):.0f}% 再跌≥{thr}%:{pct(dn_next, lambda x: x <= -thr):.0f}% | 两根合计 均{S.mean(dn_next2):+.2f}%")
        print(f"    大涨根(≥+{thr}%) n={len(up_next):>4}: 下一根 均{S.mean(up_next):+.2f}% 继续涨{pct(up_next, lambda x: x > 0):.0f}% 再涨≥{thr}%:{pct(up_next, lambda x: x >= thr):.0f}% | 两根合计 均{S.mean(up_next2):+.2f}%")


def simulate_exit(candles, entry_idx, direction, sl, mode, cfg_x) -> dict | None:
    """在已知入场上跑不同出场规则。mode: 'dif2' | 'trail10' | 'asym'。返回收益%与根数。"""
    sign = 1.0 if direction == "long" else -1.0
    entry = candles[entry_idx].open
    for j in range(entry_idx, min(entry_idx + 60, len(candles))):   # 最长 10 天
        b = candles[j]
        if j > entry_idx:
            if direction == "long" and b.low <= sl:
                return {"ret": (min(b.open, sl) / entry - 1) * 100, "bars": j - entry_idx, "why": "止损"}
            if direction == "short" and b.high >= sl:
                return {"ret": (1 - max(b.open, sl) / entry) * 100, "bars": j - entry_idx, "why": "止损"}
        if j == entry_idx:
            continue
        pnl = (b.close / entry - 1) * sign * 100
        if mode == "quick_notp":                      # 现行快出规则，但不设止盈（拆出止盈的作用）
            ex = strategy.evaluate_exit(direction, candles[: j + 1], cfg, bars_held=j - entry_idx)
            if ex:
                return {"ret": pnl, "bars": j - entry_idx, "why": "无止盈·" + ex["reason"]}
        elif mode == "dif2":
            ex = strategy.evaluate_exit(direction, candles[: j + 1], cfg_x, bars_held=j - entry_idx)
            if ex:
                return {"ret": pnl, "bars": j - entry_idx, "why": "DIF拐头2根" if "DIF" in ex["reason"] else ex["reason"]}
        elif mode == "trail10":
            win = candles[max(0, j - 10): j]
            if direction == "long" and b.close < min(x.low for x in win):
                return {"ret": pnl, "bars": j - entry_idx, "why": "跌破10根低点"}
            if direction == "short" and b.close > max(x.high for x in win):
                return {"ret": pnl, "bars": j - entry_idx, "why": "突破10根高点"}
        elif mode in ("asym", "asym_time"):
            if pnl < 0:
                ex = strategy.evaluate_exit(direction, candles[: j + 1], cfg, bars_held=j - entry_idx)
                if ex:
                    return {"ret": pnl, "bars": j - entry_idx, "why": "浮亏中:" + ex["reason"]}
            else:
                win = candles[max(0, j - 10): j]
                if direction == "long" and b.close < min(x.low for x in win):
                    return {"ret": pnl, "bars": j - entry_idx, "why": "浮盈中跌破10根低点"}
                if direction == "short" and b.close > max(x.high for x in win):
                    return {"ret": pnl, "bars": j - entry_idx, "why": "浮盈中突破10根高点"}
                if mode == "asym_time" and j - entry_idx >= 6 and pnl < 1.0:
                    return {"ret": pnl, "bars": j - entry_idx, "why": "6根未涨到+1%·时间止损"}
        if j == min(entry_idx + 59, len(candles) - 1):
            return {"ret": pnl, "bars": j - entry_idx, "why": "到期"}
    return None


def part2(symbols, replay_ts, btc_ctx) -> None:
    print("\n" + "=" * 110)
    print("【二】策略自己的交易（240 天回放，当前配置）：方向 / 入场前的涨幅 / 入场时动量 / 出场规则对照")
    print("=" * 110)
    trades, _ = replay(cfg, symbols, replay_ts, btc_ctx)
    print(f"回放成交 {len(trades)} 笔（价格口径）")

    def tret(t): return (t.exit_px / t.entry_px - 1) * (1 if t.direction == "long" else -1) * 100

    def line(lab, rows):
        rs = [tret(t) for t in rows]
        if not rs:
            print(f"    {lab:<34} n=0")
            return
        w = [x for x in rs if x > 0]
        top = sorted(rs, reverse=True)[: max(1, len(rs) // 10)]
        print(f"    {lab:<34} n={len(rs):>3} 胜率{len(w) / len(rs) * 100:3.0f}% 均{S.mean(rs):+5.2f}% 合{sum(rs):+7.1f}% "
              f"PF{pf(rs):>5} 持仓中位{S.median([t.hold_bars for t in rows]):.0f}根 | 前10%大单贡献 {sum(top):+.1f}% | 最大单亏 {min(rs):+.1f}%")

    print("\n-- ②-a 方向 × 时间段 --")
    half = sorted(t.entry_ts for t in trades)[len(trades) // 2]
    for d, name in (("long", "多"), ("short", "空")):
        rows = [t for t in trades if t.direction == d]
        line(f"{name}单 全部", rows)
        line(f"  └ 前半段", [t for t in rows if t.entry_ts < half])
        line(f"  └ 后半段", [t for t in rows if t.entry_ts >= half])
    line("全部", trades)

    print("\n-- ②-b 入场前 7 天涨幅 × 方向（'抓大跌'是不是策略也在做的事？）--")
    redges = [(-1e9, -10, "前7天 ≤-10%"), (-10, 10, "前7天 -10~+10%"), (10, 30, "前7天 +10~+30%"), (30, 1e9, "前7天 ≥+30%")]
    for d, name in (("long", "多"), ("short", "空")):
        for lo, hi, lab in redges:
            rows = []
            for t in trades:
                if t.direction != d:
                    continue
                sd = symbols[t.inst_id]
                i = sd.index_by_ts.get(t.entry_ts)
                if i is None or i - 42 < 0:
                    continue
                p7 = (sd.candles[i - 1].close / sd.candles[i - 43].close - 1) * 100
                if lo <= p7 < hi:
                    rows.append(t)
            line(f"{name} · {lab}", rows)

    print("\n-- ②-c 入场时动量强度（柱体/ATR，越高越'强'）× 方向 --")
    for d, name in (("long", "多"), ("short", "空")):
        for lo, hi, lab in ((0, 0.15, "|柱|/ATR<0.15"), (0.15, 0.3, "0.15~0.3"), (0.3, 0.5, "0.3~0.5"), (0.5, 9, "≥0.5")):
            rows = [t for t in trades if t.direction == d and t.hist_over_atr is not None and lo <= abs(t.hist_over_atr) < hi]
            line(f"{name} · {lab}", rows)

    print("\n-- ③ 出场规则对照（同一批入场，只换出场；止损都是原信号止损 1.5×ATR，都不设止盈，最长 10 天）--")
    cfg_x = copy.deepcopy(cfg)
    cfg_x.strategy["exit_hist_shrink_bars"] = 10 ** 6   # 关掉'柱缩1根'
    cfg_x.strategy["exit_dif_turn_bars"] = 2
    cfg_x.strategy["max_hold_bars"] = 0
    variants = {"V0 现行(柱缩1根+止盈2ATR)": None, "V0b 柱缩1根·无止盈": "quick_notp",
                "V1 只看DIF拐头2根·无止盈": "dif2", "V2 10根极值追踪·无止盈": "trail10",
                "V3 浮亏快跑/浮盈追踪": "asym", "V4 V3+6根未涨到1%就走": "asym_time"}
    for lab, mode in variants.items():
        for d, name in (("long", "多"), ("short", "空")):
            rows, rets = [], []
            for t in trades:
                if t.direction != d:
                    continue
                if mode is None:
                    rets.append(tret(t)); rows.append(t)
                    continue
                sd = symbols[t.inst_id]
                i = sd.index_by_ts.get(t.entry_ts)
                if i is None or t.sl_px is None:
                    continue
                r = simulate_exit(sd.candles, i, d, t.sl_px, mode, cfg_x)
                if r:
                    rets.append(r["ret"]); rows.append(t)
            rs = rets
            if not rs:
                continue
            w = [x for x in rs if x > 0]
            top = sorted(rs, reverse=True)[: max(1, len(rs) // 10)]
            avg_bars = (S.mean([t.hold_bars for t in rows]) if mode is None else
                        S.mean([simulate_exit(symbols[t.inst_id].candles, symbols[t.inst_id].index_by_ts[t.entry_ts], d, t.sl_px, mode, cfg_x)["bars"] for t in rows]))
            print(f"    {lab:<26} {name} n={len(rs):>3} 胜率{len(w) / len(rs) * 100:3.0f}% 均{S.mean(rs):+5.2f}% 合{sum(rs):+7.1f}% "
                  f"PF{pf(rs):>5} 均持仓{avg_bars:4.1f}根 | 前10%贡献 {sum(top):+.1f}% | 最大单亏 {min(rs):+.1f}%")


def _asym_hook(time_stop: bool, strong_only: bool = False, strong_atr: float = 1.5,
                trail: int = 10, quick_bars: int = 3):
    """浮亏快跑（现行柱缩规则）/ 浮盈追踪（收盘跌破/突破近 trail 根极值）；time_stop=True 时加'6 根未涨到 +1% 就走'。
    strong_only=True（V5）：只有浮盈 ≥ strong_atr×ATR%（"势头强"）才切换成追踪；浮盈但不够强的，持有 ≥ quick_bars 根就走。"""
    def hook(inst, pos, sd, idx, ts, cfg_h):
        d = pos["direction"]
        b = sd.candles[idx]
        sign = 1.0 if d == "long" else -1.0
        pnl = (b.close / pos["entry"] - 1) * sign * 100
        held = max(1, (ts - pos["entry_ts"]) // BAR)
        if pnl < 0:
            return strategy.evaluate_exit(d, sd.candles[: idx + 1], cfg_h, bars_held=held)
        win = sd.candles[max(0, idx - trail): idx]
        if strong_only:
            strong = pnl >= strong_atr * float((pos.get("feat") or {}).get("atr_pct") or 5.0)
            if not strong:
                if held >= quick_bars:
                    return {"reason": "浮盈不够强·时间走", "candle_ts": b.ts, "close": b.close}
                return None
        if d == "long" and win and b.close < min(x.low for x in win):
            return {"reason": "浮盈中跌破10根低点", "candle_ts": b.ts, "close": b.close}
        if d == "short" and win and b.close > max(x.high for x in win):
            return {"reason": "浮盈中突破10根高点", "candle_ts": b.ts, "close": b.close}
        if time_stop and held >= 6 and pnl < 1.0:
            return {"reason": "6根未涨到+1%·时间止损", "candle_ts": b.ts, "close": b.close}
        return None
    return hook


def part3(symbols, replay_ts, btc_ctx) -> None:
    print("\n" + "=" * 110)
    print("【三】组合口径（单仓回放，含资金占用； pnl 为保证金口径、含手续费）——出场规则换掉之后，总账到底变不变")
    print("=" * 110)
    cfg_notp = copy.deepcopy(cfg)
    cfg_notp.risk["tp_mode"] = "none"
    runs = {"V0 现行（柱缩1根 + 止盈2ATR）": (cfg, None),
            "V0b 柱缩1根 · 无止盈": (cfg_notp, None),
            "V3 浮亏快跑/浮盈追踪": (cfg_notp, _asym_hook(False)),
            "V4 V3 + 6根未涨到1%就走": (cfg_notp, _asym_hook(True)),
            "V5 仅强势(≥1.5ATR)才拿住": (cfg_notp, _asym_hook(False, strong_only=True))}
    for slots in (int(cfg.risk.max_positions), 2):
        print(f"\n  ── max_positions = {slots} ──")
        for lab, (c0, hook) in runs.items():
            c = copy.deepcopy(c0)
            c.risk["max_positions"] = slots
            trades, _ = replay(c, symbols, replay_ts, btc_ctx, exit_hook=hook)
            for d, name in ((None, "全部"), ("long", "多"), ("short", "空")):
                rows = [t for t in trades if d is None or t.direction == d]
                rs = [t.pnl_pct for t in rows]
                if not rs:
                    continue
                w = [x for x in rs if x > 0]
                cum, peak, mdd = 0.0, 0.0, 0.0
                for x in rs:
                    cum += x
                    peak = max(peak, cum)
                    mdd = min(mdd, cum - peak)
                print(f"    {lab:<28} {name} n={len(rs):>3} 胜率{len(w) / len(rs) * 100:3.0f}% 均保证金{S.mean(rs):+5.2f}% "
                      f"合{sum(rs):+7.1f}% PF{pf(rs):>5} 均持仓{S.mean([t.hold_bars for t in rows]):4.1f}根 最大回撤{mdd:+.1f}%")


def _port_stats(trades) -> tuple:
    rs = [t.pnl_pct for t in trades]
    w = [x for x in rs if x > 0]
    l = [x for x in rs if x <= 0]
    p = (sum(w) / abs(sum(l))) if l and sum(l) else float("inf")
    cum = peak = mdd = 0.0
    for x in rs:
        cum += x
        peak = max(peak, cum)
        mdd = min(mdd, cum - peak)
    return len(rs), (len(w) / len(rs) * 100 if rs else 0), sum(rs), p, mdd, (S.mean([t.hold_bars for t in trades]) if trades else 0)


def part4(symbols, replay_ts, btc_ctx) -> None:
    print("\n" + "=" * 110)
    print("【四】V5 的稳健性：参数敏感性（单仓）+ 时间切分（前 120 天 / 后 120 天，单仓）")
    print("=" * 110)
    cfg_notp = copy.deepcopy(cfg)
    cfg_notp.risk["tp_mode"] = "none"
    print("\n-- 4a 参数扫描：强势阈值 strong_atr × 追踪窗口 trail（quick_bars=3；每格 = 合计% / PF / 最大回撤%）--")
    print(f"    {'trail→':<12}" + "".join(f"{t:>22}" for t in (5, 10, 20)))
    for sa in (1.0, 1.5, 2.0):
        cells = []
        for tr in (5, 10, 20):
            trades, _ = replay(cfg_notp, symbols, replay_ts, btc_ctx, exit_hook=_asym_hook(False, True, sa, tr, 3))
            n, wr, tot, p, mdd, hb = _port_stats(trades)
            cells.append(f"{tot:+8.1f}%/{p:4.2f}/{mdd:+6.0f}%")
        print(f"    strong {sa:.1f} ATR " + "".join(f"{c:>22}" for c in cells))
    trades, _ = replay(cfg, symbols, replay_ts, btc_ctx)
    n, wr, tot, p, mdd, hb = _port_stats(trades)
    print(f"    对照 V0 现行：合计 {tot:+.1f}% / PF {p:.2f} / 最大回撤 {mdd:+.0f}%")

    print("\n-- 4b 时间切分（单仓）：前半 vs 后半 --")
    half = len(replay_ts) // 2
    for lab, seg in (("前 120 天", replay_ts[:half]), ("后 120 天", replay_ts[half:])):
        print(f"  {lab}（{datetime.fromtimestamp(seg[0] / 1000):%m-%d} ~ {datetime.fromtimestamp(seg[-1] / 1000):%m-%d}）")
        for name, c0, hook in (("V0 现行", cfg, None), ("V5 strong1.5/trail10", cfg_notp, _asym_hook(False, True, 1.5, 10, 3))):
            trades, _ = replay(c0, symbols, seg, btc_ctx, exit_hook=hook)
            for d, dn in ((None, "全部"), ("long", "多"), ("short", "空")):
                rows = [t for t in trades if d is None or t.direction == d]
                n, wr, tot, p, mdd, hb = _port_stats(rows)
                if n:
                    print(f"    {name:<22}{dn} n={n:>3} 胜率{wr:3.0f}% 合{tot:+7.1f}% PF{p:4.2f} 回撤{mdd:+6.0f}% 均持仓{hb:4.1f}根")


if __name__ == "__main__":
    cfg = load_config()
    symbols, replay_ts, btc_ctx = pickle.load(open(ROOT / "research/cache/dataset_240d_40.pkl", "rb"))
    print(f"数据：{len(symbols)} 币 × 回放 {len(replay_ts)} 根 4H")
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("all", "1"):
        part1(symbols)
    if which in ("all", "2"):
        part2(symbols, replay_ts, btc_ctx)
    if which in ("all", "3"):
        part3(symbols, replay_ts, btc_ctx)
    if which in ("all", "4"):
        part4(symbols, replay_ts, btc_ctx)
