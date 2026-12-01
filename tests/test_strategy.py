"""策略信号测试：用合成 K 线验证通过/拒绝路径（宽松阈值测通路，严格阈值测闸门）"""
import pytest
import math

from src import strategy
from src.config import load_config
from src.market import Candle

BAR_MS = 14_400_000
START = 1_700_000_000_000


def mk_candles(closes: list[float]) -> list[Candle]:
    return [Candle(START + i * BAR_MS, c, c, c, c) for i, c in enumerate(closes)]


def base_cfg():
    cfg = load_config()
    cfg.general["min_bars"] = 40
    cfg.strategy["donchian_n"] = 20
    return cfg


def permissive(cfg):
    """放开全部闸门，只用于验证指标通路与信号构造。"""
    cfg.strategy["entry_mode"] = "A"
    cfg.strategy["hist_run_min"] = 1
    cfg.strategy["hist_run_max"] = 60
    cfg.strategy["dif_slope_min"] = 0.0001
    cfg.strategy["channel_long_min"] = -10.0
    cfg.strategy["channel_long_max"] = 10.0
    cfg.strategy["channel_short_min"] = -10.0
    cfg.strategy["channel_short_max"] = 10.0
    cfg.strategy["min_room_pct"] = -10.0  # 连"越过通道上沿"也放行，仅供通路测试
    cfg.strategy["require_dif_above_dea"] = False
    return cfg


def uptrend_series() -> list[float]:
    """60 根震荡 + 末尾 5 根温和加速上行。"""
    closes = [100.0 + 5.0 * math.sin(i / 3.0) for i in range(60)]
    closes += [101.0, 102.0, 103.5, 105.5, 108.0]
    return closes


def declining_tail() -> list[float]:
    closes = uptrend_series()
    peak = closes[-1]
    for _ in range(4):
        peak *= 0.95
        closes.append(peak)
    return closes


# ---------------- 入场评估 ----------------

def test_insufficient_bars():
    cfg = base_cfg()
    res = strategy.evaluate_entry(mk_candles([100.0] * 30), "long", cfg)
    assert not res.passed
    assert "K线不足" in res.fail_reasons[0]


def test_trade_pnl_manual_denominator():
    """手动口径：名义固定时，75x 与 3x 的 USDT 相同、保证金百分比差 25 倍。
    （ZEC 11-30 实盘对账：128.08U 名义 × +7.89% = +10.10U 毛，与账户 pnl 一致）"""
    long_ = strategy.trade_pnl(751.06, 812.943, 128.08, 75, "long")
    assert long_["move_pct"] == pytest.approx((812.943 / 751.06 - 1) * 100, abs=1e-6)
    assert long_["pnl_usdt"] == pytest.approx(128.08 * 0.082357 - 0.12808, abs=0.01)
    assert long_["margin_usdt"] == pytest.approx(128.08 / 75, abs=1e-6)
    assert long_["pnl_margin_pct"] > 500                     # 8.24% × 75 ≈ 618%（扣费后略低）
    low = strategy.trade_pnl(751.06, 812.943, 128.08, 3, "long")
    assert low["pnl_usdt"] == pytest.approx(long_["pnl_usdt"])          # 名义相同 → 金额相同
    assert low["pnl_margin_pct"] * 25 == pytest.approx(long_["pnl_margin_pct"], rel=1e-9)
    short_ = strategy.trade_pnl(751.06, 704.648, 128.08, 75, "short")
    assert short_["pnl_usdt"] > 0                            # 空头符号正确（价格跌 → 赚）


def test_permissive_passes_and_metrics_filled():
    cfg = permissive(base_cfg())
    cfg.risk["tp_mode"] = "none"  # 本用例只验证入场通路，止盈单独测
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert res.passed, res.fail_reasons
    m = res.metrics
    assert m["slope"] is not None and m["p"] is not None and m["atr"] > 0
    assert m["hist_run"] >= 1

    sig = strategy.make_signal("AAA-USDT-SWAP", res, cfg)
    assert sig["side"] == "buy"
    assert sig["sl_price"] < sig["ref_price"]
    assert sig["tp_price"] is None  # 默认不设止盈

    # 研究标签（只记录不决策）：扩散 = (DIF−DEA)/ATR；7日 = 42 根前收盘→最新的涨幅%（4H）
    assert m["spread_atr"] == pytest.approx((m["dif"] - m["dea"]) / m["atr"])
    closes = uptrend_series()
    assert m["ret_7d"] == pytest.approx((closes[-1] / closes[-43] - 1) * 100)
    assert strategy._ret_n_bars(closes[:42], 42) is None   # 历史不足 → None，不抛
    tag = strategy.signal_tags(m)
    assert "扩散 " in tag and "7日 " in tag
    assert "标签 " + tag in strategy.format_signal_card(sig, cfg)   # 卡片末行、可被影子脚本解析
    assert strategy.signal_tags({}) == "" and strategy.signal_tags(None) == ""
    # 注记只标极端档、按方向：多 ≥+30% 追高 / ≤-40% 飞刀；空 ≥+40% 抛物线后；其余无注记
    assert "（追高）" in strategy.signal_tags({"ret_7d": 35.0}, "long")
    assert "（飞刀）" in strategy.signal_tags({"ret_7d": -45.0}, "long")
    assert "（抛物线后）" in strategy.signal_tags({"ret_7d": 45.0}, "short")
    for r, d in ((35.0, "short"), (-45.0, "short"), (10.0, "long"), (35.0, None)):
        assert "（" not in strategy.signal_tags({"ret_7d": r}, d)


def test_hist_run_gate_rejects():
    cfg = permissive(base_cfg())
    cfg.strategy["hist_run_min"] = 7
    cfg.strategy["hist_run_max"] = 9   # 序列里不可能连续放大到 7~9 根
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert not res.passed
    assert any("柱第" in r for r in res.fail_reasons)


def test_channel_gate_rejects_at_top():
    cfg = permissive(base_cfg())
    cfg.strategy["channel_long_max"] = 0.01  # 要求价格几乎贴通道下沿
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert not res.passed
    assert any("通道位置" in r for r in res.fail_reasons)


def test_room_gate_rejects():
    cfg = permissive(base_cfg())
    cfg.strategy["min_room_pct"] = 1000.0
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert not res.passed
    assert any("对侧空间" in r for r in res.fail_reasons)


def test_short_rejects_uptrend_by_slope():
    cfg = permissive(base_cfg())
    cfg.strategy["dif_slope_min"] = 0.05
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "short", cfg)
    assert not res.passed
    assert any("斜率" in r for r in res.fail_reasons)


def test_mode_b_gate_rejects():
    cfg = permissive(base_cfg())
    cfg.strategy["entry_mode"] = "B"
    cfg.strategy["cross_bars_min"] = 500
    cfg.strategy["cross_bars_max"] = 600  # 距今 500 根以上，不可能
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert not res.passed
    assert any("距交叉" in r for r in res.fail_reasons)


def test_max_atr_gate_rejects():
    cfg = permissive(base_cfg())
    cfg.strategy["max_atr_pct"] = 0.0001  # 任何波动都判过大 → 必被拦
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert not res.passed
    assert any("波动过大" in r for r in res.fail_reasons)


def test_format_signal_card():
    cfg = permissive(base_cfg())
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert res.passed, res.fail_reasons
    sig = strategy.make_signal("AAA-USDT-SWAP", res, cfg)
    card = strategy.format_signal_card(sig, cfg)
    assert "【信号】AAA-USDT-SWAP 做多" in card
    for kw in ("通道", "止损", "DIF", "柱形", "潜力", "参考基率"):
        assert kw in card, f"卡片缺少 {kw}"


def test_signal_headline_decision_elements():
    """决策行：一行看全决策要素（币/方向/现价/潜力/止盈/止损），与卡片首行一致。"""
    cfg = permissive(base_cfg())
    cfg.risk["tp_mode"] = "bars"
    cfg.risk["tp_bars_mult"] = 2.0
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    assert res.passed, res.fail_reasons
    sig = strategy.make_signal("AAA-USDT-SWAP", res, cfg, turnover_usdt=50_000_000)
    head = strategy.signal_headline(sig)
    assert head.startswith("AAA-USDT-SWAP 做多")
    for kw in ("现价", "潜力", "止盈", "止损"):
        assert kw in head, f"决策行缺少 {kw}"
    # 卡片首行 = 【信号】+ 决策行
    card = strategy.format_signal_card(sig, cfg)
    assert card.splitlines()[0] == f"【信号】{head}"
    # 无固定止盈（tp_mode=none）时决策行省略止盈、卡片仍给出说明
    cfg2 = permissive(base_cfg())
    cfg2.risk["tp_mode"] = "none"
    res2 = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg2)
    sig2 = strategy.make_signal("AAA-USDT-SWAP", res2, cfg2)
    assert "止盈" not in strategy.signal_headline(sig2)
    assert "按出场信号" in strategy.format_signal_card(sig2, cfg2)


# ---------------- 出场评估 ----------------

def test_exit_none_while_still_accelerating():
    cfg = base_cfg()
    res = strategy.evaluate_exit("long", mk_candles(uptrend_series()), cfg)
    assert res is None


def test_exit_triggers_on_decline():
    cfg = base_cfg()
    cfg.strategy["exit_hist_shrink_bars"] = 1
    cfg.strategy["exit_dif_turn_bars"] = 1
    ex = strategy.evaluate_exit("long", mk_candles(declining_tail()), cfg)
    assert ex is not None
    assert "reason" in ex and "candle_ts" in ex


def test_max_hold_bars():
    cfg = base_cfg()
    cfg.strategy["max_hold_bars"] = 3
    # 持有 3 根 → 触发最长持有出场（即使趋势仍在加速）
    ex = strategy.evaluate_exit("long", mk_candles(uptrend_series()), cfg, bars_held=3)
    assert ex is not None and "最长持有" in ex["reason"]
    # 持有 2 根 → 不触发
    assert strategy.evaluate_exit("long", mk_candles(uptrend_series()), cfg, bars_held=2) is None


# ---------------- 盘中卖点预警 ----------------

def crash_series(bars: int = 12) -> list[float]:
    """60 根横盘后连续崩跌（hist 深度为负）。bars=5 时柱仍在扩张（崩跌初期），
    bars=12 时柱已开始收缩（跌势动能衰竭）。"""
    closes = [100.0 + 1.0 * math.sin(i / 3.0) for i in range(60)]
    px = closes[-1]
    for _ in range(bars):
        px *= 0.97
        closes.append(px)
    return closes


def test_sell_warning_none_while_accelerating():
    cfg = base_cfg()
    candles = mk_candles(uptrend_series())
    live = candles[-1].close * 1.01   # 盘中继续上行 → 无任何预警
    warns = strategy.evaluate_sell_warning("long", candles, live, live, cfg,
                                           entry_price=100.0)
    assert warns == []


def test_sell_warning_momentum_shape_on_crash():
    cfg = base_cfg()
    # 崩跌初期：柱体负值仍在扩张，多头盘中继续被砸 → 动能衰减 + 形态破坏同时预警
    candles = mk_candles(crash_series(bars=5))
    live = candles[-1].close * 0.98
    warns = strategy.evaluate_sell_warning("long", candles, live, live, cfg)
    types = {w["type"] for w in warns}
    assert "momentum" in types          # 临时柱低于上根收盘柱
    assert "shape" in types             # 临时柱过零轴（DIF 跌破 DEA）


def test_sell_warning_short_mirror():
    cfg = base_cfg()
    # 空头口径：崩跌初期对 short 是顺势（负柱仍在扩张），盘中继续跌 → 无预警
    candles = mk_candles(crash_series(bars=5))
    live = candles[-1].close * 0.98
    warns = strategy.evaluate_sell_warning("short", candles, live, live, cfg,
                                           entry_price=candles[-1].close * 1.10)
    assert warns == []


def test_sell_warning_trail_retrace():
    cfg = base_cfg()
    candles = mk_candles(uptrend_series())
    atr = strategy.ind.atr([c.high for c in candles], [c.low for c in candles],
                           [c.close for c in candles], cfg.strategy.atr_period)[-1]
    extreme = candles[-1].close + 5.0
    live = extreme - 2.0 * atr          # 回撤 2×ATR > 默认阈值 1×ATR
    warns = strategy.evaluate_sell_warning("long", candles, live, extreme, cfg,
                                           entry_price=candles[-1].close)
    assert any(w["type"] == "trail" for w in warns)

    # 从未有过浮盈（极值低于入场价）→ 不提醒回撤，交给止损逻辑
    warns2 = strategy.evaluate_sell_warning("long", candles, live, candles[-1].close * 0.99,
                                            cfg, entry_price=candles[-1].close)
    assert not any(w["type"] == "trail" for w in warns2)


def test_sell_warning_disabled_switch():
    cfg = base_cfg()
    cfg.sell_predict["enabled"] = False
    candles = mk_candles(crash_series())
    warns = strategy.evaluate_sell_warning("long", candles, candles[-1].close * 0.98,
                                           candles[-1].close, cfg)
    assert warns == []


# ---------------- 峰值预测 ----------------

def _peak_metrics(hist, closes):
    return {"hist_series": hist, "close_series": closes}


def test_forecast_peak_accelerating_unpredictable():
    out = strategy.forecast_peak(_peak_metrics([0.10, 0.20, 0.35, 0.55],
                                               [100, 101, 102, 103.5]), "long", base_cfg())
    assert out is not None and out["bars"] is None
    assert "暂无法外推" in out["note"]


def test_forecast_peak_decaying_increment():
    out = strategy.forecast_peak(_peak_metrics([0.10, 0.30, 0.45, 0.50],
                                               [100, 101, 102, 103]), "long", base_cfg())
    assert out is not None and out["bars"] is not None
    assert 0 < out["bars"] <= 8
    assert out["price"] > 103           # 沿近期动量向上外推
    assert out["delta_hist"] == pytest.approx(0.05)


def test_forecast_peak_stalled():
    out = strategy.forecast_peak(_peak_metrics([0.10, 0.30, 0.50, 0.48],
                                               [100, 101, 102, 103]), "long", base_cfg())
    assert out is not None and out["bars"] == 0
    assert "停滞" in out["note"]


def test_forecast_peak_short_mirror():
    out = strategy.forecast_peak(_peak_metrics([-0.10, -0.30, -0.45, -0.50],
                                               [103, 102, 101, 100]), "short", base_cfg())
    assert out is not None and out["bars"] is not None
    assert out["price"] < 100           # 空头沿动量向下外推


def test_signal_contains_peak_forecast():
    cfg = permissive(base_cfg())
    cfg.risk["tp_mode"] = "none"
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    sig = strategy.make_signal("AAA-USDT-SWAP", res, cfg)
    assert "peak_forecast" in sig
    card = strategy.format_signal_card(sig, cfg)
    assert "卖点预测" in card


# ---------------- 潜力评分 ----------------

def test_potential_score_high_vs_low():
    good = strategy.potential_score({"atr_pct": 5.0, "hist": 0.1, "atr": 1.0}, 100_000_000)
    bad = strategy.potential_score({"atr_pct": 0.5, "hist": 0.6, "atr": 1.0}, 1_000_000)
    assert good["score"] > bad["score"] + 40
    assert good["grade"] == "A" and bad["grade"] == "D"


def test_potential_score_grades():
    # 波动满分 + 柱体占比很低 + 流动性满分 → A
    a = strategy.potential_score({"atr_pct": 6.0, "hist": 0.01, "atr": 1.0}, 100_000_000)
    assert a["score"] >= 75 and a["grade"] == "A"
    # 波动很低 + 柱体相对波动很大（透支）→ D
    d = strategy.potential_score({"atr_pct": 0.8, "hist": 0.9, "atr": 1.0}, 2_000_000)
    assert d["score"] < 45 and d["grade"] == "D"


def test_potential_score_legacy_golden():
    """金样本：固定输入 → 固定输出，锁死既有的 40/40/20 评分公式。

    评分直接决定"多个信号里挑哪一个"，属于选币逻辑。任何人改动这三个系数，
    这个测试必须先红——这是 MEMORY 七点五"回测库升级会悄悄改指标定义"的教训落成的防线。
    """
    m = {"atr_pct": 5.0, "hist": 0.06, "atr": 1.0}
    pot = strategy.potential_score(m, 50_000_000)
    assert pot["vol_pts"] == 33.3                      # 40 × min(5/6, 1)
    assert pot["over_pts"] == 35.2                     # 40 × (1 − 0.06/0.5)
    assert pot["liq_pts"] == 17.0                      # 20 × min(log10(50)/2, 1)
    assert pot["score"] == 85.5                        # 33.3 + 35.2 + 17.0
    assert pot["grade"] == "A"
    assert set(pot) == {"score", "grade", "vol_pts", "over_pts", "liq_pts", "hist_atr"}


def test_no_scoring_or_sizing_switches_in_config():
    """config.toml 里不该出现任何"评分口径/自适应仓位"开关。

    这类开关即使默认关闭，也让生产路径多了一条"可以被改"的岔路。
    研究结论只在回测里验证，不许以任何形式挂进实盘配置。
    """
    cfg = load_config()
    assert cfg.strategy.get("score_mode") is None
    assert cfg.risk.get("adaptive_exposure") is None
    assert cfg.risk.get("risk_budget_pct") is None


def test_make_signal_includes_potential():
    cfg = permissive(base_cfg())
    cfg.risk["tp_mode"] = "none"
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    sig = strategy.make_signal("AAA-USDT-SWAP", res, cfg, turnover_usdt=50_000_000)
    pot = sig["potential"]
    assert 0 <= pot["score"] <= 100 and pot["grade"] in ("A", "B", "C", "D")
    card = strategy.format_signal_card(sig, cfg)
    assert "潜力" in card and "/100" in card


# ---------------- BTC 影响因子 ----------------

def test_btc_context_basic():
    cfg = base_cfg()
    ctx = strategy.btc_context(mk_candles(uptrend_series()), cfg)
    assert ctx is not None
    assert "chg24" in ctx and "hist_sign" in ctx
    assert ctx["hist_sign"] in (-1, 0, 1)


def test_make_signal_btc_adjustment():
    cfg = permissive(base_cfg())
    cfg.risk["tp_mode"] = "none"
    cfg.btc["enabled"] = True
    cfg.btc["score_adj"] = 10.0
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    base = strategy.make_signal("AAA-USDT-SWAP", res, cfg, turnover_usdt=50_000_000)
    s0 = base["potential"]["score"]
    # BTC 柱体向上（与多头同向）→ 加分；向下（反向）→ 减分
    up = strategy.make_signal("AAA-USDT-SWAP", res, cfg, 50_000_000,
                              btc_ctx={"chg24": 2.0, "hist_sign": 1})
    down = strategy.make_signal("AAA-USDT-SWAP", res, cfg, 50_000_000,
                                btc_ctx={"chg24": -2.0, "hist_sign": -1})
    assert up["potential"]["score"] == min(100.0, s0 + 10)
    assert down["potential"]["score"] == max(0.0, s0 - 10)
    assert up["potential"]["btc_adj"] == 10.0
    assert down["potential"]["btc_adj"] == -10.0
    assert up["metrics"]["btc"]["hist_sign"] == 1
    # 开关关闭 → 不调整
    cfg.btc["enabled"] = False
    off = strategy.make_signal("AAA-USDT-SWAP", res, cfg, 50_000_000,
                               btc_ctx={"chg24": 2.0, "hist_sign": 1})
    assert off["potential"]["score"] == s0
    assert "btc_adj" not in off["potential"]


def test_signal_card_manual_sizing():
    """信号卡：margin_est_usdt（=权益×上阵比例）按**名义**显示，最大杠杆只换算保证金。"""
    cfg = permissive(base_cfg())
    cfg.risk["tp_mode"] = "bars"
    res = strategy.evaluate_entry(mk_candles(uptrend_series()), "long", cfg)
    sig = strategy.make_signal("AAA-USDT-SWAP", res, cfg)
    sig["margin_est_usdt"] = 264.0
    sig["max_lever"] = 75
    sig["equity_usdt"] = 300.0
    card = strategy.format_signal_card(sig, cfg)
    assert "仓位口径（手动）" in card and "名义 264U" in card and "75x 保证金 3.52U" in card
    assert "最大杠杆 75x（机器人 3x）" in card
