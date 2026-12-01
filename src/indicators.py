"""纯 Python 技术指标（无第三方依赖）。所有函数输入 list[float]，返回等长 list，未定义处为 None。

口径对齐 TradingView / OKX 图表：
- EMA：前 period 根 SMA 作种子，之后 α=2/(period+1) 递推
- MACD：DIF = EMA(fast) − EMA(slow)；DEA = EMA(DIF, signal)；HIST = DIF − DEA
  （中文软件常用 MACD = 2×(DIF−DEA)，策略只用到符号与单调性，系数不影响判断）
"""


def ema(values: list[float], period: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    alpha = 2.0 / (period + 1)
    prev = seed
    for i in range(period, n):
        prev = alpha * values[i] + (1 - alpha) * prev
        out[i] = prev
    return out


def compute_macd(closes: list[float], fast: int = 12, slow: int = 26,
                 signal: int = 9) -> dict[str, list[float | None]]:
    n = len(closes)
    ef = ema(closes, fast)
    es = ema(closes, slow)
    dif: list[float | None] = [None] * n
    for i in range(n):
        if ef[i] is not None and es[i] is not None:
            dif[i] = ef[i] - es[i]

    first = next((i for i, v in enumerate(dif) if v is not None), None)
    dea: list[float | None] = [None] * n
    if first is not None:
        valid = [v for v in dif[first:]]  # 从有效起点开始的纯 float 序列
        sig = ema(valid, signal)  # type: ignore[arg-type]
        for j, v in enumerate(sig):
            dea[first + j] = v

    hist: list[float | None] = [None] * n
    for i in range(n):
        if dif[i] is not None and dea[i] is not None:
            hist[i] = dif[i] - dea[i]
    return {"dif": dif, "dea": dea, "hist": hist}


def dif_slope(dif: list[float | None], close: list[float], window: int = 3,
              mode: str = "pct", atr_val: float | None = None) -> float | None:
    """DIF 陡峭度。pct: ΔDIF/价格×100（默认）；atr: ΔDIF/ATR（跨币可比）。"""
    if window <= 0 or len(dif) < window + 1 or not close:
        return None
    a, b = dif[-1], dif[-1 - window]
    if a is None or b is None:
        return None
    delta = a - b
    if mode == "atr":
        if not atr_val:
            return None
        return delta / atr_val
    return delta / close[-1] * 100.0


def hist_run(hist: list[float | None], direction: str) -> int:
    """柱体连续放大（口径A）计数：截至最后一根、与 direction 同向连续放大的根数。
    long: hist[i] > hist[i-1]（红柱一根比一根长）；short: hist[i] < hist[i-1]（绿柱越来越长）。
    相等视为中断。返回 2 表示"当前是连续放大的第 2 根"。"""
    run = 0
    i = len(hist) - 1
    while i >= 1:
        a, b = hist[i], hist[i - 1]
        if a is None or b is None:
            break
        expanding = a > b if direction == "long" else a < b
        if not expanding:
            break
        run += 1
        i -= 1
    return run


def dif_turn_run(dif: list[float | None], down: bool) -> int:
    """DIF 连续拐头计数：down=True 数连续下行，False 数连续上行。"""
    run = 0
    i = len(dif) - 1
    while i >= 1:
        a, b = dif[i], dif[i - 1]
        if a is None or b is None:
            break
        turning = a < b if down else a > b
        if not turning:
            break
        run += 1
        i -= 1
    return run


def bars_since_cross(dif: list[float | None], dea: list[float | None],
                     direction: str) -> int | None:
    """最近一次金叉(long)/死叉(short)距今根数；从未出现返回 None。"""
    last_idx: int | None = None
    for i in range(1, len(dif)):
        if dif[i] is None or dea[i] is None or dif[i - 1] is None or dea[i - 1] is None:
            continue
        if direction == "long":
            if dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]:  # type: ignore[operator]
                last_idx = i
        else:
            if dif[i - 1] >= dea[i - 1] and dif[i] < dea[i]:  # type: ignore[operator]
                last_idx = i
    if last_idx is None:
        return None
    return len(dif) - 1 - last_idx


def atr(highs: list[float], lows: list[float], closes: list[float],
        period: int = 14) -> list[float | None]:
    """Wilder ATR：首值 = 前 period 根 TR 的 SMA，之后 Wilder 平滑（RMA）。"""
    n = len(closes)
    out: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return out
    trs = [0.0] * n
    for i in range(n):
        if i == 0:
            trs[i] = highs[i] - lows[i]
        else:
            trs[i] = max(highs[i] - lows[i],
                         abs(highs[i] - closes[i - 1]),
                         abs(lows[i] - closes[i - 1]))
    prev = sum(trs[:period]) / period
    out[period - 1] = prev
    for i in range(period, n):
        prev = (prev * (period - 1) + trs[i]) / period
        out[i] = prev
    return out


def donchian_position(highs: list[float], lows: list[float], close: float,
                      n: int = 60) -> dict | None:
    """Donchian 通道位置（窗口不含当前根）：p = (close − lower) / (upper − lower)。

    返回 {"p", "upper", "lower", "room_up_pct", "room_down_pct"}；
    数据不足或区间为 0 时返回 None。
    """
    if n <= 1 or len(highs) < n + 1 or len(lows) < n + 1:
        return None
    win_high = highs[-n - 1:-1]
    win_low = lows[-n - 1:-1]
    upper = max(win_high)
    lower = min(win_low)
    if upper <= lower or close <= 0:
        return None
    p = (close - lower) / (upper - lower)
    return {
        "p": p,
        "upper": upper,
        "lower": lower,
        "room_up_pct": (upper - close) / close * 100.0,
        "room_down_pct": (close - lower) / close * 100.0,
    }
