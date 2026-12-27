"""股數一下子變多／變少的事件：股票分割、變更面額、彌補虧損減資、股票股利（2026-12-27）。

財報的每股盈餘用「公布當時」的股數算；年中股數變了，前後兩份財報的累計 EPS 就不能直接相減、相加、比大小，
要先換成同一個股數（怎麼換見 financials._place）。這裡只負責把兩張事件表整理成「一股變成幾股」：
- price_adjust_events：分割、變更面額、彌補虧損減資＝1 ÷ 還原因子。
  現金減資（退還股款）、分割減資不算：公司真的付錢（資產）出去，會計上照天數加權平均、不回頭改以前的每股盈餘。
- dividend_events：除權＝股票股利那一塊，現金股利和現金增資都不算（現增也是照天數加權）。櫃買的表有「每仟股無償配股」直接用；
  證交所的表沒有：只除權的用 前收盤 ÷ 參考價（有現增就用交易所的開盤基準價，基準價不扣現增），
  除權息同一天的只知道上限（現金那一塊分不開），再看集保每週的總股數：配股的新股在除權後一兩個月內上市，那一週總股數跳幾倍就是幾倍
  （拿櫃買 2026 年知道配股率的逐檔對過）。集保沒有存到那時候的 ratio 給 None，由財報的反推股數決定（financials._place）。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import NamedTuple

import dividend_adjust
import price_adjust
from database import get_connection, initialize_database

NOT_RESTATED = ("現金減資", "退還股款", "分割減資")
MIN_CHANGE = 0.005         # 股數差不到 0.5% 的不管
BASE_TICK = 0.01           # 開盤基準價照升降單位進位，跟參考價差 1% 以內當成同一個價
LISTED_WITHIN_DAYS = 75    # 配股的新股在除權後這麼多天內上市（多半 3～6 週）
TOTAL_LEVEL = 17           # 集保股權分散表的「合計」


class ShareChange(NamedTuple):
    date: str
    ratio: float | None    # 一股變成幾股；None＝只知道不超過 upper
    upper: float
    loss: bool = False     # 彌補虧損減資：事件日是恢復買賣那天，減資基準日更早


def version() -> tuple[str, str, str]:
    """兩張事件表、集保週資料有沒有變。"""
    from fundamentals_daily import tdcc_dates

    return price_adjust.events_version(), dividend_adjust.events_version(), (tdcc_dates(1) or [""])[0]


def _stock_part(prev: float, ref: float, base: float | None, exact: float | None, note: str) -> tuple[float | None, float]:
    if exact:
        return exact, exact
    if base and base >= prev:                      # 基準價沒有往下調：只有現金增資
        return 1.0, 1.0
    upper = prev / (base if base and base / ref - 1 > BASE_TICK else ref)
    # 沒有基準價＝舊資料庫的舊事件（整段重抓完才有）：純現金增資也長這樣，不能當成配股，只記上限
    return (None if "息" in note or not base else upper), upper


def _listed_jump(weeks: list[tuple[str, int]], event: ShareChange) -> float | None:
    """除權後 LISTED_WITHIN_DAYS 天內，集保總股數一週跳最多的那一次是幾倍；超過上限的（現金增資、公司債轉換）不算。"""
    until = (date.fromisoformat(event.date) + timedelta(days=LISTED_WITHIN_DAYS)).isoformat()
    jumps = [now[1] / before[1] for before, now in zip(weeks, weeks[1:]) if event.date <= now[0] <= until and before[1] > 0]
    fits = [j for j in jumps if 1 + MIN_CHANGE <= j <= event.upper * (1 + MIN_CHANGE)]
    return min(max(fits), event.upper) if fits else None


def _weekly_totals(codes: list[str]) -> dict[str, list[tuple[str, int]]]:
    from fundamentals_daily import _schema

    out: dict[str, list[tuple[str, int]]] = {}
    with get_connection() as connection:
        _schema(connection)
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            for r in connection.execute(
                f"SELECT stock_code, data_date, shares FROM tdcc_weekly WHERE level = ? AND stock_code IN ({','.join('?' * len(batch))}) ORDER BY data_date",
                    (TOTAL_LEVEL, *batch)).fetchall():
                out.setdefault(str(r["stock_code"]), []).append((str(r["data_date"]), int(r["shares"])))
    return out


def load() -> dict[str, list[ShareChange]]:
    """{代號: [ShareChange, ...舊到新]}。"""
    initialize_database()
    splits = price_adjust.load_events()
    out: dict[str, dict[str, ShareChange]] = {}
    with get_connection() as connection:
        notes = {(str(r["stock_code"]), str(r["ex_date"])): (str(r["kind"]), str(r["note"] or ""))
                 for r in connection.execute("SELECT stock_code, ex_date, kind, note FROM price_adjust_events").fetchall()}
        dividend_adjust._schema(connection)
        rights = connection.execute(
            "SELECT stock_code, ex_date, prev_close, ref_price, base_price, share_ratio, note FROM dividend_events WHERE note LIKE '%權%'").fetchall()
    for r in rights:
        ratio, upper = _stock_part(float(r["prev_close"]), float(r["ref_price"]), r["base_price"], r["share_ratio"], str(r["note"]))
        if abs(upper - 1) >= MIN_CHANGE:
            out.setdefault(str(r["stock_code"]), {})[str(r["ex_date"])] = ShareChange(str(r["ex_date"]), ratio, upper)
    unknown = sorted(code for code, by_day in out.items() if any(e.ratio is None for e in by_day.values()))
    for code, weeks in _weekly_totals(unknown).items():
        for day, event in out[code].items():
            if event.ratio is None:
                out[code][day] = event._replace(ratio=_listed_jump(weeks, event))
    for code, events in splits.items():
        for day, factor in events:
            kind, note = notes.get((code, day), ("", ""))
            if any(word in note for word in NOT_RESTATED) or abs(1 / factor - 1) < MIN_CHANGE:
                continue
            out.setdefault(code, {})[day] = ShareChange(day, 1 / factor, 1 / factor, kind == "reduction")
    return {code: [by_day[d] for d in sorted(by_day)] for code, by_day in out.items()}
