"""四組天燈（2026-12-23 使用者：選股頁 /pick 先加「4 天燈」）。

規則（只看日K，還原價，跟 K 線圖同一份）：
  - 天燈：收盤站上「前 N 根」的最高價；地燈：收盤跌破「前 N 根」的最低價。N＝13／21／34／55 四組，各一盞。
    前面要有滿 N 根才算那一組；剛好等於不算。一根 K 棒不會同時有天燈跟地燈（前一根的最高一定 ≥ 最低）。
  - 那一根幾盞＝四組裡成立幾組（這裡用正數記天燈、負數記地燈，−4～+4）。
  - 首次 4 天燈＝今天 4 盞天燈，而且「上一次有亮燈的那一根」不是 4 盞天燈（中間隔幾根沒亮的不算斷）。地燈一樣反過來。
  - 四組各自在哪一邊：那一組最後一次亮的是天燈＝多方、地燈＝空方；翻過去第幾根（當根＝1）。四組都在多方＝網頁的「四樓梯多方」（2026-12-25）。
另外順手算 10 日均線在 60 日均線上面還是下面（2026-12-31：老師連三買「主力＋投信」那一類看的是這個，不看四樓梯），跟四樓梯一起放在最近幾天的 hist 裡。

全市場名單直接用翻轉直線那份 book（flip_live：每檔最近 365 根還原日K，收盤後官方日K進來重建、開盤前再建一次、盤中停在前一個交易日），
建 book 的時候順手算好放在每檔的 Entry.lamp —— 不另外讀日K、不寫資料庫、不問永豐。給網頁：/api/hub/lamp4（persistent_app.py）。
也可以問前一、兩個交易日的（date＝那一天；2026-12-23 使用者：選股頁切「前一天」時，首次、密集 4 天燈也要有）：建 book 時順手把倒數第二、三根
當成最後一根各整理一份（summarize 的 back），列出來的就是那天收盤後看到的名單。再往前的沒有留。
那天日K只到一部分（上市先到、上櫃晚到）：先到的照列、complete＝False；除權息事件還沒補的幾檔不列（_check_refs）。
這只是「價格創了幾種天數的新高／新低」的名單，不是買賣訊號。
"""

from __future__ import annotations

import logging
import sys
import threading
from collections import Counter
from dataclasses import replace
from typing import Any, Sequence

logger = logging.getLogger(__name__)

WINDOWS = (13, 21, 34, 55)
MAX_WINDOW = WINDOWS[-1]
BACK_DAYS = 2                      # 往回留幾個交易日的（收盤後天燈先到今天、法人籌碼還是昨天的，那時候網頁的「前一天」是兩個交易日前）
HIST_DAYS = 12                     # 四樓梯、兩條均線每一天在哪一邊往回留幾根（上榜次數排行 stair_streak.py 用：這週＋上週最多 10 天、再前一天的收盤當底、再多一根給核對參考價用）
HIST_MIN_VOL = 500                 # 量不到這麼多張的那天不會上榜（跟網頁的 SPK_VOL1 同一個數）：最近幾天都不可能上榜的股票不留，省記憶體
MA_SHORT, MA_LONG = 10, 60         # 老師連三買「主力＋投信」那一類看的兩條均線（還原收盤的簡單平均，含當天）：10 日在 60 日上面＝多方、下面＝空方
EPS = 1e-9                         # 還原價是乘出來的小數：差不到十億分之一當成一樣（不算突破）
FIELDS = ["code", "name", "close", "chg", "v20", "n", "prev", "run", "c5", "st", "vol"]
NOTE = ("天燈＝收盤站上前 13／21／34／55 根的最高價（各一盞），地燈＝收盤跌破前 13／21／34／55 根的最低價；n＝今天幾盞（正＝天燈、負＝地燈）、"
        "prev＝上一次有亮燈那根幾盞、run＝連續幾根 4 盞（今天不是 4 盞＝0）、c5＝最近 5 根各幾盞（舊到新）、"
        "st＝四組各自在多方（正）還是空方（負）、翻過去第幾根（當根＝1；0＝還沒亮過）、vol＝那天的成交量（張）。只是名單，不是買賣訊號。")

_cache: dict[str, Any] = {"key": None, "payload": None}
_past: dict[str, Any] = {"key": None, "days": {}}          # 前一、兩個交易日的名單：{日期: 回應}，book 換了就整個重來
_lock = threading.Lock()


def reach(bars: Sequence[dict[str, Any]]) -> list[int]:
    """每一根：收盤連續高過前面幾根的最高價（正）、或連續低過前面幾根的最低價（負），最多數到 55 根；都沒有＝0。"""
    return reach_of([float(b["high"]) for b in bars], [float(b["low"]) for b in bars], [float(b["close"]) for b in bars])


def reach_of(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]) -> list[int]:
    out: list[int] = []
    for i, close in enumerate(closes):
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


def stair_sums(bars: Sequence[dict[str, Any]]) -> list[int]:
    """每一根的四樓梯：四組各自最後一次亮的是天燈 +1、地燈 −1、還沒亮過 0，加起來（+4＝四樓梯多方、−4＝四樓梯空方）。族群指數用。"""
    lengths = reach(bars)
    out = [0] * len(lengths)
    for w in WINDOWS:
        side = 0
        for i, x in enumerate(lengths):
            side = 1 if x >= w else -1 if -x >= w else side
            out[i] += side
    return out


def _tail(cnt: Sequence[int]) -> dict[str, Any]:
    """每一根的盞數（舊到新）→ 最後一根的 {n, prev, run, c5}。"""
    today = cnt[-1]
    prev = next((x for x in reversed(cnt[:-1]) if x), 0)
    run = 0
    if abs(today) == len(WINDOWS):
        for x in reversed(cnt):
            if x != today:
                break
            run += 1
    c5 = list(cnt[-5:])
    return {"n": today, "prev": prev, "run": run, "c5": [0] * (5 - len(c5)) + c5}


def _past_day(cnt: Sequence[int], raw: Sequence[dict[str, Any]], back: int, st: list[int]) -> dict[str, Any]:
    """倒數第 back＋1 根當成最後一根時的整理：盞數那幾個＋四組在哪一邊（st）＋那天沒還原的收盤、再前一根的日期和收盤（算漲跌、核對參考價用）、那天的 20 日均量和成交量。"""
    end = len(cnt) - back
    before = raw[end - 2] if end > 1 else None
    return {"date": str(raw[end - 1]["ts"])[:10], "close": float(raw[end - 1]["close"]),
            "prev_date": str(before["ts"])[:10] if before else None, "raw_prev": float(before["close"]) if before else None,
            "v20": sum(b["volume"] for b in raw[end - 20:end]) / 20 if end >= 20 else None, "lamp": {**_tail(cnt[:end]), "st": st, "vol": raw[end - 1]["volume"]}}


def summarize(bars: Sequence[dict[str, Any]], raw: Sequence[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """bars＝一檔的還原日K（舊到新）。回最後一根的 {n, prev, run, c5, st, vol}；沒有K棒回 None。
    另外給 raw（沒還原的，跟 bars 一根對一根）時多兩個：back＝倒數第二、第三根各自當成最後一根的整理（_past_day）；
    hist＝最近 HIST_DAYS 根（舊到新）每根的 (日期, 四樓梯：多方 1／空方 −1／都不是 0, 量, 沒還原的收盤, 還原收盤, 10 日均線在 60 日均線上面 1／下面 −1／一樣或不滿 60 根 0)，那幾天都不可能上榜的是空的。
    lv、end＝下一根要比的四組高低價、最後一根的還原收盤（next_sides、盤中預估用）。
    ma＝最後一根的 10 日均線在 60 日均線哪一邊；ma_sums＝最近 9 根、59 根還原收盤的合計，加上下一根的價格就是新的 10 日、60 日（next_ma、盤中預估用），不滿 59 根＝None。"""
    if not bars:
        return None
    lengths = reach(bars)
    cnt = [_count(x) for x in lengths]
    size = len(bars)
    past = [k for k in range(1, BACK_DAYS + 1) if size > k]
    sts: dict[int, list[int]] = {k: [] for k in (0, *past)}     # 倒數第 k＋1 根當成最後一根時，四組各在哪一邊、翻過去第幾根
    first = max(size - HIST_DAYS, 0)
    sums = [0] * (size - first)                                 # 最近幾根：四組的邊加起來（±4＝四組都在同一邊）
    for w in WINDOWS:
        side, since = 0, -1
        for i, x in enumerate(lengths):
            s = 1 if x >= w else -1 if -x >= w else 0
            if s and s != side:
                side, since = s, i
            if size - 1 - i in sts:
                sts[size - 1 - i].append(side * (i + 1 - since) if side else 0)
            if i >= first:
                sums[i - first] += side
    paired = raw is not None and len(raw) == size
    back = [_past_day(cnt, raw, k, sts[k]) for k in past] if paired else []
    closes = [float(b["close"]) for b in bars[-(HIST_DAYS + MA_LONG - 1):]]
    mas = _ma_sides(closes, size - first)
    hist = _hist(bars, raw, first, sums, mas) if paired else ()
    return {**_tail(cnt), "st": sts[0], "vol": (raw or bars)[-1].get("volume"), "back": back, "hist": hist, "lv": _levels(bars), "end": float(bars[-1]["close"]),
            "ma": mas[-1], "ma_sums": (sum(closes[-(MA_SHORT - 1):]), sum(closes[-(MA_LONG - 1):])) if size >= MA_LONG - 1 else None}


def ma_side(short: float, long: float) -> int:
    """最近 10 根收盤的合計、最近 60 根的合計 → 10 日均線在 60 日均線上面＝1、下面＝−1、一樣＝0（兩邊都不算）。"""
    gap = short * MA_LONG / MA_SHORT - long
    return 0 if abs(gap) <= EPS * long else 1 if gap > 0 else -1


def _ma_sides(closes: Sequence[float], count: int) -> list[int]:
    """最後 count 根各自的 10 日均線在 60 日均線哪一邊（舊到新）；到那一根還不滿 60 根＝0。"""
    return [ma_side(sum(closes[end - MA_SHORT:end]), sum(closes[end - MA_LONG:end])) if end >= MA_LONG else 0
            for end in range(len(closes) - count + 1, len(closes) + 1)]


def next_ma(lamp: dict[str, Any], close: float) -> int:
    """下一根收在 close（還原價）時，10 日均線在 60 日均線哪一邊；連下一根也不滿 60 根＝0。"""
    sums = lamp["ma_sums"]
    return ma_side(sums[0] + close, sums[1] + close) if sums else 0


def ma_level(lamp: dict[str, Any]) -> float | None:
    """下一根收在哪個價（還原價）兩條均線剛好一樣：高過它＝10 日在上面、低於它＝在下面。
    (近 9 根合計＋p)／10＝(近 59 根合計＋p)／60 → p＝(近 59 根合計 − 6×近 9 根合計)／5。可能是負的（怎麼跌都還在上面）；不滿 60 根＝None。"""
    sums, times = lamp["ma_sums"], MA_LONG / MA_SHORT
    return (sums[1] - times * sums[0]) / (times - 1) if sums else None


def _levels(bars: Sequence[dict[str, Any]]) -> tuple[tuple[float, float] | None, ...]:
    """下一根要跟誰比：四組各自最近 N 根的 (最高價, 最低價)（還原價）；不滿 N 根＝None。盤中預估（stair_live.py）用。"""
    highs, lows = [float(b["high"]) for b in bars[-MAX_WINDOW:]], [float(b["low"]) for b in bars[-MAX_WINDOW:]]
    return tuple((max(highs[-w:]), min(lows[-w:])) if len(highs) >= w else None for w in WINDOWS)


def next_sides(lamp: dict[str, Any], close: float) -> list[int]:
    """下一根收在 close（還原價）時四組各在哪一邊（天燈 1、地燈 −1、都還沒亮過 0）：站上前 N 根最高＝1、跌破最低＝−1、都沒有＝維持原來那一邊。跟 reach_of 同一個比法。"""
    out = []
    for level, st in zip(lamp["lv"], lamp["st"]):
        lit = 0 if level is None else 1 if level[0] < close / (1 + EPS) else -1 if level[1] > close / (1 - EPS) else 0
        out.append(lit or (st > 0) - (st < 0))
    return out


def _hist(bars: Sequence[dict[str, Any]], raw: Sequence[dict[str, Any]], first: int, sums: Sequence[int], mas: Sequence[int]) -> tuple[tuple[str, int, Any, float, float, int], ...]:
    """最近幾根各自的 (日期, 四樓梯在哪一邊, 量, 收盤, 還原收盤, 10 日均線在 60 日均線哪一邊)；
    沒有一根是「量夠，而且四組同一邊、或兩條均線分得出上下」＝空的（這檔那幾天不會上榜：主力＋投信那一類不看四樓梯，只看均線）。"""
    full = len(WINDOWS)
    rows = tuple((sys.intern(str(raw[first + k]["ts"])[:10]), 1 if n == full else -1 if n == -full else 0, raw[first + k]["volume"],
                  float(raw[first + k]["close"]), float(bars[first + k]["close"]), mas[k]) for k, n in enumerate(sums))
    return rows if any((r[1] or r[5]) and r[2] >= HIST_MIN_VOL for r in rows) else ()


def is_first(s: dict[str, Any] | None) -> bool:
    """首次 4 天燈／首次 4 地燈：今天 4 盞，而且上一次有亮燈那根不是同一邊的 4 盞。"""
    return bool(s) and abs(s["n"]) == len(WINDOWS) and s["prev"] != s["n"]


def _is_stock(code: str) -> bool:
    """只列一般股票：四碼數字、不是 00 開頭（ETF、特別股、權證不列）。"""
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


def _row(code: str, e: Any, base: float | None = None) -> list[Any]:
    """base＝交易所那天的開盤基準價（除權息那天才有，base_of）；沒給就用事件因子算。"""
    chg = None
    if e.raw_prev:
        ref = base or e.raw_prev * e.factor_between(e.prev_date, e.last_date)      # 除權息日：參考價＝前一天收盤 × 那天的事件因子
        if ref > 0:
            chg = round((e.raw_last / ref - 1) * 100, 2)
    s = e.lamp
    return [code, e.name or "", e.raw_last, chg, e.v20, s["n"], s["prev"], s["run"], s["c5"], s["st"], s.get("vol")]


def _on(e: Any, day: str) -> Any | None:
    """這檔在 day 那天收盤後的樣子（Entry）：最後一根就是那天＝原樣；那天在往回留的那幾天裡＝換成那天的；那天沒成交、太舊＝None。"""
    if e.last_date == day:
        return e
    b = next((x for x in (e.lamp or {}).get("back") or [] if x["date"] == day), None)
    if b is None:
        return None
    return replace(e, last_date=day, prev_date=b["prev_date"], raw_last=b["close"], raw_prev=b["raw_prev"], v20=b["v20"], lamp=b["lamp"])


def _market_days(book: dict[str, Any]) -> list[str]:
    """最近幾個交易日（新到舊，第一個＝asOf）：看最後一根是 asOf 的股票，倒數第二、三根多半是哪一天（少數那幾天剛好沒成交的不影響）。"""
    days = [book["asOf"]]
    backs = [e.lamp["back"] for e in book["entries"].values() if e.lamp and e.last_date == days[0]]
    for k in range(BACK_DAYS):
        seen = Counter(b[k]["date"] for b in backs if len(b) > k)
        if not seen:
            break
        days.append(seen.most_common(1)[0][0])
    return days


_bases: dict[Any, dict[str, Any]] = {}


def exchange_bases(book: dict[str, Any], day: str) -> dict[str, list[tuple[str, float, float, float | None]]]:
    """day 以前最近幾天的除權息事件（dividend_adjust.recent_events）；讀不到就當沒有：名單照出、對不上的照舊不列。
    同一個 book 只讀一次（band_board 盤中每 5 秒算一次，不要每次都讀資料庫）；事件有新的、有改過，book 的 key 十分鐘內會換。讀不到的不記。"""
    import database
    import dividend_adjust

    key = (str(database.DATABASE_PATH), book.get("key"), day)
    hit = _bases.get(key)
    if hit is not None:
        return hit
    try:
        out = dividend_adjust.recent_events(day)
        if len(_bases) > 8:
            _bases.clear()
        _bases[key] = out
        return out
    except Exception:  # noqa: BLE001
        logger.warning("四組天燈：%s 的除權息事件讀不到", day, exc_info=True)
        return {}


def base_of(events: Sequence[tuple[str, float, float, float | None]], close: float | None, after: str | None, day: str, factor: float) -> tuple[float | None, bool]:
    """回 (交易所那天的開盤基準價, 手上的還原因子是不是剛好就是那個事件)。
    after＝手上前一根日K的日期、close＝它的收盤、factor＝book 在那段日子的還原因子。基準價只在「那段日子剛好一個事件、事件記的前一天收盤跟手上的一樣」時才有；
    同一段日子還有減資、分割（因子不只那個事件）的不給，照因子算。
    現金增資除權那天基準價沒有扣掉增資那部分，跟「前一根收盤 × 因子」不一樣，但事件有、還原價是對的（2026-12-24：這種股票那天收盤後從名單消失）。"""
    hits = [x for x in events if (after is None or x[0] > after) and x[0] <= day]
    if len(hits) != 1 or close is None or abs(hits[0][1] - close) > 1e-6 or not hits[0][3]:
        return None, False
    same = abs(factor / hits[0][2] - 1) < 1e-6
    if not same and abs(factor - 1) > 1e-6:                # 因子＝1：事件比 book 晚進來，還沒還原，但漲跌還是照交易所的
        return None, False
    return hits[0][3], same


def _check_refs(flip_live: Any, day: str, entries: dict[str, Any], events: dict[str, Any]) -> tuple[set[str], dict[str, float]]:
    """回 (不列的, {代號: 交易所那天的開盤基準價}：除權息那天算漲跌用)。
    不列的＝那天除權息（或減資）事件還沒補進來的幾檔：盤中報價的參考價跟「前一根收盤 × 事件因子」對不上，到現在的 book 還是對不上。
    這種的還原價是錯的，除息缺口會被當成跌破、亮出假的地燈 → 不列。事件補進來以後 book 會換，自己就回來。
    book 裡有那個事件、參考價就是交易所的基準價的（現金增資除權），還原價是對的 → 照列；翻轉直線收盤確認（flip_live.confirm）還是不算它。
    只在 book 換了、重排名單的時候讀一次那天存的那一筆，平常回應不碰資料庫。entries＝那天要列的每一檔（問前一天的時候已經換成那天的樣子）。"""
    bases, known = {}, set()
    for code, e in entries.items():
        if code in events:
            base, same = base_of(events[code], e.raw_prev, e.prev_date, day, e.factor_between(e.prev_date, day))
            if base:
                bases[code] = base
                if same:
                    known.add(code)
    try:
        mismatch = flip_live._load_payload(day).get("refMismatch") or {}
        skip = {code for code, e in entries.items() if code in mismatch and flip_live._mismatch_still(mismatch[code], e, day)}
        for code in skip & known:
            m = mismatch[code]
            if isinstance(m, dict) and m.get("ref") and flip_live.ref_ok(float(m["ref"]), bases[code], 1.0):
                skip = skip - {code}
        return skip, bases
    except Exception:  # noqa: BLE001 - 讀不到就當沒有：名單照出
        logger.warning("四組天燈：%s 的參考價核對讀不到，名單照出", day, exc_info=True)
        return set(), bases


def payload(book: dict[str, Any] | None = None, date: str | None = None) -> dict[str, Any]:
    """GET /api/hub/lamp4 的回應：book 那天（asOf）有成交的每一檔股票一列。book 沒變就用上一次排好的。
    date＝要哪一天的（前一、兩個交易日）：回那天收盤後的名單（四組在哪一邊也是那天的）；不是那幾天＝status none（不拿別天的充數）。"""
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
    as_of = date or book["asOf"]
    past = as_of != book["asOf"]
    with _lock:
        if _past["key"] != key:
            _past.update({"key": key, "days": {}})
        if past and as_of in _past["days"]:
            return _past["days"][as_of]
        if not past and _cache["key"] == key and _cache["payload"] is not None:
            return _cache["payload"]
    if past and as_of not in _market_days(book):
        return {"status": "none", "date": as_of, "count": 0, "rows": [], **base}
    stocks = [(code, e) for code, e in sorted(book["entries"].items()) if _is_stock(code) and e.lamp]
    today = [(code, d) for code, d in ((code, _on(e, as_of)) for code, e in stocks) if d is not None]
    skip, bases = _check_refs(flip_live, as_of, dict(today), exchange_bases(book, as_of))
    rows = [_row(code, e, bases.get(code)) for code, e in today if code not in skip]
    # 那天的日K還沒到齊（上市先到、上櫃晚一點）：先到的照列，complete＝False 讓網頁標「還沒到齊」；全到了（翻轉直線那邊補進來）book 會換、這裡跟著重排。
    # 分母＝book 裡的股票（最近 10 個交易日有成交的才在 book 裡：下市、長期停牌的本來就不在），到九成就算齊（跟翻轉直線收盤確認同一個門檻）
    complete = bool(today) and len(today) >= len(stocks) * flip_live.COMPLETE_RATIO
    out = {"status": "ok", "date": as_of, "count": len(rows), "total": len(stocks), "complete": complete, "unchecked": len(skip),
           "rows": rows, "builtAt": book.get("builtAt"), "final": bool(book.get("final")), **base}
    with _lock:
        if not past:
            _cache["key"], _cache["payload"] = key, out
        elif _past["key"] == key:
            _past["days"][as_of] = out
    return out
