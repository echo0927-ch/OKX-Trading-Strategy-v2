"""邮件推送测试：桩掉 smtplib，验证组装/开关/事件过滤/异常吞掉——绝不真实发信。"""
from __future__ import annotations

import smtplib

import pytest

from src import notify
from src.config import load_config


class _FakeSMTP:
    """记录调用的 SMTP 桩（context manager 协议）。"""
    calls: list[dict] = []
    raise_on_init: Exception | None = None

    def __init__(self, host, port, timeout=None):
        if _FakeSMTP.raise_on_init:
            raise _FakeSMTP.raise_on_init
        self.host, self.port = host, port
        self.sent: list = []
        _FakeSMTP.calls.append({"host": host, "port": port})

    def login(self, user, password):
        _FakeSMTP.calls[-1]["login"] = (user, password)

    def send_message(self, msg):
        _FakeSMTP.calls[-1]["msg"] = {
            "subject": msg["Subject"], "from": msg["From"], "to": msg["To"],
            "body": msg.get_content(),
        }

    def starttls(self):
        _FakeSMTP.calls[-1]["starttls"] = True

    def quit(self):
        pass


@pytest.fixture()
def mail_cfg(tmp_path, monkeypatch):
    cfg = load_config()
    cfg["_root"] = str(tmp_path)
    cfg["api_keys"] = {"MAIL_SMTP_PASS": "auth-code-123"}
    cfg["notify_email"] = {
        "enabled": True, "smtp_host": "smtp.qq.com", "smtp_port": 465,
        "use_ssl": True, "username": "bot@qq.com", "to_addrs": "me@qq.com",
        "timeout_sec": 5, "events": ["entry", "exit", "dead"],
    }
    _FakeSMTP.calls = []
    _FakeSMTP.raise_on_init = None
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    return cfg


def test_send_email_ssl_assembles_message(mail_cfg):
    ok = notify.send_email(mail_cfg, "主题测试", "正文测试")
    assert ok
    call = _FakeSMTP.calls[0]
    assert call["host"] == "smtp.qq.com" and call["port"] == 465
    assert call["login"] == ("bot@qq.com", "auth-code-123")  # 密码取自 .env 模拟
    assert call["msg"]["subject"] == "主题测试"
    assert call["msg"]["from"] == "bot@qq.com"
    assert call["msg"]["to"] == "me@qq.com"
    assert "正文测试" in call["msg"]["body"]


def test_send_email_disabled_short_circuits(mail_cfg):
    mail_cfg["notify_email"]["enabled"] = False
    assert notify.send_email(mail_cfg, "s", "b") is False
    assert _FakeSMTP.calls == []          # 没碰 SMTP


def test_send_email_missing_password(monkeypatch, tmp_path):
    cfg = load_config()
    cfg["_root"] = str(tmp_path)
    cfg["api_keys"] = {}
    cfg["notify_email"] = {"enabled": True, "smtp_host": "smtp.qq.com",
                           "username": "bot@qq.com", "to_addrs": "me@qq.com"}
    assert notify.send_email(cfg, "s", "b") is False   # 缺 MAIL_SMTP_PASS → 不发


def test_send_event_email_filters_by_event(mail_cfg):
    # events 不含 sell_warning → 静默跳过
    assert notify.send_event_email(mail_cfg, "sell_warning", "s", "b") is False
    assert _FakeSMTP.calls == []
    # entry 在 events 里 → 发出
    assert notify.send_event_email(mail_cfg, "entry", "入场", "卡片") is True
    assert _FakeSMTP.calls[0]["msg"]["subject"] == "入场"


def test_default_env_never_touches_network(tmp_path):
    """conftest 的全局兜底：没有显式桩掉 smtplib 时，发信必须失败且不触网。
    （2026-12-02 事故回归：monitor 测试曾因此真发“XXX 疑似下架”邮件）"""
    cfg = load_config()
    cfg["_root"] = str(tmp_path)
    cfg["api_keys"] = {"MAIL_SMTP_PASS": "auth-code-123"}
    cfg["notify_email"] = {"enabled": True, "smtp_host": "smtp.qq.com", "smtp_port": 465,
                           "use_ssl": True, "username": "bot@qq.com", "to_addrs": "me@qq.com"}
    assert notify.send_email(cfg, "s", "b") is False


def test_send_email_error_never_raises(mail_cfg):
    _FakeSMTP.raise_on_init = ConnectionRefusedError("boom")
    ok = notify.send_email(mail_cfg, "s", "b")
    assert ok is False   # 失败返回 False，不抛异常（不阻塞交易循环）


# ---------------- mailtest 命令 ----------------

def test_cmd_mailtest_disabled_prints_setup_guide(tmp_path, capsys):
    from src import main as main_mod
    cfg = load_config()
    cfg["_root"] = str(tmp_path)
    cfg["notify_email"]["enabled"] = False
    rc = main_mod.cmd_mailtest(cfg, None)
    assert rc == 1
    out = capsys.readouterr().out
    assert "enabled" in out and "MAIL_SMTP_PASS" in out   # 给出三步配置引导


def test_cmd_mailtest_success_sends_test_mail(mail_cfg, capsys):
    from src import main as main_mod
    rc = main_mod.cmd_mailtest(mail_cfg, None)
    assert rc == 0
    out = capsys.readouterr().out
    assert "已发送" in out and "授权码 已配置" in out
    assert _FakeSMTP.calls[0]["msg"]["subject"] == "[OKX] 邮件推送测试"
