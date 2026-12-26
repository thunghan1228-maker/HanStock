"""族群最近幾個交易日的平均漲跌幅與名次（給盤中打 333 的 188／199 名單用）。

188 做多名單＝昨天跌最多的族群（今天可以買）、199 做空名單＝昨天漲最多的族群（今天可以空）；
另外「⚔️ 比昨天弱、🔪 還比前天更弱」也要昨天、前天的族群平均。資料來源是官方日K（bars_1d），
每檔算「當日收盤／前一個交易日收盤 −1」，族群取成員平均；交易日以全市場日K的日期為準，
某檔日K沒跟上（例如上櫃來源被擋）就不算進那天的平均，不會拿更早的日子冒充；那天真的沒成交的冷門股才用它最後一次的收盤。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import day_base
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from stock_groups import STOCK_GROUPS, UNRANKED_GROUP_NAMES

TW_TZ = timezone(timedelta(hours=8))
EXCLUDED_GROUPS = UNRANKED_GROUP_NAMES  # 股期標的（股票期貨標的清單）＋老師沒有的功率半導體，不算族群名次（金融股 2026-10-18 放回、散裝 2026-11-18 放回）
CACHE_SECONDS = 1800
LOOKBACK_CALENDAR_DAYS = 30
TRADED_DAY_COVER = 0.95   # 那一天至少這麼多檔有日K，才把「缺那天」當成那檔沒成交（不到＝那天的日K還沒收齊，照舊不算）
MAX_DAY_MOVE = 0.105      # 一天漲跌停 10%：拿更早的收盤算出來超過這個，是中間停止買賣換過價、事件沒記到，不算
_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "at": 0.0, "value": None}


def _today() -> str:
    return datetime.now(TW_TZ).strftime("%Y-%m-%d")


def _load_rows(codes: list[str], *, today: str) -> list[tuple[str, str, float]]:
    """(代號, 交易日, 收盤) 列，只取 today 之前、最近 LOOKBACK_CALENDAR_DAYS 天內的。"""
    initialize_database()
    since = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=LOOKBACK_CALENDAR_DAYS)).strftime("%Y-%m-%d")
    out: list[tuple[str, str, float]] = []
    with get_connection() as connection:
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = fetch_rows(
                connection,
                f"""
                SELECT stock_code, substr(bar_time, 1, 10) AS d, close FROM bars_1d
                WHERE stock_code IN ({placeholders}) AND bar_time < ? AND bar_time >= ?
                """,
                (*batch, today, since),
                by="stock_code",
            )
            out.extend((str(row["stock_code"]), str(row["d"]), float(row["close"])) for row in rows)
    return out


def compute_group_daily_changes(days: int = 3, *, today: str | None = None) -> dict[str, Any]:
    """回 {dates: [昨天, 前天, ...], groups: {族群: {pct: [...], rank: [...], members: [...]}},
    stocks: {代號: {pct: [...], close: [...], change: [...]}}}；pct 是百分比（+1.23 代表漲 1.23%），
    rank 1 = 那天最強；close／change 是那天的收盤價與對前一個交易日的漲跌金額（沒資料為 None）。"""
    today = today or _today()
    days = max(1, min(int(days), 10))
    groups = {name: members for name, members in STOCK_GROUPS.items() if name not in EXCLUDED_GROUPS}
    # 收盤價要涵蓋全部官方族群成員（含只在股期標的清單裡的，例如 2330）：前端三個大戶力分頁看
    # 昨天／前天時，盤中大戶力的平面排行也要有那天的成交價；族群平均仍只算 55 個一般族群。
    codes = sorted({str(code).strip().upper() for members in STOCK_GROUPS.values() for code, _name in members})
    closes: dict[str, dict[str, float]] = {}
    for code, day, close in _load_rows(codes, today=today):
        if close > 0:
            closes.setdefault(code, {})[day] = close
    market_dates = sorted({day for by_day in closes.values() for day in by_day}, reverse=True)[: days + 1]
    # 最舊的那天沒有再前一天可以比，不算一天
    dates = [day for index, day in enumerate(market_dates[:days]) if index + 1 < len(market_dates)]
    # 2026-12-26 例行檢查：除權息那天從交易所的基準價算（不然股息被當成下跌），見 day_base；前一個交易日剛好沒成交的
    # 冷門股，用它自己更早的最後一筆收盤（原本整檔不算進族群平均，跟首頁當天看到的名次差十幾名）。
    bases = day_base.load(market_dates[-1], market_dates[0]) if market_dates else {}
    full_days = {d for d in market_dates if sum(1 for by_day in closes.values() if d in by_day) >= len(closes) * TRADED_DAY_COVER}

    traded_cache: dict[tuple[str, str], bool] = {}

    def traded(code: str, day: str) -> bool:
        """那天沒有日K、但有 5 分K 有量＝其實有成交，是日K還沒補到（11/04、11/05 有十幾檔上櫃的就是這樣）。"""
        key = (code, day)
        if key not in traded_cache:
            with get_connection() as connection:
                traded_cache[key] = connection.execute(
                    "SELECT 1 FROM bars_5m WHERE stock_code = ? AND bar_time >= ? AND bar_time < ? AND volume > 0 LIMIT 1",
                    (code, day, day + "~")).fetchone() is not None
        return traded_cache[key]

    def move(code: str, index: int) -> tuple[float, float] | None:
        """(那天收盤, 漲跌的基準價)；那天沒有收盤、或前面都沒有收盤＝None。"""
        by_day = closes.get(code, {})
        day = dates[index]
        if day not in by_day or index + 1 >= len(market_dates):
            return None
        prev_day = market_dates[index + 1]
        if prev_day in by_day:
            return by_day[day], day_base.base_price(bases.get(code), prev_day, by_day[prev_day], day)
        older = max((d for d in by_day if d < prev_day), default="")
        if prev_day not in full_days or not older or traded(code, prev_day):
            return None
        base = day_base.base_price(bases.get(code), older, by_day[older], day)
        return (by_day[day], base) if abs(by_day[day] / base - 1) <= MAX_DAY_MOVE else None

    # 每檔個股同一組交易日的漲跌幅（馬火多：🐎 比昨天強、🚀 比前天強 要用），以及那天的收盤價與
    # 漲跌金額（三個大戶力分頁切到昨天／前天時當成交價、漲跌欄位用；使用者 2026-09-24）。
    per_stock: dict[str, dict[str, Any]] = {}
    for code, by_day in closes.items():
        pcts: list[float | None] = []
        close_list: list[float | None] = []
        change_list: list[float | None] = []
        for index, day in enumerate(dates):
            close_list.append(by_day.get(day))
            moved = move(code, index)
            if moved:
                pcts.append(round((moved[0] / moved[1] - 1) * 100, 2))
                change_list.append(round(moved[0] - moved[1], 2))
            else:
                pcts.append(None)
                change_list.append(None)
        if any(value is not None for value in close_list):
            per_stock[code] = {"pct": pcts, "close": close_list, "change": change_list}
    per_group: dict[str, dict[str, Any]] = {}
    for name, members in groups.items():
        pcts: list[float | None] = []
        counts: list[int] = []
        for index in range(len(dates)):
            moves = [move(str(code).strip().upper(), index) for code, _stock_name in members]
            values = [(m[0] / m[1] - 1) * 100 for m in moves if m]
            pcts.append(round(sum(values) / len(values), 3) if values else None)
            counts.append(len(values))
        per_group[name] = {"pct": pcts, "members": counts, "rank": [None] * len(dates)}
    for index in range(len(dates)):
        ordered = sorted(
            (name for name, info in per_group.items() if info["pct"][index] is not None),
            key=lambda name: per_group[name]["pct"][index], reverse=True,
        )
        for position, name in enumerate(ordered, start=1):
            per_group[name]["rank"][index] = position
    return {
        "status": "ok", "today": today, "dates": dates, "groupCount": len(per_group),
        "rankedCount": [sum(1 for info in per_group.values() if info["rank"][i] is not None) for i in range(len(dates))],
        "groups": per_group,
        "stocks": per_stock,
        "generatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
    }


def get_group_daily_changes(days: int = 3) -> dict[str, Any]:
    """快取半小時：日K只在收盤後才會變。"""
    key = f"{_today()}:{days}"
    now = time.monotonic()
    with _cache_lock:
        if _cache["key"] == key and _cache["value"] is not None and now - _cache["at"] < CACHE_SECONDS:
            return _cache["value"]
    value = compute_group_daily_changes(days)
    with _cache_lock:
        _cache.update({"key": key, "at": now, "value": value})
    return value
