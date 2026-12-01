"""交易执行：设杠杆 / 下单（附 OKX 原生止损）/ 平仓 / 持仓对账

- demo 环境由 OkxClient 统一加 x-simulated-trading 头
- dry_run=True 时只打印将发送的请求，不调用任何交易接口
- clOrdId 幂等：重复提交被交易所拒绝时改为查单确认，绝不重复开仓
- 持仓模式：默认 net_mode（不传 posSide）；检测到 long_short_mode 自动带 long/short
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import risk
from .config import NS
from .okx_client import OkxApiError, OkxClient
from .state import State


@dataclass
class OrderResult:
    ok: bool
    ord_id: str | None
    cl_ord_id: str
    sz: str
    detail: str


class Trader:
    def __init__(self, client: OkxClient, cfg: NS, state: State,
                 dry_run: bool = False, logger: logging.Logger | None = None):
        self.client = client
        self.cfg = cfg
        self.state = state
        self.dry_run = dry_run
        self.log = logger or logging.getLogger("bot")
        self._lever_set: set[str] = set()
        self._inst_cache: dict[str, dict] = {}
        self._acct_conf: dict | None = None
        self._log_path = Path(cfg._root) / "logs" / "trades.jsonl"

    # ---------------- 基础信息 ----------------

    def instrument(self, inst_id: str) -> dict:
        """合约规格（ctVal/lotSz/minSz/tickSz），带缓存。"""
        if inst_id not in self._inst_cache:
            insts = self.client.get_instruments("SWAP", inst_id)
            if not insts:
                raise OkxApiError("NOTFOUND", f"合约不存在: {inst_id}")
            self._inst_cache[inst_id] = insts[0]
        return self._inst_cache[inst_id]

    def account_config(self) -> dict:
        if self._acct_conf is None:
            if self.dry_run:
                self._acct_conf = {"posMode": "net_mode", "acctLv": "-"}  # dry-run 不调账户接口
            else:
                self._acct_conf = self.client.get_account_config()
        return self._acct_conf

    def account_pos_mode(self) -> str:
        return str(self.account_config().get("posMode", "net_mode"))

    def pos_side(self, direction: str) -> str | None:
        """net 模式不传 posSide；双向持仓模式按方向传 long/short。"""
        if self.account_pos_mode() == "long_short_mode":
            return "long" if direction == "long" else "short"
        return None

    def prepare(self, inst_id: str) -> None:
        """首次使用某合约前设置杠杆（带内存缓存，幂等）。"""
        if inst_id in self._lever_set:
            return
        lever = int(self.cfg.risk.leverage)
        mgn = self.cfg.risk.td_mode
        if self.dry_run:
            self.log.info("[dry-run] 跳过设置杠杆: %s %sx %s", inst_id, lever, mgn)
            self._lever_set.add(inst_id)
            return
        if self.account_pos_mode() == "long_short_mode":
            self.client.set_leverage(inst_id, lever, mgn, pos_side="long")
            self.client.set_leverage(inst_id, lever, mgn, pos_side="short")
        else:
            self.client.set_leverage(inst_id, lever, mgn)
        self._lever_set.add(inst_id)

    def _cl_ord_id(self, inst_id: str, candle_ts: int, direction: str) -> str:
        """OKX 要求 clOrdId ≤32 字符、仅字母数字（实测连字符会报 51000）。
        用确定性哈希保证同一信号重试时 ID 不变（幂等）。"""
        digest = hashlib.sha1(f"{inst_id}|{candle_ts}|{direction}".encode()).hexdigest()
        return f"okxbot{digest[:10]}"  # 16 字符，纯字母数字

    def _record(self, record: dict) -> None:
        record.setdefault("time", datetime.now().isoformat(timespec="seconds"))
        try:
            self._log_path.parent.mkdir(exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as e:
            self.log.warning("交易日志写入失败: %s", e)

    # ---------------- 开仓 ----------------

    def _trade_margin(self) -> float:
        """本笔保证金：margin_mode=equity 时按当前权益×equity_deploy_pct（复利滚动）。

        - 权益获取失败 → 回退固定保证金（保守兜底，绝不因取数失败而放大下注）
        - 权益缩水 → 保证金等比例缩水（系统自我节流）
        - 名义仓位仍受 max_notional_usdt 硬顶约束（绝对天花板）
        """
        r = self.cfg.risk
        if r.get("margin_mode", "fixed") != "equity":
            return float(r.margin_per_trade_usdt)
        try:
            eq = float(self.client.get_balance("USDT").get("totalEq") or 0)
        except (OkxApiError, ValueError, TypeError):
            self.log.warning("权益获取失败，本笔回退固定保证金 %.0fU",
                             float(r.margin_per_trade_usdt))
            return float(r.margin_per_trade_usdt)
        margin = risk.trade_margin(self.cfg, eq)
        self.log.info("复利滚动: 权益 %.1fU → 本笔保证金 %.1fU（%.0f%%上阵）",
                      eq, margin, float(r.get("equity_deploy_pct", 88.0)))
        return margin

    def open_position(self, sig: dict) -> OrderResult:
        """按信号开仓：市价单 + attachAlgoOrds 原生止损（可配置）。"""
        inst_id = sig["inst_id"]
        direction = sig["direction"]
        cl_ord_id = self._cl_ord_id(inst_id, sig["candle_ts"], direction)

        try:
            info = self.instrument(inst_id)
        except OkxApiError as e:
            return OrderResult(False, None, cl_ord_id, "", f"合约规格获取失败: {e}")

        # 下单前复核保护价（防负数/方向错误，实盘绝不能裸奔）
        sl_val, tp_val, notes = risk.sanitize_sl_tp(
            direction, sig["ref_price"], sig.get("sl_price"), sig.get("tp_price"))
        for n in notes:
            self.log.warning("%s 保护价校验: %s", inst_id, n)
        if sl_val is None:
            self._record({"event": "open_rejected", "inst_id": inst_id, "notes": notes})
            return OrderResult(False, None, cl_ord_id, "",
                               "保护价非法，拒绝开仓: " + ("；".join(notes) or "缺少止损"))

        margin = self._trade_margin()
        sz = risk.position_size(
            margin, self.cfg.risk.leverage, sig["ref_price"],
            info.get("ctVal"), info.get("lotSz"), info.get("minSz"),
            max_notional=self.cfg.risk.get("max_notional_usdt"),
        )
        if sz is None:
            return OrderResult(False, None, cl_ord_id, "",
                               f"张数计算为 0（保证金 {margin:.0f}U "
                               f"× {self.cfg.risk.leverage}x 不足最小下单量，"
                               f"权益或保证金过小——复利滚动自我节流）")
        sz_s = risk.fmt_sz(sz)

        body: dict = {
            "instId": inst_id,
            "tdMode": self.cfg.risk.td_mode,
            "side": sig["side"],
            "ordType": "market",
            "sz": sz_s,
            "clOrdId": cl_ord_id,
        }
        ps = self.pos_side(direction)
        if ps:
            body["posSide"] = ps

        sl_px = tp_px = None
        if self.cfg.trading.attach_sl:
            tick_sz = float(info.get("tickSz", 0) or 0)
            sl_px = risk.round_to_tick(sl_val, tick_sz) if tick_sz > 0 else str(sl_val)
            algo: dict = {
                "slTriggerPx": sl_px,
                "slOrdPx": "-1",  # 触发后市价平仓
                "slTriggerPxType": self.cfg.trading.sl_trigger_px_type,
            }
            if tp_val:
                tp_px = (risk.round_to_tick(tp_val, tick_sz) if tick_sz > 0
                         else str(tp_val))
                algo.update({"tpTriggerPx": tp_px, "tpOrdPx": "-1",
                             "tpTriggerPxType": self.cfg.trading.sl_trigger_px_type})
            body["attachAlgoOrds"] = [algo]

        # attachAlgoOrds 在 SWAP 市价单上的可用性未官方确认：被拒时降级为"先开仓、再单独挂止损"
        attach_used = "attachAlgoOrds" in body

        if self.dry_run:
            self.log.info("[dry-run] 将开仓: %s", json.dumps(body, ensure_ascii=False))
            self._record({"event": "dry_run_open", "body": body})
            return OrderResult(True, None, cl_ord_id, sz_s, "dry-run（未真实下单）")

        try:
            self.prepare(inst_id)
            resp = self.client.place_order(body)
        except OkxApiError as e:
            if attach_used and self._attach_related_error(e):
                self.log.warning("附带止损单被拒绝（%s），降级为独立止损单重试", e.msg)
                body.pop("attachAlgoOrds", None)
                attach_used = False
                try:
                    resp = self.client.place_order(body)
                except OkxApiError as e2:
                    return self._handle_place_error(e2, inst_id, cl_ord_id, sz_s)
            else:
                return self._handle_place_error(e, inst_id, cl_ord_id, sz_s)

        s_code = str(resp.get("sCode", "0"))
        if s_code != "0":
            detail = f"sCode={s_code} {resp.get('sMsg', '')}"
            self._record({"event": "open_failed", "resp": resp})
            return OrderResult(False, resp.get("ordId"), cl_ord_id, sz_s, detail)

        order_sz = str(resp.get("sz") or sz_s)
        self.state.add_position({
            "inst_id": inst_id,
            "direction": direction,
            "sz": float(order_sz),
            "entry_price": sig["ref_price"],
            "sl_price": sl_val,
            "tp_price": tp_val,
            "candle_ts": sig["candle_ts"],
            "ord_id": resp.get("ordId"),
            "cl_ord_id": cl_ord_id,
            "opened_at": datetime.now().isoformat(timespec="seconds"),
            "reasons": sig.get("reasons", []),
            "sl_notified": False,
            "extreme": sig.get("ref_price"),   # 盘中极值跟踪起点（卖点预警用）
            "margin": margin,                  # 本笔实际保证金（复利滚动口径）
        })
        self.state.mark_processed(cl_ord_id)
        self._record({"event": "open", "signal": sig, "order": resp, "margin": margin})
        # 降级路径：补挂独立止损单（失败则明确告警"无保护持仓"）
        if not attach_used and sl_px and not self.dry_run:
            if not self._place_standalone_sl(inst_id, direction, order_sz, sl_px, tp_px):
                self.log.error("⚠️ %s 持仓暂无原生止损保护（本地软止损仍生效），请到 OKX 检查挂单", inst_id)
        self.log.info("✅ 开仓成功: %s %s %s张 ordId=%s SL=%s",
                      inst_id, direction, order_sz, resp.get("ordId"), sl_px)
        return OrderResult(True, resp.get("ordId"), cl_ord_id, order_sz, "下单成功")

    @staticmethod
    def _attach_related_error(e: OkxApiError) -> bool:
        """判断报错是否与附带止损参数相关（用于降级重试）。错误码未官方确认，按多特征判定。"""
        m = f"{e.msg}".lower()
        return ("attach" in m or "algo" in m or "trigger" in m
                or e.s_code() == "50015" or "50015" in m)

    def _place_standalone_sl(self, inst_id: str, direction: str, sz: str,
                             sl_px: str, tp_px: str | None = None) -> bool:
        """降级方案：给已开仓位单独挂算法止损单（reduceOnly，触发市价平仓）。

        注意：ordType=conditional 与 reduceOnly 的组合需模拟盘实测确认（见 docs/api-verification.md）。
        """
        close_side = "sell" if direction == "long" else "buy"
        algo: dict = {
            "instId": inst_id,
            "tdMode": self.cfg.risk.td_mode,
            "side": close_side,
            "ordType": "conditional",
            "sz": sz,
            "slTriggerPx": sl_px,
            "slOrdPx": "-1",
            "slTriggerPxType": self.cfg.trading.sl_trigger_px_type,
        }
        ps = self.pos_side(direction)
        if ps:
            algo["posSide"] = ps       # 双向持仓模式：按方向传 long/short
        else:
            algo["reduceOnly"] = True  # 单向持仓模式：reduceOnly（仅 net 模式支持）
        if tp_px:
            algo.update({"tpTriggerPx": tp_px, "tpOrdPx": "-1",
                         "tpTriggerPxType": self.cfg.trading.sl_trigger_px_type})
        try:
            r = self.client.place_algo_order(algo)
            if str(r.get("sCode", "0")) not in ("0", ""):
                raise OkxApiError(str(r.get("sCode")), str(r.get("sMsg", "")), {"data": [r]})
            self._record({"event": "standalone_sl", "body": algo, "resp": r})
            self.log.info("已补挂独立止损单: %s 触发价 %s", inst_id, sl_px)
            return True
        except OkxApiError as e:
            self._record({"event": "standalone_sl_failed", "error": str(e), "body": algo})
            self.log.error("独立止损单挂单失败: %s %s", inst_id, e)
            return False

    def _handle_place_error(self, e: OkxApiError, inst_id: str, cl_ord_id: str,
                            sz_s: str) -> OrderResult:
        """下单报错处理：疑似 clOrdId 重复则查单确认（幂等），否则记录失败。"""
        msg = f"{e.msg}".lower()
        sc = e.s_code()
        # 重复订单：错误码未官方确认，兼容 51011/51016 + 消息特征
        maybe_dup = (sc in ("51011", "51016") or "clordid" in msg or "repeat" in msg
                     or "exist" in msg or "duplicat" in msg)
        if maybe_dup:
            try:
                o = self.client.get_order(inst_id, cl_ord_id=cl_ord_id)
                if o and o.get("state") in ("live", "partially_filled", "filled"):
                    self._record({"event": "open_duplicate_confirmed", "order": o})
                    self.log.warning("clOrdId 重复提交，查单确认已存在: %s", cl_ord_id)
                    return OrderResult(True, o.get("ordId"), cl_ord_id,
                                       str(o.get("sz", sz_s)), "重复提交，订单已存在")
            except OkxApiError:
                pass
        self._record({"event": "open_failed", "error": str(e)})
        self.log.error("❌ 开仓失败: %s %s", inst_id, e)
        return OrderResult(False, None, cl_ord_id, sz_s, str(e))

    # ---------------- 平仓 ----------------

    def close_position(self, inst_id: str, direction: str, reason: str = "") -> OrderResult:
        pos = self.state.get_position(inst_id)
        cl_ord_id = f"{self.cfg.trading.cl_ord_id_prefix}-close-{inst_id}-{int(time.time())}"

        if self.dry_run:
            self.log.info("[dry-run] 将平仓: %s（%s）", inst_id, reason)
            self._record({"event": "dry_run_close", "inst_id": inst_id, "reason": reason})
            return OrderResult(True, None, cl_ord_id, "", "dry-run（未真实平仓）")

        ps = self.pos_side(direction)
        try:
            resp = self.client.close_position(inst_id, self.cfg.risk.td_mode, pos_side=ps)
        except OkxApiError as e:
            self._record({"event": "close_failed", "inst_id": inst_id, "error": str(e)})
            self.log.error("❌ 平仓失败: %s %s", inst_id, e)
            return OrderResult(False, None, cl_ord_id, "", str(e))

        s_code = str(resp.get("sCode", "0"))
        if s_code not in ("0", ""):
            detail = f"sCode={s_code} {resp.get('sMsg', '')}"
            self._record({"event": "close_failed", "resp": resp})
            return OrderResult(False, None, cl_ord_id, "", detail)

        self.state.remove_position(inst_id)
        # 平仓后冷却（按 4H 根数）
        if pos and pos.get("candle_ts"):
            bar_ms = 14_400_000
            self.state.set_cooldown(
                inst_id, int(pos["candle_ts"]) + bar_ms * int(self.cfg.strategy.cooldown_bars))
        self._record({"event": "close", "inst_id": inst_id, "reason": reason, "resp": resp})
        self.log.info("✅ 平仓完成: %s（%s）", inst_id, reason)
        return OrderResult(True, None, cl_ord_id, "", "平仓成功")

    # ---------------- 对账 ----------------

    def reconcile(self) -> None:
        """以交易所持仓为准覆盖本地镜像；本地无记录的交易所持仓登记为 orphan。"""
        if self.dry_run:
            self.log.info("[dry-run] 跳过持仓对账")
            return
        positions = [p for p in self.client.get_positions("SWAP")
                     if abs(float(p.get("pos", 0) or 0)) > 0]
        live: dict[str, dict] = {}
        for p in positions:
            inst = p.get("instId", "")
            pos_side = p.get("posSide", "net")
            pos_sz = float(p.get("pos", 0) or 0)
            direction = "long" if pos_side == "long" or (pos_side == "net" and pos_sz > 0) else "short"
            live[inst] = {"pos": pos_sz, "avgPx": float(p.get("avgPx", 0) or 0),
                          "direction": direction}

        local = {p["inst_id"]: p for p in self.state.open_positions()}
        changed = False
        for inst, info in live.items():
            if inst in local:
                if (local[inst].get("sz") != abs(info["pos"])
                        or (info["avgPx"] and local[inst].get("entry_price") != info["avgPx"])):
                    self.state.update_position(
                        inst, sz=abs(info["pos"]),
                        entry_price=info["avgPx"] or local[inst].get("entry_price"))
                    changed = True
            else:
                self.state.add_position({
                    "inst_id": inst, "direction": info["direction"], "sz": abs(info["pos"]),
                    "entry_price": info["avgPx"], "sl_price": None, "tp_price": None,
                    "candle_ts": None, "opened_at": datetime.now().isoformat(timespec="seconds"),
                    "orphan": True, "sl_notified": False,
                })
                self.log.warning("发现交易所有持仓但本地无记录（orphan）: %s %s %s张",
                                 inst, info["direction"], abs(info["pos"]))
                changed = True
        for inst in list(local):
            if inst not in live:
                self.state.remove_position(inst)
                self.log.info("对账：交易所有仓已不在，清理本地记录 %s", inst)
                changed = True
        if changed:
            self.state.save()
        if live:
            self.log.info("对账完成，交易所持仓 %d 个: %s", len(live),
                          ", ".join(f"{k}({v['direction']})" for k, v in live.items()))
        else:
            self.log.info("对账完成，当前无持仓")
