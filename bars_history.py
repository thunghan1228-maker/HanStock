"""日K補到三年（創高黑選股要用；2026-10-04 使用者回「做」）。

原本日K只回補一年（2025-08 起），均線分數要 240 根才算得出來，黑龍回測的「近 60 天」實際只有 8/17 以後
三十幾天有名單。這裡把全市場日K補到 HISTORY_YEARS 年前：
- 上市：正式站主機直接抓證交所 MI_INDEX（一天一份全市場），已經收齊的日子不再抓，休市日記下來不再問。
- 上櫃：櫃買中心擋正式站主機，走 tw-groups data 分支的鏡像（tpex/quotes/YYYY-MM.json.gz，排程主機每天 16:50 更新，
  手動跑可以一次回補幾年），只補資料庫裡還沒有的日子。
- 還原事件（price_adjust）：證交所減資／變更面額表（直接抓）、櫃買減資表（鏡像）、櫃買行情的漲跌反推恢復買賣參考價、
  最後用日K推測其他停止買賣後跳空超過一成的（例如 ETF 分割）。
補完會叫黑龍表重算（還原後的價格、更長的歷史）。已經有的日K一律不覆蓋（ON CONFLICT DO NOTHING）；
只有上櫃最近幾個月會拿鏡像核對，價格對不上的用鏡像蓋掉（repair_otc_from_mirror，2026-10-07 查到錯一天的上櫃日K）。
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import day_base
import day_versions
from chips_daily import TPEX_MIRROR_BASE
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from official_daily_bars import TSE_DAY_COMPLETE_MIN, UTC, _meta_get, _meta_set, _save_day, _session_open, fetch_json, fetch_twse_day, shares_to_lots
import dividend_adjust
from price_adjust import detect_halt_jumps, load_events, market_days, parse_official_table, quote_ref_events, save_events

logger = logging.getLogger("hanstock.bars_history")
TW_TZ = timezone(timedelta(hours=8))
HISTORY_YEARS = max(1, int(os.getenv("HANSTOCK_DAILY_BARS_HISTORY_YEARS", "3")))
TWSE_DELAY_SECONDS = float(os.getenv("HANSTOCK_BARS_HISTORY_TWSE_DELAY", "2.0"))   # 證交所大約每 5 秒 3 次以內才不會被擋
TWSE_PAUSE_AFTER_FAILURES = 3
TWSE_MAX_FAILURES = 12
POLL_SECONDS = 6 * 60 * 60
BULK_INSERTED = 5000      # 這一輪補進這麼多根日K＝補了一大段歷史：黑龍表整張重算（以前歷史不夠的日子分數是空的）
NEW_STOCK_CODE = re.compile(r"[1-9]\d{3}\Z")   # 普通股（含 KY）；ETF 是 0 開頭，權證、可轉債是 5～6 碼
OTC_REPAIR_MONTHS = 4     # 每輪拿鏡像核對最近幾個月的上櫃日K
OTC_DAY_COMPLETE_RATIO = 0.9
TWSE_REDUCTION_URL = "https://www.twse.com.tw/rwd/zh/reducation/TWTAUU"
TWSE_PAR_URL = "https://www.twse.com.tw/rwd/zh/change/TWTB8U"
TWSE_ETF_SPLIT_URL = "https://www.twse.com.tw/rwd/zh/split/TWTCAU"      # ETF 分割（反分割）恢復買賣參考價格：一拆七、一拆二十二這種只看日K猜不出倍數

_state: dict[str, Any] = {
    "running": False, "phase": None, "startedAt": None, "finishedAt": None, "error": None,
    "tse": {"todo": 0, "done": 0, "inserted": 0, "closed": 0, "failures": 0, "lastDate": None},
    "otc": {"months": 0, "monthsDone": 0, "inserted": 0, "days": 0, "error": None},
    "otcRepair": None,
    "events": {"twse": 0, "tpex": 0, "tpexQuote": 0, "inferred": 0, "errors": []},
    "dividends": {"twse": 0, "tpex": 0, "changed": 0, "errors": []},
    "coverage": None, "heilong": None,
}
_lock = threading.Lock()
_run_lock = threading.Lock()
_started = False


def _now() -> str:
    return datetime.now(TW_TZ).isoformat(timespec="seconds")


def _schema(connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS bars_history_closed (trade_date TEXT PRIMARY KEY, noted_at TEXT NOT NULL)"
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS bars_history_months (
            ym TEXT PRIMARY KEY, days INTEGER NOT NULL, last_day TEXT, processed_at TEXT NOT NULL
        )"""
    )


def _processed_months() -> dict[str, tuple[int, str | None]]:
    with get_connection() as connection:
        _schema(connection)
        return {str(r["ym"]): (int(r["days"]), r["last_day"]) for r in connection.execute("SELECT * FROM bars_history_months").fetchall()}


def _mark_month(ym: str, days: int, last_day: str | None) -> None:
    with get_connection() as connection:
        _schema(connection)
        connection.execute(
            """INSERT INTO bars_history_months (ym, days, last_day, processed_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(ym) DO UPDATE SET days = excluded.days, last_day = excluded.last_day, processed_at = excluded.processed_at""",
            (ym, days, last_day, _now()),
        )


def status() -> dict[str, Any]:
    with _lock:
        return json.loads(json.dumps(_state))


def _update(**kwargs: Any) -> None:
    with _lock:
        for key, value in kwargs.items():
            if isinstance(value, dict) and isinstance(_state.get(key), dict):
                _state[key].update(value)
            else:
                _state[key] = value


def target_start(today: date | None = None, years: int = HISTORY_YEARS) -> date:
    today = today or datetime.now(TW_TZ).date()
    try:
        return today.replace(year=today.year - years)
    except ValueError:   # 2/29
        return today.replace(year=today.year - years, day=28)


def _weekdays(start: date, end: date) -> list[date]:
    out = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _counts_by_market(since: str, until: str) -> dict[str, dict[str, int]]:
    """{日期: {'TSE': n, 'OTC': n}}。"""
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT substr(b.bar_time, 1, 10) AS d, s.market AS m, COUNT(*) AS n
               FROM bars_1d b JOIN stocks s ON s.stock_code = b.stock_code
               WHERE b.bar_time >= ? AND b.bar_time < ? || 'z'
               GROUP BY d, m""",
            (since, until),
        ).fetchall()
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        out.setdefault(str(r["d"]), {})[str(r["m"] or "")] = int(r["n"])
    return out


def _closed_dates() -> set[str]:
    with get_connection() as connection:
        _schema(connection)
        return {str(r["trade_date"]) for r in connection.execute("SELECT trade_date FROM bars_history_closed").fetchall()}


def _mark_closed(day: str) -> None:
    with get_connection() as connection:
        _schema(connection)
        connection.execute("INSERT OR IGNORE INTO bars_history_closed (trade_date, noted_at) VALUES (?, ?)", (day, _now()))


def coverage() -> dict[str, Any]:
    initialize_database()
    with get_connection() as connection:
        row = connection.execute(
            "SELECT substr(MIN(bar_time), 1, 10) AS first, substr(MAX(bar_time), 1, 10) AS last, COUNT(*) AS n FROM bars_1d"
        ).fetchone()
        days = connection.execute(
            "SELECT COUNT(*) FROM (SELECT substr(bar_time, 1, 10) AS d FROM bars_1d GROUP BY d HAVING COUNT(*) >= ?)",
            (TSE_DAY_COMPLETE_MIN,),
        ).fetchone()[0]
    return {"firstDate": row["first"], "lastDate": row["last"], "bars": int(row["n"] or 0), "marketDays": int(days or 0),
            "targetStart": target_start().isoformat(), "years": HISTORY_YEARS}


# ------------------------------------------------------------------ 上市（證交所）

def backfill_tse(start: date, end: date, *, fetcher: Callable[[date], list[dict[str, Any]]] = fetch_twse_day,
                 delay: float = TWSE_DELAY_SECONDS, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """start～end 之間上市還沒收齊、也不是已知休市的平日，一天一份抓證交所。連續失敗就停一下，失敗太多次就收工（下一輪再補）。"""
    counts = _counts_by_market(start.isoformat(), end.isoformat())
    closed = _closed_dates()
    today = datetime.now(TW_TZ).date()
    todo = [d for d in _weekdays(start, end)
            if d.isoformat() not in closed and counts.get(d.isoformat(), {}).get("TSE", 0) < TSE_DAY_COMPLETE_MIN
            and not _session_open(d)]   # 今天收盤（13:35）前不抓：盤中的半套資料不能寫進日K
    result = {"todo": len(todo), "done": 0, "inserted": 0, "closed": 0, "failures": 0, "lastDate": None}
    _update(phase="tse", tse=dict(result))
    streak = 0
    for day in todo:
        try:
            rows = fetcher(day)
            streak = 0
        except Exception as exc:  # noqa: BLE001
            result["failures"] += 1
            streak += 1
            logger.warning("證交所 %s 抓不到：%s", day, f"{type(exc).__name__}: {exc}"[:200])
            if result["failures"] >= TWSE_MAX_FAILURES:
                result["stopped"] = "失敗太多次，下一輪再補"
                break
            sleep(60.0 if streak >= TWSE_PAUSE_AFTER_FAILURES else delay * 2)
            continue
        if rows:
            result["inserted"] += _save_day(rows)
        elif day < today:
            _mark_closed(day.isoformat())
            result["closed"] += 1
        result["done"] += 1
        result["lastDate"] = day.isoformat()
        _update(tse=dict(result))
        sleep(delay)
    _update(tse=dict(result))
    return result


# ------------------------------------------------------------------ 上櫃（鏡像）

def _download(url: str, timeout: int = 90) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; HanStock/1.0)", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        body = response.read()
        if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
            body = gzip.decompress(body)
    return body


def _mirror_get(name: str, *, volatile: bool, raw: Callable[[str], bytes] = _download) -> bytes:
    url = f"{TPEX_MIRROR_BASE}/{name}"
    if volatile:
        url += f"?v={int(time.time())}"
    return raw(url)


def load_mirror_month(ym: str, *, volatile: bool = False, raw: Callable[[str], bytes] = _download) -> dict[str, Any]:
    body = _mirror_get(f"quotes/{ym}.json.gz", volatile=volatile, raw=raw)
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    return json.loads(body.decode("utf-8"))


def _last_closes_before(day: str, codes: list[str] | None = None) -> dict[str, tuple[str, float]]:
    """每檔在 day 之前最後一根日K（日期, 收盤）。"""
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT b.stock_code AS code, substr(b.bar_time, 1, 10) AS d, b.close AS c FROM bars_1d b
               JOIN (SELECT stock_code, MAX(bar_time) AS t FROM bars_1d WHERE bar_time < ? GROUP BY stock_code) last
               ON last.stock_code = b.stock_code AND last.t = b.bar_time""",
            (day,),
        ).fetchall()
    wanted = set(codes) if codes is not None else None
    return {str(r["code"]): (str(r["d"]), float(r["c"])) for r in rows if wanted is None or str(r["code"]) in wanted}


def import_otc_from_mirror(start: date, end: date, *, raw: Callable[[str], bytes] = _download) -> dict[str, Any]:
    """鏡像裡 start～end 的月份：上市那天有開盤（上市日K收齊）的日子，上櫃還沒收齊就補；順便用漲跌反推恢復買賣參考價找還原事件。
    每個月都會讀（事件偵測要接著前一天的收盤），只有缺的日子才寫入。"""
    result: dict[str, Any] = {"months": 0, "monthsDone": 0, "inserted": 0, "days": 0, "events": 0, "error": None}
    try:
        index = json.loads(_mirror_get("quotes/index.json", volatile=True, raw=raw).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"鏡像索引抓不到：{type(exc).__name__}: {exc}"[:200]
        _update(otc=dict(result))
        return result
    first_ym, last_ym = f"{start.year}-{start.month:02d}", f"{end.year}-{end.month:02d}"
    listed = index.get("months") or {}
    done = _processed_months()
    # 上一輪已經處理過、鏡像那個月也沒再變的就跳過（每天排程只有這個月會變）
    months = sorted(ym for ym, meta in listed.items()
                    if first_ym <= ym <= last_ym and done.get(ym) != (int((meta or {}).get("days") or 0), (meta or {}).get("last")))
    result["months"] = len(months)
    _update(phase="otc", otc=dict(result))
    if not months:
        return result
    days_all = market_days(TSE_DAY_COMPLETE_MIN)
    trading = set(days_all)
    position = {d: i for i, d in enumerate(days_all)}
    counts = _counts_by_market(start.isoformat(), end.isoformat())
    otc_counts = sorted(c.get("OTC", 0) for c in counts.values() if c.get("OTC", 0) > 0)
    typical = otc_counts[len(otc_counts) // 2] if otc_counts else 0
    current = datetime.now(TW_TZ).date()
    recent = {f"{current.year}-{current.month:02d}", f"{(current.replace(day=1) - timedelta(days=1)).year}-{(current.replace(day=1) - timedelta(days=1)).month:02d}"}
    prev_close: dict[str, tuple[str, float]] | None = None
    events: list[dict[str, Any]] = []
    for ym in months:
        try:
            month = load_mirror_month(ym, volatile=ym in recent, raw=raw)
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{ym} 抓不到：{type(exc).__name__}: {exc}"[:200]
            continue
        for day in sorted(month.get("days") or {}):
            if day < start.isoformat() or day > end.isoformat() or day not in trading:
                continue
            rows = month["days"][day]
            if prev_close is None:
                prev_close = _last_closes_before(day)
            i = position[day]
            events.extend(quote_ref_events(day, rows, prev_close, days_all[max(0, i - 5):i][::-1]))
            have = counts.get(day, {}).get("OTC", 0)
            if have < max(100, typical * OTC_DAY_COMPLETE_RATIO):
                bars = []
                for row in rows:
                    try:
                        code, name, o, h, l, c, _chg, volume = row[:8]
                    except ValueError:
                        continue
                    bars.append({"stock_code": str(code).strip().upper(), "stock_name": str(name or code), "market": "OTC",
                                 "time": datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=UTC),
                                 "open": float(o), "high": float(h), "low": float(l), "close": float(c),
                                 "volume": shares_to_lots(volume)})
                result["inserted"] += _save_day(bars)
                result["days"] += 1
            for row in rows:
                try:
                    prev_close[str(row[0]).strip().upper()] = (day, float(row[5]))
                except (IndexError, TypeError, ValueError):
                    continue
        result["monthsDone"] += 1
        meta = listed.get(ym) or {}
        _mark_month(ym, int(meta.get("days") or 0), meta.get("last"))
        _update(otc=dict(result))
    if events:
        result["events"] = save_events(events)
    _update(otc=dict(result))
    return result


def repair_otc_from_mirror(today: date, *, months: int = OTC_REPAIR_MONTHS, raw: Callable[[str], bytes] = _download) -> dict[str, Any]:
    """上櫃日K跟鏡像（櫃買官方每日行情）核對最近幾個月：開高低收任何一個對不上就用鏡像蓋掉（量一起換）。
    2026-10-07 查到 8/21～8/27、9/07～9/09 的上櫃日K整段錯一天（存的是前一個交易日的行情，8/21、9/07 跟前一天一模一樣）：
    當天櫃買還沒公布就去抓，拿到前一天的行情當成當天存進去，之後 ON CONFLICT DO NOTHING 就再也蓋不掉；
    均線、布林、創高天數全部跟著錯（飆股雷達對嗨投資的布林帶寬就是這樣對不上）。今天的不核對（鏡像 16:50 才更新）。"""
    result: dict[str, Any] = {"months": [], "checked": 0, "repaired": 0, "days": {}, "filled": 0, "filledDays": {},
                              "volumeRaised": 0, "volumeDays": {}, "error": None}
    try:
        index = json.loads(_mirror_get("quotes/index.json", volatile=True, raw=raw).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"鏡像索引抓不到：{type(exc).__name__}: {exc}"[:200]
        return result
    # 2026-10-20：信昌電（6173）日K停在 10/06（鏡像裡 10/19、10/20 有、DB 沒有），方土霖、全譜、泰霖也是；
    # 那幾天上櫃整體已經算收齊（import 只補「整天沒收齊」的日子），個別漏掉的股票就永遠沒人補。
    # 已經存過的上櫃股票、在市場有開盤的日子，鏡像有而 DB 沒有的，這裡補進去。
    # 2026-12-26 例行檢查：9 月以後新上櫃的 15 檔一根日K都沒有——沒存過的股票原本說「交給 import」，但 import 只補「整天沒收齊」的
    # 日子，平常的日子不會跑到。所以從來沒存過的 4 碼股票（權證、債券、ETF 不是 4 碼）也在這裡補。
    trading = set(market_days(TSE_DAY_COMPLETE_MIN))
    with get_connection() as connection:
        markets = {str(r["stock_code"]).strip().upper(): (r["market"], r["stock_name"])
                   for r in connection.execute("SELECT stock_code, market, stock_name FROM stocks").fetchall()}
    known_otc = {code for code, (market, _n) in markets.items() if market == "OTC"}

    def wanted_code(code: str) -> bool:
        return code in known_otc or (NEW_STOCK_CODE.match(code) is not None and markets.get(code, ("", ""))[0] not in ("TSE", "OTC"))

    newest_names: dict[str, str] = {}   # 鏡像最新一天的名稱（改名的跟著改）
    cursor = today.replace(day=1)
    wanted = []
    for _ in range(max(1, months)):
        wanted.append(f"{cursor.year}-{cursor.month:02d}")
        cursor = (cursor - timedelta(days=1)).replace(day=1)
    current = {wanted[0], wanted[1] if len(wanted) > 1 else wanted[0]}
    last_trade: dict[str, tuple[str, float]] = {}    # 每檔上一次成交（日期, 收盤）、上一個有行情的日子：找前幾天沒成交的參考價（day_base.idle_refs）
    last_day: str | None = None
    refs: list[tuple[str, str, float, float]] = []
    for ym in sorted(set(wanted) & set((index.get("months") or {}).keys())):
        try:
            month = load_mirror_month(ym, volatile=ym in current, raw=raw)
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{ym} 抓不到：{type(exc).__name__}: {exc}"[:200]
            continue
        result["months"].append(ym)
        month_days = sorted((month.get("days") or {}).items())
        for position, (day, rows) in enumerate(month_days):
            if day > today.isoformat():
                continue
            newest_names = {str(r[0]).strip().upper(): str(r[1] or "").strip().rstrip("*") for r in rows if len(r) > 1} or newest_names
            refs.extend(day_base.idle_refs(day, rows, last_trade, last_day))
            last_day = day
            # 今天的行情鏡像 16:50 才更新、可能拿到前一天的（不核對、不覆蓋）；缺的股票只在「跟前一天鏡像裡那檔的開高低收不一樣」時才補
            is_today = day == today.isoformat()
            previous: dict[str, tuple] = {}
            if is_today and position > 0:
                for prow in month_days[position - 1][1]:
                    try:
                        previous[str(prow[0]).strip().upper()] = tuple(float(v) for v in prow[2:6])
                    except (TypeError, ValueError):
                        continue
            with get_connection() as connection:
                have = {
                    str(r["stock_code"]).upper(): r for r in connection.execute(
                        """SELECT b.stock_code, b.bar_time, b.open, b.high, b.low, b.close, b.volume FROM bars_1d b
                           JOIN stocks s ON s.stock_code = b.stock_code
                           WHERE s.market = 'OTC' AND b.bar_time >= ? AND b.bar_time < ? || 'z'""", (day, day)).fetchall()
                }
                fixes = []
                raises = []   # 2026-12-11 例行檢查：價格對得上、鏡像（櫃買最終行情）的量比較大 → 只把量補大（早期版本少了盤後定價、鉅額）
                missing = []
                for row in rows:
                    try:
                        code, _name, o, h, l, c, _chg, volume = row[:8]
                        prices = (float(o), float(h), float(l), float(c))
                    except (TypeError, ValueError):
                        continue
                    old = have.get(str(code).strip().upper())
                    if (old is None and min(prices) > 0 and wanted_code(str(code).strip().upper()) and day in trading
                            and (not is_today or (previous and previous.get(str(code).strip().upper()) != prices))):
                        missing.append({"stock_code": str(code).strip().upper(), "stock_name": str(_name or code), "market": "OTC",
                                        "time": datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=UTC),
                                        "open": prices[0], "high": prices[1], "low": prices[2], "close": prices[3],
                                        "volume": shares_to_lots(volume)})
                    if old is None or min(prices) <= 0 or is_today:
                        continue
                    result["checked"] += 1
                    if any(abs(float(old[k]) - v) > 1e-6 for k, v in zip(("open", "high", "low", "close"), prices)):
                        fixes.append((*prices, shares_to_lots(volume), old["stock_code"], old["bar_time"]))
                    elif shares_to_lots(volume) > int(old["volume"] or 0):
                        lots = shares_to_lots(volume)
                        raises.append((lots, old["stock_code"], old["bar_time"], lots))
                if fixes:
                    connection.executemany(
                        "UPDATE bars_1d SET open = ?, high = ?, low = ?, close = ?, volume = ? WHERE stock_code = ? AND bar_time = ?", fixes)
                    result["repaired"] += len(fixes)
                    result["days"][day] = len(fixes)
                if raises:
                    connection.executemany("UPDATE bars_1d SET volume = ? WHERE stock_code = ? AND bar_time = ? AND volume < ?", raises)
                    result["volumeRaised"] += len(raises)
                    result["volumeDays"][day] = len(raises)
            if fixes or raises:
                day_versions.bars_1d.touched([day])
            if missing:
                result["filled"] += _save_day(missing)
                result["filledDays"][day] = len(missing)
    result["idleRefs"] = day_base.save_idle_refs(refs)
    # 2026-12-26 例行檢查：櫃買改過名的公司（例 5381、2740、6241）在有些名單還是舊名——最近的日K是 Yahoo 補的，沒有名稱，
    # 一直把存過的舊名寫回去。照鏡像最新一天的名稱改。
    renamed = [(name, code) for code, name in newest_names.items() if code in known_otc and name and name != markets[code][1]]
    if renamed:
        with get_connection() as connection:
            connection.executemany("UPDATE stocks SET stock_name = ? WHERE stock_code = ? AND market = 'OTC'", renamed)
        result["renamed"] = len(renamed)
    return result


# ------------------------------------------------------------------ 還原事件

def refresh_official_events(start_year: int, end_year: int, *, fetcher: Callable[..., Any] = fetch_json,
                            raw: Callable[[str], bytes] = _download, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """證交所減資＋變更面額＋ETF 分割（直接抓），櫃買減資（鏡像）。"""
    out: dict[str, Any] = {"twse": 0, "tpex": 0, "errors": []}
    events: list[dict[str, Any]] = []
    for year in range(start_year, end_year + 1):
        params = {"startDate": f"{year}0101", "endDate": f"{year}1231", "response": "json"}
        for url, kind in ((TWSE_REDUCTION_URL, "reduction"), (TWSE_PAR_URL, "par"), (TWSE_ETF_SPLIT_URL, "split")):
            try:
                rows = parse_official_table(fetcher(url, params), source="twse", kind=kind)
                events.extend(rows)
                out["twse"] += len(rows)
            except Exception as exc:  # noqa: BLE001
                out["errors"].append(f"TWSE {kind} {year}: {type(exc).__name__}: {exc}"[:200])
            sleep(TWSE_DELAY_SECONDS)
        try:
            payload = json.loads(_mirror_get(f"actions/revivt-{year}.json", volatile=year == end_year, raw=raw).decode("utf-8"))
            rows = parse_official_table(payload, source="tpex", kind="reduction")
            events.extend(rows)
            out["tpex"] += len(rows)
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"TPEx revivt {year}: {type(exc).__name__}: {exc}"[:200])
    save_events(events)
    return out


DIVIDEND_REFETCH_DAYS = 60   # 除權息已經有資料了就只重抓最近這麼久（第一次才抓三年）
DIVIDEND_FULL_META = "dividend_full_refresh"   # 照哪一版規則整段重抓過了（official_daily_bars_meta）；沒抓完整的記「版本 failed 日期」


def refresh_dividends(start: date, today: date, *, fetcher: Callable[..., Any] = fetch_json, raw: Callable[[str], bytes] = _download,
                      sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """除權息還原事件（2026-10-24 使用者：均線分數用）：證交所一個月一份直接抓、櫃買走鏡像 tpex/actions/exdiv-YYYY.json。
    資料庫已經有事件就只重抓最近 60 天（到下個月底，證交所會先公布要除權息的），沒有（第一次）就從日K補到的起點抓。
    2026-12-27：規則有改（dividend_adjust.RULE_VERSION）也整段重抓一次——低於 0.4 的配股 12/26 才開始收，9 月初那一檔早就不在 60 天裡，
    還原日線一直留著斷崖。抓完整才記起來（重新啟動不會再抓）；有任何一份沒抓到，當天不再整段重抓，隔天再試。"""
    last = dividend_adjust.last_event_date()
    begin = start
    done = _meta_get(DIVIDEND_FULL_META)
    failed_today = f"{dividend_adjust.RULE_VERSION} failed {today.isoformat()}"
    if last and dividend_adjust.has_rights_events() and done in (dividend_adjust.RULE_VERSION, failed_today):   # 2026-12-03 起也存除權：還沒有除權事件＝舊資料，整段重抓一次
        begin = max(start, date.fromisoformat(last) - timedelta(days=DIVIDEND_REFETCH_DAYS))
        begin = min(begin, today - timedelta(days=DIVIDEND_REFETCH_DAYS))
    end = today + timedelta(days=31)

    def mirror(year: int) -> Any:
        return json.loads(_mirror_get(f"actions/exdiv-{year}.json", volatile=year >= today.year, raw=raw).decode("utf-8"))

    full = begin == start and done != dividend_adjust.RULE_VERSION
    cash_before = dividend_adjust.load_events() if full and last else None
    out = dividend_adjust.refresh(begin, end, fetcher=fetcher, mirror=mirror, sleep=sleep, delay=TWSE_DELAY_SECONDS,
                                  current_year=today.year)   # 2026-12-11 例行檢查：明年的櫃買檔案 404＝還沒公布
    if full:
        empty = [m for m in out.get("twseEmpty", []) if m < f"{today:%Y-%m}"]      # 過完的月份一筆都沒有＝證交所回了「沒有資料」，不算抓完整
        complete = not out["errors"] and not empty and out["twse"] and out["tpex"]
        _meta_set(DIVIDEND_FULL_META, dividend_adjust.RULE_VERSION if complete else failed_today)
        out["full"] = bool(complete)
        out["oldCashChanged"] = cash_before is not None and cash_before != dividend_adjust.load_events()   # 除息事件補到舊的：均線分數要整張重算
    return out


def _forget_adjusted() -> None:
    """除權息事件有變：記在記憶體裡、用還原價算好的名單丟掉（還原日線、翻轉直線、單季 EPS 自己會看事件表的版本）。"""
    import ma_rank
    import momentum_rank
    import trend_high

    with trend_high._lock:
        trend_high._cache.update({"key": None, "payload": None})
    with momentum_rank._lock:
        momentum_rank._cache.clear()
    ma_rank._live_hist.update({"day": None, "closes": {}})


def infer_events(start: date) -> int:
    """日K推測：停止買賣後跳空超過一成、又沒有其他來源事件的（一次 300 檔，記憶體不要一次全載）。"""
    days = market_days(TSE_DAY_COMPLETE_MIN)
    known = {code: [d for d, _f in events] for code, events in load_events().items()}
    with get_connection() as connection:
        codes = [str(r["stock_code"]) for r in connection.execute("SELECT DISTINCT stock_code FROM bars_1d").fetchall()]
    found: list[dict[str, Any]] = []
    for i in range(0, len(codes), 300):
        batch = codes[i:i + 300]
        placeholders = ",".join("?" for _ in batch)
        with get_connection() as connection:
            rows = fetch_rows(
                connection,
                f"""SELECT stock_code, substr(bar_time, 1, 10) AS d, open, close FROM bars_1d
                    WHERE stock_code IN ({placeholders}) AND bar_time >= ? ORDER BY stock_code, bar_time""",
                (*batch, start.isoformat()),
                by="stock_code",
            )
        by_code: dict[str, list[tuple]] = {}
        for r in rows:
            by_code.setdefault(str(r["stock_code"]), []).append((str(r["d"]), float(r["open"] or 0), 0.0, 0.0, float(r["close"]), 0))
        found.extend(detect_halt_jumps(by_code, days, known))
    return save_events(found)


# ------------------------------------------------------------------ 一輪

def volume_raised_before_tail(volume_days: Any, today: date) -> bool:
    """2026-12-11 例行檢查：上櫃量補大的日子有沒有比「黑龍表每次一定重算的最新幾天」更早（黑龍表存了 volume、val5，
    平常只重算最新 3 天，更早的要整張重算才會換掉舊的量）。保守算：今天之前最近 2 個交易日一定在重算範圍裡。"""
    days = sorted(str(d) for d in volume_days)
    if not days:
        return False
    try:
        from trading_days import previous_trading_day

        cutoff = previous_trading_day(previous_trading_day(today))
    except Exception:  # noqa: BLE001
        cutoff = today - timedelta(days=4)
    return days[0] < cutoff.isoformat()


def run_once(*, rebuild_heilong: bool = True) -> dict[str, Any]:
    """補一輪：上市→上櫃→還原事件→（有新東西就）重算黑龍表。同時只跑一個。"""
    if not _run_lock.acquire(blocking=False):
        return {"status": "running", **status()}
    try:
        initialize_database()
        today = datetime.now(TW_TZ).date()
        start = target_start(today)
        _update(running=True, startedAt=_now(), finishedAt=None, error=None, phase="tse")
        before = coverage()
        tse = backfill_tse(start, today)
        otc = import_otc_from_mirror(start, today)
        repair = repair_otc_from_mirror(today)
        _update(otcRepair={k: repair.get(k) for k in ("months", "checked", "repaired", "days", "filled", "filledDays", "volumeRaised", "volumeDays", "idleRefs", "error")})
        _update(phase="events")
        splits = load_events()
        official = refresh_official_events(start.year, today.year)
        inferred = infer_events(start)
        resplit = load_events() != splits      # 分割、減資的事件有新的、有改過：算好的還原日K要重來（跟除權息有變一樣）
        try:
            dividends = refresh_dividends(start, today)
        except Exception as exc:  # noqa: BLE001
            logger.exception("bars history: dividend refresh failed")
            dividends = {"twse": 0, "tpex": 0, "changed": 0, "errors": [f"{type(exc).__name__}: {exc}"[:200]]}
        _update(dividends={**dividends, "errors": dividends["errors"][:10], "counts": dividend_adjust.event_counts()})
        if dividends.get("changed") or resplit:
            try:
                _forget_adjusted()
            except Exception:  # noqa: BLE001
                logger.exception("bars history: adjusted caches not cleared")
        _update(events={"twse": official["twse"], "tpex": official["tpex"], "tpexQuote": otc.get("events", 0),
                        "inferred": inferred, "errors": official["errors"][:10]})
        after = coverage()
        _update(coverage=after)
        heilong: dict[str, Any] | None = None
        changed = (tse.get("inserted", 0) or otc.get("inserted", 0) or otc.get("events", 0) or inferred or resplit or dividends.get("changed", 0) or repair.get("repaired", 0)
                   or repair.get("filled", 0) or repair.get("volumeRaised", 0) or (before.get("bars") != after.get("bars")))
        if rebuild_heilong and changed:
            _update(phase="heilong")
            try:
                from heilong_backtest import rebuild as rebuild_heilong_table

                # 修過舊日子的上櫃日K（不只最新 3 天）也要整張重算，不然黑龍表留著錯的均線分數
                bulk = (int(tse.get("inserted", 0) or 0) + int(otc.get("inserted", 0) or 0) >= BULK_INSERTED
                        or bool(repair.get("repaired")) or bool(repair.get("filled")) or bool(dividends.get("oldCashChanged"))
                        or volume_raised_before_tail(repair.get("volumeDays") or {}, today))
                heilong = rebuild_heilong_table(force=bulk)
            except Exception as exc:  # noqa: BLE001
                logger.exception("bars history: heilong rebuild failed")
                heilong = {"error": str(exc)}
            _update(heilong={k: heilong.get(k) for k in ("date", "dates", "rows", "written", "error") if isinstance(heilong, dict)})
        if repair.get("repaired") or repair.get("filled"):
            try:
                from grail_radar import backfill_close as grail_radar_backfill

                grail_radar_backfill(recompute=True)   # 飆股雷達往日的「收盤」名單用修好的上櫃日K重算
            except Exception:  # noqa: BLE001
                logger.exception("bars history: grail radar recompute failed")
        _update(running=False, phase="done", finishedAt=_now())
        return {"status": "ok", "before": before, "after": after, "tse": tse, "otc": otc, "otcRepair": repair, "official": official,
                "inferred": inferred, "heilong": heilong}
    except Exception as exc:  # noqa: BLE001
        logger.exception("bars history run failed")
        _update(running=False, phase="error", finishedAt=_now(), error=f"{type(exc).__name__}: {exc}"[:300])
        return {"status": "error", "error": str(exc)}
    finally:
        _run_lock.release()


def run_in_background() -> dict[str, Any]:
    """端點用：沒在跑就丟背景執行緒跑一輪，馬上回狀態。"""
    if _state.get("running"):
        return {"status": "running", **status()}
    threading.Thread(target=run_once, name="hanstock-bars-history-run", daemon=True).start()
    return {"status": "started", **status()}


def _loop() -> None:
    time.sleep(180)   # 讓日K收集器、法人先跑
    while True:
        try:
            run_once()
        except Exception:  # noqa: BLE001
            logger.exception("bars history loop failed")
        time.sleep(POLL_SECONDS)


def start_bars_history_collector() -> bool:
    global _started
    if os.getenv("HANSTOCK_BARS_HISTORY_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return False
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, name="hanstock-bars-history", daemon=True).start()
    logger.info("日K三年回補已啟動：%s 年", HISTORY_YEARS)
    return True
