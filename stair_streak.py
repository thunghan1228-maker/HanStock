"""老師連三買／連三賣：最近兩週每天有哪些股票上榜（2026-12-27 使用者：選股頁的「老師連三買」加「上榜次數」排行）。

老師現在用的條件（欄位 x，2026-12-31 使用者：「再找出規律，那個主力的條件…再對一下」）。網頁「老師連三買／老師連三賣」那一條就是讀這個欄位。
D＝名單那一天、P＝D 的前一個交易日；下面寫的是多方，空方全部反過來：
  - 量：D 那天 500 張以上；
  - 主力（分點主力）：到 P 為止連買 3 天以上，而且 D 當天也還在買；
  - 外資那一腳：外資到 P 為止連買 3 天以上、D 當天也買超、四樓梯（13／21／34／55）全在多方；
  - 投信那一腳：投信到 P 為止連買 3 天以上、D 當天也買超、10 日均線在 60 日均線上面（還原收盤，算到 D；不看四樓梯；一樣高、不滿 60 根＝不算）；
  - 主力過了，外資、投信至少一腳也過＝上榜。x＝1 主力＋外資、2 主力＋投信、3 三方都有，正＝多方、負＝空方、0＝沒上榜。
D 當天的籌碼晚上才公布（外資・投信傍晚、主力分點更晚）。還沒有的那一項先不看：先列出來，公布以後今天轉賣的自動拿掉。days 的 hold 說那一天看過了沒：
ok＝外資、投信（上市和上櫃）跟主力都有了，名單已經篩過；part＝只有一部分；none＝都還沒有。法人只有一個市場的時候，另一個市場的股票先當成還沒公布。
當天買賣超四捨五入成 0 張的＝沒有買。

下面三類（欄位 m、t、k）是以前比較寬的算法，內容照舊，網頁的「外資」「主力」兩類還在用：
第一類（欄位 m）：
  - 四樓梯：13／21／34／55 四組，每一組最近一次亮的都是天燈（多方）／地燈（空方），算到那天收盤；
  - 那天的量 500 張以上；
  - 外資到「前一個交易日」為止連買（空方：連賣）3 天以上。
第二類（欄位 t，2026-12-27 使用者：「主力加投信用我們自己的，也把它加進來」）＝四樓梯、量都一樣，外資那一項換成
「主力、投信都到前一個交易日為止連買（空方：連賣）3 天以上」。主力＝分點主力（買超前 15 大分點合計 − 賣超前 15 大分點合計），
用 tw-groups 每晚整理好的 broker-main/hist.json（跟網頁的分點主力同一份）；讀不到就只列外資那一類，days 裡的 main 會寫 none。
第三類（欄位 k，同一天使用者：「再加主力加外資、只有主力」）＝四樓梯、量都一樣，外資那一項換成「主力到前一個交易日為止連買（連賣）3 天以上」，
外資、投信有沒有買都算（跟外資那一類不看主力、投信一樣）。「主力＋外資」＝同一天 m、k 都有，網頁自己合。
四樓梯、均線跟量用翻轉直線那份記憶體裡的還原日K（lamp4.summarize 的 hist，最近 12 根），外資、投信用法人日資料表。只讀、不問永豐、不寫資料庫。

漲跌網頁自己算：給的是每天的還原收盤（分割、減資、除權息都還原過），「上榜後」＝第一次上榜那天的收盤 → 最新收盤。
這只是「這兩週哪幾天符合條件」的次數表，不是買賣訊號。給網頁：GET /api/hub/stair-streak（persistent_app.py）。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from dataclasses import replace
from typing import Any

import lamp4

logger = logging.getLogger(__name__)

LIST_DAYS = 10                     # 這週＋上週：最多 10 個交易日
MIN_STREAK = 3                     # 主力、外資、投信連買（連賣）幾天以上
FOREIGN, TRUST = 1, 2              # 欄位 x 的兩腳：主力＋外資＝1、主力＋投信＝2，兩腳都有＝3
CACHE_SECONDS = 10 * 60            # 日K沒變也十分鐘重算一次（法人那邊晚到、更正）
MAIN_FILE = "broker-main/hist.json"  # 每檔每天的分點主力（張）：{date, days: [日期…], rows: {代號: [跟 days 對齊；那天沒有＝null]}}
MAIN_WAIT = 5                      # 抓主力那份最多等幾秒：卡住就先出外資那一類（網頁 20 秒就不等了），抓的那條繼續跑、下次用
MAIN_RETRY = 2 * 60                # 主力那份讀不到時隔多久再試
FIELDS = ["code", "name", "m", "a", "close", "last", "t", "k", "x"]
NOTE = ("m＝每一天有沒有上榜（1＝四樓梯多方＋外資到前一個交易日連買 3 天以上＋當天 500 張以上，−1＝反過來的空方，0＝沒有），跟 days 一天對一天；"
        "t＝另一類，外資那一項換成主力（分點）、投信都到前一個交易日連買 3 天以上（days 的 main＝none 的那天沒有主力資料、排不出來）；"
        "k＝只看主力（分點）到前一個交易日連買 3 天以上，外資、投信不管；"
        "x＝老師現在用的條件：主力到前一個交易日連買 3 天以上、當天也還在買、當天 500 張以上，再加外資（連買 3 天以上、當天也買超、四樓梯多方）＝1，或投信（連買 3 天以上、當天也買超、10 日均線在 60 日均線上面）＝2，兩個都有＝3，空方反過來是負的，0＝沒上榜；"
        "days 的 hold＝當天的籌碼有沒有了：ok 都有了、當天轉賣的已經拿掉，part 只有一部分，none 還沒公布（還沒有的那一項先不看）；"
        "a＝每一天的還原收盤（那天沒成交＝null；除權息事件還沒補的那檔整列 null）、close＝最新收盤（沒還原）、last＝那是哪一天。只是次數表，不是買賣訊號。")

_cache: dict[str, Any] = {"key": None, "at": 0.0, "payload": None, "ttl": CACHE_SECONDS}
_main: dict[str, Any] = {"at": None, "ok": False, "days": [], "rows": {}}
_lock = threading.Lock()
_job: threading.Thread | None = None


def _lots(shares: int) -> int:
    return int(round(shares / 1000))


def market_days(hists: dict[str, tuple], as_of: str, limit: int) -> list[str]:
    """最近 limit 個交易日（舊到新，最後一個＝as_of）：看最後一根是 as_of 的股票，過半數有K棒的那些日子（少數幾檔停牌、日K錯放的不影響）。"""
    full = [h for h in hists.values() if h[-1][0] == as_of]
    seen = Counter(r[0] for h in full for r in h)
    return sorted(d for d, n in seen.items() if n * 2 >= len(full))[-limit:]


def main_history() -> dict[str, Any]:
    """分點主力每天的張數（tw-groups data 分支那一份）：十分鐘問一次，讀不到就沿用上一份、過兩分鐘再試。"""
    from chips_daily import _default_fetcher, _mirror_url

    now = time.monotonic()
    if _main["at"] is not None and now - _main["at"] < (CACHE_SECONDS if _main["ok"] else MAIN_RETRY):
        return _main
    try:
        got = _default_fetcher(_mirror_url(MAIN_FILE, volatile=True), timeout=8)
        days, rows = [str(d) for d in got["days"]], got["rows"]
        if got.get("status") != "ok" or not days or days != sorted(set(days)) or not isinstance(rows, dict) or not rows:
            raise ValueError("格式不對")
        _main.update({"ok": True, "days": days, "rows": {str(c): v for c, v in rows.items() if isinstance(v, list) and len(v) == len(days)}})
    except Exception as error:  # noqa: BLE001  # 這一份是附加的：讀不到，外資那一類照樣出
        _main["ok"] = False
        logger.warning("上榜次數：分點主力讀不到（%s）", f"{type(error).__name__}: {error}"[:160])
    _main["at"] = now
    return _main


def _main_now() -> dict[str, Any]:
    """主力那一份現在能用的：抓檔放到另一條執行緒，最多等 MAIN_WAIT 秒；還沒回來＝先用手上那份（沒有就是空的），ok＝False（早一點重算）。
    回傳的是複本：抓的那條晚到時換掉 _main，不會讓算到一半的那份日期和張數對不上。"""
    global _job
    if _job is None or not _job.is_alive():
        _job = threading.Thread(target=main_history, name="stair-streak-main", daemon=True)
        _job.start()
    _job.join(MAIN_WAIT)
    return {**_main, "ok": _main["ok"] and not _job.is_alive()}


def _main_sign(main: dict[str, Any], before: str) -> dict[str, int] | None:
    """分點主力到 before 那天為止連買（1）／連賣（−1）夠天數的；那份還沒有 before 那天＝None。"""
    days = main["days"]
    end = days.index(before) + 1 if before in days else 0
    if end < MIN_STREAK:
        return None
    out: dict[str, int] = {}
    for code, values in main["rows"].items():
        last = values[end - MIN_STREAK:end]
        if all(isinstance(v, (int, float)) and v > 0 for v in last):
            out[code] = 1
        elif all(isinstance(v, (int, float)) and v < 0 for v in last):
            out[code] = -1
    return out


def _legs(held: dict[str, int], sign: dict[str, int], trust: dict[str, int]) -> dict[str, int]:
    """主力連買（連賣）夠，外資或投信同一邊也夠的 → {代號: ±1 主力＋外資／±2 主力＋投信／±3 三方}；只看到前一個交易日，價格條件還沒看。"""
    out = {}
    for code, side in held.items():
        legs = (FOREIGN if sign.get(code) == side else 0) | (TRUST if trust.get(code) == side else 0)
        if legs:
            out[code] = side * legs
    return out


def _still(legs: dict[str, int], main: dict[str, Any], day: str, today: dict[str, tuple[int, int]], boards: set[str], board_of: dict[str, str]) -> dict[str, int]:
    """legs 裡 day 當天也還在買（空方：還在賣）的。當天的還沒公布的那一項先不看；公布了、今天沒買（0 張也算）的那一腳拿掉，主力沒買的整檔拿掉。
    today＝day 那天的 {代號: (外資, 投信)}（股）、boards＝day 那天已經有的市場、board_of＝每檔是哪個市場：那個市場有了、可是沒有它那一列＝沒有買賣。
    主力看那份有沒有 day 這一天：有這一天、可是這一檔是空的（沒收到）＝不算在買，跟數連買天數同一種規矩；下一班補進來就會回來。"""
    at = main["days"].index(day) if day in main["days"] else None
    out = {}
    for code, value in legs.items():
        side, left = (1 if value > 0 else -1), abs(value)
        if at is not None:
            net = main["rows"][code][at]
            if not isinstance(net, (int, float)) or net * side <= 0:
                continue
        nets = today.get(code) or ((0, 0) if board_of.get(code) in boards else None)
        if nets is not None:
            left &= sum(leg for leg, net in zip((FOREIGN, TRUST), nets) if _lots(net) * side > 0)
        if left:
            out[code] = side * left
    return out


def mark_x(legs: int, stairs: int, ma: int) -> int:
    """欄位 x：籌碼過了的那幾腳（±1／±2／±3），再看價格：外資那一腳要四樓梯同一邊、投信那一腳要 10 日均線在 60 日均線同一邊。都不過＝0。"""
    side = 1 if legs > 0 else -1
    return side * (abs(legs) & ((FOREIGN if stairs == side else 0) | (TRUST if ma == side else 0)))


def chip_streaks(days: list[str], main: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """每一天 → {"prev": 用哪一天的法人, "state": ok／part（只有一個市場的）／none（前一個交易日的還沒有）, "sign": {代號: 1 外資連買夠／−1 連賣夠},
    "main": ok／none（主力那天的還沒有）, "both": {代號: 1 主力、投信都連買夠／−1 都連賣夠}, "held": {代號: 1 主力連買夠／−1 連賣夠},
    "legs": 欄位 x 的籌碼、只看到前一個交易日（_legs）, "kept": 再拿掉當天沒有繼續買的（_still）, "hold": 當天的籌碼 ok 都有了／part 有一部分／none 都還沒有}。
    days＝交易日（舊到新），第一天只當「前一個交易日」用，不在回傳裡。連幾天＝有法人資料的日子往回數，跟 chips_daily._streak 一樣。
    外資、投信都不到半張（四捨五入成 0 張）的那天：族群股以外的在買賣超排行裡沒有那一列，網頁當成 0 天 → 這裡一樣不算。"""
    from chips_daily import _schema, stored_dates
    from database import get_connection
    from packed_rows import fetch_rows
    from stock_groups import TICK_ADD_CODES, industry_group_codes

    stored = sorted(stored_dates(len(days) + MIN_STREAK + 30))
    need = [d for d in stored if d < days[-1]][-(len(days) + MIN_STREAK):]
    load = need + [d for d in days[-1:] if d in stored]         # 最後一天自己的只拿來看「當天也還在買」，不算進連幾天
    by_day: dict[str, dict[str, tuple[int, int]]] = {d: {} for d in load}
    markets: dict[str, set[str]] = {d: set() for d in load}
    board_of: dict[str, dict[str, str]] = {d: {} for d in load}
    if load:
        with get_connection() as connection:
            _schema(connection)
            rows = fetch_rows(connection, f"SELECT trade_date, stock_code, market, foreign_net, trust_net FROM institutional_daily WHERE trade_date IN ({','.join('?' for _ in load)})",
                              tuple(load), by="trade_date")
        for r in rows:
            code, day = str(r["stock_code"]).strip().upper(), str(r["trade_date"])
            markets[day].add(str(r["market"]))
            if lamp4._is_stock(code):
                by_day[day][code] = (int(r["foreign_net"]), int(r["trust_net"]))
                board_of[day][code] = str(r["market"])
    known = industry_group_codes() | TICK_ADD_CODES
    out: dict[str, dict[str, Any]] = {}
    for before, day in zip(days, days[1:]):
        window = [d for d in need if d <= before][-MIN_STREAK:]
        boards, has_main = markets.get(day, set()), day in main["days"]
        hold = "ok" if len(boards) > 1 and has_main else "part" if boards or has_main else "none"
        if before not in by_day or len(window) < MIN_STREAK:
            out[day] = {"prev": None, "state": "none", "sign": {}, "main": "none", "both": {}, "held": {}, "legs": {}, "kept": {}, "hold": hold}
            continue
        sign: dict[str, int] = {}
        trusts: dict[str, int] = {}
        both: dict[str, int] = {}
        held = _main_sign(main, before)
        for code, (foreign, trust) in by_day[before].items():
            if code not in known and not _lots(foreign) and not _lots(trust):
                continue
            for i, net in enumerate((foreign, trust)):
                s = 1 if net > 0 else -1
                if not net or not all(s * by_day[d].get(code, (0, 0))[i] > 0 for d in window):
                    continue
                if i == 0:
                    sign[code] = s
                    continue
                trusts[code] = s
                if held is not None and held.get(code) == s:
                    both[code] = s
        legs = _legs(held or {}, sign, trusts)
        out[day] = {"prev": before, "state": "ok" if len(markets[before]) > 1 else "part", "sign": sign, "main": "none" if held is None else "ok", "both": both, "held": held or {},
                    "legs": legs, "kept": _still(legs, main, day, by_day.get(day, {}), boards, board_of[before]), "hold": hold}
    return out


def _entries_on(book: dict[str, Any], hists: dict[str, tuple], codes: set[str], day: str) -> dict[str, Any]:
    """這幾檔在 day 那天收盤後的樣子（給 lamp4._check_refs 核對參考價用）；那天沒成交的不在裡面。"""
    out = {}
    for code in codes:
        h = hists[code]
        i = next((k for k, r in enumerate(h) if r[0] == day), None)
        if i is None:
            continue
        before = h[i - 1] if i else None
        out[code] = replace(book["entries"][code], last_date=day, raw_last=h[i][3], prev_date=before[0] if before else None, raw_prev=before[3] if before else None)
    return out


def _events(day: str) -> dict[str, Any]:
    import dividend_adjust

    try:
        return dividend_adjust.recent_events(day, days=45)     # 12 個交易日碰到過年也夠
    except Exception:  # noqa: BLE001  # 讀不到就當沒有：名單照出、對不上的照舊不列（跟 lamp4 一樣）
        logger.warning("上榜次數：%s 以前的除權息事件讀不到", day, exc_info=True)
        return {}


def build(book: dict[str, Any], main: dict[str, Any]) -> dict[str, Any]:
    import flip_live

    as_of = book["asOf"]
    stocks = {code: e for code, e in book["entries"].items() if lamp4._is_stock(code) and e.lamp}
    hists = {code: e.lamp["hist"] for code, e in stocks.items() if e.lamp.get("hist")}
    days = market_days(hists, as_of, LIST_DAYS + 1)
    if len(days) < 2:
        return {"status": "none", "date": as_of, "days": [], "rows": [], "fields": FIELDS, "note": NOTE}
    streaks = chip_streaks(days, main)
    marks: dict[str, dict[str, tuple[int, ...]]] = {}          # 代號 → {哪一天: (外資, 主力＋投信, 主力, x)}
    for code, h in hists.items():
        for day, side, vol, _close, _adj, ma in h:
            if vol >= lamp4.HIST_MIN_VOL and day in streaks:
                chips = streaks[day]
                hit = (*(side if side and chips[k].get(code) == side else 0 for k in ("sign", "both", "held")), mark_x(chips["kept"].get(code, 0), side, ma))
                if any(hit):
                    marks.setdefault(code, {})[day] = hit
    # 除權息（減資）事件還沒補進來的：那天的還原價是錯的 → 那天不算上榜（跟 lamp4 的名單一樣），漲跌也不給
    events, wrong = _events(as_of), set()
    for day in days[1:]:
        skip, _bases = lamp4._check_refs(flip_live, day, _entries_on(book, hists, set(marks), day), events)
        wrong |= skip
        for code in skip:
            marks[code].pop(day, None)
    rows = []
    for code in sorted(marks):
        if not marks[code]:
            continue
        h = hists[code]
        adj = {r[0]: r[4] for r in h}
        foreign, both, held, teacher = ([marks[code].get(d, (0, 0, 0, 0))[i] for d in days] for i in range(4))
        rows.append([code, stocks[code].name or "", foreign,
                     None if code in wrong else [round(adj[d], 4) if d in adj else None for d in days], h[-1][3], h[-1][0], both, held, teacher])
    on_day = sum(1 for e in stocks.values() if e.last_date == as_of)
    return {"status": "ok", "date": as_of, "complete": bool(on_day) and on_day >= len(stocks) * flip_live.COMPLETE_RATIO,
            "days": [{"date": d, "chips": streaks[d]["prev"], "state": streaks[d]["state"], "main": streaks[d]["main"], "hold": streaks[d]["hold"]} if d in streaks else {"date": d, "chips": None, "state": "base"} for d in days],
            "count": len(rows), "rows": rows, "builtAt": book.get("builtAt"), "fields": FIELDS, "note": NOTE}


def payload() -> dict[str, Any]:
    """GET /api/hub/stair-streak 的回應。days＝最近 11 個交易日（舊到新），第一天 state＝base：只有收盤（算漲跌的底），沒有上榜，也沒有 main、hold。"""
    import flip_live

    empty = {"date": None, "days": [], "rows": [], "fields": FIELDS, "note": NOTE}
    if not flip_live.enabled():
        return {"status": "off", **empty}
    with flip_live._lock:
        book = flip_live._book
    if book is None:                                           # 剛開機、還在建（幾十秒）：網頁等一下再問
        return {"status": "warming", **empty}
    key = (book.get("key"), book.get("builtAt"))
    with _lock:                                                # 同時好幾個人問也只算一次
        if _cache["key"] == key and _cache["payload"] is not None and time.monotonic() - _cache["at"] < _cache["ttl"]:
            return _cache["payload"]
        main = _main_now()
        out = build(book, main)
        _cache.update({"key": key, "at": time.monotonic(), "payload": out, "ttl": CACHE_SECONDS if main["ok"] else MAIN_RETRY})   # 主力沒讀到的那份早一點重算
        return out
