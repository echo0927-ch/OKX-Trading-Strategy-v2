#!/usr/bin/env python3
"""信号纸面评测（前向影子回测）：把 GUI 真实递出的每个入场信号，按策略规则走到底。

与回测引擎同一口径：信号收盘后下一根开盘入场；盘中先查止损再查止盈；
每根收盘查出场信号（柱缩1根 / DIF拐头2根）。全部是信号发生之前无法知道的未来数据
——所以这是真正的样本外成绩，没有任何拟合。

用法：.venv/bin/python scripts/shadow_signals.py [--since 2026-11-04] [--log 路径] [--out 路径]
输出：【一】全部信号的成绩（按方向/周/评分/BTC顺逆风分组）；【二】"只做每根柱首选"的单仓组合模拟；
【三】出场规则对照（V0/V0b/V5）；【四】研究标签×结果（扩散 / 7日，分档按方向）。
"""
from __future__ import annotations

import argparse
import json
import re
import statistics as S
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import market, risk, strategy  # noqa: E402
from src.config import load_config  # noqa: E402
from src.okx_client import OkxApiError, OkxClient  # noqa: E402

BAR_MS = 14_400_000

_RE_NEW = re.compile(r"【信号】(\S+) (做多|做空) ｜ 现价 (\S+) ｜ 潜力 (\d+)\(([A-D])\)")
_RE_OLD = re.compile(r"入场信号: (\S+) \[(long|short)\] 现价 (\S+) \| 潜力 (\d+)\(([A-D])\)")
_RE_BTC = re.compile(r"24h ([+-][\d.]+)%，柱体(\w+) → 与本信号(\S+)")
_RE_TS = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
# 信号卡末行 "   标签 扩散 +0.42 ATR ｜ 7日 +12.3%"（strategy.signal_tags；2026-11-29 起）
_RE_TAG_SPREAD = re.compile(r"标签 .*?扩散 ([+-]?\d+(?:\.\d+)?) ATR")
_RE_TAG_7D = re.compile(r"标签 .*?7日 ([+-]?\d+(?:\.\d+)?)%")


def parse_app_log(path: Path) -> list[dict]:
    """从 GUI 日志还原"被递到用户面前"的信号序列（新旧两种卡片格式）+ 研究标签（如有）。"""
    out: list[dict] = []
    cur = None
    for ln in path.read_text(encoding="utf-8", errors="ignore").split("\n"):
        m = _RE_TS.search(ln)
        if m:
            cur = m.group(1)
        h = _RE_NEW.search(ln) or _RE_OLD.search(ln)
        if h:
            out.append({"time": cur, "inst": h.group(1),
                        "direction": "long" if h.group(2) in ("做多", "long") else "short",
                        "price": float(h.group(3)), "score": float(h.group(4)),
                        "grade": h.group(5), "btc_rel": "", "spread_atr": None, "ret_7d": None})
        if not out:
            continue
        last = out[-1]
        # 标签只挂到"尚无标签的最近一个信号"：卡内标签行、股票"参照"行的同行标签都满足
        if last["spread_atr"] is None:
            t = _RE_TAG_SPREAD.search(ln)
            if t:
                last["spread_atr"] = float(t.group(1))
        if last["ret_7d"] is None:
            t = _RE_TAG_7D.search(ln)
            if t:
                last["ret_7d"] = float(t.group(1))
        if not last["btc_rel"]:
            b = _RE_BTC.search(ln)
            if b:
                last["btc_rel"] = b.group(3)[:2]   # 同向 / 反向 / 中性
                last["btc_chg"] = float(b.group(1))
    return out


def simulate(candles: list[market.Candle], idx: int, direction: str, cfg) -> dict:
    """信号在第 idx 根收盘 → 下一根开盘入场 → 按规则走到出场。口径与 backtest.replay 一致。"""
    m = strategy.evaluate_entry(candles[: idx + 1], direction, cfg).metrics
    if not m or m.get("atr") is None:
        return {"state": "no_metrics"}
    sl, tp = risk.sl_tp_prices(m["close"], m["atr"], direction, cfg)
    if sl is None:
        # ATR ≥ 价格/atr_mult_sl → 止损价 ≤ 0。回测引擎会直接崩，实盘管线却照常递出"止损 —"信号。
        return {"state": "no_sl"}
    if idx + 1 >= len(candles):
        return {"state": "not_started"}
    entry = candles[idx + 1].open
    entry_ts = candles[idx + 1].ts
    for j in range(idx + 1, len(candles)):
        b = candles[j]
        if direction == "long":
            if b.open <= sl:
                return _done(entry, b.open, b.ts, "止损(跳空)", entry_ts, sl, tp)
            if b.low <= sl:
                return _done(entry, sl, b.ts, "止损", entry_ts, sl, tp)
            if tp and b.high >= tp:
                return _done(entry, tp, b.ts, "止盈", entry_ts, sl, tp)
        else:
            if b.open >= sl:
                return _done(entry, b.open, b.ts, "止损(跳空)", entry_ts, sl, tp)
            if b.high >= sl:
                return _done(entry, sl, b.ts, "止损", entry_ts, sl, tp)
            if tp and b.low <= tp:
                return _done(entry, tp, b.ts, "止盈", entry_ts, sl, tp)
        bars_held = max(1, (b.ts - entry_ts) // BAR_MS)
        ex = strategy.evaluate_exit(direction, candles[: j + 1], cfg, bars_held=bars_held)
        if ex:
            return _done(entry, b.close, b.ts, ex["reason"], entry_ts, sl, tp)
    last = candles[-1]
    return {"state": "open", "entry": entry, "mtm": _ret(entry, last.close, direction),
            "sl": sl, "tp": tp, "bars": (last.ts - entry_ts) // BAR_MS + 1}


def simulate_variant(candles: list[market.Candle], idx: int, direction: str, cfg, mode: str) -> dict:
    """同一入场、换出场（研究用，与 research/user_edge_test.py 同口径）：
    quick_notp = 现行柱缩规则但无止盈；strong_hold = 浮亏走现行快出 / 浮盈≥1.5×ATR 才切换成 10 根极值追踪 /
    浮盈但不够强则持有≥3 根走（用户"势头强才拿住"的可操作化）。"""
    m = strategy.evaluate_entry(candles[: idx + 1], direction, cfg).metrics
    if not m or m.get("atr") is None:
        return {"state": "no_metrics"}
    sl, _tp = risk.sl_tp_prices(m["close"], m["atr"], direction, cfg)
    if sl is None or idx + 1 >= len(candles):
        return {"state": "not_started"}
    entry = candles[idx + 1].open
    entry_ts = candles[idx + 1].ts
    atr_pct = m["atr"] / m["close"] * 100
    sign = 1.0 if direction == "long" else -1.0
    cfg_q = load_config()
    cfg_q.strategy["tp_mode"] = "none"
    for j in range(idx + 1, min(idx + 61, len(candles))):
        b = candles[j]
        if direction == "long" and b.low <= sl:
            return _done(entry, min(b.open, sl), b.ts, "止损", entry_ts, sl, None)
        if direction == "short" and b.high >= sl:
            return _done(entry, max(b.open, sl), b.ts, "止损", entry_ts, sl, None)
        if j == idx + 1:
            continue
        pnl = (b.close / entry - 1) * sign * 100
        held = j - (idx + 1)
        if mode == "quick_notp":
            ex = strategy.evaluate_exit(direction, candles[: j + 1], cfg_q, bars_held=held)
            if ex:
                return _done(entry, b.close, b.ts, ex["reason"], entry_ts, sl, None)
        else:
            if pnl < 0:
                ex = strategy.evaluate_exit(direction, candles[: j + 1], cfg_q, bars_held=held)
                if ex:
                    return _done(entry, b.close, b.ts, "浮亏·" + ex["reason"], entry_ts, sl, None)
            elif pnl >= 1.5 * atr_pct:
                win = candles[max(0, j - 10): j]
                if direction == "long" and b.close < min(x.low for x in win):
                    return _done(entry, b.close, b.ts, "追踪·跌破10根低点", entry_ts, sl, None)
                if direction == "short" and b.close > max(x.high for x in win):
                    return _done(entry, b.close, b.ts, "追踪·突破10根高点", entry_ts, sl, None)
            elif held >= 3:
                return _done(entry, b.close, b.ts, "浮盈不够强·3根走", entry_ts, sl, None)
    last = candles[-1]
    return {"state": "open", "entry": entry, "mtm": _ret(entry, last.close, direction),
            "sl": sl, "tp": None, "bars": (last.ts - entry_ts) // BAR_MS + 1}


def _done(entry, exit_px, exit_ts, reason, entry_ts, sl, tp) -> dict:
    # 收益率由调用方按方向用 _ret 现算（多头/空头符号不同，这里不带方向信息）
    return {"state": "closed", "entry": entry, "exit": exit_px, "exit_ts": exit_ts,
            "reason": reason, "sl": sl, "tp": tp, "bars": max(1, (exit_ts - entry_ts) // BAR_MS)}


def _ret(entry, exit_px, direction) -> float:
    sign = 1.0 if direction == "long" else -1.0
    return (exit_px / entry - 1.0) * sign * 100.0


def _bucket(x: float, edges: tuple, labels: tuple) -> str:
    """左闭右开分档：x<edges[0]→labels[0]，…，x≥edges[-1]→labels[-1]。"""
    for e, lab in zip(edges, labels):
        if x < e:
            return lab
    return labels[-1]


def stats(rows: list[dict]) -> str:
    if not rows:
        return "n=0"
    rs = [r["ret"] for r in rows]
    w = [x for x in rs if x > 0]
    l = [x for x in rs if x <= 0]
    pf = (sum(w) / abs(sum(l))) if l and sum(l) != 0 else float("inf")
    return (f"n={len(rs):>3} | 胜率 {len(w)/len(rs)*100:4.0f}% | 均值 {sum(rs)/len(rs):+5.2f}% | "
            f"合计 {sum(rs):+7.1f}% | 盈亏比 {pf:4.2f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-04")
    ap.add_argument("--log", default=str(ROOT / "logs" / "app.log"), help="GUI 日志路径（测试用）")
    ap.add_argument("--out", default=str(ROOT / "logs" / "shadow_results.json"))
    args = ap.parse_args()

    cfg = load_config()
    # 必须显式 demo=False：公共行情接口一旦带 x-simulated-trading 头，就会被路由进模拟盘宇宙
    #（合约子集），主流币也会报 51001"不存在"——2026-11-29 曾因此误判 40 个合约"下架"。
    client = OkxClient(proxy=cfg.general.proxy or "", demo=False)
    signals = [s for s in parse_app_log(Path(args.log))
               if s["time"] and s["time"] >= args.since]
    print(f"GUI 日志中被递出的信号：{len(signals)} 个（{signals[0]['time']} ~ {signals[-1]['time']}）")

    # 逐合约拉 K 线（缓存）
    cache: dict[str, list[market.Candle]] = {}
    errs: dict[str, str] = {}
    for inst in sorted({s["inst"] for s in signals}):
        try:
            cache[inst] = market.parse_closed_candles(client.get_candles(inst, "4H", 300))
        except OkxApiError as e:
            errs[inst] = str(e)[:70]
    print(f"K线：{len(cache)} 个合约拉取成功，{len(errs)} 个失败")
    if errs:
        kinds: dict[str, int] = defaultdict(int)
        for msg in errs.values():
            kinds[msg.split(":")[-1].strip()[:40]] += 1
        for k, n in sorted(kinds.items(), key=lambda x: -x[1]):
            print(f"    失败 {n:>2} 个：{k}")
        print("    失败清单：" + " ".join(sorted(errs)))
    print()

    results: list[dict] = []
    for s in signals:
        r = dict(s)
        t_ms = int(datetime.strptime(s["time"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
        close_ts = (t_ms // BAR_MS) * BAR_MS          # 信号柱的收盘时刻
        sig_open = close_ts - BAR_MS                   # 信号柱的开盘时刻
        r["close_ts"] = close_ts
        candles = cache.get(s["inst"])
        if candles is None:
            r.update(state="no_data")
            results.append(r)
            continue
        idx = next((i for i, c in enumerate(candles) if c.ts == sig_open), None)
        if idx is None:
            r.update(state="no_data")
            results.append(r)
            continue
        r.update(simulate(candles, idx, s["direction"], cfg))
        if r["state"] == "closed":
            r["ret"] = _ret(r["entry"], r["exit"], s["direction"])
        elif r["state"] == "open":
            r["ret"] = r["mtm"]
        results.append(r)

    closed = [r for r in results if r["state"] == "closed"]
    opened = [r for r in results if r["state"] == "open"]
    nodata = [r for r in results if r["state"] in ("no_data", "not_started", "no_metrics")]
    nosl = [r for r in results if r["state"] == "no_sl"]
    print("=" * 100)
    print("【一】全部被递出的信号——按规则走到底的成绩（价格口径，未乘杠杆）")
    print("=" * 100)
    print(f"已了结 {len(closed)} | 仍持仓 {len(opened)} | 无K线(下架等) {len(nodata)} | 无止损(无效) {len(nosl)}")
    for r in nosl:
        print(f"    [无止损] {r['time']} {r['inst']} {r['direction']} 现价{r['price']} 止损=None")
    print("  全部      ", stats(closed))
    for d, name in (("long", "多单"), ("short", "空单")):
        print(f"  {name}      ", stats([r for r in closed if r["direction"] == d]))
    print("  -- 按周 --")
    byweek: dict[str, list] = defaultdict(list)
    for r in closed:
        dt = datetime.fromtimestamp(r["close_ts"] / 1000)
        byweek[f"{dt.isocalendar()[0]}-W{dt.isocalendar()[1]:02d}"].append(r)
    for k in sorted(byweek):
        lo = datetime.fromtimestamp(min(x["close_ts"] for x in byweek[k]) / 1000)
        print(f"  {k}（{lo:%m-%d}起）", stats(byweek[k]))
        for d, name in (("long", "      └ 多"), ("short", "      └ 空")):
            sub = [r for r in byweek[k] if r["direction"] == d]
            if sub:
                print(f"  {name}     ", stats(sub))
    print("  -- 按 BTC 顺逆风 --")
    for rel, name in (("同向", "顺风"), ("反向", "逆风")):
        print(f"  {name}      ", stats([r for r in closed if r.get("btc_rel") == rel]))
    print("  -- 按评分档 --")
    for g in "ABCD":
        sub = [r for r in closed if r["grade"] == g]
        if sub:
            print(f"  {g} 档       ", stats(sub))
    print("  -- 按出场原因 --")
    byreason: dict[str, list] = defaultdict(list)
    for r in closed:
        byreason["止损" if r["reason"].startswith("止损") else ("止盈" if r["reason"] == "止盈" else "信号出场")].append(r)
    for k in ("止盈", "止损", "信号出场"):
        if byreason.get(k):
            print(f"  {k}    ", stats(byreason[k]))

    # ---- 每根柱的首选信号（配置本意：单仓只提示最强一个）----
    print("=" * 100)
    print("【二】只做'每根柱的第一个信号'且单仓不重叠（配置本意的单仓组合模拟）")
    print("=" * 100)
    firsts: list[dict] = []
    busy_until = -1
    for r in results:
        if r["state"] in ("no_data", "not_started", "no_metrics", "no_sl"):
            continue
        if r["close_ts"] < busy_until:
            continue
        firsts.append(r)
        if r["state"] == "closed":
            busy_until = r["exit_ts"]
        else:
            busy_until = float("inf")
    print("  首选信号（不重叠）", stats([r for r in firsts if r["state"] == "closed"]))
    for d, name in (("long", "  └ 多"), ("short", "  └ 空")):
        sub = [r for r in firsts if r["state"] == "closed" and r["direction"] == d]
        if sub:
            print(f"  {name}     ", stats(sub))
    print("  逐笔：")
    for r in firsts:
        if r["state"] == "closed":
            print(f"    {r['time']} {r['inst']:<20}{r['direction']:<6}{r['grade']}分 "
                  f"{r['score']:>3.0f} {r['ret']:+6.2f}% {r['bars']}根 {r['reason']}")
        else:
            print(f"    {r['time']} {r['inst']:<20}{r['direction']:<6}{r['grade']}分 "
                  f"{r['score']:>3.0f} [持仓中 浮动 {r['mtm']:+.2f}%]")

    # ---- 出场规则对照（研究用；与 research/user_edge_test.py 口径一致）：同一入场只换出场 ----
    print("=" * 100)
    print("【三】出场规则对照（每笔口径，同一入场；V0=现行 柱缩1根+止盈2ATR / V0b=柱缩·无止盈 / V5=势头强才拿住）")
    print("=" * 100)
    variants: dict[str, list] = {"long": [], "short": []}
    firsts_set = {id(r) for r in firsts}
    for s, r0 in zip(signals, results):
        if r0["state"] not in ("closed", "open"):
            continue
        candles = cache.get(s["inst"])
        t_ms = int(datetime.strptime(s["time"], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
        idx = next((i for i, c in enumerate(candles) if c.ts == (t_ms // BAR_MS) * BAR_MS - BAR_MS), None) if candles else None
        if candles is None or idx is None:
            continue
        row = {"direction": s["direction"], "first": id(r0) in firsts_set, "V0": r0.get("ret", r0.get("mtm", 0.0))}
        for mode, lab in (("quick_notp", "V0b"), ("strong_hold", "V5")):
            v = simulate_variant(candles, idx, s["direction"], cfg, mode)
            row[lab] = (_ret(v["entry"], v["exit"], s["direction"])
                        if v["state"] == "closed" else v.get("mtm", 0.0))
            row[lab + "_why"] = v.get("reason", "")
        variants[s["direction"]].append(row)
    for sub_lab, pick in (("全部可评估信号", lambda x: True), ("仅每柱首个(级联修复后)", lambda x: x["first"])):
        print(f"  -- {sub_lab} --")
        for d, name in (("long", "多"), ("short", "空")):
            rows = [x for x in variants[d] if pick(x)]
            if not rows:
                continue
            cells = []
            for lab in ("V0", "V0b", "V5"):
                rs = [x[lab] for x in rows]
                w = [v for v in rs if v > 0]
                pf = (sum(w) / abs(sum(v for v in rs if v <= 0))) if any(v <= 0 for v in rs) else float("inf")
                cells.append(f"{lab} 胜率{len(w) / len(rs) * 100:3.0f}% 均{S.mean(rs):+5.2f}% 合{sum(rs):+7.1f}% PF{pf:4.2f}")
            print(f"    {name} n={len(rows):>3} | " + " | ".join(cells))
    v5rows = [x for d in variants for x in variants[d] if "V5_why" in x]
    why: dict[str, int] = defaultdict(int)
    for x in v5rows:
        k = x["V5_why"].split("·")[0] if "·" in x["V5_why"] else x["V5_why"]
        why[k] += 1
    print("  V5 出场分布：", dict(sorted(why.items(), key=lambda kv: -kv[1])))

    # ---- 研究标签 × 结果（标签只记录不决策；自 2026-11-29 起随信号记录，攒 30 笔前一律视为噪声） ----
    tagged = [r for r in closed if r.get("spread_atr") is not None or r.get("ret_7d") is not None]
    print("=" * 100)
    print("【四】研究标签 × 结果（用户经验①'扩散'=势头强 / ②'7日'=大涨后大跌；每格 n<10 一律当噪声）")
    print("=" * 100)
    if not tagged:
        print("  暂无带标签的已了结信号（标签从 2026-11-29 起随信号记录，重启 GUI 后生效）")
    else:
        # 分档按方向：同一个 ret_7d，多头关心"追高/飞刀/急跌反弹"，空头关心"抛物线后"。
        # 边界取自 240 天无条件统计（research/user_edge_test.py 第 1 部分），注记是那份数据的结论。
        buckets = {
            "spread_atr": {
                "long": ((0.0, 0.5), ("<0", "0~0.5", "≥0.5")),
                "short": ((-0.5, 0.0), ("≤-0.5", "-0.5~0", "≥0")),
            },
            "ret_7d": {
                "long": ((-40.0, -25.0, 0.0, 30.0),
                         ("≤-40%", "-40~-25%", "-25~0%", "0~+30%", "≥+30%")),
                "short": ((0.0, 30.0, 40.0), ("<0", "0~+30%", "+30~40%", "≥+40%")),
            },
        }
        notes = {
            ("long", "≤-40%"): "飞刀：240d 之后 7 天均 -3.6%、P(<-15%) 40%",
            ("long", "-40~-25%"): "急跌：240d 之后 7 天均 +3.2%、P(负) 41%",
            ("long", "≥+30%"): "追高：240d 之后 7 天均 -0.2~-2.3%、P(负) 56~60%",
            ("short", "≥+40%"): "抛物线后：240d 次日 60% 跌、7 日再涨>15% 仍 12%",
        }
        for key in ("spread_atr", "ret_7d"):
            print(f"  -- 按 {key}（分档按方向） --")
            for d, name in (("long", "多"), ("short", "空")):
                edges, labels = buckets[key][d]
                for lab in labels:
                    sub = [r for r in tagged if r["direction"] == d and r.get(key) is not None
                           and _bucket(r[key], edges, labels) == lab]
                    if sub:
                        note = f"   ← {notes[(d, lab)]}" if (d, lab) in notes else ""
                        print(f"    {name} {lab:>9} ", stats(sub) + note)

    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, default=str, indent=1),
                              encoding="utf-8")
    print(f"\n明细已存 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
