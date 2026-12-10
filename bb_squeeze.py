"""布林「擠壓突破」的純計算（2026-12-10 使用者的核心操作；盤後選股 stock_models 和盤中 bb_intraday 共用，跟 K 線圖同一套定義）。

使用者的觀念：擠壓（帶子收縮）之後「第一根」碰上軌／下軌，上軌要往上、下軌要往下「同時張開」才算數；沒有一起張開就是假突破／假跌破。
族群股 735 檔日線回測（2024／前一年／近一年，收盤進、停損近 10 根最低、收盤破中軌連 3 根出，每筆平均）：
  兩軌一起張開 −0.4%／+3.2%／+4.4%，沒一起張開 −1.1%／+2.0%／+2.3%（三段都比較差 → 觀念成立）；
  再要求「收盤站上上軌」 −0.3%／+4.2%／+5.2%，其中多頭趨勢盤 +2.8%／+5.1%／+8.9%；
  放空：當根就空 −0.3%／+0.5%／+4.6%；等 1～2 根兩軌持續張開再空、而且是震盪盤 +1.3%／+0.3%／+7.0%。

定義：
  帶寬＝（上軌－下軌）÷中軌；收縮＝這一根的帶寬排在近 125 根裡最窄的 2 成（至少 60 根有資料）
  擠壓後第一根碰軌＝前 5 根（含這根）內有收縮、前 5 根沒碰過那條軌道、這根的最高 ≥ 上軌（最低 ≤ 下軌）
  兩軌一起張開＝上軌比前一根高、下軌比前一根低
盤別（均線 5>10>20>60 多頭排列＋MACD DIF 在零軸上＝多頭趨勢盤；顛倒＝空頭；其他＝震盪）也放這裡。

開口突破↑（open_touch；2026-12-10 使用者問「近 125 根最窄 2 成」會不會太嚴，定穎投控 12/1 站上上軌卻沒有訊號）：
  回測同一批、同一套進出（每筆平均）：有擠壓 −0.44%／+3.24%／+4.43%；放寬到 3 成、5 成、改看 60／250 根都差不多；
  完全不管有沒有擠壓 +1.16%／+3.08%／+5.64%；沒擠壓的那些 +2.19%／+2.93%／+6.45%，其中收盤站上上軌 +2.74%／+2.76%／+7.45%（勝率 36～39%）；隨便買約 +0.3%／+2.0%／+2.6%。
  ＝日線有用的是「前 5 根沒碰過上軌、這根第一次碰到＋上下軌一起張開」，有沒有先擠壓不是重點 → 沒擠壓的另外算一種「開口突破↑」。
  只有日線、只有往上：5 分K 每一種扣成本都是負的（放寬沒有比較好）；沒擠壓的第一次碰下軌去空 −6.0%／−3.0%／−4.8%（之後反而常反彈）。
"""

from __future__ import annotations

from typing import Any, Sequence

BB_N, BB_K = 20, 2.0
NARROW_WIN, NARROW_PCT, NARROW_MIN = 125, 0.2, 60
NEAR_BARS = 5          # 前幾根內有收縮才算「擠壓後」
FIRST_GAP = 5          # 前幾根沒碰過那條軌道才算「第一根」
MIN_BARS = 130


def bands(close: Sequence[float]) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """20 根均線（中軌）、上軌、下軌（2 倍母體標準差）。"""
    n = len(close)
    mid: list[float | None] = [None] * n
    up: list[float | None] = [None] * n
    lo: list[float | None] = [None] * n
    for i in range(BB_N - 1, n):
        w = close[i - BB_N + 1:i + 1]
        m = sum(w) / BB_N
        sd = (sum((x - m) ** 2 for x in w) / BB_N) ** 0.5
        mid[i], up[i], lo[i] = m, m + BB_K * sd, m - BB_K * sd
    return mid, up, lo


def bandwidth(mid: Sequence[float | None], up: Sequence[float | None], lo: Sequence[float | None]) -> list[float | None]:
    return [((u - d) / m) if (m and u is not None and d is not None) else None for m, u, d in zip(mid, up, lo)]


def narrow_at(bw: Sequence[float | None], i: int) -> bool:
    """第 i 根的帶寬是不是近 125 根裡最窄的 2 成。"""
    if i < 0 or i >= len(bw) or bw[i] is None:
        return False
    cnt = lower = 0
    for k in range(max(BB_N - 1, i - NARROW_WIN + 1), i + 1):
        v = bw[k]
        if v is None:
            continue
        cnt += 1
        if v < bw[i]:   # type: ignore[operator]
            lower += 1
    return cnt >= NARROW_MIN and lower <= cnt * NARROW_PCT


def opening(up: Sequence[float | None], lo: Sequence[float | None], i: int) -> bool:
    """上軌往上、下軌往下＝兩軌一起張開。"""
    if i < 1 or up[i] is None or up[i - 1] is None or lo[i] is None or lo[i - 1] is None:
        return False
    return up[i] > up[i - 1] and lo[i] < lo[i - 1]   # type: ignore[operator]


def squeeze_touch(high: Sequence[float], low: Sequence[float], close: Sequence[float], up: Sequence[float | None], lo: Sequence[float | None],
                  bw: Sequence[float | None], i: int, side: int) -> dict[str, Any] | None:
    """第 i 根是不是「擠壓後第一根碰上軌（side=1）／下軌（side=−1）」。
    是的話回 {"real": 兩軌有沒有一起張開, "out": 收盤有沒有站到軌道外, "band": 那條軌道的價位}，不是回 None。"""
    if i < MIN_BARS or i >= len(close) or up[i] is None or lo[i] is None or up[i - 1] is None:
        return None
    band = up[i] if side > 0 else lo[i]
    touched = high[i] >= band if side > 0 else low[i] <= band   # type: ignore[operator]
    if not touched:
        return None
    for k in range(i - FIRST_GAP, i):   # 前 5 根沒碰過
        b = up[k] if side > 0 else lo[k]
        if b is not None and (high[k] >= b if side > 0 else low[k] <= b):
            return None
    if not any(narrow_at(bw, k) for k in range(i - NEAR_BARS, i + 1)):
        return None
    out = close[i] > band if side > 0 else close[i] < band   # type: ignore[operator]
    return {"real": opening(up, lo, i), "out": bool(out), "band": float(band)}   # type: ignore[arg-type]


def open_touch(high: Sequence[float], low: Sequence[float], close: Sequence[float], up: Sequence[float | None], lo: Sequence[float | None],
               bw: Sequence[float | None], i: int) -> dict[str, Any] | None:
    """第 i 根是不是「開口突破↑」：之前沒有擠壓（前 5 根內帶寬都不是近 125 根最窄的 2 成），但前 5 根沒碰過上軌、這根第一次碰到，
    而且上軌往上、下軌往下一起張開。跟 squeeze_touch 不會同時成立（那個要有擠壓）。只有往上、只給日線用。
    是的話回 {"out": 收盤有沒有站上上軌, "band": 上軌價位}，不是回 None。"""
    if i < MIN_BARS or i >= len(close) or up[i] is None or lo[i] is None or up[i - 1] is None:
        return None
    band = up[i]
    if not high[i] >= band:   # type: ignore[operator]
        return None
    for k in range(i - FIRST_GAP, i):   # 前 5 根沒碰過上軌
        b = up[k]
        if b is not None and high[k] >= b:
            return None
    if any(narrow_at(bw, k) for k in range(i - NEAR_BARS, i + 1)):   # 有擠壓的歸 squeeze_touch
        return None
    if not opening(up, lo, i):
        return None
    return {"out": bool(close[i] > band), "band": float(band)}   # type: ignore[operator, arg-type]


def ema_diff(close: Sequence[float], fast: int = 12, slow: int = 26) -> list[float]:
    """MACD 的 DIF＝EMA12－EMA26（第一根用收盤當起點，跟網頁一樣）。"""
    out: list[float] = []
    kf, ks = 2 / (fast + 1), 2 / (slow + 1)
    ef = es = close[0] if close else 0.0
    for i, c in enumerate(close):
        if i:
            ef = c * kf + ef * (1 - kf)
            es = c * ks + es * (1 - ks)
        out.append(ef - es)
    return out


def regime(ma5: float | None, ma10: float | None, ma20: float | None, ma60: float | None, dif: float | None) -> str:
    """盤別：bull＝多頭趨勢盤、bear＝空頭趨勢盤、range＝震盪盤；均線不夠回空字串。"""
    if ma5 is None or ma10 is None or ma20 is None or ma60 is None or dif is None:
        return ""
    if ma5 > ma10 > ma20 > ma60 and dif > 0:
        return "bull"
    if ma5 < ma10 < ma20 < ma60 and dif < 0:
        return "bear"
    return "range"


REGIME_NAMES = {"bull": "多頭趨勢盤", "bear": "空頭趨勢盤", "range": "震盪盤", "": ""}
