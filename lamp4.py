"""四組天燈（2026-12-23 使用者：選股頁 /pick 先加「4 天燈」）。

規則（只看日K，還原價，跟 K 線圖同一份）：
  - 天燈：收盤站上「前 N 根」的最高價；地燈：收盤跌破「前 N 根」的最低價。N＝13／21／34／55 四組，各一盞。
    前面要有滿 N 根才算那一組；剛好等於不算。一根 K 棒不會同時有天燈跟地燈（前一根的最高一定 ≥ 最低）。
  - 那一根幾盞＝四組裡成立幾組（這裡用正數記天燈、負數記地燈，−4～+4）。
  - 首次 4 天燈＝今天 4 盞天燈，而且「上一次有亮燈的那一根」不是 4 盞天燈（中間隔幾根沒亮的不算斷）。地燈一樣反過來。
  - 四組各自在哪一邊：那一組最後一次亮的是天燈＝多方、地燈＝空方；翻過去第幾根（當根＝1）。

全市場名單直接用翻轉直線那份 book（flip_live：每檔最近 365 根還原日K，收盤後官方日K進來重建、開盤前再建一次、盤中停在前一個交易日），
建 book 的時候順手算好放在每檔的 Entry.lamp —— 不另外讀日K、不寫資料庫、不問永豐。給網頁：/api/hub/lamp4（persistent_app.py）。
那天日K只到一部分（上市先到、上櫃晚到）：先到的照列、complete＝False；除權息事件還沒補的幾檔不列（_unchecked）。
這只是「價格創了幾種天數的新高／新低」的名單，不是買賣訊號。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Sequence

logger = logging.getLogger(__name__)

WINDOWS = (13, 21, 34, 55)
MAX_WINDOW = WINDOWS[-1]
EPS = 1e-9                         # 還原價是乘出來的小數：差不到十億分之一當成一樣（不算突破）
FIELDS = ["code", "name", "close", "chg", "v20", "n", "prev", "run", "c5", "st"]
NOTE = ("天燈＝收盤站上前 13／21／34／55 根的最高價（各一盞），地燈＝收盤跌破前 13／21／34／55 根的最低價；n＝今天幾盞（正＝天燈、負＝地燈）、"
        "prev＝上一次有亮燈那根幾盞、run＝連續幾根 4 盞（今天不是 4 盞＝0）、c5＝最近 5 根各幾盞（舊到新）、"
        "st＝四組各自在多方（正）還是空方（負）、翻過去第幾根（當根＝1；0＝還沒亮過）。只是名單，不是買賣訊號。")

_cache: dict[str, Any] = {"key": None, "payload": None}
_lock = threading.Lock()


def reach(bars: Sequence[dict[str, Any]]) -> list[int]:
    """每一根：收盤連續高過前面幾根的最高價（正）、或連續低過前面幾根的最低價（負），最多數到 55 根；都沒有＝0。"""
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    out: list[int] = []
    for i, b in enumerate(bars):
        close = float(b["close"])
        stop = max(i - MAX_WINDOW, 0)
        top, j = close / (1 + EPS), i - 1
        while j >= stop and highs[j] < top:
            j -= 1
        up = i - 1 - j
        if up:
            out.append(up)
            continue
        bottom, j = close / (1 - EPS), i - 1
        while j >= stop and lows[j] > bottom:
            j -= 1
        out.append(-(i - 1 - j))
    return out


def _count(length: int) -> int:
    n = sum(1 for w in WINDOWS if abs(length) >= w)
    return n if length > 0 else -n


def counts(bars: Sequence[dict[str, Any]]) -> list[int]:
    """每一根亮幾盞（＋天燈、−地燈）。"""
    return [_count(x) for x in reach(bars)]


def summarize(bars: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """bars＝一檔的還原日K（舊到新）。回最後一根的 {n, prev, run, c5, st}；沒有K棒回 None。"""
    if not bars:
        return None
    lengths = reach(bars)
    cnt = [_count(x) for x in lengths]
    today = cnt[-1]
    prev = next((x for x in reversed(cnt[:-1]) if x), 0)
    run = 0
    if abs(today) == len(WINDOWS):
        for x in reversed(cnt):
            if x != today:
                break
            run += 1
    c5 = cnt[-5:]
    c5 = [0] * (5 - len(c5)) + c5
    size = len(bars)
    st: list[int] = []
    for w in WINDOWS:
        side, since = 0, -1
        for i, x in enumerate(lengths):
            s = 1 if x >= w else -1 if -x >= w else 0
            if s and s != side:
                side, since = s, i
        st.append(side * (size - since) if side else 0)
    return {"n": today, "prev": prev, "run": run, "c5": c5, "st": st}


def is_first(s: dict[str, Any] | None) -> bool:
    """首次 4 天燈／首次 4 地燈：今天 4 盞，而且上一次有亮燈那根不是同一邊的 4 盞。"""
    return bool(s) and abs(s["n"]) == len(WINDOWS) and s["prev"] != s["n"]


def _is_stock(code: str) -> bool:
    """只列一般股票：四碼數字、不是 00 開頭（ETF、特別股、權證不列）。"""
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


def _row(code: str, e: Any) -> list[Any]:
    chg = None
    if e.raw_prev:
        ref = e.raw_prev * e.factor_between(e.prev_date, e.last_date)      # 除權息日：參考價＝前一天收盤 × 那天的事件因子
        if ref > 0:
            chg = round((e.raw_last / ref - 1) * 100, 2)
    s = e.lamp
    return [code, e.name or "", e.raw_last, chg, e.v20, s["n"], s["prev"], s["run"], s["c5"], s["st"]]


def _unchecked(flip_live: Any, book: dict[str, Any], codes: list[str]) -> set[str]:
    """那天除權息（或減資）事件還沒補進來的幾檔：盤中報價的參考價跟「前一根收盤 × 事件因子」對不上，到現在的 book 還是對不上。
    這種的還原價是錯的，除息缺口會被當成跌破、亮出假的地燈 → 不列。跟翻轉直線收盤確認不算的是同一批（flip_live.confirm 的 unchecked）；
    事件補進來以後 book 會換，自己就回來。只在 book 換了、重排名單的時候讀一次那天存的那一筆，平常回應不碰資料庫。"""
    try:
        mismatch = flip_live._load_payload(book["asOf"]).get("refMismatch") or {}
        if not mismatch:
            return set()
        entries = book["entries"]
        return {code for code in codes if code in mismatch and flip_live._mismatch_still(mismatch[code], entries[code], book["asOf"])}
    except Exception:  # noqa: BLE001 - 讀不到就當沒有：名單照出
        logger.warning("四組天燈：%s 的參考價核對讀不到，名單照出", book.get("asOf"), exc_info=True)
        return set()


def payload(book: dict[str, Any] | None = None) -> dict[str, Any]:
    """GET /api/hub/lamp4 的回應：book 那天（asOf）有成交的每一檔股票一列。book 沒變就用上一次排好的。"""
    import flip_live

    base = {"windows": list(WINDOWS), "fields": FIELDS, "note": NOTE}
    if not flip_live.enabled():
        return {"status": "off", "date": None, "count": 0, "rows": [], **base}
    if book is None:
        with flip_live._lock:
            book = flip_live._book
    if book is None:                                        # 剛開機、還在建（幾十秒）：網頁等一下再問
        return {"status": "warming", "date": None, "count": 0, "rows": [], **base}
    key = (book.get("key"), book.get("builtAt"))
    with _lock:
        if _cache["key"] == key and _cache["payload"] is not None:
            return _cache["payload"]
    as_of = book["asOf"]
    stocks = [(code, e) for code, e in sorted(book["entries"].items()) if _is_stock(code) and e.lamp]
    today = [(code, e) for code, e in stocks if e.last_date == as_of]
    skip = _unchecked(flip_live, book, [code for code, _e in today])
    rows = [_row(code, e) for code, e in today if code not in skip]
    # 那天的日K還沒到齊（上市先到、上櫃晚一點）：先到的照列，complete＝False 讓網頁標「還沒到齊」；全到了（翻轉直線那邊補進來）book 會換、這裡跟著重排。
    # 分母＝book 裡的股票（最近 10 個交易日有成交的才在 book 裡：下市、長期停牌的本來就不在），到九成就算齊（跟翻轉直線收盤確認同一個門檻）
    complete = bool(today) and len(today) >= len(stocks) * flip_live.COMPLETE_RATIO
    out = {"status": "ok", "date": as_of, "count": len(rows), "total": len(stocks), "complete": complete, "unchecked": len(skip),
           "rows": rows, "builtAt": book.get("builtAt"), "final": bool(book.get("final")), **base}
    with _lock:
        _cache["key"], _cache["payload"] = key, out
    return out
