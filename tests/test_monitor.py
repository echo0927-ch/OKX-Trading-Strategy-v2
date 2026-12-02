"""monitor 桩测试：
- 持仓合约从行情列表消失（疑似下架）→ 强提醒，每小时至多一次。
- 信号递出纪律（2026-11-29 前向影子评测后落地）：每根柱只决策一次（级联修复）、
  无止损信号不递、过期信号不递、股票/PreIPO 永续处理策略。

场景原型（2026-11-14 实测）：PIEVERSE-USDT-SWAP 20:01 还在发入场信号，
23:29 已从 tickers/instruments/candles 三处消失。若当时持有它：
止损单会被交易所撤销，退出失去控制权——必须 error 级提醒人工介入。
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

from src import notify, risk, strategy
from src.config import load_config
from src.monitor import Monitor
from src.okx_client import OkxApiError
from src.state import State
from src.trader import Trader

BAR_MS = 14_400_000


class StubClient:
    """最小行情桩：tickers 成功返回但不含持仓合约 XXX（模拟下架）；K线一律 51001。"""

    def __init__(self):
        self.tickers = [
            # 一个 24h 涨跌 0% 的流动合约：进流动池但不进多空池 → 不触发评估路径
            {"instId": "BTC-USDT-SWAP", "last": "100", "open24h": "100",
             "volCcy24h": "3000000"},
        ]

    def get_tickers(self, inst_type: str = "SWAP") -> list:
        return self.tickers

    def get_candles(self, inst_id: str, bar: str = "4H", limit: int = 300) -> list:
        raise OkxApiError("51001", "Instrument ID doesn't exist")

    def get_instruments(self, inst_type: str = "SWAP", inst_id: str | None = None) -> list:
        return []   # 无类别/杠杆信息：股票过滤与最大杠杆均按未知处理


def _make_monitor(tmp_path, events: list):
    cfg = load_config()
    cfg["_root"] = str(tmp_path)          # state/logs 落到临时目录，不碰真实文件
    cfg.runtime["notify_macos"] = False   # 测试不发系统通知
    cfg["notify_email"]["enabled"] = False   # 测试不发邮件（下架告警会真发，见 conftest）
    log = logging.getLogger("test_monitor")
    log.setLevel(logging.INFO)
    client = StubClient()
    state = State(cfg, env="demo", logger=log)
    state.add_position({
        "inst_id": "XXX-USDT-SWAP", "direction": "long",
        "entry_price": 1.0, "sl_price": 0.9, "sz": 10,
    })
    trader = Trader(client, cfg, state, dry_run=True, logger=log)
    mon = Monitor(cfg, client, trader, state, log,
                  confirm_fn=lambda p: False, on_event=events.append)
    return mon, state


def test_dead_instrument_alerts_once_per_hour(tmp_path):
    events: list[dict] = []
    mon, state = _make_monitor(tmp_path, events)

    mon.run_once()
    errs = [e for e in events if e.get("type") == "log" and e.get("level") == "error"
            and "疑似下架" in e.get("message", "")]
    assert len(errs) == 1, f"第一轮应触发一次强提醒，实际 {len(errs)}"
    assert "XXX-USDT-SWAP" in errs[0]["message"]

    # 同一小时内第二轮：不重复提醒
    mon.run_once()
    errs = [e for e in events if e.get("type") == "log" and e.get("level") == "error"
            and "疑似下架" in e.get("message", "")]
    assert len(errs) == 1, "同一小时第二轮不应重复提醒"

    # 持仓不自动移除（交易所可能仍有交割流程，须人工确认后处理）
    assert state.get_position("XXX-USDT-SWAP") is not None


def test_alive_instrument_no_alert(tmp_path):
    """行情里仍有该合约时不误报（价格正常在场）。"""
    events: list[dict] = []
    mon, state = _make_monitor(tmp_path, events)
    # 给桩补上持仓合约的行情（24h 0%，不会进多空池）
    mon.client.tickers.append({"instId": "XXX-USDT-SWAP", "last": "1.0",
                               "open24h": "1.0", "volCcy24h": "3000000"})
    mon.run_once()
    errs = [e for e in events if e.get("type") == "log" and e.get("level") == "error"
            and "疑似下架" in e.get("message", "")]
    assert errs == [], "合约仍在行情列表时不应触发出架提醒"


# ---------------- 信号递出纪律 ----------------

def _uptrend() -> list[float]:
    """60 根震荡 + 末尾 5 根温和加速上行（与 test_strategy 同源，末收 108.0）。"""
    closes = [100.0 + 5.0 * math.sin(i / 3.0) for i in range(60)]
    closes += [101.0, 102.0, 103.5, 105.5, 108.0]
    return closes


def _permissive(cfg) -> None:
    """放开全部入场闸门：这里只测 monitor 的递出纪律，不测策略本身。"""
    cfg.general["min_bars"] = 40
    cfg.strategy["donchian_n"] = 20
    cfg.strategy["entry_mode"] = "A"
    cfg.strategy["hist_run_min"] = 1
    cfg.strategy["hist_run_max"] = 60
    cfg.strategy["dif_slope_min"] = 0.0001
    cfg.strategy["channel_long_min"] = -10.0
    cfg.strategy["channel_long_max"] = 10.0
    cfg.strategy["channel_short_min"] = -10.0
    cfg.strategy["channel_short_max"] = 10.0
    cfg.strategy["min_room_pct"] = -10.0
    cfg.strategy["require_dif_above_dea"] = False


class SignalStubClient:
    """能产生"通过"信号的行情桩。K 线由合成收盘价生成，末根对齐到 last_ts（已收盘柱的开盘时刻）。"""

    def __init__(self, tickers: list[dict], last_ts: int, categories: dict[str, int] | None = None,
                 levers: dict[str, str] | None = None):
        self.tickers = tickers
        self.last_ts = last_ts
        self.categories = categories or {}
        self.levers = levers or {}
        self.instruments_calls = 0

    def get_tickers(self, inst_type: str = "SWAP") -> list:
        return self.tickers

    def get_candles(self, inst_id: str, bar: str = "4H", limit: int = 300) -> list:
        closes = _uptrend()
        n = len(closes)
        return [[str(self.last_ts - (n - 1 - i) * BAR_MS), str(c), str(c), str(c), str(c),
                 "1", "1", str(c), "1"] for i, c in enumerate(closes)]

    def get_instruments(self, inst_type: str = "SWAP", inst_id: str | None = None) -> list:
        self.instruments_calls += 1
        # 覆盖全部 ticker（类别未知默认 1=加密），并给每个合约最大杠杆 75
        return [{"instId": t["instId"],
                 "instCategory": str(self.categories.get(t["instId"], 1)),
                 "lever": self.levers.get(t["instId"], "75")} for t in self.tickers]

    def get_balance(self, ccy: str = "USDT") -> dict:
        return {"totalEq": "1000"}   # margin_mode=equity 时信号卡要估算保证金


def _ticker(inst: str, last: float = 108.0) -> dict:
    return {"instId": inst, "last": str(last), "open24h": "100", "volCcy24h": "50000000"}


def _make_signal_monitor(tmp_path, events: list, tickers: list[dict], last_ts: int,
                         categories: dict[str, int] | None = None, delay_ms: int = 60_000,
                         levers: dict[str, str] | None = None):
    cfg = load_config()
    cfg["_root"] = str(tmp_path)
    cfg.runtime["notify_macos"] = False
    cfg["notify_email"]["enabled"] = False   # 测试不发邮件（真实路径会调用 send_event_email）
    cfg["btc"]["enabled"] = False            # 不拉 BTC K 线
    _permissive(cfg)
    log = logging.getLogger("test_monitor_signals")
    client = SignalStubClient(tickers, last_ts, categories, levers)
    state = State(cfg, env="demo", logger=log)
    trader = Trader(client, cfg, state, dry_run=True, logger=log)
    mon = Monitor(cfg, client, trader, state, log, confirm_fn=lambda p: False, on_event=events.append)
    delivered: list[dict] = []
    mon._handle_entry = delivered.append        # 只记录递出，不走通知/确认/下单
    mon._now_ms = lambda: last_ts + BAR_MS + delay_ms   # 收盘柱之后 delay_ms 毫秒
    return mon, state, delivered


def _logs(events: list[dict], key: str) -> list[dict]:
    return [e for e in events if e.get("type") == "log" and key in e.get("message", "")]


def test_cascade_one_signal_per_bar(tmp_path):
    """同柱两个通过的信号：只递评分最高的一个，且落选者盖戳——第二轮不再补递（级联修复）。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    tickers = [_ticker("AAA-USDT-SWAP"), _ticker("BBB-USDT-SWAP")]   # 两者都有效，仅评分排序决定谁被选
    mon, state, delivered = _make_signal_monitor(tmp_path, events, tickers, last_ts)
    assert mon.cfg.runtime["pick_best_only"] is True

    mon.run_once()
    assert len(delivered) == 1, "pick_best_only 下每轮只递一个"
    # 两个通过的候选都盖了戳（修复前落选者不盖戳，下一轮继续合格）
    assert state.last_candle_ts("AAA-USDT-SWAP") == last_ts
    assert state.last_candle_ts("BBB-USDT-SWAP") == last_ts

    mon.run_once()
    assert len(delivered) == 1, "同一根柱第二轮不应补递落选信号（级联）"


def test_cascade_off_delivers_all(tmp_path):
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(
        tmp_path, events, [_ticker("AAA-USDT-SWAP"), _ticker("BBB-USDT-SWAP")], last_ts)
    mon.cfg.runtime["pick_best_only"] = False
    mon.run_once()
    assert len(delivered) == 2


def test_no_sl_signal_is_never_delivered(tmp_path, monkeypatch):
    """止损价为 None（ATR ≥ 价格/atr_mult_sl）的信号不能递到人手里，且本柱不再重复评估。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    monkeypatch.setattr(risk, "sl_tp_prices", lambda *a, **k: (None, None))
    mon, state, delivered = _make_signal_monitor(tmp_path, events, [_ticker("AAA-USDT-SWAP")], last_ts)
    mon.run_once()
    assert delivered == []
    assert len(_logs(events, "无有效止损价")) == 1
    assert state.last_candle_ts("AAA-USDT-SWAP") == last_ts
    mon.run_once()
    assert len(_logs(events, "无有效止损价")) == 1, "同一柱不应重复评估/记日志"


def test_stale_signal_by_delay_skipped(tmp_path):
    """收盘柱 62 分钟后才评估通过的信号（HUMA 2026-11-17 原型）不再递出。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(
        tmp_path, events, [_ticker("AAA-USDT-SWAP")], last_ts, delay_ms=62 * 60_000)
    mon.run_once()
    assert delivered == []
    stale = _logs(events, "已过期")
    assert len(stale) == 1 and "62 分钟" in stale[0]["message"]
    assert state.last_candle_ts("AAA-USDT-SWAP") == last_ts


def test_stale_signal_by_price_deviation_skipped(tmp_path):
    """及时评估但现价已偏离参考价 >1%：不再是回测里的那笔交易，不递。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(
        tmp_path, events, [_ticker("AAA-USDT-SWAP", last=108.0 * 1.013)], last_ts, delay_ms=60_000)
    mon.run_once()
    assert delivered == []
    stale = _logs(events, "已过期")
    assert len(stale) == 1 and "偏离参考价" in stale[0]["message"]


def test_fresh_signal_delivered(tmp_path):
    """对照：收盘后 1 分钟、现价=参考价 → 正常递出，且带止损价。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(tmp_path, events, [_ticker("AAA-USDT-SWAP")], last_ts)
    mon.run_once()
    assert len(delivered) == 1
    assert delivered[0]["inst_id"] == "AAA-USDT-SWAP" and delivered[0]["sl_price"]
    assert state.last_candle_ts("AAA-USDT-SWAP") == last_ts


def test_signal_tags_persisted(tmp_path, monkeypatch):
    """递出的信号带研究标签：卡片末行"标签 扩散 … ｜ 7日 …"（GUI/日志可见），
    signals.jsonl 的 entry_signal 记录带 tags。只记录、不改变任何决策。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(tmp_path, events, [_ticker("AAA-USDT-SWAP")], last_ts)
    records: list[dict] = []
    monkeypatch.setattr(notify, "log_signal", lambda root, rec: records.append(rec))
    monkeypatch.setattr(notify, "send_event_email", lambda *a, **k: False)
    mon.run_once()
    assert len(delivered) == 1
    Monitor._handle_entry(mon, delivered[0])       # 走真实的递出路径（桩里被替换成了 delivered.append）
    card = _logs(events, "标签 ")[0]["message"]
    assert "扩散 " in card and "7日 " in card
    entry = [r for r in records if r["event"] == "entry_signal"][0]
    assert entry["tags"]["spread_atr"] is not None and entry["tags"]["ret_7d"] is not None
    assert entry["tags"]["spread_atr"] == delivered[0]["metrics"]["spread_atr"]


def test_card_uses_real_equity_and_max_lever(tmp_path):
    """手动口径：卡片读真实权益（桩 totalEq=1000）与交易所最大杠杆（桩 75x），
    名义 = 权益×上阵比例，保证金 = 名义÷75。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(tmp_path, events, [_ticker("AAA-USDT-SWAP")], last_ts)
    mon.run_once()
    sig = delivered[0]
    assert sig["max_lever"] == 75.0
    assert sig["equity_usdt"] == 1000.0
    assert sig["margin_est_usdt"] == 880.0          # 1000 × 88%（equity_deploy_pct）
    card = strategy.format_signal_card(sig, mon.cfg)
    assert "最大杠杆 75x" in card
    assert "名义 880U" in card and "75x 保证金 11.73U" in card
    assert "权益 " in card and "保证金 " in card


def test_max_lever_is_per_instrument(tmp_path):
    """最大杠杆逐币读取（BTC 100x / PIEVERSE 20x），绝不写死同一个值。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(
        tmp_path, events, [_ticker("BTC-USDT-SWAP"), _ticker("PIEVERSE-USDT-SWAP")], last_ts,
        levers={"BTC-USDT-SWAP": "100", "PIEVERSE-USDT-SWAP": "20"})
    mon.cfg.runtime["pick_best_only"] = False
    mon.run_once()
    got = {d["inst_id"]: d["max_lever"] for d in delivered}
    assert got == {"BTC-USDT-SWAP": 100.0, "PIEVERSE-USDT-SWAP": 20.0}


def test_stock_tokens_all(tmp_path):
    """all 模式：股票代币照常递出；instruments 仍会拉一次（最大杠杆缓存，6h 内复用）。"""
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(
        tmp_path, events, [_ticker("TSLA-USDT-SWAP")], last_ts, categories={"TSLA-USDT-SWAP": 3})
    mon.cfg.screen["stock_tokens"] = "all"   # 不依赖 config.toml 当前值
    mon.run_once()
    assert len(delivered) == 1
    assert mon.client.instruments_calls == 1, "杠杆缓存每 6h 只拉一次"


def test_stock_tokens_exclude(tmp_path):
    events: list[dict] = []
    last_ts = 1_794_700_000_000 // BAR_MS * BAR_MS
    mon, state, delivered = _make_signal_monitor(
        tmp_path, events, [_ticker("TSLA-USDT-SWAP"), _ticker("BTC-USDT-SWAP")], last_ts,
        categories={"TSLA-USDT-SWAP": 3, "BTC-USDT-SWAP": 1})
    mon.cfg.screen["stock_tokens"] = "exclude"
    mon.run_once()
    assert [d["inst_id"] for d in delivered] == ["BTC-USDT-SWAP"]
    assert len(_logs(events, "排除")) == 1
    ref = _logs(events, "参照(不交易)")
    assert len(ref) == 1 and "TSLA-USDT-SWAP" in ref[0]["message"] and "止盈" in ref[0]["message"], \
        "排除时日志应留一行可读的参照决策行"
    assert mon.client.instruments_calls == 1


def test_stock_tokens_us_session(tmp_path):
    """us_session：收盘柱落在北京 00:00（=ET 11:00，常规时段内）递；北京 08:00（=ET 19:00）不递。"""
    in_session_close = int(datetime(2026, 11, 17, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)   # 北京 11-18 00:00
    off_session_close = int(datetime(2026, 11, 18, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)    # 北京 11-18 08:00
    for close_ms, expect in ((in_session_close, 1), (off_session_close, 0)):
        events: list[dict] = []
        mon, state, delivered = _make_signal_monitor(
            tmp_path, events, [_ticker("TSLA-USDT-SWAP")], close_ms - BAR_MS, categories={"TSLA-USDT-SWAP": 3})
        mon.cfg.screen["stock_tokens"] = "us_session"
        mon.run_once()
        assert len(delivered) == expect, f"收盘 {close_ms}: 期望递出 {expect}，实际 {len(delivered)}"
        if not expect:
            assert len(_logs(events, "不在美股常规时段")) == 1
