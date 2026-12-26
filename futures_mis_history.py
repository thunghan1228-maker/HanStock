"""期貨 1 分K 本機保存（期交所 MIS），網站 K 線圖的前幾天（日盤＋夜盤）。

2026-12-11 使用者：永豐可能因為這個帳號期貨成交量少，限制／關掉期貨行情 API；每日查詢額度（500 MB，股票期貨共用）也快用完，
官方文件也不准拿 Snapshot／Kbars 當即時報價輪詢 → 期貨（台指期近月、小台、微台、股期、小型股期、ETF 期貨）全部改用期交所 MIS，
不再碰永豐。MIS 的 getChartData1M 只給「現在這一盤」的 1 分K，網站 K 線圖要前幾天，所以這裡自己存：
- 寫：每次 txf_mis.chart_1m 抓到（網站代打、這裡自己抓）就寫進資料庫（寫穿，只寫有變的那幾根）；
- 收：主要部署每個交易日 13:47（日盤收完）、05:02（夜盤收完）自己把台指、微台、小台和自選股那幾十檔股期整盤抓一次
  （近月合約用 getQuoteList 找，每次間隔 1 秒以上），啟動後也先抓一次；
- 讀：某商品最近 N 天的 1 分K（5 分K 用 futures_bar_bootstrap 同一套聚合），再接上現在這一盤（chart_1m）。
MIS 的 1 分K 時間是那根的「結束時間」（084600＝08:45～08:46，最後一根還在走），存成開始時間；
夜盤過了午夜的算隔天（星期五晚上那一盤接到星期六 00:00～05:00）。資料庫跟其他功能同一個（database.get_connection，Railway Volume）。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Optional

from futures_bar_bootstrap import _SessionWindow, _aggregate_1d, _aggregate_5m, _session_window
from otc_index import FIVE_MIN_MS, ONE_MIN_MS, TW_TZ

logger = logging.getLogger("hanstock.futures_mis_history")

SOURCE = "taifex_mis_store"
INDEX_ROOTS = ("TXF", "TMF", "MXF")          # 台指期、微型台指、小型台指：期交所 KindID 1
STOCK_KINDS = ("4", "8", "5", "9")           # 股票期貨、小型股票期貨、ETF 期貨、小型 ETF 期貨
# 自選股「熱門股票期貨」「小型股票期貨」（tw-groups client_body.html 的 WL_SF_HOT、WL_SF_MINI，微台另外算）＋首頁台積電期、聯電期、台灣50期
DEFAULT_STOCK_CIDS = (
    "CDF", "NYF", "CCF", "CAF", "CEF", "CHF", "CKF", "CYF", "DHF", "DIF", "DQF", "DXF", "FZF", "HSF", "KUF", "LXF", "OZF", "QZF",
    "NWF", "RKF", "OVF", "FRF", "IXF", "IRF", "PJF", "GUF", "NOF", "PLF", "OWF", "CFF", "IIF", "DGF", "NSF", "LYF", "QDF", "PQF",
    "KBF", "KGF", "NDF", "NAF", "HBF", "FTF", "LUF",
    "QHF", "RVF", "UOF", "VPF", "SRF", "QFF", "RWF", "VGF", "QIF", "OLF", "PUF", "PWF", "QEF", "QNF", "PBF", "RGF", "QSF", "SFF",
    "UHF", "SVF", "ULF", "UWF", "SEF", "QRF",
)
KEEP_CALENDAR_DAYS = 14                      # 網站最多要 7 天（5 分K）；多留一週，資料庫不要一直長
DAY_MS = 24 * 60 * 60 * 1000
COLLECT_DAY_AT, COLLECT_DAY_UNTIL = "13:47", "15:00"       # 日盤 13:45 收完
COLLECT_NIGHT_AT, COLLECT_NIGHT_UNTIL = "05:02", "08:45"   # 夜盤 05:00 收完
COLLECT_SPACING_SECONDS = 1.2                # 期交所 MIS 擋過資料中心 IP，每次間隔 1 秒以上
STARTUP_DELAY_SECONDS = 90
LOOP_SECONDS = 30
SESSION_REFRESH_SECONDS = 30                 # 讀的時候接上現在這一盤：同一盤 30 秒內共用
MIS_FAIL_BACKOFF_SECONDS = 60                # MIS 讀不到：60 秒內只給資料庫裡的（不要每個請求都卡 8 秒）
FUTURE_TOLERANCE_MS = 2 * ONE_MIN_MS
MONTH_LETTERS = "ABCDEFGHIJKL"
_ROOT = re.compile(r"^[A-Z]{2}F$")
_SYMBOL = re.compile(r"^([A-Z]{2}F)([A-L])([0-9])-([FM])$")
_TABLE = "futures_mis_bars_1m"

_written_lock = threading.Lock()
_written: dict[tuple[str, str], dict[int, tuple[float, float, float, float, int]]] = {}
_serve_lock = threading.Lock()
_session_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]], Optional[str]]] = {}
_mis_state: dict[str, float] = {"failedAt": float("-inf")}
_contracts_state: dict[str, float] = {"failedAt": float("-inf")}
CONTRACTS_RETRY_SECONDS = 600
_collector: dict[str, Any] = {"running": False, "done": set(), "retry": {}, "lastRunAt": None, "lastResult": None, "lastError": None}
COLLECT_RETRY_SECONDS = (120, 300, 600, 1200, 1800)   # 沒收齊：2、5、10、20 分鐘後再收，之後每 30 分鐘（到那一盤的收集時段結束）
_collector_lock = threading.Lock()


# ------------------------------------------------------------------ 代號
def root_of(code: str) -> Optional[str]:
    """TXFR1／TXFL6／CDFR1 → TXF／CDF（商品代號：兩個英文字母＋F）。"""
    root = str(code or "").strip().upper()[:3]
    return root if _ROOT.match(root) else None


def collect_roots() -> list[str]:
    """收盤後要抓的商品：台指、微台、小台＋HANSTOCK_FUT_HISTORY_CIDS（逗號分隔；沒設＝自選股那兩組股期＋台積電期、聯電期、台灣50期）。"""
    raw = os.getenv("HANSTOCK_FUT_HISTORY_CIDS", "").strip()
    cids = [c.strip().upper() for c in raw.split(",")] if raw else list(DEFAULT_STOCK_CIDS)
    out: list[str] = []
    for cid in [*INDEX_ROOTS, *cids]:
        if _ROOT.match(cid) and cid not in out:
            out.append(cid)
    return out


def _num(value: Any) -> Optional[float]:
    try:
        out = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _int(value: Any) -> int:
    number = _num(value)
    return max(0, int(number)) if number is not None else 0


def _date8(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{8}", text):
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    except ValueError:
        return None


def _is_trading_day(day: date) -> bool:
    from trading_days import is_trading_day

    return is_trading_day(day)


def _latest_trading_day(day: date) -> date:
    for _ in range(30):
        if _is_trading_day(day):
            return day
        day -= timedelta(days=1)
    return day


def night_start_date(clock: datetime) -> date:
    """夜盤（15:00～隔天 05:00）開始那天：15:00 以前算前一個晚上；往前找到交易日（週末、休市日沒有夜盤開始）。
    星期六 05:02 → 星期五；星期一 08:00 → 上星期五。"""
    day = clock.date() if clock.strftime("%H:%M") >= "15:00" else clock.date() - timedelta(days=1)
    return _latest_trading_day(day)


def day_session_date(clock: datetime) -> date:
    """日盤那天（MIS 沒給 CDate 時才用）：08:45 以前算前一個交易日。"""
    day = clock.date() if clock.strftime("%H:%M") >= "08:45" else clock.date() - timedelta(days=1)
    return _latest_trading_day(day)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


# ------------------------------------------------------------------ 解析
def parse_chart(symbol_id: str, payload: Any, *, now: Optional[datetime] = None) -> list[dict[str, Any]]:
    """期交所 getChartData1M → [{ts（開始時間 ms）, open, high, low, close, volume, session, session_date, symbol}]。
    日盤用 Quote.CDate 當日期；夜盤用現在時間推開始那天（15:00 以後的那幾根算那天、00:00～05:00 算隔天），
    Quote.CDate 對不上那一盤（還是上一盤的資料）、或推出來有未來的 K 棒（日期推錯）就整份不要。"""
    symbol = str(symbol_id or "").strip().upper()
    match = _SYMBOL.match(symbol)
    if not match or not isinstance(payload, dict):
        return []
    night = match.group(4) == "M"
    clock = now or datetime.now(TW_TZ)
    rt = payload.get("RtData") if isinstance(payload.get("RtData"), dict) else {}
    ticks = rt.get("Ticks") or []
    if not isinstance(ticks, list) or not ticks:
        return []
    quote = rt.get("Quote") if isinstance(rt.get("Quote"), dict) else {}
    cdate = _date8(quote.get("CDate"))
    if night:
        start_day = night_start_date(clock)
        if cdate is not None and cdate not in (start_day, start_day + timedelta(days=1)):
            logger.info("[Futures MIS] %s 夜盤日期對不上（CDate=%s、推的是 %s 開始那盤），不存", symbol, cdate, start_day)
            return []
    else:
        start_day = cdate or day_session_date(clock)
        if start_day > clock.date():
            return []
    field = rt.get("Field") if isinstance(rt.get("Field"), list) else []
    index = {name: i for i, name in enumerate(field)} if set(field) >= {"T", "O", "H", "L", "C", "V"} else {"T": 0, "O": 1, "H": 2, "L": 3, "C": 4, "V": 5}
    rows: dict[int, dict[str, Any]] = {}
    for tick in ticks:
        if not isinstance(tick, (list, tuple)) or len(tick) <= max(index.values()):
            continue
        label = str(tick[index["T"]]).strip()
        if not re.fullmatch(r"\d{6}", label):
            continue
        hh, mm, ss = int(label[:2]), int(label[2:4]), int(label[4:6])
        if hh > 23 or mm > 59 or ss > 59:
            continue
        day = start_day + timedelta(days=1) if night and hh < 12 else start_day
        end = datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=TW_TZ)
        o, h, l, c = (_num(tick[index[k]]) for k in ("O", "H", "L", "C"))
        if o is None or h is None or l is None or c is None or min(o, h, l, c) <= 0:
            continue
        ts = _ms(end - timedelta(minutes=1))
        rows[ts] = {
            "ts": ts, "open": o, "high": h, "low": l, "close": c, "volume": _int(tick[index["V"]]), "tick_count": 1,
            "session": "night" if night else "day", "session_date": start_day.isoformat(), "symbol": symbol,
        }
    bars = [rows[ts] for ts in sorted(rows)]
    if bars and bars[-1]["ts"] > _ms(clock) + FUTURE_TOLERANCE_MS:
        logger.info("[Futures MIS] %s 推出來的日期有未來的 K 棒（%s 開始那盤），不存", symbol, start_day)
        return []
    return bars


# ------------------------------------------------------------------ 資料庫
def _schema(connection: Any) -> None:
    connection.execute(
        f"""CREATE TABLE IF NOT EXISTS {_TABLE} (
            root TEXT NOT NULL,
            ts INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume INTEGER NOT NULL,
            session TEXT NOT NULL,
            session_date TEXT NOT NULL,
            symbol TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (root, ts)
        )"""
    )


def _db_key() -> str:
    import database

    return str(database.DATABASE_PATH)


def save_bars(root: str, bars: Iterable[dict[str, Any]], *, now: Optional[datetime] = None) -> int:
    """updated_at＝寫進去的時間（now，沒給就是現在）：收盤後才寫的那一盤最後一根＝整盤收齊了（_session_complete 看這個）。"""
    from database import get_connection

    stamp = (now or datetime.now(TW_TZ)).isoformat(timespec="seconds")
    rows = [
        (root, int(b["ts"]), float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]), _int(b.get("volume")),
         str(b.get("session") or ""), str(b.get("session_date") or ""), b.get("symbol"), stamp)
        for b in bars
    ]
    if not rows:
        return 0
    with get_connection() as connection:
        _schema(connection)
        connection.executemany(
            f"""INSERT INTO {_TABLE} (root, ts, open, high, low, close, volume, session, session_date, symbol, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(root, ts) DO UPDATE SET
                    open = excluded.open, high = excluded.high, low = excluded.low, close = excluded.close, volume = excluded.volume,
                    session = excluded.session, session_date = excluded.session_date, symbol = excluded.symbol, updated_at = excluded.updated_at""",
            rows,
        )
    return len(rows)


def stored_bars(root: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    from database import get_connection

    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute(
            f"SELECT ts, open, high, low, close, volume FROM {_TABLE} WHERE root = ? AND ts >= ? AND ts < ? ORDER BY ts",
            (root, int(start_ms), int(end_ms)),
        ).fetchall()
    return [{"ts": int(r["ts"]), "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]), "close": float(r["close"]),
             "volume": int(r["volume"]), "tick_count": 1} for r in rows]


def bar_updated_at(root: str, ts: int) -> Optional[datetime]:
    """那一根最後一次寫進資料庫的時間；沒有這一根回 None。"""
    from database import get_connection

    with get_connection() as connection:
        _schema(connection)
        row = connection.execute(f"SELECT updated_at FROM {_TABLE} WHERE root = ? AND ts = ?", (root, int(ts))).fetchone()
    return datetime.fromisoformat(str(row["updated_at"])) if row else None


def prune(now: Optional[datetime] = None) -> int:
    from database import get_connection

    cutoff = _ms(now or datetime.now(TW_TZ)) - KEEP_CALENDAR_DAYS * DAY_MS
    with get_connection() as connection:
        _schema(connection)
        return connection.execute(f"DELETE FROM {_TABLE} WHERE ts < ?", (cutoff,)).rowcount or 0


def record_chart(symbol_id: str, payload: Any, *, now: Optional[datetime] = None) -> int:
    """寫穿：解析一份 getChartData1M、只把跟上次寫的不一樣的那幾根寫進資料庫（還在走的那一根下次會蓋掉）。回寫了幾根。"""
    bars = parse_chart(symbol_id, payload, now=now)
    if not bars:
        return 0
    root = bars[0]["symbol"][:3]
    key = (_db_key(), root)
    sig = lambda b: (b["open"], b["high"], b["low"], b["close"], b["volume"])   # noqa: E731
    with _written_lock:
        seen = _written.setdefault(key, {})
        fresh = [b for b in bars if seen.get(b["ts"]) != sig(b)]
    if not fresh:
        return 0
    save_bars(root, fresh, now=now)
    with _written_lock:
        seen = _written.setdefault(key, {})
        if len(seen) > 5000:   # 換了好幾盤：舊的不用記
            seen.clear()
        for b in fresh:
            seen[b["ts"]] = sig(b)
    return len(fresh)


# ------------------------------------------------------------------ 找近月合約
def _rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    return [r for r in ((payload.get("RtData") or {}).get("QuoteList") or []) if isinstance(r, dict)]


def _month_key(symbol: str, year_digit: int) -> tuple[int, int]:
    y = int(symbol[4])
    return (y + 10 if y < year_digit - 1 else y, MONTH_LETTERS.index(symbol[3]))   # 跨十年（9 → 0）也排得對


def pick_near(rows: Iterable[dict[str, Any]], root: str, market: str, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """這個商品日盤（-F）／夜盤（-M）最近月份那一列。"""
    want = "M" if market == "1" else "F"
    year_digit = (now or datetime.now(TW_TZ)).year % 10
    best: Optional[tuple[tuple[int, int], dict[str, Any]]] = None
    for row in rows:
        symbol = str(row.get("SymbolID") or "").strip().upper()
        match = _SYMBOL.match(symbol)
        if not match or match.group(1) != root or match.group(4) != want:
            continue
        key = _month_key(symbol, year_digit)
        if best is None or key < best[0]:
            best = (key, row)
    return best[1] if best else None


def _taifex_contracts(contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]]) -> Optional[dict[str, dict[str, Any]]]:
    """期交所股票期貨標的清單（12 小時快取）；抓不到 10 分鐘內不再試（那個網頁逾時 30 秒，不要每個 K 線請求都卡住），回 None＝四類都問。"""
    if contracts_of is not None:
        return contracts_of()
    if time.monotonic() - _contracts_state["failedAt"] < CONTRACTS_RETRY_SECONDS:
        return None
    from stock_futures_rank import contracts

    try:
        return contracts()
    except Exception:
        _contracts_state["failedAt"] = time.monotonic()
        raise


def _stock_kind(mapping: Optional[dict[str, dict[str, Any]]], root: str) -> Optional[str]:
    """股期代號 → 期交所 KindID：ETF 期貨（標的 00 開頭）10000 單位＝5、小型 1000＝9；股票期貨 2000 股＝4、小型 100 股＝8。"""
    info = (mapping or {}).get(root)
    if not info:
        return None
    try:
        shares = int(info.get("shares") or 0)
    except (TypeError, ValueError):
        shares = 0
    if str(info.get("code") or "").startswith("00"):
        return "5" if shares >= 10000 else "9"
    return "4" if shares >= 2000 else "8"


def resolve_symbols(
    market: str,
    roots: Iterable[str],
    *,
    now: Optional[datetime] = None,
    sleep: Callable[[float], None] = time.sleep,
    quote_list: Optional[Callable[..., Any]] = None,
    contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """{商品: 近月那一列}：台指／微台／小台各問一次（CID），股期一類問一次（cid＝ALL，跟自選股共用快取）。"""
    if quote_list is None:
        from txf_mis import quote_list  # noqa: N813
    roots = [r for r in (root_of(x) for x in roots) if r]
    mapping = None
    if any(r not in INDEX_ROOTS for r in roots):
        try:
            mapping = _taifex_contracts(contracts_of)
        except Exception as exc:  # noqa: BLE001
            logger.info("[Futures MIS] 期交所股期清單抓不到，四類都問：%s", exc)
    kinds: set[str] = set()
    for root in roots:
        if root not in INDEX_ROOTS:
            kind = _stock_kind(mapping, root)
            kinds.update([kind] if kind else STOCK_KINDS)
    requests = [(root, None) for root in roots if root in INDEX_ROOTS] + [("ALL", kind) for kind in STOCK_KINDS if kind in kinds]
    fetched: dict[tuple[str, Optional[str]], list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    for i, (cid, kind) in enumerate(requests):
        if i:
            sleep(COLLECT_SPACING_SECONDS)
        try:
            fetched[(cid, kind)] = _rows(quote_list(market, cid, kind))
        except Exception as exc:  # noqa: BLE001
            errors[cid if kind is None else f"kind{kind}"] = f"{type(exc).__name__}: {exc}"[:200]
    stock_rows = [r for (cid, _kind), rows in fetched.items() if cid == "ALL" for r in rows]
    out: dict[str, dict[str, Any]] = {}
    for root in roots:
        row = pick_near(fetched.get((root, None), []) if root in INDEX_ROOTS else stock_rows, root, market, now)
        if row is not None:
            out[root] = row
    return out, errors


# ------------------------------------------------------------------ 收盤後自己抓
def _session_complete(root: str, market: str, row: dict[str, Any], clock: datetime) -> bool:
    """那一盤最後一根（日盤 13:44、夜盤隔天 04:59 開始那根）是收盤（日盤 13:45、夜盤 05:00）以後才寫的＝整盤收過了。
    2026-12-11 審查：原本只看「有沒有這一根」——13:44:xx 有人看圖，寫穿會先寫進還在走的那一根（收盤價、量都還不對），
    13:47 收的時候就整個略過，那根錯的會留 14 天。改看寫進去的時間：收盤前寫的不算。"""
    if market == "1":
        day = night_start_date(clock) + timedelta(days=1)
        end = datetime(day.year, day.month, day.day, 5, 0, tzinfo=TW_TZ)
    else:
        day = _date8(row.get("CDate")) or day_session_date(clock)
        end = datetime(day.year, day.month, day.day, 13, 45, tzinfo=TW_TZ)
    try:
        written = bar_updated_at(root, _ms(end - timedelta(minutes=1)))
        return written is not None and written >= end + timedelta(minutes=1)   # 收盤那一分鐘內寫的也不算（期交所最後一根可能還沒定）
    except Exception:  # noqa: BLE001
        return False


def collect_session(
    market: str,
    *,
    roots: Optional[Iterable[str]] = None,
    now: Optional[datetime] = None,
    sleep: Callable[[float], None] = time.sleep,
    skip_complete: bool = True,
    chart: Optional[Callable[[str], Any]] = None,
    quote_list: Optional[Callable[..., Any]] = None,
    contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """抓一盤（market＝'0' 日盤、'1' 夜盤）：每個商品找近月、有成交的抓整盤 1 分K 存起來；已經收齊的不重抓。"""
    if chart is None:
        from txf_mis import chart_1m as chart  # noqa: N813
    clock = now or datetime.now(TW_TZ)
    wanted = list(roots) if roots is not None else collect_roots()
    rows, errors = resolve_symbols(market, wanted, now=clock, sleep=sleep, quote_list=quote_list, contracts_of=contracts_of)
    stored: dict[str, int] = {}
    skipped: list[str] = []
    for root, row in rows.items():
        if _int(row.get("CTotalVolume")) <= 0:
            continue   # 這一盤沒成交（沒有夜盤的股期、還沒開盤）
        if skip_complete and _session_complete(root, market, row, clock):
            skipped.append(root)
            continue
        symbol = str(row.get("SymbolID") or "").strip().upper()
        sleep(COLLECT_SPACING_SECONDS)
        try:
            payload = chart(symbol)
            record_chart(symbol, payload, now=clock)   # 真的 chart_1m 自己已經寫過；這裡再寫一次只會寫有變的
            bars = parse_chart(symbol, payload, now=clock)
            if bars:
                # 最後一根一定重寫一次、記下這次的時間：收盤後收的就算整盤收齊（_session_complete），沒變的那幾根本來就對
                save_bars(root, bars[-1:], now=clock)
            stored[root] = len(bars)
        except Exception as exc:  # noqa: BLE001
            errors[root] = f"{type(exc).__name__}: {exc}"[:200]
    try:
        prune(clock)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Futures MIS] 清舊資料失敗：%s", exc)
    return {"market": market, "at": clock.isoformat(timespec="seconds"), "resolved": len(rows), "stored": stored,
            "skipped": skipped, "errors": errors}


def due_collect(clock: datetime, done: set[str]) -> Optional[tuple[str, str]]:
    """(key, market)：交易日 13:47～15:00 抓日盤；05:02～08:45 抓昨晚開始的夜盤（昨天是交易日才有，星期六清晨＝星期五晚上那一盤）。"""
    hm = clock.strftime("%H:%M")
    if COLLECT_DAY_AT <= hm < COLLECT_DAY_UNTIL and _is_trading_day(clock.date()):
        key = clock.date().isoformat() + " day"
        if key not in done:
            return key, "0"
    if COLLECT_NIGHT_AT <= hm < COLLECT_NIGHT_UNTIL:
        start = clock.date() - timedelta(days=1)
        key = start.isoformat() + " night"
        if _is_trading_day(start) and key not in done:
            return key, "1"
    return None


def run_collect(market: str, now: Optional[datetime] = None) -> dict[str, Any]:
    clock = now or datetime.now(TW_TZ)
    try:
        result = collect_session(market, now=clock)
        # 2026-12-26 例行檢查：期交所整批回 403、一根都沒收到，狀態卻寫沒有錯誤。沒收齊就把原因寫出來
        failed = None if collect_ok(result) else ("；".join(f"{k}：{v}" for k, v in list((result.get("errors") or {}).items())[:3]) or "找不到近月")[:300]
        _collector.update({"lastRunAt": clock.isoformat(timespec="seconds"), "lastResult": result, "lastError": failed})
        logger.info("[Futures MIS] %s盤 1 分K 收好：%s 個商品，略過 %s，錯誤 %s", "夜" if market == "1" else "日",
                    len(result["stored"]), len(result["skipped"]), result["errors"] or "無")
        return result
    except Exception as exc:  # noqa: BLE001
        _collector.update({"lastRunAt": clock.isoformat(timespec="seconds"), "lastError": f"{type(exc).__name__}: {exc}"[:300]})
        logger.exception("[Futures MIS] 收 1 分K 失敗")
        return {"error": _collector["lastError"]}


def collect_ok(result: dict[str, Any]) -> bool:
    """這一盤收齊了：沒有整個失敗、找得到近月、每個清單／商品都沒有錯誤（再收一次只會抓還沒收齊的，所以有一個錯就重來）。"""
    return "error" not in result and int(result.get("resolved") or 0) > 0 and not result.get("errors")


def collect_step(now: datetime, mono: float, run: Optional[Callable[[str, datetime], dict[str, Any]]] = None) -> Optional[dict[str, Any]]:
    """收集迴圈的一輪：該收的那一盤（due_collect）到了重試時間就收；收齊才記 done。
    2026-12-11 審查：原本一開始就記 done、失敗也不再收——13:47／05:02 那次期交所回 520，整盤就沒了。
    改成沒收齊就 2、5、10、20、30 分鐘後再收（還在 COLLECT_DAY_UNTIL／COLLECT_NIGHT_UNTIL 之前才會再收）。"""
    due = due_collect(now, _collector["done"])
    if not due:
        return None
    key, market = due
    tries, next_at = _collector["retry"].get(key, (0, float("-inf")))
    if mono < next_at:
        return None
    result = (run or run_collect)(market, now)
    keep = (now.date() - timedelta(days=3)).isoformat()
    if collect_ok(result):
        _collector["done"] = {k for k in _collector["done"] if k >= keep} | {key}
        _collector["retry"].pop(key, None)
    else:
        wait = COLLECT_RETRY_SECONDS[min(tries, len(COLLECT_RETRY_SECONDS) - 1)]
        _collector["retry"] = {k: v for k, v in _collector["retry"].items() if k >= keep} | {key: (tries + 1, mono + wait)}
        logger.warning("[Futures MIS] %s 沒收齊（第 %s 次），%s 秒後再收：%s", key, tries + 1, wait, result.get("error") or result.get("errors"))
    return result


def _collect_loop() -> None:
    time.sleep(STARTUP_DELAY_SECONDS)
    for market in ("0", "1"):   # 啟動後先抓一次：剛收（或正在走）的日盤、夜盤，資料庫今晚就開始有
        run_collect(market)
    while True:
        try:
            collect_step(datetime.now(TW_TZ), time.monotonic())
        except Exception:  # noqa: BLE001
            logger.exception("[Futures MIS] 收 1 分K 迴圈")
        time.sleep(LOOP_SECONDS)


def start_futures_history_collector() -> bool:
    """主要部署才開（persistent_app 跟股期看板收盤抓取放一起）；HANSTOCK_FUT_HISTORY_ENABLED=false 可以關。"""
    if os.getenv("HANSTOCK_FUT_HISTORY_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return False
    with _collector_lock:
        if _collector["running"]:
            return False
        _collector["running"] = True
    threading.Thread(target=_collect_loop, name="futures-mis-history", daemon=True).start()
    return True


def collector_status() -> dict[str, Any]:
    return {"roots": collect_roots(), "done": sorted(_collector["done"]), "retries": {k: v[0] for k, v in _collector["retry"].items()},
            **{k: _collector.get(k) for k in ("running", "lastRunAt", "lastResult", "lastError")}}


# ------------------------------------------------------------------ 讀（/api/hub/futures-bars 用）
def current_session_bars(
    root: str,
    market: str,
    *,
    now: datetime,
    monotonic_fn: Callable[[], float] = time.monotonic,
    chart: Optional[Callable[[str], Any]] = None,
    quote_list: Optional[Callable[..., Any]] = None,
    contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """現在這一盤（MIS getChartData1M，抓到也會寫進資料庫）；同一盤 30 秒內共用，MIS 讀不到 60 秒內不再試（只給資料庫裡的）。"""
    key = (root, market)
    mono = monotonic_fn()
    with _serve_lock:
        hit = _session_cache.get(key)
        failed_at = _mis_state["failedAt"]
    if hit and mono - hit[0] < SESSION_REFRESH_SECONDS:
        return hit[1], hit[2]
    if mono - failed_at < MIS_FAIL_BACKOFF_SECONDS:
        return (hit[1] if hit else []), "期交所 MIS 剛剛讀不到，先給資料庫裡的"
    if chart is None:
        from txf_mis import chart_1m as chart  # noqa: N813
    try:
        rows, errors = resolve_symbols(market, [root], now=now, sleep=lambda _s: None, quote_list=quote_list, contracts_of=contracts_of)
        row = rows.get(root)
        if row is None and errors:
            raise RuntimeError("; ".join(errors.values()))
        if row is None:
            bars, error = [], "期交所沒有這個商品的近月"
        else:
            symbol = str(row.get("SymbolID") or "").strip().upper()
            bars, error = parse_chart(symbol, chart(symbol), now=now), None
    except Exception as exc:  # noqa: BLE001
        with _serve_lock:
            _mis_state["failedAt"] = mono
        logger.info("[Futures MIS] %s 現在這一盤讀不到：%s", root, exc)
        return (hit[1] if hit else []), f"期交所 MIS 讀不到：{type(exc).__name__}"
    with _serve_lock:
        _session_cache[key] = (mono, bars, error)
    return bars, error


def _plain(bar: dict[str, Any]) -> dict[str, Any]:
    return {k: bar[k] for k in ("ts", "open", "high", "low", "close", "volume")} | {"tick_count": 1}


def get_bars(
    futures_code: str,
    interval: str = "5m",
    *,
    history_days: Optional[int] = None,
    live_refresh: bool = False,
    now_ms: Optional[int] = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    chart: Optional[Callable[[str], Any]] = None,
    quote_list: Optional[Callable[..., Any]] = None,
    contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """跟 futures_bar_bootstrap.get_resilient_futures_bars 一樣的回應（status、code、bars、bootstrap.history_1m…），
    bars＝資料庫最近 N 天的 1 分K＋現在這一盤；5 分K 用同一套聚合（live_refresh 才含正在走的那一根，跟原本永豐 Kbars 版一樣）。"""
    if interval not in {"1m", "5m", "1d"}:
        raise ValueError(f"不支援 interval: {interval}")
    requested = str(futures_code).strip().upper()
    root = root_of(requested)
    now_value = now_ms if now_ms is not None else _ms(datetime.now(TW_TZ))
    clock = datetime.fromtimestamp(now_value / 1000, TW_TZ)
    current_window = _session_window(now_value, requested)
    default_days = 180 if interval == "1d" else 7
    lookback_days = max(1, min(370, int(history_days or default_days)))
    history_window = _SessionWindow(current_window.name, current_window.start_ms - (lookback_days - 1) * DAY_MS, current_window.end_ms)
    stored: list[dict[str, Any]] = []
    store_error: Optional[str] = None
    session: list[dict[str, Any]] = []
    session_error: Optional[str] = None
    if root is None:
        store_error = session_error = f"期貨代號格式不對：{requested}"
    else:
        try:
            stored = stored_bars(root, history_window.start_ms, history_window.end_ms)
        except Exception as exc:  # noqa: BLE001
            store_error = f"資料庫讀不到：{type(exc).__name__}: {exc}"[:200]
        session, session_error = current_session_bars(
            root, "0" if current_window.name == "day" else "1", now=clock, monotonic_fn=monotonic_fn,
            chart=chart, quote_list=quote_list, contracts_of=contracts_of,
        )
    merged: dict[int, dict[str, Any]] = {int(b["ts"]): _plain(b) for b in stored}
    for bar in session:
        if history_window.start_ms <= int(bar["ts"]) < history_window.end_ms:
            merged[int(bar["ts"])] = _plain(bar)
    bars_1m = [merged[ts] for ts in sorted(merged)]
    if not live_refresh:
        current_minute = now_value - (now_value % ONE_MIN_MS)
        bars_1m = [b for b in bars_1m if b["ts"] < current_minute]   # 還在走的那一分鐘不給（跟原本 Kbars 一樣）
    if interval == "1m":
        bars = bars_1m
    elif interval == "5m":
        bars = _aggregate_5m(bars_1m, now_ms=now_value + (FIVE_MIN_MS if live_refresh else 0))
    else:
        bars = _aggregate_1d(bars_1m)
    ok = bool(stored or session)
    return {
        "status": "ok",
        "requested_code": requested,
        "code": requested,
        "name": requested,
        "interval": interval,
        "session": current_window.name,
        "history_days": lookback_days,
        "bar_count": len(bars),
        "bars": bars,
        "bootstrap": {
            "session_start": datetime.fromtimestamp(history_window.start_ms / 1000, TW_TZ).isoformat(),
            "session_end": datetime.fromtimestamp(history_window.end_ms / 1000, TW_TZ).isoformat(),
            "history_1m": len(stored),
            "history_5m": len({int(b["ts"]) // FIVE_MIN_MS for b in stored}),
            "live_count": len(session),
            "history_ok": ok,
            "error": store_error or (None if ok else session_error),
            "source": SOURCE,
            **({"live_refresh": {
                "session_1m": len(session),
                "ok": session_error is None,
                "error": session_error,
                "refresh_seconds": SESSION_REFRESH_SECONDS,
            }} if live_refresh else {}),
        },
    }
