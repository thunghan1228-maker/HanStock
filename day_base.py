"""當天漲跌的基準價（2026-12-26 例行檢查）：除權息、減資、變更面額那一天，漲跌幅要從交易所公布的基準價算，不是從前一天收盤價算。

平常基準價＝前一天收盤價。除權息那天直接拿收盤比，股息那一段會被當成下跌（12/23 新普算成 -4.68%，交易所是 -1.08%），
同一檔在不同頁面兩個數字，族群昨天的平均、名次也跟著差。盤中即時報價本來就用基準價（證交所給的「昨收」就是），
收盤後從日K 算的幾個地方（group_daily_changes、session_close、chips_daily）用這裡的，兩邊才會一樣。

- 除權息：dividend_events 的開盤基準價；沒有這欄的舊資料用參考價。
- 減資、變更面額：price_adjust_events 裡 twse、tpex 的恢復買賣參考價，和 tpex-quote 的（櫃買當天行情的收盤－漲跌，就是交易所的基準價；
  上櫃的面額變更不在櫃買減資表裡，只有這個）。用開盤價猜的（inferred）不拿來算漲跌。
- 前幾天沒成交的上櫃冷門股（2027-01-02 例行檢查）：沒成交的日子，櫃買照最後的買賣揭示價改參考價，再成交那天的漲跌是跟它比，
  不是跟上一次成交的收盤比（有一檔我們寫 -0.51%、官方 -5.35%）。用櫃買行情的收盤－漲跌反推，存在 idle_ref_prices（idle_refs）。
  上市的這種日子證交所寫「不比價」，照舊跟上一次成交的收盤比。
事件記的「前一天收盤」跟手上的對不上就不套（資料有一邊不對，照原本用前一天收盤價）。
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, Sequence

from database import get_connection, initialize_database

logger = logging.getLogger(__name__)
OFFICIAL_SOURCES = ("twse", "tpex", "tpex-quote")
SAME_PRICE = 0.005   # 價格最小一檔是 0.01

Event = tuple[str, float, float, float]   # (除權息日／恢復買賣日, 前一天收盤, 當天的基準價, 除權息參考價)


def _schema(connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS idle_ref_prices (
        stock_code TEXT NOT NULL, trade_date TEXT NOT NULL, prev_close REAL NOT NULL, ref_price REAL NOT NULL,
        PRIMARY KEY (trade_date, stock_code))""")


def idle_refs(day: str, rows: Iterable[Sequence[Any]], last: dict[str, tuple[str, float]], previous_day: str | None) -> list[tuple[str, str, float, float]]:
    """櫃買某一天的行情列 [代號, 名稱, 開, 高, 低, 收, 漲跌, 量] → [(代號, 日期, 上一次成交的收盤, 參考價)]：
    前一個交易日 previous_day 沒成交、參考價（收盤－漲跌）又跟上一次成交的收盤不一樣的。漲跌寫 0 的不算（不比價的也寫 0，分不出來）。
    last＝{代號: (上一次成交日, 收盤)}，照日期從舊到新一天一天叫，這裡會順手更新。"""
    out: list[tuple[str, str, float, float]] = []
    for row in rows:
        try:
            code, close = str(row[0]).strip().upper(), float(row[5])
        except (IndexError, TypeError, ValueError):
            continue
        before = last.get(code)
        last[code] = (day, close)
        try:
            change = float(row[6])
        except (IndexError, TypeError, ValueError):
            continue
        ref = round(close - change, 4)
        if before and before[0] != previous_day and change and ref > 0 and abs(ref - before[1]) >= SAME_PRICE:
            out.append((code, day, before[1], ref))
    return out


def save_idle_refs(refs: Sequence[tuple[str, str, float, float]]) -> int:
    if not refs:
        return 0
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        connection.executemany("INSERT INTO idle_ref_prices (stock_code, trade_date, prev_close, ref_price) VALUES (?, ?, ?, ?) "
                               "ON CONFLICT(trade_date, stock_code) DO UPDATE SET prev_close = excluded.prev_close, ref_price = excluded.ref_price", refs)
    return len(refs)


def load(since: str, until: str) -> dict[str, list[Event]]:
    """{代號: [(日期, 前一天收盤, 基準價, 參考價), ...舊到新]}：since～until（YYYY-MM-DD，含頭尾）之間的事件。讀不到就回空的（照原本用前一天收盤價）。"""
    import dividend_adjust
    import price_adjust

    out: dict[str, list[Event]] = {}
    try:
        initialize_database()
        with get_connection() as connection:
            dividend_adjust._schema(connection)
            price_adjust._schema(connection)
            _schema(connection)
            rows = list(connection.execute(
                "SELECT stock_code, ex_date, prev_close, COALESCE(base_price, ref_price) AS base, ref_price FROM dividend_events WHERE ex_date >= ? AND ex_date <= ?",
                (since, until)).fetchall())
            rows += connection.execute(
                f"""SELECT stock_code, ex_date, prev_close, ref_price AS base, ref_price FROM price_adjust_events
                    WHERE ex_date >= ? AND ex_date <= ? AND source IN ({','.join('?' for _ in OFFICIAL_SOURCES)})""",
                (since, until, *OFFICIAL_SOURCES)).fetchall()
            rows += connection.execute(
                """SELECT stock_code, trade_date AS ex_date, prev_close, ref_price AS base, ref_price FROM idle_ref_prices
                   WHERE trade_date >= ? AND trade_date <= ?""", (since, until)).fetchall()
    except Exception:  # noqa: BLE001
        logger.warning("除權息、減資的基準價讀不到，漲跌先照前一天收盤價算", exc_info=True)
        return {}
    for r in rows:
        prev, base = float(r["prev_close"] or 0), float(r["base"] or 0)
        if prev > 0 and base > 0:
            out.setdefault(str(r["stock_code"]).strip().upper(), []).append((str(r["ex_date"])[:10], prev, base, float(r["ref_price"] or 0) or base))
    for events in out.values():
        events.sort()
    return out


def base_price(events: Sequence[Event] | None, prev_day: str, prev_close: float, day: str) -> float:
    """day 那天的漲跌基準價。prev_day／prev_close＝手上前一根日K 的日期和收盤；那之後到 day（含）沒有事件就是 prev_close。"""
    return _applied(events, prev_day, prev_close, day)[0]


def limit_bases(events: Sequence[Event] | None, prev_day: str, prev_close: float, day: str) -> tuple[float, float]:
    """day 那天算（漲停價, 跌停價）的價位：交易所用還沒湊到升降單位的除權息參考價，不是開盤基準價（拿 2023～2026 櫃買除權息表核對：
    用參考價 2781 筆對 2779 筆，用基準價漲停只對 2472 筆）。有現金增資的，漲停那邊是「減除股利參考價」，比參考價高，我們沒存，用基準價（差不到一檔）。"""
    from session_close import tick_size

    base, ref = _applied(events, prev_day, prev_close, day)
    return (ref if abs(base - ref) <= tick_size(ref) else base), ref


def _applied(events: Sequence[Event] | None, prev_day: str, prev_close: float, day: str) -> tuple[float, float]:
    base = ref = prev_close
    for ex_date, event_prev, event_base, event_ref in events or ():
        if prev_day < ex_date <= day and abs(event_prev - base) < SAME_PRICE:
            base, ref = event_base, event_ref
    return base, ref
