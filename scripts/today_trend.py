#!/usr/bin/env python3
"""今日盘面速览（只读，不下单、不读写 state、不使用 API 密钥）。

用法：
    .venv/bin/python scripts/today_trend.py

输出三部分：
  ① BTC 4H 上下文（最新价/24h涨跌/柱体形态/下一根收盘倒计时）
  ② 多空候选池（成交额≥门槛 + 24h 涨跌幅榜 ±2%）
  ③ 离入场最近的候选（未通过闸门最少的前几个）+ 本轮已通过的完整信号

注意：本脚本读取 config.toml 实时参数（含 min_room_pct=6.0 等最新裁决），
与运行中的 GUI 各自独立——GUI 需重启才会吃到改过的配置。
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import indicators as ind, market, strategy  # noqa: E402
from src.config import load_config  # noqa: E402
from src.okx_client import OkxApiError, OkxClient  # noqa: E402


def fmt_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%m-%d %H:%M")


def main() -> int:
    cfg = load_config()
    bar = cfg.general.bar
    st = cfg.strategy
    client = OkxClient(proxy=cfg.general.proxy or "")

    # ---------- 行情全量 tickers（BTC 最新价也取自这里） ----------
    candidates = market.parse_tickers(client.get_tickers("SWAP"))
    by_id = {c.inst_id: c for c in candidates}

    # ================= ① BTC 上下文 =================
    btc_candles = market.parse_closed_candles(
        client.get_candles("BTC-USDT-SWAP", bar, 300))
    closes = [c.close for c in btc_candles]
    macd = ind.compute_macd(closes, st.macd_fast, st.macd_slow, st.macd_signal)
    hist_tail = [h for h in macd["hist"][-8:] if h is not None]
    ctx = strategy.btc_context(btc_candles, cfg) or {}
    btc = by_id.get("BTC-USDT-SWAP")

    bar_ms = market.BAR_MS[bar]
    next_close_ms = (int(time.time() * 1000) // bar_ms + 1) * bar_ms
    eta_h = (next_close_ms / 1000 - time.time()) / 3600.0

    print("=" * 64)
    print(f"① BTC {bar} 上下文   （最近收盘柱 {fmt_utc(btc_candles[-1].ts)} UTC，"
          f"下一根 {eta_h:.1f} 小时后收盘）")
    if btc:
        print(f"   最新价 {btc.last:.6g} | 24h {btc.change_pct:+.2f}% | "
              f"24h 成交额 {btc.turnover_usdt / 1e6:.0f}M")
    print(f"   近8根收盘：{' → '.join(f'{v:.6g}' for v in closes[-8:])}")
    if hist_tail:
        print(f"   MACD 柱（近{len(hist_tail)}根）：{strategy._spark(hist_tail)} "
              f"最新柱 {hist_tail[-1]:+.6g}（{'红' if hist_tail[-1] > 0 else '绿'}）")
    print(f"   柱体连续放大计数：多头第{ind.hist_run(macd['hist'], 'long')}根 / "
          f"空头第{ind.hist_run(macd['hist'], 'short')}根")
    print(f"   btc_context: 24h {ctx.get('chg24', 0):+.2f}% | "
          f"柱体方向 {'上涨' if ctx.get('hist_sign') == 1 else ('下跌' if ctx.get('hist_sign') == -1 else '走平')}")

    # ================= ② 候选池 =================
    liquid, longs, shorts = market.split_pools(candidates, cfg)
    print("=" * 64)
    print(f"② 候选池   （流动池 ≥{cfg.screen.min_turnover_usdt / 1e6:.0f}M 共 "
          f"{len(liquid)} 个 | 多头池 {len(longs)} | 空头池 {len(shorts)}）")

    def pool_line(c: market.Candidate) -> str:
        return (f"   {c.inst_id:<22} 24h {c.change_pct:+.1f}%  "
                f"额 {c.turnover_usdt / 1e6:.0f}M")

    if longs:
        print("   -- 多头（24h涨幅≥+2%，按成交额降序前10）--")
        for c in longs[:10]:
            print(pool_line(c))
    else:
        print("   -- 多头池为空 --")
    if shorts:
        print("   -- 空头（24h跌幅≤-2%，按成交额降序前10）--")
        for c in shorts[:10]:
            print(pool_line(c))
    else:
        print("   -- 空头池为空 --")

    # ================= ③ 离入场最近的候选 + 通过信号 =================
    targets = market.build_eval_targets(candidates, cfg)
    closest: list[tuple] = []   # (闸门数, 成交额, inst, direction, res)
    passed: list[tuple] = []    # (潜力分, 候选, 信号)
    errors = 0
    for c, direction in targets:
        try:
            candles = market.parse_closed_candles(
                client.get_candles(c.inst_id, bar, 300))
        except OkxApiError:
            errors += 1
            continue
        if not candles:
            continue
        res = strategy.evaluate_entry(candles, direction, cfg)
        if res.metrics:   # 指标就绪才有意义
            closest.append((len(res.fail_reasons), c.turnover_usdt,
                            c.inst_id, direction, res))
        if res.passed:
            sig = strategy.make_signal(c.inst_id, res, cfg, c.turnover_usdt, ctx)
            passed.append((sig["potential"]["score"], c, sig))

    print("=" * 64)
    print(f"③ 逐个评估 {len(targets)} 个候选（K线失败 {errors} 个）| "
          f"本轮通过 {len(passed)} 个")
    closest.sort(key=lambda x: (x[0], -x[1]))
    print("   -- 离入场最近的候选（未通过闸门数升序）--")
    for n, _, inst, d, res in closest[:5]:
        m = res.metrics
        reason = res.fail_reasons[0] if res.fail_reasons else ""
        print(f"   {inst:<20} [{d:<5}] 差{n}道闸 | {reason}")
        print(f"   {'':22}柱第{m.get('hist_run')}根 | 通道位置{m.get('p'):.2f} | "
              f"对侧空间{m.get('room_pct'):.1f}% | ATR {m.get('atr_pct'):.1f}% | "
              f"斜率{m.get('slope'):.3f} | 24h {by_id[inst].change_pct:+.1f}%")

    if passed:
        passed.sort(key=lambda x: -x[0])
        print("   -- 本轮已通过信号（按潜力评分降序）--")
        for score, c, sig in passed[:3]:
            print()
            print(strategy.format_signal_card(sig, cfg))
    else:
        print("   -- 本轮无通过信号（等待柱序长到第 2~3 根 + 全部闸门就位）--")

    print("=" * 64)
    return 0


if __name__ == "__main__":
    sys.exit(main())
