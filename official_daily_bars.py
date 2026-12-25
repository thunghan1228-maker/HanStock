"""Backfill HanStock daily bars from official TWSE and TPEx after-hours data."""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from typing import Any, Callable, Iterable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import day_versions
from database import get_connection, initialize_database
from packed_rows import fetch_rows

TWSE_DAILY_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX_DAILY_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
TPEX_LEGACY_URL = (
    "https://www.tpex.org.tw/web/stock/aftertrading/"
    "daily_close_quotes/stk_quote_result.php"
)
# 上面兩個TPEx端點經Railway log證實持續回401/403（至少2026-07-21起，見
# HanStock issue追蹤），是這個repo原本唯一的TPEx資料來源，等於OTC股票
# 日K完全沒有新資料。這是新找到的正式OpenAPI替代來源：只回傳「最新一個
# 交易日」的快照，沒有日期參數可以查歷史，所以只能修正「今天/最新」的
# 收集，不能回補7-9月已經缺的歷史缺口。欄位是英文命名，且是研究得來、
# 沒有機會對照真實回應核對確切拼法，所以用關鍵字比對（見_tpex_openapi_
# field）容忍命名差異，解析不到資料時會印出實際欄位名稱方便之後校正。
TPEX_OPENAPI_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
UTC = timezone.utc

FIELD_ALIASES = {
    "code": {"證券代號", "股票代號", "代號"},
    "name": {"證券名稱", "股票名稱", "名稱"},
    "open": {"開盤價", "開盤"},
    "high": {"最高價", "最高"},
    "low": {"最低價", "最低"},
    "close": {"收盤價", "收盤"},
    "volume": {"成交股數", "成交量", "成交數量"},
}


def _normalise_label(value: Any) -> str:
    return "".join(str(value or "").replace("\u3000", " ").split())


def _number(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace("＋", "+").replace("－", "-")
    if text in {"", "--", "---", "----", "-", "N/A", "null", "None"}:
        return None
    if text.startswith("+"):
        text = text[1:]
    try:
        return float(text)
    except ValueError:
        return None


def shares_to_lots(shares: Any) -> int:
    """股 → 張，四捨五入。2026-12-11 例行檢查：原本無條件捨去，約一半的股票比官方張數少 1 張
    （2330 12-11 成交 39,832,879 股，官方算 39833 張、這裡存 39832）。"""
    try:
        value = float(shares or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, int((value + 500) // 1000))


def _eligible_code(code: str) -> bool:
    code = code.strip().upper()
    return (len(code) == 4 and code.isdigit()) or (
        code.startswith("00") and 5 <= len(code) <= 6
    )


def _table_candidates(payload: dict[str, Any]) -> Iterable[tuple[list[Any], list[Any]]]:
    for table in payload.get("tables", []) or []:
        if isinstance(table, dict):
            fields = table.get("fields") or table.get("columns")
            rows = table.get("data") or table.get("rows")
            if isinstance(fields, list) and isinstance(rows, list):
                yield fields, rows

    for index in range(1, 30):
        fields = payload.get(f"fields{index}")
        rows = payload.get(f"data{index}")
        if isinstance(fields, list) and isinstance(rows, list):
            yield fields, rows

    fields = payload.get("fields")
    rows = payload.get("data")
    if isinstance(fields, list) and isinstance(rows, list):
        yield fields, rows


def _field_indexes(fields: list[Any]) -> dict[str, int] | None:
    normalised = [_normalise_label(field) for field in fields]
    indexes: dict[str, int] = {}
    for key, aliases in FIELD_ALIASES.items():
        for index, label in enumerate(normalised):
            if label in aliases:
                indexes[key] = index
                break
    return indexes if set(indexes) == set(FIELD_ALIASES) else None


def _row_to_bar(
    row: list[Any], indexes: dict[str, int], trade_date: date, market: str
) -> dict[str, Any] | None:
    try:
        code = str(row[indexes["code"]]).strip().upper()
        name = str(row[indexes["name"]]).strip()
    except (IndexError, TypeError):
        return None
    if not _eligible_code(code):
        return None

    prices = {
        key: _number(row[indexes[key]])
        for key in ("open", "high", "low", "close")
    }
    if any(value is None or value <= 0 for value in prices.values()):
        return None
    volume_value = _number(row[indexes["volume"]])
    # 官方欄位「成交股數」單位是股，換算成跟Hub其他資料表(bars_1m/bars_5m)
    # 一致的「張」(1張=1000股)，否則日K成交量會比即時資料大1000倍。
    volume = shares_to_lots(volume_value)
    bar_time = datetime.combine(trade_date, datetime_time.min, tzinfo=UTC)
    return {
        "stock_code": code,
        "stock_name": name,
        "market": market,
        "time": bar_time,
        "open": float(prices["open"]),
        "high": float(prices["high"]),
        "low": float(prices["low"]),
        "close": float(prices["close"]),
        "volume": volume,
    }


def parse_market_payload(
    payload: dict[str, Any], trade_date: date, market: str
) -> list[dict[str, Any]]:
    """Parse modern and legacy official payloads into HanStock daily bars."""
    selected: dict[str, dict[str, Any]] = {}
    for fields, rows in _table_candidates(payload):
        indexes = _field_indexes(fields)
        if indexes is None:
            continue
        for row in rows:
            if not isinstance(row, list):
                continue
            bar = _row_to_bar(row, indexes, trade_date, market)
            if bar:
                selected[bar["stock_code"]] = bar

    # Older TPEx JSON uses aaData without a fields array.
    if not selected and isinstance(payload.get("aaData"), list):
        legacy_fields = [
            "代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價",
            "成交股數", "成交金額", "成交筆數",
        ]
        indexes = _field_indexes(legacy_fields)
        if indexes:
            for row in payload["aaData"]:
                if isinstance(row, list):
                    bar = _row_to_bar(row, indexes, trade_date, market)
                    if bar:
                        selected[bar["stock_code"]] = bar
    return [selected[code] for code in sorted(selected)]


def fetch_json(
    url: str,
    params: dict[str, str],
    *,
    timeout: float = 45.0,
    retries: int = 2,
) -> dict[str, Any]:
    query = urlencode(params)
    request = Request(
        f"{url}?{query}",
        headers={
            "Accept": "application/json,text/plain,*/*",
            "User-Agent": "HanStock/1.0 (+https://tw-groups.judystock.workers.dev)",
        },
    )
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=timeout) as response:  # noqa: S310
                return json.loads(response.read().decode("utf-8-sig"))
        except Exception as error:  # noqa: BLE001
            last_error = error
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"官方盤後資料取得失敗：{url}: {last_error}") from last_error


def _roc_date(value: date) -> str:
    return f"{value.year - 1911:03d}/{value.month:02d}/{value.day:02d}"


def fetch_twse_day(
    trade_date: date, *, fetcher: Callable[..., dict[str, Any]] = fetch_json
) -> list[dict[str, Any]]:
    payload = fetcher(
        TWSE_DAILY_URL,
        {
            "date": trade_date.strftime("%Y%m%d"),
            "type": "ALLBUT0999",
            "response": "json",
        },
    )
    rows = parse_market_payload(payload, trade_date, "TSE")
    if not rows:
        # 空結果可能是真的休市，也可能是證交所回應格式悄悄變了、解析不到欄位。
        # 印出 stat／欄位摘要，讓休市跟「解析失敗」在 log 上分得出來，不用每次都猜。
        stat = payload.get("stat") if isinstance(payload, dict) else None
        has_tables = bool(payload.get("tables")) if isinstance(payload, dict) else False
        print(
            f"  · TWSE {trade_date} 空結果診斷：stat={stat!r} tables存在={has_tables}",
            flush=True,
        )
    return rows


def _tpex_openapi_field(entry: dict[str, Any], *substrings: str) -> Any:
    """櫃買OpenAPI用英文欄位名，且拼法是研究得來、沒對照過真實回應；用
    關鍵字比對容忍命名差異（例如Close或ClosingPrice都算close）。"""
    wanted = [s.lower() for s in substrings]
    for key, value in entry.items():
        lowered = str(key).lower()
        if all(s in lowered for s in wanted):
            return value
    return None


def _tpex_openapi_roc_date(raw: Any) -> date | None:
    text = str(raw or "").strip()
    if len(text) < 5:
        return None
    try:
        roc_year = int(text[:-4])
        month = int(text[-4:-2])
        day = int(text[-2:])
        return date(roc_year + 1911, month, day)
    except (ValueError, IndexError):
        return None


def fetch_tpex_openapi_snapshot(
    fetcher: Callable[..., Any] = fetch_json,
) -> tuple[date | None, list[dict[str, Any]]]:
    """櫃買中心正式OpenAPI快照；只回傳「最新一個交易日」的資料，沒有
    日期參數可以查歷史，所以只能拿來確認今天/最新交易日，不能回補更早
    的缺口。回傳（這批資料實際代表的交易日, 個股列表）；呼叫端要自己
    核對這個日期是不是真的是要的那一天，不能假設一定對得上。"""
    try:
        payload = fetcher(TPEX_OPENAPI_URL, {})
    except Exception:  # noqa: BLE001
        return None, []
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        return None, []
    trade_date = _tpex_openapi_roc_date(_tpex_openapi_field(payload[0], "date"))
    if trade_date is None:
        print(f"  · 櫃買OpenAPI空結果診斷：無法解析交易日期，第一筆鍵={list(payload[0].keys())}", flush=True)
        return None, []
    selected: dict[str, dict[str, Any]] = {}
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        code = str(_tpex_openapi_field(entry, "code") or "").strip().upper()
        if not _eligible_code(code):
            continue
        name = str(_tpex_openapi_field(entry, "name") or "").strip()
        # "close"不是"closing"的子字串（分岔在第5個字母c-l-o-s-[e]對c-l-o-s-[i]ng），
        # 用共同前綴"clos"才能同時比對到Close跟ClosingPrice兩種可能拼法。
        prices = {
            key: _number(_tpex_openapi_field(entry, "clos" if key == "close" else key))
            for key in ("open", "high", "low", "close")
        }
        if any(value is None or value <= 0 for value in prices.values()):
            continue
        # 同樣是股數，換算成「張」跟其他來源單位一致。
        volume = shares_to_lots(_number(_tpex_openapi_field(entry, "shares")))
        selected[code] = {
            "stock_code": code,
            "stock_name": name or code,
            "market": "OTC",
            "time": datetime.combine(trade_date, datetime_time.min, tzinfo=UTC),
            "open": float(prices["open"]),
            "high": float(prices["high"]),
            "low": float(prices["low"]),
            "close": float(prices["close"]),
            "volume": volume,
        }
    if not selected:
        print(
            f"  · 櫃買OpenAPI空結果診斷：解析到交易日{trade_date}但沒有任何有效個股列，"
            f"第一筆鍵={list(payload[0].keys())}",
            flush=True,
        )
    return trade_date, [selected[code] for code in sorted(selected)]


def _tpex_printed_date(raw: Any) -> date | None:
    """櫃買印在資料上的日期：115/12/22、1151222、2026/12/22、20261222 都收；看不懂回 None。"""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 8:
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
        except ValueError:
            return None
    return _tpex_openapi_roc_date(digits) if len(digits) == 7 else None


def _tpex_payload_for(payload: Any, trade_date: date) -> Any:
    """只留下櫃買自己印的日期就是 trade_date 的資料。

    問還沒公布（或休市）的日子，櫃買會回最近一個交易日的報價（8/21～8/27、9/07～9/09 的上櫃日K 就是這樣錯一天），
    以前直接蓋上要的日期；_upsert_day 只在量變大時才換，當天量比前一天小的股票就一直錯到隔天。
    看每張表自己的 date、舊網址的 reportDate（最外層的 date 只是把問的日期照抄回來，不能信）。
    沒印日期：以前的日子照舊收；今天的當作還沒公布（下一輪再問）。"""
    if not isinstance(payload, dict):
        return payload
    is_today = trade_date >= datetime.now(TW_TZ).date()

    def matches(raw: Any) -> bool:
        printed = _tpex_printed_date(raw)
        return printed == trade_date if printed else not is_today

    kept = dict(payload)
    if isinstance(payload.get("tables"), list):
        kept["tables"] = [t for t in payload["tables"] if isinstance(t, dict) and matches(t.get("date"))]
    if "aaData" in payload and not matches(payload.get("reportDate")):
        kept["aaData"] = []
    return kept


def fetch_tpex_day(
    trade_date: date, *, fetcher: Callable[..., dict[str, Any]] = fetch_json
) -> list[dict[str, Any]]:
    snapshot_date, snapshot_rows = fetch_tpex_openapi_snapshot(fetcher)
    if snapshot_date == trade_date and snapshot_rows:
        return snapshot_rows
    try:
        payload = fetcher(
            TPEX_DAILY_URL,
            {"date": trade_date.strftime("%Y/%m/%d"), "id": "", "response": "json"},
        )
        rows = parse_market_payload(_tpex_payload_for(payload, trade_date), trade_date, "OTC")
        if rows:
            return rows
    except Exception:  # noqa: BLE001
        pass
    payload = fetcher(
        TPEX_LEGACY_URL,
        {"l": "zh-tw", "o": "json", "d": _roc_date(trade_date), "s": "0,asc,0"},
    )
    return parse_market_payload(_tpex_payload_for(payload, trade_date), trade_date, "OTC")


def fetch_official_day(
    trade_date: date,
    *,
    twse_loader: Callable[[date], list[dict[str, Any]]] = fetch_twse_day,
    tpex_loader: Callable[[date], list[dict[str, Any]]] = fetch_tpex_day,
) -> list[dict[str, Any]]:
    """Use TWSE as the shared trading-day gate before accepting TPEx rows.

    TPEx's historical page can return the latest quote set while echoing a requested
    market-closed date. TWSE returns no rows on the same holidays, so a date is only
    persisted when TWSE confirms that the common Taiwan equity market was open.
    """
    twse_rows = twse_loader(trade_date)
    if not twse_rows:
        return []
    return twse_rows + tpex_loader(trade_date)


def _calendar_days(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        if current.weekday() < 5:
            yield current
        current += timedelta(days=1)


def _save_day(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    stock_rows = {
        row["stock_code"]: (
            row["stock_code"], row["stock_name"], row["market"], updated_at
        )
        for row in rows
    }
    bar_rows = [
        (
            row["stock_code"], row["time"].isoformat(), row["open"], row["high"],
            row["low"], row["close"], row["volume"],
        )
        for row in rows
    ]
    with get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO stocks (stock_code, stock_name, market, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(stock_code) DO UPDATE SET
                stock_name = excluded.stock_name,
                market = excluded.market,
                updated_at = excluded.updated_at
            """,
            stock_rows.values(),
        )
        changes_before_bars = connection.total_changes
        connection.executemany(
            """
            INSERT INTO bars_1d
                (stock_code, bar_time, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stock_code, bar_time) DO NOTHING
            """,
            bar_rows,
        )
        changed = connection.total_changes - changes_before_bars
    if changed:
        day_versions.bars_1d.touched(row[1] for row in bar_rows)
    return changed


# 2026-12-05 日K成交量修正：2026-11-24 全部股票的日K只有正常成交量的 3～30%，而且很多檔開盤價＝收盤價（2330 開 2230 收 2230）——
# 那天收盤前就把「還沒收齊」的資料寫進 bars_1d，之後 _save_day 是 ON CONFLICT DO NOTHING、這一天又算「收齊」不再重抓，錯的資料就一直留著
# （成交量副圖那天幾乎是空的、隔天「量增」永遠成立）。這裡加「重抓換掉」：官方量比資料庫的大＝資料庫那筆不完整，整根換成官方的。
SUSPECT_LOW_RATIO = 0.25        # 這天的量不到自己前 10 個交易日中位數的 25% ＝ 量異常低
SUSPECT_DAY_FRAC = 0.10         # 能比較的股票裡量異常低的占比 ≥ 10% ＝ 這天的資料不完整
SUSPECT_LOOKBACK = 10
SUSPECT_MIN_MEDIAN = 300        # 前 10 日中位數不到 300 張的冷門股不拿來比（量本來就忽大忽小）
SUSPECT_MIN_STOCKS = 100        # 當天至少 100 檔能比較才判斷
SESSION_CLOSED_AT = datetime_time(13, 35)     # 今天 13:35 以後才寫今天的日K
REFRESH_TODAY_FROM = datetime_time(16, 30)   # 今天要 16:30 以後才算最終資料（官方 14:00～15:00 才公布）
_refreshed_days: set[str] = set()   # 這個程序已經重抓過的日子（每天最多重抓一次，不會一直打證交所）

# 2026-12-11 例行檢查：日K成交量比官方少（2330 12-11 存 32658 張、證交所 39833 張；11 月幾乎每天都少）。
# 官方 MI_INDEX／櫃買行情的「成交股數」最後會加上盤後定價、鉅額交易，但收集器 13:35～16:30 第一次抓到的是只有一般交易的早期版本，
# 之後 _save_day 是 DO NOTHING、這天又算收齊，就一直留著少的量（量差 1～20%，抓不到上面「量異常低」的門檻）。
# 改成：今天 16:30 前不算收齊（每輪都用 _upsert_day 換大的量）；最近兩個交易日在 16:30 後、隔天 08:00 後各再重抓一次（記在資料庫，重新部署不會重抓）。
TW_TZ = timezone(timedelta(hours=8))
FINAL_REFRESH_DAYS = 2                        # 今天＋前一個交易日
FINAL_REFRESH_MORNING = datetime_time(8, 0)   # 隔天早上這個時間以後再抓一次


def _meta_schema(connection) -> None:
    connection.execute("CREATE TABLE IF NOT EXISTS official_daily_bars_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def _meta_get(key: str) -> str | None:
    try:
        with get_connection() as connection:
            _meta_schema(connection)
            row = connection.execute("SELECT value FROM official_daily_bars_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])
    except Exception:  # noqa: BLE001
        return None


def _meta_set(key: str, value: str) -> None:
    with get_connection() as connection:
        _meta_schema(connection)
        connection.execute(
            "INSERT INTO official_daily_bars_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _recent_trading_days(tw_now: datetime, count: int = FINAL_REFRESH_DAYS) -> list[date]:
    """今天（是交易日的話）往前 count 個交易日，新的在前；休市日表讀不到就用平日。"""
    try:
        from trading_days import is_trading_day, previous_trading_day

        day = tw_now.date()
        if not is_trading_day(day):
            day = previous_trading_day(day)
        out = [day]
        while len(out) < count:
            out.append(previous_trading_day(out[-1]))
        return out
    except Exception:  # noqa: BLE001
        out: list[date] = []
        day = tw_now.date()
        while len(out) < count:
            if day.weekday() < 5:
                out.append(day)
            day -= timedelta(days=1)
        return out


def _final_phase_times(trade_date: date) -> list[tuple[str, datetime]]:
    return [
        ("evening", datetime.combine(trade_date, REFRESH_TODAY_FROM, tzinfo=TW_TZ)),
        ("morning", datetime.combine(trade_date + timedelta(days=1), FINAL_REFRESH_MORNING, tzinfo=TW_TZ)),
    ]


def _final_refresh_plan(dates: list[date], tw_now: datetime) -> dict[date, list[str]]:
    """{交易日: 這一輪該重抓的階段}：最近兩個交易日，16:30 後（evening）、隔天 08:00 後（morning）各一次，做過的不再做。"""
    wanted = set(dates)
    plan: dict[date, list[str]] = {}
    for day in _recent_trading_days(tw_now):
        if day not in wanted:
            continue
        due = [phase for phase, at in _final_phase_times(day)
               if tw_now >= at and _meta_get(f"final_refresh:{day.isoformat()}:{phase}") is None]
        if due:
            plan[day] = due
    return plan


def _mark_final_refresh(trade_date: date, phases: list[str], note: dict[str, Any]) -> None:
    try:
        for phase in phases:
            _meta_set(f"final_refresh:{trade_date.isoformat()}:{phase}", json.dumps(note, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass   # 記不起來就下一輪再抓一次，不影響資料


def _upsert_day(rows: list[dict[str, Any]]) -> int:
    """跟 _save_day 一樣寫入，但同一檔同一天已經有資料時：官方成交量比資料庫的大才整根（開高低收量）換成官方的。"""
    if not rows:
        return 0
    updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    stock_rows = {
        row["stock_code"]: (row["stock_code"], row["stock_name"], row["market"], updated_at)
        for row in rows
    }
    bar_rows = [
        (row["stock_code"], row["time"].isoformat(), row["open"], row["high"], row["low"], row["close"], row["volume"])
        for row in rows
    ]
    with get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO stocks (stock_code, stock_name, market, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(stock_code) DO UPDATE SET
                stock_name = excluded.stock_name,
                market = excluded.market,
                updated_at = excluded.updated_at
            """,
            stock_rows.values(),
        )
        changes_before_bars = connection.total_changes
        connection.executemany(
            """
            INSERT INTO bars_1d
                (stock_code, bar_time, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stock_code, bar_time) DO UPDATE SET
                open = excluded.open, high = excluded.high, low = excluded.low,
                close = excluded.close, volume = excluded.volume
            WHERE excluded.volume > bars_1d.volume
            """,
            bar_rows,
        )
        changed = connection.total_changes - changes_before_bars
    if changed:
        day_versions.bars_1d.touched(row[1] for row in bar_rows)
    return changed


def _suspect_volume_days(start: date, end: date) -> set[date]:
    """收盤前寫進去的不完整日K：這天「成交量不到自己前 10 個交易日中位數 25%」的股票占比 ≥ 10% 就算。
    （2026-11-24 實測：82 檔裡 41% 的股票量不到 25%、54% 開盤＝收盤；全市場總量只剩 0.65 倍，所以看總量抓不到。
    正常日子這個占比中位數是 0、90% 的日子 < 2.6%、最高 ~12%。）每天要有 100 檔以上能比較才判斷。"""
    try:
        with get_connection() as connection:
            rows = fetch_rows(
                connection,
                """
                SELECT stock_code, substr(bar_time, 1, 10) AS d, volume FROM bars_1d
                WHERE bar_time >= ? AND bar_time < ? || 'z' ORDER BY stock_code, d
                """,
                ((start - timedelta(days=21)).isoformat(), end.isoformat()), by="stock_code",
            )
    except Exception:  # noqa: BLE001
        return set()
    tested: dict[str, int] = {}
    low: dict[str, int] = {}
    series: list[tuple[str, int]] = []
    current: str | None = None

    def flush() -> None:
        for i in range(SUSPECT_LOOKBACK, len(series)):
            median = sorted(v for _, v in series[i - SUSPECT_LOOKBACK:i])[SUSPECT_LOOKBACK // 2]
            if median < SUSPECT_MIN_MEDIAN:
                continue
            day = series[i][0]
            tested[day] = tested.get(day, 0) + 1
            if series[i][1] < median * SUSPECT_LOW_RATIO:
                low[day] = low.get(day, 0) + 1

    for row in rows:
        code = str(row[0])
        if code != current:
            flush()
            series, current = [], code
        series.append((str(row[1]), int(row[2] or 0)))
    flush()
    return {
        date.fromisoformat(day) for day, n in tested.items()
        if n >= SUSPECT_MIN_STOCKS and low.get(day, 0) / n >= SUSPECT_DAY_FRAC and date.fromisoformat(day) >= start
    }


def _refresh_days(dates: list[date], end: date) -> set[date]:
    """這一輪要「重抓換掉」的日子：全市場總成交量明顯偏低的日子；這個程序已經重抓過的不再抓（不會一直打證交所）。
    今天要 16:30 以後才算（盤中重抓換進來的還是不完整的資料，又被標成「已重抓」就永遠不會再換了）。"""
    tw_now = datetime.now(timezone(timedelta(hours=8)))
    picked = set(_suspect_volume_days(dates[0], end)) if dates else set()
    if tw_now.time() < REFRESH_TODAY_FROM:
        picked.discard(tw_now.date())
    return {day for day in picked if day.isoformat() not in _refreshed_days}


def _otc_bars_exist(trade_date: date, minimum: int = 100) -> bool:
    """這天已經有夠多上櫃日K（官方或 FinMind 先前補過）就不用再打 FinMind。"""
    try:
        with get_connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS n FROM bars_1d b JOIN stocks s ON s.stock_code = b.stock_code
                WHERE s.market = 'OTC' AND b.bar_time >= ? AND b.bar_time < ? || 'z'
                """,
                (trade_date.isoformat(), trade_date.isoformat()),
            ).fetchone()
        return int(row["n"] if row else 0) >= minimum
    except Exception:  # noqa: BLE001
        return False


def _finmind_otc_day(trade_date: date) -> tuple[list[dict[str, Any]], str]:
    """櫃買來源拿不到時的備援：FinMind TaiwanStockPrice 全市場當日收盤，只挑資料庫已知是上櫃的代號。
    回（列, 說明）；沒有 token 或這天沒資料回空列。"""
    try:
        from otc_gap_backfill import _known_otc_codes, _known_stock_names, _row_to_otc_bar, fetch_finmind_price_day

        with get_connection() as connection:
            known = _known_otc_codes(connection)
            names = _known_stock_names(connection)
        raw = fetch_finmind_price_day(trade_date)
        if not raw:
            return [], "FinMind 沒有 token 或這天沒有資料"
        rows = [bar for entry in raw if (bar := _row_to_otc_bar(entry, trade_date, known, names))]
        return rows, f"FinMind 補上櫃 {len(rows)} 檔" if rows else "FinMind 有資料但沒有對到已知的上櫃代號"
    except Exception as error:  # noqa: BLE001
        return [], f"FinMind 失敗：{type(error).__name__}: {error}"


YAHOO_OTC_RETRY_SECONDS = 3 * 60 * 60
YAHOO_OTC_OVERLAP_DAYS = 14
YAHOO_OTC_READY_AFTER = (14, 30)  # 台北時間；Yahoo 當天日K要收盤一段時間後才是最終值
_yahoo_otc_attempted: dict[str, float] = {}


YAHOO_OTC_MAX_DATES = 10  # 只檢查最近 10 個櫃買沒給資料的交易日
# 2026-11-05 使用者對老師均線分數排行：碩禾 3691 等十幾檔上櫃股（11/04、11/05 兩天都有）我們前 60 名裡完全沒有，因為那天的日K沒補到。
# 原因：一天的上櫃日K只要到齊前一天檔數的 97% 就當「收齊了」（otc_day_complete），剩下 3% 以內（約 30 檔）從此不會再補；
# Yahoo 逐檔補的那一輪遇到 429／價格對不上的幾檔，下一輪因為這天已經「收齊」就跳過。收齊的最近幾天，再補一次族群股裡缺日K的上櫃代號（不看 97% 門檻）。
YAHOO_OTC_GAP_DAYS = 3
# 2026-11-05 補漏第一次跑，碩禾 3691 還是沒補上：它 10/23 除息，Yahoo 回的 10/19～10/22 是除息還原價（−2.01%），跟我們的原始日K對不上，
# 重疊 12 天有 3 天差超過 1%、超過 10% 的容許，整檔被當成「價格對不上」不寫。要補的是最新那幾天，所以改成只核對最近 3 個重疊日（都在除息之後就對得上）。
YAHOO_OTC_RECENT_MATCH_DAYS = 3


def _recent_prices_match(days: dict[str, dict[str, Any]], existing: dict[str, float]) -> bool:
    """Yahoo 跟我們的官方日K，最近 3 個都有的日子收盤價要對上（差 1% 以內）；更早的日子 Yahoo 可能是除息還原價，不看。"""
    from daily_bars_history_backfill import PRICE_MATCH_TOLERANCE
    overlap = sorted(day for day in days if existing.get(day, 0) > 0)
    return all(abs(days[day]["close"] / existing[day] - 1) <= PRICE_MATCH_TOLERANCE for day in overlap[-YAHOO_OTC_RECENT_MATCH_DAYS:])


def _otc_presence(since: str, until: str) -> dict[str, set[str]]:
    """{上櫃代號: since～until 之間已經有日K的日期}。"""
    with get_connection() as connection:
        rows = connection.execute(
            """
            SELECT b.stock_code AS code, substr(b.bar_time, 1, 10) AS d
            FROM bars_1d b JOIN stocks s ON s.stock_code = b.stock_code
            WHERE s.market = 'OTC' AND b.bar_time >= ? AND b.bar_time < ? || 'z'
            """,
            (since, until),
        ).fetchall()
    presence: dict[str, set[str]] = {}
    for row in rows:
        presence.setdefault(str(row["code"]), set()).add(str(row["d"]))
    return presence


def otc_day_complete(trade_date: date, *, ratio: float = 0.97) -> bool:
    """這天的上櫃日K到齊了沒：至少 100 檔，而且有前一個交易日上櫃檔數的 97%
    （Yahoo 逐檔補的時候是一檔一檔進來，只看「有 100 檔」會在補到一半就當成到齊）。"""
    day = trade_date.isoformat()
    with get_connection() as connection:
        rows = connection.execute(
            """
            SELECT substr(b.bar_time, 1, 10) AS d, COUNT(*) AS n
            FROM bars_1d b JOIN stocks s ON s.stock_code = b.stock_code
            WHERE s.market = 'OTC' AND b.bar_time >= ? AND b.bar_time < ? || 'z'
            GROUP BY d ORDER BY d DESC LIMIT 2
            """,
            ((trade_date - timedelta(days=20)).isoformat(), day),
        ).fetchall()
    counts = {str(row["d"]): int(row["n"]) for row in rows}
    today = counts.get(day, 0)
    previous = next((n for d, n in counts.items() if d != day), 0)
    return today >= 100 and today >= previous * ratio


TSE_DAY_COMPLETE_MIN = 500  # 這天上市日K已經有 500 檔以上就當收過了（全市場約 1000 多檔）
_progress: dict[str, Any] = {"phase": None, "date": None, "index": 0, "total": 0, "yahooDone": 0, "yahooTotal": 0}


def download_progress() -> dict[str, Any]:
    return dict(_progress)


def _early_today(trade_date: date, now: datetime | None = None) -> bool:
    """今天、還沒到 16:30：官方的成交量還不是最終版（盤後定價、鉅額交易還沒加進去）。"""
    tw_now = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    return trade_date >= tw_now.date() and tw_now.time().replace(tzinfo=None) < REFRESH_TODAY_FROM


def _session_open(trade_date: date, now: datetime | None = None) -> bool:
    """今天、還沒收盤（13:35 前）：官方還沒有今天的日K，這時抓到的是盤中的半套資料（2026-11-24 那次就是這樣寫進去的）。
    2026-12-22 起 /api/hub/official-close 13:35 後就把今天的日K當官方收盤用，所以盤中一律不寫今天的。"""
    tw_now = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    return trade_date >= tw_now.date() and tw_now.time().replace(tzinfo=None) < SESSION_CLOSED_AT


def _day_done(trade_date: date, now: datetime | None = None) -> tuple[bool, bool]:
    """(上市已收齊, 上櫃已收齊)。查不到（例如測試用的假連線）就當都還沒收，照原本流程全部重抓。
    2026-12-11 例行檢查：今天 16:30 前不算收齊（官方量還會變大）。"""
    if _early_today(trade_date, now):
        return False, False
    try:
        with get_connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) FROM bars_1d b JOIN stocks s ON s.stock_code = b.stock_code
                WHERE s.market = 'TSE' AND b.bar_time >= ? AND b.bar_time < ? || 'z'
                """,
                (trade_date.isoformat(), trade_date.isoformat()),
            ).fetchone()
        tse_done = int(row[0] if row else 0) >= TSE_DAY_COMPLETE_MIN
        return tse_done, tse_done and otc_day_complete(trade_date)
    except Exception:  # noqa: BLE001
        return False, False


def _yahoo_otc_fill(
    missing_dates: list[date], *, delay: float = 0.3, retry_pause: float = 20.0,
    fetcher: Callable[..., Any] | None = None, now: datetime | None = None,
    group_only: bool = False, attempt_key: str = "",
) -> dict[str, Any]:
    """櫃買中心被擋、FinMind 也拿不到（2026-09-23 付費方案到期）的日子：逐檔用 Yahoo 日K補上櫃。
    只打真的缺那幾天的代號（中途被部署打斷，下一輪只補剩下的；很久沒日K的下市股不打），
    每檔一個請求涵蓋它缺的日子，往前多抓兩週跟已經有的官方日K對收盤價，對不上那檔就不寫；
    67 個族群的上櫃股先補，失敗的隔一下再試一輪。
    同一天 3 小時內不重打（收集器每小時一輪）；今天要 14:30 以後才補（Yahoo 當天日K那時才是最終值）。
    group_only＝只補族群股（industry_group_codes）裡缺日K的代號、而且 Yahoo 那天沒成交量的不寫（收齊的日子補漏用，見 YAHOO_OTC_GAP_DAYS）；attempt_key 讓這輪的 3 小時節流跟主流程分開算。"""
    from daily_bars_history_backfill import _existing_closes, fetch_yahoo_daily
    from otc_gap_backfill import _known_stock_names
    from stock_groups import industry_group_codes

    tw_now = now or datetime.now(timezone(timedelta(hours=8)))
    clock = time.monotonic()
    dates = sorted({
        day for day in missing_dates
        if clock - _yahoo_otc_attempted.get(attempt_key + day.isoformat(), float("-inf")) >= YAHOO_OTC_RETRY_SECONDS
        and not (day == tw_now.date() and (tw_now.hour, tw_now.minute) < YAHOO_OTC_READY_AFTER)
    })
    if not dates:
        return {"skipped": "這幾天 3 小時內已經用 Yahoo 補過，或今天還沒到 14:30"}
    for day in dates:
        _yahoo_otc_attempted[attempt_key + day.isoformat()] = clock
    wanted = sorted(day.isoformat() for day in dates)
    since = (dates[0] - timedelta(days=YAHOO_OTC_OVERLAP_DAYS)).isoformat()
    until = dates[-1].isoformat()
    recent = (dates[0] - timedelta(days=7)).isoformat()
    missing_by_code: dict[str, set[str]] = {}
    for code, have in _otc_presence(since, until).items():
        if max(have) < recent:
            continue  # 最近一週都沒日K：下市或長期停牌，不打
        first = min(have)
        missing = {day for day in wanted if day >= first and day not in have}  # 上市之前的日子不算缺
        if missing:
            missing_by_code[code] = missing
    with get_connection() as connection:
        names = _known_stock_names(connection)
    priority = industry_group_codes()
    if group_only:
        missing_by_code = {code: days for code, days in missing_by_code.items() if code in priority}
    codes = sorted(missing_by_code, key=lambda code: (code not in priority, code))
    inserted = 0
    mismatched: list[str] = []
    failed: list[str] = []

    def fill(code: str) -> bool:
        nonlocal inserted
        try:
            days = fetch_yahoo_daily(code, "OTC", since, until, fetcher=fetcher)
        except Exception:  # noqa: BLE001
            return False
        existing = _existing_closes(code, since, until)
        if not _recent_prices_match(days, existing):
            mismatched.append(code)
            return True
        rows = [
            {
                "stock_code": code, "stock_name": names.get(code) or code, "market": "OTC",
                "time": datetime.combine(date.fromisoformat(day), datetime_time.min, tzinfo=UTC), **bar,
            }
            for day, bar in sorted(days.items())
            if day in missing_by_code[code] and day not in existing and not (group_only and not bar.get("volume"))
        ]
        if rows:
            inserted += _save_day(rows)
        return True

    _progress.update({"phase": "yahoo", "yahooDone": 0, "yahooTotal": len(codes)})
    for code in codes:
        if not fill(code):
            failed.append(code)
        _progress["yahooDone"] += 1
        time.sleep(max(0.0, delay))
    if failed:
        time.sleep(max(0.0, retry_pause))  # Yahoo 偶爾 429：停一下，失敗的再試一輪、放慢一點
        retry, failed = failed, []
        for code in retry:
            if not fill(code):
                failed.append(code)
            time.sleep(max(0.0, delay * 3))
    return {
        "dates": wanted, "stocks": len(codes), "inserted": inserted,
        "mismatched": mismatched[:30], "failureCount": len(failed), "failures": failed[:30],
    }


def download_official_daily_bars(
    days: int = 140,
    delay: float = 0.35,
    *,
    end_date: date | None = None,
    run_triangle_scan: bool = True,
) -> dict[str, Any]:
    """Fetch each market once per date; preserve existing bars and fill only gaps."""
    initialize_database()
    end = end_date or date.today()
    start = end - timedelta(days=max(60, days))
    dates = list(_calendar_days(start, end))
    inserted = 0
    source_failures: list[dict[str, str]] = []
    otc_unsourced: list[date] = []
    gap_days: list[date] = []
    tpex_down: str | None = None
    _progress.update({"phase": "official", "date": None, "index": 0, "total": len(dates), "yahooDone": 0, "yahooTotal": 0})
    refresh = _refresh_days(dates, end)
    tw_now = datetime.now(TW_TZ)
    final_plan = _final_refresh_plan(dates, tw_now)   # 2026-12-11 例行檢查：最近兩個交易日 16:30 後、隔天早上各重抓一次
    final_done: dict[str, Any] = {}
    for index, trade_date in enumerate(dates, start=1):
        _progress.update({"date": trade_date.isoformat(), "index": index})
        if _session_open(trade_date):   # 看當下的時間：這一輪可能是 13:35 前開始、跑到今天時已經收盤
            continue
        # 每小時一輪、往回 60 天：已經收齊的日子不用再打證交所／櫃買（一直重打會被證交所限流，
        # 限流時連今天都抓不到，上櫃備援也跟著跳過）
        tse_done, otc_done = _day_done(trade_date, tw_now)
        phases = final_plan.get(trade_date, [])
        # 2026-12-05：全市場成交量偏低的日子重抓一次，把不完整的資料換掉；2026-12-11：最近兩個交易日的最終量也重抓
        forced = trade_date in refresh or bool(phases)
        early = _early_today(trade_date, tw_now)   # 今天 16:30 前：每輪都拿官方的大量換掉（不打 FinMind）
        if forced:
            tse_done = otc_done = False
        if tse_done and otc_done:
            gap_days.append(trade_date)   # 收齊的日子：最後再補一次族群股裡缺的上櫃代號
            continue
        if tse_done:
            twse_rows = []  # 上市已經收過了：這天確定有開市，只差上櫃
        else:
            try:
                twse_rows = fetch_twse_day(trade_date)
            except Exception as error:  # noqa: BLE001
                source_failures.append(
                    {"date": trade_date.isoformat(), "source": "TWSE", "error": str(error)}
                )
                print(f"[{index}/{len(dates)}] {trade_date}: 證交所取得失敗，整日暫不寫入", flush=True)
                time.sleep(max(0.0, delay))
                continue
            if not twse_rows:
                print(f"[{index}/{len(dates)}] {trade_date}: 休市或尚未公布，整日略過", flush=True)
                time.sleep(max(0.0, delay))
                continue

        day_rows = list(twse_rows)
        tpex_rows: list[dict[str, Any]] = []
        tpex_error: str | None = None
        if tpex_down is None:
            try:
                tpex_rows = fetch_tpex_day(trade_date)
            except Exception as error:  # noqa: BLE001
                tpex_error = str(error)
                # 櫃買被擋時每一天都要重試三個網址、等十幾秒，60 天就卡十幾分鐘：這一輪剩下的日子不打了
                tpex_down = tpex_error
        if not tpex_rows and not _otc_bars_exist(trade_date):
            # 櫃買中心從 Railway 出去被擋（2026-09-22 起 403／連線重置）：這天上櫃的日K還沒有，
            # 改用 FinMind 補；只寫資料庫已知是上櫃的代號。
            tpex_rows, finmind_note = _finmind_otc_day(trade_date)
            source_failures.append({
                "date": trade_date.isoformat(), "source": "TPEx",
                "error": tpex_error or (f"櫃買這一輪連不上，略過（{tpex_down[:200]}）" if tpex_down else "櫃買回空清單"),
                "finmind": finmind_note,
            })
        elif tpex_error:
            source_failures.append({"date": trade_date.isoformat(), "source": "TPEx", "error": tpex_error})
        if forced and not tpex_rows:
            # 重抓的日子：櫃買官方抓不到（被擋）時，上櫃的不完整資料也要換——改用 FinMind 整天的資料（量比資料庫大才會換）
            try:
                tpex_rows, _note = _finmind_otc_day(trade_date)
            except Exception:  # noqa: BLE001
                tpex_rows = []
        if not tpex_rows:
            otc_unsourced.append(trade_date)  # 櫃買跟 FinMind 都沒給：迴圈結束後用 Yahoo 補缺的代號
        day_rows.extend(tpex_rows)
        day_inserted = (_upsert_day if (forced or early) else _save_day)(day_rows)
        inserted += day_inserted
        if trade_date in refresh:
            _refreshed_days.add(trade_date.isoformat())
        if phases and twse_rows:
            # 上市有抓到才算這個階段做過（上櫃量差很小，另外由 bars_history 每 6 小時拿鏡像把量補大）
            note = {"at": datetime.now(TW_TZ).isoformat(timespec="seconds"), "tse": len(twse_rows), "otc": len(tpex_rows), "changed": day_inserted}
            _mark_final_refresh(trade_date, phases, note)
            final_done[trade_date.isoformat()] = {"phases": phases, **note}
        print(
            f"[{index}/{len(dates)}] {trade_date}: 官方 {len(day_rows)} 筆，{'重抓換掉／' if (forced or early) else ''}新增 {day_inserted} 筆",
            flush=True,
        )
        time.sleep(max(0.0, delay))

    yahoo_otc: dict[str, Any] | None = None
    if otc_unsourced:
        try:
            yahoo_otc = _yahoo_otc_fill(otc_unsourced[-YAHOO_OTC_MAX_DATES:])
            inserted += int(yahoo_otc.get("inserted") or 0)
        except Exception as error:  # noqa: BLE001
            yahoo_otc = {"error": f"{type(error).__name__}: {error}"}
        print(f"上櫃日K Yahoo 備援：{yahoo_otc}", flush=True)
    yahoo_gap: dict[str, Any] | None = None
    if gap_days:
        try:
            yahoo_gap = _yahoo_otc_fill(gap_days[-YAHOO_OTC_GAP_DAYS:], group_only=True, attempt_key="gap:")
            inserted += int(yahoo_gap.get("inserted") or 0)
        except Exception as error:  # noqa: BLE001
            yahoo_gap = {"error": f"{type(error).__name__}: {error}"}
        print(f"上櫃日K 收齊日子補漏（族群股）：{yahoo_gap}", flush=True)
    _progress["phase"] = "done"

    with get_connection() as connection:
        stock_count = int(
            connection.execute("SELECT COUNT(DISTINCT stock_code) FROM bars_1d").fetchone()[0]
        )
        bar_count = int(connection.execute("SELECT COUNT(*) FROM bars_1d").fetchone()[0])

    scan_summary = None
    if run_triangle_scan and inserted:
        from triangle_screener import scan_all_triangles

        scan_summary = scan_all_triangles()["summary"]
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "requested_dates": len(dates),
        "inserted_bars": inserted,
        "stock_count": stock_count,
        "bar_count": bar_count,
        "source_failures": source_failures,
        "final_refresh": final_done,
        "yahoo_otc": yahoo_otc,
        "yahoo_otc_gap": yahoo_gap,
        "triangle_scan": scan_summary,
    }


# ------------------------------------------------------------------ 2026-12-11 例行檢查：最近 30 個交易日的成交量一次補正（2026-12-12 改成 260 天，見 VOLUME_FIX_KEY）
# 之前存進去的量大多是只有一般交易的早期版本（見 FINAL_REFRESH_DAYS 上面的說明）。啟動 20 分鐘後在背景跑一次：
# 上市一天一份證交所 MI_INDEX（間隔 3 秒）、上櫃用 tw-groups 鏡像的月檔（不打櫃買）；只把「收盤價對得上、官方量比較大」的量換掉，
# 開高低收不動。跑完記在資料庫（VOLUME_FIX_KEY），之後不再跑；中途出錯就停，下次啟動再試。
# 2026-12-12 例行檢查：回測複查發現上市 11xx～17xx（水泥、食品、塑膠、紡織、電機、電器電纜、化學，共約 174 檔）
# 2026-03-30～2026-08-14 的量只有實際的千分之一（例如台泥 1101 那段存 18～40 張，實際約 2 萬張），30 天的補正碰不到。
# 換一個新的 key、範圍拉長到最近 260 個交易日（約一年）再跑一次：一樣只在收盤價對得上、官方量比較大時換量，前 30 天已經對的不會變。
VOLUME_FIX_KEY = "volume_fix_260d_2026_12_12"
VOLUME_FIX_DAYS = 260
VOLUME_FIX_DELAY = 3.0
# 2026-12-11 例行檢查（複查）：啟動後 3 分鐘 bars_history 第一輪也會打證交所（還原事件、除權息），兩邊疊在一起會超過證交所約每 5 秒 3 次的上限；
# 改成 20 分鐘後才開始，那時 bars_history 還在跑就再等它（最多 30 分鐘）
VOLUME_FIX_START_DELAY = 20 * 60
VOLUME_FIX_WAIT_STEP = 60
VOLUME_FIX_MAX_WAIT = 30 * 60
_volume_fix_state: dict[str, Any] = {"status": "idle"}
_volume_fix_started = False


def raise_volumes(trade_date: date, rows: list[dict[str, Any]]) -> dict[str, int]:
    """這天已經存的日K：收盤價跟官方一樣、官方量比較大的，只把量換成官方的（不會變小，價格不動）。
    rows 要有 stock_code、close、volume（張）。回 {checked, raised, lots, priceMismatch}。"""
    out = {"checked": 0, "raised": 0, "lots": 0, "priceMismatch": 0}
    official = {str(r["stock_code"]).strip().upper(): r for r in rows if r.get("close")}
    if not official:
        return out
    day = trade_date.isoformat()
    with get_connection() as connection:
        stored = connection.execute(
            "SELECT stock_code, bar_time, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ? || 'z'", (day, day)
        ).fetchall()
        updates = []
        for row in stored:
            item = official.get(str(row["stock_code"]).strip().upper())
            if item is None:
                continue
            out["checked"] += 1
            if abs(float(row["close"]) - float(item["close"])) > 1e-6:
                out["priceMismatch"] += 1
                continue
            new, old = int(item["volume"] or 0), int(row["volume"] or 0)
            if new > old:
                updates.append((new, row["stock_code"], row["bar_time"], new))
                out["lots"] += new - old
        if updates:
            connection.executemany("UPDATE bars_1d SET volume = ? WHERE stock_code = ? AND bar_time = ? AND volume < ?", updates)
            out["raised"] = len(updates)
    if out["raised"]:
        day_versions.bars_1d.touched([day])
    return out


def _volume_fix_days(count: int, before: date) -> list[date]:
    """before 之前、上市日K收齊的最近 count 個交易日（新的在前）。"""
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT substr(b.bar_time, 1, 10) AS d FROM bars_1d b JOIN stocks s ON s.stock_code = b.stock_code
               WHERE s.market = 'TSE' AND b.bar_time >= ? AND b.bar_time < ?
               GROUP BY d HAVING COUNT(*) >= ? ORDER BY d DESC LIMIT ?""",
            ((before - timedelta(days=count * 2 + 30)).isoformat(), before.isoformat(), TSE_DAY_COMPLETE_MIN, count),
        ).fetchall()
    return [date.fromisoformat(str(r["d"])) for r in rows]


def _mirror_otc_rows(month: dict[str, Any], day: str) -> list[dict[str, Any]] | None:
    rows = (month.get("days") or {}).get(day)
    if rows is None:
        return None
    out = []
    for row in rows:
        try:
            code, _name, _o, _h, _l, close, _chg, volume = row[:8]
            out.append({"stock_code": str(code).strip().upper(), "close": float(close), "volume": shares_to_lots(volume)})
        except (TypeError, ValueError):
            continue
    return out


def correct_recent_volumes(
    *, days: int = VOLUME_FIX_DAYS, delay: float = VOLUME_FIX_DELAY, sleep: Callable[[float], None] = time.sleep,
    twse_loader: Callable[[date], list[dict[str, Any]]] | None = None,
    otc_month_loader: Callable[[str], dict[str, Any]] | None = None,
    now: datetime | None = None, force: bool = False,
) -> dict[str, Any]:
    """最近 days 個交易日的成交量補正（只跑一次）：上市 MI_INDEX、上櫃鏡像月檔；出錯就停（不記完成，下次啟動再試）。"""
    stored = _meta_get(VOLUME_FIX_KEY)
    if stored and not force:
        try:
            done = json.loads(stored)
        except ValueError:
            done = {"raw": stored}
        _volume_fix_state.clear()
        _volume_fix_state.update({**done, "status": "done"})
        return dict(_volume_fix_state)
    initialize_database()
    tw_now = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    targets = _volume_fix_days(days, tw_now.date())
    twse = twse_loader or (lambda day: fetch_twse_day(day))
    if otc_month_loader is None:
        from bars_history import load_mirror_month

        def otc_month_loader(ym: str) -> dict[str, Any]:
            return load_mirror_month(ym, volatile=True)

    summary: dict[str, Any] = {
        "status": "running", "startedAt": tw_now.isoformat(timespec="seconds"), "finishedAt": None,
        "from": targets[-1].isoformat() if targets else None, "to": targets[0].isoformat() if targets else None,
        "tse": {"days": 0, "checked": 0, "raised": 0, "lots": 0, "priceMismatch": 0},
        "otc": {"days": 0, "checked": 0, "raised": 0, "lots": 0, "priceMismatch": 0, "missingDays": []},
        "byDay": {}, "error": None,
    }
    _volume_fix_state.clear()
    _volume_fix_state.update(summary)

    def add(market: str, day: date, result: dict[str, int]) -> None:
        bucket = summary[market]
        bucket["days"] += 1
        for key in ("checked", "raised", "lots", "priceMismatch"):
            bucket[key] += result[key]
        if result["raised"]:
            summary["byDay"].setdefault(day.isoformat(), {})[market] = result["raised"]
        _volume_fix_state.update(summary)

    for position, day in enumerate(targets):
        if position:
            sleep(delay)
        try:
            rows = twse(day)
        except Exception as error:  # noqa: BLE001
            summary["error"] = f"證交所 {day} 抓不到：{type(error).__name__}: {error}"[:300]
            break
        if not rows:
            summary["error"] = f"證交所 {day} 回空的（可能被限流），先停"
            break
        add("tse", day, raise_volumes(day, [r for r in rows if r.get("market") == "TSE"]))
    if not summary["error"]:
        for ym in sorted({day.strftime("%Y-%m") for day in targets}):
            sleep(delay)
            try:
                month = otc_month_loader(ym)
            except Exception as error:  # noqa: BLE001
                summary["error"] = f"上櫃鏡像 {ym} 抓不到：{type(error).__name__}: {error}"[:300]
                break
            for day in sorted(d for d in targets if d.strftime("%Y-%m") == ym):
                otc_rows = _mirror_otc_rows(month, day.isoformat())
                if otc_rows is None:
                    summary["otc"]["missingDays"].append(day.isoformat())
                    continue
                add("otc", day, raise_volumes(day, otc_rows))
    summary["finishedAt"] = datetime.now(TW_TZ).isoformat(timespec="seconds")
    summary["status"] = "stopped" if summary["error"] else "done"
    if not summary["error"]:
        try:
            _meta_set(VOLUME_FIX_KEY, json.dumps(summary, ensure_ascii=False))
        except Exception as error:  # noqa: BLE001
            summary["error"] = f"記錄完成失敗：{type(error).__name__}: {error}"[:300]
    _volume_fix_state.clear()
    _volume_fix_state.update(summary)
    print(
        f"日K成交量補正（最近 {len(targets)} 個交易日）：{summary['status']} 上市換 {summary['tse']['raised']} 筆（+{summary['tse']['lots']} 張）"
        f"、上櫃換 {summary['otc']['raised']} 筆（+{summary['otc']['lots']} 張）、收盤對不上 "
        f"{summary['tse']['priceMismatch'] + summary['otc']['priceMismatch']} 筆、錯誤 {summary['error']}",
        flush=True,
    )
    return dict(summary)


def volume_fix_status() -> dict[str, Any]:
    """給 /api/hub/persistence/status → dailyBarsCollector.volumeFix 看。"""
    if _volume_fix_state.get("status") == "idle":
        stored = _meta_get(VOLUME_FIX_KEY)
        if stored:
            try:
                return {**json.loads(stored), "status": "done"}
            except ValueError:
                return {"status": "done"}
    return {key: value for key, value in _volume_fix_state.items() if key != "byDay"} | {"byDayCount": len(_volume_fix_state.get("byDay") or {})}


def start_volume_fix_later(delay_seconds: float = VOLUME_FIX_START_DELAY) -> bool:
    """主站啟動 20 分鐘後在背景跑一次成交量補正（做過就什麼都不做）。HANSTOCK_DAILY_VOLUME_FIX_ENABLED=false 可關。"""
    global _volume_fix_started
    import os
    import threading

    if os.getenv("HANSTOCK_DAILY_VOLUME_FIX_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return False
    if _volume_fix_started or _meta_get(VOLUME_FIX_KEY):
        return False
    _volume_fix_started = True
    _volume_fix_state.update({"status": "scheduled"})
    threading.Thread(target=run_volume_fix_job, kwargs={"delay_seconds": delay_seconds}, name="hanstock-daily-volume-fix", daemon=True).start()
    return True


def _bars_history_running() -> bool:
    try:
        from bars_history import status as bars_history_status

        return bool(bars_history_status().get("running"))
    except Exception:  # noqa: BLE001
        return False


def _rebuild_heilong_full() -> dict[str, Any]:
    from heilong_backtest import rebuild

    return rebuild(force=True)


def run_volume_fix_job(
    *, delay_seconds: float = VOLUME_FIX_START_DELAY, sleep: Callable[[float], None] = time.sleep,
    busy: Callable[[], bool] = _bars_history_running, fix: Callable[[], dict[str, Any]] | None = None,
    rebuild: Callable[[], dict[str, Any]] = _rebuild_heilong_full,
) -> dict[str, Any] | None:
    """背景執行緒：等 delay_seconds、bars_history 還在跑就再等（最多 VOLUME_FIX_MAX_WAIT），再補正一次成交量。
    2026-12-11 例行檢查（複查）：有補大的量就把黑龍表整張重算一次（黑龍表存了 volume、val5，平常只重算最新 3 天，舊日子會留著少的量）。"""
    sleep(max(0.0, delay_seconds))
    waited = 0
    while waited < VOLUME_FIX_MAX_WAIT and busy():
        sleep(VOLUME_FIX_WAIT_STEP)
        waited += VOLUME_FIX_WAIT_STEP
    if _meta_get(VOLUME_FIX_KEY):
        return None   # 等的時候別的地方已經做完了
    try:
        result = (fix or correct_recent_volumes)()
    except Exception as error:  # noqa: BLE001
        _volume_fix_state.update({"status": "stopped", "error": f"{type(error).__name__}: {error}"[:300]})
        print(f"日K成交量補正失敗：{error}", flush=True)
        return None
    raised = int((result.get("tse") or {}).get("raised") or 0) + int((result.get("otc") or {}).get("raised") or 0)
    if raised:
        try:
            built = rebuild() or {}
            note = {"rebuilt": built.get("rebuiltCount"), "rows": built.get("rows"), "error": None}
        except Exception as error:  # noqa: BLE001
            note = {"rebuilt": None, "rows": None, "error": f"{type(error).__name__}: {error}"[:300]}
            print(f"日K成交量補正後重算黑龍表失敗：{error}", flush=True)
        _volume_fix_state["heilong"] = note
        result["heilong"] = note
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="HanStock 證交所＋櫃買中心日 K 補下載")
    parser.add_argument("--days", type=int, default=140)
    parser.add_argument("--delay", type=float, default=0.35)
    parser.add_argument("--skip-triangle-scan", action="store_true")
    args = parser.parse_args()
    result = download_official_daily_bars(
        days=args.days,
        delay=args.delay,
        run_triangle_scan=not args.skip_triangle_scan,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
