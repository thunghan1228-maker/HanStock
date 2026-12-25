"""期貨日K存檔：台指期、微台、股票期貨每天的日盤＋夜盤開高低收、量、結算價（2026-12-25）。

例行檢查發現台指期、台積電期、聯電期、微台的日線全部空白：網頁一直是每次開圖直接去期交所抓六個月的 CSV，
期交所那天開始對我們的機器回 403，過去幾個月的資料又只暫存六小時，一擋就整張沒有。
改成：FinMind 公開資料（TaiwanFuturesDaily，欄位跟期交所同一份）抓一次就永久存在這裡，之後只補新的那幾天；
有人開圖才會動，一個商品一次請求。抓不到就給存著的那份，不會變空白。

欄位意思跟期交所每日行情一樣：「盤後」列（FinMind 的 after_market）＝那個交易日前一晚的夜盤，
漲跌對前一個交易日同一個合約的結算價。只留每天最近的兩個月份（近月；結算日要用到次月的結算價）。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from database import get_connection, initialize_database
from single_flight import single_flight
from trading_days import is_trading_day, previous_trading_day

logger = logging.getLogger(__name__)
TW_TZ = timezone(timedelta(hours=8))
MONTHS = 7                    # 給網頁的範圍：這個月往前共 7 個月（圖用 6 個月）
PUBLISH_AFTER = (15, 0)       # 當天的資料大約這時候以後才有；在這之前不去問
RETRY_SECONDS = 30 * 60       # 該有的那天還沒進來：隔多久再問一次
EMPTY_RETRY_SECONDS = 2 * 60  # 一筆都還沒有又抓失敗：早點再試
MAX_CALLS_PER_HOUR = 40       # 全部商品加起來一小時最多問 FinMind 幾次（免費額度大家共用）
NEAR_CONTRACTS = 2
_CID = re.compile(r"^[A-Z]{2}[A-Z0-9]?$")

_tried: dict[str, float] = {}          # 商品 → 這個時間（monotonic）以前先不問
_calls: deque[float] = deque()
_lock = threading.Lock()


def _schema(connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS futures_daily (cid TEXT NOT NULL, trade_date TEXT NOT NULL, month TEXT NOT NULL, night INTEGER NOT NULL, "
        "open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume INTEGER NOT NULL, change REAL, settle REAL, "
        "PRIMARY KEY (cid, trade_date, month, night)) WITHOUT ROWID"
    )
    connection.execute("CREATE TABLE IF NOT EXISTS futures_daily_since (cid TEXT PRIMARY KEY, since TEXT NOT NULL)")


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse(payload: Any) -> list[tuple]:
    """FinMind 的列 → (日期, 到期月份, 夜盤嗎, 開, 高, 低, 收, 量, 漲跌, 結算價)；週契約、價差單、沒成交的不要，每天只留最近兩個月份。"""
    picked: dict[tuple[str, str, int], tuple] = {}
    months: dict[str, set[str]] = {}
    for row in (payload or {}).get("data") or []:
        day, month = str(row.get("date") or "")[:10], str(row.get("contract_date") or "").strip()
        session = {"position": 0, "after_market": 1}.get(str(row.get("trading_session") or ""))
        prices = [_num(row.get(key)) for key in ("open", "max", "min", "close")]
        if len(day) != 10 or session is None or not re.fullmatch(r"[0-9]{6}", month) or not all(p and p > 0 for p in prices):
            continue
        settle = _num(row.get("settlement_price"))
        picked[(day, month, session)] = (day, month, session, *prices, int(_num(row.get("volume")) or 0), _num(row.get("spread")), settle if settle and settle > 0 else None)
        months.setdefault(day, set()).add(month)
    near = {day: set(sorted(found)[:NEAR_CONTRACTS]) for day, found in months.items()}
    return [row for (day, month, _), row in sorted(picked.items()) if month in near[day]]


def _default_fetcher(params: dict[str, str]) -> Any:
    from futures_chips import _default_fetcher as finmind

    return finmind(params)


def first_day(now: datetime, months: int = MONTHS) -> str:
    index = now.year * 12 + now.month - 1 - (months - 1)
    return date(index // 12, index % 12 + 1, 1).isoformat()


def expected_day(now: datetime) -> str:
    """現在應該已經有哪一天的資料：交易日 15:00 以後＝今天，其他＝前一個交易日。"""
    if is_trading_day(now) and (now.hour, now.minute) >= PUBLISH_AFTER:
        return now.date().isoformat()
    return previous_trading_day(now).isoformat()


def _stored(cid: str) -> tuple[str | None, str | None]:
    with get_connection() as connection:
        _schema(connection)
        since = connection.execute("SELECT since FROM futures_daily_since WHERE cid = ?", (cid,)).fetchone()
        last = connection.execute("SELECT MAX(trade_date) AS d FROM futures_daily WHERE cid = ? AND night = 0", (cid,)).fetchone()
    return (since["since"] if since else None), (last["d"] if last else None)


def refresh(cid: str, now: datetime, fetcher: Callable[[dict[str, str]], Any] | None = None) -> str | None:
    """缺才抓：第一次抓七個月，之後從最後一天接著抓。回錯誤訊息（沒事＝None）。"""
    since, last = _stored(cid)
    want = first_day(now)
    whole = since is None or since > want or last is None
    if not whole and last >= expected_day(now):
        return None
    with _lock:
        clock = time.monotonic()
        while _calls and clock - _calls[0] > 3600:
            _calls.popleft()
        if clock < _tried.get(cid, 0.0) or len(_calls) >= MAX_CALLS_PER_HOUR:
            return None
        _calls.append(clock)
        _tried[cid] = clock + RETRY_SECONDS
    try:
        rows = parse((fetcher or _default_fetcher)({"dataset": "TaiwanFuturesDaily", "data_id": cid, "start_date": want if whole else last}))
    except Exception as exc:  # noqa: BLE001
        logger.warning("期貨日K %s 抓不到：%s", cid, exc)
        if last is None:
            _tried[cid] = clock + EMPTY_RETRY_SECONDS
        return f"{type(exc).__name__}: {exc}"[:200]
    if rows:
        with get_connection() as connection:
            _schema(connection)
            connection.executemany("INSERT OR REPLACE INTO futures_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [(cid, *row) for row in rows])
            if whole:
                connection.execute("INSERT OR REPLACE INTO futures_daily_since VALUES (?, ?)", (cid, want))
    return None


def payload(cid: str, *, now: datetime | None = None, fetcher: Callable[[dict[str, str]], Any] | None = None) -> dict[str, Any]:
    cid = str(cid or "").strip().upper()
    if not _CID.fullmatch(cid):
        return {"status": "error", "error": "商品代號不對", "rows": []}
    now = now or datetime.now(TW_TZ)
    initialize_database()
    error = single_flight(("futures_daily", cid), lambda: refresh(cid, now, fetcher))
    with get_connection() as connection:
        found = connection.execute(
            "SELECT trade_date, month, night, open, high, low, close, volume, change, settle FROM futures_daily WHERE cid = ? AND trade_date >= ? "
            "ORDER BY trade_date, month, night", (cid, first_day(now))).fetchall()
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for r in found:
        key = (r["trade_date"], r["month"])
        if not r["night"]:
            rows[key] = {"day": key[0], "month": key[1], "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"],
                         "volume": r["volume"], "change": r["change"], "settle": r["settle"]}
        elif key in rows:
            rows[key].update(nOpen=r["open"], nHigh=r["high"], nLow=r["low"], nVolume=r["volume"])
    out = list(rows.values())
    return {"status": "ok" if out else "empty", "cid": cid, "lastDate": out[-1]["day"] if out else None, "expected": expected_day(now), "error": error, "rows": out}
