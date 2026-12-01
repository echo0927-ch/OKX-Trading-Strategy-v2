"""通知与人工确认：macOS 系统通知 + 邮件推送 + 终端确认（带超时）+ 信号 JSONL 日志"""
from __future__ import annotations

import json
import logging
import select
import smtplib
import subprocess
import sys
import time
from email.message import EmailMessage
from pathlib import Path

from .config import NS

log = logging.getLogger("bot")


def _esc(s: str) -> str:
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


def notify_macos(title: str, message: str, sound: str | None = None) -> None:
    """macOS 系统通知（osascript）。失败不影响主流程。"""
    script = f'display notification "{_esc(message)}" with title "{_esc(title)}"'
    if sound:
        script += f' sound name "{_esc(sound)}"'
    try:
        subprocess.run(["osascript", "-e", script], timeout=5, capture_output=True)
    except Exception as e:  # noqa: BLE001 通知失败不阻塞交易流程
        log.warning("macOS 通知发送失败: %s", e)


# ---------------- 邮件推送 ----------------

def send_email(cfg: NS, subject: str, body: str) -> bool:
    """按 config [notify_email] 发送邮件。任何失败只记日志，绝不抛异常
    （邮件是旁路通知，不能阻塞交易循环）。

    - SMTP 密码从 .env 的 MAIL_SMTP_PASS 读（不进 config.toml，防误提交）
    - 用户名优先 config username，其次 .env 的 MAIL_SMTP_USER
    - use_ssl=true → SMTP_SSL（QQ/163 等 465 端口）；否则 SMTP+STARTTLS（587）
    """
    e = cfg.get("notify_email") or {}
    if not e.get("enabled"):
        return False
    host = e.get("smtp_host") or ""
    if not host:
        log.warning("邮件未发送：notify_email.enabled=true 但缺 smtp_host")
        return False
    keys = cfg.get("api_keys") or {}
    user = e.get("username") or keys.get("MAIL_SMTP_USER", "")
    password = keys.get("MAIL_SMTP_PASS", "")
    if not user or not password:
        log.warning("邮件未发送：缺用户名（config username 或 .env MAIL_SMTP_USER）或"
                    "密码（.env MAIL_SMTP_PASS，QQ邮箱=授权码）")
        return False
    to_addrs = [a.strip() for a in str(e.get("to_addrs", "")).split(",") if a.strip()]
    if not to_addrs:
        # 收件地址优先 config，其次 .env 的 MAIL_TO_ADDRS（真实邮箱不进版本库）
        env_to = (cfg.get("api_keys") or {}).get("MAIL_TO_ADDRS", "")
        to_addrs = [a.strip() for a in str(env_to).split(",") if a.strip()]
    if not to_addrs:
        log.warning("邮件未发送：notify_email.to_addrs 为空（可在 .env 设 MAIL_TO_ADDRS）")
        return False
    port = int(e.get("smtp_port", 465))
    timeout = float(e.get("timeout_sec", 10))
    from_addr = e.get("from_addr") or user

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(body)

    try:
        if e.get("use_ssl", True):
            server = smtplib.SMTP_SSL(host, port, timeout=timeout)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)
        try:
            if not e.get("use_ssl", True) and e.get("starttls", True):
                server.starttls()
            server.login(user, password)
            server.send_message(msg)
        finally:
            server.quit()
        log.info("邮件已发送: %s → %s", subject, ", ".join(to_addrs))
        return True
    except Exception as err:  # noqa: BLE001 邮件失败不阻塞交易
        log.warning("邮件发送失败（%s:%s）: %s", host, port, err)
        return False


def send_event_email(cfg: NS, event: str, subject: str, body: str) -> bool:
    """带事件类型过滤的邮件入口：config notify_email.events 未包含 event 时静默跳过。

    事件类型：entry（入场信号）/ exit（出场信号）/ dead（持仓合约疑似下架）/
    sell_warning（盘中卖点预警，默认关——一夜多封，按需开启）。
    """
    e = cfg.get("notify_email") or {}
    events = e.get("events") or ["entry", "exit", "dead"]
    if event not in events:
        return False
    return send_email(cfg, subject, body)


def confirm(prompt: str, timeout: int = 180) -> bool:
    """终端确认：输入 y 回车=确认，n 回车=跳过，超时=跳过。非交互终端直接返回 False。"""
    if not sys.stdin.isatty():
        log.warning("非交互终端，无法人工确认，按跳过处理")
        return False
    print()
    print("┌" + "─" * 60)
    print(f"│ {prompt}")
    print(f"│ 输入 y 回车 = 下单 / n 回车 = 跳过（{timeout} 秒内不输入则跳过）")
    print("└" + "─" * 60)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 1.0)
        except (OSError, ValueError):
            break
        if ready:
            line = sys.stdin.readline().strip().lower()
            if line in ("y", "yes"):
                return True
            if line in ("n", "no", ""):
                return False
            print("  请输入 y 或 n > ", end="", flush=True)
    print("⏰ 确认超时，按跳过处理")
    return False


def log_signal(root: str, record: dict) -> None:
    """信号与决策记录到 logs/signals.jsonl（追加一行 JSON）。"""
    try:
        path = Path(root) / "logs" / "signals.jsonl"
        path.parent.mkdir(exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError as e:
        log.warning("信号日志写入失败: %s", e)
