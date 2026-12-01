"""配置加载：config.toml（tomllib，标准库）+ .env（极简解析）

用法：
    from src.config import load_config
    cfg = load_config()            # 默认读项目根目录 config.toml
    cfg.strategy.hist_run_min      # 点号访问
    cfg["api_keys"]["OKX_API_KEY"] # 密钥
    cfg._root                      # 项目根目录
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 与 config.toml 一致的默认值（config.toml 缺失或键缺失时兜底）
DEFAULTS: dict = {
    "general": {
        "env": "demo",
        "allow_live": False,
        "proxy": "http://127.0.0.1:7890",
        "bar": "4H",
        "min_bars": 120,
    },
    "screen": {
        "min_turnover_usdt": 10_000_000,
        "long_change_min_pct": 3.0,
        "short_change_min_pct": 3.0,
        "scan_max_evaluate": 80,
        "stock_tokens": "all",          # 股票/PreIPO 永续（instCategory=3）：all / us_session / exclude
    },
    "strategy": {
        "entry_mode": "A",
        "hist_run_min": 2,
        "hist_run_max": 3,
        "cross_bars_min": 2,
        "cross_bars_max": 3,
        "require_dif_above_dea": True,
        "macd_fast": 12,
        "macd_slow": 26,
        "macd_signal": 9,
        "dif_slope_mode": "pct",
        "dif_slope_window": 3,
        "dif_slope_min": 0.05,
        "donchian_n": 60,
        "channel_long_min": 0.2,
        "channel_long_max": 0.6,
        "channel_short_min": 0.4,
        "channel_short_max": 0.8,
        "min_room_pct": 4.0,
        "atr_period": 14,
        "max_atr_pct": 10.0,
        "exit_hist_shrink_bars": 1,
        "exit_dif_turn_bars": 2,
        "max_hold_bars": 0,
        "cooldown_bars": 1,
    },
    "risk": {
        "max_positions": 2,
        "margin_per_trade_usdt": 100,
        "margin_mode": "fixed",          # fixed=固定保证金 / equity=权益×比例（复利滚动）
        "equity_deploy_pct": 88.0,       # margin_mode=equity 时的上阵比例（88%权益）
        "max_notional_usdt": 500,
        "daily_loss_limit_pct": 5.0,
        "leverage": 3,
        "td_mode": "cross",
        "atr_mult_sl": 1.5,
        "tp_mode": "rr",
        "tp_rr": 2.0,
        "tp_atr_mult": 3.0,
        "tp_bars_mult": 1.5,   # tp_mode="bars"：短线止盈 = N×ATR（2~3根内可达口径）
    },
    "btc": {
        "enabled": False,            # BTC 影响因子总开关：回测验证有效后再开
        "inst_id": "BTC-USDT-SWAP",
        "score_adj": 10.0,           # BTC柱与信号同向 +N 分 / 反向 -N 分（叠加在原评分上，clamp 0~100）
    },
    "trading": {
        "attach_sl": True,
        "sl_trigger_px_type": "mark",
        "cl_ord_id_prefix": "okxbot",
    },
    "sell_predict": {
        "enabled": True,          # 盘中卖点预警总开关（仅通知，不自动平仓）
        "momentum": True,         # 柱体增量转负（动能见顶）预警
        "shape": True,            # 临时柱过零轴（DIF 跌破 DEA，形态破坏）预警
        "trail": True,            # 从持仓极值回撤预警（仅曾有浮盈时）
        "trail_atr_mult": 2.0,    # 回撤阈值 = N × ATR（回测显示更小值误报过多）
    },
    "runtime": {
        "scan_interval_sec": 60,
        "confirm_timeout_sec": 180,
        "pick_best_only": True,
        "signal_max_delay_min": 15,    # 信号时效：收盘柱过去超过 N 分钟不再递出（0=关闭）
        "signal_max_dev_pct": 1.0,     # 信号时效：递出时现价偏离参考价超过 N%（任一方向）视为过期（0=关闭）
        "notify_macos": True,
        "notify_sound": "Glass",
    },
    "notify_email": {
        "enabled": False,          # 邮件推送总开关（人不在电脑前时的生命线）
        "smtp_host": "",           # 例：smtp.qq.com / smtp.163.com / smtp.gmail.com
        "smtp_port": 465,          # SSL 通常 465；STARTTLS 用 587（use_ssl=false）
        "use_ssl": True,           # true=SMTP_SSL(465) / false=SMTP+STARTTLS(587)
        "username": "",            # 发件邮箱账号（也可放 .env 的 MAIL_SMTP_USER）
        "from_addr": "",           # 发件人显示地址（默认同 username）
        "to_addrs": "",            # 收件地址，多个用英文逗号分隔
        "timeout_sec": 10,         # 发信超时（阻塞监控循环上限）
        "events": ["entry", "exit", "dead"],  # 发邮件的事件：entry/exit/dead/sell_warning
    },
}


class NS(dict):
    """支持点号访问的嵌套字典：cfg.strategy.hist_run_min"""

    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError as e:
            raise AttributeError(key) from e

    def __setattr__(self, key, value):
        self[key] = value


def _to_ns(obj):
    if isinstance(obj, dict):
        return NS({k: _to_ns(v) for k, v in obj.items()})
    return obj


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_env(env_path: Path | None = None) -> dict[str, str]:
    """极简 .env 解析：KEY=VALUE，# 注释行；同名环境变量优先覆盖。"""
    env: dict[str, str] = {}
    path = env_path or (PROJECT_ROOT / ".env")
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("OKX_API_KEY", "OKX_API_SECRET", "OKX_PASSPHRASE"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def load_config(path: str | Path | None = None) -> NS:
    cfg_path = Path(path) if path else (PROJECT_ROOT / "config.toml")
    file_cfg: dict = {}
    if cfg_path.exists():
        file_cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    cfg = _to_ns(_deep_merge(DEFAULTS, file_cfg))

    # 基本校验
    if cfg.general.env not in ("demo", "live"):
        raise ValueError(f"config [general].env 只能是 demo 或 live，当前: {cfg.general.env}")
    if cfg.risk.leverage < 1:
        raise ValueError("config [risk].leverage 必须 >= 1")
    if cfg.strategy.entry_mode not in ("A", "B", "AB"):
        raise ValueError("config [strategy].entry_mode 只能是 A / B / AB")

    # 运行时目录与密钥
    for d in ("state", "logs"):
        (PROJECT_ROOT / d).mkdir(exist_ok=True)
    cfg["_root"] = str(PROJECT_ROOT)
    cfg["api_keys"] = load_env()
    return cfg
