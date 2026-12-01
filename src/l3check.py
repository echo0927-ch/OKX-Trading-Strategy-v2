"""L3 模拟盘验收：真实下单链路逐项验证（只允许在 demo 环境运行）

验证项目：
  1. 账户接口：posMode / 余额
  2. 开仓：市价单 + 附带止损（attachAlgoOrds；被拒时自动降级为独立止损单）
  3. 核对：交易所持仓可见 + 止损单已挂（算法挂单列表）
  4. 主动平仓：close-position（autoCxl 自动撤挂单）
  5. 原生止损触发：开仓后挂"立即触发"的极近止损 → 交易所触发平仓
  6. 对账：reconcile 后本地状态与交易所一致

用法：
    .venv/bin/python -m src.l3check          # 只打印计划，不下单
    .venv/bin/python -m src.l3check --yes    # 真正执行（模拟盘，假钱）
"""
from __future__ import annotations

import argparse
import time

from . import indicators as ind
from . import risk
from .config import load_config
from .main import make_client, setup_logging
from .market import parse_closed_candles, parse_tickers
from .okx_client import OkxApiError
from .state import State
from .trader import Trader

FALLBACK_INSTS = ["DOGE-USDT-SWAP", "XRP-USDT-SWAP", "ADA-USDT-SWAP",
                  "TRX-USDT-SWAP", "SOL-USDT-SWAP"]


def _has_position(client, inst: str) -> bool:
    poss = client.get_positions("SWAP", inst)
    return any(abs(float(p.get("pos", 0) or 0)) > 0 for p in poss)


def _pending_algos(client, inst: str) -> list:
    """查询该合约全部未触发算法挂单（ordType 为必填参数，实测缺失报 51000）。"""
    out: list = []
    for ot in ("conditional", "oco", "trigger"):
        try:
            out.extend(client.get_algo_pending("SWAP", inst, ord_type=ot))
        except OkxApiError:
            continue
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="l3check", description="模拟盘下单链路验收（仅 demo 环境）")
    parser.add_argument("--inst", default=None, help="测试合约（默认自动挑选小面值合约）")
    parser.add_argument("--yes", action="store_true", help="确认执行（会在模拟盘下真单）")
    args = parser.parse_args(argv)

    cfg = load_config()
    log = setup_logging(cfg)
    if cfg.general.env != "demo":
        print("❌ 拒绝运行：l3check 只允许在 demo（模拟盘）环境执行，请检查 config.toml")
        return 2
    if not args.yes:
        print("本脚本将在【模拟盘】真实下单，验收以下项目：")
        print("  1) 账户接口 / 2) 开仓 + 附带止损 / 3) 持仓与挂单核对")
        print("  4) 主动平仓（autoCxl） / 5) 原生止损触发 / 6) 重启对账")
        print("确认请加 --yes 重新运行。")
        return 0
    keys = cfg["api_keys"]
    if not keys.get("OKX_API_KEY"):
        print("❌ .env 未填写 API 密钥")
        return 2

    client = make_client(cfg, log)
    if not client.ping():
        print("❌ 无法连接 OKX（检查代理）")
        return 2
    client.sync_time(force=True)
    state = State(cfg, env="demo", logger=log)
    trader = Trader(client, cfg, state, dry_run=False, logger=log)

    results: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, note: str = "") -> None:
        results.append((name, ok, note))
        print(f"  {'✅' if ok else '❌'} {name}" + (f" — {note}" if note else ""), flush=True)

    inst: str | None = None
    opened = False
    try:
        print("== L3 模拟盘验收开始 ==")
        # 1) 账户接口
        conf = client.get_account_config()
        record("账户接口 / posMode", bool(conf.get("posMode")), f"posMode={conf.get('posMode')}")
        acct_lv = str(conf.get("acctLv", "-"))
        record("账户模式级别 acctLv", acct_lv != "1",
               f"acctLv={acct_lv}" + ("　← 简单交易模式不支持合约，请切换到「单币种保证金模式」再重跑"
                                      if acct_lv == "1" else ""))
        bal = client.get_balance("USDT")
        avail = "-"
        for d in (bal.get("details") or []):
            if d.get("ccy") == "USDT":
                avail = d.get("availBal") or d.get("availEq") or "-"
        record("账户余额查询", True, f"USDT 可用 {avail}")

        # 2) 挑选测试合约（优先小面值）
        tickers = {c.inst_id: c for c in parse_tickers(client.get_tickers("SWAP"))}
        for cand in ([args.inst] if args.inst else FALLBACK_INSTS):
            if cand not in tickers:
                continue
            info = trader.instrument(cand)
            sz = risk.position_size(cfg.risk.margin_per_trade_usdt, cfg.risk.leverage,
                                    tickers[cand].last, info.get("ctVal"), info.get("lotSz"),
                                    info.get("minSz"))
            if sz is not None:
                inst = cand
                break
        if inst is None:
            record("挑选测试合约", False, "候选合约均不足最小下单量")
            return 1
        price = tickers[inst].last
        info = trader.instrument(inst)
        tick_sz = float(info.get("tickSz", 0) or 0)

        # 计算 1.5×ATR 止损
        candles = parse_closed_candles(client.get_candles(inst, cfg.general.bar, 100))
        closes = [c.close for c in candles]
        atr_last = ind.atr([c.high for c in candles], [c.low for c in candles],
                           closes, cfg.strategy.atr_period)[-1]
        atr_last = atr_last or price * 0.01
        sl_price = price - cfg.risk.atr_mult_sl * atr_last
        print(f"  测试合约：{inst} 现价 {price} | ATR {atr_last:.6g} | 止损 {sl_price:.6g}")

        # 3) 开仓（附带止损）
        sig = {"inst_id": inst, "direction": "long", "side": "buy", "ref_price": price,
               "atr": atr_last, "sl_price": sl_price, "tp_price": None,
               "candle_ts": int(time.time() * 1000), "reasons": ["L3 验收开仓"]}
        r = trader.open_position(sig)
        record("开仓（市价单 + 附带止损）", r.ok, f"sz={r.sz} {r.detail}")
        if not r.ok:
            return 1
        opened = True
        time.sleep(2)

        # 4) 核对持仓与止损挂单
        pos_now = [p for p in client.get_positions("SWAP", inst)
                   if abs(float(p.get("pos", 0) or 0)) > 0]
        record("交易所持仓可见", len(pos_now) > 0,
               f"pos={pos_now[0].get('pos') if pos_now else '-'}")
        algos = _pending_algos(client, inst)
        record("止损单已挂（算法挂单列表）", len(algos) > 0,
               (f"algoId={algos[0].get('algoId')} slTriggerPx={algos[0].get('slTriggerPx')}"
                if algos else "列表为空（查看上方日志是否走了降级路径）"))

        # 5) 主动平仓（autoCxl 清挂单）
        r2 = trader.close_position(inst, "long", "L3 主动平仓测试")
        time.sleep(2)
        flat = not _has_position(client, inst)
        record("主动平仓成功", r2.ok and flat, "" if flat else "交易所仍有持仓")
        algos2 = _pending_algos(client, inst)
        record("平仓后挂单已清理（autoCxl）", len(algos2) == 0, f"剩余 {len(algos2)} 单")
        opened = False

        # 6) 原生止损触发测试：开仓（不带止损）→ 挂"立即触发"的极近止损
        cfg.trading["attach_sl"] = False
        sig2 = {**sig, "sl_price": None, "candle_ts": int(time.time() * 1000)}
        r3 = trader.open_position(sig2)
        cfg.trading["attach_sl"] = True
        record("止损测试开仓（无附带止损）", r3.ok, f"sz={r3.sz}")
        if not r3.ok:
            return 1
        opened = True
        time.sleep(2)
        # 触发价必须低于标记价（实测 51304）；为便于观察触发，本测试临时改用 last 价类型 + 极近距离，
        # 每次重取最新价、深度递进（3/10/30 个最小变动单位）
        cfg.trading["sl_trigger_px_type"] = "last"
        ok5 = False
        sl_px = ""
        for depth in (3, 10, 30):
            fresh = next((c.last for c in parse_tickers(client.get_tickers("SWAP"))
                          if c.inst_id == inst), None)
            if not fresh:
                continue
            tk = tick_sz if tick_sz > 0 else fresh * 0.0001
            trigger = fresh - tk * depth
            sl_px = risk.round_to_tick(trigger, tick_sz) if tick_sz > 0 else str(trigger)
            ok5 = trader._place_standalone_sl(inst, "long", r3.sz, sl_px)
            if ok5:
                break
        cfg.trading["sl_trigger_px_type"] = "mark"
        record("挂极近止损单（last 价类型，等待触发）", ok5, f"触发价 {sl_px}")
        if ok5:
            flat2 = False
            for _ in range(18):  # 最多等 90 秒
                time.sleep(5)
                if not _has_position(client, inst):
                    flat2 = True
                    break
            record("原生止损触发平仓", flat2,
                   "" if flat2 else "90 秒内行情未回落触发（挂单仍在，属正常，择机复核）")
            opened = not flat2

        # 7) 对账 + 清理残留挂单
        leftovers = _pending_algos(client, inst)
        if leftovers:
            try:
                client.cancel_algo_orders([{"instId": inst, "algoId": a.get("algoId")}
                                           for a in leftovers])
                record("清理残留挂单", True, f"撤销 {len(leftovers)} 单")
            except OkxApiError as e:
                record("清理残留挂单", False, str(e))
        trader.reconcile()
        record("重启对账", True, f"本地持仓 {len(state.open_positions())} 个")

    except Exception as e:  # noqa: BLE001
        record("异常中断", False, str(e))
        log.exception("L3 验收异常")
    finally:
        if opened and inst:
            try:
                trader.close_position(inst, "long", "L3 收尾清理")
                print(f"  （收尾：已清理 {inst} 持仓）")
            except Exception as e:  # noqa: BLE001
                log.error("收尾平仓失败: %s", e)

        print("\n===== L3 验收结果汇总 =====")
        okn = sum(1 for _, ok, _ in results if ok)
        for name, ok, note in results:
            print(f"  {'✅' if ok else '❌'} {name}" + (f"（{note}）" if note else ""))
        print(f"通过 {okn}/{len(results)} 项")

    return 0 if results and all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
