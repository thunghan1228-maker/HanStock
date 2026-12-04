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
