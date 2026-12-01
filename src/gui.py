"""图形界面：OKX 监控助手（PySide6）

- 点「开始监控」→ 后台线程执行与命令行完全相同的监控逻辑（信号 → 通知 → 界面确认 → 下单）
- 出现信号：macOS 系统通知 + 界面显示「确认下单 / 跳过」按钮（超时自动跳过）
- 持仓、日志实时刷新；支持「演练模式」（只打印订单，不真实下单）
- 双击项目根目录的「启动监控.command」即可打开本界面
"""
from __future__ import annotations

import logging
import queue
import subprocess
import threading
import time

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QPalette, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QHBoxLayout, QHeaderView, QLabel, QMainWindow,
    QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from . import market, strategy
from .config import NS, load_config
from .main import fmt_ts, make_client, setup_logging
from .monitor import Monitor
from .state import State
from .trader import Trader

# 跟随 macOS 深浅色外观的配色（浅色沿用原配色，深色提高对比度）
THEMES = {
    "light": {
        "bg": "#f5f5f7", "fg": "#212121", "muted": "#555555",
        "panel": "#ffffff", "panel2": "#eeeeee", "border": "#bbbbbb",
        "editor_bg": "#ffffff", "alert_bg": "#fafafa", "alert_fg": "#444444",
        "confirm_bg": "#fff8e1", "confirm_border": "#c9a227", "confirm_fg": "#5a4a00",
        "log_info": "#212121", "log_error": "#c62828", "log_warning": "#ef6c00",
    },
    "dark": {
        "bg": "#1e1f22", "fg": "#e8e8e8", "muted": "#b8bcc2",
        "panel": "#282a2e", "panel2": "#33363b", "border": "#4a4d52",
        "editor_bg": "#141517", "alert_bg": "#24262a", "alert_fg": "#cfd3d8",
        "confirm_bg": "#3a3320", "confirm_border": "#c9a227", "confirm_fg": "#ffe9a8",
        "log_info": "#e8e8e8", "log_error": "#ff8a80", "log_warning": "#ffb74d",
    },
}


def _is_dark_mode() -> bool:
    """读取系统外观；Qt 6.5+ 用 colorScheme，旧版本回退到调色板亮度。"""
    try:
        return QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except Exception:  # noqa: BLE001
        return QApplication.palette().color(QPalette.Window).lightness() < 128


def okx_trade_url(inst_id: str) -> str:
    """OKX 网页版合约交易页链接（供人工复核用）。"""
    return "https://www.okx.com/trade-swap/" + inst_id.lower()


def _app_stylesheet(t: dict) -> str:
    return f"""
    QWidget {{ background-color: {t['bg']}; color: {t['fg']}; }}
    QLabel {{ background: transparent; }}
    QPushButton {{
        background-color: {t['panel']}; color: {t['fg']};
        border: 1px solid {t['border']}; border-radius: 5px; padding: 3px 10px;
    }}
    QPushButton:hover {{ background-color: {t['panel2']}; }}
    QPushButton:disabled {{ color: {t['muted']}; }}
    QCheckBox {{ background: transparent; }}
    QTableWidget {{
        background-color: {t['panel']}; color: {t['fg']};
        gridline-color: {t['border']}; border: 1px solid {t['border']};
        alternate-background-color: {t['panel2']};
    }}
    QHeaderView::section {{
        background-color: {t['panel2']}; color: {t['fg']};
        border: 1px solid {t['border']}; padding: 3px;
    }}
    QPlainTextEdit {{
        background-color: {t['editor_bg']}; color: {t['fg']};
        border: 1px solid {t['border']};
    }}
    """


class ConfirmBridge:
    """worker 线程等待界面按钮的桥梁：超时自动按「跳过」处理。"""

    def __init__(self, timeout: int):
        self.timeout = int(timeout)
        self.lock = threading.Lock()
        self.prompt: str | None = None
        self.deadline: float = 0.0
        self._event: threading.Event | None = None
        self._result: list[bool] = [False]

    def ask(self, prompt: str) -> bool:
        """在 worker 线程调用：发出确认请求并阻塞等待界面点击（或超时）。"""
        ev = threading.Event()
        with self.lock:
            self.prompt = prompt
            self.deadline = time.time() + self.timeout
            self._event = ev
            self._result[0] = False
        ev.wait(self.timeout + 5)
        with self.lock:
            self.prompt = None
            self._event = None
        return self._result[0]

    def answer(self, ok: bool) -> None:
        with self.lock:
            self._result[0] = ok
            if self._event:
                self._event.set()

    def snapshot(self):
        with self.lock:
            return self.prompt, self.deadline


class _QueueLogHandler(logging.Handler):
    """把 logging 记录转发到事件队列（界面日志区）。"""

    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put({"type": "log", "level": record.levelname.lower(),
                        "message": record.getMessage()})
        except Exception:  # noqa: BLE001
            pass


class MainWindow(QMainWindow):
    def __init__(self, cfg: NS):
        super().__init__()
        self.cfg = cfg
        self.logger = setup_logging(cfg)
        self.events: queue.Queue = queue.Queue()
        self.logger.addHandler(_QueueLogHandler(self.events))
        self.bridge = ConfirmBridge(int(cfg.runtime.confirm_timeout_sec))
        self.pending_detail: str = ""
        self.pending_inst: str | None = None
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.running = False

        self.setWindowTitle("OKX 监控助手（4H 永续策略）")
        self.resize(1080, 720)
        self.theme = THEMES["dark" if _is_dark_mode() else "light"]
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(_app_stylesheet(self.theme))
        self._build_ui()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._pump)
        self.timer.start(200)

        self._append_log("info", f"配置已加载：{cfg.general.env} 环境 | {cfg.general.bar} K线 | "
                                 f"单笔 {cfg.risk.margin_per_trade_usdt}U × {cfg.risk.leverage}x | "
                                 f"最多 {cfg.risk.max_positions} 仓")
        if not cfg["api_keys"].get("OKX_API_KEY"):
            self._append_log("warning", "未检测到 API 密钥：请复制 .env.example 为 .env 并填入模拟盘密钥"
                                        "（或勾选「演练模式」先试跑）")

    # ---------------- UI ----------------

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        # 顶部控制条
        top = QHBoxLayout()
        self.start_btn = QPushButton("▶ 开始监控")
        self.start_btn.setMinimumHeight(34)
        self.start_btn.clicked.connect(self.start_monitor)
        self.stop_btn = QPushButton("■ 停止")
        self.stop_btn.setMinimumHeight(34)
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_monitor)
        self.scan_btn = QPushButton("扫描一次（只看信号）")
        self.scan_btn.setMinimumHeight(34)
        self.scan_btn.clicked.connect(self.scan_once)
        self.dry_check = QCheckBox("演练模式（不下真单）")
        top.addWidget(self.start_btn)
        top.addWidget(self.stop_btn)
        top.addWidget(self.scan_btn)
        top.addWidget(self.dry_check)
        top.addStretch(1)
        root.addLayout(top)

        # 状态条
        status = QHBoxLayout()
        self.state_label = QLabel("状态：已停止")
        self.env_label = QLabel(f"环境：{self.cfg.general.env}")
        self.pos_label = QLabel(f"持仓：0/{self.cfg.risk.max_positions}")
        for w in (self.state_label, self.env_label, self.pos_label):
            w.setStyleSheet("font-weight: 600;")
            status.addWidget(w)
            status.addSpacing(18)
        status.addStretch(1)
        root.addLayout(status)

        # 离信号最近的候选（每轮扫描刷新）
        self.closest_label = QLabel("离信号最近的候选：等待首轮扫描…")
        self.closest_label.setWordWrap(True)
        t = self.theme
        self.closest_label.setStyleSheet(
            f"padding:6px; border:1px solid {t['border']}; border-radius:6px; "
            f"background:{t['alert_bg']}; color:{t['alert_fg']};")
        root.addWidget(self.closest_label)

        # 待确认区域
        self.confirm_label = QLabel("暂无待确认信号")
        self.confirm_label.setWordWrap(True)
        self.confirm_label.setStyleSheet(
            f"padding:8px; border:1px solid {t['confirm_border']}; border-radius:6px; "
            f"background:{t['confirm_bg']}; color:{t['confirm_fg']};"
            "font-family: Menlo, 'PingFang SC', monospace;")
        root.addWidget(self.confirm_label)
        confirm_btns = QHBoxLayout()
        self.okx_btn = QPushButton("🖥 打开 OKX")
        self.okx_btn.setEnabled(False)
        self.okx_btn.setToolTip("切到 OKX 桌面端，并把该币种复制到剪贴板（在 OKX 里 Cmd+V 搜索）")
        self.okx_btn.clicked.connect(self._open_okx)
        self.ok_btn = QPushButton("✅ 确认")
        self.skip_btn = QPushButton("⛔ 跳过")
        self.ok_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.ok_btn.clicked.connect(lambda: self._answer(True))
        self.skip_btn.clicked.connect(lambda: self._answer(False))
        confirm_btns.addWidget(self.okx_btn)
        confirm_btns.addWidget(self.ok_btn)
        confirm_btns.addWidget(self.skip_btn)
        confirm_btns.addStretch(1)
        root.addLayout(confirm_btns)

        # 持仓表格
        root.addWidget(QLabel("当前持仓"))
        self.pos_table = QTableWidget(0, 6)
        self.pos_table.setHorizontalHeaderLabels(
            ["合约", "方向", "张数", "入场价", "止损价", "开仓时间"])
        self.pos_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.pos_table.setMaximumHeight(150)
        self.pos_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.pos_table.setAlternatingRowColors(True)
        root.addWidget(self.pos_table)

        # 日志
        root.addWidget(QLabel("运行日志"))
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(800)
        root.addWidget(self.log_view, stretch=1)

    # ---------------- 操作 ----------------

    def start_monitor(self) -> None:
        if self.running:
            return
        dry = self.dry_check.isChecked()
        if not dry and not self.cfg["api_keys"].get("OKX_API_KEY"):
            QMessageBox.warning(self, "缺少 API 密钥",
                                "请复制 .env.example 为 .env 并填入 OKX 模拟盘 API 密钥，"
                                "或勾选「演练模式」先试跑。")
            return
        # 实盘双保险：与命令行 --live 等价，界面这里用配置开关 + 二次确认
        if not dry and self.cfg.general.env == "live":
            if not self.cfg.general.get("allow_live", False):
                QMessageBox.critical(self, "已拒绝实盘",
                                     "config.toml 的 [general].allow_live=false，"
                                     "实盘被禁止。若确认要用真实资金，请改为 true 后重启。")
                return
            ans = QMessageBox.warning(
                self, "实盘模式确认",
                "当前 env=live，点击「开始」后所有通过确认的下单都将使用【真实资金】。\n\n"
                "确定要启动实盘监控吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
        self.running = True
        self.stop_event.clear()
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.dry_check.setEnabled(False)
        self.state_label.setText("状态：启动中…")
        self.worker = threading.Thread(target=self._worker_main, args=(dry,), daemon=True)
        self.worker.start()

    def stop_monitor(self) -> None:
        if not self.running:
            return
        self.state_label.setText("状态：正在停止…")
        self.bridge.answer(False)   # 若有待确认信号，按跳过处理
        self.stop_event.set()

    def _answer(self, ok: bool) -> None:
        self.bridge.answer(ok)
        self.pending_detail = ""
        self.pending_inst = None
        self.ok_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.okx_btn.setEnabled(False)
        self.confirm_label.setText("已处理，等待下一步…")

    def _open_okx(self) -> None:
        """切到 OKX 桌面端并复制币种；失败则回退到网页。"""
        if not self.pending_inst:
            return
        symbol = self.pending_inst.split("-")[0]
        QApplication.clipboard().setText(symbol)
        opened = False
        try:
            r = subprocess.run(["open", "-a", "OKX"], capture_output=True, timeout=5)
            opened = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            opened = False
        if opened:
            self._append_log("info", f"已切换到 OKX 桌面端，{symbol} 已复制到剪贴板"
                                     f"（在 OKX 搜索框按 Cmd+V 即可）")
        else:
            QDesktopServices.openUrl(QUrl(okx_trade_url(self.pending_inst)))
            self._append_log("warning", "未找到 OKX 桌面应用，已改用网页打开")

    def scan_once(self) -> None:
        cfg = self.cfg
        q = self.events

        def work():
            try:
                client = make_client(cfg, self.logger)
                if not client.ping():
                    q.put({"type": "log", "level": "error",
                           "message": "无法连接 OKX（检查代理设置）"})
                    return
                cache = market.CandleCache(market.BAR_MS[cfg.general.bar])
                cands = market.screen_universe(client, cfg)
                liquid, longs, shorts = market.split_pools(cands, cfg)
                targets = market.build_eval_targets(cands, cfg)
                q.put({"type": "log", "level": "info",
                       "message": f"扫描：{len(cands)} 个合约 | 成交额达标 {len(liquid)} | "
                                  f"多头池 {len(longs)} | 空头池 {len(shorts)} | 评估 {len(targets)}"})
                passed = 0
                for c, direction in targets:
                    try:
                        candles = market.get_candles_cached(client, cache, c.inst_id,
                                                            cfg.general.bar, 300)
                    except Exception:  # noqa: BLE001
                        continue
                    res = strategy.evaluate_entry(candles, direction, cfg)
                    if res.passed:
                        passed += 1
                        sig = strategy.make_signal(c.inst_id, res, cfg, c.turnover_usdt)
                        pot = sig["potential"]
                        q.put({"type": "log", "level": "info",
                               "message": f"✅ 潜在信号（未下单）：{c.inst_id} [{direction}] "
                                          f"潜力 {pot['score']:.0f}({pot['grade']}) "
                                          f"现价 {sig['ref_price']:.6g} 止损 {sig['sl_price']:.6g} | "
                                          + "，".join(sig["reasons"])})
                q.put({"type": "log", "level": "info", "message": f"扫描完成：通过 {passed} 个信号"})
            except Exception as e:  # noqa: BLE001
                q.put({"type": "log", "level": "error", "message": f"扫描出错: {e}"})

        threading.Thread(target=work, daemon=True).start()

    # ---------------- worker ----------------

    def _worker_main(self, dry: bool) -> None:
        cfg = self.cfg
        q = self.events
        env = cfg.general.env
        try:
            client = make_client(cfg, self.logger)
            client.sync_time(force=True)
            if not client.ping():
                q.put({"type": "log", "level": "error",
                       "message": "无法连接 OKX（检查代理设置），监控未启动"})
                q.put({"type": "stopped"})
                return
            state = State(cfg, env=env, logger=self.logger)
            trader = Trader(client, cfg, state, dry_run=dry, logger=self.logger)
            monitor = Monitor(cfg, client, trader, state, self.logger,
                              confirm_fn=self.bridge.ask, auto=False,
                              on_event=lambda ev: (q.put(ev) if ev.get("type") != "log" else None))
            if not dry:
                monitor.prepare()
            q.put({"type": "started"})
            interval = int(cfg.runtime.scan_interval_sec)
            while not self.stop_event.is_set():
                try:
                    monitor.run_once()
                except Exception as e:  # noqa: BLE001 单轮出错不退出，下一轮重试
                    self.logger.warning("本轮循环出错（下轮重试）: %s", e)
                self.stop_event.wait(interval)
        except Exception as e:  # noqa: BLE001
            self.logger.error("监控线程异常退出: %s", e)
        finally:
            q.put({"type": "stopped"})

    # ---------------- 事件轮询 ----------------

    def _pump(self) -> None:
        while True:
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                break
            etype = ev.get("type")
            if etype == "log":
                self._append_log(ev.get("level", "info"), ev.get("message", ""))
            elif etype == "signal_detail":
                self.pending_detail = ev.get("text", "")
                if ev.get("inst_id"):
                    self.pending_inst = ev["inst_id"]
            elif etype == "positions":
                self._refresh_positions(ev.get("positions", []))
            elif etype == "closest":
                items = ev.get("items") or []
                ts_str = time.strftime("%H:%M:%S")
                if not items:
                    self.closest_label.setText(
                        f"离信号最近的候选（{ts_str}）：本轮无可评估候选")
                else:
                    lines = [f"{it['inst_id']} [{it['direction']}] 还差："
                             + "；".join(it.get("fails", [])[:3]) for it in items]
                    self.closest_label.setText(
                        f"离信号最近的候选（{ts_str} 更新）：\n" + "\n".join(lines))
            elif etype == "scan_done":
                self.pos_label.setText(
                    f"持仓：{ev.get('held', 0)}/{self.cfg.risk.max_positions}")
            elif etype == "started":
                self.state_label.setText("状态：监控中 ●")
            elif etype == "stopped":
                self._on_worker_stopped()

        # 待确认信号（有详情卡片时优先展示卡片）
        prompt, deadline = self.bridge.snapshot()
        if prompt:
            left = max(0, int(deadline - time.time()))
            detail = self.pending_detail or prompt
            self.confirm_label.setText(f"⏳ 待确认信号（{left} 秒后自动跳过）\n{detail}")
            self.ok_btn.setEnabled(True)
            self.skip_btn.setEnabled(True)
            self.okx_btn.setEnabled(bool(self.pending_inst))
            self.okx_btn.setText(
                f"🖥 打开 OKX（{self.pending_inst.split('-')[0]}）" if self.pending_inst
                else "🖥 打开 OKX")
        elif self.ok_btn.isEnabled():
            self.confirm_label.setText("暂无待确认信号")
            self.pending_detail = ""
            self.pending_inst = None
            self.ok_btn.setEnabled(False)
            self.skip_btn.setEnabled(False)
            self.okx_btn.setEnabled(False)
            self.okx_btn.setText("🖥 打开 OKX")

    def _on_worker_stopped(self) -> None:
        self.running = False
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.dry_check.setEnabled(True)
        self.state_label.setText("状态：已停止")

    def _refresh_positions(self, positions: list) -> None:
        self.pos_table.setRowCount(len(positions))
        for row, p in enumerate(positions):
            cells = [
                p.get("inst_id", ""),
                "多" if p.get("direction") == "long" else "空",
                str(p.get("sz", "")),
                f"{p.get('entry_price', 0):.6g}" if p.get("entry_price") else "-",
                f"{p.get('sl_price', 0):.6g}" if p.get("sl_price") else "无",
                fmt_ts(int(p.get("candle_ts") or 0)) if p.get("candle_ts") else
                str(p.get("opened_at", ""))[:16],
            ]
            for col, text in enumerate(cells):
                self.pos_table.setItem(row, col, QTableWidgetItem(str(text)))
        self.pos_label.setText(f"持仓：{len(positions)}/{self.cfg.risk.max_positions}")

    def _append_log(self, level: str, message: str) -> None:
        t = self.theme
        color = {"error": t["log_error"], "warning": t["log_warning"]}.get(level, t["log_info"])
        prefix = {"error": "❌ ", "warning": "⚠️ "}.get(level, "")
        self.log_view.appendHtml(
            f'<span style="color:{color};">{time.strftime("%H:%M:%S")} {prefix}{message}</span>')
        self.log_view.moveCursor(QTextCursor.End)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        if self.running:
            self.bridge.answer(False)
            self.stop_event.set()
            if self.worker:
                self.worker.join(timeout=3)
        event.accept()


def main() -> int:
    cfg = load_config()
    app = QApplication([])
    app.setApplicationName("OKX 监控助手")
    win = MainWindow(cfg)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
