"""週轉率排行（2026-11-19 使用者：首頁強中強下面加「週轉率高」，每天前 20 檔——當沖最愛的高週轉率股票）。

週轉率＝今天成交量 ÷ 已發行股數 × 100%。
- 成交量：證交所 MIS 即時報價（全市場一般個股，跟飆股雷達同一個抓法 grail_radar.fetch_live_bars），
  盤中每 3 分鐘重抓一次（全市場約 25 次請求，抓太勤會被證交所擋），盤外 15 分鐘。收盤後 MIS 回的就是今天全天。
- 股數：fundamentals_daily 的 stock_shares（上市證交所 t187ap03、上櫃鏡像，每天更新）。
- MIS 抓不到、或回的檔數太少（例如開盤前試撮還沒成交）就用最近一個交易日的官方日K（bars_1d）。
- 2026-12-03：Railway 問 MIS 常整批問不到（週轉率觀察盤中變成昨天的），fetch_live_bars 抓不到八成就找 tw-groups Worker 補；
  同一天每輪抓到的累積起來，這輪沒抓到的先用上一輪的。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Callable

from database import get_connection, initialize_database
from packed_rows import fetch_rows
from fundamentals_daily import shares_map
from grail_radar import _universe, fetch_live_bars
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.turnover_rank")
TW_TZ = timezone(timedelta(hours=8))
MAX_TOP = 50
LIVE_TTL_SECONDS = 180      # 盤中：3 分鐘重抓一次
IDLE_TTL_SECONDS = 900      # 盤外：15 分鐘
MIN_LIVE_QUOTES = 300       # MIS 回的檔數少於這個就當今天還沒開始，改用官方日K

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": None, "payload": None}
# 同一天盤中抓到的即時量累積起來（2026-12-03：證交所不穩時一輪常常只抓到一部分；這輪沒抓到的先用上一輪的）
_live_memo: dict[str, Any] = {"date": None, "quotes": {}}


def _now() -> datetime:
    return datetime.now(TW_TZ)


def _session_open(now: datetime) -> bool:
    if not is_trading_day(now.date()):
        return False
    return dt_time(8, 55) <= now.time().replace(tzinfo=None) <= dt_time(13, 40)


def _rank(universe: dict[str, dict[str, str]], quotes: dict[str, dict[str, Any]], shares: dict[str, int]) -> list[dict[str, Any]]:
    """quotes：{代號: {close, high, low, prevClose, volume(張)}}；回照週轉率排的全部列（大到小）。"""
    rows = []
    for code, q in quotes.items():
        info, count = universe.get(code), shares.get(code)
        volume = float(q.get("volume") or 0)
        if not info or not count or count <= 0 or volume <= 0:
            continue
        price, prev, high, low = q.get("close"), q.get("prevClose"), q.get("high"), q.get("low")
        rows.append({
            "code": code, "name": info["name"], "market": info["market"],
            "price": round(float(price), 2) if price else None,
            "chg": round((float(price) / float(prev) - 1) * 100, 2) if price and prev else None,
            "volume": int(round(volume)),                                # 張
            "turnover": round(volume * 1000 / count * 100, 2),           # %
            "sharesLots": int(round(count / 1000)),
            "amp": round((float(high) - float(low)) / float(prev) * 100, 2) if high and low and prev else None,   # 振幅 %（券商「高週轉振幅」）
            "value": round(volume * float(price) / 1e5, 2) if price else None,   # 成交值（億，量×現價估的，盤中 MIS 沒給成交金額）
        })
    rows.sort(key=lambda r: (-r["turnover"], r["code"]))
    return rows


def _latest_bars(codes: set[str]) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """最近一個交易日的官方日K：(日期, {代號: {close, high, low, prevClose, volume}})。"""
    initialize_database()
    since = (_now().date() - timedelta(days=20)).isoformat()
    series: dict[str, list[tuple[str, float, float, float, float]]] = {}
    with get_connection() as connection:
        rows = fetch_rows(
            connection,
            "SELECT stock_code, substr(bar_time, 1, 10) AS d, high, low, close, volume FROM bars_1d WHERE bar_time >= ? ORDER BY stock_code, bar_time",
            (since,),
            by="stock_code",
        )
        for row in rows:
            code = str(row["stock_code"]).strip().upper()
            if code in codes:
                series.setdefault(code, []).append((str(row["d"]), float(row["close"]), float(row["volume"] or 0), float(row["high"]), float(row["low"])))
    day = max((bars[-1][0] for bars in series.values() if bars), default=None)
    out = {}
    for code, bars in series.items():
        if bars[-1][0] != day:
            continue
        out[code] = {"close": bars[-1][1], "high": bars[-1][3], "low": bars[-1][4], "prevClose": bars[-2][1] if len(bars) > 1 else None, "volume": bars[-1][2]}
    return day, out


def build(now: datetime | None = None, fetcher: Callable[[str], Any] | None = None) -> dict[str, Any]:
    now = now or _now()
    universe = _universe()
    shares = shares_map(sorted(universe))
    if not shares:
        return {"status": "empty", "message": "還沒有已發行股數資料", "rows": [], "updatedAt": now.isoformat(timespec="seconds")}
    wanted = {code: universe[code] for code in universe if code in shares}
    source, day, as_of, quotes, via_worker = "mis", None, None, {}, 0
    try:
        live = fetch_live_bars(wanted, fetcher=fetcher)
        days = Counter(bar.get("date") for bar in live.values() if bar.get("date"))
        if days:
            day = days.most_common(1)[0][0]
            quotes = {code: bar for code, bar in live.items() if bar.get("date") == day}
            via_worker = sum(1 for bar in quotes.values() if bar.get("via") == "worker")
            if _live_memo["date"] == day:
                quotes = {**_live_memo["quotes"], **quotes}
            _live_memo.update({"date": day, "quotes": quotes})
            as_of = max((str(bar.get("time") or "") for bar in quotes.values()), default="") or None
    except Exception:  # noqa: BLE001
        logger.exception("週轉率排行：MIS 即時報價抓不到，改用官方日K")
        quotes = {}
    if len(quotes) < MIN_LIVE_QUOTES:
        source, as_of = "bars", None
        day, quotes = _latest_bars(set(wanted))
    rows = _rank(universe, quotes, shares)
    return {
        "status": "ok" if rows else "empty", "date": day, "source": source, "asOf": as_of,
        "session": _session_open(now), "universe": len(wanted), "quoted": len(quotes), "viaWorker": via_worker if source == "mis" else 0,
        "updatedAt": now.isoformat(timespec="seconds"), "rows": rows,   # 全部留著（首頁「週轉率觀察」要查指定的股票）；turnover_rank 再截前幾名
    }


def _cached(now: datetime, fetcher: Callable[[str], Any] | None) -> dict[str, Any]:
    """全市場週轉率（快取：盤中 3 分鐘、盤外 15 分鐘；同一時間只抓一次）。"""
    with _lock:
        ttl = LIVE_TTL_SECONDS if _session_open(now) else IDLE_TTL_SECONDS
        cached, at = _cache["payload"], _cache["at"]
        if cached is None or at is None or time.monotonic() - at >= ttl:
            cached = build(now, fetcher)
            _cache.update({"payload": cached, "at": time.monotonic()})
    return cached


def turnover_rank(top: int = 20, *, now: datetime | None = None, fetcher: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """週轉率前 top 名。"""
    now = now or _now()
    top = max(1, min(MAX_TOP, int(top)))
    cached = _cached(now, fetcher)
    payload = dict(cached)
    payload["rows"] = cached["rows"][:top]
    payload["top"] = top
    payload["refreshSeconds"] = LIVE_TTL_SECONDS if payload.get("session") else IDLE_TTL_SECONDS
    return payload


HOT_TOP = 10              # 成交最熱絡、當沖占比最高各列幾檔
DT_MIN_VOLUME = 1000     # 當沖占比最高只看那天成交 ≥ 1,000 張的（冷門股一兩張也可能 100%）
_market_cache: dict[str, Any] = {"key": None, "payload": None}


def _enrich(cached: dict[str, Any], codes: list[str]) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """指定股票的週轉率列，加上有沒有股期／小型股期、最近一天的現股當沖占比；照週轉率排。"""
    from daytrade_rank import ratios as daytrade_ratios
    from screener import futures_sets

    by_code = {r["code"]: r for r in cached.get("rows") or []}
    try:
        std, mini, fut_source = futures_sets()
    except Exception:  # noqa: BLE001
        logger.exception("週轉率觀察：股期清單抓不到")
        std, mini, fut_source = set(), set(), None
    dt_date, dt = daytrade_ratios([c for c in codes if c in by_code])
    rows = []
    for code in codes:
        base = by_code.get(code)
        if not base:
            continue
        d = dt.get(code) or {}
        rows.append({**base, "std": code in std, "mini": code in mini,
                     "dtLots": d.get("dtLots"), "dtRatio": d.get("ratio"), "dtVolume": d.get("volume")})
    rows.sort(key=lambda r: (-r["turnover"], r["code"]))
    return rows, dt_date, fut_source


def _hot_lists(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """成交最熱絡（成交值前幾名）、當沖占比最高（那天成交 ≥ DT_MIN_VOLUME 張）。"""
    hot = sorted((r for r in rows if r.get("value") is not None), key=lambda r: (-r["value"], r["code"]))[:HOT_TOP]
    dt_top = sorted((r for r in rows if r.get("dtRatio") is not None and (r.get("dtVolume") or 0) >= DT_MIN_VOLUME),
                    key=lambda r: (-r["dtRatio"], r["code"]))[:HOT_TOP]
    return hot, dt_top


def _meta(cached: dict[str, Any]) -> dict[str, Any]:
    return {"date": cached.get("date"), "source": cached.get("source"), "asOf": cached.get("asOf"), "session": cached.get("session"),
            "updatedAt": cached.get("updatedAt"), "refreshSeconds": LIVE_TTL_SECONDS if cached.get("session") else IDLE_TTL_SECONDS}


def turnover_watch(codes: list[str], *, now: datetime | None = None, fetcher: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """首頁「週轉率觀察」（2026-11-21 使用者：自己那份報價組合的股票，照週轉率排、標股期／小型股期，
    同一欄看成交最熱絡、當沖占比最高）：指定股票的週轉率、成交值（盤中即時），加上有沒有股期、最近一天的現股當沖占比。"""
    now = now or _now()
    wanted = list(dict.fromkeys(str(c).strip().upper() for c in codes if str(c).strip()))[:400]
    cached = _cached(now, fetcher)
    rows, dt_date, fut_source = _enrich(cached, wanted)
    hot, dt_top = _hot_lists(rows)
    have = {r["code"] for r in rows}
    return {"status": "ok" if rows else "empty", "scope": "mine", **_meta(cached), "dtDate": dt_date, "futSource": fut_source,
            "requested": len(wanted), "missing": [c for c in wanted if c not in have], "rows": rows, "hot": hot, "dtTop": dt_top}


def turnover_watch_market(*, now: datetime | None = None, fetcher: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """「週轉率觀察」的全市場模式（2026-11-21 使用者：加「全市場／我的名單」切換）：全市場一般個股週轉率前 MAX_TOP 名，
    成交最熱絡、當沖占比最高也從全市場挑；跟週轉率排行共用快取，當沖占比那份等週轉率或當沖資料換了才重算。"""
    from daytrade_rank import stored_dates

    now = now or _now()
    cached = _cached(now, fetcher)
    dates = stored_dates(1)
    key = (cached.get("updatedAt"), dates[0]["date"] if dates else None, tuple(sorted((dates[0]["markets"] if dates else {}).items())))
    with _lock:
        if _market_cache["key"] == key and _market_cache["payload"] is not None:
            return _market_cache["payload"]
    rows, dt_date, fut_source = _enrich(cached, [r["code"] for r in cached.get("rows") or []])
    hot, dt_top = _hot_lists(rows)
    payload = {"status": "ok" if rows else "empty", "scope": "market", **_meta(cached), "dtDate": dt_date, "futSource": fut_source,
               "universe": len(rows), "rows": rows[:MAX_TOP], "hot": hot, "dtTop": dt_top}
    with _lock:
        _market_cache.update({"key": key, "payload": payload})
    return payload
