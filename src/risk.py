"""风控：仓位换算（保证金 → 合约张数）与止损/止盈价格计算"""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

from .config import NS


def _d(x) -> Decimal:
    return Decimal(str(x))


def round_step_down(value, step) -> Decimal:
    """向下取整到 step 的整数倍（用于张数取整）。"""
    d, s = _d(value), _d(step)
    if s <= 0:
        return d
    return (d / s).to_integral_value(rounding=ROUND_DOWN) * s


def round_to_tick(price, tick_sz) -> str:
    """四舍五入到最小价格变动单位（用于止损触发价等），返回字符串。"""
    p, t = _d(price), _d(tick_sz)
    if t <= 0:
        return format(p.normalize(), "f")
    steps = (p / t).to_integral_value(rounding=ROUND_HALF_UP)
    return format((steps * t).normalize(), "f")


def fmt_sz(sz: Decimal) -> str:
    """张数格式化：去掉多余的 0。"""
    return format(sz.normalize(), "f")


def position_size(margin_usdt, leverage, price, ct_val, lot_sz, min_sz,
                  max_sz=None, max_notional=None) -> Decimal | None:
    """保证金 → 合约张数：sz = floor(保证金×杠杆 / (价格×面值) / lotSz) × lotSz。

    max_notional：名义价值上限（sz×价格×面值），超出则自动压到上限，防止张数算错。
    返回 None 表示不足一张或低于交易所最小下单量。
    """
    try:
        per_contract = _d(price) * _d(ct_val)
        if per_contract <= 0:
            return None
        raw = _d(margin_usdt) * _d(leverage) / per_contract
        sz = round_step_down(raw, lot_sz)
        if max_sz and sz > _d(max_sz):
            sz = round_step_down(max_sz, lot_sz)
        if max_notional:
            cap = round_step_down(_d(max_notional) / per_contract, lot_sz)
            if cap < sz:
                sz = cap
        if sz <= 0:
            return None
        if min_sz and sz < _d(min_sz):
            return None
        return sz
    except (InvalidOperation, ZeroDivisionError, TypeError):
        return None


def sanitize_sl_tp(direction: str, ref_price: float, sl, tp
                   ) -> tuple[float | None, float | None, list[str]]:
    """下单前按 OKX 触发价方向规则复核保护价（补充 sl_tp_prices 的越界保护）。

    - 止损必须落在正确一侧（多：低于现价；空：高于现价），否则返回 None（调用方应放弃开仓）
    - 止盈必须为正且在正确一侧，否则返回 None（只挂止损）
    返回 (sl, tp, notes)；notes 为被修正/拒绝的原因，供日志记录。
    """
    try:
        rp = float(ref_price)
    except (TypeError, ValueError):
        return None, None, ["现价无效"]
    if rp <= 0:
        return None, None, ["现价非正数"]
    notes: list[str] = []
    sl_v = float(sl) if sl is not None else None
    tp_v = float(tp) if tp is not None else None

    if sl_v is None:
        notes.append("缺少止损价")
    elif sl_v <= 0:
        notes.append(f"止损价 {sl_v:g} 非正数")
        sl_v = None
    elif direction == "long" and sl_v >= rp:
        notes.append(f"止损 {sl_v:g} 未低于现价 {rp:g}")
        sl_v = None
    elif direction == "short" and sl_v <= rp:
        notes.append(f"止损 {sl_v:g} 未高于现价 {rp:g}")
        sl_v = None

    if tp_v is not None:
        if tp_v <= 0:
            notes.append(f"止盈 {tp_v:g} 非正数，忽略止盈")
            tp_v = None
        elif direction == "long" and tp_v <= rp:
            notes.append(f"止盈 {tp_v:g} 未高于现价 {rp:g}，忽略止盈")
            tp_v = None
        elif direction == "short" and tp_v >= rp:
            notes.append(f"止盈 {tp_v:g} 未低于现价 {rp:g}，忽略止盈")
            tp_v = None
    return sl_v, tp_v, notes


def trade_margin(cfg: NS, equity: float | None) -> float:
    """单笔保证金：fixed=固定 margin_per_trade_usdt / equity=当前权益×equity_deploy_pct（复利滚动）。

    复利滚动的核心：保证金随权益增长，赢到的钱立即成为下一笔的本金（Kelly 增长口径）。
    - 权益不可得（None/<=0）时回退固定值（保守兜底）
    - 权益缩水时保证金等比例缩水——系统自我节流，不会超权益下注
    - 名义仓位仍受 max_notional_usdt 硬顶约束（绝对安全天花板）
    """
    r = cfg.risk
    mode = r.get("margin_mode", "fixed")
    if mode != "equity" or equity is None or equity <= 0:
        return float(r.margin_per_trade_usdt)
    pct = float(r.get("equity_deploy_pct", 88.0))
    return equity * pct / 100.0


def daily_loss_pct(start_equity, equity) -> float | None:
    """当日盈亏百分比（相对日初权益）。数据缺失返回 None。"""
    try:
        s, e = float(start_equity), float(equity)
    except (TypeError, ValueError):
        return None
    if s <= 0 or e <= 0:
        return None
    return (e / s - 1.0) * 100.0


def daily_loss_hit(start_equity, equity, limit_pct) -> bool:
    """权益较日初回撤是否达到熔断线（limit_pct 为正数，0 表示关闭）。"""
    try:
        lim = float(limit_pct)
    except (TypeError, ValueError):
        return False
    if lim <= 0:
        return False
    p = daily_loss_pct(start_equity, equity)
    return p is not None and p <= -abs(lim)


def sl_tp_prices(entry: float, atr: float, direction: str,
                 cfg: NS) -> tuple[float | None, float | None]:
    """止损/止盈价。SL = entry ∓ atr_mult_sl×ATR；TP 由 tp_mode 决定（默认不设）。

    tp_mode:
    - rr:   entry ± tp_rr × SL距离（盈亏比口径）
    - atr:  entry ± tp_atr_mult × ATR
    - bars: entry ± tp_bars_mult × ATR（短线口径：ATR≈单根4H典型波幅，
            1.5×ATR≈2根内大概率可达、2×ATR≈3根内——具体倍数以 MFE 分位数回测校准）
    """
    r = cfg.risk
    dist = r.atr_mult_sl * atr
    if direction == "long":
        sl = entry - dist
        tp = None
        if r.tp_mode == "rr":
            tp = entry + r.tp_rr * dist
        elif r.tp_mode == "atr":
            tp = entry + r.tp_atr_mult * atr
        elif r.tp_mode == "bars":
            tp = entry + r.get("tp_bars_mult", 1.5) * atr
    else:
        sl = entry + dist
        tp = None
        if r.tp_mode == "rr":
            tp = entry - r.tp_rr * dist
        elif r.tp_mode == "atr":
            tp = entry - r.tp_atr_mult * atr
        elif r.tp_mode == "bars":
            tp = entry - r.get("tp_bars_mult", 1.5) * atr
    # 越界保护：止损价必须为正，否则视为信号无效；止盈价越界则放弃止盈
    if sl <= 0:
        return None, None
    if tp is not None and tp <= 0:
        tp = None
    return sl, tp
