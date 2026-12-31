"""老師連三買／連三賣的「預估名單」（2026-12-28 使用者：「另外做一個預估名單」，盤中就想先看今天會有誰）。

正式名單（stair_streak.py、網頁「老師連三買」）要等收盤的日K才算；這裡同一個規則，只把「收盤」換成現在的價格：
  - 四樓梯：13／21／34／55 四組，現價站上前 N 根最高價＝翻多、跌破最低價＝翻空、都沒有＝維持昨天那一邊；四組同一邊才算（lamp4.next_sides）；
  - 均線（2026-12-31 起，只有「主力＋投信」那一腳看，它不看四樓梯）：把現價當成今天的收盤，10 日均線在 60 日均線上面（空方：下面）才算（lamp4.next_ma）；
  - 量：今天到現在的成交量 500 張以上（不到的照列，網頁另外放一塊）；
  - 籌碼：外資、主力（分點）、投信到「前一個交易日」連買（連賣）3 天以上——這一段開盤前就已經定了，盤中不會變。
    老師還要「今天也還在買」，那個晚上才公布，預估名單看不到（欄位 x 只看到前一個交易日）。
多列一種：籌碼夠了、價格還差一點，但再漲（跌）NEAR_PCT % 以內就會到的。兩腳各自一組關鍵價：四樓梯那一腳 need／keep、投信那一腳 needT／keepT。

是哪一天的預估（date）：
  - 交易日、正式名單還沒到齊：今天。phase pre＝還沒開盤（先用昨天收盤）／live＝盤中／after＝收盤了、官方日K還沒到齊（先到的用官方的，其他用報價）；
  - 其他時候：下一個交易日，phase next（四樓梯用最近一天的收盤）。要用的籌碼晚上才有，還沒到＝state none、沒有名單。
只讀記憶體裡的還原日K、現成的報價（band_board.live_quotes）、法人日資料和分點主力；不問永豐、不寫資料庫。只是預估，不是買賣訊號。
給網頁：GET /api/hub/stair-live（persistent_app.py）。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dt_time
from typing import Any

import band_board
import lamp4
import stair_streak
from trading_days import is_trading_day, next_trading_day, previous_trading_day

logger = logging.getLogger(__name__)

NEAR_PCT = 3.0                     # 四樓梯還差一點：再漲（跌）幾 % 以內的也列
LIMIT_PCT = 10.0                   # 要過的價位比漲（跌）停還遠＝今天到不了，不列
MIN_V20 = 250                      # 今天量還不到 500 張、平常（20 日均量）也不到這麼多張的不列
CLOSE = dt_time(13, 30)
LIVE_SECONDS = 8                   # 盤中的回應快取幾秒
IDLE_SECONDS = 60                  # 其他時候
CHIP_SECONDS = 5 * 60              # 籌碼那一段（要讀資料庫）幾秒重算一次
FIELDS = ["code", "name", "price", "chg", "vol", "v20", "m", "t", "k", "was", "need", "keep", "src", "x", "needT", "keepT", "wasX"]
FAR = -1                           # need、needT：那一腳今天到不了、差太多，或沒有那一腳
NOTE = ("m／t／k＝外資、主力＋投信、主力到前一個交易日連買（1）或連賣（−1）3 天以上，0＝沒有；price＝現價（還沒開盤、下一個交易日的＝最近收盤）、vol＝今天到現在的量（張，還沒開始＝null）、v20＝20 日均量；"
        "was＝1：前一個交易日就在榜上；need＝四樓梯還差一點，收盤要高過（空方：低於）這個價才會上榜，已經到了＝null，到不了或差太多＝−1（只看投信那一腳才列的，m、t、k 都是 0）；keep＝已經到了的，收盤低於（空方：高過）這個價就會掉出去；"
        "x＝老師現在用的條件、只看到前一個交易日的籌碼（價格另外看 need、needT）：1 主力＋外資、2 主力＋投信、3 三方都有，空方是負的，0＝沒有；"
        "needT／keepT＝投信那一腳的關鍵價（10 日均線要在 60 日均線上面，空方：下面），寫法跟 need／keep 一樣，沒有投信那一腳＝−1；wasX＝1：前一個交易日照 x 的條件在榜上；"
        "src＝k 官方日K／t 逐筆／m 證交所報價／c 最近收盤。只是預估，不是買賣訊號。")

_lock = threading.Lock()
_build_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "at": 0.0, "ttl": 0, "payload": None}
_chips: dict[str, Any] = {"key": None, "at": 0.0, "ttl": 0, "value": None}


def _target(book: dict[str, Any], now: datetime) -> tuple[str, bool]:
    """回 (預估哪一天的, 是不是下一個交易日的)。"""
    import flip_live

    today = now.date().isoformat()
    if is_trading_day(now.date()) and book["asOf"] <= today:
        stocks = [e for code, e in book["entries"].items() if lamp4._is_stock(code) and e.lamp]
        done = sum(1 for e in stocks if e.last_date >= today)
        if not stocks or done < len(stocks) * flip_live.COMPLETE_RATIO:
            return today, False
    return next_trading_day(max(now.date().isoformat(), book["asOf"])).isoformat(), True


def _streaks(days: list[str], book: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """days＝[再前一天, 前一個交易日, 預估那天] → 後兩天各自的籌碼（stair_streak.chip_streaks）。盤中不會變，五分鐘才重讀一次。"""
    key = (tuple(days), book.get("key"))
    if _chips["key"] == key and _chips["value"] is not None and time.monotonic() - _chips["at"] < _chips["ttl"]:
        return _chips["value"]
    main = stair_streak._main_now()
    value = stair_streak.chip_streaks(days, main)
    ready = main["ok"] and value[days[-1]]["state"] == "ok" and value[days[-1]]["main"] == "ok"
    _chips.update({"key": key, "at": time.monotonic(), "ttl": CHIP_SECONDS if ready else IDLE_SECONDS, "value": value})
    return value


def _hits(streak: dict[str, Any], code: str) -> tuple[int, int, int]:
    return tuple(streak[k].get(code, 0) for k in ("sign", "both", "held"))      # type: ignore[return-value]


def _was(e: Any, day: str, streak: dict[str, Any], side: int) -> tuple[int, int]:
    """前一個交易日（day）的正式名單有沒有它：(m、t、k 那三類, 老師現在用的條件 x)。"""
    h = next((r for r in e.lamp.get("hist") or () if r[0] == day), None)
    if h is None or h[2] < lamp4.HIST_MIN_VOL:
        return 0, 0
    return int(h[1] == side and side in _hits(streak, e.code)), int(stair_streak.mark_x(streak["kept"].get(e.code, 0), h[1], h[5]) * side > 0)


def _gap(lamp: dict[str, Any], sides: list[int], side: int) -> float | None:
    """四樓梯還沒全到 side 那一邊：收盤要過的價位（還原價）；有一組不滿 N 根、還不知道在哪一邊＝None（價格再怎麼走都不算）。"""
    levels = [lv for lv, s in zip(lamp["lv"], sides) if s != side]
    if not levels or any(lv is None for lv in levels):
        return None
    return max(lv[0] for lv in levels) if side > 0 else min(lv[1] for lv in levels)      # type: ignore[index]


def _near(level: float, lamp: dict[str, Any], side: int, price: float, ref: float | None, start: float) -> float:
    """還沒到的那一腳：關鍵價（還原價）換成現在的價位；離現在 NEAR_PCT % 以上、比漲（跌）停還遠＝FAR。"""
    need = level * start / lamp["end"]
    if side * (need / price - 1) * 100 > NEAR_PCT or (ref and side * (need / ref - 1) * 100 >= LIMIT_PCT):
        return FAR
    return need


def _trust_leg(lamp: dict[str, Any], side: int, price: float, ref: float | None, start: float | None) -> tuple[float | None, float | None]:
    """投信那一腳的 (needT, keepT)：現價當收盤，10 日均線在 60 日均線的 side 那一邊＝到了。start＝None：官方日K已經到了，就看它的、沒有關鍵價。"""
    if start is None:
        return (None if lamp["ma"] == side else FAR), None
    level = lamp4.ma_level(lamp)
    if level is None:                                          # 不滿 60 根：價格再怎麼走都不算
        return FAR, None
    if lamp4.next_ma(lamp, price * lamp["end"] / start) != side:
        return _near(level, lamp, side, price, ref, start), None
    return None, level * start / lamp["end"] if level > 0 else None      # 負的＝怎麼跌都還在上面，沒有掉出去的價位


def rows_of(book: dict[str, Any], day: str, base_day: str, quotes: dict[str, dict[str, Any]], streaks: dict[str, dict[str, Any]], idle: bool) -> tuple[list[list[Any]], int]:
    """回 (名單, 前一天日K沒到所以沒算的檔數)。idle＝不看報價（還沒開盤、下一個交易日）：用最近收盤。"""
    import flip_live

    chips = streaks[day]
    stocks = {code: e for code, e in book["entries"].items() if lamp4._is_stock(code) and e.lamp and any(_hits(chips, code))}
    events = lamp4.exchange_bases(book, day)
    done = {code: e for code, e in stocks.items() if e.last_date == day}
    skip, bases = lamp4._check_refs(flip_live, day, done, events)
    prev_day = previous_trading_day(day).isoformat()
    rows, behind = [], 0
    for code, e in sorted(stocks.items()):
        lamp = e.lamp
        if e.last_date == day:                                 # 官方日K已經到了：就是正式的
            if code in skip:
                continue
            ref = bases.get(code) or (e.raw_prev * e.factor_between(e.prev_date, day) if e.raw_prev else None)
            price, vol, src, start = e.raw_last, lamp["vol"], "k", None
            sides = [(s > 0) - (s < 0) for s in lamp["st"]]
        elif idle:
            if e.last_date < base_day:                         # 最近那天沒成交、或日K沒到
                behind += 1
                continue
            factor = e.factor_between(e.last_date, day)        # 預估那天要除權息：昨收先換成參考價（除息缺口不算跌）
            price, vol, src, start = e.raw_last * factor, None, "c", e.raw_last * factor
            ref, sides = price, lamp4.next_sides(lamp, lamp["end"])
        else:
            q = quotes.get(code)
            if q is None or e.last_date > day:
                continue
            pair = band_board.live_ref(e, q, day, events, prev_day)
            if pair is None:
                behind += 1
                continue
            ref, start = pair
            price, vol, src = q["price"], q["volume"], q["src"]
            sides = lamp4.next_sides(lamp, price * lamp["end"] / start)
        v20 = e.v20 or 0
        if (vol or 0) < lamp4.HIST_MIN_VOL and v20 < MIN_V20:
            continue
        for side in (1, -1):
            hit = [side if x == side else 0 for x in _hits(chips, code)]
            if not any(hit):
                continue
            need = keep = None
            if all(s == side for s in sides):
                if start is not None:
                    lows = [lv[1 if side > 0 else 0] for lv in lamp["lv"] if lv is not None]
                    keep = (max(lows) if side > 0 else min(lows)) * start / lamp["end"] if lows else None      # 13 根那一組最先翻
            elif start is None or (level := _gap(lamp, sides, side)) is None:
                need = FAR
            else:
                need = _near(level, lamp, side, price, ref, start)
            legs = chips["legs"].get(code, 0)
            x = legs if legs * side > 0 else 0
            need_t, keep_t = _trust_leg(lamp, side, price, ref, start) if abs(x) & stair_streak.TRUST else (FAR, None)
            if need == FAR:
                if need_t == FAR:
                    continue
                hit = [0, 0, 0]                                # 四樓梯到不了，只有投信那一腳（不看四樓梯）：m、t、k 都要四樓梯，一律 0
            was, was_x = _was(e, base_day, streaks[base_day], side)
            rows.append([code, e.name or "", round(price, 2), round((price / ref - 1) * 100, 2) if ref and not idle else None, None if vol is None else int(round(vol)), int(round(v20)),
                         *hit, was, *(None if v is None else round(v, 2) for v in (need, keep)), src, x, *(None if v is None else round(v, 2) for v in (need_t, keep_t)), was_x])
    return rows, behind


def build(book: dict[str, Any], now: datetime) -> dict[str, Any]:
    day, ahead = _target(book, now)
    prior = [d for d in lamp4._market_days(book) if d < day]
    empty = {"date": day, "count": 0, "rows": [], "fields": FIELDS, "note": NOTE}
    if len(prior) < 2:
        return {"status": "none", **empty}
    base_day = prior[0]
    clock = now.time().replace(tzinfo=None)
    quotes: dict[str, dict[str, Any]] = {}
    if not ahead and clock >= band_board.OPEN:
        band_board._refresh_market(now)
        quotes = band_board.live_quotes(day)
    idle = len(quotes) < band_board.MIN_LIVE_QUOTES and book["asOf"] < day
    phase = "next" if ahead else "pre" if idle else "live" if clock < CLOSE else "after"
    streaks = _streaks([prior[1], base_day, day], book)
    chips = streaks[day]
    rows, behind = rows_of(book, day, base_day, quotes, streaks, idle) if chips["state"] != "none" else ([], 0)
    return {**empty, "status": "ok", "phase": phase, "base": base_day, "chips": chips["prev"], "state": chips["state"], "main": chips["main"], "wasOk": streaks[base_day]["state"] != "none",
            "asOf": now.strftime("%H:%M:%S"), "marketAsOf": max((str(q["time"]) for q in quotes.values() if q.get("time")), default=None), "behind": behind,
            "builtAt": book.get("builtAt"), "count": len(rows), "rows": rows}


def payload(*, now: datetime | None = None) -> dict[str, Any]:
    """GET /api/hub/stair-live 的回應。"""
    import flip_live

    empty = {"date": None, "count": 0, "rows": [], "fields": FIELDS, "note": NOTE}
    if not flip_live.enabled():
        return {"status": "off", **empty}
    with flip_live._lock:
        book = flip_live._book
    if book is None:
        return {"status": "warming", **empty}
    now = now or band_board._now()
    key = (book.get("key"), book.get("builtAt"), now.date().isoformat(), now.time().replace(tzinfo=None) >= band_board.OPEN)
    with _build_lock:                                          # 同時好幾個人問也只算一次
        with _lock:
            if _cache["key"] == key and _cache["payload"] is not None and time.monotonic() - _cache["at"] < _cache["ttl"]:
                return _cache["payload"]
        out = build(book, now)
        with _lock:
            _cache.update({"key": key, "at": time.monotonic(), "payload": out, "ttl": LIVE_SECONDS if out.get("phase") in ("live", "after") else IDLE_SECONDS})
    return out
