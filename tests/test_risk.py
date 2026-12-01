"""仓位换算与止损/止盈价测试"""
from src import risk
from src.config import load_config


def test_position_size_basic():
    # 保证金 100U × 3x = 300U 名义；价格 100，面值 0.01 → 300/(100×0.01)=300 张
    sz = risk.position_size(100, 3, 100.0, 0.01, 1, 1)
    assert risk.fmt_sz(sz) == "300"


def test_position_size_rounding_down_to_lot():
    # 300 / (102.5×0.01) = 292.68 → lotSz=10 向下取整 = 290
    sz = risk.position_size(100, 3, 102.5, 0.01, 10, 1)
    assert risk.fmt_sz(sz) == "290"


def test_position_size_below_min():
    assert risk.position_size(100, 3, 100.0, 0.01, 1, 500) is None


def test_position_size_zero_notional():
    assert risk.position_size(0.001, 3, 50000.0, 0.01, 1, 1) is None
    assert risk.position_size(100, 3, 0, 0.01, 1, 1) is None


def test_round_step_down():
    assert risk.round_step_down(292.68, 10) == 290
    assert risk.round_step_down(0.9, 1) == 0


def test_round_to_tick():
    assert risk.round_to_tick(123.456, 0.1) == "123.5"
    assert risk.round_to_tick(123.454, 0.01) == "123.45"
    assert risk.round_to_tick(123.6, 1) == "124"
    assert risk.round_to_tick(0.000012345, 0.00000001) == "0.00001235"


def test_sl_tp_prices():
    cfg = load_config()
    cfg.risk["tp_mode"] = "none"
    sl, tp = risk.sl_tp_prices(100.0, 2.0, "long", cfg)
    assert sl == 97.0 and tp is None
    sl, tp = risk.sl_tp_prices(100.0, 2.0, "short", cfg)
    assert sl == 103.0 and tp is None

    cfg.risk["tp_mode"] = "rr"
    cfg.risk["tp_rr"] = 2.0
    sl, tp = risk.sl_tp_prices(100.0, 2.0, "long", cfg)
    assert sl == 97.0 and abs(tp - 106.0) < 1e-9  # 100 + 2×(100-97)

    cfg.risk["tp_mode"] = "atr"
    cfg.risk["tp_atr_mult"] = 3.0
    sl, tp = risk.sl_tp_prices(100.0, 2.0, "short", cfg)
    assert sl == 103.0 and abs(tp - 94.0) < 1e-9  # 100 - 3×2


def test_trade_margin_fixed_and_equity():
    """margin_mode: fixed=固定保证金 / equity=权益×比例（复利滚动）。"""
    cfg = load_config()
    cfg.risk["margin_mode"] = "fixed"
    assert risk.trade_margin(cfg, 999.0) == cfg.risk.margin_per_trade_usdt

    cfg.risk["margin_mode"] = "equity"
    cfg.risk["equity_deploy_pct"] = 88.0
    # 权益 113.6U × 88% ≈ 99.97U：与原固定 100U 行为无缝衔接
    assert abs(risk.trade_margin(cfg, 113.6) - 99.968) < 0.01
    # 复利：权益翻倍 → 保证金翻倍
    assert abs(risk.trade_margin(cfg, 227.2) - 199.936) < 0.01
    # 权益缩水 → 等比例节流
    assert abs(risk.trade_margin(cfg, 50.0) - 44.0) < 1e-9
    # 权益不可得 / 非法 → 回退固定值（保守兜底）
    assert risk.trade_margin(cfg, None) == cfg.risk.margin_per_trade_usdt
    assert risk.trade_margin(cfg, 0.0) == cfg.risk.margin_per_trade_usdt
    assert risk.trade_margin(cfg, -5.0) == cfg.risk.margin_per_trade_usdt


def test_sl_tp_prices_bars_mode():
    """tp_mode=bars：短线止盈 = N×ATR（2~3 根内可达口径）。"""
    cfg = load_config()
    cfg.risk["tp_mode"] = "bars"
    cfg.risk["tp_bars_mult"] = 1.5
    sl, tp = risk.sl_tp_prices(100.0, 2.0, "long", cfg)
    assert sl == 97.0 and abs(tp - 103.0) < 1e-9   # 100 + 1.5×2
    sl, tp = risk.sl_tp_prices(100.0, 2.0, "short", cfg)
    assert sl == 103.0 and abs(tp - 97.0) < 1e-9   # 100 - 1.5×2
    # 越界保护同样生效：空头止盈算成负数 → 丢弃止盈只保留止损
    sl, tp = risk.sl_tp_prices(10.0, 20.0, "short", cfg)
    assert sl == 40.0 and tp is None


def test_sl_tp_invalid_prices():
    """极端波动（ATR 与价格同量级）时的越界保护。"""
    cfg = load_config()
    cfg.risk["tp_mode"] = "rr"
    cfg.risk["tp_rr"] = 2.0
    # 多单：1.5×ATR 距离超过价格 → 止损价为负 → 信号整体无效
    sl, tp = risk.sl_tp_prices(10.0, 10.0, "long", cfg)
    assert sl is None and tp is None
    # 空单：止损价有效（+15=25），止盈价越界为负 → 只保留止损
    sl, tp = risk.sl_tp_prices(10.0, 10.0, "short", cfg)
    assert sl == 25.0 and tp is None


# ---------------- 下单前保护价复核 ----------------

def test_sanitize_sl_tp_valid():
    sl, tp, notes = risk.sanitize_sl_tp("long", 100.0, 97.0, 106.0)
    assert sl == 97.0 and tp == 106.0 and notes == []
    sl, tp, notes = risk.sanitize_sl_tp("short", 100.0, 103.0, 94.0)
    assert sl == 103.0 and tp == 94.0 and notes == []


def test_sanitize_sl_tp_wrong_side_rejects_sl():
    # 多头止损跑到现价上方 → 必须拒绝整笔开仓（不能裸奔）
    sl, tp, notes = risk.sanitize_sl_tp("long", 100.0, 101.0, 106.0)
    assert sl is None and any("未低于现价" in n for n in notes)
    # 空头止损跑到现价下方
    sl, _, notes = risk.sanitize_sl_tp("short", 100.0, 99.0, 94.0)
    assert sl is None and any("未高于现价" in n for n in notes)


def test_sanitize_sl_tp_drops_bad_tp_only():
    # 空头止盈算成负数（ZAMA 案例）→ 只丢弃止盈，保留止损
    sl, tp, notes = risk.sanitize_sl_tp("short", 100.0, 115.0, -8.3)
    assert sl == 115.0 and tp is None
    assert any("非正数" in n for n in notes)
    # 止盈在错误一侧 → 同样只丢弃止盈
    sl, tp, _ = risk.sanitize_sl_tp("long", 100.0, 97.0, 99.0)
    assert sl == 97.0 and tp is None


def test_sanitize_sl_tp_missing_sl():
    sl, tp, notes = risk.sanitize_sl_tp("long", 100.0, None, None)
    assert sl is None and any("缺少止损" in n for n in notes)


# ---------------- 名义价值上限 ----------------

def test_position_size_max_notional():
    # 100U×3x=300U 名义，价格 100/面值 0.01 → 300 张；上限 150U → 压到 150 张
    sz = risk.position_size(100, 3, 100.0, 0.01, 1, 1, max_notional=150)
    assert risk.fmt_sz(sz) == "150"
    # 上限高于需求时不压缩
    sz = risk.position_size(100, 3, 100.0, 0.01, 1, 1, max_notional=1000)
    assert risk.fmt_sz(sz) == "300"
    # 压缩后低于最小下单量 → None
    assert risk.position_size(100, 3, 100.0, 0.01, 1, 200, max_notional=10) is None


# ---------------- 当日亏损熔断 ----------------

def test_daily_loss_pct():
    assert abs(risk.daily_loss_pct(1000, 950) + 5.0) < 1e-9
    assert abs(risk.daily_loss_pct(1000, 1100) - 10.0) < 1e-9
    assert risk.daily_loss_pct(0, 100) is None


def test_daily_loss_hit():
    assert risk.daily_loss_hit(1000, 949, 5.0)
    assert not risk.daily_loss_hit(1000, 951, 5.0)
    assert not risk.daily_loss_hit(1000, 900, 0)      # 0=关闭
    assert risk.daily_loss_hit(1000, 900, -5.0) is False  # 负值视为关闭


