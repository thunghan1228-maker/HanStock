"""Backfill HanStock daily bars from official TWSE and TPEx after-hours data."""

from __future__ import annotations

import argparse
import json
import time
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from typing import Any, Callable, Iterable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from database import get_connection, initialize_database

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
    volume = max(0, int((volume_value or 0) / 1000))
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
        volume = max(0, int((_number(_tpex_openapi_field(entry, "shares")) or 0) / 1000))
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
        rows = parse_market_payload(payload, trade_date, "OTC")
        if rows:
            return rows
    except Exception:  # noqa: BLE001
        pass
    payload = fetcher(
        TPEX_LEGACY_URL,
        {"l": "zh-tw", "o": "json", "d": _roc_date(trade_date), "s": "0,asc,0"},
    )
    return parse_market_payload(payload, trade_date, "OTC")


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
        return connection.total_changes - changes_before_bars


# 2026-12-05 日K成交量修正：2026-11-24 全部股票的日K只有正常成交量的 3～30%，而且很多檔開盤價＝收盤價（2330 開 2230 收 2230）——
# 那天收盤前就把「還沒收齊」的資料寫進 bars_1d，之後 _save_day 是 ON CONFLICT DO NOTHING、這一天又算「收齊」不再重抓，錯的資料就一直留著
# （成交量副圖那天幾乎是空的、隔天「量增」永遠成立）。這裡加「重抓換掉」：官方量比資料庫的大＝資料庫那筆不完整，整根換成官方的。
SUSPECT_LOW_RATIO = 0.25        # 這天的量不到自己前 10 個交易日中位數的 25% ＝ 量異常低
SUSPECT_DAY_FRAC = 0.10         # 能比較的股票裡量異常低的占比 ≥ 10% ＝ 這天的資料不完整
SUSPECT_LOOKBACK = 10
SUSPECT_MIN_MEDIAN = 300        # 前 10 日中位數不到 300 張的冷門股不拿來比（量本來就忽大忽小）
SUSPECT_MIN_STOCKS = 100        # 當天至少 100 檔能比較才判斷
REFRESH_TODAY_FROM = datetime_time(16, 30)   # 今天要 16:30 以後才算最終資料（官方 14:00～15:00 才公布）
_refreshed_days: set[str] = set()   # 這個程序已經重抓過的日子（每天最多重抓一次，不會一直打證交所）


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
        return connection.total_changes - changes_before_bars


def _suspect_volume_days(start: date, end: date) -> set[date]:
    """收盤前寫進去的不完整日K：這天「成交量不到自己前 10 個交易日中位數 25%」的股票占比 ≥ 10% 就算。
    （2026-11-24 實測：82 檔裡 41% 的股票量不到 25%、54% 開盤＝收盤；全市場總量只剩 0.65 倍，所以看總量抓不到。
    正常日子這個占比中位數是 0、90% 的日子 < 2.6%、最高 ~12%。）每天要有 100 檔以上能比較才判斷。"""
    try:
        with get_connection() as connection:
            rows = connection.execute(
                """
                SELECT stock_code, substr(bar_time, 1, 10) AS d, volume FROM bars_1d
                WHERE bar_time >= ? AND bar_time < ? || 'z' ORDER BY stock_code, d
                """,
                ((start - timedelta(days=21)).isoformat(), end.isoformat()),
            ).fetchall()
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


def _day_done(trade_date: date) -> tuple[bool, bool]:
    """(上市已收齊, 上櫃已收齊)。查不到（例如測試用的假連線）就當都還沒收，照原本流程全部重抓。"""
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
    for index, trade_date in enumerate(dates, start=1):
        _progress.update({"date": trade_date.isoformat(), "index": index})
        # 每小時一輪、往回 60 天：已經收齊的日子不用再打證交所／櫃買（一直重打會被證交所限流，
        # 限流時連今天都抓不到，上櫃備援也跟著跳過）
        tse_done, otc_done = _day_done(trade_date)
        forced = trade_date in refresh   # 2026-12-05：全市場成交量偏低的日子重抓一次，把不完整的資料換掉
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
        day_inserted = (_upsert_day if forced else _save_day)(day_rows)
        inserted += day_inserted
        if forced:
            _refreshed_days.add(trade_date.isoformat())
        print(
            f"[{index}/{len(dates)}] {trade_date}: 官方 {len(day_rows)} 筆，{'重抓換掉／' if forced else ''}新增 {day_inserted} 筆",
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
        "yahoo_otc": yahoo_otc,
        "yahoo_otc_gap": yahoo_gap,
        "triangle_scan": scan_summary,
    }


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
