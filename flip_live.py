"""翻轉直線・自選股盤中提醒（2026-12-12 使用者：日K上的翻轉直線今天那根出現就提醒，只提醒自選股）。

翻轉直線＝K 線圖蔡老師版／綜合版日K上的紅、綠直線（flip_line.py 是圖上那段程式的 Python 版，逐根一樣）：
  紅：長線翻轉燈翻多（flipUp）、首次天燈（firstUp）；綠：長線翻轉燈翻空（flipDn）、首次地燈（firstDn）。

做法（跟最小阻力線日線盤中提醒 mrl_daily_live.py 同一套）：
  - 收盤後（日K進來、除權息事件有變）每檔拿最近 365 根還原日K（跟圖一模一樣：/api/hub/bars1d?limit=365&adjusted=1 那條還原路徑）
    走一遍，留下狀態（book）。開盤前 08:30～08:59 再重建一次；重開機在盤中也會先建好。
  - 盤中：最小阻力線每 30 秒問一次報價，同一份報價分給這裡（mrl_daily_live.add_quote_listener）；那份沒有的股票只看後端本來就訂著的逐筆報價。
    **不為翻轉直線多問永豐任何一次**。把今天的K棒接在狀態後面算一根，有直線就記（一檔一種一天一筆），
    這一輪還在＝live、本來有現在沒了＝gone（之後還可能回來）。同時數全市場流動股現在幾檔翻綠、幾檔翻紅。
  - 除權息日：今天的參考價要等於 昨天收盤×今天的事件因子（差不到一個升降單位；事件表還沒載入今天的除權息就對不上）；對不上的不算、
    也不算進全市場檔數——不然還原過的歷史接上沒還原的今天，會憑空多出一根綠線。
  - 盤中每 10 分鐘看一次日K／事件表：昨天的日K晚到（上櫃、隔天早上的量補正）或除權息事件補進來，只重建有變的那幾檔。
  - 收盤後官方日K進來重建 book 時，拿 365 根到那天的結果確認：還在＝confirmed、沒了＝vanished、盤中沒看到但收盤有＝close
    （首次天燈要量比昨天大，盤中累計量比官方全天量少一點，常常要等官方日K才出現）。之後日K再變（上櫃晚到、量換大）只重建變了的。
    16:30 後收集器重抓過最終成交量（含盤後定價、鉅額）再確認一次＝closeFinal（網頁看到這個才停止問）。
  - 最小阻力線的執行緒只把報價交過來（不在它的執行緒裡算、寫資料庫），這裡自己的執行緒算。

給網頁：/api/hub/flip-signals（persistent_app.py）。翻轉直線只是資訊：回測紅線跟一般多頭排列的股票差不多，不是買進訊號；
綠線常常是全市場一起跌（那種日子之後平均反彈），所以一定要跟「今天全市場（流動股）幾檔翻綠」一起看。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import band_board
import flip_line as fl
import lamp4
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.flip_live")
TW_TZ = timezone(timedelta(hours=8))
WINDOW = fl.WINDOW                 # 365 根（跟圖一樣）
RECENT_DAYS = 10                   # 最近 10 個有日K的交易日有K棒的股票才建（含 ETF：自選股可能有）
LOOP_SECONDS = 60                  # 背景執行緒多久醒一次
CHECK_SECONDS = 600                # 收盤後多久看一次日K／事件表有沒有變
SHARED_STALE_SECONDS = 90          # 盤中這麼久沒收到最小阻力線那份報價，就自己只用逐筆報價算
KEEP_DAYS = 20
QUIET_MAX = 10                     # 回測：當天流動股翻綠 ≤ 10 檔＝個股自己弱（不是全市場一起跌）
COVER_MIN = 0.9                    # 這一輪有報價（算得出來）的流動股要到九成，全市場檔數才算數；不到＝partial（網頁不下判斷）
COUNT_HOLD_MS = 3 * 60 * 1000      # 報價不齊的那一輪：3 分鐘內有過齊的，就先沿用那次的檔數（偶爾一輪 Snapshot 失敗不要跳來跳去）
FINAL_META = "final_refresh:{}:evening"   # official_daily_bars：那天 16:30 後重抓過最終成交量（盤後定價、鉅額）
LIQ_MIN_PRICE = 10.0               # 流動股（跟回測一樣）：收盤 ≥ 10、20 日均成交值 ≥ 5000 萬（stock_models.PULLBACK_MIN_VALUE）、
LIQ_MIN_VALUE = 50_000_000         #   至少 60 根日K、四碼不是 00 開頭（不含 ETF）
LIQ_MIN_BARS = 60
START, END = (9, 0), (13, 31)      # 盤中（跟 mrl_daily_live 一樣）
PRE_OPEN = ((8, 30), (8, 59))      # 開盤前重建一次（隔天早上的量補正、除權息事件）
COMPLETE_RATIO = 0.9               # 那天的日K檔數到前一天的九成＝上市、上櫃都進來了
BUILD_CHUNK = 50                   # 建 book 每幾檔停一下，讓盤中的請求先跑
BUILD_PAUSE = 0.005
CACHE_SECONDS = 5                  # API 回應快取

_table_ready = False
_lock = threading.RLock()          # _book、_day、_status
_poll_lock = threading.RLock()     # 一次只跑一輪（共享報價、只用逐筆、收盤確認）
_build_lock = threading.Lock()     # 同時只建一次
_wake = threading.Event()
_book: dict[str, Any] | None = None
_day: dict[str, Any] = {"date": None, "rows": {}, "payload": {}}
_status: dict[str, Any] = {"running": False, "enabled": True, "lastPoll": None, "lastError": None, "lastBuild": None,
                           "lastSharedAt": 0.0, "lastConfirm": None}
_api_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}


def enabled() -> bool:
    return os.getenv("HANSTOCK_FLIP_LIVE_ENABLED", "1").strip().lower() not in ("0", "false", "off", "no")


def _now() -> datetime:
    return datetime.now(TW_TZ)


def _pos(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < float("inf") else None


def _r(x: float | None, nd: int = 4) -> float | None:
    return None if x is None else round(float(x), nd)


def _tick(price: float, etf: bool = False) -> float:
    """證交所升降單位（ETF：50 元以下 0.01、以上 0.05）。"""
    if etf:
        return 0.01 if price < 50 else 0.05
    for top, t in ((10, 0.01), (50, 0.05), (100, 0.1), (500, 0.5), (1000, 1.0)):
        if price < top:
            return t
    return 5.0


def ref_ok(ref: float, base: float, factor: float, etf: bool = False) -> bool:
    """今天的參考價 ref 是不是等於 base（前一根收盤）× factor（中間的還原事件）。
    事件表的除權息參考價沒有照升降單位進位（例如 33.69），報價的參考價（現價−漲跌、開盤競價基準）有，
    所以差不到一個升降單位就算對（不知道是四捨五入還是捨去）。事件沒載入時 factor＝1：參考價跟昨收都在升降單位上，
    只要不一樣就至少差一個升降單位 → 對不上（除息不到半個升降單位、參考價跟昨收一樣的認不出來，也憑空造不出 0.5% 的跌破）。"""
    exp = base * factor
    if not (exp > 0):
        return False
    return abs(round(ref, 4) - round(exp, 4)) < _tick(exp, etf) * (1 - 1e-6)


# ------------------------------------------------------------------ 每檔的狀態（book）

@dataclass
class Entry:
    code: str
    state: fl.State                    # 365 根還原日K走完的狀態
    has_vol: bool
    last_date: str                     # 這檔最後一根日K
    prev_date: str | None              # 倒數第二根
    raw_last: float                    # 最後一根沒還原的收盤（今天參考價要跟它比）
    events: tuple                      # 這檔全部還原事件 ((日期, 因子), …) 舊到新
    liquid: bool
    uptrend: bool                      # 20 日均線 > 60 日均線（還原收盤）
    name: str
    last: dict                         # 最後一根的結果（kind／line／dir…，還原價）
    prev_line: float | None            # 倒數第二根的副圖線（還原價）
    raw_prev: float | None = None      # 倒數第二根沒還原的收盤（收盤確認時再對一次參考價）
    last_bar: tuple = ()               # 最後一根沒還原的 (開, 高, 低, 收, 量)：日K表那天那根變了（晚到、量補正）才重建
    lamp: dict | None = None           # 四組天燈（lamp4.summarize：最後一根幾盞、上一次幾盞、連續幾根、四組各在哪一邊；back＝前一、兩個交易日的）；算不出來＝None
    v20: float | None = None           # 最近 20 根的平均成交量（張）；不到 20 根＝None
    band: dict | None = None           # 位階、月斜、均量比（band_board.summarize：最後三根各一份＋盤中接今天要用的）；不到 20 根＝None

    def factor_after(self, day: str) -> float:
        """day 那天的價格要乘的還原因子：day 之後（不含）的事件連乘（通常是 1；一個月內要除權息的股票才不是）。"""
        f = 1.0
        for d, x in self.events:
            if d > day:
                f *= x
        return f

    def factor_between(self, after: str | None, upto: str) -> float:
        """after（不含）到 upto（含）之間的事件連乘＝upto 那天的參考價 ÷ after 那天的收盤 應該等於多少。"""
        f = 1.0
        for d, x in self.events:
            if (after is None or d > after) and d <= upto:
                f *= x
        return f


def _ma(values: list[float], n: int) -> float | None:
    return sum(values[-n:]) / n if len(values) >= n else None


def _liquid(code: str, raw: list[dict[str, Any]]) -> bool:
    """跟回測一樣的流動股（fl/bt prep.py：basic_ok 且 20 日均成交值 ≥ 5000 萬；event.py 要有 60 日均線）。用沒還原的價、量（張）。"""
    if not (len(code) == 4 and code.isdigit() and not code.startswith("00")) or len(raw) < LIQ_MIN_BARS:
        return False
    if raw[-1]["close"] < LIQ_MIN_PRICE:
        return False
    tail = raw[-20:]
    return sum(b["close"] * b["volume"] * 1000 for b in tail) / 20 >= LIQ_MIN_VALUE


def make_entry(code: str, raw: list[dict[str, Any]], events: Iterable[tuple[str, float]], name: str = "") -> Entry | None:
    """raw＝這檔最近 365 根沒還原日K（舊到新，load_daily_bars 的格式）。"""
    from daily_bars_store import adjust_daily_bar_dicts

    if not raw:
        return None
    ev = tuple(sorted(events))
    adjusted, _used = adjust_daily_bar_dicts(code, raw, events=list(ev))
    hv = fl.has_volume(adjusted)
    st = fl.State()
    prev, last = None, None
    for b in adjusted:
        prev, last = last, fl.advance(st, b, hv)
    closes = [b["close"] for b in adjusted]
    m20, m60 = _ma(closes, 20), _ma(closes, 60)
    try:
        lamp = lamp4.summarize(adjusted, raw)
    except Exception:  # noqa: BLE001  # 天燈算不出來不能讓翻轉直線那檔跟著不見
        logger.warning("四組天燈：%s 算不出來", code, exc_info=True)
        lamp = None
    try:
        band = band_board.summarize(adjusted, raw)
    except Exception:  # noqa: BLE001
        logger.warning("位階：%s 算不出來", code, exc_info=True)
        band = None
    b = raw[-1]
    return Entry(code=code, state=st, has_vol=hv, last_date=str(b["ts"])[:10],
                 prev_date=str(raw[-2]["ts"])[:10] if len(raw) > 1 else None, raw_last=float(b["close"]), events=ev,
                 liquid=_liquid(code, raw), uptrend=bool(m20 is not None and m60 is not None and m20 > m60), name=name,
                 last=last or {}, prev_line=(prev or {}).get("line"), raw_prev=float(raw[-2]["close"]) if len(raw) > 1 else None,
                 last_bar=_bar_tuple(b), lamp=lamp, v20=sum(x["volume"] for x in raw[-20:]) / 20 if len(raw) >= 20 else None, band=band)


def _bar_tuple(b: dict[str, Any]) -> tuple:
    return (b["open"], b["high"], b["low"], b["close"], b["volume"])


def _rows_to_bars(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """跟 daily_bars_store.load_daily_bars 一樣的格式（舊到新）。"""
    return [{"ts": r["bar_time"], "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
             "close": float(r["close"]), "volume": int(r["volume"])} for r in reversed(list(rows))]


def _load_events(codes: list[str]) -> dict[str, list[tuple[str, float]]]:
    """全部股票的還原事件一次讀好：分割減資＋除權息（含除權），跟 adjust_daily_bar_dicts 自己讀的一樣。"""
    import dividend_adjust
    import price_adjust

    pa = price_adjust.load_events(codes)
    dv = dividend_adjust.load_events(codes, include_rights=True)
    return {c: sorted(list(pa.get(c, [])) + list(dv.get(c, []))) for c in codes}


def _names() -> Callable[[str], str]:
    try:
        from mrl_intraday import _db_name

        return _db_name
    except Exception:  # noqa: BLE001
        return lambda code: ""


def _events_key() -> str:
    import dividend_adjust
    import price_adjust

    initialize_database()
    with get_connection() as connection:
        dividend_adjust._schema(connection)
        row = connection.execute("SELECT COUNT(*) AS n, MAX(updated_at) AS t FROM dividend_events").fetchone()
    return f"{int(row['n'] or 0)}:{row['t'] or ''}|{price_adjust.events_version()}"


def _final_refreshed(d: str) -> bool:
    """收集器（official_daily_bars）那天 16:30 後重抓最終成交量做完了沒（先寫日K、再記這個）。"""
    if not d:
        return False
    try:
        with get_connection() as connection:
            row = connection.execute("SELECT 1 FROM official_daily_bars_meta WHERE key = ?", (FINAL_META.format(d),)).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001  # 表還沒建（測試、新資料庫）＝還沒做
        return False


def _latest_bar_date() -> str:
    initialize_database()
    with get_connection() as connection:
        row = connection.execute("SELECT substr(MAX(bar_time), 1, 10) AS d FROM bars_1d").fetchone()
    return str(row["d"]) if row and row["d"] else ""


def book_key(d: str | None = None) -> str:
    """日K或事件表有沒有變：日期（沒給＝最新那天）｜那天幾檔｜那天總量｜那天收盤合計｜最終量重抓過沒｜除權息事件｜分割減資事件。
    最終量那個先讀：讀到「做完了」，之後讀的日K一定已經是最終的（收集器先寫日K、再記做完）。"""
    d = d or _latest_bar_date()
    fin = int(_final_refreshed(d))
    n, v, c = 0, 0, 0.0
    if d:
        with get_connection() as connection:
            agg = connection.execute("SELECT COUNT(*) AS n, SUM(volume) AS v, TOTAL(close) AS c FROM bars_1d WHERE bar_time >= ? AND bar_time < ?",
                                     (d, d + "z")).fetchone()
        n, v, c = int(agg["n"] or 0), int(agg["v"] or 0), float(agg["c"] or 0)
    return f"{d}|{n}|{v}|{c:.4f}|{fin}|{_events_key()}"


def _key_parts(key: str) -> tuple[str, bool, str]:
    """(日期, 最終量重抓過沒, 事件那段)。"""
    p = key.split("|", 5)
    return p[0], p[4] == "1", p[5]


def build(*, codes: list[str] | None = None, before: str | None = None, pause: float = BUILD_PAUSE) -> dict[str, Any] | None:
    """建 book：最近 RECENT_DAYS 個交易日有日K的每一檔，各拿最近 365 根還原日K走一遍。回 {asOf, key, entries, …}；日K是空的回 None。
    before＝只用這天以前的日K（盤中重建：book 一定停在昨天，今天的K棒接在後面）。"""
    from daily_bars_store import recent_bar_dates

    started = time.monotonic()
    dates = recent_bar_dates(RECENT_DAYS, before=before)
    if not dates:
        return None
    as_of, since = dates[0], dates[-1]
    key = book_key(as_of)                                   # 先記 key 再讀日K：中間進來的，下一次比 key 就會再補
    upper = before or "\uffff"
    with get_connection() as connection:
        if codes is None:
            codes = sorted({str(r[0]).strip().upper() for r in connection.execute(
                "SELECT DISTINCT stock_code FROM bars_1d WHERE bar_time >= ? AND bar_time < ?", (since, upper))})
    events = _load_events(codes)
    name_of = _names()
    entries: dict[str, Entry] = {}
    with get_connection() as connection:
        for k, code in enumerate(codes):
            if pause and k and k % BUILD_CHUNK == 0:
                time.sleep(pause)
            rows = fetch_rows(
                connection,
                "SELECT bar_time, open, high, low, close, volume FROM bars_1d WHERE stock_code = ? AND bar_time < ? ORDER BY bar_time DESC LIMIT ?",
                (code, upper, WINDOW))
            try:
                e = make_entry(code, _rows_to_bars(rows), events.get(code, []), name_of(code) or "")
            except Exception:  # noqa: BLE001
                logger.warning("翻轉直線：%s 建狀態失敗", code, exc_info=True)
                continue
            if e is not None:
                entries[code] = e
    _d, final, ev_key = _key_parts(key)
    return {"asOf": as_of, "before": before, "key": key, "evKey": ev_key, "final": final, "entries": entries,
            "builtAt": _now().isoformat(timespec="seconds"), "seconds": round(time.monotonic() - started, 1), "codes": len(entries),
            "liquid": sum(1 for e in entries.values() if e.liquid)}


def rebuild(reason: str = "", before: str | None = None) -> dict[str, Any] | None:
    """建一份新的 book 換上去（同時只建一次）；建好了就回新的。"""
    global _book
    if not _build_lock.acquire(blocking=False):
        return None
    try:
        book = build(before=before)
        if book is not None:
            with _lock:
                _book = book
                _status["lastBuild"] = {"at": book["builtAt"], "asOf": book["asOf"], "codes": book["codes"], "seconds": book["seconds"], "reason": reason}
            logger.info("翻轉直線：建好 %s 檔（%s，%.1f 秒，%s）", book["codes"], book["asOf"], book["seconds"], reason)
        return book
    finally:
        _build_lock.release()


def refresh_changed(book: dict[str, Any] | None = None) -> list[str]:
    """book 那天（asOf）的日K或事件表有變：只重建變了的股票（一檔幾毫秒），book 其他不動，換上新的 key。
    會重建的：那天的K棒晚到（上櫃、隔天早上的量補正晚於 08:30）或換過（收盤後量換大）、那天才有K棒的新股票、還原事件不一樣的。
    那天本來就沒有K棒的（暫停交易）不動。回重建了哪幾檔。"""
    global _book
    book = book or _book
    if book is None:
        return []
    as_of = book["asOf"]
    key = book_key(as_of)                                   # 先記 key 再讀
    if key == book.get("key"):
        return []
    _d, final, ev_key = _key_parts(key)
    with get_connection() as connection:
        day_bars = {str(r["stock_code"]).strip().upper(): (float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), int(r["volume"]))
                    for r in fetch_rows(connection, "SELECT stock_code, open, high, low, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ?",
                                                (as_of, as_of + "z"))}
    entries = dict(book["entries"])
    changed = {c for c, b in day_bars.items() if c not in entries or entries[c].last_date != as_of or entries[c].last_bar != b}
    if ev_key != book.get("evKey"):
        events = _load_events(sorted(set(entries) | changed))
        changed |= {c for c, e in entries.items() if tuple(events.get(c, [])) != e.events}
    else:
        events = _load_events(sorted(changed)) if changed else {}
    if changed:
        name_of = _names()
        with get_connection() as connection:
            for code in sorted(changed):
                rows = fetch_rows(
                    connection,
                    "SELECT bar_time, open, high, low, close, volume FROM bars_1d WHERE stock_code = ? AND bar_time < ? ORDER BY bar_time DESC LIMIT ?",
                    (code, as_of + "z", WINDOW))
                old = entries.get(code)
                try:
                    e = make_entry(code, _rows_to_bars(rows), events.get(code, []), (old.name if old else "") or name_of(code) or "")
                except Exception:  # noqa: BLE001
                    logger.warning("翻轉直線：%s 重建狀態失敗", code, exc_info=True)
                    continue
                if e is not None:
                    entries[code] = e
    new = dict(book, entries=entries, key=key, evKey=ev_key, final=final, codes=len(entries), liquid=sum(1 for e in entries.values() if e.liquid))
    with _lock:
        if _book is book:
            _book = new
    if changed:
        logger.info("翻轉直線：%s 的日K／除權息事件有變，重建 %d 檔", as_of, len(changed))
    return sorted(changed)


refresh_changed_events = refresh_changed                    # 舊名字（盤中除權息事件補進來）


# ------------------------------------------------------------------ 存、讀

def _schema() -> None:
    global _table_ready
    if _table_ready:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS flip_line_signals (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
                first_ts INTEGER, last_ts INTEGER, price REAL, line REAL, prev_line REAL, level REAL,
                market_green INTEGER, market_red INTEGER, live INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                close_price REAL, close_line REAL, liquid INTEGER, uptrend INTEGER, name TEXT,
                created_at TEXT, updated_at TEXT,
                PRIMARY KEY (trade_date, code, kind)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_flip_line_date ON flip_line_signals (trade_date, first_ts)")
        connection.execute("CREATE TABLE IF NOT EXISTS flip_line_days (trade_date TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL)")
    _table_ready = True


_COLS = ("trade_date", "code", "kind", "first_ts", "last_ts", "price", "line", "prev_line", "level", "market_green", "market_red", "live",
         "status", "close_price", "close_line", "liquid", "uptrend", "name", "created_at", "updated_at")


def _load_rows(trade_date: str) -> dict[tuple[str, str], dict[str, Any]]:
    _schema()
    with get_connection() as connection:
        rows = connection.execute(f"SELECT {', '.join(_COLS)} FROM flip_line_signals WHERE trade_date = ?", (trade_date,)).fetchall()
    return {(r["code"], r["kind"]): {c: r[c] for c in _COLS} for r in rows}


def _load_payload(trade_date: str) -> dict[str, Any]:
    _schema()
    with get_connection() as connection:
        row = connection.execute("SELECT payload FROM flip_line_days WHERE trade_date = ?", (trade_date,)).fetchone()
    try:
        return json.loads(row["payload"]) if row else {}
    except (TypeError, ValueError):
        return {}


def _save(trade_date: str, rows: Iterable[dict[str, Any]], payload: dict[str, Any] | None, at: datetime | None = None) -> None:
    _schema()
    now = (at or _now()).isoformat(timespec="seconds")
    data = []
    for r in rows:
        r["updated_at"] = now
        r.setdefault("created_at", now)
        data.append(tuple(r.get(c) for c in _COLS))
    with get_connection() as connection:
        if data:
            connection.executemany(
                f"INSERT OR REPLACE INTO flip_line_signals ({', '.join(_COLS)}) VALUES ({', '.join('?' for _ in _COLS)})", data)
        if payload is not None:
            connection.execute(
                "INSERT INTO flip_line_days (trade_date, payload, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(trade_date) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
                (trade_date, json.dumps(payload, ensure_ascii=False), now))
    _api_cache.clear()


def prune(keep_days: int = KEEP_DAYS) -> int:
    _schema()
    cutoff = (_now().date() - timedelta(days=keep_days)).isoformat()
    with get_connection() as connection:
        n = int(connection.execute("DELETE FROM flip_line_signals WHERE trade_date < ?", (cutoff,)).rowcount or 0)
        connection.execute("DELETE FROM flip_line_days WHERE trade_date < ?", (cutoff,))
    return n


def _day_state(day: str) -> dict[str, Any]:
    """今天的列、全市場數字放記憶體；換日（或重開機）第一輪先從資料庫讀回來，重開機不會漏。"""
    with _lock:
        if _day["date"] != day:
            _day.update({"date": day, "rows": _load_rows(day), "payload": _load_payload(day)})
        return _day


# ------------------------------------------------------------------ 盤中

_expected: dict[str, Any] = {"day": None, "at": 0.0, "asOf": None}


def expected_as_of(day: str) -> str | None:
    """今天盤中 book 該用到哪一天：全市場日K裡今天以前最新的那天（10 分鐘重查一次）。"""
    if _expected["day"] != day or time.monotonic() - _expected["at"] > CHECK_SECONDS or _expected["asOf"] is None:
        from daily_bars_store import latest_daily_trade_date_before

        _expected.update({"day": day, "at": time.monotonic(), "asOf": latest_daily_trade_date_before(day)})
    return _expected["asOf"]


def today_bar(quote: dict[str, Any], factor: float = 1.0) -> dict[str, Any] | None:
    """即時報價 → 今天的K棒；factor≠1（一個月內要除權息、歷史整段乘過那個因子）就跟 price_adjust.adjust_bars 一樣乘上去。"""
    price = _pos(quote.get("price"))
    if price is None:
        return None
    o = _pos(quote.get("open")) or price
    h = _pos(quote.get("high")) or price
    lo = _pos(quote.get("low")) or price
    v = quote.get("volume") or 0
    try:
        v = float(v)
    except (TypeError, ValueError):
        v = 0.0
    if factor == 1.0:
        return {"open": o, "high": h, "low": lo, "close": price, "volume": v}
    return {"open": round(o * factor, 4), "high": round(h * factor, 4), "low": round(lo * factor, 4), "close": round(price * factor, 4),
            "volume": int(round(v / factor))}


def _tick_quotes(codes: list[str], day: str) -> dict[str, dict[str, Any]]:
    """後端本來就訂著的逐筆報價（只讀記憶體，不問永豐）。"""
    if not codes:
        return {}
    from mrl_daily_live import _tick_quotes as ticks

    return ticks(codes, day)


def on_quotes(day: str, now: datetime, quotes: dict[str, dict[str, Any]], source: str = "shared", *,
              extra: Callable[[list[str], str], dict[str, dict[str, Any]]] | None = None) -> dict[str, Any] | None:
    """一輪：quotes＝最小阻力線這一輪拿到的報價（不會被改）；其他 book 裡的股票只看逐筆報價（extra 是給測試換的）。
    回這一輪的摘要；book 還沒好或不是今天該用的回 None（叫背景執行緒去建）。"""
    book = _book
    if book is None:
        _wake.set()
        with _lock:
            _status["lastPoll"] = {"at": now.isoformat(timespec="seconds"), "skipped": "noBook", "source": source}
        return None
    want = expected_as_of(day)
    if book["asOf"] != want:
        _wake.set()
        with _lock:
            _status["lastPoll"] = {"at": now.isoformat(timespec="seconds"), "skipped": "staleBook", "bookAsOf": book["asOf"], "want": want, "source": source}
        return None
    with _poll_lock:
        started = time.monotonic()
        ds = _day_state(day)
        rows: dict[tuple[str, str], dict[str, Any]] = ds["rows"]
        payload: dict[str, Any] = ds["payload"]
        entries: dict[str, Entry] = book["entries"]
        rest = [c for c in entries if c not in quotes]
        more = (extra or _tick_quotes)(rest, day) if rest else {}
        ts = int(now.timestamp() * 1000)
        mismatch: dict[str, Any] = dict(payload.get("refMismatch") or {})
        no_ref: list[str] = []
        evaluated: set[str] = set()
        present: dict[str, tuple[str, dict[str, Any], float, float]] = {}
        liquid_quoted = green = red = 0
        for code, e in entries.items():
            q = quotes.get(code) or more.get(code)
            if not q:
                continue
            price = _pos(q.get("price"))
            if price is None:
                continue
            ref = _pos(q.get("ref"))
            if ref is None:                      # 參考價不知道：認不出除權息日，寧可不算
                no_ref.append(code)
                continue
            if not ref_ok(ref, e.raw_last, e.factor_between(e.last_date, day), code.startswith("00")):
                mismatch[code] = {"ref": round(ref, 4), "base": e.raw_last, "baseDate": e.last_date}   # 收盤確認時再拿官方前一根對一次
                continue
            mismatch.pop(code, None)
            f = e.factor_after(day)
            bar = today_bar(q, f)
            p = fl.peek(e.state, e.has_vol, bar) if bar else None
            if p is None:
                continue
            evaluated.add(code)
            if e.liquid:
                liquid_quoted += 1
            if p["kind"]:
                present[code] = (p["kind"], p, price, f)
                if e.liquid:
                    green += p["color"] == "green"
                    red += p["color"] == "red"
        # 全市場（流動股）檔數：這一輪有報價（算得出來）的流動股要到九成才算數。不到（只剩逐筆、Snapshot 這輪失敗、很多檔除權息對不上）：
        # 3 分鐘內有過齊的就先沿用那次的；沒有就照這一輪的寫、標 partial（網頁寫「有報價 N／M 檔」、不下「少數幾檔／大盤一起跌」的判斷）
        liquid_total = int(book.get("liquid") or 0)
        full = bool(liquid_total) and liquid_quoted >= COVER_MIN * liquid_total
        last_full = 0 if payload.get("partial") else int(payload.get("countTs") or 0)
        if full or not last_full or ts - last_full > COUNT_HOLD_MS:
            payload.update({"liquidQuoted": liquid_quoted, "greenNow": green, "redNow": red, "countTs": ts, "partial": not full, "countSource": source})
        mg, mr = int(payload.get("greenNow") or 0), int(payload.get("redNow") or 0)
        changed: list[dict[str, Any]] = []
        for code, (kind, p, price, f) in present.items():
            e = entries[code]
            r = rows.get((code, kind))
            if r is None:
                r = {"trade_date": day, "code": code, "kind": kind, "first_ts": ts, "last_ts": ts, "price": round(price, 4),
                     "line": _r(p["line"] / f if p["line"] is not None else None),
                     "prev_line": _r(p["prevLine"] / f if p["prevLine"] is not None else None),
                     "level": _r(p["level"] / f if p["level"] is not None else None),
                     "market_green": mg, "market_red": mr, "live": 1, "status": "live", "close_price": None, "close_line": None,
                     "liquid": int(e.liquid), "uptrend": int(e.uptrend), "name": e.name or ""}
                rows[(code, kind)] = r
            else:
                r.update({"last_ts": ts, "live": 1, "status": "live"})
            changed.append(r)
        for (code, kind), r in rows.items():
            if code in evaluated and r["live"] and present.get(code, ("",))[0] != kind:
                r.update({"live": 0, "status": "gone"})
                changed.append(r)
        payload.update({
            "bookAsOf": book["asOf"], "liquid": liquid_total,
            "greenPeak": max(int(payload.get("greenPeak") or 0), green), "redPeak": max(int(payload.get("redPeak") or 0), red),
            "lastPollTs": ts, "source": source, "quoted": len(evaluated), "pollLiquidQuoted": liquid_quoted, "refMismatch": mismatch, "noRef": len(no_ref),
        })
        _save(day, changed, payload, now)
        summary = {"at": now.isoformat(timespec="seconds"), "source": source, "quoted": len(evaluated), "lines": len(present),
                   "greenNow": green, "redNow": red, "liquidQuoted": liquid_quoted, "partial": not full, "refMismatch": len(mismatch), "noRef": len(no_ref),
                   "seconds": round(time.monotonic() - started, 3)}
        with _lock:
            _status["lastPoll"] = summary
        return summary


_pending: dict[str, Any] = {"item": None}               # 最小阻力線最新一輪交過來、還沒算的報價（只留最新一份）


def _on_shared_quotes(day: str, now: datetime, quotes: dict[str, dict[str, Any]]) -> None:
    """mrl_daily_live 每輪拿到報價就叫這個（在它的執行緒裡）：只把報價交過來、叫醒這裡的執行緒，
    算、寫資料庫都在這裡的執行緒做——資料庫忙的時候也不會拖慢最小阻力線自己的提醒。"""
    with _lock:
        _status["lastSharedAt"] = time.monotonic()
        _pending["item"] = (day, now, dict(quotes))
    _wake.set()


def drain_shared() -> dict[str, Any] | None:
    """算最小阻力線交過來的最新一份報價（背景執行緒每次醒來先做）；沒有就回 None。"""
    with _lock:
        item, _pending["item"] = _pending["item"], None
    if item is None:
        return None
    return on_quotes(item[0], item[1], item[2], source="shared")


# ------------------------------------------------------------------ 收盤確認

def _day_counts(trade_date: str) -> tuple[int, int]:
    """(那天的日K檔數, 前一個有日K的交易日檔數)。"""
    since = (date.fromisoformat(trade_date) - timedelta(days=14)).isoformat()
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT substr(bar_time, 1, 10) AS d, COUNT(*) AS n FROM bars_1d WHERE bar_time >= ? AND bar_time < ? GROUP BY d ORDER BY d DESC",
            (since, trade_date + "z")).fetchall()
    counts = {str(r["d"]): int(r["n"]) for r in rows}
    prev = next((n for d, n in sorted(counts.items(), reverse=True) if d < trade_date), 0)
    return counts.get(trade_date, 0), prev


def _mismatch_still(m: Any, e: Entry, trade_date: str) -> bool:
    """盤中參考價對不上的那檔，拿現在的 book（官方前一根收盤、現在的事件表）再對一次：還是對不上＝事件到現在還沒補（或資料錯），
    那天的線不算；對得上（事件後來補了、或盤中是前一根日K晚到）＝照常確認。"""
    if isinstance(m, dict):
        ref = _pos(m.get("ref"))
    else:                                                    # 舊格式：參考價÷昨收
        ref = _pos(m) * e.raw_prev if _pos(m) and e.raw_prev else None
    if ref is None or not e.raw_prev:
        return True
    return not ref_ok(ref, e.raw_prev, e.factor_between(e.prev_date, trade_date), e.code.startswith("00"))


def confirm(trade_date: str, book: dict[str, Any] | None = None, now: datetime | None = None) -> dict[str, Any] | None:
    """官方日K進來以後：book（365 根到 trade_date）每檔最後一根的直線＝那天晚上圖上畫的。
    盤中記過、收盤還在＝confirmed；收盤沒了＝vanished；盤中沒記到、收盤有＝close（first_ts 空）。
    盤中參考價對不上、事件到現在還沒補的＝unchecked（不算進檔數）。重跑幾次都一樣（日K再變、16:30 最終量、隔天早上量補正後會再跑）。
    closeComplete＝上市、上櫃的日K都進來了；closeFinal＝而且是 16:30 後重抓過的最終成交量（首次天燈看量，早一點的量少了盤後定價、鉅額）。"""
    book = book or _book
    if book is None or book["asOf"] != trade_date:
        return None
    now = now or _now()
    with _poll_lock:
        rows = _load_rows(trade_date)
        payload = _load_payload(trade_date)
        mismatch = payload.get("refMismatch") or {}
        by_code: dict[str, list[dict[str, Any]]] = {}
        for (code, _kind), r in rows.items():
            by_code.setdefault(code, []).append(r)
        changed: list[dict[str, Any]] = []
        new_close: list[dict[str, Any]] = []
        green = red = unchecked = 0
        for code, e in book["entries"].items():
            if e.last_date != trade_date:
                continue
            official = e.last.get("kind") or ""
            if code in mismatch and _mismatch_still(mismatch[code], e, trade_date):
                unchecked += 1
                for r in by_code.get(code, []):
                    if r["status"] != "unchecked":
                        r["status"] = "unchecked"
                        changed.append(r)
                if official and (code, official) not in rows:
                    new_close.append({"trade_date": trade_date, "code": code, "kind": official, "first_ts": None, "last_ts": None,
                                      "price": round(e.raw_last, 4), "line": None, "prev_line": None, "level": None, "live": 0, "status": "unchecked",
                                      "close_price": round(e.raw_last, 4), "close_line": None, "liquid": int(e.liquid), "uptrend": int(e.uptrend),
                                      "name": e.name or ""})
                continue
            f = e.factor_after(trade_date)
            line = e.last.get("line")
            close_line = _r(line / f) if line is not None else None
            for r in by_code.get(code, []):
                if r["kind"] == official:          # 收盤還在（盤中沒記到、收盤才有的維持 close）
                    upd = {"status": "close" if r["first_ts"] is None else "confirmed", "close_price": round(e.raw_last, 4), "close_line": close_line}
                else:                              # 盤中有、收盤沒了（上一次確認有、量補正後沒了的也一樣）
                    upd = {"status": "vanished", "close_price": round(e.raw_last, 4), "close_line": None}
                if any(r.get(k) != v for k, v in upd.items()):
                    r.update(upd)
                    changed.append(r)
            if official and (code, official) not in rows:
                level = e.last.get("level")
                new_close.append({"trade_date": trade_date, "code": code, "kind": official, "first_ts": None, "last_ts": None,
                                  "price": round(e.raw_last, 4), "line": close_line,
                                  "prev_line": _r(e.prev_line / f) if e.prev_line is not None else None,
                                  "level": _r(level / f) if level is not None else None, "live": 0, "status": "close",
                                  "close_price": round(e.raw_last, 4), "close_line": close_line, "liquid": int(e.liquid),
                                  "uptrend": int(e.uptrend), "name": e.name or ""})
            if official and e.liquid:
                green += fl.color(official) == "green"
                red += fl.color(official) == "red"
        for r in new_close:
            r["market_green"], r["market_red"] = green, red
        n_day, n_prev = _day_counts(trade_date)
        complete = bool(n_day and n_day >= n_prev * COMPLETE_RATIO)
        payload.update({"closeGreen": green, "closeRed": red, "closeComplete": complete, "closeFinal": bool(complete and book.get("final")),
                        "closeBars": n_day, "closeUnchecked": unchecked, "confirmedAt": now.isoformat(timespec="seconds"),
                        "closeBookAsOf": book["asOf"], "closeLiquid": book.get("liquid", 0)})
        _save(trade_date, changed + new_close, payload, now)
        with _lock:
            if _day["date"] == trade_date:
                _day["date"] = None            # 下次要用再從資料庫讀
        summary = {"tradeDate": trade_date, "at": now.isoformat(timespec="seconds"), "changed": len(changed), "added": len(new_close),
                   "closeGreen": green, "closeRed": red, "closeComplete": payload["closeComplete"], "closeFinal": payload["closeFinal"],
                   "unchecked": unchecked}
        with _lock:
            _status["lastConfirm"] = summary
        return summary


# ------------------------------------------------------------------ API

PHASE_NOTES = {
    "pre": "還沒開盤：盤中翻轉直線 09:00 開始算。",
    "intraday": "盤中翻轉直線會跟著價格變，收盤前可能消失；以收盤後官方日K確認為準。",
    "closed": "已收盤：「盤中先看到」的是最後一次報價時還在、「剛才出現過」的是收盤前已經不見；官方日K（約 14:00～16:30）進來後再確認。",
    "confirmed": "已用官方日K確認：「收盤確認」＝收盤還在、「收盤消失」＝盤中出現過但收盤沒了、「收盤才出現」＝盤中沒看到、收盤才有；"
                 "16:30 後證交所補上盤後成交量會再確認一次。",
    "idle": "今天沒有交易。",
}
NOTE_TAIL = "翻轉直線只是資訊、不是買賣訊號；綠線要看全市場（流動股）有幾檔一起翻綠。"


def _phase(trade_date: str, now: datetime, payload: dict[str, Any]) -> str:
    today = now.strftime("%Y-%m-%d")
    if payload.get("confirmedAt"):
        return "confirmed"
    if trade_date > today or not is_trading_day(trade_date):
        return "idle"
    if trade_date < today:
        return "closed"
    m = now.hour * 60 + now.minute
    if m < START[0] * 60 + START[1]:
        return "pre"
    if m < END[0] * 60 + END[1]:
        return "intraday"
    return "closed"


def _row_out(r: dict[str, Any]) -> dict[str, Any]:
    first = r.get("first_ts")
    return {
        "code": r["code"], "name": r.get("name") or r["code"], "kind": r["kind"], "color": fl.color(r["kind"]), "label": fl.LABELS.get(r["kind"], r["kind"]),
        "price": r.get("price"), "time": datetime.fromtimestamp(first / 1000, TW_TZ).strftime("%H:%M") if first else None,
        "status": r["status"], "live": bool(r.get("live")), "firstTs": first, "lastTs": r.get("last_ts"),
        "line": r.get("line"), "prevLine": r.get("prev_line"), "level": r.get("level"),
        "marketGreen": r.get("market_green"), "marketRed": r.get("market_red"),
        "closePrice": r.get("close_price"), "closeLine": r.get("close_line"),
        "liquid": bool(r.get("liquid")), "uptrend": bool(r.get("uptrend")), "updatedAt": r.get("updated_at"),
    }


def _when(r: dict[str, Any]) -> int:
    if r.get("first_ts"):
        return int(r["first_ts"])
    try:
        return int(datetime.fromisoformat(str(r.get("created_at"))).timestamp() * 1000)
    except (TypeError, ValueError):
        return 0


def api_payload(trade_date: str | None = None, codes: Iterable[str] | None = None, limit: int = 3000, now: datetime | None = None) -> dict[str, Any]:
    """GET /api/hub/flip-signals 的回應（只讀已存的資料；同一天的整份 5 秒內重用）。"""
    now = now or _now()
    day = str(trade_date or now.strftime("%Y-%m-%d"))[:10]
    key = (day,)
    hit = _api_cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        base = hit[1]
    else:
        _schema()
        with get_connection() as connection:
            rows = connection.execute(f"SELECT {', '.join(_COLS)} FROM flip_line_signals WHERE trade_date = ?", (day,)).fetchall()
            latest = connection.execute("SELECT MAX(trade_date) AS d FROM flip_line_days").fetchone()
        rows = [{c: r[c] for c in _COLS} for r in rows]
        rows.sort(key=lambda r: (_when(r), r["code"]), reverse=True)   # 新的在前；收盤才出現的（沒有盤中時間）照寫進來的時間
        payload = _load_payload(day)
        base = {"rows": [_row_out(r) for r in rows], "payload": payload, "latest": latest["d"] if latest else None}
        if len(_api_cache) > 32:
            _api_cache.clear()
        _api_cache[key] = (time.monotonic(), base)
    payload = base["payload"]
    wanted = {str(c).strip().upper() for c in codes if str(c).strip()} if codes else None
    events = [r for r in base["rows"] if wanted is None or r["code"] in wanted][:max(1, int(limit))]
    mismatch = sorted(c for c in (payload.get("refMismatch") or {}) if wanted is None or c in wanted)
    phase = _phase(day, now, payload)
    last_poll = payload.get("lastPollTs")
    market = {
        "asOf": payload.get("bookAsOf"), "liquid": payload.get("liquid", payload.get("closeLiquid")), "liquidQuoted": payload.get("liquidQuoted"),
        "greenNow": payload.get("greenNow"), "redNow": payload.get("redNow"), "greenPeak": payload.get("greenPeak"), "redPeak": payload.get("redPeak"),
        "greenClose": payload.get("closeGreen"), "redClose": payload.get("closeRed"), "closeComplete": bool(payload.get("closeComplete")),
        "closeFinal": bool(payload.get("closeFinal")), "closeLiquid": payload.get("closeLiquid"), "quietMax": QUIET_MAX, "lastPollTs": last_poll,
        # 全市場檔數那一輪：partial＝有報價的流動股不到九成（網頁不下判斷）；source＝shared（最小阻力線那份）／ticks（只有逐筆）
        "partial": bool(payload.get("partial")), "source": payload.get("countSource") or payload.get("source"), "countTs": payload.get("countTs"),
        "stale": bool(phase == "intraday" and (not last_poll or now.timestamp() * 1000 - last_poll > 3 * 60 * 1000)),
    }
    with _lock:
        book = _book
        status = dict(_status)
    return {
        "status": "ok", "tradeDate": day, "generatedAt": now.isoformat(timespec="seconds"), "phase": phase, "latestDate": base["latest"],
        "counts": {"greenNow": market["greenNow"], "redNow": market["redNow"], "greenFinal": market["greenClose"], "redFinal": market["redClose"],
                   "liquidTotal": market["liquid"], "liquidQuoted": market["liquidQuoted"]},
        "market": market,
        "count": len(events), "events": events, "signals": events,
        "skipped": {"refMismatch": mismatch, "noRef": payload.get("noRef", 0), "unchecked": payload.get("closeUnchecked", 0)},
        "note": PHASE_NOTES[phase] + NOTE_TAIL,
        "engine": {"enabled": status.get("enabled"), "running": status.get("running"), "bookAsOf": book["asOf"] if book else None,
                   "builtAt": book["builtAt"] if book else None, "codes": book["codes"] if book else 0, "lastBuild": status.get("lastBuild"),
                   "lastPoll": status.get("lastPoll"), "lastConfirm": status.get("lastConfirm"), "lastError": status.get("lastError")},
    }


# ------------------------------------------------------------------ 背景執行緒

def _in_window(clock: datetime) -> bool:
    m = clock.hour * 60 + clock.minute
    return START[0] * 60 + START[1] <= m < END[0] * 60 + END[1]


def _in_pre_open(clock: datetime) -> bool:
    m = clock.hour * 60 + clock.minute
    return PRE_OPEN[0][0] * 60 + PRE_OPEN[0][1] <= m <= PRE_OPEN[1][0] * 60 + PRE_OPEN[1][1]


_loop_state: dict[str, Any] = {"checkedAt": 0.0, "pruned": "", "preOpen": "", "evCheckedAt": 0.0}


def tick(now: datetime | None = None) -> str:
    """背景執行緒醒來一次要做的事；回做了什麼（測試、診斷用）。"""
    now = now or _now()
    day = now.strftime("%Y-%m-%d")
    trading = is_trading_day(now)
    in_window = trading and _in_window(now)
    did = []
    if _loop_state["pruned"] != day:
        _loop_state["pruned"] = day
        prune()
    book = _book
    if book is None:                                        # 一開機（或盤中重開機）先建；盤中只用今天以前的日K
        book = rebuild("start", before=day if in_window else None)
        did.append("build")
        if trading and _in_pre_open(now):
            _loop_state["preOpen"] = day                    # 開盤前那段時間開機：剛建好的就是開盤前那份，不用再重建一次
        if book is not None and not in_window:
            confirm(book["asOf"], book, now)
            did.append("confirm")
        _loop_state["checkedAt"] = _loop_state["evCheckedAt"] = time.monotonic()
        return ",".join(did)
    if in_window:
        if book["asOf"] != expected_as_of(day):
            if time.monotonic() - _loop_state["checkedAt"] > CHECK_SECONDS:
                _loop_state["checkedAt"] = time.monotonic()
                if book.get("before") != day or book_key() != book["key"]:   # 昨天的日K早上才整批補進來
                    rebuild("stale", before=day)
                    did.append("build")
        elif time.monotonic() - _loop_state["evCheckedAt"] > CHECK_SECONDS:
            # 每 10 分鐘：昨天那天的日K有幾檔晚到／換過（上櫃晚到、隔天早上的量補正晚於開盤前重建）、除權息事件補進來 → 只重建那幾檔
            _loop_state["evCheckedAt"] = time.monotonic()
            if refresh_changed(book):
                did.append("refresh")
        if drain_shared() is not None:
            did.append("shared")
        with _lock:
            last_shared = _status["lastSharedAt"]
        if time.monotonic() - last_shared > SHARED_STALE_SECONDS:   # 最小阻力線那邊沒在跑（例如選股模型那包沒有）：只用逐筆報價
            if on_quotes(day, now, {}, source="ticks") is not None:
                did.append("ticks")
        return ",".join(did)
    if drain_shared() is not None:                          # 13:30 那一輪剛好在收盤時間過了才算
        did.append("shared")
    force = trading and _in_pre_open(now) and _loop_state["preOpen"] != day
    if force or time.monotonic() - _loop_state["checkedAt"] > CHECK_SECONDS:
        _loop_state["checkedAt"] = time.monotonic()
        if force:
            _loop_state["preOpen"] = day
        if force or book.get("before") or _latest_bar_date() != book["asOf"]:   # 盤中建的（只到昨天）收盤後也換成完整的；新的一天的日K進來
            book = rebuild("preOpen" if force else "changed") or book
            did.append("build")
            confirm(book["asOf"], book, now)
            did.append("confirm")
        else:                                               # 同一天的日K又變了（上櫃晚到、量換大、16:30 最終量）：只重建變了的那幾檔
            old_key = book["key"]
            refresh_changed(book)
            cur = _book
            if cur is not None and cur["key"] != old_key:
                did.append("refresh")
                confirm(cur["asOf"], cur, now)
                did.append("confirm")
    return ",".join(did)


def _loop() -> None:
    while True:
        try:
            tick()
        except Exception as exc:  # noqa: BLE001
            logger.exception("翻轉直線這一輪出錯")
            with _lock:
                _status["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        _wake.wait(LOOP_SECONDS)
        _wake.clear()


def start_flip_live_collector() -> bool:
    """正式站主程式啟動時叫（persistent_app.py）：掛上最小阻力線的報價分享、起背景執行緒（建 book、收盤確認、逐筆備援）。"""
    if not enabled():
        with _lock:
            _status["enabled"] = False
        return False
    with _lock:
        if _status["running"]:
            return False
        _status["running"] = True
        _status["lastSharedAt"] = time.monotonic()          # 開機先等最小阻力線那份，90 秒沒來才自己用逐筆
    from mrl_daily_live import add_quote_listener

    add_quote_listener(_on_shared_quotes)
    threading.Thread(target=_loop, name="flip-live", daemon=True).start()
    return True


def status() -> dict[str, Any]:
    with _lock:
        out = dict(_status)
        book = _book
    out["bookAsOf"] = book["asOf"] if book else None
    out["codes"] = book["codes"] if book else 0
    return out
