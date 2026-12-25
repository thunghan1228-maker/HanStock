"""日K（bars_1d）查詢與保留政策；資料表本身由 database.py 建立，
寫入由 official_daily_bars.py 負責（官方 TWSE/TPEx 盤後資料，跟 Shioaji 無關）。"""

from __future__ import annotations

from typing import Any

import day_versions
from database import get_connection, initialize_database
from packed_rows import fetch_rows


def load_daily_bars(stock_code: str, limit: int = 260) -> list[dict[str, Any]]:
    """讀取個股日K，由舊到新排序。"""
    initialize_database()
    code = str(stock_code).strip().upper()
    limit = max(1, min(int(limit), 2000))
    with get_connection() as connection:
        rows = fetch_rows(
            connection,
            """
            SELECT bar_time, open, high, low, close, volume
            FROM bars_1d
            WHERE stock_code = ?
            ORDER BY bar_time DESC
            LIMIT ?
            """,
            (code, limit),
        )
    rows = list(reversed(rows))
    return [{
        "ts": row["bar_time"],
        "open": float(row["open"]),
        "high": float(row["high"]),
        "low": float(row["low"]),
        "close": float(row["close"]),
        "volume": int(row["volume"]),
    } for row in rows]


def bar_codes(min_bars: int = 21) -> list[str]:
    """有 min_bars 根以上日K的代號（族群表內加盤中訊號追蹤的全市場股票）；基本面收集與持股健診的範圍。"""
    initialize_database()
    with get_connection() as connection:
        rows = connection.execute("SELECT stock_code, COUNT(*) AS n FROM bars_1d GROUP BY stock_code HAVING n >= ?", (max(1, int(min_bars)),)).fetchall()
    return sorted({str(r["stock_code"]).strip().upper() for r in rows})


def recent_bar_dates(limit: int, *, before: str | None = None, include_before: bool = False) -> list[str]:
    """日K表裡最近 limit 個有資料的交易日（新到舊）；before＝只看這天之前（include_before＝含這天）。
    沿著 bar_time 索引一天一天往回跳（每步只查一次 MAX），不用 SELECT DISTINCT 把整張表掃過。"""
    limit = int(limit)
    if limit <= 0:
        return []
    initialize_database()
    upper = "\uffff" if before is None else (f"{str(before)[:10]}z" if include_before else str(before)[:10])
    with get_connection() as connection:
        rows = connection.execute(
            """
            WITH RECURSIVE days(d) AS (
                SELECT substr(MAX(bar_time), 1, 10) FROM bars_1d WHERE bar_time < ?
                UNION ALL
                SELECT (SELECT substr(MAX(bar_time), 1, 10) FROM bars_1d WHERE bar_time < days.d)
                FROM days WHERE days.d IS NOT NULL
            )
            SELECT d FROM days WHERE d IS NOT NULL LIMIT ?
            """,
            (upper, limit),
        ).fetchall()
    return [str(row[0]) for row in rows]


def latest_daily_trade_date_before(trade_date: str) -> str | None:
    """全市場日K裡、早於 trade_date 的最新交易日（YYYY-MM-DD）。個股的「昨日」日K比這個日期舊，
    就代表那檔的日K沒跟上（例如上櫃來源被擋），不能拿來當昨高／昨收。"""
    initialize_database()
    with get_connection() as connection:
        row = connection.execute(
            "SELECT substr(MAX(bar_time), 1, 10) AS d FROM bars_1d WHERE bar_time < ?",
            (str(trade_date)[:10],),
        ).fetchone()
    return str(row["d"]) if row and row["d"] else None


def prune_old_daily_bars(keep_days: int = 365) -> int:
    """只保留最近 keep_days 個「有資料的交易日」的日K，避免資料庫無限長大。
    用實際存在的交易日決定，不是單純日曆天數。"""
    initialize_database()
    keep_days = max(1, int(keep_days))
    dates = recent_bar_dates(keep_days)
    if len(dates) < keep_days:
        return 0
    cutoff_date = dates[-1]
    with get_connection() as connection:
        days = [r[0] for r in connection.execute("SELECT DISTINCT substr(bar_time, 1, 10) FROM bars_1d WHERE bar_time < ?", (cutoff_date,))]
        cursor = connection.execute(
            "DELETE FROM bars_1d WHERE bar_time < ?",
            (cutoff_date,),
        )
        removed = int(cursor.rowcount or 0)
    day_versions.bars_1d.touched(days)
    return removed


def daily_bars_storage_status() -> dict[str, Any]:
    initialize_database()
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT COUNT(*) AS n, COUNT(DISTINCT stock_code) AS codes,
                   substr(MIN(bar_time), 1, 10) AS first_date,
                   substr(MAX(bar_time), 1, 10) AS last_date
            FROM bars_1d
            """
        ).fetchone()
    return {
        "barCount": int(row["n"]), "stockCount": int(row["codes"]),
        "firstTradeDate": row["first_date"], "lastTradeDate": row["last_date"],
    }


def adjust_daily_bar_dicts(stock_code: str, bars: list[dict[str, Any]],
                           events: list[tuple[str, float]] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """還原日線（2026-12-02 使用者：K 線圖溫老師版照 XQ 的「還原日線圖」）：套分割／減資（price_adjust）＋除息（dividend_adjust，上市、上櫃都套）。
    事件日以前的開高低收乘上因子（之後所有事件連乘）、量除以因子；回 (還原後的日K, [{date, factor}] 套到的事件)。
    2026-12-03 使用者給富喬 XQ 截圖：10/15 配股除權（因子約 0.949）XQ 有還原、我們沒有，10 月以前的天燈線整段差 5% → 除權、除權息也還原。
    events＝呼叫端已經讀好的這檔事件（price_adjust.load_events＋dividend_adjust.load_events(include_rights=True) 兩份合起來）：
    翻轉直線（flip_live.py）一次算全部股票，事件表只讀一次、不用每檔各讀兩張表；沒給就跟原本一樣自己讀。"""
    import dividend_adjust
    import price_adjust

    code = str(stock_code).strip().upper()
    if events is None:
        events = list(price_adjust.load_events([code]).get(code, [])) + list(dividend_adjust.load_events([code], include_rights=True).get(code, []))
    events = sorted(events)
    if not events or not bars:
        return bars, []
    tuples = [(str(b["ts"])[:10], b["open"], b["high"], b["low"], b["close"], b["volume"]) for b in bars]
    adjusted = price_adjust.adjust_bars(tuples, events)
    out = []
    for bar, adj in zip(bars, adjusted):
        row = dict(bar)
        row["open"], row["high"], row["low"], row["close"], row["volume"] = float(adj[1]), float(adj[2]), float(adj[3]), float(adj[4]), int(adj[5])
        out.append(row)
    first = str(bars[0]["ts"])[:10]
    used = [{"date": d, "factor": round(f, 6)} for d, f in events if d > first]
    return out, used
