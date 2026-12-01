"""监控引擎：扫描 → 信号 → 通知 → 确认 → 下单；持仓监控与出场/止损提醒。

CLI（main.py）与图形界面（gui.py）共用同一套逻辑：
- 确认方式通过 confirm_fn 注入（CLI=终端 y/n；GUI=界面按钮 + 超时）
- 关键事件通过 on_event 回调推送给调用方（GUI 用于刷新界面）
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Callable

from . import market, notify, risk, strategy
from .config import NS
from .okx_client import OkxApiError, OkxClient
from .state import State
from .trader import Trader


class Monitor:
    def __init__(self, cfg: NS, client: OkxClient, trader: Trader, state: State,
                 logger: logging.Logger, confirm_fn: Callable[[str], bool],
                 auto: bool = False, on_event: Callable[[dict], None] | None = None):
        self.cfg = cfg
        self.client = client
        self.trader = trader
        self.state = state
        self.log = logger
        self.confirm_fn = confirm_fn
        self.auto = auto
        self.on_event = on_event
        bar = cfg.general.bar
        self.cache = market.CandleCache(market.BAR_MS[bar])
        self._inst_cat: dict[str, int] = {}     # instId → instCategory（3=股票/PreIPO 永续）
        self._inst_lever: dict[str, float] = {}  # instId → 交易所最大杠杆（信号卡手动口径用）
        self._inst_cat_at = 0.0
        self._acct_lever: dict[str, float] = {}  # instId → 账户当前杠杆设置（逐币，6h 缓存）
        self._acct_lever_at: dict[str, float] = {}

    # ---------------- 基础 ----------------

    def _now_ms(self) -> int:
        return int(time.time() * 1000)

    def _stale_reason(self, sig: dict, last: float | None) -> str | None:
        """信号时效检查：返回过期原因，None=仍有效。

        候选池每轮按实时涨跌重建，一个币可能在收盘柱之后 1~4 小时才入池、才被评估，
        卡片上的参考价/止损/止盈却仍锚定在收盘价上。按规则应"下一根开盘入场"的交易，
        此时已不是回测里的那笔交易（HUMA 2026-11-17：收盘后 62 分钟递出，用户再追高 6.7%）。
        两道闸：距收盘柱的分钟数；递出时现价相对参考价的偏离（任一方向）。
        """
        rt = self.cfg.runtime
        max_delay = float(rt.get("signal_max_delay_min", 15) or 0)
        max_dev = float(rt.get("signal_max_dev_pct", 1.0) or 0)
        close_ms = int(sig["candle_ts"]) + market.BAR_MS[self.cfg.general.bar]
        delay_min = (self._now_ms() - close_ms) / 60_000.0
        if max_delay and delay_min > max_delay:
            return f"收盘柱已过去 {delay_min:.0f} 分钟（上限 {max_delay:.0f}）"
        ref = float(sig.get("ref_price") or 0)
        if max_dev and ref > 0 and last:
            dev = (last / ref - 1.0) * 100.0
            if abs(dev) > max_dev:
                return f"现价 {last:.6g} 偏离参考价 {ref:.6g} 达 {dev:+.2f}%（上限 ±{max_dev:.2f}%）"
        return None

    def _refresh_instrument_categories(self) -> None:
        """合约类别缓存（instCategory：1=加密 3=股票/PreIPO 永续），每 6 小时刷新一次。"""
        now = time.time()
        if self._inst_cat and now - self._inst_cat_at < 6 * 3600:
            return
        try:
            rows = self.client.get_instruments("SWAP")
        except OkxApiError as e:
            self._log(f"合约类别刷新失败（股票代币过滤按未知处理）: {e}", "warning")
            self._inst_cat_at = now  # 失败也延后重试，别每轮打接口
            return
        cat = {r.get("instId"): int(r.get("instCategory") or 0) for r in rows if r.get("instId")}
        lev = {r.get("instId"): float(r.get("lever") or 0) for r in rows if r.get("instId")}
        if cat:
            self._inst_cat = cat
        if lev:
            self._inst_lever = lev
        self._inst_cat_at = now

    def _get_acct_lever(self, inst_id: str) -> float | None:
        """账户对该合约的**当前**杠杆设置（逐币，6h 缓存）；读不到返回 None。

        交易所最大杠杆来自 instruments.lever（每币不同，3~100x）；账户当前设置可能更低
        （例如 BTC 允许 100x、账户设的是 10x）。卡片按"最大杠杆"算收益、同时显示账户设置，
        两者不一致时给出按账户设置的金额与保证金。
        """
        now = time.time()
        cached = self._acct_lever.get(inst_id)
        if cached is not None and now - self._acct_lever_at.get(inst_id, 0) < 6 * 3600:
            return cached
        try:
            rows = self.client.request("GET", "/api/v5/account/leverage-info",
                                       params={"instId": inst_id, "mgnMode": "cross"}, auth=True)
        except (OkxApiError, AttributeError):
            return None
        for r in rows or []:
            if str(r.get("mgnMode")) == "cross":
                try:
                    v = float(r.get("lever") or 0)
                except (TypeError, ValueError):
                    v = 0.0
                if v > 0:
                    self._acct_lever[inst_id] = v
                    self._acct_lever_at[inst_id] = now
                    return v
        return None

    def _stock_token_skip(self, inst_id: str, candle_ts: int) -> str | None:
        """股票/PreIPO 永续（instCategory=3）的处理策略；返回跳过原因，None=不跳过。

        [screen].stock_tokens: all=照常 / us_session=收盘柱须落在美股常规时段(ET 一~五 9:30-16:00)
        / exclude=完全排除。类别未知的合约不拦。
        """
        mode = str(self.cfg.screen.get("stock_tokens", "all") or "all").lower()
        if mode == "all":
            return None
        self._refresh_instrument_categories()
        if self._inst_cat.get(inst_id) != 3:
            return None
        if mode == "exclude":
            return "股票/PreIPO 永续已按配置排除"
        if mode == "us_session":
            from zoneinfo import ZoneInfo
            close = datetime.fromtimestamp((candle_ts + market.BAR_MS[self.cfg.general.bar]) / 1000,
                                           tz=ZoneInfo("America/New_York"))
            minutes = close.hour * 60 + close.minute
            if close.weekday() < 5 and 9 * 60 + 30 <= minutes < 16 * 60:
                return None
            return f"收盘柱 {close:%a %H:%M} ET 不在美股常规时段"
        return None

    def _emit(self, etype: str, **payload) -> None:
        if self.on_event:
            try:
                self.on_event({"type": etype, **payload})
            except Exception as e:  # 界面回调出错不能影响交易循环
                self.log.warning("事件回调失败: %s", e)

    def _log(self, msg: str, level: str = "info") -> None:
        getattr(self.log, level, self.log.info)(msg)
        self._emit("log", level=level, message=msg)

    def _notify(self, title: str, message: str) -> None:
        if self.cfg.runtime.notify_macos:
            notify.notify_macos(title, message, self.cfg.runtime.notify_sound)

    def _confirm(self, prompt: str) -> bool:
        if self.auto:
            self._log("（全自动模式）自动确认：" + prompt)
            return True
        return self.confirm_fn(prompt)

    def prepare(self) -> str:
        """启动前准备：账户模式检测 + 持仓对账。返回账户持仓模式。"""
        pos_mode = self.trader.account_pos_mode()
        acct_lv = str(self.trader.account_config().get("acctLv", "-"))
        self._log(f"账户持仓模式: {pos_mode} | 账户模式级别: acctLv={acct_lv} | "
                  f"环境: {self.cfg.general.env} | "
                  f"dry_run={self.trader.dry_run} | auto={self.auto}")
        if acct_lv == "1":
            self._log("⚠️ 当前是「简单交易模式」(acctLv=1)，不支持合约交易：请到 OKX 网站/App "
                      "把账户模式切换为「单币种保证金模式」后再下单（切换后重启本程序）", "error")
        self.trader.reconcile()
        self._emit("positions", positions=self.state.open_positions())
        return pos_mode

    # ---------------- 信号处理 ----------------

    def _handle_entry(self, sig: dict) -> None:
        sig["acct_lever"] = self._get_acct_lever(sig["inst_id"])   # 账户当前杠杆（逐币）
        headline = strategy.signal_headline(sig)
        card = strategy.format_signal_card(sig, self.cfg)
        self._notify("OKX 入场信号", headline)
        notify.send_event_email(self.cfg, "entry", f"[OKX] 入场信号 {headline}", card)
        self._log("🔔 入场信号:\n" + card)
        self._emit("signal_detail", text=card, inst_id=sig["inst_id"],
                   direction=sig["direction"])
        notify.log_signal(self.cfg._root, {
            "event": "entry_signal",
            **{k: sig.get(k) for k in ("inst_id", "direction", "ref_price", "sl_price",
                                       "tp_price", "candle_ts", "reasons")},
            # 研究标签：随信号落盘，攒 30 笔后做 标签×结果 对照（不参与任何决策）
            "tags": {k: (sig.get("metrics") or {}).get(k) for k in ("spread_atr", "ret_7d")},
        })
        if not self._confirm(f"是否下单？{headline}"):
            notify.log_signal(self.cfg._root, {"event": "entry_skipped",
                                               "inst_id": sig["inst_id"],
                                               "candle_ts": sig["candle_ts"]})
            self._log(f"已跳过入场信号（{sig['inst_id']}）")
            return
        r = self.trader.open_position(sig)
        if r.ok:
            self._notify("OKX 已下单", f"{sig['inst_id']} {sig['direction']} 开仓 {r.sz}张")
            self._log(f"✅ 下单成功：{sig['inst_id']} {sig['direction']} {r.sz}张")
        else:
            self._notify("OKX 下单失败", f"{sig['inst_id']}: {r.detail}")
            self._log(f"❌ 下单失败：{sig['inst_id']} {r.detail}", "error")
        self._emit("positions", positions=self.state.open_positions())

    def _handle_exit(self, sig: dict) -> None:
        inst = sig["inst_id"]
        direction = sig["direction"]
        price = sig.get("price") or 0
        msg = f"{inst} {direction} {sig['reason']}（现价 {price:.6g}）"
        self._notify("OKX 出场信号", msg)
        notify.send_event_email(self.cfg, "exit", f"[OKX] 出场信号 {inst} {direction}", msg)
        self._log("🔔 出场信号: " + msg)
        notify.log_signal(self.cfg._root, {"event": "exit_signal", **sig})
        self._emit("signal_detail", text=msg, inst_id=inst, direction=direction)
        if not self._confirm(f"是否平仓？{msg}"):
            notify.log_signal(self.cfg._root, {"event": "exit_skipped",
                                               "inst_id": inst, "reason": sig["reason"]})
            self._log(f"已跳过平仓（{inst}）")
            return
        r = self.trader.close_position(inst, direction, reason=sig["reason"])
        if r.ok:
            self._notify("OKX 平仓", f"{inst} 平仓成功")
            self._log(f"✅ 平仓成功：{inst}")
        else:
            self._notify("OKX 平仓失败", f"{inst}: {r.detail}")
            self._log(f"❌ 平仓失败：{inst} {r.detail}", "error")
        self._emit("positions", positions=self.state.open_positions())

    # ---------------- 持仓合约存活性 ----------------

    def _alert_dead_instrument(self, inst: str, direction: str) -> None:
        """持仓合约从行情列表消失（疑似下架/停牌）：强提醒，每小时至多一次。

        实测案例（2026-11-14）：PIEVERSE-USDT-SWAP 20:01 还在发入场信号，
        23:29 已从 tickers/instruments/candles 三处消失（51001）。
        OKX 下架流程会撤销全部挂单——交易所侧止损随之失效，交割价由交易所按
        下线前指数均值确定，仓位退出失去控制权，必须人工立即到 OKX 处理。
        """
        hour = datetime.now(timezone.utc).strftime("%Y-%m-%d %H")
        key = (inst, hour)
        if getattr(self, "_dead_inst_key", None) == key:
            return
        self._dead_inst_key = key
        msg = (f"⚠️ 持仓合约 {inst} 已从行情列表消失——疑似下架/停牌。"
               f"交易所会撤销全部挂单（含止损单），交割价由交易所确定，"
               f"请立即到 OKX App 查看该持仓并手动处理")
        self._notify("OKX 持仓合约异常", msg)
        notify.send_event_email(self.cfg, "dead", f"[OKX][紧急] 持仓合约疑似下架 {inst}", msg)
        self._log(msg, "error")

    # ---------------- 当日亏损熔断 ----------------

    def _daily_loss_blocked(self) -> bool:
        """权益较 UTC 日初回撤超过阈值时暂停开新仓（已有持仓照常管理）。"""
        limit = float(self.cfg.risk.get("daily_loss_limit_pct", 0) or 0)
        if limit <= 0 or self.trader.dry_run:
            return False
        try:
            eq = float(self.client.get_balance("USDT").get("totalEq") or 0)
        except OkxApiError as e:
            self.log.debug("当日权益获取失败，跳过熔断检查: %s", e)
            return False
        if eq <= 0:
            return False

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rec = self.state.daily_equity()
        if not rec or rec.get("date") != today:
            self.state.set_daily_equity(today, eq)
            self.log.info("当日权益基准已记录: %.2f USDT（%s UTC）", eq, today)
            return False

        pct = risk.daily_loss_pct(rec.get("equity"), eq)
        if pct is not None and pct <= -limit:
            hour = datetime.now(timezone.utc).strftime("%Y-%m-%d %H")
            if getattr(self, "_dl_warn_hour", None) != hour:
                self._dl_warn_hour = hour
                msg = (f"当日权益 {eq:.2f} 较日初 {float(rec['equity']):.2f} 回撤 {pct:.2f}%，"
                       f"触及熔断线 {limit:.1f}%：暂停开新仓（已有持仓照常管理）")
                self._notify("OKX 风控熔断", msg)
                self._log("🛑 " + msg, "warning")
            return True
        return False

    # ---------------- 盘中卖点预警 ----------------

    def _check_sell_warning(self, pos: dict, candles: list, last: float) -> None:
        """60s 轮询的盘中卖点预警：更新持仓极值 → 评估三类预警 → 每根 K 线每类最多提醒一次。"""
        cfg = self.cfg
        inst = pos["inst_id"]
        direction = pos["direction"]

        # 1) 持仓期间盘中极值跟踪（多头记最高、空头记最低）
        extreme = float(pos.get("extreme") or pos.get("entry_price") or last)
        extreme = max(extreme, float(last)) if direction == "long" else min(extreme, float(last))
        if extreme != pos.get("extreme"):
            self.state.update_position(inst, extreme=extreme)

        # 2) 预警评估（纯逻辑在 strategy.evaluate_sell_warning）
        warnings = strategy.evaluate_sell_warning(
            direction, candles, last, extreme, cfg, entry_price=pos.get("entry_price"))
        if not warnings:
            return

        # 3) 每根 K 线每类预警只提醒一次（新 K 线重新允许）
        bar_ms = market.BAR_MS[cfg.general.bar]
        now_bar = (int(time.time() * 1000) // bar_ms) * bar_ms
        sent: dict = pos.get("sell_warn_bar") or {}
        fresh = [w for w in warnings if sent.get(w["type"]) != now_bar]
        if not fresh:
            return
        self.state.update_position(inst, sell_warn_bar={**sent, **{w["type"]: now_bar for w in fresh}})

        msg = "；".join(w["message"] for w in fresh)
        full = f"{inst} [{direction}] 现价 {last:.6g} | {msg}"
        self._notify("OKX 卖点预警", full)
        notify.send_event_email(self.cfg, "sell_warning",
                                f"[OKX] 卖点预警 {inst} {direction}", full)
        self._log("🔔 卖点预警: " + full)
        self._emit("sell_warning", inst_id=inst, direction=direction, price=last,
                   warnings=[w["type"] for w in fresh], message=full)
        notify.log_signal(self.cfg._root, {
            "event": "sell_warning", "inst_id": inst, "direction": direction,
            "price": last, "warnings": [w["type"] for w in fresh], "message": full,
        })

    # ---------------- 主循环一轮 ----------------

    def run_once(self) -> None:
        cfg = self.cfg
        bar = cfg.general.bar

        rows = self.client.get_tickers("SWAP")
        candidates = market.parse_tickers(rows)
        price_map = {c.inst_id: c.last for c in candidates}

        # 1) 持仓监控
        for pos in list(self.state.open_positions()):
            inst = pos["inst_id"]
            direction = pos["direction"]
            last = price_map.get(inst)

            # 持仓合约存活性检查：本轮行情快照成功拉取（非空）但不含该合约
            # → 疑似下架/停牌，止损单会被交易所撤销，必须人工介入
            if price_map and inst not in price_map:
                self._alert_dead_instrument(inst, direction)

            sl = pos.get("sl_price")
            if last and sl:
                hit = last <= float(sl) if direction == "long" else last >= float(sl)
                if hit and not pos.get("sl_notified"):
                    self.state.update_position(inst, sl_notified=True)
                    self._handle_exit({"inst_id": inst, "direction": direction,
                                       "reason": "价格触及止损位", "price": last, "sl": sl})
                    if self.state.get_position(inst) is None:
                        continue

            try:
                candles = market.get_candles_cached(self.client, self.cache, inst, bar, 300)
            except OkxApiError as e:
                self._log(f"K线获取失败 {inst}: {e}", "warning")
                continue
            if not candles:
                continue
            # 盘中卖点预警（每轮检查；只发通知，由人工确认是否平仓）
            if last:
                self._check_sell_warning(pos, candles, last)
            ts = candles[-1].ts
            if self.state.last_candle_ts(inst) == ts:
                continue
            self.state.set_last_candle_ts(inst, ts)
            entry_ts = pos.get("candle_ts")
            bars_held = (int(ts - entry_ts) // market.BAR_MS[bar]) if entry_ts else None
            ex = strategy.evaluate_exit(direction, candles, cfg, bars_held=bars_held)
            if ex:
                self._handle_exit({"inst_id": inst, "direction": direction,
                                   "reason": ex["reason"], "price": ex["close"],
                                   "candle_ts": ex["candle_ts"]})

        # 2) 信号扫描：每一轮评估全部候选（K线有缓存，开销小），
        #    既用于信号触发（每根新 K 线只决策一次），也用于生成"离信号最近的候选"展示
        btc_ctx = None
        bcfg = cfg.get("btc") or {}
        if bcfg.get("enabled"):
            try:
                btc_candles = market.get_candles_cached(
                    self.client, self.cache, bcfg.get("inst_id", "BTC-USDT-SWAP"), bar, 300)
                btc_ctx = strategy.btc_context(btc_candles, cfg)
            except OkxApiError as e:
                self._log(f"BTC K线获取失败（评分调整跳过本轮）: {e}", "warning")
        # 合约类别 + 最大杠杆缓存（6h）：信号卡手动口径要用到交易所给的最大杠杆
        self._refresh_instrument_categories()
        targets = market.build_eval_targets(candidates, cfg)
        blocked = self._daily_loss_blocked()   # 当日亏损熔断：只拦新开仓
        closest: list[tuple] = []  # (未通过的闸门数, 成交额, inst, direction, 原因列表)
        passed: list[tuple[float, market.Candidate, dict]] = []  # (潜力分, 候选, 信号)
        for c, direction in targets:
            if self.state.get_position(c.inst_id) is not None:
                continue
            try:
                candles = market.get_candles_cached(self.client, self.cache, c.inst_id, bar, 300)
            except OkxApiError as e:
                self._log(f"K线获取失败 {c.inst_id}: {e}", "warning")
                continue
            if not candles:
                continue
            res = strategy.evaluate_entry(candles, direction, cfg)
            if res.metrics:
                closest.append((len(res.fail_reasons), c.turnover_usdt,
                                c.inst_id, direction, res.fail_reasons))
            if not res.passed:
                continue
            # ---- 每根新 K 线只决策一次 ----
            if len(self.state.open_positions()) >= int(cfg.risk.max_positions):
                continue
            ts = candles[-1].ts
            if self.state.last_candle_ts(c.inst_id) == ts:
                continue
            cd = self.state.cooldown_until(c.inst_id)
            if cd and ts < cd:
                continue
            sig = strategy.make_signal(c.inst_id, res, cfg, c.turnover_usdt, btc_ctx)
            sig["max_lever"] = self._inst_lever.get(c.inst_id)   # 交易所最大杠杆（手动口径）
            # 三道"信号有效性"闸：任一不过 → 本柱对该币只决策一次（盖戳），不再递出
            stock_why = self._stock_token_skip(c.inst_id, int(sig["candle_ts"]))
            stale_why = self._stale_reason(sig, c.last)
            if sig.get("sl_price") is None:
                # ATR ≥ 价格/atr_mult_sl → 止损价 ≤ 0：没有止损的信号不能递到人手里
                why = "无有效止损价（波动过大）"
            elif stock_why:
                why = stock_why
            elif stale_why:
                why = "已过期：" + stale_why
            else:
                why = None
            if why:
                # 股票/PreIPO 永续按配置不交易时，仍在日志里留一行"参照"决策行（币名/方向/现价/潜力/止盈止损）
                extra = ""
                if stock_why:
                    extra = f"｜参照(不交易) {strategy.signal_headline(sig)}"
                    tag = strategy.signal_tags(sig.get("metrics"), sig["direction"])
                    if tag:
                        extra += f"｜标签 {tag}"
                self._log(f"{c.inst_id} {sig['direction']} 信号跳过：{why}{extra}", "info")
                self.state.set_last_candle_ts(c.inst_id, ts)
                continue
            passed.append((sig["potential"]["score"], c, sig))

        # 通过信号按潜力评分排序；单仓模式下只提示最强的一个
        if passed:
            passed.sort(key=lambda x: -x[0])
            # 每根柱只决策一次：本轮所有通过的候选都盖戳——不论是否被选中、是否被熔断拦下。
            # 否则落选者下一轮继续合格，按评分递减每轮递一个（级联递单：25 天 71 根柱递出 317 个信号）。
            for _, c, sig in passed:
                self.state.set_last_candle_ts(c.inst_id, int(sig["candle_ts"]))
        if passed and not blocked and len(self.state.open_positions()) < int(cfg.risk.max_positions):
            picks = passed[:1] if cfg.runtime.get("pick_best_only", True) else passed
            # 复利滚动：按当前权益折算本笔保证金（信号卡展示用；真实下单以 trader 开仓时实时权益为准）
            if cfg.risk.get("margin_mode", "fixed") == "equity":
                try:
                    eq = float(self.client.get_balance("USDT").get("totalEq") or 0)
                except OkxApiError:
                    eq = None
                if eq:
                    margin_est = risk.trade_margin(cfg, eq)
                    for _, _, s in picks:
                        s["margin_est_usdt"] = round(margin_est, 1)   # 手动口径：名义 = 权益×上阵比例
                        s["equity_usdt"] = round(eq, 1)                # 信号卡显示权益百分比用
            for _, c, sig in picks:
                if len(self.state.open_positions()) >= int(cfg.risk.max_positions):
                    break
                self._handle_entry(sig)

        # "离信号最近的候选"（未通过闸门最少的前 3 个）
        closest.sort(key=lambda x: (x[0], -x[1]))
        top = [{"inst_id": i, "direction": d, "fails": f, "fail_n": n}
               for n, _, i, d, f in closest[:3]]
        self._emit("closest", items=top)
        self._emit("scan_done", scanned=len(candidates),
                   held=len(self.state.open_positions()))
