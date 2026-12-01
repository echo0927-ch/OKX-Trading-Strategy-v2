"""回测研究口径测试：R 统计、集中度告警、研究库写入列对齐

被测代码在 research/（离线研究包），与生产脚本 src/backtest.py 完全隔离。
"""
import pytest

from research import backtest_research as backtest


def test_r_summary_basic():
    s = backtest.r_summary([1.0, -0.5, 0.5, None])
    assert s["r_n"] == 3
    assert s["r_mean"] == pytest.approx(1.0 / 3)
    assert s["r_total"] == pytest.approx(1.0)
    assert s["r_sd"] is not None and s["r_sd"] > 0
    assert s["r_t"] is not None


def test_r_summary_ignores_none():
    # 缺 R 的样本（如老数据无止损价）不得计入分母，否则均值会被系统性稀释
    a = backtest.r_summary([0.5, 0.5])
    b = backtest.r_summary([0.5, 0.5, None, None])
    assert a["r_n"] == b["r_n"] == 2
    assert a["r_mean"] == b["r_mean"]


def test_r_summary_empty():
    s = backtest.r_summary([])
    assert s["r_n"] == 0
    assert s["r_mean"] is None and s["r_t"] is None and s["top20_share"] is None


def test_r_summary_thick_tail_concentration():
    # 20 笔 1R + 5 笔 0R → top20 占比 100%，对应报告里的"厚尾警告"
    s = backtest.r_summary([1.0] * 20 + [0.0] * 5)
    assert s["top20_share"] == pytest.approx(100.0)


def test_r_summary_negative_total_has_no_share():
    s = backtest.r_summary([-1.0, -1.0])
    assert s["top20_share"] is None      # 总 R 为负时占比无意义


def test_replay_default_returns_pair_and_no_rejected():
    """默认调用（不传 selection_mode / record_rejected）仍返回二元组，且不产生未成交记录。

    这锁住的是"旧调用方式不会被新逻辑搞坏"，而不是回测收益数字——数字要靠跑真数据验证。
    """
    from src.config import load_config

    trades, rejected = backtest.replay(load_config(), {}, [])
    assert trades == [] and rejected == []


def test_research_row_matches_placeholders():
    """防 MEMORY 七点八踩过的坑：INSERT 占位符数量与列数不一致。"""
    ts = 1_700_000_000_000
    t = backtest.Trade("X-USDT-SWAP", "long", ts, 100.0,
                       ts + 14_400_000, 101.0, "止盈", 1.0, 1)
    row = backtest._research_row(t, 240)
    assert len(row) == backtest._INSERT_SQL.count("?")


def test_research_row_pending_signal_has_null_exit():
    """未成交信号（selected=0）没有出场价与盈亏，这些列必须写 None 而不是 0。"""
    ts = 1_700_000_000_000
    t = backtest.Trade("Y-USDT-SWAP", "short", ts, 50.0, 0, 0.0, "未成交", 0.0, 0,
                       selected=0, reject_reason="outranked", rank_in_round=3)
    row = backtest._research_row(t, 240)
    assert len(row) == backtest._INSERT_SQL.count("?")
    assert row[7] is None and row[8] is None    # exit_px / exit_ts
    assert row[-2] == 0                         # selected
    assert row[-1] == "outranked"               # reject_reason


def test_research_row_keeps_r_fields():
    """R 口径字段必须落库，否则研究库失去唯一推荐度量。"""
    ts = 1_700_000_000_000
    t = backtest.Trade("Z-USDT-SWAP", "long", ts, 100.0, ts + 14_400_000, 106.0,
                       "止盈", 18.0, 1, sl_px=94.0, r_unit_pct=18.0, r_mult=1.0)
    row = backtest._research_row(t, 240)
    assert row[5] == 94.0        # sl_px
    assert row[25] == 18.0       # r_unit_pct
    assert row[26] == 1.0        # r_mult
