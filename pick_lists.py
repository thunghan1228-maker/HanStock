"""每日名單（做多／做空）。2026-12-04 新增。

使用者要的：每個交易日收盤後，做多、做空各給最多 5 檔。
做多的目標是 3～5 天內漲 10%、停損 10%；做空是現股當沖、停損 5%。

規則是先拿三年日K 考過才定的（設計說明：docs/superpowers/specs/2026-12-04-daily-pick-lists-design.md）：
  做多＝大盤在月線上 ＋ 最強 5 個族群 ＋ 近 20 日漲 15% 以上 ＋ 連 2 天量縮 ＋ 站上樞紐線、DIF 在零軸上
  做空＝大盤在月線下 ＋ 今天剛跌破轉換線和樞紐線 ＋ DIF 剛翻負（5 天內）＋ 券資比不超過 30%
三年考試（扣成本）：做多 730 筆、勝率 54.7%、每筆 +1.21%；做空 546 筆、勝率 58.1%、每筆 +0.50%。

這個檔只放算法（純 Python，不加 numpy／pandas）和一張實盤紀錄表；
什麼時候算由 stock_models.run_once() 決定（收盤後跟選股模型一起算，用同一份日K，不另外讀資料）。
"""

from __future__ import annotations

from typing import Any

from stock_models import StockSeries

# ── 做多 ──
LONG_TARGET_PCT = 10.0     # 停利
LONG_STOP_PCT = 10.0       # 停損
LONG_HOLD_DAYS = 5         # 最多抱幾個交易日（含買進那天）
LONG_MIN_GAIN20 = 15.0     # 近 20 日漲幅門檻（%）
QUIET_RATIO = 0.7          # 量縮：當天量 ≤ 自己 20 日均量 × 0.7
QUIET_DAYS = 2             # 要連續幾天量縮（考試：只縮 1 天的每筆 +0.28%，第 2 天起 +1.35%）
# ── 做空（現股當沖）──
SHORT_STOP_PCT = 5.0       # 停損
SHORT_MAX_RATIO = 30.0     # 券資比超過這個不選（容易被軋）
DIF_FRESH_DAYS = 5         # DIF 翻負幾天內才算「剛翻負」
# ── 共同 ──
MIN_PRICE = 10.0           # 收盤價
MIN_VALUE = 50_000_000     # 20 日均成交值（元）
MIN_BARS = 60              # 至少要有幾根日K
MAX_PICKS = 5              # 每天每張名單最多幾檔
GROUP_TOP = 5              # 最強幾個族群
TENKAN_DAYS = 9            # 轉換線
KIJUN_DAYS = 26            # 樞紐線
MA_DAYS = 20               # 月線


def _midline(high: list[float], low: list[float], n: int) -> list[float | None]:
    """(n 根最高價 ＋ n 根最低價) ÷ 2；不滿 n 根是 None。跟網站 K 線圖的轉換線／樞紐線同一個算法。"""
    out: list[float | None] = [None] * len(high)
    for i in range(n - 1, len(high)):
        out[i] = (max(high[i - n + 1:i + 1]) + min(low[i - n + 1:i + 1])) / 2
    return out


def _ema(values: list[float], n: int) -> list[float]:
    out, alpha, prev = [], 2 / (n + 1), None
    for v in values:
        prev = v if prev is None else alpha * v + (1 - alpha) * prev
        out.append(prev)
    return out


def features(s: StockSeries) -> dict[str, list]:
    """這檔每天的轉換線、樞紐線、DIF（EMA12 − EMA26，第一根收盤當起點）、量比（當天量 ÷ 20 日均量）。
    算一次就記在 s._pl，同一輪計算裡做多、做空、觀察名單都會用到。"""
    got = getattr(s, "_pl", None)
    if got is not None:
        return got
    e12, e26 = _ema(s.close, 12), _ema(s.close, 26)
    got = {
        "tenkan": _midline(s.high, s.low, TENKAN_DAYS),
        "kijun": _midline(s.high, s.low, KIJUN_DAYS),
        "dif": [a - b for a, b in zip(e12, e26)],
        "vol_ratio": [v / m if m else None for v, m in zip(s.vol, s.v20)],
    }
    s._pl = got
    return got


def _index_series(index_rows: list[tuple[str, float]]) -> list[tuple[str, float, float | None]]:
    """[(日期, 收盤, 月線或 None)]，舊到新；同一天重複的留後面那筆，收盤不是正數的丟掉。"""
    clean = {str(d): float(v) for d, v in index_rows if v is not None and float(v) > 0}
    out, window = [], []
    for d in sorted(clean):
        window.append(clean[d])
        if len(window) > MA_DAYS:
            window.pop(0)
        out.append((d, clean[d], sum(window) / MA_DAYS if len(window) == MA_DAYS else None))
    return out


def market_map(index_rows: list[tuple[str, float]]) -> dict[str, bool]:
    """{日期: 加權指數那天收盤在月線之上}。只有算得出月線的日期才有；剛好等於月線不算站上。"""
    return {d: close > ma for d, close, ma in _index_series(index_rows) if ma is not None}


def market_light(index_rows: list[tuple[str, float]], until: str) -> dict[str, Any]:
    """名單那天（until）的大盤燈號。那天的指數還沒進來就回 pending——不能拿前一天的燈號出名單。"""
    rows = _index_series(index_rows)
    if not rows:
        return {"status": "pending", "date": None}
    at = next((k for k, row in enumerate(rows) if row[0] == until), None)
    if at is None or rows[at][2] is None:
        return {"status": "pending", "date": rows[-1][0]}
    _d, close, ma = rows[at]
    above = close > ma
    streak = 0
    for d, c, m in reversed(rows[:at + 1]):
        if m is None or (c > m) != above:
            break
        streak += 1
    return {"status": "ok", "date": until, "close": round(close, 2), "ma20": round(ma, 2), "above": above,
            "gapPct": round((close / ma - 1) * 100, 2), "streak": streak}


def _basic_ok(s: StockSeries, i: int) -> bool:
    """做多、做空共同的門檻：夠多根日K、股價、成交值，而且今天有交易（停牌那天的 K 棒不能拿來發訊號）。"""
    value = s.value20[i]
    return i >= MIN_BARS - 1 and s.close[i] >= MIN_PRICE and value is not None and value >= MIN_VALUE and s.vol[i] > 0


def long_signal(s: StockSeries, i: int, market: dict[str, bool] | None, *, need_market: bool = True) -> dict[str, Any] | None:
    """第 i 天收盤後這檔符不符合做多名單；符合就回「為什麼」（_sort 是排序用的量比，越小越前面）。
    market＝market_map() 的結果；None＝不判斷大盤（單元測試）。need_market=False＝大盤在月線下時的觀察名單用。"""
    d = s.dates[i]
    if need_market and market is not None and market.get(d) is not True:
        return None
    rank = s.hot_rank.get(d)
    if rank is None or rank >= GROUP_TOP or not _basic_ok(s, i):
        return None
    base = s.close[i - 20]
    if base <= 0:
        return None
    gain = (s.close[i] / base - 1) * 100
    if gain < LONG_MIN_GAIN20 - 1e-9:
        return None
    f = features(s)
    ratio = f["vol_ratio"]
    quiet = 0
    while i - quiet >= 0 and ratio[i - quiet] is not None and ratio[i - quiet] <= QUIET_RATIO:
        quiet += 1
    if quiet < QUIET_DAYS:
        return None
    tenkan, kijun = f["tenkan"][i], f["kijun"][i]
    if tenkan is None or kijun is None or s.close[i] <= kijun or f["dif"][i] <= 0:
        return None
    # 站上轉換線只顯示、不當條件：三年考試加了這條反而少賺（強勢股量縮整理時常常就在轉換線附近）
    return {"group": s.hot_group.get(d), "groupRank": rank + 1, "gain20": round(gain, 1), "volRatio": round(ratio[i], 2), "quietDays": quiet,
            "aboveTenkan": s.close[i] > tenkan, "tenkan": round(tenkan, 2), "kijun": round(kijun, 2), "_sort": ratio[i]}


def short_signal(s: StockSeries, i: int, market: dict[str, bool] | None) -> dict[str, Any] | None:
    """第 i 天收盤後這檔符不符合做空（隔天現股當沖）名單。_sort 是排序用的：20 日均成交值越大越前面（好券、好回補）。"""
    d = s.dates[i]
    if market is not None and market.get(d) is not False:
        return None
    if not _basic_ok(s, i):
        return None
    f = features(s)
    tenkan, kijun, dif = f["tenkan"], f["kijun"], f["dif"]
    if tenkan[i] is None or kijun[i] is None or not (s.close[i] < tenkan[i] and s.close[i] < kijun[i]):
        return None
    if tenkan[i - 1] is not None and kijun[i - 1] is not None and s.close[i - 1] < tenkan[i - 1] and s.close[i - 1] < kijun[i - 1]:
        return None                                    # 昨天就在兩條線下面了：不是「剛跌破」
    if dif[i] >= 0:
        return None
    neg = 1                                            # DIF 連續第幾天是負的
    while neg <= DIF_FRESH_DAYS and i - neg >= 0 and dif[i - neg] < 0:
        neg += 1
    if neg > DIF_FRESH_DAYS:
        return None
    short_ratio = s.short_ratio(i)
    if short_ratio is not None and short_ratio > SHORT_MAX_RATIO:
        return None
    prev = s.close[i - 1]
    return {"tenkan": round(tenkan[i], 2), "kijun": round(kijun[i], 2), "dayPct": round((s.close[i] / prev - 1) * 100, 2) if prev > 0 else None,
            "difDays": neg, "shortRatio": None if short_ratio is None else round(short_ratio, 1), "group": s.cold_group.get(d),
            "_sort": -s.value20[i]}
