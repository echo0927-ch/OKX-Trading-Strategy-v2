"""本地状态持久化（state/state_<env>.json）：

- 持仓镜像（以 OKX 交易所为准，启动时对账覆盖）
- 每个合约最后处理过的已收盘 K 线时间戳（防止同一根 K 线重复决策）
- 平仓冷却期
- 已处理信号去重（clOrdId 前缀）
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .config import NS


class State:
    def __init__(self, cfg: NS, env: str = "demo", logger: logging.Logger | None = None):
        self.log = logger or logging.getLogger("bot")
        self.path = Path(cfg._root) / "state" / f"state_{env}.json"
        self.data: dict = {
            "positions": {},        # instId -> {direction, sz, entry_price, sl_price, tp_price, ...}
            "last_candle_ts": {},   # instId -> 最后处理过的已收盘K线 ts
            "cooldown": {},         # instId -> 冷却到哪个K线 ts 为止
            "processed": [],        # 已处理的 clOrdId（保留最近 200 条）
            "daily": None,          # {"date": "YYYY-MM-DD", "equity": 日初权益}
        }
        self._load()

    # ---------- 持久化 ----------

    def _load(self) -> None:
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                self.data.update(loaded)
                self.log.info("状态已加载: %s（持仓 %d 个）",
                              self.path.name, len(self.data["positions"]))
            except (json.JSONDecodeError, OSError) as e:
                self.log.warning("状态文件损坏，忽略重建: %s", e)

    def save(self) -> None:
        self.path.parent.mkdir(exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---------- 持仓 ----------

    def open_positions(self) -> list[dict]:
        return list(self.data["positions"].values())

    def get_position(self, inst_id: str) -> dict | None:
        return self.data["positions"].get(inst_id)

    def add_position(self, pos: dict) -> None:
        self.data["positions"][pos["inst_id"]] = pos
        self.save()

    def remove_position(self, inst_id: str) -> None:
        self.data["positions"].pop(inst_id, None)
        self.save()

    def update_position(self, inst_id: str, **fields) -> None:
        pos = self.data["positions"].get(inst_id)
        if pos:
            pos.update(fields)
            self.save()

    # ---------- 最后处理的 K 线 ----------

    def last_candle_ts(self, inst_id: str) -> int | None:
        return self.data["last_candle_ts"].get(inst_id)

    def set_last_candle_ts(self, inst_id: str, ts: int) -> None:
        self.data["last_candle_ts"][inst_id] = int(ts)
        self.save()

    # ---------- 冷却 ----------

    def cooldown_until(self, inst_id: str) -> int | None:
        return self.data["cooldown"].get(inst_id)

    def set_cooldown(self, inst_id: str, until_ts: int) -> None:
        self.data["cooldown"][inst_id] = int(until_ts)
        self.save()

    # ---------- 当日权益基准（亏损熔断用） ----------

    def daily_equity(self) -> dict | None:
        return self.data.get("daily")

    def set_daily_equity(self, date: str, equity: float) -> None:
        self.data["daily"] = {"date": date, "equity": float(equity)}
        self.save()

    # ---------- 信号去重 ----------

    def is_processed(self, key: str) -> bool:
        return key in self.data["processed"]

    def mark_processed(self, key: str) -> None:
        proc = self.data["processed"]
        proc.append(key)
        if len(proc) > 200:
            del proc[:-200]
        self.save()
