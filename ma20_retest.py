"""月線攻防（我們自己的選股條件，不是老師的）：日線 20MA 往上時，回測月線後一根長紅站回（多）；
20MA 往下時，反彈到月線後一根長黑跌回（空）。

2026-12-18 使用者看 4576 日線圖後給的條件：不管盤中有沒有跌破 20MA，只要「收盤站上月線、收紅 K、而且 20MA 往上」；
空方是正好相反（反彈月線、收黑 K、收盤跌回月線下、20MA 往下）。

盤後用整根日K；盤中用「現在的價格當暫定收盤」，收盤才算數。

這支只放純算式（沒有資料庫、沒有網路），飆股雷達（grail_radar.compute_features）跟回測（scripts/ma20_retest_backtest.py）
共用同一份，兩邊算出來的特徵一樣才不會「回測是一套、畫面是另一套」。
"""
from __future__ import annotations

import math
from typing import Any, Sequence

# 起始門檻（多方；空方是鏡像）。調整後要重跑回測、更新 tests/test_ma20_retest.py。
SLOPE5_MIN = 0.3       # 20MA 5 天斜率 ≥ 0.3%（往上；空方 ≤ −0.3%）
BEFORE_MIN = 3.0       # 近 10 天（不含今天）收盤曾離月線 ≥ 3%（先在月線上面，才叫「回測」；空方鏡像）
TOUCH_MAX = 1.5        # 近 3 天（含今天）最低價碰到／跌破月線，或離月線不到 1.5%（空方：最高價）
PREV_MAX = 2.0         # 昨收離月線不超過 2%（昨天還在回檔裡，不是一路噴在月線上面；空方鏡像）
BODY_MIN = 2.0         # 實體 ≥ 2%（長紅／長黑）。不看影線：使用者說盤中有沒有跌破月線都算，只看收盤（回測上有無影線限制結果幾乎一樣）
CLOSE_MIN = 0.3        # 收盤要站上月線 0.3% 以上（空方：跌破 0.3% 以上）
MIN_PRICE = 10.0
MIN_VALUE_NTD = 3e7    # 近 20 日均成交值 ≥ 3,000 萬
MIN_BARS = 66          # 至少要有 60 日線的根數＋一些緩衝


def ma_series(values: Sequence[float], n: int) -> list[float]:
    """簡單移動平均；不夠 n 根的位置是 nan。"""
    out = [math.nan] * len(values)
    if len(values) < n:
        return out
    run = sum(values[:n])
    out[n - 1] = run / n
    for j in range(n, len(values)):
        run += values[j] - values[j - n]
        out[j] = run / n
    return out


def features_at(o: Sequence[float], h: Sequence[float], l: Sequence[float], c: Sequence[float], v: Sequence[float],
                ma20: Sequence[float], i: int) -> dict[str, float] | None:
    """第 i 根（i = 今天）的特徵；資料不夠或有壞值回 None。ma20 是 ma_series(c, 20)。"""
    if i < 25 or i >= len(c):
        return None
    m = ma20[i - 10:i + 1]
    if any(not (x == x) or x <= 0 for x in m):
        return None
    if c[i] <= 0 or o[i] <= 0 or c[i - 1] <= 0 or h[i] < l[i]:
        return None
    f: dict[str, float] = {}
    f["ma20_slope1"] = (ma20[i] / ma20[i - 1] - 1) * 100
    f["ma20_slope5"] = (ma20[i] / ma20[i - 5] - 1) * 100
    f["c_ma20"] = (c[i] / ma20[i] - 1) * 100
    f["pc_ma20"] = (c[i - 1] / ma20[i - 1] - 1) * 100
    f["body"] = (c[i] / o[i] - 1) * 100
    f["min_l_ma20_3"] = min((l[j] / ma20[j] - 1) * 100 for j in range(i - 2, i + 1))
    f["max_h_ma20_3"] = max((h[j] / ma20[j] - 1) * 100 for j in range(i - 2, i + 1))
    f["max_c_ma20_10"] = max((c[j] / ma20[j] - 1) * 100 for j in range(i - 10, i))
    f["min_c_ma20_10"] = min((c[j] / ma20[j] - 1) * 100 for j in range(i - 10, i))
    red = black = 0
    j = i
    while j > 0 and c[j] > o[j]:
        red += 1
        j -= 1
    j = i
    while j > 0 and c[j] < o[j]:
        black += 1
        j -= 1
    f["consec_red"] = float(red)
    f["consec_black"] = float(black)
    base = sum(v[i - 5:i]) / 5 if i >= 5 else 0.0
    f["v_v5"] = v[i] / base if base > 0 else 0.0
    return f


def liquid(c: Sequence[float], v: Sequence[float], i: int) -> bool:
    """基本流動性：收盤 ≥ 10 元、近 20 日（不含今天，盤中才有意義）均成交值 ≥ 3,000 萬。v 單位是張。"""
    if i < 20 or c[i] < MIN_PRICE:
        return False
    return sum(c[j] * v[j] * 1000 for j in range(i - 20, i)) / 20 >= MIN_VALUE_NTD


def long_hit(f: dict[str, float]) -> bool:
    return (f["ma20_slope5"] >= SLOPE5_MIN and f["ma20_slope1"] > 0
            and f["max_c_ma20_10"] >= BEFORE_MIN
            and f["min_l_ma20_3"] <= TOUCH_MAX
            and f["pc_ma20"] <= PREV_MAX
            and f["body"] >= BODY_MIN
            and f["c_ma20"] >= CLOSE_MIN
            and f["consec_red"] == 1)


def short_hit(f: dict[str, float]) -> bool:
    return (f["ma20_slope5"] <= -SLOPE5_MIN and f["ma20_slope1"] < 0
            and f["min_c_ma20_10"] <= -BEFORE_MIN
            and f["max_h_ma20_3"] >= -TOUCH_MAX
            and f["pc_ma20"] >= -PREV_MAX
            and f["body"] <= -BODY_MIN
            and f["c_ma20"] <= -CLOSE_MIN
            and f["consec_black"] == 1)


def hits(o: Sequence[float], h: Sequence[float], l: Sequence[float], c: Sequence[float], v: Sequence[float]) -> dict[str, Any]:
    """最後一根當今天，回 {"long": bool, "short": bool, "features": dict|None}。"""
    n = len(c)
    out: dict[str, Any] = {"long": False, "short": False, "features": None}
    if n < MIN_BARS:
        return out
    ma20 = ma_series(c, 20)
    i = n - 1
    f = features_at(o, h, l, c, v, ma20, i)
    if f is None or not liquid(c, v, i):
        return out
    out["features"] = f
    out["long"] = long_hit(f)
    out["short"] = short_hit(f)
    return out
