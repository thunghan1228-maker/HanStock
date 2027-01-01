"""以前每一天、每一檔的法人買賣超和融資、融券餘額（2027-01-01 使用者：每個族群的 K 線圖下面都要有主力、外資、投信、融資）。

2026-09-09 起 chips_daily／margin_balance 每天存整個市場；更早的只替成交值夠大的股票補過（stock_models，一檔一檔補），小型股、冷門族群就缺。
證交所、櫃買中心的官方表一天一張、整個市場都有，由 tw-groups 的排程一次抓齊放在 data 分支 tpex/chips-old/（正式站主機連不到櫃買中心）：
  index.json {days, off, done}；YYYY-MM.json.gz {"days": {日期: {"inst": {代號: [外資, 投信, 自營商]（股）}, "margin": {代號: [融資, 融券]（張）}}}}
這裡把它搬進自己的一張表，**只給族群加總（group_chips）和個股 K 線圖的副圖（stock_models.daily_extras）用**，選股、回測的表不動。
全部搬完就收工；盤中不搬。不抓永豐、不抓 FinMind。"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from chips_daily import _mirror_url
from database import get_connection, initialize_database
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.old_chips")
TW_TZ = timezone(timedelta(hours=8))
FOLDER = "chips-old"
QUIET = (8 * 60 + 30, 13 * 60 + 40)     # 交易日這段時間不搬
STARTUP_DELAY, POLL_SECONDS = 420, 30 * 60
MIN_ROWS = 1200                         # 一天少於這麼多檔＝檔案不對，不收（平常 1,800 檔上下）
CODE = re.compile(r"[1-9]\d{3}")

_started = False
_state: dict[str, Any] = {"lastRunAt": None, "lastResult": None, "lastError": None}


def schema(connection: Any) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS old_chips_daily (
            stock_code TEXT NOT NULL, trade_date TEXT NOT NULL,
            foreign_net INTEGER, trust_net INTEGER, dealer_net INTEGER, margin INTEGER, short INTEGER,
            PRIMARY KEY (stock_code, trade_date)
        ) WITHOUT ROWID"""
    )
    connection.execute("CREATE TABLE IF NOT EXISTS old_chips_days (trade_date TEXT PRIMARY KEY, rows INTEGER NOT NULL, at TEXT NOT NULL)")


def _fetch(url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        body = response.read()
    return json.loads(gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body)


def stored_days() -> set[str]:
    initialize_database()
    with get_connection() as connection:
        schema(connection)
        return {str(row[0]) for row in connection.execute("SELECT trade_date FROM old_chips_days").fetchall()}


def rows_of(day: str, data: dict[str, Any]) -> list[tuple]:
    """一天的檔案 → 要存的列。一般股票才要；數字不對就丟錯，整天不收。"""
    inst, margin = data["inst"], data["margin"]
    codes = {c for c in {**inst, **margin} if CODE.fullmatch(c)}
    if len(codes) < MIN_ROWS:
        raise ValueError(f"{day} 只有 {len(codes)} 檔")
    out = []
    for code in sorted(codes):
        f, t, n = inst.get(code) or (0, 0, 0)               # 法人表上沒有的＝那天法人沒有買賣
        m, s = margin.get(code) or (None, None)             # 融資表上沒有的＝不能融資，不是 0
        out.append((code, day, int(f), int(t), int(n), None if m is None else int(m), None if s is None else int(s)))
    return out


def save_day(day: str, rows: list[tuple]) -> int:
    with get_connection() as connection:
        schema(connection)
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany("INSERT OR REPLACE INTO old_chips_daily VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        connection.execute("INSERT OR REPLACE INTO old_chips_days VALUES (?, ?, ?)", (day, len(rows), datetime.now(TW_TZ).isoformat(timespec="seconds")))
    return len(rows)


def collect(fetch: Callable[[str], Any] | None = None, *, pause: float = 0.3, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """鏡像上有、這裡還沒有的日子搬進來（一個月一個檔，新的先搬）。回 {days: 搬了幾天, left: 鏡像上有但沒搬成的, done: 全部搬完}。"""
    call = fetch or _fetch
    index = call(_mirror_url(f"{FOLDER}/index.json", volatile=True))
    listed = [str(d) for d in index["days"]]
    missing = sorted(set(listed) - stored_days(), reverse=True)
    result: dict[str, Any] = {"days": 0, "errors": []}
    months: dict[str, list[str]] = {}
    for day in missing:
        months.setdefault(day[:7], []).append(day)
    for month, days in months.items():
        try:
            data = call(_mirror_url(f"{FOLDER}/{month}.json.gz", volatile=True))["days"]
        except Exception as error:  # noqa: BLE001
            result["errors"].append(f"{month}: {type(error).__name__}: {error}"[:200])
            continue
        for day in days:
            try:
                save_day(day, rows_of(day, data[day]))
                result["days"] += 1
            except Exception as error:  # noqa: BLE001
                result["errors"].append(f"{day}: {type(error).__name__}: {error}"[:200])
            sleep(pause)
    result["left"] = len(missing) - result["days"]
    result["done"] = bool(index.get("done")) and not result["left"]
    return result


def status() -> dict[str, Any]:
    days = sorted(stored_days())
    return {**_state, "days": len(days), "first": days[0] if days else None, "last": days[-1] if days else None}


def _loop() -> None:
    time.sleep(STARTUP_DELAY)
    while True:
        now = datetime.now(TW_TZ)
        if not (is_trading_day(now.date()) and QUIET[0] <= now.hour * 60 + now.minute < QUIET[1]):
            try:
                got = collect()
                _state.update({"lastRunAt": now.isoformat(timespec="seconds"), "lastResult": got, "lastError": None})
                if got["done"]:
                    logger.info("以前的法人、融資都搬完了")
                    return
            except Exception as error:  # noqa: BLE001
                _state.update({"lastRunAt": now.isoformat(timespec="seconds"), "lastError": f"{type(error).__name__}: {error}"[:200]})
                logger.warning("以前的法人、融資搬不動：%s", _state["lastError"])
        time.sleep(POLL_SECONDS)


def start_old_chips() -> bool:
    global _started
    if _started or os.getenv("HANSTOCK_OLD_CHIPS_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return False
    _started = True
    threading.Thread(target=_loop, name="old-chips", daemon=True).start()
    return True
