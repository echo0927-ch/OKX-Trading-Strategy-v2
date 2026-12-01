"""信号引擎：全参数化的多空入场评估与出场评估

入场（多头，全部 AND；空头镜像）：
  1. DIF 陡峭度达到阈值（dif_slope_min）
  2. 入场口径（entry_mode 可配）：
     - A：MACD 柱体连续放大第 hist_run_min ~ hist_run_max 根（默认第 2~3 根），
          可选要求 DIF 在 DEA 正确一侧（require_dif_above_dea）
     - B：金叉/死叉后第 cross_bars_min ~ cross_bars_max 根
  3. 价格位于 Donchian 通道位置区间内（多：0.2~0.6 / 空：0.4~0.8），
     且到目标方向对侧的空间 ≥ min_room_pct
出场（"走不动"）：
  - 柱体逆向连续缩短 ≥ exit_hist_shrink_bars 根，或 DIF 逆向连续拐头 ≥ exit_dif_turn_bars 根
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import indicators as ind
from .config import NS
from .market import BAR_MS, Candle


@dataclass
class EvalResult:
    direction: str                 # long | short
    passed: bool
    fail_reasons: list[str]
    metrics: dict = field(default_factory=dict)


def _ret_n_bars(closes: list[float], n: int) -> float | None:
    """n 根之前的收盘 → 最新收盘的涨幅（%）。历史不足或基准价非正返回 None。"""
    if n <= 0 or len(closes) <= n or not closes[-1 - n] or closes[-1 - n] <= 0:
        return None
    return (closes[-1] / closes[-1 - n] - 1.0) * 100.0


def evaluate_entry(candles: list[Candle], direction: str, cfg: NS) -> EvalResult:
    """对单币单方向做入场评估。无论是否通过，metrics 都会填充关键数值（供 scan 调参）。"""
    st = cfg.strategy
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    m: dict = {}
    reasons: list[str] = []

    if len(closes) < cfg.general.min_bars:
        return EvalResult(direction, False, [f"K线不足({len(closes)}<{cfg.general.min_bars})"], m)

    macd = ind.compute_macd(closes, st.macd_fast, st.macd_slow, st.macd_signal)
    dif, dea, hist = macd["dif"], macd["dea"], macd["hist"]
    atr_series = ind.atr(highs, lows, closes, st.atr_period)
    atr_last = atr_series[-1]
    if dif[-1] is None or dea[-1] is None or hist[-1] is None or atr_last is None:
        return EvalResult(direction, False, ["指标预热不足"], m)

    slope = ind.dif_slope(dif, closes, st.dif_slope_window, st.dif_slope_mode, atr_last)
    donch = ind.donchian_position(highs, lows, closes[-1], st.donchian_n)
    run = ind.hist_run(hist, direction)
    cross = ind.bars_since_cross(dif, dea, direction)
    n7 = 7 * 86_400_000 // BAR_MS.get(cfg.general.bar, BAR_MS["4H"])   # 7 天折合多少根

    m.update({
        "close": closes[-1],
        "atr": atr_last,
        "atr_pct": atr_last / closes[-1] * 100.0,
        "dif": dif[-1],
        "dea": dea[-1],
        "hist": hist[-1],
        "slope": slope,
        "hist_run": run,
        "cross_bars": cross,
        "p": donch["p"] if donch else None,
        "room_pct": (donch["room_up_pct"] if direction == "long"
                     else donch["room_down_pct"]) if donch else None,
        "upper": donch["upper"] if donch else None,
        "lower": donch["lower"] if donch else None,
        "candle_ts": candles[-1].ts,
        "hist_series": hist[-8:],   # 供"信号详情卡片"画迷你形态图
        "dif_series": dif[-8:],
        "close_series": closes[-8:],  # 供卖点峰值预测做价格外推
        # 研究标签（只记录，不参与任何闸门/评分/排序；见 signal_tags）：
        #  spread_atr = (DIF−DEA)/ATR —— 用户说的"势头强"是已确立趋势（扩散），策略抓的是加速初期（柱体）；
        #  ret_7d     = 过去 7 天涨幅% —— "大涨之后有大跌"的前提变量，也是"追高"的度量。
        "spread_atr": (dif[-1] - dea[-1]) / atr_last,
        "ret_7d": _ret_n_bars(closes, n7),
    })

    # ① 波动过滤：ATR 过大（新上市/极端行情币）直接跳过，防止止损/止盈价越界
    if m["atr_pct"] > st.max_atr_pct:
        reasons.append(f"ATR%{m['atr_pct']:.1f}>{st.max_atr_pct}（波动过大）")

    # ② DIF 陡峭度
    if slope is None:
        reasons.append("斜率不可用")
    else:
        ok = slope >= st.dif_slope_min if direction == "long" else slope <= -st.dif_slope_min
        if not ok:
            reasons.append(f"斜率{slope:.3f}未达±{st.dif_slope_min}")

    # ② 入场口径
    if st.entry_mode in ("A", "AB"):
        if not (st.hist_run_min <= run <= st.hist_run_max):
            reasons.append(f"柱第{run}根∉[{st.hist_run_min},{st.hist_run_max}]")
        if st.require_dif_above_dea:
            same_side = dif[-1] > dea[-1] if direction == "long" else dif[-1] < dea[-1]
            if not same_side:
                reasons.append("DIF未在DEA正确一侧")
    if st.entry_mode in ("B", "AB"):
        ok_cross = cross is not None and st.cross_bars_min <= cross <= st.cross_bars_max
        if not ok_cross:
            cross_str = "-" if cross is None else str(cross)
            reasons.append(f"距交叉{cross_str}根∉[{st.cross_bars_min},{st.cross_bars_max}]")

    # ③ 通道位置与空间
    if donch is None:
        reasons.append("通道数据不足")
    else:
        if direction == "long":
            lo, hi = st.channel_long_min, st.channel_long_max
        else:
            lo, hi = st.channel_short_min, st.channel_short_max
        if not (lo <= donch["p"] <= hi):
            reasons.append(f"通道位置{donch['p']:.2f}∉[{lo},{hi}]")
        room = donch["room_up_pct"] if direction == "long" else donch["room_down_pct"]
        if room < st.min_room_pct:
            reasons.append(f"对侧空间{room:.1f}%<{st.min_room_pct}%")

    return EvalResult(direction, passed=not reasons, fail_reasons=reasons, metrics=m)


def potential_score(metrics: dict, turnover_usdt: float | None = None) -> dict:
    """入场时的"潜力评分"（0~100），只用于多个信号里挑哪个做，不改变入场条件。

    组成：波动空间 40 + 未过度透支 40 + 流动性 20
    - 波动越大，后续可走空间越大（ATR% 6% 记满，超过仍会被 max_atr_pct 拦）
    - 柱体/ATR 越小越好：柱体相对波动过大 = 已经透支，容易买在末端
    - 成交额越大，滑点越小

    时间外验证（240天/25币 3906 信号）：A 档(≥75) 均盈亏 +1.04%/笔、胜率 41.2%、PF 1.21，
    全体信号 -0.06%；B 档 -0.19%，C/D 档 -0.55%。
    """
    atr_pct = float(metrics.get("atr_pct") or 0)
    hist = abs(float(metrics.get("hist") or 0))
    atr = float(metrics.get("atr") or 0)
    hist_atr = (hist / atr) if atr > 0 else None

    vol_pts = 40.0 * min(max(atr_pct, 0) / 6.0, 1.0)
    over_pts = 20.0 if hist_atr is None else 40.0 * (1.0 - min(max(hist_atr, 0) / 0.5, 1.0))
    if turnover_usdt and turnover_usdt > 0:
        liq_pts = 20.0 * min(max(math.log10(turnover_usdt / 1e6), 0) / 2.0, 1.0)
    else:
        liq_pts = 10.0

    score = round(vol_pts + over_pts + liq_pts, 1)
    grade = "A" if score >= 75 else "B" if score >= 60 else "C" if score >= 45 else "D"
    return {"score": score, "grade": grade,
            "vol_pts": round(vol_pts, 1), "over_pts": round(over_pts, 1),
            "liq_pts": round(liq_pts, 1),
            "hist_atr": round(hist_atr, 3) if hist_atr is not None else None}


def btc_context(candles: list[Candle], cfg: NS) -> dict | None:
    """BTC 4H 上下文：24h 涨跌幅 + MACD 柱体方向（+1/0/-1）。

    用途：山寨币的短线走势高度受 BTC 牵引——BTC 柱体方向与信号同向时顺风，
    反向时逆风。此处只产出客观数值；是否加分/减分由 config [btc] 控制。
    """
    st = cfg.strategy
    if len(candles) < max(cfg.general.min_bars, 7):
        return None
    closes = [c.close for c in candles]
    macd = ind.compute_macd(closes, st.macd_fast, st.macd_slow, st.macd_signal)
    h = macd["hist"][-1]
    if h is None or closes[-7] <= 0:
        return None
    return {
        "chg24": (closes[-1] / closes[-7] - 1.0) * 100.0,
        "hist_sign": 1 if h > 0 else (-1 if h < 0 else 0),
    }


def _grade_of(score: float) -> str:
    return "A" if score >= 75 else "B" if score >= 60 else "C" if score >= 45 else "D"


def make_signal(inst_id: str, result: EvalResult, cfg: NS,
                turnover_usdt: float | None = None,
                btc_ctx: dict | None = None) -> dict:
    """把通过的评估结果转成可执行信号（含止损/止盈价、潜力评分与触发理由）。

    btc_ctx：monitor 每 60s 拉一次的 BTC 上下文（strategy.btc_context 的返回值）。
    当 config [btc].enabled 时，BTC 柱体方向与信号同向加分、反向减分（clamp 0~100）。
    """
    from . import risk

    m = result.metrics
    sl, tp = risk.sl_tp_prices(m["close"], m["atr"], result.direction, cfg)
    pot = potential_score(m, turnover_usdt)
    bcfg = cfg.get("btc") or {}
    if bcfg.get("enabled") and btc_ctx:
        sign = btc_ctx.get("hist_sign") or 0
        long = result.direction == "long"
        if (long and sign > 0) or (not long and sign < 0):
            adj = float(bcfg.get("score_adj", 10.0))
        elif (long and sign < 0) or (not long and sign > 0):
            adj = -float(bcfg.get("score_adj", 10.0))
        else:
            adj = 0.0
        if adj:
            pot = dict(pot)
            pot["score"] = round(min(100.0, max(0.0, pot["score"] + adj)), 1)
            pot["grade"] = _grade_of(pot["score"])
            pot["btc_adj"] = round(adj, 1)
    m = dict(m)
    if btc_ctx:
        m["btc"] = btc_ctx
    return {
        "inst_id": inst_id,
        "direction": result.direction,
        "side": "buy" if result.direction == "long" else "sell",
        "ref_price": m["close"],
        "atr": m["atr"],
        "sl_price": sl,
        "tp_price": tp,
        "candle_ts": m["candle_ts"],
        "metrics": m,
        "peak_forecast": forecast_peak(m, result.direction, cfg),
        "potential": pot,
        "reasons": [
            f"斜率{m['slope']:.3f}",
            f"柱第{m['hist_run']}根",
            f"通道位置{m['p']:.2f}",
            f"对侧空间{m['room_pct']:.1f}%",
        ],
    }


# 参考基率：来自 120 天回测（"柱缩1根出场 + 止盈2R"组合的参数扫描结果）
# 仅作历史统计参考，不是对本币/本次交易的收益预测
REF_STATS = "参考基率（历史回测）：胜率≈38% | 均盈+14% | 均亏-12% | 盈亏比≈1.23（不构成收益承诺）"

_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def _spark(values: list) -> str:
    """把最近若干数值画成迷你走势条（用于展示 MACD 柱/DIF 的形态）。"""
    vals = [v for v in values if v is not None]
    if not vals:
        return "-"
    lo, hi = min(vals), max(vals)
    if hi <= lo:
        return _SPARK_BLOCKS[3] * len(vals)
    return "".join(_SPARK_BLOCKS[int((v - lo) / (hi - lo) * (len(_SPARK_BLOCKS) - 1))]
                   for v in vals)


def _chg_pct(a: float, b: float) -> str:
    return f"{(b / a - 1) * 100:+.1f}%"


# ---------------- 盘中卖点预警与峰值预测 ----------------

def forecast_peak(metrics: dict, direction: str, cfg: NS) -> dict | None:
    """开仓时的粗略"卖点预测"：把柱体增量(Δhist)线性外推到 0，估计动能见顶还有几根。

    逻辑（多头口径，空头镜像）：
    - Δhist = 本根柱 − 上根柱，即"加速度的增量"；Δhist 持续为正 = 柱体还在放大
    - 取最近 3 个 Δhist 拟合趋势：增量还在加速 → 暂无法外推；增量在收缩 → 外推到 0 的根数
    - 价格外推用最近数根的平均每根涨幅（动量延续的粗略假设）

    返回 {"bars", "price", "delta_hist", "note"}；数据不足返回 None。
    """
    hist = [h for h in (metrics.get("hist_series") or []) if h is not None]
    closes = [c for c in (metrics.get("close_series") or []) if c is not None]
    if len(hist) < 4 or not closes:
        return None
    deltas = [hist[i] - hist[i - 1] for i in range(len(hist) - 3, len(hist))]
    d_last = deltas[-1]
    slope = (deltas[-1] - deltas[0]) / 2.0   # 增量每根的变化量
    long = direction == "long"
    expanding = d_last > 0 if long else d_last < 0
    if not expanding:
        return {"bars": 0, "price": closes[-1], "delta_hist": d_last,
                "note": "柱体增量已停滞/逆向，动能峰值可能就在当前柱附近"}
    if slope == 0 or (slope > 0 if long else slope < 0):
        return {"bars": None, "price": None, "delta_hist": d_last,
                "note": "柱体增量仍在放大（加速中），暂无法外推见顶时间"}
    bars = min(abs(d_last / slope), 8.0)
    # 价格外推：最近 k 根的平均每根涨跌幅
    k = min(len(closes) - 1, 4) or 1
    avg_chg = (closes[-1] - closes[-1 - k]) / k
    price = closes[-1] + avg_chg * bars
    pct = (price / closes[-1] - 1.0) * 100.0
    return {"bars": round(bars, 1), "price": price, "delta_hist": d_last,
            "pct": pct, "note": f"增量线性外推：约 {bars:.1f} 根后动能见顶"}


def evaluate_sell_warning(direction: str, candles: list[Candle], live_price: float,
                          extreme_price: float | None, cfg: NS,
                          entry_price: float | None = None) -> list[dict]:
    """盘中卖点预警（60s 轮询调用，只产生提示，不自动平仓——由人工确认）。

    三类预警（多头口径，空头镜像）：
    - momentum 动能衰减：未收盘柱的临时值 < 上一根收盘柱（"加速度的增量"转负）
    - shape    形态破坏：临时柱 ≤ 0（DIF 跌破 DEA，"DIF 包住 DEA"的形态不在了）
    - trail    盘中回撤：最新价从持仓极值回撤 ≥ trail_atr_mult × ATR（仅曾有浮盈时）

    candles 为已收盘 K 线；live_price 为最新价（被当作未收盘柱的临时收盘价）。
    返回 [{"type", "message"}]；无预警返回 []。
    """
    sp = cfg.get("sell_predict") or {}
    if not sp.get("enabled", True):
        return []
    if not live_price or live_price <= 0 or len(candles) < cfg.general.min_bars:
        return []
    st = cfg.strategy
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    atr_last = ind.atr(highs, lows, closes, st.atr_period)[-1]
    closed = ind.compute_macd(closes, st.macd_fast, st.macd_slow, st.macd_signal)
    prev_hist = closed["hist"][-1]
    prov = ind.compute_macd(closes + [float(live_price)],
                            st.macd_fast, st.macd_slow, st.macd_signal)
    prov_hist = prov["hist"][-1]
    if atr_last is None or prev_hist is None or prov_hist is None:
        return []

    long = direction == "long"
    warnings: list[dict] = []

    if sp.get("momentum", True):
        decayed = prov_hist < prev_hist if long else prov_hist > prev_hist
        if decayed:
            warnings.append({
                "type": "momentum",
                "message": (f"动能衰减：本柱临时柱 {prov_hist:.6g} 已低于上根收盘柱 "
                            f"{prev_hist:.6g}（增量转负，接近动能峰值）"),
            })

    if sp.get("shape", True):
        broken = prov_hist <= 0 if long else prov_hist >= 0
        if broken:
            warnings.append({
                "type": "shape",
                "message": "形态破坏：临时柱已过零轴（DIF 跌破 DEA），趋势形态不再完整",
            })

    if sp.get("trail", True) and extreme_price and atr_last > 0:
        had_profit = True
        if entry_price:
            had_profit = (extreme_price > entry_price) if long else (extreme_price < entry_price)
        if had_profit:
            retr = float(sp.get("trail_atr_mult", 1.0)) * atr_last
            level = (extreme_price - retr) if long else (extreme_price + retr)
            hit = live_price <= level if long else live_price >= level
            if hit:
                warnings.append({
                    "type": "trail",
                    "message": (f"盘中回撤：现价 {live_price:.6g} 已从极值 "
                                f"{extreme_price:.6g} 回撤 {retr:.6g}"
                                f"（{sp.get('trail_atr_mult', 1.0)}×ATR）"),
                })
    return warnings


def signal_headline(sig: dict) -> str:
    """决策行（一行看全决策要素）：币名+方向 ｜ 现价 ｜ 潜力分 ｜ 止盈 ｜ 止损。

    通知弹窗、确认提示、信号卡首行共用同一口径——用户在任何一处看到的第一行
    都包含全部决策要素，详情卡再按这个顺序逐项展开。
    """
    d = sig.get("direction")
    parts = [f"{sig.get('inst_id', '?')} {'做多' if d == 'long' else '做空'}"]
    if sig.get("ref_price"):
        parts.append(f"现价 {sig['ref_price']:.6g}")
    pot = sig.get("potential") or {}
    if pot:
        parts.append(f"潜力 {pot['score']:.0f}({pot['grade']})")
    if sig.get("tp_price"):
        parts.append(f"止盈 {sig['tp_price']:.6g}")
    if sig.get("sl_price"):
        parts.append(f"止损 {sig['sl_price']:.6g}")
    return " ｜ ".join(parts)


def signal_tags(m: dict | None, direction: str | None = None) -> str:
    """研究标签（一行、只记录不决策）："扩散 ±x.xx ATR ｜ 7日 ±x.x%［注记］"。

    - 扩散 = (DIF−DEA)/ATR：用户经验①"势头强不怕逆转"的操作化。240 天数据：≥0.5 的上行状态
      赢时更肥（P(>+15%) 7% vs 1%）但 P(负) 仍 ~49%——是凸性不是准确率，且只在多头侧成立。
    - 7日 = 过去 7 天涨幅%（带符号，负数即跌幅）：用户经验②"大涨之后有大跌"的前提变量，
      也是"追高"的度量。240 天数据对两个方向都是**非单调**的：
        多头  ≥+30%  → 7 日均 -0.2%/-2.3%，P(负) 56~60%   —— "追高"（用户自己的警告）
        多头  ≤-40%  → 7 日均 -3.6%，P(<-15%) 40%         —— "飞刀"：跌得最狠的不是反弹档
        多头 -40~-25% → 7 日均 +3.2%，P(负) 41%            —— 反弹倾斜在这一档
        空头  ≥+40%  → 次日 60% 跌，但 7 日再涨 >15% 仍 12% —— "抛物线后"：倾斜不是必然
      注记只标极端档，是对用户自己规则的提醒，不是买卖指令。
    影子评测（scripts/shadow_signals.py【四】）按这一行回收标签，做 标签×结果 对照。
    无数据返回空串（调用方据此决定是否输出）。
    """
    m = m or {}
    parts = []
    if m.get("spread_atr") is not None:
        parts.append(f"扩散 {m['spread_atr']:+.2f} ATR")
    r = m.get("ret_7d")
    if r is not None:
        note = ""
        if direction == "long":
            note = "（追高）" if r >= 30.0 else ("（飞刀）" if r <= -40.0 else "")
        elif direction == "short":
            note = "（抛物线后）" if r >= 40.0 else ""
        parts.append(f"7日 {r:+.1f}%{note}")
    return " ｜ ".join(parts)


def _tp_rule_text(cfg: NS) -> str:
    """止盈定价规则的短文本（卡片里标注止盈价是怎么定的）。"""
    r = cfg.risk
    if r.tp_mode == "bars":
        return f"{r.get('tp_bars_mult', 1.5)}×ATR"
    if r.tp_mode == "atr":
        return f"{r.tp_atr_mult}×ATR"
    if r.tp_mode == "rr":
        return f"{r.tp_rr}R"
    return ""


def trade_pnl(entry: float, exit_px: float, notional: float, lev: float,
              direction: str = "long") -> dict:
    """手动口径的单笔盈亏估算：名义 notional、交易所最大杠杆 lev。

    - notional 是敞口（张数×面值×价格），**不是保证金**；保证金 = notional / lev。
    - 收益率（保证金口径）= 价格涨跌 × lev，随杠杆线性放大——但它只是分母不同。
    - 手续费按双边 taker 0.05% 在名义上扣；资金费不计（持仓方向/时长未知）。
    返回 {move_pct, pnl_usdt, margin_usdt, pnl_margin_pct}。
    """
    sign = 1.0 if direction == "long" else -1.0
    move = (exit_px / entry - 1.0) * sign
    fee = 2 * 0.0005 * notional
    margin = notional / lev if lev > 0 else notional
    pnl = move * notional - fee
    return {"move_pct": move * 100.0, "pnl_usdt": pnl, "margin_usdt": margin,
            "pnl_margin_pct": (pnl / margin * 100.0) if margin else 0.0}


def format_signal_card(sig: dict, cfg: NS) -> str:
    """信号详情卡：首行=决策要素（币/方向/现价/潜力/止盈/止损），
    其后按首行顺序逐项解析（现价→潜力→止盈→止损），再补入场逻辑与环境仓位。
    """
    m = sig.get("metrics") or {}
    d = sig.get("direction")
    lev_bot = cfg.risk.leverage                    # 机器人自己下单用的杠杆
    lev_known = sig.get("max_lever") is not None
    lev_max = float(sig.get("max_lever") or lev_bot)   # 交易所对该合约给出的最大杠杆（逐币不同）
    acct_lev = sig.get("acct_lever")                   # 账户对该币当前的杠杆设置（可能低于最大）
    equity = sig.get("equity_usdt")
    # 手动口径（用户的实际打法）：把"权益×上阵比例"当**名义敞口**，最大杠杆只决定锁多少保证金。
    notional = sig.get("margin_est_usdt") or cfg.risk.margin_per_trade_usdt
    entry = sig.get("ref_price")
    sl = sig.get("sl_price")
    tp = sig.get("tp_price")
    lines = [f"【信号】{signal_headline(sig)}"]

    # ── 现价：价格所处的地形 ──
    atr = m.get("atr")
    atr_pct = m.get("atr_pct")
    if entry:
        atr_s = f"ATR {atr:.6g}（{atr_pct:.1f}%）" if atr and atr_pct is not None else "ATR -"
        bar_ms = BAR_MS.get(cfg.general.bar, 0)
        bar_s = ""
        if m.get("candle_ts") and bar_ms:
            dt = datetime.fromtimestamp((m["candle_ts"] + bar_ms) / 1000, tz=timezone.utc)
            bar_s = f" ｜ 基于 {dt:%m-%d %H:%M} UTC 收盘柱"
        if lev_known:
            lev_s = f"最大杠杆 {lev_max:g}x"
            if lev_bot != lev_max:
                lev_s += f"（机器人 {lev_bot:g}x）"
            if acct_lev and abs(acct_lev - lev_max) > 1e-9:
                lev_s += f"｜账户当前 {acct_lev:g}x"
        else:
            lev_s = f"最大杠杆未知（按 {lev_max:g}x 计）"
        lines.append(f"▶ 现价 {entry:.6g}：{atr_s} ｜ {lev_s}{bar_s}")
    if m.get("upper") and m.get("lower") and m.get("p") is not None:
        lines.append(f"   通道（近{cfg.strategy.donchian_n}根）：下沿 {m['lower']:.6g}"
                     f" ─ 位置 {m['p']:.2f} ─ 上沿 {m['upper']:.6g}")
        room = m.get("room_pct")
        if room is not None:
            grade = "高" if room >= 20 else ("中" if room >= 10 else "低")
            lines.append(f"   到对侧空间 {room:.1f}% → 评级 {grade}")

    # ── 潜力：为什么是它 ──
    pot = sig.get("potential")
    if pot:
        base = pot["vol_pts"] + pot["over_pts"] + pot["liq_pts"]
        detail = (f"波动 {pot['vol_pts']:.0f} + 不透支 {pot['over_pts']:.0f}"
                  f" + 流动性 {pot['liq_pts']:.0f}")
        adj = pot.get("btc_adj")
        if adj:
            detail += f" = {base:.0f}（含 BTC {'顺风' if adj > 0 else '逆风'} {adj:+.0f}）"
        lines.append(f"▶ 潜力 {pot['score']:.0f}/100（{pot['grade']} 档）：{detail}")

    # ── 止盈 / 止损：两个出口的定价（手动口径：名义 = 权益×上阵比例，最大杠杆只换算保证金） ──
    gain_usdt = loss_usdt = None
    if entry and tp:
        g = trade_pnl(entry, tp, notional, lev_max, d or "long")
        gain_usdt = g["pnl_usdt"]
        rule = _tp_rule_text(cfg)
        rule_s = f"（{rule}）" if rule else ""
        eq_s = f"权益 {g['pnl_usdt'] / equity * 100:+.1f}% ｜ " if equity else ""
        lines.append(f"▶ 止盈 {tp:.6g}：{_chg_pct(entry, tp)}{rule_s} → 约 {gain_usdt:+.1f}U"
                     f"（{eq_s}保证金 {g['pnl_margin_pct']:+.0f}%，"
                     f"{lev_max:g}x 保证金 {g['margin_usdt']:.2f}U）")
    else:
        lines.append("▶ 止盈：不设固定价，按出场信号（柱体缩短 / DIF 拐头）离场")
    if entry and sl:
        l = trade_pnl(entry, sl, notional, lev_max, d or "long")
        loss_usdt = l["pnl_usdt"]
        rr_s = ""
        if gain_usdt is not None and loss_usdt:
            rr_s = f" ｜ 盈亏比 ≈ {abs(gain_usdt) / abs(loss_usdt):.1f}:1"
        eq_s = f"权益 {l['pnl_usdt'] / equity * 100:+.1f}% ｜ " if equity else ""
        warn = "；逐仓会先强平（全仓由权益承担）" if abs(l["pnl_margin_pct"]) > 100 else ""
        lines.append(f"▶ 止损 {sl:.6g}：{_chg_pct(entry, sl)}（{cfg.risk.atr_mult_sl}×ATR）"
                     f" → 约 {loss_usdt:+.1f}U（{eq_s}保证金 {l['pnl_margin_pct']:+.0f}%，"
                     f"{lev_max:g}x 保证金 {l['margin_usdt']:.2f}U）{rr_s}{warn}")
        # 账户当前杠杆低于最大时：金额不变（名义固定），只有保证金与百分比变——把两个数都给出来
        if acct_lev and entry and tp and abs(acct_lev - lev_max) > 1e-9:
            g2 = trade_pnl(entry, tp, notional, acct_lev, d or "long")
            l2 = trade_pnl(entry, sl, notional, acct_lev, d or "long")
            lines.append(f"   按账户当前 {acct_lev:g}x：止盈 {g2['pnl_usdt']:+.1f}U ／ "
                         f"止损 {l2['pnl_usdt']:+.1f}U（金额不变；保证金 {g2['margin_usdt']:.2f}U，"
                         f"百分比 ×{acct_lev / lev_max:.2f}）")

    # ── 入场逻辑：为什么是现在 ──
    run = m.get("hist_run")
    arrow = "↑" if d == "long" else "↓"
    parts = []
    if run is not None:
        parts.append(f"柱第{run}根放大{arrow}（窗口{cfg.strategy.hist_run_min}~{cfg.strategy.hist_run_max}）")
    if m.get("slope") is not None:
        parts.append(f"斜率 {m['slope']:.3f}")
    if m.get("cross_bars") is not None:
        parts.append(f"距{'金叉' if d == 'long' else '死叉'} {m['cross_bars']}根")
    if parts:
        lines.append("▶ 入场逻辑：" + " ｜ ".join(parts))
    hist_series = m.get("hist_series") or []
    dif_series = m.get("dif_series") or []
    if hist_series:
        lines.append(f"   柱形（近{len(hist_series)}根）{_spark(hist_series)}"
                     f" ｜ DIF形（近{len(dif_series)}根）{_spark(dif_series)}")
    raw = []
    if m.get("dif") is not None:
        raw.append(f"DIF {m['dif']:.6g}")
    if m.get("dea") is not None:
        raw.append(f"DEA {m['dea']:.6g}")
    if m.get("hist") is not None:
        raw.append(f"柱 {m['hist']:.6g}")
    if raw:
        lines.append("   " + " ｜ ".join(raw))
    tag = signal_tags(m, d)
    if tag:
        lines.append("   标签 " + tag)

    # ── 环境与仓位 ──
    env = []
    btc = m.get("btc")
    if btc:
        sign = btc.get("hist_sign") or 0
        trend = "上涨" if sign > 0 else ("下跌" if sign < 0 else "走平")
        rel = ("同向顺风" if (d == "long") == (sign > 0) and sign != 0 else
               ("反向逆风" if sign != 0 else "中性"))
        env.append(f"BTC 上下文：24h {btc['chg24']:+.1f}%，柱体{trend} → 与本信号{rel}")
    if sig.get("margin_est_usdt"):
        pct = cfg.risk.get("equity_deploy_pct", 88.0)
        head = f"权益 {equity:.0f}U × {pct:g}% = " if equity else ""
        env.append(f"仓位口径（手动）：{head}名义 {notional:.0f}U → {lev_max:g}x 保证金 "
                   f"{notional / lev_max:.2f}U（机器人按 {lev_bot:g}x 下单，口径不同）")
    peak = sig.get("peak_forecast")
    if peak:
        if peak.get("bars") is None or not peak.get("bars"):
            env.append(f"卖点预测：{peak['note']}")
        else:
            pct = peak.get("pct")
            pct_s = (f"，届时价格粗估 {peak['price']:.6g}（{pct:+.1f}%）"
                     if pct is not None else "")
            env.append(f"卖点预测：{peak['note']}{pct_s}（线性外推，仅供参考）")
    if env:
        lines.append("▶ 环境与仓位：")
        lines.extend("   " + e for e in env)

    lines.append("")
    lines.append(REF_STATS)
    return "\n".join(lines)


def evaluate_exit(direction: str, candles: list[Candle], cfg: NS,
                  bars_held: int | None = None) -> dict | None:
    """出场评估（每根 K 线收盘调用一次）。返回 {"reason", "candle_ts", "close"} 或 None。

    bars_held：已持有根数（调用方根据开仓时间计算），配合 max_hold_bars 做最长持有保护。
    """
    st = cfg.strategy
    if len(candles) < cfg.general.min_bars:
        return None
    closes = [c.close for c in candles]

    # 最长持有（可选）：到点就出，防止"走不动"信号迟迟不出现
    mh = int(st.get("max_hold_bars", 0) or 0)
    if mh > 0 and bars_held is not None and bars_held >= mh:
        return {"reason": f"最长持有{mh}根", "candle_ts": candles[-1].ts, "close": closes[-1]}

    macd = ind.compute_macd(closes, st.macd_fast, st.macd_slow, st.macd_signal)
    dif, hist = macd["dif"], macd["hist"]
    if hist[-1] is None or dif[-1] is None:
        return None

    reverse_dir = "short" if direction == "long" else "long"
    shrink = ind.hist_run(hist, reverse_dir)                  # 柱体逆向连续放大 = 逆向缩短
    turn = ind.dif_turn_run(dif, down=(direction == "long"))  # DIF 逆向连续拐头

    reason = None
    if shrink >= st.exit_hist_shrink_bars:
        reason = f"柱体逆向缩短{shrink}根"
    elif turn >= st.exit_dif_turn_bars:
        reason = f"DIF逆向拐头{turn}根"
    if reason is None:
        return None
    return {"reason": reason, "candle_ts": candles[-1].ts, "close": closes[-1]}
