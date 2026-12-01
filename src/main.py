"""CLI 入口：

    python -m src.main scan                单次扫描：候选排名表（调参用，不下任何单）
    python -m src.main run                 常驻监控（模式 C：信号 → 通知 → 终端确认 y/n → 下单）
    python -m src.main run --dry-run       演练：只打印将发送的订单，不真实下单
    python -m src.main run --auto          全自动模式（跳过人工确认）
    python -m src.main run --once          只跑一轮循环就退出（测试用）
    python -m src.main run --live          实盘（需 config allow_live=true，双保险）
    python -m src.main mailtest            发一封测试邮件，验证 [notify_email] 配置与授权码

图形界面：python -m src.gui  或双击项目根目录的「启动监控.command」
"""
from __future__ import annotations

import argparse
import logging
import time
from datetime import datetime
from pathlib import Path

from . import market, notify, risk, strategy
from .config import NS, load_config
from .monitor import Monitor
from .okx_client import OkxApiError, OkxClient
from .state import State
from .trader import Trader


def setup_logging(cfg: NS) -> logging.Logger:
    logger = logging.getLogger("bot")
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        fh = logging.FileHandler(Path(cfg._root) / "logs" / "app.log", encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


def make_client(cfg: NS, log: logging.Logger) -> OkxClient:
    keys = cfg["api_keys"]
    return OkxClient(
        api_key=keys.get("OKX_API_KEY", ""),
        api_secret=keys.get("OKX_API_SECRET", ""),
        passphrase=keys.get("OKX_PASSPHRASE", ""),
        demo=(cfg.general.env == "demo"),
        proxy=cfg.general.proxy,
        logger=log,
    )


def fmt_ts(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%m-%d %H:%M")


def _num(x, spec: str = ".2f", dash: str = "-") -> str:
    return format(x, spec) if isinstance(x, (int, float)) else dash


# ---------------- scan ----------------

def cmd_scan(cfg: NS, args) -> int:
    log = setup_logging(cfg)
    client = make_client(cfg, log)
    if not client.ping():
        print("❌ 无法连接 OKX（检查 config.toml 里的 proxy 设置），scan 退出")
        return 2
    client.sync_time(force=True)

    bar = cfg.general.bar
    bar_ms = market.BAR_MS[bar]
    candle_cache = market.CandleCache(bar_ms)

    candidates = market.screen_universe(client, cfg)
    liquid, longs, shorts = market.split_pools(candidates, cfg)
    targets = market.build_eval_targets(candidates, cfg)

    print(f"OKX USDT 永续 {len(candidates)} 个 | 成交额≥{cfg.screen.min_turnover_usdt / 1e4:.0f}万 USDT: "
          f"{len(liquid)} 个 | 多头池: {len(longs)} | 空头池: {len(shorts)} "
          f"| 本轮评估: {len(targets)} 个（按成交额降序）")
    print()

    header = (f"{'合约':<22}{'成交额M':>9}{'24h%':>7}{'斜率':>9}{'柱':>3}{'叉':>4}"
              f"{'通道p':>6}{'空间%':>7}{'ATR%':>6}{'评分':>5}  {'方向':<5}{'现价':>12}  状态")
    print(header)
    print("-" * 150)

    eval_rows: list[tuple] = []
    passed_list: list[tuple] = []
    for c, direction in targets:
        try:
            candles = market.get_candles_cached(client, candle_cache, c.inst_id, bar, 300)
        except OkxApiError as e:
            eval_rows.append((c, direction, None, f"K线获取失败({e.code})"))
            continue
        res = strategy.evaluate_entry(candles, direction, cfg)
        eval_rows.append((c, direction, res, None))
        if res.passed:
            passed_list.append((c, res))

    shown = 0
    for c, direction, res, err in eval_rows:
        if not args.all and shown >= args.show and not (res and res.passed):
            continue
        base = f"{c.inst_id:<22}{c.turnover_usdt / 1e6:>9.1f}{c.change_pct:>7.1f}"
        if err is not None:
            print(base + f"{'':>16}  {direction:<5}{c.last:>12.6g}  ✗ {err}")
        elif res is None or not res.metrics:
            reason = res.fail_reasons[0] if res and res.fail_reasons else "评估失败"
            print(base + f"{'':>16}  {direction:<5}{c.last:>12.6g}  ✗ {reason}")
        else:
            m = res.metrics
            pot = strategy.potential_score(m, c.turnover_usdt)
            line = (base
                    + f"{_num(m.get('slope'), '.3f'):>9}"
                    + f"{_num(m.get('hist_run'), 'd'):>3}"
                    + f"{_num(m.get('cross_bars'), 'd'):>4}"
                    + f"{_num(m.get('p'), '.2f'):>6}"
                    + f"{_num(m.get('room_pct'), '.1f'):>7}"
                    + f"{_num(m.get('atr_pct'), '.2f'):>6}"
                    + f"{pot['score']:>5.0f}"
                    + f"  {direction:<5}{m.get('close', c.last):>12.6g}  ")
            line += "✅ 通过" if res.passed else "✗ " + "；".join(res.fail_reasons)
            print(line)
        if shown < args.show or (res and res.passed):
            shown += 1

    print()
    if passed_list:
        # 复利滚动：取当前权益折算本笔保证金（margin_mode=equity 时）
        equity = None
        try:
            equity = float(client.get_balance("USDT").get("totalEq") or 0)
        except OkxApiError:
            pass
        margin_est = risk.trade_margin(cfg, equity)
        if cfg.risk.get("margin_mode", "fixed") == "equity" and equity:
            print(f"复利滚动：权益 {equity:.1f}U × "
                  f"{float(cfg.risk.get('equity_deploy_pct', 88.0)):.0f}% → 本笔保证金 ≈ {margin_est:.1f}U")
        sigs = sorted(
            ((strategy.make_signal(c.inst_id, res, cfg, c.turnover_usdt), c, res)
             for c, res in passed_list),
            key=lambda x: -x[0]["potential"]["score"])
        print(f"===== 通过信号 {len(passed_list)} 个（按潜力评分排序）=====")
        for sig, c, res in sigs:
            m = res.metrics
            print(f"  {strategy.signal_headline(sig)}  ｜ K线收盘 {fmt_ts(m['candle_ts'] + bar_ms)}")
            print(f"      触发: " + "，".join(sig["reasons"]))
            try:
                insts = client.get_instruments("SWAP", c.inst_id)
                info = insts[0] if insts else {}
                sz = risk.position_size(
                    margin_est, cfg.risk.leverage, sig["ref_price"],
                    float(info.get("ctVal", 0) or 0), float(info.get("lotSz", 0) or 0),
                    float(info.get("minSz", 0) or 0),
                    max_notional=cfg.risk.get("max_notional_usdt"),
                )
                if sz is not None:
                    print(f"      建议张数 {risk.fmt_sz(sz)} 张"
                          f"（保证金 {margin_est:.0f}U × {cfg.risk.leverage}x）")
                else:
                    print(f"      ⚠ 按 {margin_est:.0f}U × {cfg.risk.leverage}x "
                          f"计算不足最小下单量，需加大单笔保证金")
            except OkxApiError as e:
                print(f"      ⚠ 合约规格获取失败: {e.code}")
    else:
        print("本轮没有通过的信号（可调整阈值，或等下一根 4H 收盘再看）")
    return 0


# ---------------- mailtest ----------------

def cmd_mailtest(cfg: NS, args) -> int:
    """发一封测试邮件，验证 [notify_email] 配置与 .env 授权码（不用等真信号）。"""
    e = cfg.get("notify_email") or {}
    if not e.get("enabled"):
        print("❌ config.toml [notify_email].enabled 还是 false——先完成三步再测：")
        print("   1) QQ邮箱网页版 mail.qq.com → 右上角「设置」→「账号」→ 下拉到")
        print("      「POP3/IMAP/SMTP...服务」→ 开启 IMAP/SMTP（短信验证）→ 生成16位授权码")
        print("   2) .env 里加一行：MAIL_SMTP_PASS=那16位字母")
        print("   3) config.toml [notify_email] 填 username / to_addrs，enabled 改 true")
        return 1
    keys = cfg.get("api_keys") or {}
    have_pass = bool(keys.get("MAIL_SMTP_PASS"))
    print(f"SMTP {e.get('smtp_host')}:{e.get('smtp_port')}"
          f"（ssl={'开' if e.get('use_ssl', True) else '关'}）"
          f" | 发件 {e.get('username') or keys.get('MAIL_SMTP_USER') or '(未填)'}"
          f" | 收件 {e.get('to_addrs') or keys.get('MAIL_TO_ADDRS') or '(未填)'}"
          f" | 授权码 {'已配置' if have_pass else '❌ 未配置（.env 缺 MAIL_SMTP_PASS）'}")
    body = ("这是 okx-trading-bot 的测试邮件。\n\n"
            "收到它说明邮件推送链路已打通。之后入场信号（完整信号卡）、出场信号、"
            "持仓合约疑似下架警报都会发到这个邮箱。\n\n—— 监控助手")
    if notify.send_email(cfg, "[OKX] 邮件推送测试", body):
        print("✅ 测试邮件已发送，去收件箱（和垃圾箱）看一眼")
        return 0
    print("❌ 发送失败——常见原因：授权码错误（重新生成一个）｜端口与 use_ssl 不匹配"
          "（465+ssl开 或 587+ssl关）｜username 与授权码所属邮箱不一致")
    return 1


# ---------------- run ----------------

def cmd_run(cfg: NS, args) -> int:
    log = setup_logging(cfg)
    env = cfg.general.env
    keys = cfg["api_keys"]

    # 实盘双保险：config allow_live=true 且命令行 --live
    if env == "live" or args.live:
        if not (cfg.general.allow_live and args.live):
            print("❌ 拒绝启动实盘：需要 config [general].allow_live=true 且命令行同时加 --live（双保险）")
            return 2
        print("⚠️  实盘模式（真实资金）！按 Ctrl+C 可随时退出。")
    if not args.dry_run and not keys.get("OKX_API_KEY"):
        print("❌ 缺少 API 密钥：复制 .env.example 为 .env，填入 OKX API Key / Secret / Passphrase")
        return 2

    client = make_client(cfg, log)
    if not client.ping():
        print("❌ 无法连接 OKX（检查 config.toml 里的 proxy 设置），run 退出")
        return 2
    client.sync_time(force=True)

    state = State(cfg, env=env, logger=log)
    trader = Trader(client, cfg, state, dry_run=args.dry_run, logger=log)
    monitor = Monitor(
        cfg, client, trader, state, log,
        confirm_fn=lambda p: notify.confirm(p, int(cfg.runtime.confirm_timeout_sec)),
        auto=args.auto,
    )

    if not args.dry_run:
        try:
            monitor.prepare()
        except OkxApiError as e:
            print(f"❌ 账户接口调用失败（检查 API key 是否正确/有交易权限）：{e}")
            return 2

    interval = int(cfg.runtime.scan_interval_sec)
    log.info("启动监控：%s K线 | 每 %ss 扫描 | 单笔 %sU×%sx | 最多 %s 仓 | 确认超时 %ss | Ctrl+C 退出",
             cfg.general.bar, interval, cfg.risk.margin_per_trade_usdt,
             cfg.risk.leverage, cfg.risk.max_positions, cfg.runtime.confirm_timeout_sec)
    try:
        while True:
            try:
                monitor.run_once()
            except OkxApiError as e:
                log.warning("本轮循环出错（下轮重试）: %s", e)
            if args.once:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        log.info("收到 Ctrl+C，机器人已退出")
    return 0


# ---------------- 入口 ----------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="okxbot", description="OKX 永续合约自动交易机器人")
    parser.add_argument("command", choices=["scan", "run", "mailtest"],
                        help="scan=单次扫描调参 / run=常驻监控 / mailtest=测试邮件推送")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 config.toml）")
    parser.add_argument("--show", type=int, default=40, help="scan 最多显示多少行（通过的行始终显示）")
    parser.add_argument("--all", action="store_true", help="scan 显示全部评估行")
    parser.add_argument("--dry-run", action="store_true", help="run: 只打印将发送的订单，不真实下单")
    parser.add_argument("--auto", action="store_true", help="run: 全自动模式（跳过人工确认）")
    parser.add_argument("--once", action="store_true", help="run: 只跑一轮循环就退出（测试用）")
    parser.add_argument("--live", action="store_true", help="run: 实盘（还需 config allow_live=true）")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.command == "scan":
        return cmd_scan(cfg, args)
    if args.command == "mailtest":
        return cmd_mailtest(cfg, args)
    return cmd_run(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
