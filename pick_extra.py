"""選股頁「當沖率百大」「注意股」的原料（2026-12-31 使用者：照參考版面補這幾頁）。

- 當沖率＝當沖成交股數 ÷ 那天總成交股數：daytrade_rank.py 每天晚上收的上市、上櫃當沖統計 ÷ 官方日K的成交量，全市場每一檔都給，
  哪幾檔算前 100 名由網頁排（要跟別的「前100」用同一套量門檻）。上市、上櫃常常差一兩個小時：用兩邊都有的最近一天，不要只有一邊的排行。
- 注意股：disposition_jail.py 收的證交所、櫃買中心每日公告（收盤後、晚上），附第幾款和原文。那個市場今天還沒公布就用它前一次的，日期寫在 markets。
只讀資料庫，不連外、不問永豐。"""

from __future__ import annotations

import time
from datetime import date as Date, timedelta
from typing import Any

import daytrade_rank
import disposition_jail
from database import get_connection, initialize_database
from list_cache import cached

ATTENTION_BACK = 5          # 注意股公告最多往前找幾個交易日：更久以前的是資料斷了，不拿來充數
KEEP_SECONDS = 300          # 日K是一檔一檔補進來的（不在版本裡）：最晚這麼久重讀一次
NOTE = ("date＝問的那天（沒問＝兩份裡最新的）；daytrade.rows＝[代號, 當沖張數, 當沖率 %, 那天成交張數]，全市場、date 是上市上櫃都公布的最近一天；"
        "attention.rows＝[代號, 市場, 第幾款, 原文]，markets＝各市場是哪一天公布的（今天還沒公布的用前一次）。")


def _is_stock(code: str) -> bool:
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


def _daytrade(connection: Any, day: str | None) -> dict[str, Any] | None:
    row = connection.execute(
        f"""SELECT trade_date FROM daytrade_daily {'WHERE trade_date <= ?' if day else ''}
            GROUP BY trade_date HAVING COUNT(DISTINCT market) >= 2 ORDER BY trade_date DESC LIMIT 1""", (day,) if day else ()).fetchone()
    if row is None:
        return None
    found = str(row["trade_date"])
    shares = {str(r["stock_code"]): int(r["dt_shares"]) for r in connection.execute(
        "SELECT stock_code, dt_shares FROM daytrade_daily WHERE trade_date = ?", (found,)).fetchall()}
    codes = sorted(c for c in shares if _is_stock(c))
    volume: dict[str, float] = {}
    for start in range(0, len(codes), 400):
        batch = codes[start:start + 400]
        for r in connection.execute(
                f"SELECT stock_code, volume FROM bars_1d WHERE stock_code IN ({','.join('?' for _ in batch)}) AND bar_time >= ? AND bar_time < ?",
                (*batch, found, f"{found}z")).fetchall():
            volume[str(r["stock_code"])] = float(r["volume"] or 0)
    rows = [[c, round(shares[c] / 1000), round(shares[c] / (volume[c] * 1000) * 100, 2), round(volume[c])] for c in codes if volume.get(c, 0) > 0]
    return {"date": found, "rows": rows}


def _attention(day: str | None) -> dict[str, Any] | None:
    since = ((Date.fromisoformat(day) if day else Date.today()) - timedelta(days=60 if day else 400)).isoformat()
    notices = [n for n in disposition_jail.load_notices(since) if not day or n["date"] <= day]
    if not notices:
        return None
    last: dict[str, str] = {}
    for n in notices:
        last[n["market"]] = max(last.get(n["market"], ""), n["date"])
    newest = max(last.values())
    ok = set(disposition_jail.trading_days_back(newest, ATTENTION_BACK))
    markets = {m: d for m, d in last.items() if d in ok or d == newest}
    rows = sorted([n["code"], n["market"], n["clauses"], n["info"]] for n in notices if markets.get(n["market"]) == n["date"])
    return {"date": newest, "markets": markets, "rows": rows}


def _version(connection: Any) -> tuple[Any, ...]:
    a = connection.execute("SELECT MAX(trade_date) AS d, COUNT(*) AS n, MAX(updated_at) AS u FROM daytrade_daily").fetchone()
    b = connection.execute("SELECT MAX(trade_date) AS d, COUNT(*) AS n FROM jail_notice").fetchone()
    return a["d"], a["n"], a["u"], b["d"], b["n"], int(time.time() // KEEP_SECONDS)


def payload(day: str | None = None) -> dict[str, Any]:
    """day 沒給＝最新的；有給＝那一天（含）以前最近的一次（選股頁切到「前一天」）。"""
    initialize_database()
    with get_connection() as connection:
        daytrade_rank._schema(connection)
        disposition_jail._schema(connection)
        version = _version(connection)

    def build() -> dict[str, Any]:
        with get_connection() as inner:
            dt = _daytrade(inner, day)
        at = _attention(day)
        return {"status": "ok", "date": day or max([x["date"] for x in (dt, at) if x], default=None), "daytrade": dt, "attention": at, "note": NOTE}

    return cached(("pick_extra", day or ""), version, build)
