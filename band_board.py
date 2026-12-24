"""位階、月斜、均量比（2026-12-24 使用者：選股頁加強勢股、弱勢股名單，名單多列這幾欄）。

規則（只看收盤價、成交量，還原價，跟 K 線圖同一份日K）：
  - 位階＝(收盤 − 月線) ÷ (2 × 標準差) × 10：站在月線＝0、布林上軌＝10、下軌＝−10。月線＝最近 20 根收盤平均，標準差除以 20（跟圖上的布林一樣）。
  - 月斜＝今天的月線比昨天的月線漲跌幾 %。
  - 均量比＝今天成交量 ÷ 前 20 天的平均量（不含今天；中間有分割、減資、除權息的換成同一個單位，跟圖上還原的量一樣）。
  - 帶寬＝上軌到下軌的距離 ÷ 月線（%）；bwx＝今天的帶寬是昨天的幾倍；edge＝1：上軌往上而且下軌往下（喇叭打開）。
  - 券資比＝融券餘額 ÷ 融資餘額（%）；融資使用率＝融資餘額 ÷ 融資限額（%）。都用那一天以前最新的一天（官方晚上才公布）。

日K直接用翻轉直線那份 book（flip_live：每檔最近 365 根，收盤後官方日K進來重建、盤中停在前一個交易日），建 book 時順手算好放在 Entry.band：
最後一根＋往回 BACK_DAYS 根各一份（選股頁可以切前幾天），再留一份「前 19 天的合計」，盤中把現價接上去就是今天的數字，不用重讀日K。
盤中的現價：後端本來就訂著逐筆的約 780 檔用逐筆（tick_runs 記的最後一筆正式成交，不收試撮）；其他的用週轉率排行那份證交所報價
（turnover_rank：全市場 3 分鐘一輪，本來就在抓）。**不問永豐。**
收盤後官方日K是一批一批到（上市先、上櫃晚）：到了的用日K，還沒到的（包括一直沒到的）用收盤前最後的報價，名單 13:30 一過就是完整的。
昨天的日K沒到的那幾檔：參考價跟手上最後一根對不起來，接上去會把昨天的漲跌吃掉 → 不列（回應的 behind 是幾檔）。

給網頁：/api/hub/band-board（persistent_app.py）。只是名單的材料，不是買賣訊號。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Sequence

from database import get_connection
from trading_days import is_trading_day, previous_trading_day

logger = logging.getLogger("hanstock.band_board")
TW_TZ = timezone(timedelta(hours=8))
LENGTH = 20
BACK_DAYS = 2                      # 往回留幾個交易日（跟 lamp4 一樣）
LIVE_SECONDS = 5                   # 盤中的回應快取幾秒
MIN_LIVE_QUOTES = 50               # 今天的報價不到這麼多檔＝今天還沒開始（或颱風假），列最近一個交易日的
OPEN = dt_time(9, 0)
MARKET_SECONDS = 20                # 全市場報價多久問一次 turnover_rank（真的多久抓一輪由它自己的快取決定：盤中 3 分鐘）
FIELDS = ["code", "name", "close", "chg", "vol", "av", "vr", "pos", "pos1", "slope", "bw", "bwx", "edge", "ssr", "mur", "src"]
NOTE = ("pos＝位階（月線 0、布林上軌 10、下軌 −10）、pos1＝前一天的位階、slope＝月線比前一天漲跌幾%、av＝前 20 天均量（張，不含當天）、vr＝當天量÷av、"
        "bw＝布林帶寬（%）、bwx＝帶寬是前一天的幾倍、edge＝1：上軌往上而且下軌往下、ssr＝券資比（%）、mur＝融資使用率（%）、src＝k 官方日K／t 逐筆／m 證交所報價。只是名單的材料，不是買賣訊號。")

_lock = threading.Lock()
_build_lock = threading.Lock()                             # 同時只排一次
_cache: dict[Any, tuple[Any, float, dict[str, Any]]] = {}   # 哪一天 → (鑰匙, 排好的時間, 回應)
_margin: dict[str, Any] = {"key": None, "map": {}}
_market: dict[str, Any] = {"at": 0.0, "busy": False}


def _now() -> datetime:
    return datetime.now(TW_TZ)


def _band(closes: Sequence[float]) -> tuple[float, float]:
    """最近 20 根收盤 → (月線, 標準差)。"""
    mean = sum(closes) / LENGTH
    return mean, max(sum((c - mean) ** 2 for c in closes) / LENGTH, 0.0) ** 0.5


def _pos(close: float, mean: float, sd: float) -> float | None:
    """標準差是 0（20 天收盤都一樣）＝沒有位階。"""
    return (close - mean) / (2 * sd) * 10 if sd > mean * 1e-6 else None


def _shape(close: float, mean: float, sd: float, mean1: float | None, sd1: float | None, pos1: float | None) -> dict[str, Any]:
    """今天、前一天的月線和標準差 → 位階、月斜、帶寬那幾個。前一天沒有（剛滿 20 根）＝跟前一天比的都是 None。"""
    out: dict[str, Any] = {"pos": _pos(close, mean, sd), "pos1": pos1, "slope": None, "bw": 4 * sd / mean * 100, "bwx": None, "edge": 0}
    if mean1 is not None and sd1 is not None and mean1 > 0:
        out["slope"] = (mean / mean1 - 1) * 100
        bw1 = 4 * sd1 / mean1 * 100
        if bw1 > 1e-6:
            out["bwx"] = out["bw"] / bw1
        out["edge"] = int(mean + 2 * sd > mean1 + 2 * sd1 and mean - 2 * sd < mean1 - 2 * sd1)
    return out


def summarize(adjusted: Sequence[dict[str, Any]], raw: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """adjusted＝一檔的還原日K、raw＝沒還原的（一根對一根，舊到新）→ {days: [最後一根, 前一根, 前兩根], seed: 盤中接今天要用的}；不到 20 根＝None。"""
    size = len(adjusted)
    if size < LENGTH or len(raw) != size:
        return None
    closes = [float(b["close"]) for b in adjusted]
    vols = [float(b["volume"] or 0) for b in raw]
    adj_vols = [float(b["volume"] or 0) for b in adjusted]

    def mean_vol(end: int) -> float:
        """end 以前 20 根的均量，換成第 end 根（最後一根以後＝最後一根）那天的單位。"""
        k = min(end, size - 1)
        return sum(adj_vols[end - LENGTH:end]) / LENGTH * closes[k] / float(raw[k]["close"])

    bands = {}
    for end in range(size, size - BACK_DAYS - 3, -1):       # 每一天要跟它的前一天比，所以多算一根
        if end >= LENGTH:
            bands[end] = _band(closes[end - LENGTH:end])
    days = []
    for end in range(size, size - BACK_DAYS - 1, -1):
        if end not in bands:
            break
        mean, sd = bands[end]
        mean1, sd1 = bands.get(end - 1, (None, None))
        pos1 = _pos(closes[end - 2], mean1, sd1) if mean1 is not None else None
        av = mean_vol(end - 1) if end > LENGTH else None
        days.append({"date": str(raw[end - 1]["ts"])[:10], "vol": vols[end - 1], "av": av, **_shape(closes[end - 1], mean, sd, mean1, sd1, pos1)})
    tail = closes[size - LENGTH + 1:]
    mean, sd = bands[size]
    seed = {"tail": tuple(tail), "mean": mean, "sd": sd, "pos": days[0]["pos"], "last": closes[-1], "av": mean_vol(size)}
    return {"days": days, "seed": seed}


def live_day(seed: dict[str, Any], raw_last: float, price: float, ref: float | None, volume: float) -> dict[str, Any]:
    """今天的現價接在昨天的日K後面。ref＝今天的參考價：平常就是昨收；除權息日不是，照比例把現價換回昨天那個價位再算（不用等事件表）。"""
    base = ref if ref and ref > 0 else raw_last
    close = price * seed["last"] / base
    mean, sd = _band((*seed["tail"], close))
    return {"vol": volume, "av": seed["av"] * raw_last / base, **_shape(close, mean, sd, seed["mean"], seed["sd"], seed["pos"])}


# ------------------------------------------------------------------ 盤中的現價

def _refresh_market(now: datetime) -> None:
    """全市場報價在背景問一次（跟首頁的週轉率共用同一份、同一個 3 分鐘快取），這一次的回應先用手上有的。"""
    with _lock:
        if _market["busy"] or time.monotonic() - _market["at"] < MARKET_SECONDS:
            return
        _market.update({"busy": True, "at": time.monotonic()})

    def run() -> None:
        try:
            import turnover_rank

            turnover_rank._cached(now, None)
        except Exception:  # noqa: BLE001
            logger.warning("位階：全市場報價抓不到，先用手上有的", exc_info=True)
        finally:
            with _lock:
                _market["busy"] = False

    threading.Thread(target=run, name="band-board-quotes", daemon=True).start()


def live_quotes(day: str) -> dict[str, dict[str, Any]]:
    """{代號: {price, ref, volume(張), src, time（證交所報價才有）}}：只收 day 那天的。
    兩邊都有的用逐筆；證交所的當天總量明顯比較多＝這一檔的逐筆停了，用證交所的。"""
    out: dict[str, dict[str, Any]] = {}
    try:
        import turnover_rank

        memo = turnover_rank._live_memo
        if memo.get("date") == day:
            for code, q in dict(memo.get("quotes") or {}).items():
                if q.get("close") and q.get("volume"):
                    out[code] = {"price": float(q["close"]), "ref": q.get("prevClose"), "volume": float(q["volume"]), "src": "m", "time": q.get("time")}
    except Exception:  # noqa: BLE001
        logger.warning("位階：全市場報價讀不到", exc_info=True)
    try:
        import tick_runs

        for code, q in tick_runs.quotes(day).items():
            m = out.get(code)
            if m is None or m["volume"] <= q["volume"] * 1.02 + 10:
                out[code] = q if q["ref"] or m is None else {**q, "ref": m["ref"]}
    except Exception:  # noqa: BLE001
        logger.warning("位階：逐筆報價讀不到", exc_info=True)
    return out


# ------------------------------------------------------------------ 券資比、融資使用率

def _margin_of(day: str) -> tuple[str | None, dict[str, tuple[float | None, float | None]]]:
    """day 以前（含）最新一天的 (券資比, 融資使用率)（%）；上市、上櫃不同時間到，還沒到的那一邊先用再前一天的。回 (最新是哪一天, {代號: (券資比, 使用率)})。"""
    try:
        with get_connection() as connection:
            dates = [r[0] for r in connection.execute(
                "SELECT DISTINCT trade_date FROM margin_daily WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT 2", (day,))]
            count = connection.execute("SELECT COUNT(*) FROM margin_daily WHERE trade_date = ?", (dates[0],)).fetchone()[0] if dates else 0
            key = (tuple(dates), count)
            with _lock:
                if _margin["key"] == key:
                    return dates[0] if dates else None, _margin["map"]
            out: dict[str, tuple[float | None, float | None]] = {}
            for d in reversed(dates):
                for r in connection.execute("SELECT stock_code, margin_balance, margin_limit, short_balance FROM margin_daily WHERE trade_date = ?", (d,)):
                    balance, limit = int(r["margin_balance"] or 0), int(r["margin_limit"] or 0)
                    out[str(r["stock_code"])] = (int(r["short_balance"] or 0) / balance * 100 if balance > 0 else None, balance / limit * 100 if limit > 0 else None)
    except Exception:  # noqa: BLE001 - 表還沒建、讀不到：這一欄空著，其他照出
        logger.warning("位階：融資融券讀不到，券資比、融資使用率先空著", exc_info=True)
        return None, {}
    with _lock:
        _margin.update({"key": key, "map": out})
    return dates[0] if dates else None, out


# ------------------------------------------------------------------ 給網頁

def _r(x: float | None, nd: int) -> float | None:
    return None if x is None else round(x, nd)


def _row(code: str, name: str, close: float, ref: float | None, d: dict[str, Any], margin: tuple[float | None, float | None] | None, src: str) -> list[Any]:
    av = d["av"]
    return [code, name, close, _r((close / ref - 1) * 100, 2) if ref and ref > 0 else None, int(round(d["vol"])), _r(av, 0), _r(d["vol"] / av, 2) if av else None,
            _r(d["pos"], 2), _r(d["pos1"], 2), _r(d["slope"], 2), _r(d["bw"], 2), _r(d["bwx"], 3), d["edge"], *(_r(x, 1) for x in margin or (None, None)), src]


def _day_of(e: Any, day: str) -> dict[str, Any] | None:
    return next((d for d in e.band["days"] if d["date"] == day), None)


def _rows(book: dict[str, Any], day: str, quotes: dict[str, dict[str, Any]], margin: dict[str, tuple[float | None, float | None]]) -> tuple[list[list[Any]], int, int, int]:
    """day 那天的每一檔。回 (列, 用日K的檔數, 事件對不上不列的檔數, 前一天的日K沒到不列的檔數)。"""
    import flip_live
    import lamp4

    stocks = [(code, e) for code, e in sorted(book["entries"].items()) if lamp4._is_stock(code) and getattr(e, "band", None)]
    done = {code: lamp4._on(e, day) for code, e in stocks if _day_of(e, day)}
    done = {code: x for code, x in done.items() if x is not None}
    skip, bases = lamp4._check_refs(flip_live, day, done)
    # 現金增資除權那天：交易所的基準價沒扣掉增資那部分。漲跌照交易所的，位階、月斜用事件因子算（跟收盤後的日K、K 線圖一樣）
    odd = {}
    for code, e in stocks:
        q = quotes.get(code)
        if code in done or q is None or not q.get("ref") or e.last_date >= day:
            continue
        factor = e.factor_between(e.last_date, day)
        if factor != 1.0 and not flip_live.ref_ok(float(q["ref"]), e.raw_last, factor):
            odd[code] = (float(q["ref"]), e.raw_last, e.last_date)
    rights = lamp4.rights_base(flip_live, day, odd)
    prev_day = previous_trading_day(day).isoformat()
    rows, bars, behind = [], 0, 0
    for code, e in stocks:
        x = done.get(code)
        if x is not None:
            if code in skip:
                continue
            ref = bases.get(code) or (x.raw_prev * e.factor_between(x.prev_date, day) if x.raw_prev else None)
            rows.append(_row(code, e.name or "", x.raw_last, ref, _day_of(e, day), margin.get(code), "k"))
            bars += 1
            continue
        q = quotes.get(code)
        if q is None or e.last_date >= day:
            continue
        ref = float(q["ref"]) if q.get("ref") else e.raw_last
        if e.last_date < prev_day and code not in rights and not (q.get("ref") and flip_live.ref_ok(ref, e.raw_last, e.factor_between(e.last_date, day))):
            behind += 1                                    # 昨天有成交、日K沒到（只是昨天沒成交的，參考價會等於最後一根收盤）
            continue
        base = e.raw_last * e.factor_between(e.last_date, day) if code in rights else ref
        rows.append(_row(code, e.name or "", q["price"], ref, live_day(e.band["seed"], e.raw_last, q["price"], base, q["volume"]), margin.get(code), q["src"]))
    return rows, bars, len(skip), behind


def payload(date: str | None = None, *, book: dict[str, Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """GET /api/hub/band-board。不給 date＝最新的：今天開盤以後就是今天（盤中即時算），其他時候是最近一個交易日。
    date＝要哪一天的（最近三個交易日）：那天收盤後的樣子；不是那幾天＝status none（不拿別天的充數）。"""
    import flip_live
    import lamp4

    base = {"fields": FIELDS, "note": NOTE}
    if not flip_live.enabled():
        return {"status": "off", "date": None, "count": 0, "rows": [], **base}
    if book is None:
        with flip_live._lock:
            book = flip_live._book
    if book is None:                                       # 剛開機、還在建（幾十秒）：網頁等一下再問
        return {"status": "warming", "date": None, "count": 0, "rows": [], **base}
    now = now or _now()
    today = now.date().isoformat()
    open_day = is_trading_day(now.date()) and now.time().replace(tzinfo=None) >= OPEN
    book_key = (book.get("key"), book.get("builtAt"))
    slot = date or ""
    with _build_lock:
        with _lock:
            hit = _cache.get(slot)
        if hit and hit[0] == (book_key, today, open_day) and time.monotonic() - hit[1] < (LIVE_SECONDS if hit[2].get("live") or open_day else 60):
            return hit[2]
        quotes: dict[str, dict[str, Any]] = {}
        if open_day and date in (None, today):
            if not (book["asOf"] >= today and book.get("final")):   # 官方日K到齊以後不再叫報價，手上有的照用（final 只代表上市到齊，上櫃可能還缺）
                _refresh_market(now)
            quotes = live_quotes(today)
        newest = today if len(quotes) >= MIN_LIVE_QUOTES or book["asOf"] >= today else book["asOf"]
        day = date or newest
        days = lamp4._market_days(book)
        if newest > days[0]:
            days = [newest, *days]
        if day not in days:
            return {"status": "none", "date": day, "count": 0, "rows": [], **base}
        if day != today:                                   # 隔天開盤前：昨天日K還沒到的，手上還有昨天的報價就用
            quotes = live_quotes(day) if day == days[0] else {}
        margin_date, margin = _margin_of(day)
        rows, bars, unchecked, behind = _rows(book, day, quotes, margin)
        live = day == today and bars < len(rows)           # 還有用報價算的
        k = days.index(day)
        out = {"status": "ok" if rows else "empty", "date": day, "prevDate": days[k + 1] if k + 1 < len(days) else None, "live": live,
               "session": bool(live and now.time().replace(tzinfo=None) < dt_time(13, 30)), "asOf": now.strftime("%H:%M:%S") if live else None,
               "marketAsOf": max((str(q["time"]) for q in quotes.values() if q.get("time")), default=None) if live else None,   # 證交所報價（沒訂逐筆的）最新到幾點
               "count": len(rows), "bars": bars, "unchecked": unchecked, "behind": behind, "marginDate": margin_date, "builtAt": book.get("builtAt"), "rows": rows, **base}
        with _lock:
            if len(_cache) > 8:
                _cache.clear()
            _cache[slot] = ((book_key, today, open_day), time.monotonic(), out)
    return out
