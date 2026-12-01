#!/usr/bin/env python3
"""交易者画像：从 OKX 真实成交记录（fills-history，近3个月）重建每笔交易并分析行为模式。

只读分析，不下单。输出：
  ① 全部回合制交易（开-平配对）：方向/时长/收益率/盈亏/手续费/时段
  ② 行为统计：胜率、盈亏比、持仓时长（盈/亏对比）、深夜交易、平仓后行情（后悔值）
  ③ 情绪化指标：亏损单是否拿得更短、是否总在黎明前平仓、亏损后是否立刻报复性开单
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import load_config  # noqa: E402
from src.okx_client import OkxClient  # noqa: E402


def local(ts_ms) -> datetime:
    return datetime.fromtimestamp(int(ts_ms) / 1000)


def pair_trades(fills: list[dict]) -> list[dict]:
    """把逐笔成交配对成回合制交易（FIFO）：同合约相邻反向成交 = 一开一平。"""
    opens: dict[str, list[dict]] = {}
    trades: list[dict] = []
    for f in fills:
        inst = f["instId"]
        side = f["side"]          # buy / sell
        sz = float(f["fillSz"])
        px = float(f["fillPx"])
        ts = int(f["ts"])
        pnl = float(f.get("fillPnl") or 0)
        fee = float(f.get("fee") or 0)
        book = opens.setdefault(inst, [])
        if not book or book[0]["side"] == side:      # 同向 → 开仓/加仓
            book.append({"side": side, "sz": sz, "px": px, "ts": ts,
                         "pnl": 0.0, "fee": fee})
            continue
        # 反向 → 平仓（FIFO）
        remain = sz
        exit_pnl = pnl
        exit_fee = fee
        while remain > 0 and book:
            o = book[0]
            take = min(remain, o["sz"])
            direction = "long" if o["side"] == "buy" else "short"
            # 价格口径收益率（无杠杆，跨币可比）
            if direction == "long":
                ret = (px / o["px"] - 1.0) * 100.0
            else:
                ret = (1.0 - px / o["px"]) * 100.0
            trades.append({
                "inst": inst, "direction": direction,
                "open_ts": o["ts"], "close_ts": ts,
                "open_px": o["px"], "close_px": px,
                "ret_pct": ret, "pnl_usdt": exit_pnl * (take / sz) if sz else 0,
                "fee_usdt": exit_fee + o["fee"],
                "ord_side_exit": side, "exec_type": f.get("execType"),
                "sub_type": f.get("subType"),
            })
            o["sz"] -= take
            remain -= take
            if o["sz"] <= 0:
                book.pop(0)
        if remain > 0:   # 平仓量 > 开仓量（不该发生）：忽略余量
            pass
    # 未平仓的 open（可能还有持仓或只开未平）
    leftover = [(inst, o) for inst, book in opens.items() for o in book]
    return sorted(trades, key=lambda t: t["close_ts"]), leftover


def after_exit_path(client, inst: str, close_ts: int, close_px: float,
                    direction: str, bar: str = "1H", hours: int = 24) -> dict:
    """平仓后 N 小时内，价格朝原方向还能走多远（MFE）与最大逆向（MAE）。"""
    try:
        rows = client.get_history_candles(inst, bar, limit=100, after=None)
        # history-candles 返回降序，需要取 close_ts 之后的
        rows = [r for r in rows if int(r[0]) >= close_ts]
        if not rows:
            return {}
        lo = min(float(r[3]) for r in rows[:hours])
        hi = max(float(r[2]) for r in rows[:hours])
        if direction == "long":
            mfe = (hi / close_px - 1) * 100      # 平仓后继续涨（多单卖飞）
            mae = (1 - lo / close_px) * 100
        else:
            mfe = (1 - lo / close_px) * 100      # 平仓后继续跌（空单卖飞）
            mae = (hi / close_px - 1) * 100
        return {"mfe_after": mfe, "mae_after": mae}
    except Exception:
        return {}


def main() -> int:
    cfg = load_config()
    keys = cfg["api_keys"]
    client = OkxClient(api_key=keys.get("OKX_API_KEY", ""),
                       api_secret=keys.get("OKX_API_SECRET", ""),
                       passphrase=keys.get("OKX_PASSPHRASE", ""),
                       demo=False, proxy=cfg.general.proxy)

    p = Path("/tmp/my_fills.json")
    fills = json.loads(p.read_text()) if p.exists() else client.get_all_fills("SWAP")
    trades, leftover = pair_trades(fills)

    print(f"成交 {len(fills)} 笔 → 配对出 {len(trades)} 个回合（未平仓 {len(leftover)} 笔）")
    print("=" * 110)
    hdr = (f"{'#':>2} {'平仓时间':<16} {'合约':<20}{'向':<5}"
           f"{'开仓价':>12}{'平仓价':>12}{'收益%':>8}{'盈亏U':>8}{'持有':>9} 时段")
    print(hdr)
    for i, t in enumerate(trades, 1):
        hold = (t["close_ts"] - t["open_ts"]) / 3600_000
        hold_s = f"{hold:.1f}h" if hold < 48 else f"{hold/24:.1f}d"
        od = local(t["open_ts"])
        hour = od.hour
        night = "🌙深夜" if hour < 7 else ("🌆晚" if hour >= 20 else "")
        print(f"{i:>2} {local(t['close_ts']):%m-%d %H:%M:<16} {t['inst']:<20}"
              f"{t['direction'][:4]:<5}{t['open_px']:>12.6g}{t['close_px']:>12.6g}"
              f"{t['ret_pct']:>+8.2f}{t['pnl_usdt']:>+8.2f}{hold_s:>9} {night}")

    # ---------- 行为统计 ----------
    n = len(trades)
    wins = [t for t in trades if t["ret_pct"] > 0]
    losses = [t for t in trades if t["ret_pct"] <= 0]
    print("=" * 110)
    print(f"回合 {n} | 胜 {len(wins)}({len(wins)/n*100:.0f}%) | 负 {len(losses)}")
    if wins and losses:
        aw = sum(t["ret_pct"] for t in wins) / len(wins)
        al = sum(t["ret_pct"] for t in losses) / len(losses)
        print(f"均盈 {aw:+.2f}% | 均亏 {al:+.2f}% | 盈亏比 {abs(aw/al):.2f} | "
              f"合计 {sum(t['ret_pct'] for t in trades):+.1f}% | 净盈亏 {sum(t['pnl_usdt'] for t in trades):+.1f}U")
        hw = sum((t["close_ts"]-t["open_ts"]) for t in wins) / len(wins) / 3600_000
        hl = sum((t["close_ts"]-t["open_ts"]) for t in losses) / len(losses) / 3600_000
        print(f"持仓时长：盈利单均值 {hw:.1f}h vs 亏损单均值 {hl:.1f}h"
              f"（亏损单拿得{'更短→可能恐慌割肉' if hl < hw else '更长→可能扛单'}）")
    night_trades = [t for t in trades if local(t["open_ts"]).hour < 7]
    if night_trades:
        nw = sum(1 for t in night_trades if t["ret_pct"] > 0)
        print(f"深夜单（00~07点开仓）{len(night_trades)} 笔，胜 {nw} 笔"
              f"（{nw/len(night_trades)*100:.0f}%），合计 "
              f"{sum(t['ret_pct'] for t in night_trades):+.1f}%")
    # 亏损后 2 小时内是否立刻开新单（报复性交易）
    revenge = 0
    for a, b in zip(trades, trades[1:]):
        if a["ret_pct"] < 0 and (b["open_ts"] - a["close_ts"]) < 2 * 3600_000:
            revenge += 1
    print(f"亏损后 2 小时内立刻开新单：{revenge} 次 / {len(losses)} 次亏损")

    # ---------- 平仓后行情（后悔值，最近 10 个回合） ----------
    print("=" * 110)
    print("平仓后 24h 行情（MFE=朝原方向还能走的幅度；ML=平仓价相对后市的落点）")
    for t in trades[-10:]:
        time.sleep(0.2)
        pth = after_exit_path(client, t["inst"], t["close_ts"],
                              t["close_px"], t["direction"])
        if pth:
            verdict = "✗黎明前卖出" if pth["mfe_after"] > abs(t["ret_pct"]) else ""
            print(f"  {local(t['close_ts']):%m-%d %H:%M} {t['inst']:<20}{t['direction']:<6}"
                  f"本单{t['ret_pct']:+.1f}% | 平后MFE {pth['mfe_after']:+.1f}%"
                  f" MAE {pth['mae_after']:+.1f}% {verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
