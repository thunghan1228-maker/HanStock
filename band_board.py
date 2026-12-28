"""位階、月斜、均量比（2026-12-24 使用者：選股頁加強勢股、弱勢股名單，名單多列這幾欄）。

規則（只看收盤價、成交量，還原價，跟 K 線圖同一份日K）：
  - 位階＝(收盤 − 月線) ÷ (2 × 標準差) × 10：站在月線＝0、布林上軌＝10、下軌＝−10。月線＝最近 20 根收盤平均，標準差除以 20（跟圖上的布林一樣）。
  - 月斜＝今天的月線比昨天的月線漲跌幾 %。
  - 均量比＝今天成交量 ÷ 前 20 天的平均量（不含今天；中間有分割、減資、除權息的換成同一個單位，跟圖上還原的量一樣）。
  - 帶寬＝上軌到下軌的距離 ÷ 月線（%）；bwx＝今天的帶寬是昨天的幾倍；edge＝1：上軌往上而且下軌往下（喇叭打開）。
  - 剛起漲／剛起跌的材料（brk；2026-12-24 使用者：剛突破盤整區起漲的、剛起跌的，剛好顛倒）：前 20 根（不含當天）的最高、最低當作盤整的箱子，
    收盤「第一天」站上箱子最高價＝1、第一天跌破最低價＝−1（前一天已經在它自己的箱子外面＝不是第一天，不給）。附箱子多高、突破價、季線方向、離半年高低點多遠，
    要多窄、多近由網頁決定。盤中的「收盤」是現價，收盤前還會變。要有半年（121 根）日K 才算。
  - 週轉率那兩組要的（2026-12-25 使用者補的參考名單）：oc＝收盤比開盤漲跌幾%（紅 K、黑 K），vol1、chg1＝前一天的成交量（換成當天的單位）、漲跌幅（還原價）。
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
EPS = 1e-4                         # 剛好等於最高（最低）價不算突破：還原價只留四位小數、盤中的價也換算過，會差一點點（一個升降單位至少是價格的萬分之五，不會漏掉真的）
BOX = 20                           # 盤整的箱子看前幾根（不含當天）
SEASON, SEASON_BACK = 60, 5        # 季線往上往下：跟 5 根以前的季線比
HALF_YEAR = 120                    # 半年的最高、最低看前幾根（不含當天）
BACK_DAYS = 2                      # 往回留幾個交易日（跟 lamp4 一樣）
LIVE_SECONDS = 5                   # 盤中的回應快取幾秒
MIN_LIVE_QUOTES = 50               # 今天的報價不到這麼多檔＝今天還沒開始（或颱風假），列最近一個交易日的
OPEN = dt_time(9, 0)
MARKET_SECONDS = 20                # 全市場報價多久問一次 turnover_rank（真的多久抓一輪由它自己的快取決定：盤中 3 分鐘）
FIELDS = ["code", "name", "close", "chg", "vol", "av", "vr", "pos", "pos1", "slope", "bw", "bwx", "edge", "ssr", "mur", "src", "brk", "oc", "vol1", "chg1", "chg5"]
NOTE = ("pos＝位階（月線 0、布林上軌 10、下軌 −10）、pos1＝前一天的位階、slope＝月線比前一天漲跌幾%、av＝前 20 天均量（張，不含當天）、vr＝當天量÷av、"
        "bw＝布林帶寬（%）、bwx＝帶寬是前一天的幾倍、edge＝1：上軌往上而且下軌往下、ssr＝券資比（%）、mur＝融資使用率（%）、src＝k 官方日K／t 逐筆／m 證交所報價、"
        "brk＝收盤第一天站上（1）／跌破（−1）前 20 天的最高／最低價：[方向, 那 20 天高低差%, 突破（跌破）價, 季線比 5 天前漲跌幾%, 離前 120 天最高（跌的是最低）幾%]，沒有＝null、oc＝今天收盤（盤中＝現價）比今天開盤漲跌幾%（紅 K＞0、黑 K＜0）、vol1＝前一天成交量（張）、chg1＝前一天漲跌幾%、chg5＝比 5 個交易日前漲跌幾%（還原價）。只是名單的材料，不是買賣訊號。")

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


def _box(closes: Sequence[float], highs: Sequence[float], lows: Sequence[float], end: int) -> dict[str, Any] | None:
    """第 end 根以前（不含）的日K → 接在後面那一天（第 end 根，或盤中的今天）要比的東西；日K不夠半年、有壞價＝None。"""
    if end < HALF_YEAR + 1 or min(lows[end - HALF_YEAR:end]) <= 0:
        return None
    before = end - 1                                       # 前一天，跟它自己的箱子比：已經在外面＝今天不是第一天
    return {"hi": max(highs[end - BOX:end]), "lo": min(lows[end - BOX:end]),
            "up1": closes[before] > max(highs[before - BOX:before]) * (1 + EPS), "dn1": closes[before] < min(lows[before - BOX:before]) * (1 - EPS),
            "sum": sum(closes[end - SEASON + 1:end]), "ma": sum(closes[end - SEASON_BACK - SEASON + 1:end - SEASON_BACK + 1]) / SEASON,
            "hh": max(highs[end - HALF_YEAR:end]), "ll": min(lows[end - HALF_YEAR:end])}


def _break(box: dict[str, Any] | None, close: float, unit: float = 1.0) -> list[float] | None:
    """收盤第一天站上／跌破箱子 → [方向, 箱高%, 突破價, 季線%, 離半年高低點%]；其他＝None。unit＝還原價換回那天實際價位要乘的。"""
    if box is None:
        return None
    side = 1 if close > box["hi"] * (1 + EPS) and not box["up1"] else -1 if close < box["lo"] * (1 - EPS) and not box["dn1"] else 0
    if not side:
        return None
    edge, far = (box["hi"], box["hh"]) if side > 0 else (box["lo"], box["ll"])
    return [side, round((box["hi"] / box["lo"] - 1) * 100, 2), round(edge * unit, 2), round(((box["sum"] + close) / SEASON / box["ma"] - 1) * 100, 3), round((close / far - 1) * 100, 2)]


def summarize(adjusted: Sequence[dict[str, Any]], raw: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """adjusted＝一檔的還原日K、raw＝沒還原的（一根對一根，舊到新）→ {days: [最後一根, 前一根, 前兩根], seed: 盤中接今天要用的}；不到 20 根＝None。"""
    size = len(adjusted)
    if size < LENGTH or len(raw) != size:
        return None
    closes = [float(b["close"]) for b in adjusted]
    highs, lows = [float(b["high"]) for b in adjusted], [float(b["low"]) for b in adjusted]
    opens = [float(b["open"] or 0) for b in raw]
    vols = [float(b["volume"] or 0) for b in raw]
    adj_vols = [float(b["volume"] or 0) for b in adjusted]

    def mean_vol(end: int) -> float:
        """end 以前 20 根的均量，換成第 end 根（最後一根以後＝最後一根）那天的單位。"""
        k = min(end, size - 1)
        return sum(adj_vols[end - LENGTH:end]) / LENGTH * closes[k] / float(raw[k]["close"])

    def before(k: int, unit: float) -> dict[str, float | None]:
        """第 k 根（當天的前一根）的成交量（unit＝還原量換成當天的張數）、漲跌幅。"""
        return {"vol1": adj_vols[k] * unit, "chg1": (closes[k] / closes[k - 1] - 1) * 100 if k > 0 and closes[k - 1] > 0 else None}

    def five(end: int) -> float | None:
        """第 end 根比 5 個交易日前漲跌幾%（還原價）。"""
        return (closes[end - 1] / closes[end - 6] - 1) * 100 if end >= 6 and closes[end - 6] > 0 else None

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
        days.append({"date": str(raw[end - 1]["ts"])[:10], "vol": vols[end - 1], "av": av, **_shape(closes[end - 1], mean, sd, mean1, sd1, pos1),
                     "brk": _break(_box(closes, highs, lows, end - 1), closes[end - 1], float(raw[end - 1]["close"]) / closes[end - 1]),
                     "oc": (float(raw[end - 1]["close"]) / opens[end - 1] - 1) * 100 if opens[end - 1] > 0 else None, **before(end - 2, closes[end - 1] / float(raw[end - 1]["close"])), "chg5": five(end)})
    tail = closes[size - LENGTH + 1:]
    mean, sd = bands[size]
    seed = {"tail": tuple(tail), "mean": mean, "sd": sd, "pos": days[0]["pos"], "last": closes[-1], "av": mean_vol(size), "box": _box(closes, highs, lows, size),
            **before(size - 1, closes[-1] / float(raw[-1]["close"])), "c5": closes[size - 5]}
    return {"days": days, "seed": seed}


def live_day(seed: dict[str, Any], raw_last: float, price: float, ref: float | None, volume: float, opening: float | None = None) -> dict[str, Any]:
    """今天的現價接在昨天的日K後面。ref＝今天的參考價：平常就是昨收；除權息日不是，照比例把現價換回昨天那個價位再算（不用等事件表）。"""
    base = ref if ref and ref > 0 else raw_last
    close = price * seed["last"] / base
    mean, sd = _band((*seed["tail"], close))
    return {"vol": volume, "av": seed["av"] * raw_last / base, **_shape(close, mean, sd, seed["mean"], seed["sd"], seed["pos"]),
            "brk": _break(seed["box"], close, base / seed["last"]), "oc": (price / opening - 1) * 100 if opening else None,
            "vol1": seed["vol1"] * raw_last / base, "chg1": seed["chg1"], "chg5": (close / seed["c5"] - 1) * 100 if seed["c5"] > 0 else None}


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
    """{代號: {price, ref, open, volume(張), src, time（證交所報價才有）, mid（價格是估的才有：[委買, 委賣]）}}：只收 day 那天的。
    兩邊都有的用逐筆；證交所的當天總量明顯比較多＝這一檔的逐筆停了，用證交所的。"""
    out: dict[str, dict[str, Any]] = {}
    try:
        import turnover_rank

        memo = turnover_rank._live_memo
        if memo.get("date") == day:
            for code, q in dict(memo.get("quotes") or {}).items():
                if q.get("close") and q.get("volume"):
                    out[code] = {"price": float(q["close"]), "ref": q.get("prevClose"), "volume": float(q["volume"]), "src": "m", "time": q.get("time"), "open": q.get("open"),
                                 **({"mid": q["mid"]} if q.get("mid") else {})}
    except Exception:  # noqa: BLE001
        logger.warning("位階：全市場報價讀不到", exc_info=True)
    try:
        import tick_runs

        for code, q in tick_runs.quotes(day).items():
            m = out.get(code)
            if m is None or m["volume"] <= q["volume"] * 1.02 + 10:
                out[code] = {**q, "ref": q["ref"] or (m or {}).get("ref"), "open": q.get("open") or (m or {}).get("open")}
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
            _r(d["pos"], 2), _r(d["pos1"], 2), _r(d["slope"], 2), _r(d["bw"], 2), _r(d["bwx"], 3), d["edge"], *(_r(x, 1) for x in margin or (None, None)), src, d["brk"], _r(d["oc"], 2), None if d["vol1"] is None else int(round(d["vol1"])), _r(d["chg1"], 2), _r(d["chg5"], 2)]


def _day_of(e: Any, day: str) -> dict[str, Any] | None:
    return next((d for d in e.band["days"] if d["date"] == day), None)


def live_ref(e: Any, q: dict[str, Any], day: str, events: dict[str, Any], prev_day: str) -> tuple[float, float] | None:
    """盤中：回 (今天的參考價＝算漲跌用, 接在昨天日K後面的起點＝算位階、天燈用)；昨天有成交、日K沒到的（接上去會少一根）＝None。prev_day＝day 的前一個交易日。"""
    import flip_live
    import lamp4

    factor = e.factor_between(e.last_date, day)
    base, same = lamp4.base_of(events.get(e.code, ()), e.raw_last, e.last_date, day, factor)
    ref = float(q["ref"]) if q.get("ref") else base or e.raw_last * factor      # 報價沒帶參考價：平常就是昨收，除權息日照事件算（不然缺口會被當成跌破）
    known = same and flip_live.ref_ok(ref, base, 1.0)          # 今天除權息、事件已經有：位階照事件因子算（跟收盤後的日K、K 線圖一樣），漲跌照交易所的參考價
    if e.last_date < prev_day and not (q.get("ref") and (known or flip_live.ref_ok(ref, e.raw_last, factor))):
        return None                                            # 只是昨天沒成交的，參考價會等於最後一根收盤
    return ref, e.raw_last * factor if known else ref


def _rows(book: dict[str, Any], day: str, quotes: dict[str, dict[str, Any]], margin: dict[str, tuple[float | None, float | None]]) -> tuple[list[list[Any]], int, int, int]:
    """day 那天的每一檔。回 (列, 用日K的檔數, 事件對不上不列的檔數, 前一天的日K沒到不列的檔數)。"""
    import flip_live
    import lamp4

    stocks = [(code, e) for code, e in sorted(book["entries"].items()) if lamp4._is_stock(code) and getattr(e, "band", None)]
    done = {code: lamp4._on(e, day) for code, e in stocks if _day_of(e, day)}
    done = {code: x for code, x in done.items() if x is not None}
    events = lamp4.exchange_bases(book, day)
    skip, bases = lamp4._check_refs(flip_live, day, done, events)
    prev_day = previous_trading_day(day).isoformat()
    prev_bar = next((d for d in lamp4._market_days(book) if d < day), prev_day)      # day 的前一個有日K的日子
    rows, bars, behind = [], 0, 0
    for code, e in stocks:
        x = done.get(code)
        if x is not None:
            if code in skip:
                continue
            factor = e.factor_between(x.prev_date, day)
            ref = bases.get(code) or (x.raw_prev * factor if x.raw_prev else None)
            d, q_ref = _day_of(e, day), (quotes.get(code) or {}).get("ref")
            if d["brk"] and q_ref and x.raw_prev:              # 手上還有那天的報價：參考價對不上＝除權息、減資還沒補進來，或前一天的日K沒到 → 箱子是錯的，不說它突破
                base, same = lamp4.base_of(events.get(code, ()), x.raw_prev, x.prev_date, day, factor)
                if not flip_live.ref_ok(float(q_ref), x.raw_prev, factor) and not (same and flip_live.ref_ok(float(q_ref), base, 1.0)):
                    d = {**d, "brk": None}
            elif d["brk"] and x.prev_date < prev_bar:          # 那天的報價已經不在手上（隔天、重新啟動）：前一天沒有日K就分不出是沒成交還是沒到，不說它突破
                d = {**d, "brk": None}
            rows.append(_row(code, e.name or "", x.raw_last, ref, d, margin.get(code), "k"))
            bars += 1
            continue
        q = quotes.get(code)
        if q is None or e.last_date >= day:
            continue
        pair = live_ref(e, q, day, events, prev_day)
        if pair is None:
            behind += 1
            continue
        ref, start = pair
        d = live_day(e.band["seed"], e.raw_last, q["price"], start, q["volume"], q.get("open"))
        if d["brk"] and q.get("mid"):                          # 價格是委買委賣取中間的：要買的（跌破看要賣的）那一邊也過了才算
            sure = q["mid"][0 if d["brk"][0] > 0 else 1]
            if not live_day(e.band["seed"], e.raw_last, sure, start, q["volume"])["brk"]:
                d["brk"] = None
        rows.append(_row(code, e.name or "", q["price"], ref, d, margin.get(code), q["src"]))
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
