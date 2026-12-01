"""指标单元测试：全部用可手算的数值对照（容差 1e-9）"""
import math

from src import indicators as ind


def approx(a, b, eps=1e-9):
    assert a is not None and b is not None and abs(a - b) < eps, f"{a} != {b}"


# ---------------- EMA ----------------

def test_ema_seed_and_recursion():
    values = [float(i) for i in range(1, 11)]  # 1..10
    e = ind.ema(values, 3)
    assert e[0] is None and e[1] is None
    approx(e[2], 2.0)          # (1+2+3)/3
    approx(e[3], 3.0)          # 0.5*4 + 0.5*2
    approx(e[4], 4.0)
    approx(e[9], 9.0)          # 线性序列 EMA 与值同轨


def test_ema_insufficient_data():
    assert ind.ema([1.0, 2.0], 3) == [None, None]


# ---------------- MACD ----------------

def test_macd_constant_series():
    closes = [100.0] * 60
    m = ind.compute_macd(closes)
    assert m["dif"][24] is None          # slow-1 = 25 之前未定义
    assert m["dif"][25] == 0.0
    assert m["dea"][32] is None          # 25 + signal - 1 = 33 之前未定义
    approx(m["dea"][33], 0.0)
    approx(m["hist"][40], 0.0)


def test_macd_relations():
    closes = [100.0 + 10.0 * math.sin(i / 5.0) + i * 0.1 for i in range(120)]
    m = ind.compute_macd(closes)
    ef = ind.ema(closes, 12)
    es = ind.ema(closes, 26)
    for i in range(len(closes)):
        if m["dif"][i] is not None:
            approx(m["dif"][i], ef[i] - es[i])
        if m["hist"][i] is not None:
            approx(m["hist"][i], m["dif"][i] - m["dea"][i])


# ---------------- 柱体连续放大计数 ----------------

def test_hist_run_long_counts():
    # 从末尾往前连续放大 4 根
    assert ind.hist_run([-1.0, -0.5, 0.0, 0.5, 1.0], "long") == 4
    # 中间有中断 → 只数末尾 2 根
    assert ind.hist_run([1.0, 0.8, 0.9, 2.0], "long") == 2
    # 相等视为中断
    assert ind.hist_run([1.0, 1.0], "long") == 0
    # 最后一根未放大
    assert ind.hist_run([1.0, 2.0, 1.5], "long") == 0


def test_hist_run_short_is_mirror():
    assert ind.hist_run([1.0, 0.5, 0.6, 0.2], "short") == 1
    assert ind.hist_run([1.0, 0.5, 0.2, -0.1], "short") == 3
    assert ind.hist_run([-1.0, -2.0, -1.5], "short") == 0


def test_hist_run_with_none():
    assert ind.hist_run([None, 1.0, 2.0], "long") == 1
    assert ind.hist_run([1.0, None], "long") == 0


# ---------------- DIF 拐头计数 ----------------

def test_dif_turn_run():
    assert ind.dif_turn_run([1.0, 3.0, 2.0, 1.0], down=True) == 2
    assert ind.dif_turn_run([1.0, 0.5, 1.0, 2.0], down=False) == 2
    assert ind.dif_turn_run([1.0, 2.0, 3.0], down=True) == 0


# ---------------- 金叉/死叉距今根数 ----------------

def test_bars_since_cross():
    dif = [0.0, 1.0, 2.0, 3.0, 2.0, 1.0]
    dea = [1.0, 1.0, 1.0, 1.0, 1.0, 1.0]
    # 金叉发生在 i=2（1<=1 且 2>1），距今 5-2=3 根
    assert ind.bars_since_cross(dif, dea, "long") == 3
    # 序列里没有死叉
    assert ind.bars_since_cross(dif, dea, "short") is None

    dif2 = [2.0, 2.0, 2.0, -1.0]
    dea2 = [1.0, 1.0, 1.0, 1.0]
    assert ind.bars_since_cross(dif2, dea2, "short") == 0


# ---------------- ATR（Wilder） ----------------

def test_atr_wilder():
    highs = [10.0, 11.0, 12.0]
    lows = [9.0, 9.0, 10.0]
    closes = [9.5, 10.0, 11.0]
    a = ind.atr(highs, lows, closes, period=2)
    assert a[0] is None
    approx(a[1], 1.5)                  # (TR0=1 + TR1=2)/2
    approx(a[2], 1.75)                 # (1.5*1 + TR2=2)/2


def test_atr_constant():
    highs = [10.0] * 20
    lows = [9.0] * 20
    closes = [9.5] * 20
    a = ind.atr(highs, lows, closes, period=14)
    approx(a[14], 1.0)
    approx(a[19], 1.0)


# ---------------- Donchian 位置 ----------------

def test_donchian_position():
    highs = [10.0] * 5
    lows = [0.0] * 5
    d = ind.donchian_position(highs, lows, 6.0, n=4)
    assert d is not None
    approx(d["p"], 0.6)
    approx(d["upper"], 10.0)
    approx(d["lower"], 0.0)
    approx(d["room_up_pct"], 4.0 / 6.0 * 100.0)
    approx(d["room_down_pct"], 100.0)


def test_donchian_excludes_current_bar():
    # 当前根（最后一根）极高，但窗口不含它 → upper 仍为 10
    highs = [10.0, 10.0, 10.0, 10.0, 999.0]
    lows = [0.0] * 5
    d = ind.donchian_position(highs, lows, 5.0, n=4)
    approx(d["upper"], 10.0)


def test_donchian_insufficient_and_flat():
    assert ind.donchian_position([1.0], [0.0], 1.0, n=4) is None
    assert ind.donchian_position([5.0] * 5, [5.0] * 5, 5.0, n=4) is None


# ---------------- DIF 斜率 ----------------

def test_dif_slope_pct():
    dif = [0.0, 1.0, 2.0, 3.0]
    close = [100.0, 100.0, 100.0, 100.0]
    approx(ind.dif_slope(dif, close, window=3, mode="pct"), 3.0)  # 3/100*100
    approx(ind.dif_slope(dif, close, window=1, mode="pct"), 1.0)
    assert ind.dif_slope([None, 1.0], [100.0, 100.0], window=1) is None
