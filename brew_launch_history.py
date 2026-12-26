"""醞釀／發動每日保存（2026-09-25 使用者：今天醞釀 36 檔、發動 15 檔，明天會不會不見？要永久保存）。

醞釀是「上一個交易日收盤」算出來的名單，每個交易日都不一樣；發動是盤中即時判斷的，
收盤後價格一停就沒有「現在正在發動」這回事。所以這裡把兩種都存進 SQLite：
  - 醞釀快照：每個交易日第一次算出醞釀名單就存（一天一份，重算不覆蓋）
  - 發動紀錄：盤中每 30 秒用證交所 MIS 即時報價（跟首頁同一個來源）掃 67 個族群全部股票，
    一檔股票一天第一次符合發動就記一筆（時間、價格、漲幅、均線分數、周轉率、量比）；
    同一檔今天可以分好幾次發動（發動→回落→再發動，2026-09-29 使用者：時間要跟著最新那次更新）——
    第一次的 recorded_at 永久保留不會被蓋掉（回查用），每次「從沒發動變發動」另外更新
    latest_recorded_at 跟當次的價格／分數／細節（讓還在發動中的股票看得到「這一次」是幾點開始的）。
發動條件跟前端 brewLiveMetrics 一模一樣；金融股（後端標 skipped）不算。
前端醞釀／發動分頁的「昨天／前天」看的就是這裡存的資料；今天的發動也會把「盤中曾經發動、
現在回落」的一起列出來。
保存功能上線前的日子、或程式那天沒在跑：開機時（以及每天 15:30 後）用日K回推最近幾個交易日——
醞釀快照照那天盤前的算法補；發動用收盤價判斷（收盤過箱頂、收盤均線分數夠、全天量夠），標 eod＝收盤回推，
盤中曾發動又回落的補不回來。同一檔同一天只留一筆，已有盤中紀錄的不會被蓋掉。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from database import get_connection, initialize_database
from stock_groups import SPECIAL_GROUP_NAMES, STOCK_GROUPS
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.brew_launch_history")
TW_TZ = timezone(timedelta(hours=8))
POLL_SECONDS = max(15, int(os.getenv("HANSTOCK_BREW_LAUNCH_SCAN_SECONDS", "30")))
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
MIS_CHUNK = 80
MARKET_OPEN_MINUTE = 9 * 60
MARKET_SCAN_END_MINUTE = 13 * 60 + 35  # 13:30 收盤，最後一盤成交後再掃幾分鐘
CLOSING_AUCTION_START = "13:25:00"  # 13:25～13:30 收盤集合競價：證交所只揭示試撮價，不是真的成交
CLOSING_AUCTION_END = "13:30:00"
CLOSING_AUCTION_CHECK_FROM = "13:26:00"  # 清假紀錄：這之後記的才核對收盤價（13:25 那一分鐘可能是 13:25 前最後成交才掃到的）
CLOSING_CHECK_AFTER = "13:31:00"  # 收盤價出來以後才核對
BREW_DETAIL_KEYS = ("prevClose", "boxHigh", "boxLow", "boxRangePct", "maSpreadPct", "score")
LAUNCH_DETAIL_KEYS = ("changePct", "boxHigh", "projTurnoverPct", "volRatio", "brewing", "eod", "limitUp", "limitDown",
                      "strengthPct", "netAmount", "holderLabel")
BACKFILL_DAYS = max(0, int(os.getenv("HANSTOCK_BREW_LAUNCH_BACKFILL_DAYS", "3")))  # 用日K回推最近幾個交易日
BACKFILL_MINUTE = 15 * 60 + 30  # 每天 15:30 後（當天日K進來了）再回推一次，把當天掃描漏掉的補齊
DAY_COMPLETE_RATIO = 0.75  # 那天的日K要有這麼多比例的族群股才算完整（上櫃還沒補進來就先不回推）

_started = False
_lock = threading.Lock()
_state: dict[str, Any] = {"lastPollAt": None, "lastPollResult": None, "lastError": None, "backfill": None, "backfillDate": None}


def _enabled() -> bool:
    return os.getenv("HANSTOCK_BREW_LAUNCH_SCAN_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


# ------------------------------------------------------------------ 資料表

def _schema(connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS brew_launch_daily (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL,
            stock_code TEXT NOT NULL,
            kind TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            price REAL,
            score INTEGER,
            detail_json TEXT
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_brew_launch_daily_date_kind ON brew_launch_daily(trade_date, kind)")
    columns = {str(r["name"]) for r in connection.execute("PRAGMA table_info(brew_launch_daily)").fetchall()}
    if "id" not in columns:
        # 舊表結構是 (trade_date, stock_code, kind) 當主鍵，同一檔同一天只能有一筆；
        # 2026-09-29 使用者：同一檔股票今天可以分好幾次發動，每一次都要各自留一筆、不能互相蓋掉——
        # 改成允許同一檔同一天多筆，舊資料原封不動搬過去（不管舊表有沒有 latest_recorded_at 欄位都只取共同欄位）。
        connection.execute("ALTER TABLE brew_launch_daily RENAME TO brew_launch_daily_old")
        connection.execute(
            """CREATE TABLE brew_launch_daily (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL, stock_code TEXT NOT NULL, kind TEXT NOT NULL,
                recorded_at TEXT NOT NULL, price REAL, score INTEGER, detail_json TEXT
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_brew_launch_daily_date_kind ON brew_launch_daily(trade_date, kind)")
        connection.execute(
            "INSERT INTO brew_launch_daily (trade_date, stock_code, kind, recorded_at, price, score, detail_json) "
            "SELECT trade_date, stock_code, kind, recorded_at, price, score, detail_json FROM brew_launch_daily_old"
        )
        connection.execute("DROP TABLE brew_launch_daily_old")


def _rows(connection, trade_date: str, kind: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT stock_code, recorded_at, price, score, detail_json FROM brew_launch_daily WHERE trade_date = ? AND kind = ? ORDER BY recorded_at, stock_code",
        (trade_date, kind),
    ).fetchall()
    out = []
    for row in rows:
        group, name = group_and_name(str(row["stock_code"]))
        out.append({
            "code": str(row["stock_code"]), "name": name, "group": group, "recordedAt": row["recorded_at"],
            "price": row["price"], "score": row["score"], **(json.loads(row["detail_json"]) if row["detail_json"] else {}),
        })
    return out


def record_brew_snapshot(payload: dict[str, Any]) -> int:
    """把這個交易日的醞釀名單存起來（已經有這天的就不動）。回傳新增筆數。"""
    session = str(payload.get("session") or "")
    stocks = payload.get("stocks") or {}
    if not session or not stocks:
        return 0
    initialize_database()
    recorded_at = datetime.now(TW_TZ).isoformat(timespec="seconds")
    with get_connection() as connection:
        _schema(connection)
        exists = connection.execute(
            "SELECT 1 FROM brew_launch_daily WHERE trade_date = ? AND kind = 'brew' LIMIT 1", (session,)
        ).fetchone()
        if exists:
            return 0
        before = connection.total_changes
        connection.executemany(
            "INSERT OR IGNORE INTO brew_launch_daily (trade_date, stock_code, kind, recorded_at, price, score, detail_json) VALUES (?, ?, 'brew', ?, ?, ?, ?)",
            [
                (session, code, recorded_at, info.get("prevClose"), info.get("score"),
                 json.dumps({k: info.get(k) for k in BREW_DETAIL_KEYS}, ensure_ascii=False))
                for code, info in stocks.items() if info.get("brewing") and not info.get("skipped")
            ],
        )
        return connection.total_changes - before


def record_launches(trade_date: str, rows: list[dict[str, Any]], recorded_at: str) -> int:
    """收盤價回推（backfill）專用：只幫「今天完全沒有任何發動紀錄」的股票補一筆；已經有盤中紀錄
    （不管幾筆）的股票不動，不能讓收盤價回推蓋掉或摻進盤中已經記到的紀錄。"""
    with get_connection() as connection:
        _schema(connection)
        existing = {str(r["stock_code"]) for r in connection.execute(
            "SELECT DISTINCT stock_code FROM brew_launch_daily WHERE trade_date = ? AND kind = 'launch'", (trade_date,)
        ).fetchall()}
        fresh = [row for row in rows if row["code"] not in existing]
        connection.executemany(
            "INSERT INTO brew_launch_daily (trade_date, stock_code, kind, recorded_at, price, score, detail_json) VALUES (?, ?, 'launch', ?, ?, ?, ?)",
            [
                (trade_date, row["code"], recorded_at, row["price"], row["score"],
                 json.dumps({k: row.get(k) for k in LAUNCH_DETAIL_KEYS}, ensure_ascii=False))
                for row in fresh
            ],
        )
        return len(fresh)


def record_launch_episode(trade_date: str, rows: list[dict[str, Any]], recorded_at: str) -> int:
    """盤中即時掃描專用：這些股票這一輪「從沒發動變發動」，各自新增一筆（不是覆蓋）。
    2026-09-29 使用者：同一檔股票今天可以分好幾次發動（發動→回落→再發動），每一次都要留下自己的紀錄，
    不能把稍早的（尤其是第一次）蓋掉——所以這裡永遠是新增，不會動到任何一筆舊紀錄。"""
    with get_connection() as connection:
        _schema(connection)
        connection.executemany(
            "INSERT INTO brew_launch_daily (trade_date, stock_code, kind, recorded_at, price, score, detail_json) VALUES (?, ?, 'launch', ?, ?, ?, ?)",
            [
                (trade_date, row["code"], recorded_at, row["price"], row["score"],
                 json.dumps({k: row.get(k) for k in LAUNCH_DETAIL_KEYS}, ensure_ascii=False))
                for row in rows
            ],
        )
        return len(rows)


def purge_false_relaunches(
    *, trade_date: str | None = None, dry_run: bool = True, payload: dict[str, Any] | None = None,
    bars_loader: Callable[[str], list[dict[str, Any]]] | None = None,
    closing_loader: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """2026-10-05 使用者：把當天確定是假的「重新發動」紀錄刪掉（修正前報價怪掉灌進去的，鼎元漲停鎖死
    一早上記了 14 筆）。同一檔第二筆以後的每一筆，看它跟前一筆（留下來的）之間的 1 分K：有成交的價格從沒跌到箱頂
    （含）以下、用那段最低價算的均線分數也還在門檻以上（分數只會隨價格越低越少，量是累積的不會變少），
    就代表中間根本沒回落，這筆是假的，刪掉。中間有任何一根 1 分K 跌到箱頂以下、分數掉下門檻、或抓不到
    1 分K 的，都保留；第一筆不看這一條。只能清醞釀資料那個交易日（要用當天的均線合計算分數）。
    收盤後另外核對收盤試撮時段（13:26 以後）記到的紀錄（包括當天第一筆）：那段沒有真的成交，只有 13:30
    收盤那一盤是真的，收盤那一盤沒成交、或收盤價不符合發動條件的，就是試撮價造成的假紀錄，刪掉；
    證交所報價抓不到這檔的不能確定，保留。
    dry_run=True 只回報會刪哪些、不動資料。"""
    if payload is None:
        from brew_launch import get_brew_launch

        payload = get_brew_launch()
    session = str(payload.get("session") or "")
    trade_date = trade_date or session
    if not session or trade_date != session:
        return {"status": "error", "reason": f"只能清醞釀資料的交易日 {session or '（沒有）'}", "tradeDate": trade_date}
    rules = payload["rules"]
    stocks = payload.get("stocks") or {}
    periods = list(rules["maPeriods"])
    min_score = int(rules["launchMinScore"])
    if bars_loader is None:
        from stock_history_service import get_stock_history_bars_1m

        def bars_loader(code: str) -> list[dict[str, Any]]:
            bars = get_stock_history_bars_1m(code, calendar_days=3).get("bars") or []
            return [b for b in bars if datetime.fromtimestamp(int(b["ts"]) / 1000, TW_TZ).strftime("%Y-%m-%d") == trade_date]

    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        records = connection.execute(
            "SELECT id, stock_code, recorded_at FROM brew_launch_daily WHERE trade_date = ? AND kind = 'launch' ORDER BY stock_code, recorded_at, id",
            (trade_date,),
        ).fetchall()
    by_code: dict[str, list[Any]] = {}
    for row in records:
        by_code.setdefault(str(row["stock_code"]), []).append(row)
    errors: list[dict[str, str]] = []
    now = now or datetime.now(TW_TZ)
    closed = (now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S")) >= (trade_date, CLOSING_CHECK_AFTER)
    auction_codes = sorted(code for code, recs in by_code.items()
                           if any(str(r["recorded_at"])[11:19] >= CLOSING_AUCTION_CHECK_FROM for r in recs))
    closing: dict[str, dict[str, Any]] = {}
    if auction_codes and closed:
        try:
            closing = (closing_loader or (lambda codes: _closing_quotes(codes, trade_date)))(auction_codes)
        except Exception as error:  # noqa: BLE001
            errors.append({"code": "收盤報價", "error": f"{type(error).__name__}: {error}"[:200]})
    to_delete: list[int] = []
    by_stock: dict[str, dict[str, Any]] = {}
    for code, recs in by_code.items():
        info = stocks.get(code)
        if not info or info.get("skipped") or not info.get("maSums") or (len(recs) < 2 and code not in closing):
            continue
        bars: list[dict[str, Any]] | None = None
        if len(recs) >= 2:
            try:
                bars = sorted(bars_loader(code), key=lambda b: int(b["ts"]))
            except Exception as error:  # noqa: BLE001
                errors.append({"code": code, "error": f"{type(error).__name__}: {error}"[:200]})
        box_high = float(info.get("boxHigh") or 0)
        removed: list[str] = []
        auction_removed: list[str] = []
        kept_prev = None
        for cur in recs:
            hms = str(cur["recorded_at"])[11:19]
            fake = False
            if kept_prev is not None and bars is not None and box_high > 0:
                start = datetime.fromisoformat(str(kept_prev["recorded_at"])).replace(second=0, microsecond=0)
                end = datetime.fromisoformat(str(cur["recorded_at"]))
                window = [b for b in bars if start.timestamp() * 1000 <= int(b["ts"]) < end.timestamp() * 1000]
                if window:                                  # 查不到 1 分K：不能確定，保留
                    # 2026-10-05：1 分K 改從 Yahoo 補的時候價格是 float32（69.3 變 69.30000305175781），
                    # 剛好跌到箱頂 69.3 會被當成還在箱頂上；證交所價格最多 4 位小數，先四捨五入
                    low = round(min(float(b["low"]) for b in window), 4)
                    fake = low > box_high and live_score(info["maSums"], low, periods) >= min_score   # 中間沒回落過
            if not fake and code in closing and hms >= CLOSING_AUCTION_CHECK_FROM and not _closing_trade_launch(info, closing[code], rules):
                fake = True
                auction_removed.append(hms)
            if fake:
                to_delete.append(int(cur["id"]))
                removed.append(hms)
            else:
                kept_prev = cur
        by_stock[code] = {"before": len(recs), "removed": len(removed), "after": len(recs) - len(removed),
                          "removedTimes": removed, "closingAuctionTimes": auction_removed}
    if to_delete and not dry_run:
        with get_connection() as connection:
            connection.executemany("DELETE FROM brew_launch_daily WHERE id = ? AND kind = 'launch'", [(i,) for i in to_delete])
    return {"status": "ok", "tradeDate": trade_date, "dryRun": dry_run, "removed": len(to_delete),
            "stocks": {code: v for code, v in by_stock.items() if v["removed"]}, "checked": len(by_stock), "errors": errors,
            "closingCheck": {"ran": bool(closing), "waitingForClose": bool(auction_codes) and not closed,
                             "quotes": {code: {k: q.get(k) for k in ("price", "quoteTime", "priceSource", "volume")} for code, q in closing.items()}}}


def _closing_quotes(codes: list[str], trade_date: str) -> dict[str, dict[str, Any]]:
    """收盤後證交所 MIS 的報價（隔天開盤前都還是那天的），只留那個交易日的。"""
    quotes = fetch_mis_quotes(codes, _markets(codes))
    return {code: quote for code, quote in quotes.items() if quote.get("quoteDate") == trade_date}


def _closing_trade_launch(info: dict[str, Any], quote: dict[str, Any], rules: dict[str, Any]) -> bool:
    """13:30 收盤那一盤真的有成交，而且收盤價（含全天量）符合發動條件。"""
    if quote.get("priceSource") != "trade" or str(quote.get("quoteTime") or "") < CLOSING_AUCTION_END:
        return False
    return evaluate_launch(info, quote, rules) is not None


def launched_codes(trade_date: str) -> set[str]:
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute(
            "SELECT stock_code FROM brew_launch_daily WHERE trade_date = ? AND kind = 'launch'", (trade_date,)
        ).fetchall()
    return {str(row["stock_code"]) for row in rows}


def backfill_holder_force(dates: list[str] | None = None, *, limit_dates: int = 10) -> dict[str, Any]:
    """2026-10-03 使用者：「今天曾發動」列表的盤中大戶力整排都是「—」。根因：補這個欄位的
    scan_once() 改法（2026-10-03 上線）是在那天收盤後才上線的，上線前盤中就記下來的發動永久紀錄
    detail_json 裡根本沒有 strengthPct 這些欄位，不會因為後來上線就自動補上——這裡用當時存的
    trade_date 重新查一次主力排行（整個交易日累計，跟後來「今天／昨天／前天」大戶力分頁看到的
    是同一份資料）補回去。冪等：strengthPct 已經有值（不是 None）的列不會重查；查不到資料的
    還是 None，之後主力資料更完整了可以再跑一次。"""
    from main_force_store import load_main_force_ranking

    initialize_database()
    summary: dict[str, Any] = {"at": datetime.now(TW_TZ).isoformat(timespec="seconds"), "days": []}
    with get_connection() as connection:
        _schema(connection)
        target_dates = dates
        if target_dates is None:
            rows = connection.execute(
                "SELECT DISTINCT trade_date FROM brew_launch_daily WHERE kind = 'launch' ORDER BY trade_date DESC LIMIT ?",
                (max(1, int(limit_dates)),),
            ).fetchall()
            target_dates = [str(row["trade_date"]) for row in rows]
        for day in target_dates:
            day_rows = connection.execute(
                "SELECT id, stock_code, detail_json FROM brew_launch_daily WHERE trade_date = ? AND kind = 'launch'", (day,)
            ).fetchall()
            details_by_id = {row["id"]: (json.loads(row["detail_json"]) if row["detail_json"] else {}) for row in day_rows}
            candidates = [row for row in day_rows if details_by_id[row["id"]].get("strengthPct") is None]
            if not candidates:
                summary["days"].append({"date": day, "rows": len(day_rows), "candidates": 0, "updated": 0})
                continue
            codes = sorted({str(row["stock_code"]) for row in candidates})
            try:
                ranking = load_main_force_ranking(day, codes=codes)
            except Exception as error:  # noqa: BLE001
                summary["days"].append({
                    "date": day, "rows": len(day_rows), "candidates": len(candidates), "updated": 0,
                    "error": f"{type(error).__name__}: {error}"[:200],
                })
                continue
            holder_by_code = {row["code"]: row for row in ranking}
            updated = 0
            for row in candidates:
                holder = holder_by_code.get(str(row["stock_code"]))
                if not holder:
                    continue
                detail = details_by_id[row["id"]]
                detail["strengthPct"] = holder.get("strengthPct")
                detail["netAmount"] = holder.get("netAmount")
                detail["holderLabel"] = holder.get("holderLabel")
                connection.execute(
                    "UPDATE brew_launch_daily SET detail_json = ? WHERE id = ?",
                    (json.dumps(detail, ensure_ascii=False), row["id"]),
                )
                updated += 1
            summary["days"].append({"date": day, "rows": len(day_rows), "candidates": len(candidates), "updated": updated})
    return summary


def history(*, days: int = 10, date: str | None = None) -> dict[str, Any]:
    """{dates: [最近的在前], days: {date: {brew: [...], launch: [...]}}}；指定 date 就只回那天。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        if date:
            dates = [date]
        else:
            rows = connection.execute(
                "SELECT DISTINCT trade_date FROM brew_launch_daily ORDER BY trade_date DESC LIMIT ?", (max(1, min(int(days), 60)),)
            ).fetchall()
            dates = [str(row["trade_date"]) for row in rows]
        days_out = {day: {"brew": _rows(connection, day, "brew"), "launch": _rows(connection, day, "launch")} for day in dates}
    for day, rows_of_day in days_out.items():
        _attach_day_close(day, rows_of_day["launch"])
    return {"status": "ok", "dates": dates, "days": days_out}


def _attach_day_close(day: str, launch: list[dict[str, Any]]) -> None:
    """發動紀錄補上那天的收盤（日K進來以後才有）：closeAbove＝收盤還站在箱頂上（收盤時仍是發動），
    False＝盤中發動過、收盤跌回箱頂下（曾發動）。2026-10-13 使用者：發動和曾經發動要分開標示。"""
    codes = sorted({str(r["code"]) for r in launch})
    if not codes:
        return
    bars = _day_bars(codes, day)
    for r in launch:
        bar = bars.get(str(r["code"]))
        if not bar:
            continue
        r["dayClose"] = bar[0]
        box_high = r.get("boxHigh")
        if box_high:
            r["closeAbove"] = bar[0] > float(box_high)


# ------------------------------------------------------------------ 用日K回推（上線前的日子／當天沒掃到）

def _past_bar_dates(session: str, limit: int, *, include_session: bool) -> list[str]:
    """日K表裡 session 之前（含 session 當天要 include_session）最近的幾個交易日，新的在前。"""
    if limit <= 0:
        return []
    from daily_bars_store import recent_bar_dates

    return recent_bar_dates(limit, before=session, include_before=include_session)


def _day_bars(codes: list[str], day: str) -> dict[str, tuple[float, int]]:
    """{代號: (收盤, 全天量張)}：那天的日K。"""
    out: dict[str, tuple[float, int]] = {}
    with get_connection() as connection:
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            rows = connection.execute(
                f"SELECT stock_code, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ? || 'z' AND stock_code IN ({','.join('?' for _ in batch)})",
                (day, day, *batch),
            ).fetchall()
            for row in rows:
                out[str(row["stock_code"]).strip().upper()] = (float(row["close"]), int(row["volume"] or 0))
    return out


def purge_non_trading_days() -> list[str]:
    """把存到非交易日（週末、國定假日）名下的紀錄清掉：休市日曆補上之前，程式只看星期幾，
    中秋節那天（2026-09-25）凌晨就存了一份醞釀快照，前端會多出一個「那天沒有股票發動」的假日子。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT DISTINCT trade_date FROM brew_launch_daily").fetchall()
        bad = sorted(str(row["trade_date"]) for row in rows if not is_trading_day(str(row["trade_date"])))
        for day in bad:
            connection.execute("DELETE FROM brew_launch_daily WHERE trade_date = ?", (day,))
    return bad


def backfill_past_days(*, session: str | None = None, days: int | None = None, now: datetime | None = None) -> dict[str, Any]:
    """用日K回推最近幾個交易日的紀錄（保存功能上線前的日子，或那天程式沒在跑）。
    醞釀快照：那天盤前用「那天之前」的日K算的名單，跟當天看到的一樣（已經有就不動）。
    發動：那天收盤價過箱頂、收盤均線分數 ≥ 11、全天量夠（周轉或量比），標 eod＝收盤回推；
    盤中曾發動又回落的補不回來。同一檔同一天只留一筆，已有盤中紀錄的不會被蓋掉。
    session 當天要 15:30 後（那天的日K進來了）才回推；那天的日K還不完整（上櫃沒補進來）就先跳過。"""
    from brew_launch import compute_brew_launch, group_codes, session_date

    now = now or datetime.now(TW_TZ)
    session = session or session_date(now)
    today = now.strftime("%Y-%m-%d")
    include_session = today > session or (today == session and now.hour * 60 + now.minute >= BACKFILL_MINUTE)
    codes = group_codes()
    summary: dict[str, Any] = {"session": session, "at": now.isoformat(timespec="seconds"), "purged": purge_non_trading_days(), "days": []}
    for day in _past_bar_dates(session, BACKFILL_DAYS if days is None else days, include_session=include_session):
        day_bars = _day_bars(codes, day)
        if len(day_bars) < DAY_COMPLETE_RATIO * len(codes):
            summary["days"].append({"date": day, "status": "skipped", "reason": f"那天的日K只有 {len(day_bars)}/{len(codes)} 檔，還不完整"})
            continue
        payload = compute_brew_launch(session=day)
        brew_added = record_brew_snapshot(payload)
        rules = payload["rules"]
        launched: list[dict[str, Any]] = []
        for code, info in (payload.get("stocks") or {}).items():
            bar = day_bars.get(code)
            if not bar or info.get("skipped"):
                continue
            metrics = evaluate_launch(info, {"price": bar[0], "prevClose": info.get("prevClose"), "volume": bar[1]}, rules)
            if metrics:
                launched.append({"code": code, **metrics, "eod": True})
        launch_added = record_launches(day, launched, f"{day}T13:30:00+08:00") if launched else 0
        summary["days"].append({"date": day, "status": "ok", "brewAdded": brew_added, "eodLaunches": len(launched), "launchAdded": launch_added})
    return summary


def _backfill_due(now: datetime) -> bool:
    """開機先回推一次；之後每天 15:30 後再一次（那天的日K進來後，把當天掃描漏掉的用收盤價補齊）。"""
    if _state.get("backfillDate") is None:
        return True
    return now.hour * 60 + now.minute >= BACKFILL_MINUTE and _state["backfillDate"] != now.strftime("%Y-%m-%d")


def _run_backfill(now: datetime) -> None:
    try:
        _state["backfill"] = backfill_past_days(now=now)
    except Exception as error:  # noqa: BLE001
        _state["backfill"] = {"status": "error", "at": now.isoformat(timespec="seconds"), "error": f"{type(error).__name__}: {error}"[:300]}
        logger.exception("醞釀／發動日K回推失敗")
    # 15:30 前跑的（開機）不算當天那次，15:30 後還要再跑一次
    _state["backfillDate"] = now.strftime("%Y-%m-%d") if now.hour * 60 + now.minute >= BACKFILL_MINUTE else ""


# ------------------------------------------------------------------ 發動判斷（跟前端同一套）

_group_by_code: dict[str, tuple[str, str]] = {}
# 2026-10-05 使用者：創高黑龍的今日名單裡，不在族群表的股票（聯傑、宏齊、南茂…）股名欄只顯示代號。
# 族群表找不到的改查 stocks 資料表（日K收集時存的官方中文股名），一小時重讀一次；
# 讀失敗或表還是空的（剛開機）一分鐘後再試。
DB_NAMES_TTL = 3600
_db_names: dict[str, str] = {}
_db_names_state: dict[str, Any] = {"path": None, "at": 0.0}
_db_names_lock = threading.Lock()


def _db_stock_name(code: str) -> str | None:
    import database

    path, now = str(database.DATABASE_PATH), time.time()
    with _db_names_lock:
        if _db_names_state["path"] != path or now - _db_names_state["at"] > DB_NAMES_TTL:
            fresh: dict[str, str] = {}
            try:
                initialize_database()
                with get_connection() as connection:
                    for row in connection.execute("SELECT stock_code, stock_name FROM stocks"):
                        key, name = str(row["stock_code"]).strip().upper(), str(row["stock_name"] or "").strip()
                        if name and name.upper() != key:
                            fresh[key] = name
            except Exception:  # noqa: BLE001
                logger.warning("讀 stocks 股名失敗，一分鐘後再試", exc_info=True)
            _db_names.clear()
            _db_names.update(fresh)
            _db_names_state.update(path=path, at=now if fresh else now - DB_NAMES_TTL + 60)
        return _db_names.get(code)


def group_and_name(code: str) -> tuple[str, str]:
    if not _group_by_code:
        for name, members in STOCK_GROUPS.items():
            if name in SPECIAL_GROUP_NAMES:
                continue
            for member_code, stock_name in members:
                _group_by_code.setdefault(str(member_code).strip().upper(), (name, str(stock_name)))
    hit = _group_by_code.get(code)
    if hit:
        return hit
    return "", _db_stock_name(str(code).strip().upper()) or code


def in_scan_window(now: datetime) -> bool:
    if not is_trading_day(now):  # 週末、國定假日不開盤
        return False
    minute = now.hour * 60 + now.minute
    return MARKET_OPEN_MINUTE <= minute < MARKET_SCAN_END_MINUTE


def live_score(ma_sums: dict[str, Any], price: float, periods: list[int]) -> int:
    mas = {p: (float(ma_sums[str(p)]) + price) / p for p in periods}
    ordered = sorted(mas)
    return sum(1 for i in range(len(ordered)) for j in range(i + 1, len(ordered)) if mas[ordered[i]] > mas[ordered[j]])


def evaluate_launch(info: dict[str, Any], quote: dict[str, Any], rules: dict[str, Any]) -> dict[str, Any] | None:
    price = quote.get("price")
    if not price or price <= 0 or info.get("skipped"):
        return None
    box_high = float(info.get("boxHigh") or 0)
    if box_high <= 0 or price <= box_high:
        return None
    score = live_score(info["maSums"], price, list(rules["maPeriods"]))
    if score < int(rules["launchMinScore"]):
        return None
    # 2026-10-04 使用者：周轉率／量比直接用盤中實際累積量，不再依已過時間換算成全天預估量（前端同步關掉）；
    # 永久紀錄的 projTurnoverPct 這個 key 沿用，內容是實際累積周轉率。
    volume = float(quote.get("volume") or 0)
    shares = float(info.get("sharesLots") or 0)
    avg5 = float(info.get("avgVol5") or 0)
    proj_turnover = volume / shares * 100 if shares > 0 else None
    vol_ratio = volume / avg5 if avg5 > 0 else None
    volume_ok = (proj_turnover is not None and proj_turnover >= float(rules["turnoverMinPct"])) or \
        (vol_ratio is not None and vol_ratio >= float(rules["volumeRatioMin"]))
    if not volume_ok:
        return None
    prev_close = quote.get("prevClose")
    return {
        "price": price, "score": score, "boxHigh": box_high,
        "changePct": round((price / prev_close - 1) * 100, 2) if prev_close else None,
        "projTurnoverPct": round(proj_turnover, 2) if proj_turnover is not None else None,
        "volRatio": round(vol_ratio, 2) if vol_ratio is not None else None,
        "brewing": bool(info.get("brewing")),
        # 2026-10-02 使用者：永久紀錄的發動列表漲跌幅欄也要能顯示紅底白字（跟即時的發動列表一樣）；
        # EOD收盤回推那條路徑（quote只有price/prevClose/volume）沒有這兩個欄位，quote.get會安全拿到None。
        "limitUp": bool(quote.get("limitUp")),
        "limitDown": bool(quote.get("limitDown")),
    }


def _miss_detail(info: dict[str, Any], quote: dict[str, Any], rules: dict[str, Any]) -> dict[str, Any]:
    """本來在發動中的股票這一輪為什麼判斷不在發動（給 /scan 狀態查問題用）。"""
    price = float(quote.get("price") or 0)
    box_high = float(info.get("boxHigh") or 0)
    score = live_score(info["maSums"], price, list(rules["maPeriods"])) if price > 0 else None
    volume = float(quote.get("volume") or 0)
    shares = float(info.get("sharesLots") or 0)
    reason = "belowBox" if price <= box_high else "score" if score is not None and score < int(rules["launchMinScore"]) else "volume"
    return {"reason": reason, "price": price, "boxHigh": box_high, "score": score, "volume": volume,
            "turnoverPct": round(volume / shares * 100, 2) if shares > 0 else None,
            "priceSource": quote.get("priceSource"), "quoteTime": quote.get("quoteTime")}


# ------------------------------------------------------------------ 證交所 MIS 即時報價（跟首頁同來源）

def _num(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if number == number and number > 0 else None


def _book(value: Any) -> float | None:
    return _num(str(value or "").split("_")[0])


def _default_fetcher(url: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "Referer": "https://mis.twse.com.tw/stock/index.jsp",
        "User-Agent": "Mozilla/5.0 (compatible; HanStock/1.0)",
    })
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
        return json.load(response)


def fetch_mis_quotes(codes: list[str], markets: dict[str, str], *, fetcher: Callable[[str], Any] | None = None,
                     now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """{代號: {price, prevClose, volume(張), quoteDate, quoteTime}}；市場別不確定的上市、上櫃都問。
    沒成交的那盤 z 是 "-"：漲停鎖死只剩委買、跌停只剩委賣，用委買／委賣推算（跟首頁一樣）。
    盤前試撮（交易日 08:30～09:00）還沒有成交量，委買委賣就是試撮的價，照用、標 priceSource＝preopen（2026-11-23 使用者）。"""
    call = fetcher or _default_fetcher
    preopen = _preopen_window(now)
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(codes), MIS_CHUNK):
        channels: list[str] = []
        for code in codes[start:start + MIS_CHUNK]:
            market = (markets.get(code) or "").upper()
            channels += [f"tse_{code}.tw"] if market == "TSE" else [f"otc_{code}.tw"] if market == "OTC" else [f"tse_{code}.tw", f"otc_{code}.tw"]
        params = urllib.parse.urlencode({"ex_ch": "|".join(channels), "json": "1", "delay": "0", "_": str(int(time.time() * 1000))})
        payload = call(f"{MIS_URL}?{params}")
        for item in (payload.get("msgArray") or []) if isinstance(payload, dict) else []:
            code = str(item.get("c") or "").strip().upper()
            if not code:
                continue
            prev_close = _num(item.get("y"))
            price = _num(item.get("z"))
            source = "trade"
            if price is None:
                bid, ask = _book(item.get("b")), _book(item.get("a"))
                # 2026-10-05：千附委買委賣平均算出 69.30000000000001（例如 69.2／69.4），比箱頂 69.3 多一點點就被當成過箱頂；
                # 證交所價格最多 4 位小數，平均價四捨五入到 4 位
                price = bid if bid and not ask else ask if ask and not bid else round((bid + ask) / 2, 4) if bid and ask else None
                source = "mid" if bid and ask else "book"      # mid＝委買委賣兩邊都有、取中間（推估的，不是成交價）
                if preopen and price is not None and not int(_num(item.get("v")) or 0):
                    # 2026-11-23 使用者：盤前 08:30 開始撮合，首頁卻停在昨收到 08:45。下面那條「一整天沒成交＝平盤」把試撮的委買委賣
                    # 也換回昨收了（永豐試撮逐筆那天只有 2 檔，蓋不回來）。試撮時段委買委賣就是試撮價，照用
                    source = "preopen"
                elif source == "mid" and not int(_num(item.get("v")) or 0):
                    # 2026-11-18 使用者對老師 177：全譜整天沒成交，老師算 0.00%，我們拿委買 19.00／委賣 19.05 的中間價 19.025 算成 −2.19%，
                    # 電腦周邊的族群平均被拉低、名次差 13 名。今天一張都沒成交＝平盤（昨收）；只剩委買或委賣（漲停／跌停鎖死）的照舊
                    price, source = prev_close, "notrade"
            if price is None:
                # 2026-10-15 天二科技跌停鎖死整個早上，證交所回的這盤沒成交、委買委賣也全是 "-"，退回開盤價 156 顯示成 -4%（其實 146.5 跌停）。
                # 沒成交也沒委買委賣、但今天最低＝跌停價（或最高＝漲停價）：幾乎一定是鎖在那個價，就用跌停／漲停價。
                low, high = _num(item.get("l")), _num(item.get("h"))
                limit_up, limit_down = _num(item.get("u")), _num(item.get("w"))
                if limit_down is not None and low is not None and abs(low - limit_down) < 1e-6:
                    price, source = limit_down, "limit"
                elif limit_up is not None and high is not None and abs(high - limit_up) < 1e-6:
                    price, source = limit_up, "limit"
            if price is None:
                # 沒成交也沒委買委賣：只剩開盤價／最高／最低／昨收可以填，不是現在的價格（scan_once 不拿它判斷回落）
                price = _num(item.get("o")) or _num(item.get("h")) or _num(item.get("l")) or prev_close
                source = "fallback"
            if price is None:
                continue
            day = str(item.get("d") or "")
            # u／w＝當天漲停價／跌停價（跟tw-groups首頁那份報價同一套算法）：發動永久紀錄的漲跌幅欄
            # 要能判斷漲停，不能只看當下這一盤有沒有成交在那個價位。
            limit_up_price = _num(item.get("u"))
            limit_down_price = _num(item.get("w"))
            out[code] = {
                "price": price, "prevClose": prev_close, "volume": int(_num(item.get("v")) or 0),
                "open": _num(item.get("o")), "name": str(item.get("n") or "").strip() or None,
                # 2026-12-26：今天到目前的最高、最低（283「盤中最高漲幅」要用；盤前試撮還沒有真的成交，不給）
                "high": None if source == "preopen" else _num(item.get("h")), "low": None if source == "preopen" else _num(item.get("l")),
                "quoteDate": f"{day[:4]}-{day[4:6]}-{day[6:8]}" if len(day) == 8 else None,
                "quoteTime": str(item.get("t") or "") or None,
                "limitUp": limit_up_price is not None and price >= limit_up_price - 1e-6,
                "limitDown": limit_down_price is not None and price <= limit_down_price + 1e-6,
                "priceSource": source,
                **({"preopen": True, "volume": None} if source == "preopen" else {}),
            }
    return out


def count_mis_preopen(quotes: dict[str, Any] | None, now: datetime | None = None) -> int:
    """證交所報價裡今天的盤前試撮價有幾檔（session-close 判斷能不能提前解除「暫留昨收」用，永豐試撮逐筆不夠時看這個）。"""
    today = (now or datetime.now(TW_TZ)).strftime("%Y-%m-%d")
    return sum(1 for q in (quotes or {}).values() if q and q.get("priceSource") == "preopen" and q.get("quoteDate") == today)


# 2026-10-12（週一盤中實測）：tw-groups 首頁每 15 秒要一次 499 檔報價。證交所好幾台主機，有的回落後 40～100 秒的舊資料，
# 抓一次要 3～10 秒。這裡改成大家共用的報價中心：
# - 每檔記住「最新的那一筆」（報價日期＋時間比較新才換），舊主機回的舊資料不會蓋掉新的；
# - 5 秒內直接給；30 秒內先給這份、背景再抓（同一批代號同時只抓一份）；超過 30 秒或沒有才等這次抓完。
GROUP_QUOTES_FRESH_SECONDS = 5
GROUP_QUOTES_STALE_SECONDS = 30
# 收盤後／盤前／休市（2026-10-12 晚上首頁報價一直「等了 20 秒還沒回」：30 秒一過每次都要重抓 499 檔、要 10 秒，
# worker 只等 4 秒就改直接打證交所、晚上又抓不回來）：報價不會動，2 分鐘內直接給、12 小時內先給舊的再背景抓
GROUP_QUOTES_OFF_FRESH_SECONDS = 120
GROUP_QUOTES_OFF_STALE_SECONDS = 12 * 3600
GROUP_QUOTES_MAX_CODES = 600
GROUP_QUOTES_KEEP_KEYS = 8
# 證交所整批擋時沿用今天抓到過的（priceSource 照原本、另標 stale）：證交所最後一次回這檔超過這麼久就不沿用（2026-12-17 審查：
# tw-groups worker 看不到 stale，缺不到一成就整份照收、不會自己改打證交所；擋一整個下午不能一直給擋之前的價格）。
# 超過的照舊當缺，缺超過一成 worker 會自己打證交所、網頁自己的沿用會標出來
STALE_QUOTE_MAX_AGE_SECONDS = 15 * 60
# "seen"＝{代號: 證交所最後一次回這檔的 time.time()}（不管那一盤有沒有比 best 新）
_group_quotes_cache: dict[str, Any] = {"payloads": {}, "best": {}, "threads": {}, "seen": {}}
_group_quotes_lock = threading.Lock()
_group_quotes_fetch_locks: dict[str, threading.Lock] = {}


# 2026-10-21 12:10 證交所把後端這台主機的連線整批切掉（回 Remote end closed connection，首頁／機器人代碼全部讀不到）：
# Shioaji 的逐筆成交是另一條路、不受影響，證交所整批抓不到時改用它供應首頁報價，並且 MIS_DOWN_SECONDS 秒內不再去打證交所
# （一直重試只會讓對方擋更久）。逐筆提供者由 persistent_app 啟動時設定，沒設／盤外就維持原本的行為（整批失敗丟例外）。
MIS_DOWN_SECONDS = 60
_mis_down_until = 0.0
_tick_provider: Callable[[list[str]], dict[str, Any]] | None = None


def set_group_quote_tick_provider(provider: Callable[[list[str]], dict[str, Any]] | None) -> None:
    global _tick_provider
    _tick_provider = provider


def _reset_group_quotes() -> None:
    global _mis_down_until
    _mis_down_until = 0.0
    with _group_quotes_lock:
        _group_quotes_cache.update(payloads={}, best={}, threads={}, seen={})
        _group_quotes_fetch_locks.clear()


def _day_edge(pick: Callable[..., float], *values: Any) -> float | None:
    """今天的最高（pick＝max）或最低（pick＝min）：幾個來源裡有給的（大於 0）挑一個；都沒有＝None。"""
    known = [float(v) for v in values if isinstance(v, (int, float)) and v > 0]
    return pick(known) if known else None


def _tick_quote(tick: dict[str, Any] | None, day: str) -> tuple[dict[str, Any], str] | None:
    """一筆 Shioaji 逐筆成交轉成 group_quotes 的一格（價／漲跌／量／漲停跌停）；試撮、零股、暫停、不是今天的不算。"""
    if not tick or tick.get("simtrade") or tick.get("intraday_odd") or tick.get("suspend"):
        return None
    stamp = str(tick.get("tick_time") or "")
    close, chg, total = tick.get("close"), tick.get("price_chg"), tick.get("total_volume")
    if stamp[:10] != day or not close or close <= 0 or chg is None or total is None:
        return None
    prev = round(close - chg, 4)
    if prev <= 0:
        return None
    from session_close import limit_prices

    up, down = limit_prices(prev)
    return {
        "price": close, "prevClose": prev, "change": round(close - prev, 4), "changePercent": (close - prev) / prev * 100,
        "open": tick.get("open"), "high": _day_edge(max, tick.get("high"), close), "low": _day_edge(min, tick.get("low"), close),
        "limitUp": close >= up - 1e-6, "limitDown": close <= down + 1e-6,
        "volume": total, "name": None, "priceSource": "tick",
    }, stamp[11:19]


def _ticks_as_quotes(codes: list[str], day: str | None = None) -> tuple[dict[str, dict[str, Any]], str, str]:
    """證交所抓不到的代號，用逐筆成交補：回（{代號: 報價}, 日期, 最新時間）。day＝要跟哪一天的報價湊在一起（預設今天）。"""
    if _tick_provider is None or not codes or not _market_open():
        return {}, "", ""
    try:
        ticks = _tick_provider(codes) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("group quotes tick fallback failed: %s", exc)
        return {}, "", ""
    day = day or datetime.now(TW_TZ).strftime("%Y-%m-%d")
    out: dict[str, dict[str, Any]] = {}
    latest = ""
    for code in codes:
        got = _tick_quote(ticks.get(code), day)
        if got:
            out[code] = got[0]
            latest = max(latest, got[1])
    return out, day if out else "", latest


def _stamp(q: dict[str, Any]) -> tuple[str, str]:
    return (str(q.get("quoteDate") or ""), str(q.get("quoteTime") or ""))


def _quote_from_best(q: dict[str, Any], *, stale: bool = False) -> dict[str, Any]:
    """報價中心記住的那一筆（_group_quotes_cache["best"]）轉成回給前端的一格。
    priceSource（preopen／mid／fallback…）、preopen、報價日期時間照原本的帶著（盤前試撮的判斷、overlay_realtime_ticks 的「推估價」
    都看這些）；stale＝True 是證交所這一輪抓不到、沿用今天稍早那一筆，另外標 "stale": True，不蓋掉原本的來源（2026-12-17 審查）。"""
    price, prev = q["price"], q["prevClose"]
    out = {
        "price": price, "prevClose": prev, "change": round(price - prev, 4), "changePercent": (price - prev) / prev * 100,
        "open": q.get("open"), "high": q.get("high"), "low": q.get("low"), "limitUp": bool(q.get("limitUp")), "limitDown": bool(q.get("limitDown")),
        "volume": q.get("volume"), "name": q.get("name"), "priceSource": q.get("priceSource"),
        "quoteDate": q.get("quoteDate"), "quoteTime": q.get("quoteTime"),
    }
    if q.get("preopen"):
        out["preopen"] = True
    if stale:
        out["stale"] = True
    return out


def _preopen_cutoff(now: datetime) -> str:
    """09:00 開盤後不沿用 09:00 前的報價（試撮價，還沒真的成交）；開盤前不限。"""
    return "09:00:00" if now.hour * 60 + now.minute >= PREOPEN_UNTIL_MINUTE else ""


def _stale_quotes_from_best(codes: list[str], now: datetime, now_ts: float | None = None) -> tuple[dict[str, dict[str, Any]], str]:
    """證交所這一輪整批抓不到：codes 裡今天抓到過的最新一筆（標 stale），回（{代號: 報價}, 最新時間）。
    只拿今天的，昨天的不冒充今天（跟部分失敗那條一樣）；09:00 開盤後也不拿 09:00 前的試撮價（還沒真的成交）；
    證交所最後一次回這檔超過 STALE_QUOTE_MAX_AGE_SECONDS 的不拿（擋太久就當缺，讓 worker 自己打證交所）。
    呼叫的人要拿著 _group_quotes_lock。"""
    day = now.strftime("%Y-%m-%d")
    min_clock = _preopen_cutoff(now)
    oldest_seen = (time.time() if now_ts is None else now_ts) - STALE_QUOTE_MAX_AGE_SECONDS
    best, seen = _group_quotes_cache["best"], _group_quotes_cache["seen"]
    out: dict[str, dict[str, Any]] = {}
    latest = ""
    for code in codes:
        q = best.get(code)
        if not q or _stamp(q)[0] != day or _stamp(q)[1] < min_clock or float(seen.get(code) or 0) < oldest_seen:
            continue
        out[code] = _quote_from_best(q, stale=True)
        latest = max(latest, _stamp(q)[1])
    return out, latest


def _fetch_group_quotes(codes: list[str], key: str, fetcher: Callable[[str], Any] | None) -> dict[str, Any]:
    with _group_quotes_lock:
        fetch_lock = _group_quotes_fetch_locks.setdefault(key, threading.Lock())
    with fetch_lock:
        with _group_quotes_lock:            # 等鎖的時候別人可能剛抓完
            hit = _group_quotes_cache["payloads"].get(key)
        if hit and time.time() - hit[0] < GROUP_QUOTES_FRESH_SECONDS:
            return hit[1]
        global _mis_down_until
        markets = _markets(codes)
        chunks = [codes[i:i + MIS_CHUNK] for i in range(0, len(codes), MIS_CHUNK)]
        quotes: dict[str, dict[str, Any]] = {}
        failed: list[str] = []
        from concurrent.futures import ThreadPoolExecutor

        if _tick_provider is not None and time.time() < _mis_down_until:
            failed = ["證交所剛整批失敗，暫停重試"] * len(chunks)      # 對方擋著的時候不要一直打
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(chunks))) as pool:
                futures = [pool.submit(fetch_mis_quotes, chunk, markets, fetcher=fetcher) for chunk in chunks]
                for future in futures:
                    try:
                        quotes.update(future.result())
                    except Exception as exc:  # noqa: BLE001
                        failed.append(str(exc)[:200])
            if len(failed) == len(chunks) and _tick_provider is not None:
                _mis_down_until = time.time() + MIS_DOWN_SECONDS
        if len(failed) == len(chunks):
            # 2026-12-17 對老師名單：盤中證交所整批擋後端（含擋完 60 秒內不重試那段），以前只拿逐筆成交回，
            # 永豐沒訂逐筆的族群股（化學二 1718、1714、4707、1409，光電 2489、6419…都在 TICK_DROP_CODES）整檔沒價格，
            # 被拿出族群平均：化學二 7 檔缺 4 檔、名次 36（老師 47），IP 少了力旺從 40 名跳到 23 名。
            # 改成跟部分失敗那條一樣先拿今天抓到過的最新一筆（只限今天、證交所 15 分鐘內回過的；priceSource 照原本、另標 stale），
            # 再把逐筆成交蓋上去。
            # 只在盤中（08:25～13:45）這樣做；盤外照舊（沒有逐筆就丟例外，tw-groups worker 會改自己打證交所）。
            now = datetime.now(TW_TZ)
            today = now.strftime("%Y-%m-%d")
            merged: dict[str, dict[str, Any]] = {}
            stale_time = ""
            if _market_open(now):
                with _group_quotes_lock:
                    merged, stale_time = _stale_quotes_from_best(codes, now)
            ticked, _tick_day, tick_clock = _ticks_as_quotes(codes, today)
            for code, q in ticked.items():
                old = merged.get(code)
                # 逐筆的累積量比那筆舊報價少＝這筆逐筆比較舊（例如後來沒訂了），留舊報價
                if old is None or old.get("volume") is None or (q.get("volume") or 0) >= old["volume"]:
                    merged[code] = {**q, "name": q.get("name") or (old or {}).get("name")}
            if not merged:
                raise RuntimeError(failed[0] if failed else "證交所沒有回應")
            stale_count = sum(1 for q in merged.values() if q.get("stale"))
            payload = {
                "status": "ok", "quotes": merged, "quoteDate": today, "quoteTime": max(stale_time, tick_clock) or None,
                "missing": len(codes) - len(merged), "failedChunks": len(failed),
                # 有一檔真的用到逐筆才算 shioaji（逐筆量都比較少、全部留舊報價的，是 stale）
                "source": "shioaji" if stale_count < len(merged) else "stale",
                "staleCount": stale_count, "fetchedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
            }
            with _group_quotes_lock:
                payloads = _group_quotes_cache["payloads"]
                payloads[key] = (time.time(), payload)
                for old_key in sorted(payloads, key=lambda k: payloads[k][0])[:-GROUP_QUOTES_KEEP_KEYS]:
                    payloads.pop(old_key, None)
                    _group_quotes_fetch_locks.pop(old_key, None)
            return payload
        with _group_quotes_lock:
            best, seen = _group_quotes_cache["best"], _group_quotes_cache["seen"]
            fetched_at = time.time()
            for code, q in quotes.items():
                seen[code] = fetched_at
                old = best.get(code)
                if q.get("price") and q.get("prevClose") and (old is None or _stamp(q) >= _stamp(old)):
                    if (old is not None and q.get("priceSource") == "fallback" and old.get("priceSource") != "fallback"
                            and _stamp(old)[0] == _stamp(q)[0]):
                        # 2026-10-13 使用者：廣寰科漲停鎖死卻顯示 +6.39%——證交所偶爾回「這一盤沒成交、也沒有委買委賣」，
                        # 只能退回開盤價，會把同一天已經有的成交價／委買價（漲停價）蓋掉，畫面在漲停跟開盤價之間跳。
                        # 這種只拿得到開盤價的，價格沿用上一筆有成交或委買委賣的，只更新量跟時間。
                        q = {**q, "price": old["price"], "limitUp": old.get("limitUp"), "limitDown": old.get("limitDown"),
                             "priceSource": old.get("priceSource")}
                    best[code] = q
            out: dict[str, dict[str, Any]] = {}
            latest_date = latest_time = ""
            today = max((_stamp(best[c])[0] for c in codes if c in best), default="")
            # 這一輪沒抓到、沿用稍早那筆的：今天 09:00 開盤後不拿今天 09:00 前的試撮價（跟整批失敗那條一樣，2026-12-17 審查）
            now = datetime.now(TW_TZ)
            calendar_day, carry_min_clock = now.strftime("%Y-%m-%d"), _preopen_cutoff(now)
            for code in codes:
                q = best.get(code)
                if not q or _stamp(q)[0] < today:      # 跨日了這段還沒抓到：不拿昨天的冒充今天
                    continue
                if code not in quotes and _stamp(q)[0] == calendar_day and _stamp(q)[1] < carry_min_clock:
                    continue
                out[code] = _quote_from_best(q)
                day, clock = _stamp(q)
                if day > latest_date or (day == latest_date and clock > latest_time):
                    latest_date, latest_time = day, clock
            if len(out) < len(codes):      # 部分段落抓不到：缺的用逐筆成交補
                filled, fill_day, fill_clock = _ticks_as_quotes([c for c in codes if c not in out], latest_date or None)   # 跟證交所那份同一天才湊
                if filled:
                    out.update(filled)
                    latest_date = latest_date or fill_day
                    latest_time = max(latest_time, fill_clock)
            payload = {
                "status": "ok", "quotes": out, "quoteDate": latest_date or None, "quoteTime": latest_time or None,
                "missing": len(codes) - len(out), "failedChunks": len(failed), "fetchedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
            }
            payloads = _group_quotes_cache["payloads"]
            payloads[key] = (time.time(), payload)
            for old_key in sorted(payloads, key=lambda k: payloads[k][0])[:-GROUP_QUOTES_KEEP_KEYS]:
                payloads.pop(old_key, None)
                _group_quotes_fetch_locks.pop(old_key, None)
        return payload


def _refresh_group_quotes_later(codes: list[str], key: str, fetcher: Callable[[str], Any] | None) -> None:
    def run() -> None:
        try:
            _fetch_group_quotes(codes, key, fetcher)
        except Exception as exc:  # noqa: BLE001
            logger.warning("group quotes background refresh failed: %s", exc)
        finally:
            with _group_quotes_lock:
                _group_quotes_cache["threads"].pop(key, None)

    with _group_quotes_lock:
        running = _group_quotes_cache["threads"].get(key)
        if running is not None and running.is_alive():
            return
        thread = threading.Thread(target=run, name="group-quotes-refresh", daemon=True)
        _group_quotes_cache["threads"][key] = thread
    thread.start()


def _market_open(now: datetime | None = None) -> bool:
    """交易日 08:25～13:45（盤中報價會動，快取要短）。"""
    now = now or datetime.now(TW_TZ)
    minutes = now.hour * 60 + now.minute
    return 8 * 60 + 25 <= minutes <= 13 * 60 + 45 and is_trading_day(now.date())


# 盤前撮合（2026-10-22 使用者）：要用即時股價算出來選股的功能（首頁各欄、機器人代碼、盤中333…），從盤前試撮開始就要算（2026-11-02 使用者查證交易所：試撮從 08:30 起，原本寫 08:40 改 08:30），
# 不要等到 09:00 開盤；用前一天收盤資料選股的功能不受影響。試撮價來自 Shioaji 的 simtrade 逐筆（close＝試算成交價）。
PREOPEN_FROM_MINUTE = 8 * 60 + 30
PREOPEN_UNTIL_MINUTE = 9 * 60


def _preopen_window(now: datetime | None = None) -> bool:
    """交易日 08:30～09:00：盤前試撮時段（還沒有真的成交，只有試算價）。"""
    now = now or datetime.now(TW_TZ)
    minutes = now.hour * 60 + now.minute
    return PREOPEN_FROM_MINUTE <= minutes < PREOPEN_UNTIL_MINUTE and is_trading_day(now.date())


def count_preopen_ticks(ticks: dict[str, Any] | None, now: datetime | None = None) -> int:
    """今天的盤前試撮逐筆有幾檔（零股、暫停不算）；session-close 用它判斷試撮資料夠不夠、能不能提前解除「暫留昨收」。"""
    now = now or datetime.now(TW_TZ)
    today = now.strftime("%Y-%m-%d")
    count = 0
    for tick in (ticks or {}).values():
        if not tick or not tick.get("simtrade") or tick.get("intraday_odd") or tick.get("suspend"):
            continue
        close = tick.get("close")
        if str(tick.get("tick_time") or "")[:10] == today and close and close > 0 and tick.get("price_chg") is not None:
            count += 1
    return count


def _overlay_preopen_ticks(payload: dict[str, Any], ticks: dict[str, Any], now: datetime) -> dict[str, Any]:
    """盤前試撮（08:30～09:00）：證交所那份這時候幾乎都是昨收、沒有漲跌，改把 Shioaji 的試撮價（simtrade 逐筆的 close）蓋上去，
    價格／漲跌／漲跌停旗標都用試算價算；量一律 None（還沒有成交量，各名單的成交量門檻當作不知道、不擋）；
    每檔標 preopen=True，整份標 preopen=True、日期改今天、時間用最新一筆試撮。沒有試撮逐筆的股票維持原樣。"""
    quotes = payload.get("quotes") or {}
    if not quotes:
        return payload
    today = now.strftime("%Y-%m-%d")
    from session_close import limit_prices

    merged: dict[str, dict[str, Any]] = {}
    latest_clock = ""
    for code, old in quotes.items():
        tick = ticks.get(code)
        if not tick or not tick.get("simtrade") or tick.get("intraday_odd") or tick.get("suspend"):
            continue
        stamp = str(tick.get("tick_time") or "")
        close, chg = tick.get("close"), tick.get("price_chg")
        if stamp[:10] != today or not close or close <= 0 or chg is None:
            continue
        prev = old.get("prevClose") if isinstance(old.get("prevClose"), (int, float)) and old.get("prevClose") > 0 else round(close - chg, 4)
        if prev <= 0:
            continue
        up, down = limit_prices(prev)
        merged[code] = {
            **old,
            "price": close, "prevClose": prev, "change": round(close - prev, 4), "changePercent": (close - prev) / prev * 100,
            "volume": None, "high": None, "low": None, "limitUp": close >= up - 1e-6, "limitDown": close <= down + 1e-6, "preopen": True,
        }
        clock = stamp[11:19]
        if clock > latest_clock:
            latest_clock = clock
    mis_preopen = sum(1 for code, q in quotes.items() if code not in merged and q.get("priceSource") == "preopen" and q.get("quoteDate") == today)
    if not merged and not mis_preopen:
        return payload
    # 永豐試撮逐筆沒蓋到的，證交所的試撮價（委買委賣）照用（2026-11-23）；整份標盤前
    return {**payload, "quotes": {**quotes, **merged}, "preopen": True, "preopenTicks": len(merged), "preopenMis": mis_preopen, "quoteDate": today,
            "quoteTime": latest_clock or payload.get("quoteTime")}


def _quote_windows() -> tuple[int, int]:
    return (GROUP_QUOTES_FRESH_SECONDS, GROUP_QUOTES_STALE_SECONDS) if _market_open() else (GROUP_QUOTES_OFF_FRESH_SECONDS, GROUP_QUOTES_OFF_STALE_SECONDS)


def group_quotes_payload(raw_codes: Any, *, fetcher: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """證交所即時報價代抓（2026-10-06 使用者：tw-groups 那邊 Cloudflare 抓證交所一直失敗，首頁報價、醞釀／發動、刀劍空全空）。
    從這台主機抓（跟醞釀／發動掃描同一套 fetch_mis_quotes），每 80 檔一段同時抓；每檔留最新的一筆；
    盤中 5 秒內直接給、30 秒內先給舊的再背景抓；收盤後／盤前 2 分鐘內直接給、12 小時內先給舊的再背景抓。
    全部段落都失敗時盤中給今天抓到過的（每檔標 stale、整份 staleCount）再蓋逐筆成交；兩樣都沒有才丟例外。
    沿用舊價的那份（staleCount＞0）收盤後不再先給，當沒快取重抓。"""
    seen: list[str] = []
    for token in str(raw_codes or "").replace(" ", ",").split(","):
        code = token.strip().upper()
        if code and 4 <= len(code) <= 6 and code.isalnum() and code not in seen:
            seen.append(code)
    if not seen:
        raise ValueError("沒有代號")
    codes = sorted(seen[:GROUP_QUOTES_MAX_CODES])
    key = ",".join(codes)
    with _group_quotes_lock:
        hit = _group_quotes_cache["payloads"].get(key)
    if hit and hit[1].get("staleCount") and not _market_open():
        # 整批失敗時沿用舊價的那份（staleCount＞0）收盤後（13:45 後）不再先給：盤外快取放到 12 小時，背景重抓擋著時又一直失敗，
        # 會整晚給 13:45 前沿用的舊價（2026-12-17 審查）。當沒快取重抓；還是擋著就丟例外，worker 改自己打證交所
        hit = None
    if hit:
        age = time.time() - hit[0]
        fresh_s, stale_s = _quote_windows()
        if age < fresh_s:
            return hit[1]
        if age < stale_s:
            _refresh_group_quotes_later(codes, key, fetcher)
            return hit[1]
    return _fetch_group_quotes(codes, key, fetcher)


def overlay_realtime_ticks(payload: dict[str, Any], ticks: dict[str, Any] | None, now: datetime | None = None) -> dict[str, Any]:
    """首頁報價比證交所那份更即時（2026-10-21 使用者：刀劍空的股票已經漲回去了，名單一兩分鐘後才消掉）。

    證交所 MIS 每檔 5 秒才出一盤，好幾台主機還會回 40～100 秒前的舊資料，再加上這裡 30 秒內先給舊的，
    首頁看到的價格常常比真正成交晚 20 秒到一兩分鐘；Shioaji 的逐筆成交（ticks）幾乎是即時的。
    這裡在回給 tw-groups 前，把「比證交所那份更新」的逐筆成交蓋上去：只動價格／漲跌／量／漲停跌停旗標，
    不動快取裡那份（回新的一份），其他吃 group_quotes_payload 的地方（均線排行、醞釀發動）照舊。
    判斷誰比較新：同一天的成交、累積成交量（張）比證交所那份多＝它比較新；一樣多或比較少就維持證交所的。
    試撮、盤中零股、暫停交易的逐筆不算；收盤後不蓋（報價不會動）。
    盤前 08:30～09:00 例外：改蓋上試撮價（_overlay_preopen_ticks），讓用即時價選股的功能從盤前撮合就開始算（2026-10-22 使用者）。
    """
    if _preopen_window(now):   # 盤前：永豐試撮逐筆一筆都沒有時，證交所的試撮價（委買委賣）也要標盤前（2026-11-23）
        return _overlay_preopen_ticks(payload, ticks or {}, now or datetime.now(TW_TZ))
    if not ticks:
        return payload
    # 2026-11-18 使用者對老師 177：安鈦克收盤 12.75（+8.51%），證交所那份這一盤沒成交、只給委買委賣，我們拿中間價 12.55（+6.81%）一整晚。
    # 證交所的價格是推估的（mid＝委買委賣中間、fallback＝只剩開盤價）時，同一天的逐筆成交（真的最後成交價）一律蓋上去，
    # 不管量有沒有比較多、收盤後也蓋；證交所有成交價的，照舊只在盤中、量比較多時才蓋
    estimate_only = not _market_open(now)
    quotes = payload.get("quotes") or {}
    day = str(payload.get("quoteDate") or "")
    if not quotes or not day:
        return payload
    from session_close import limit_prices

    merged: dict[str, dict[str, Any]] = {}
    latest_clock = ""
    for code, old in quotes.items():
        tick = ticks.get(code)
        if not tick or tick.get("simtrade") or tick.get("intraday_odd") or tick.get("suspend"):
            continue
        stamp = str(tick.get("tick_time") or "")
        close, total = tick.get("close"), tick.get("total_volume")
        if stamp[:10] != day or not close or close <= 0 or total is None:
            continue
        estimated = old.get("priceSource") in ("mid", "fallback")
        if estimate_only and not estimated:
            continue
        if total <= (old.get("volume") or 0) and not estimated:
            continue
        prev = round(old["price"] - old["change"], 4)
        if prev <= 0:
            continue
        up, down = limit_prices(prev)
        was_locked = abs(close - old["price"]) < 1e-6
        merged[code] = {
            **old,
            "price": close,
            "change": round(close - prev, 4),
            "changePercent": (close - prev) / prev * 100,
            "volume": max(total, old.get("volume") or 0),
            "open": old.get("open") or tick.get("open"),
            "high": _day_edge(max, old.get("high"), tick.get("high"), close), "low": _day_edge(min, old.get("low"), tick.get("low"), close),
            "limitUp": (bool(old.get("limitUp")) and was_locked) or close >= up - 1e-6,
            "limitDown": (bool(old.get("limitDown")) and was_locked) or close <= down + 1e-6,
            "priceSource": "tick",
        }
        clock = stamp[11:19]
        if clock > latest_clock:
            latest_clock = clock
    if not merged:
        return payload
    out = {**payload, "quotes": {**quotes, **merged}, "realtimeTicks": len(merged)}
    if latest_clock > str(payload.get("quoteTime") or ""):
        out["quoteTime"] = latest_clock
    return out


def _markets(codes: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    with get_connection() as connection:
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            rows = connection.execute(
                f"SELECT stock_code, market FROM stocks WHERE stock_code IN ({','.join('?' for _ in batch)})", tuple(batch)
            ).fetchall()
            for row in rows:
                if row["market"]:
                    out[str(row["stock_code"]).upper()] = str(row["market"]).upper()
    return out


# ------------------------------------------------------------------ 主流程

_currently_live: set[str] = set()  # 這一天目前還在發動中的代號（不是「今天發動過」，是「現在還在發動」）
_currently_live_date: str | None = None
# 報價有問題（這一輪沒拿到／只剩開盤價可填／量是 0／收盤試撮／醞釀資料這輪沒這檔）、回落還沒確認、
# 或今天記過又沒看到它回落而照舊算「還在發動」（不記新的一筆）的次數，一天一份，給 /scan 狀態看
CARRY_KEYS = ("missing", "fallback", "noVolume", "auction", "notInPayload", "unconfirmed", "noSeenFall")
_carried_today: dict[str, Any] = {"date": None, **{key: 0 for key in CARRY_KEYS}}
# 2026-10-05：合併第一版修正後，漲停鎖死的聯一光 10:16 還是被記了一筆「重新發動」（報價看起來正常）。
# 要連續 FALL_CONFIRM_POLLS 輪都判斷不在發動才算真的回落，單獨一輪的怪報價不算；
# 本來在發動中的股票每次判斷不在發動的細節留最近幾筆（_recent_misses），從 /scan 狀態看得到是哪一個條件掉的。
FALL_CONFIRM_POLLS = 2
_fall_streak: dict[str, int] = {}
_recent_misses: deque = deque(maxlen=30)
# 2026-10-05：10:52 盤中重新部署後，鼎元、聯一光、萬潤又被記了一筆「重新發動」——程式重開後記憶體是空的，
# 第一輪剛好沒拿到它們的正常報價，基準裡就沒有它們，下一輪報價正常就被當成剛剛才發動。
# 今天已經有紀錄的股票，要這次啟動後親眼看到它確定回落（連續 FALL_CONFIRM_POLLS 輪不在發動）、
# 之後再站上來，才記一筆重新發動；沒看到回落的（重開前就在發動、或重開那幾輪報價怪怪的）只放回發動中。
# 今天還沒有任何紀錄的股票不受影響，第一次發動照樣馬上記（重開機前錯過的也會補上）。
_seen_fall: set[str] = set()
# 2026-10-05：13:25～13:30 收盤前是集合競價，證交所 MIS 這段只揭示試撮的價格／委買委賣，不是真的成交
# （千附收盤前被記了兩筆「重新發動」、茂訊 127.5 這個價格今天根本沒成交過也被記成發動）。
# 報價時間落在這段的不拿來改變發動狀態：本來在發動的照舊、沒在發動的不算新發動；13:30 收盤那一盤再照常判斷。


def _closing_auction_quote(quote: dict[str, Any]) -> bool:
    return CLOSING_AUCTION_START <= str(quote.get("quoteTime") or "") < CLOSING_AUCTION_END


def scan_once(
    *, now: datetime | None = None, payload: dict[str, Any] | None = None,
    quotes_fetcher: Callable[[str], Any] | None = None, quotes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """掃一輪：存醞釀快照（一天一次），盤中判斷發動。同一檔股票今天可以分好幾次發動（發動→回落→再發動）——
    每一輪都重新判斷全部股票現在是不是發動中（不是只查還沒發動過的），跟上一輪比對，從「沒發動」變「發動」
    才算一次新的開始，各自新增一筆紀錄（record_launch_episode，不覆蓋任何一筆舊的，包括第一次那筆）。
    2026-09-29 使用者：程式重開機（部署新版）記憶體會歸零，如果直接把這一輪全部currently-live股票都當
    「剛剛才發動」會灌一堆假紀錄進去；所以「今天已經有紀錄」的股票要這次啟動後看到它確定回落（_seen_fall）
    才會再記一筆，只有「今天完全沒被記過」的股票才直接補一筆（代表真的錯過了它今天的第一次）。"""
    global _currently_live, _currently_live_date
    now = now or datetime.now(TW_TZ)
    if payload is None:
        from brew_launch import get_brew_launch

        payload = get_brew_launch()
    snapshot = record_brew_snapshot(payload)
    if not in_scan_window(now):
        return {"status": "skipped", "reason": "不在盤中（週一～五 09:00～13:35 才掃發動）", "brewSnapshot": snapshot}
    today = now.strftime("%Y-%m-%d")
    if str(payload.get("session") or today) != today:
        return {"status": "skipped", "reason": f"醞釀資料的交易日 {payload.get('session')} 不是今天", "brewSnapshot": snapshot}
    if _currently_live_date != today:
        _currently_live, _currently_live_date = set(), today
        _fall_streak.clear()
        _seen_fall.clear()
    if _carried_today.get("date") != today:
        _carried_today.update({"date": today, **{key: 0 for key in CARRY_KEYS}})
    rules = payload["rules"]
    stocks = {code: info for code, info in (payload.get("stocks") or {}).items() if not info.get("skipped")}
    codes = sorted(stocks)
    if not codes:
        return {"status": "ok", "checked": 0, "launched": 0, "launchedToday": len(launched_codes(today)), "brewSnapshot": snapshot}
    if quotes is None:
        quotes = fetch_mis_quotes(codes, _markets(codes), fetcher=quotes_fetcher)
    live_now: set[str] = set()
    newly_live: list[dict[str, Any]] = []
    carried = {key: 0 for key in CARRY_KEYS}
    for code in _currently_live - set(codes):   # 醞釀資料這一輪剛好沒這檔：不是回落
        live_now.add(code)
        carried["notInPayload"] += 1
    for code in codes:
        quote = quotes.get(code)
        # 2026-10-05 使用者兩台電腦「今天曾發動」對不起來，順便查到後端紀錄灌水：鼎元漲停鎖死一早上記了 10 筆、
        # 9/30 聯合再生一天 56 筆。證交所報價偶爾某一輪沒有這檔、或那一盤沒成交也沒委買委賣（只剩開盤價可填）、
        # 或量是 0——都不是真的回落，但以前直接當成「沒在發動」，下一輪報價正常就又記一筆「重新發動」。
        # 本來在發動中的遇到這種報價照舊算在發動中；本來沒在發動的也不拿這種報價判斷新發動。
        glitch = ("missing" if not quote else "fallback" if quote.get("priceSource") == "fallback"
                  else "noVolume" if not quote.get("volume") else "auction" if _closing_auction_quote(quote) else None)
        if glitch:
            if code in _currently_live:
                live_now.add(code)
                carried[glitch] += 1
            continue
        metrics = evaluate_launch(stocks[code], quote, rules)
        if not metrics:
            streak = min(_fall_streak.get(code, 0) + 1, FALL_CONFIRM_POLLS)
            _fall_streak[code] = streak
            if code in _currently_live:
                _recent_misses.append({"at": now.isoformat(timespec="seconds"), "code": code, "streak": streak,
                                       **_miss_detail(stocks[code], quote, rules)})
            if streak < FALL_CONFIRM_POLLS:
                if code in _currently_live:
                    live_now.add(code)
                    carried["unconfirmed"] += 1
                continue
            _seen_fall.add(code)
            continue
        _fall_streak.pop(code, None)
        live_now.add(code)
        if code not in _currently_live:
            newly_live.append({"code": code, **metrics})
    held_back: set[str] = set()
    if newly_live:
        already_recorded = launched_codes(today)
        held_back = {row["code"] for row in newly_live if row["code"] in already_recorded and row["code"] not in _seen_fall}
        newly_live = [row for row in newly_live if row["code"] not in held_back]
        carried["noSeenFall"] += len(held_back)
    _seen_fall.difference_update(live_now)
    if newly_live:
        # 2026-10-03 使用者：發動永久紀錄（今天曾發動／昨天／前天）也要能顯示盤中大戶力，跟即時
        # 列表、所有族群綜合表同一套；只查這一輪新發動的那幾檔（通常個位數），不是整個排行，
        # 查詢成本很小——跟融資融券/股期那些交易資訊（get_trading_eligibility）同一個做法。
        from main_force_store import load_main_force_ranking

        try:
            holder_by_code = {r["code"]: r for r in load_main_force_ranking(today, codes=[row["code"] for row in newly_live])}
        except Exception:  # noqa: BLE001
            holder_by_code = {}
        for row in newly_live:
            holder = holder_by_code.get(row["code"])
            row["strengthPct"] = holder["strengthPct"] if holder else None
            row["netAmount"] = holder["netAmount"] if holder else None
            row["holderLabel"] = holder["holderLabel"] if holder else None
        record_launch_episode(today, newly_live, now.isoformat(timespec="seconds"))
    _currently_live = live_now
    for key, count in carried.items():
        _carried_today[key] += count
    return {
        "status": "ok", "checked": len(codes), "launched": len(newly_live), "codes": [row["code"] for row in newly_live],
        "launchedToday": len(launched_codes(today)), "currentlyLive": len(live_now), "brewSnapshot": snapshot,
        "carried": carried, "carriedToday": dict(_carried_today), "noSeenFallCodes": sorted(held_back),
    }


def scan_status() -> dict[str, Any]:
    return {"enabled": _enabled(), "pollSeconds": POLL_SECONDS, "scanWindow": "週一～五 09:00～13:35",
            "inWindowNow": in_scan_window(datetime.now(TW_TZ)), "backfillDays": BACKFILL_DAYS,
            "fallConfirmPolls": FALL_CONFIRM_POLLS, "recentMisses": list(_recent_misses)[-15:], **_state}


def _loop() -> None:
    while True:
        now = datetime.now(TW_TZ)
        if _backfill_due(now):
            _run_backfill(now)
        try:
            result = scan_once()
            _state.update({"lastPollAt": datetime.now(TW_TZ).isoformat(timespec="seconds"), "lastPollResult": result, "lastError": None})
            if result.get("launched"):
                logger.info("發動紀錄: %s", result)
        except Exception as error:  # noqa: BLE001
            _state.update({"lastPollAt": datetime.now(TW_TZ).isoformat(timespec="seconds"), "lastError": f"{type(error).__name__}: {error}"[:300]})
            logger.exception("醞釀／發動掃描失敗")
        time.sleep(POLL_SECONDS if in_scan_window(datetime.now(TW_TZ)) else 120)


def start_brew_launch_scan() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        if not _enabled():
            logger.info("醞釀／發動掃描已停用")
            return False
        threading.Thread(target=_loop, name="hanstock-brew-launch-scan", daemon=True).start()
        _started = True
        return True
