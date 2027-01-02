"""休市日（週末、國定假日）與交易日 08:45 前，全站改顯示上一個交易日收盤。

使用者 2026-10-04（週日）：TWSE 公開查詢 API 在週末跑測試盤時會回測試用的假價（鴻海 276 漲停、
好幾檔成交價 0），tw-groups 首頁跟盤中333／刀劍空／醞釀發動的即時判斷全部跟著亂掉。這裡告訴 worker
「現在該不該顯示上一個交易日收盤」（held），並附上族群成員（含股期標的清單）最新一個交易日的日K
收盤／漲跌／成交量，worker 在暫留時拿它取代 TWSE 即時報價。

交易日判斷用 trading_days（平日且不在休市日曆）；交易日 08:45 前也算暫留，跟大戶力排行同一條規則。
漲停／跌停旗標依證交所升降單位從前一日收盤推算（±10% 後往內靠到升降單位），是沒有官方漲跌停價
時的近似值。
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import day_base
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from stock_groups import STOCK_GROUPS, WEB_OTHER_CODES
from trading_days import is_trading_day

TW_TZ = timezone(timedelta(hours=8))
HOLD_UNTIL_MINUTE = 8 * 60 + 45  # 下一個交易日開盤前 15 分鐘，跟 persistent_app.RANKING_HOLD_UNTIL_MINUTE 一致
CACHE_SECONDS = 300
LOOKBACK_CALENDAR_DAYS = 14
_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "at": 0.0, "value": None}


def _now() -> datetime:
    return datetime.now(TW_TZ)


def should_hold_previous_close(now: datetime) -> bool:
    """非交易日整天、交易日 08:45 前：顯示上一個交易日收盤。"""
    if not is_trading_day(now):
        return True
    return now.hour * 60 + now.minute < HOLD_UNTIL_MINUTE


def tick_size(price: float) -> float:
    """證交所股票升降單位。"""
    if price < 10:
        return 0.01
    if price < 50:
        return 0.05
    if price < 100:
        return 0.1
    if price < 500:
        return 0.5
    if price < 1000:
        return 1.0
    return 5.0


def limit_prices(prev_close: float) -> tuple[float, float]:
    """前一日收盤推算當天的（漲停價, 跌停價）：±10% 後往內靠到升降單位（漲停無條件捨去、跌停無條件進位）。"""
    raw_up = prev_close * 1.1
    raw_down = prev_close * 0.9
    up_tick = tick_size(raw_up)
    down_tick = tick_size(raw_down)
    up = math.floor(raw_up / up_tick + 1e-9) * up_tick
    down = math.ceil(raw_down / down_tick - 1e-9) * down_tick
    return round(up, 2), round(down, 2)


def _price(value: Any) -> float | None:
    """日K欄位的價格；沒有、0 都當成沒有（不要讓前端拿 0 去比）。"""
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _load_recent_bars(codes: list[str], *, today: str) -> dict[str, dict[str, tuple]]:
    """{代號: {日期: (收盤, 成交量張, 開盤, 最高, 最低)}}，只取 today 之前、最近 LOOKBACK_CALENDAR_DAYS 天內的日K。"""
    initialize_database()
    since = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=LOOKBACK_CALENDAR_DAYS)).strftime("%Y-%m-%d")
    out: dict[str, dict[str, tuple]] = {}
    with get_connection() as connection:
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = fetch_rows(
                connection,
                f"""
                SELECT stock_code, substr(bar_time, 1, 10) AS d, open, high, low, close, volume FROM bars_1d
                WHERE stock_code IN ({placeholders}) AND bar_time < ? AND bar_time >= ?
                """,
                (*batch, today, since),
                by="stock_code",
            )
            for row in rows:
                close = float(row["close"])
                if close > 0:
                    out.setdefault(str(row["stock_code"]), {})[str(row["d"])] = (
                        close, int(row["volume"] or 0), _price(row["open"]), _price(row["high"]), _price(row["low"]))
    return out


def compute_session_close(now: datetime | None = None) -> dict[str, Any]:
    """回 {held, tradingDay, today, session, prevSession, stocks: {代號: {close, prevClose, change, pct, volume,
    limitUp, limitDown, open, high, low}}}（開高低 2026-12-26 加：休市日「現價不高於開盤價」「盤中最高」這些
    條件才算得出來，跟收盤當天看到的一樣；沒有就是 None）；session＝today 之前最新一個有日K的交易日，prevSession＝再前一個（全市場日期，
    個股那兩天缺任何一天就沒有 pct／change，worker 會退回即時報價）。"""
    now = now or _now()
    today = now.strftime("%Y-%m-%d")
    # 2026-12-27：網站族群表的「其他」那一組也要給，不然那幾檔休市日會退回即時報價（量不完整）
    codes = sorted({str(code).strip().upper() for members in STOCK_GROUPS.values() for code, _name in members} | WEB_OTHER_CODES)
    bars = _load_recent_bars(codes, today=today)
    dates = sorted({day for by_day in bars.values() for day in by_day}, reverse=True)
    session = dates[0] if dates else None
    prev_session = dates[1] if len(dates) > 1 else None
    stocks: dict[str, dict[str, Any]] = {}
    # 除權息、減資那天的漲跌、漲跌停從交易所的基準價算（2026-12-26；盤中即時報價本來就這樣），prevClose 也給基準價
    bases = day_base.load(prev_session, session) if session and prev_session else {}
    if session:
        for code, by_day in bars.items():
            bar = by_day.get(session)
            if not bar:
                continue
            close, volume, day_open, day_high, day_low = (*bar, None, None, None)[:5]
            prev_bar = by_day.get(prev_session) if prev_session else None
            before = (bases.get(code), prev_session, prev_bar[0], session) if prev_bar else None
            prev_close = day_base.base_price(*before) if before else None
            entry: dict[str, Any] = {
                "close": close, "prevClose": prev_close, "change": None, "pct": None,
                "volume": volume, "limitUp": False, "limitDown": False,
                "open": day_open, "high": day_high, "low": day_low,
            }
            if prev_close:
                up_base, down_base = day_base.limit_bases(*before)
                up, down = limit_prices(up_base)[0], limit_prices(down_base)[1]
                entry.update({
                    "change": round(close - prev_close, 2),
                    "pct": round((close / prev_close - 1) * 100, 2),
                    "limitUp": close >= up - 1e-6,
                    "limitDown": close <= down + 1e-6,
                })
            stocks[code] = entry
    return {
        "status": "ok",
        "today": today,
        "tradingDay": is_trading_day(now),
        "held": should_hold_previous_close(now),
        "session": session,
        "prevSession": prev_session,
        "count": len(stocks),
        "stocks": stocks,
        "generatedAt": now.isoformat(timespec="seconds"),
    }


def get_session_close() -> dict[str, Any]:
    """快取 5 分鐘：日K只在收盤後才會變，held 在 08:45 翻面時最多晚 5 分鐘。"""
    now = _now()
    key = f"{now.strftime('%Y-%m-%d')}:{should_hold_previous_close(now)}"
    mono = time.monotonic()
    with _cache_lock:
        if _cache["key"] == key and _cache["value"] is not None and mono - _cache["at"] < CACHE_SECONDS:
            return _cache["value"]
    value = compute_session_close(now)
    with _cache_lock:
        _cache.update({"key": key, "at": mono, "value": value})
    return value


# ------------------------------------------------------------------ 最新交易日的官方收盤（全市場）

# 2026-12-22 使用者：收盤後有幾檔冷門股價格不準——最後一盤沒有成交，證交所即時報價的成交價是 "-"，網站拿委買委賣的中間價，
# 官方收盤其實是最後一筆成交價。官方日K 14:00～15:00 進來後，tw-groups worker 把這種推估的價格換成這裡的收盤價（有真實成交價的不動）。
OFFICIAL_CLOSE_FROM_MINUTE = 13 * 60 + 35  # 這之前不可能有今天的官方收盤
OFFICIAL_CACHE_SECONDS = 60
_official_cache: dict[str, Any] = {"key": None, "at": 0.0, "value": None}


def _official_close_key(now: datetime) -> tuple[str, bool]:
    return now.strftime("%Y-%m-%d"), now.hour * 60 + now.minute >= OFFICIAL_CLOSE_FROM_MINUTE


def compute_official_close(now: datetime | None = None) -> dict[str, Any]:
    """{status, date, count, closes: {代號: 收盤}, volumes: {代號: 總量（張）}}：日K表裡最新一個交易日的收盤和總量，全市場。只讀資料庫。
    總量含盤後定價、零股，跟日K 圖同一個數字（2027-01-02 例行檢查：證交所即時那份停在 13:30，少 1%～8%）。
    上市、上櫃公布時間不同，還沒進來的代號就不列（不拿前一天的充數）。"""
    from daily_bars_store import recent_bar_dates

    now = now or _now()
    today, closed = _official_close_key(now)
    dates = recent_bar_dates(1, before=today, include_before=closed)
    closes: dict[str, float] = {}
    volumes: dict[str, int] = {}
    if dates:
        with get_connection() as connection:
            rows = connection.execute(
                "SELECT stock_code, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ? || 'z'", (dates[0], dates[0])
            ).fetchall()
        closes = {str(row["stock_code"]).strip().upper(): float(row["close"]) for row in rows if float(row["close"]) > 0}
        volumes = {code: int(row["volume"]) for row in rows
                   if (code := str(row["stock_code"]).strip().upper()) in closes and int(row["volume"] or 0) > 0}
    return {
        "status": "ok" if closes else "empty",
        "date": dates[0] if dates else None,
        "count": len(closes),
        "closes": closes,
        "volumes": volumes,
        "generatedAt": now.isoformat(timespec="seconds"),
    }


def get_official_close() -> dict[str, Any]:
    """快取 1 分鐘；換日、過了 13:35 馬上重讀。"""
    now = _now()
    key = _official_close_key(now)
    mono = time.monotonic()
    with _cache_lock:
        if _official_cache["key"] == key and _official_cache["value"] is not None and mono - _official_cache["at"] < OFFICIAL_CACHE_SECONDS:
            return _official_cache["value"]
    value = compute_official_close(now)
    with _cache_lock:
        _official_cache.update({"key": key, "at": mono, "value": value})
    return value


# ------------------------------------------------------------------ 指定幾天的收盤（全市場）

# 2027-01-02 使用者：選股頁「排行圖表」（千張大戶週增幅前 10 大）要有「週漲%」和「上榜以後漲跌」——集保一週公布一次，
# 要拿公布那天、前一次公布那天、最新一天三天的收盤來比，還要那天的成交量（量 ≥ 500 張才排）。
DAY_CLOSES_MAX = 6  # 一次最多幾天
DAY_CLOSES_SECONDS = 600
_day_closes_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}


def compute_day_closes(days: list[str], now: datetime | None = None) -> dict[str, Any]:
    """{status, dates: [新到舊，真的有資料的那幾天], rows: {代號: [[收盤…], [總量（張）…]]}}，跟 dates 對齊，那天沒有資料＝None。
    收盤是還原價（除權息、減資、分割照事件表往回乘，最新那天是原價），跟日K 圖的還原日線同一套；總量是原始張數。只讀資料庫。"""
    from price_adjust import cumulative_factors, factor_for, load_events

    now = now or _now()
    today, closed = _official_close_key(now)
    if "last" in days:   # 最新一個收盤日：網頁不用自己猜哪一天已經有官方收盤
        from daily_bars_store import recent_bar_dates

        days = [d for d in days if d != "last"] + recent_bar_dates(1, before=today, include_before=closed)
    want = sorted({d for d in days if d < today or (d == today and closed)}, reverse=True)[:DAY_CLOSES_MAX]
    found: dict[str, dict[str, tuple[float, int]]] = {}
    if want:
        initialize_database()
        with get_connection() as connection:
            for day in want:
                rows = connection.execute(
                    "SELECT stock_code, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ? || 'z'", (day, day)
                ).fetchall()
                got = {str(r["stock_code"]).strip().upper(): (float(r["close"]), int(r["volume"] or 0)) for r in rows if float(r["close"] or 0) > 0}
                if got:
                    found[day] = got
    dates = [d for d in want if d in found]
    out: dict[str, list[list[float | int | None]]] = {}
    if dates:
        events = load_events()
        for code in sorted({c for d in dates for c in found[d]}):
            ev = [e for e in events.get(code, []) if dates[-1] < e[0] <= dates[0]]   # 只還原這幾天中間的事件：最新那天是原價
            ex, products = cumulative_factors(ev)
            bars = [found[d].get(code) for d in dates]
            out[code] = [
                [None if b is None else round(b[0] * factor_for(ex, products, d), 4) for d, b in zip(dates, bars)],
                [None if b is None else b[1] for b in bars],
            ]
    return {"status": "ok" if out else "empty", "dates": dates, "count": len(out), "rows": out, "generatedAt": now.isoformat(timespec="seconds")}


def get_day_closes(days: list[str]) -> dict[str, Any]:
    """同一組日期 10 分鐘內共用（過了 13:35 換日算另一組）。"""
    now = _now()
    key = (_official_close_key(now), tuple(sorted(set(days))))
    mono = time.monotonic()
    with _cache_lock:
        hit = _day_closes_cache.get(key)
        if hit and mono - hit[0] < DAY_CLOSES_SECONDS:
            return hit[1]
    value = compute_day_closes(days, now)
    with _cache_lock:
        if len(_day_closes_cache) > 12:
            _day_closes_cache.clear()
        if value["status"] == "ok":
            _day_closes_cache[key] = (mono, value)
    return value
