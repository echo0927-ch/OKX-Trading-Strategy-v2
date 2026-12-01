"""OKX V5 REST 客户端：签名 / 代理 / 模拟盘 / 重试 / 节流 / 时钟校正

- 公共行情接口（tickers/candles/instruments/time）无需鉴权
- 账户与交易接口自动带签名头：OK-ACCESS-KEY/SIGN/TIMESTAMP/PASSPHRASE
- 模拟盘：同一域名 + 请求头 x-simulated-trading: 1（由 demo 参数控制，默认 False、须显式开启）
  ⚠ 该头对公共行情接口同样生效：会把 tickers/instruments/candles 路由进模拟盘宇宙（合约子集），
  主流币也会报 51001"不存在"。读行情的脚本/研究工具一律 demo=False（2026-11-29 曾因此误判 40 个合约"下架"）。
- 中国大陆网络环境通过本地代理访问（proxy 参数，config 驱动）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests

BASE_URL = "https://www.okx.com"


class OkxApiError(Exception):
    """OKX 业务错误（HTTP 200 但 code != 0）或重试耗尽的网络错误。"""

    def __init__(self, code: str, msg: str, payload: dict | None = None):
        super().__init__(f"OKX API 错误 code={code} msg={msg}")
        self.code = code
        self.msg = msg
        self.payload = payload or {}

    def s_code(self) -> str | None:
        """交易类接口失败时，真实错误码在 data[0].sCode。"""
        data = self.payload.get("data") or []
        if data and isinstance(data[0], dict):
            return data[0].get("sCode")
        return None


class _Retryable(Exception):
    pass


class OkxClient:
    def __init__(self, api_key: str = "", api_secret: str = "", passphrase: str = "",
                 demo: bool = False, proxy: str = "http://127.0.0.1:7890",
                 base_url: str = BASE_URL, timeout: float = 15.0,
                 min_interval: float = 0.15, logger: logging.Logger | None = None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.demo = demo
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval = min_interval
        self.session = requests.Session()
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self._last_request_ts = 0.0
        self._time_offset_ms = 0
        self._time_synced_at = 0.0
        self.log = logger or logging.getLogger("okx")

    # ---------------- 基础 ----------------

    def _throttle(self) -> None:
        """全局最小请求间隔，配合 50011 退避做限速保护。"""
        wait = self.min_interval - (time.time() - self._last_request_ts)
        if wait > 0:
            time.sleep(wait)
        self._last_request_ts = time.time()

    def _now_ms(self) -> int:
        return int(time.time() * 1000) + self._time_offset_ms

    @staticmethod
    def _iso_ts(ms: int) -> str:
        dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"

    def _sign(self, ts: str, method: str, request_path: str, body: str) -> str:
        msg = f"{ts}{method.upper()}{request_path}{body}"
        mac = hmac.new(self.api_secret.encode(), msg.encode(), hashlib.sha256)
        return base64.b64encode(mac.digest()).decode()

    def _headers(self, method: str, request_path: str, body: str, auth: bool) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.demo:
            headers["x-simulated-trading"] = "1"
        if auth:
            ts = self._iso_ts(self._now_ms())
            headers["OK-ACCESS-KEY"] = self.api_key
            headers["OK-ACCESS-SIGN"] = self._sign(ts, method, request_path, body)
            headers["OK-ACCESS-TIMESTAMP"] = ts
            headers["OK-ACCESS-PASSPHRASE"] = self.passphrase
        return headers

    def request(self, method: str, path: str, params: dict | None = None,
                body: dict | None = None, auth: bool = False, retries: int = 3) -> list:
        """统一请求入口。返回 data 列表；业务错误抛 OkxApiError；网络类错误指数退避重试。"""
        method = method.upper()
        query = ("?" + urlencode(params)) if params else ""
        request_path = path + query  # 签名必须包含完整路径+查询串
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
        last_err: Exception | None = None

        for attempt in range(retries + 1):
            try:
                self._throttle()
                headers = self._headers(method, request_path, body_str, auth)
                resp = self.session.request(
                    method, self.base_url + request_path,
                    data=body_str if body_str else None,
                    headers=headers, proxies=self.proxies, timeout=self.timeout,
                )
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise _Retryable(f"HTTP {resp.status_code}")
                try:
                    payload = resp.json()
                except ValueError as e:
                    raise _Retryable(f"响应非 JSON: {resp.text[:200]}") from e

                code = str(payload.get("code", ""))
                if code == "0":
                    return payload.get("data") or []
                if code == "50011":  # 触发限速
                    raise _Retryable("限速 code=50011")

                # 业务错误：交易接口的真实错误码在 data[0].sCode
                data = payload.get("data") or []
                detail = ""
                if data and isinstance(data[0], dict) and data[0].get("sCode"):
                    detail = f" sCode={data[0].get('sCode')} sMsg={data[0].get('sMsg')}"
                raise OkxApiError(code, str(payload.get("msg", "")) + detail, payload)

            except (requests.RequestException, _Retryable) as e:
                last_err = e
                # 丢弃连接池：代理/交易所会静默关闭空闲的 keep-alive 连接，
                # 复用旧连接必然报 ReadTimeout/SSLError/ProxyError，重建后重试即可恢复
                self.session.close()
                self.session = requests.Session()
                if attempt < retries:
                    backoff = 1.5 * (2 ** attempt)
                    self.log.debug("请求失败(%s): %s %s，%.1fs 后重试(%d/%d)",
                                   e.__class__.__name__, method, request_path,
                                   backoff, attempt + 1, retries)
                    time.sleep(backoff)

        raise OkxApiError("NETWORK", f"重试 {retries} 次后仍失败: {last_err}")

    # ---------------- 公共行情 ----------------

    def get_server_time(self) -> int:
        data = self.request("GET", "/api/v5/public/time")
        return int(data[0]["ts"])

    def sync_time(self, force: bool = False) -> int:
        """用服务器时间校正本地时钟偏移（签名时间戳用），默认 5 分钟同步一次。"""
        now = time.time()
        if not force and now - self._time_synced_at < 300:
            return self._time_offset_ms
        try:
            server_ms = self.get_server_time()
            self._time_offset_ms = server_ms - int(now * 1000)
            self._time_synced_at = now
        except Exception as e:  # 网络不通时保持旧偏移即可
            self.log.warning("时间同步失败，使用本地时钟: %s", e)
        return self._time_offset_ms

    def ping(self) -> bool:
        try:
            self.get_server_time()
            return True
        except Exception:
            return False

    def get_tickers(self, inst_type: str = "SWAP") -> list:
        return self.request("GET", "/api/v5/market/tickers", params={"instType": inst_type})

    def get_candles(self, inst_id: str, bar: str = "4H", limit: int = 300) -> list:
        return self.request("GET", "/api/v5/market/candles",
                            params={"instId": inst_id, "bar": bar, "limit": str(limit)})

    def get_history_candles(self, inst_id: str, bar: str = "4H",
                            after: int | None = None, limit: int = 100) -> list:
        """历史 K 线（老数据分页）：after=ts 返回早于该时间戳的记录，单次最多 100 条。"""
        params: dict = {"instId": inst_id, "bar": bar, "limit": str(limit)}
        if after:
            params["after"] = str(after)
        return self.request("GET", "/api/v5/market/history-candles", params=params)

    def get_instruments(self, inst_type: str = "SWAP", inst_id: str | None = None) -> list:
        params = {"instType": inst_type}
        if inst_id:
            params["instId"] = inst_id
        return self.request("GET", "/api/v5/public/instruments", params=params)

    # ---------------- 账户 ----------------

    def get_account_config(self) -> dict:
        return self.request("GET", "/api/v5/account/config", auth=True)[0]

    def get_balance(self, ccy: str = "USDT") -> dict:
        return self.request("GET", "/api/v5/account/balance",
                            params={"ccy": ccy}, auth=True)[0]

    def get_positions(self, inst_type: str = "SWAP", inst_id: str | None = None) -> list:
        params = {"instType": inst_type}
        if inst_id:
            params["instId"] = inst_id
        return self.request("GET", "/api/v5/account/positions", params=params, auth=True)

    def set_leverage(self, inst_id: str, lever: int, mgn_mode: str,
                     pos_side: str | None = None) -> dict:
        body = {"instId": inst_id, "lever": str(lever), "mgnMode": mgn_mode}
        if pos_side:
            body["posSide"] = pos_side
        data = self.request("POST", "/api/v5/account/set-leverage", body=body, auth=True)
        return data[0] if data else {}

    # ---------------- 交易 ----------------

    def place_order(self, body: dict) -> dict:
        data = self.request("POST", "/api/v5/trade/order", body=body, auth=True)
        return data[0] if data else {}

    def get_order(self, inst_id: str, cl_ord_id: str | None = None,
                  ord_id: str | None = None) -> dict:
        params = {"instId": inst_id}
        if cl_ord_id:
            params["clOrdId"] = cl_ord_id
        if ord_id:
            params["ordId"] = ord_id
        data = self.request("GET", "/api/v5/trade/order", params=params, auth=True)
        return data[0] if data else {}

    def place_algo_order(self, body: dict) -> dict:
        data = self.request("POST", "/api/v5/trade/order-algo", body=body, auth=True)
        return data[0] if data else {}

    def get_algo_pending(self, inst_type: str = "SWAP", inst_id: str | None = None,
                         ord_type: str = "conditional") -> list:
        """查询未触发的算法挂单（止损/止盈单等）。ordType 为必填参数（实测缺失报 51000）。"""
        params = {"instType": inst_type, "ordType": ord_type}
        if inst_id:
            params["instId"] = inst_id
        return self.request("GET", "/api/v5/trade/orders-algo-pending", params=params, auth=True)

    def cancel_algo_orders(self, orders: list[dict]) -> list:
        """批量撤销算法挂单。orders = [{"instId": ..., "algoId": ...}, ...]"""
        return self.request("POST", "/api/v5/trade/cancel-algos", body=orders, auth=True)

    def close_position(self, inst_id: str, mgn_mode: str,
                      pos_side: str | None = None) -> dict:
        # autoCxl=True：平仓时自动撤销该合约的挂单（含附带/独立止损单）
        body: dict = {"instId": inst_id, "mgnMode": mgnMode, "autoCxl": True}
        if pos_side:
            body["posSide"] = pos_side
        data = self.request("POST", "/api/v5/trade/close-position", body=body, auth=True)
        return data[0] if data else {}

    # ---------------- 成交记录（只读） ----------------

    def get_fills_history(self, inst_type: str = "SWAP", inst_id: str | None = None,
                          after: str | None = None, limit: int = 100) -> list:
        """历史成交明细（近 3 个月）：GET /api/v5/trade/fills-history。

        after=ts（毫秒字符串）：返回早于该时间的记录，用于向前翻页。
        返回行含 instId / fillPx / fillSz / side / ordType / fee / ts 等字段。
        """
        params: dict = {"instType": inst_type, "limit": str(min(int(limit), 100))}
        if inst_id:
            params["instId"] = inst_id
        if after:
            params["after"] = str(after)
        return self.request("GET", "/api/v5/trade/fills-history",
                            params=params, auth=True)

    def get_all_fills(self, inst_type: str = "SWAP",
                      max_pages: int = 30) -> list:
        """拉取全部历史成交（自动翻页，升序返回）。每页最多 100 条。"""
        out: list = []
        after: str | None = None
        for _ in range(max_pages):
            rows = self.get_fills_history(inst_type, after=after)
            if not rows:
                break
            out.extend(rows)
            if len(rows) < 100:
                break
            after = str(rows[-1].get("ts"))
        out.sort(key=lambda r: int(r.get("ts", 0)))
        return out
