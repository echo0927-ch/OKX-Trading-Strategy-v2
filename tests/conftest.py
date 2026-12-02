"""全局测试隔离：测试绝不触达真实外部服务（SMTP/交易所下单/系统通知）。

背景（2026-12-02）：monitor 的下架告警会无条件调用 notify.send_event_email；
monitor 测试只关了 macOS 弹窗、没关邮件，而 config.toml 邮件是开的——
于是每次 pytest 都真的发了一封“XXX-USDT-SWAP 疑似下架”到你邮箱。

规则：默认把 smtplib 打桩成抛错（send_email 内部捕获后返回 False，不触网）。
需要验证发信行为的用例（test_notify）在自己的 fixture 里再 monkeypatch 成假 SMTP，
后应用的补丁会覆盖这里的兜底。
"""
from __future__ import annotations

import smtplib

import pytest


def _no_network(*_a, **_k):
    raise ConnectionError("测试环境禁止真实网络发送：请在用例内桩掉 smtplib")


@pytest.fixture(autouse=True)
def _block_real_smtp(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", _no_network)
    monkeypatch.setattr(smtplib, "SMTP", _no_network)
