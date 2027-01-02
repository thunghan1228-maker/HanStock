"""盤後籌碼（第一步）：每天收盤後的「主力大單」與「三大法人買賣超」，給前端「盤後籌碼排行」用。

使用者 2026-09-25：盤後籌碼排行先做；只用免費資料。
- 主力大單：我們自己用永豐逐筆算的大單淨額（main_force_bars 依交易日加總），每天都有。
- 三大法人（外資、投信、自營商）：
  - 上市：證交所「三大法人買賣超日報」（T86），收盤後當天公布，正式站主機直接抓得到，也能指定日期回補。
  - 上櫃：櫃買中心開放資料只有「最新一天」，而且擋我們的主機；改由 tw-groups 的排程工作流程（GitHub 的
    runner）每天 16:40 抓下來推到 tw-groups 的 data 分支，後端再從 GitHub 拉回來（HANSTOCK_TPEX_MIRROR_BASE），
    順便留每一天的檔案讓後端補缺的日子。後端仍會先試直接抓，哪天不擋了就不用繞。
- 自營商避險買賣超（2026-12-27，選股頁條件「權證」：有人買權證，發行商就要買現股避險）：跟三大法人同一張表，另外存一張
  dealer_hedge_daily，跟著上面那份一起存、不多抓一次。以前的日子（最近 12 個交易日）收盤後慢慢補。
  上櫃的開放資料、鏡像 3insti-*.json 沒有分自行買賣和避險，只有網站報表（dailyTrade）有；主機被擋的時候要靠鏡像
  dailytrade-<日期>.json（網站報表的原始 JSON，日期清單 dailytrade-index.json）。
單位：資料庫存「股」（官方原始單位），端點回「張」（÷1000）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import day_base
import main_force_store
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from stock_groups import TICK_ADD_CODES, industry_group_codes
from trading_days import is_trading_day, previous_trading_day

logger = logging.getLogger("hanstock.chips_daily")
TW_TZ = timezone(timedelta(hours=8))

TWSE_T86_URL = "https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json"
TPEX_OPENAPI_URL = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"
# 2026-12-11 例行檢查：櫃買「三大法人日交易資訊」指定日期版（網站報表）。開放資料／鏡像 16:40 那份的投信數字之後會被櫃買修正
# （8069 元太投信 901→911 張、7717 0→213、3491 +14→-48），這份是修正後的；正式站主機可能被擋，抓不到就退回開放資料／鏡像。
TPEX_DAILY_TRADE_URL = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={slash}&response=json"
DAILY_TRADE_BACKOFF_SECONDS = 6 * 60 * 60   # 直接抓失敗（被擋）後 6 小時內不再試
OTC_RECHECK_KEY = "otc_recheck_2026_12_11"   # 最近幾天的上櫃法人跟最新版核對一次（只跑一次）
TPEX_MIRROR_BASE = os.getenv("HANSTOCK_TPEX_MIRROR_BASE", "https://raw.githubusercontent.com/thunghan1228-maker/tw-groups/data/tpex")
PUBLISH_MINUTE = 15 * 60          # 證交所三大法人約 15:00 後公布；那之前不去抓當天的
BACKFILL_DAYS = int(os.getenv("HANSTOCK_CHIPS_BACKFILL_DAYS", "12"))   # 回補最近幾個交易日
POLL_SECONDS = 15 * 60
STREAK_DAYS = 30
HEDGE_FIELD, SELF_FIELD = "自營商買賣超股數(避險)", "自營商買賣超股數(自行買賣)"
HEDGE_KEEP_DAYS = 120                  # 日曆天
HEDGE_PER_RUN = 3                      # 補以前的避險：一輪（15 分鐘）一個市場最多抓幾天
HEDGE_PAUSE = 6.0
HEDGE_MAX_TRIES = 4                    # 同一天的表，同一市場一天最多試幾次（隔天重算：一晚剛好連不上，不要就一直缺那天）
HEDGE_QUIET = (8 * 60, 14 * 60)        # 交易日這段時間不補
HEDGE_INDEX, HEDGE_DAY = "dailytrade-index.json", "dailytrade-{day}.json"

_started = False
_lock = threading.Lock()
_state: dict[str, Any] = {"lastRunAt": None, "lastResult": None, "lastError": None}
_daily_trade_blocked_until = 0.0
_hedge_state: dict[str, Any] = {"lastRunAt": None, "lastResult": None}
_hedge_tries: dict[tuple[str, str], int] = {}
_hedge_tries_on = ""                   # 上面那些次數是哪一天試的
_hedge_index_blocked_until = 0.0


def _enabled() -> bool:
    return os.getenv("HANSTOCK_CHIPS_COLLECTOR_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


# ------------------------------------------------------------------ 資料表

def _schema(connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS institutional_daily (
            trade_date TEXT NOT NULL,
            stock_code TEXT NOT NULL,
            market TEXT NOT NULL,
            stock_name TEXT,
            foreign_net INTEGER NOT NULL,
            trust_net INTEGER NOT NULL,
            dealer_net INTEGER NOT NULL,
            total_net INTEGER NOT NULL,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (trade_date, stock_code)
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_institutional_daily_date ON institutional_daily (trade_date)")
    # 開 K 線圖按代號查（stock_models.daily_extras）：主鍵以日期開頭用不上，沒有這個會整張掃
    connection.execute("CREATE INDEX IF NOT EXISTS idx_institutional_daily_code ON institutional_daily (stock_code, trade_date, foreign_net, trust_net, dealer_net)")
    connection.execute("CREATE TABLE IF NOT EXISTS chips_daily_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS dealer_hedge_daily (
            trade_date TEXT NOT NULL,
            stock_code TEXT NOT NULL,
            market TEXT NOT NULL,
            hedge_net INTEGER NOT NULL,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (trade_date, stock_code)
        )"""
    )


_INSERT_INSTITUTIONAL = ("INSERT OR REPLACE INTO institutional_daily (trade_date, stock_code, market, stock_name, foreign_net, trust_net, dealer_net, "
                         "total_net, source, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")


def _institutional_params(trade_date: str, market: str, rows: list[dict[str, Any]], source: str) -> list[tuple]:
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    return [(trade_date, r["code"], market, r.get("name"), int(r["foreign"]), int(r["trust"]), int(r["dealer"]), int(r["total"]), source, now) for r in rows]


def save_institutional(trade_date: str, market: str, rows: list[dict[str, Any]], source: str) -> int:
    """存一天一個市場的法人買賣超（股）。同一天同一檔重抓就覆蓋。"""
    if not rows:
        return 0
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        connection.executemany(_INSERT_INSTITUTIONAL, _institutional_params(trade_date, market, rows, source))
    return len(rows)


def stored_dates(limit: int = STREAK_DAYS, market: str | None = None) -> list[str]:
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        if market:
            rows = connection.execute("SELECT DISTINCT trade_date FROM institutional_daily WHERE market = ? ORDER BY trade_date DESC LIMIT ?", (market, limit)).fetchall()
        else:
            rows = connection.execute("SELECT DISTINCT trade_date FROM institutional_daily ORDER BY trade_date DESC LIMIT ?", (limit,)).fetchall()
    return [str(row["trade_date"]) for row in rows]


def has_market(trade_date: str, market: str) -> bool:
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT 1 FROM institutional_daily WHERE trade_date = ? AND market = ? LIMIT 1", (trade_date, market)).fetchone()
    return row is not None


def _stored_market_rows(trade_date: str, market: str) -> dict[str, tuple[int, int, int, int]]:
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute(
            "SELECT stock_code, foreign_net, trust_net, dealer_net, total_net FROM institutional_daily WHERE trade_date = ? AND market = ?",
            (trade_date, market),
        ).fetchall()
    return {str(r["stock_code"]).upper(): (int(r["foreign_net"]), int(r["trust_net"]), int(r["dealer_net"]), int(r["total_net"])) for r in rows}


def _stored_sources(trade_date: str, market: str) -> set[str]:
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT DISTINCT source FROM institutional_daily WHERE trade_date = ? AND market = ?", (trade_date, market)).fetchall()
    return {str(r["source"]) for r in rows}


# 櫃買 dailyTrade 直接抓的（指定日期、修正後的正式版）：開放資料／鏡像（可能還是沒修正的舊版）不能蓋掉它
PROTECTED_SOURCES = frozenset({"tpex-daily"})


def save_if_changed(trade_date: str, market: str, rows: list[dict[str, Any]], source: str,
                    *, protect_sources: frozenset[str] = PROTECTED_SOURCES) -> int:
    """2026-12-11 例行檢查：這天還沒存就存；存過了但跟新抓的不一樣（櫃買事後修正投信）就整天換成新的。
    回換掉（或新增）的檔數，0＝一樣不用動。新的一份比存的少一半以上（不完整）不換。
    存的是 dailyTrade 正式版、新的一份是開放資料／鏡像：不換（2026-12-11 例行檢查（複查）：備援的舊版會把修正後的蓋回去）。
    刪舊的、寫新的在同一個交易裡，中途失敗不會留下空的一天。"""
    if not rows:
        return 0
    stored = _stored_market_rows(trade_date, market)
    if not stored:
        return save_institutional(trade_date, market, rows, source)
    if source not in protect_sources and _stored_sources(trade_date, market) & protect_sources:
        return 0
    if len(rows) < len(stored) * 0.5:
        return 0
    changed = sum(1 for r in rows if stored.get(str(r["code"]).upper()) != (int(r["foreign"]), int(r["trust"]), int(r["dealer"]), int(r["total"])))
    if not changed:
        return 0
    with get_connection() as connection:
        _schema(connection)
        connection.execute("DELETE FROM institutional_daily WHERE trade_date = ? AND market = ?", (trade_date, market))
        connection.executemany(_INSERT_INSTITUTIONAL, _institutional_params(trade_date, market, rows, source))
    return changed


def save_hedge(trade_date: str, market: str, rows: list[dict[str, Any]], source: str) -> int:
    """存一天一個市場的自營商避險買賣超（股）。這份資料沒有分避險（開放資料、鏡像）、或跟存的一樣就不動；回存了幾檔。
    自行買賣＋避險跟自營商合計對不上的超過 5%＝欄位可能換了，丟錯不存。"""
    fresh = {str(r["code"]).upper(): int(r["hedge"]) for r in rows if r.get("hedge") is not None}
    if not fresh:
        return 0
    wrong = sum(1 for r in rows if r.get("hedge") is not None and r.get("self") is not None and int(r["self"]) + int(r["hedge"]) != int(r["dealer"]))
    if wrong > len(fresh) * 0.05:
        raise RuntimeError(f"{market} {trade_date} 自行買賣＋避險跟自營商合計對不起來：{len(fresh)} 檔有 {wrong} 檔")
    initialize_database()
    now = datetime.now(TW_TZ)
    oldest = min((now - timedelta(days=HEDGE_KEEP_DAYS)).date().isoformat(), trade_date)
    with get_connection() as connection:
        _schema(connection)
        old = {str(r[0]): int(r[1]) for r in connection.execute(
            "SELECT stock_code, hedge_net FROM dealer_hedge_daily WHERE trade_date = ? AND market = ?", (trade_date, market)).fetchall()}
        if old == fresh or len(fresh) < len(old) * 0.5:
            return 0
        connection.execute("DELETE FROM dealer_hedge_daily WHERE (trade_date = ? AND market = ?) OR trade_date < ?", (trade_date, market, oldest))
        connection.executemany("INSERT OR REPLACE INTO dealer_hedge_daily (trade_date, stock_code, market, hedge_net, source, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                               [(trade_date, code, market, net, source, now.isoformat(timespec="seconds")) for code, net in fresh.items()])
    return len(fresh)


def hedge_days(limit: int = 12) -> dict[str, dict[str, int]]:
    """{日期: {市場: 檔數}}，新到舊。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT trade_date, market, COUNT(*) FROM dealer_hedge_daily GROUP BY trade_date, market ORDER BY trade_date DESC LIMIT ?",
                                  (limit * 2,)).fetchall()
    out: dict[str, dict[str, int]] = {}
    for day, market, count in rows:
        out.setdefault(str(day), {})[str(market)] = int(count)
    return out


def _keep_hedge(result: dict[str, Any], trade_date: str, market: str, rows: list[dict[str, Any]], source: str) -> None:
    """跟著三大法人那份順便存避險；存不了只記下來，不影響三大法人。"""
    try:
        saved = save_hedge(trade_date, market, rows, source)
        if saved:
            result.setdefault("hedge", []).append({"date": trade_date, "market": market, "rows": saved, "source": source})
    except Exception as error:  # noqa: BLE001
        result.setdefault("hedgeErrors", []).append(f"{market} {trade_date}: {type(error).__name__}: {error}"[:200])


def _meta_get(key: str) -> str | None:
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT value FROM chips_daily_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _meta_set(key: str, value: str) -> None:
    with get_connection() as connection:
        _schema(connection)
        connection.execute("INSERT OR REPLACE INTO chips_daily_meta (key, value) VALUES (?, ?)", (key, value))


# ------------------------------------------------------------------ 證交所 T86（上市）

def _num(value: Any) -> int:
    text = str(value if value is not None else "0").strip().replace(",", "")
    if text in {"", "-", "--"}:
        return 0
    try:
        return int(float(text))
    except ValueError:
        return 0


def parse_twse_t86(payload: Any) -> tuple[str | None, list[dict[str, Any]]]:
    """證交所三大法人買賣超日報：回 (交易日, rows)；休市或還沒公布 stat 不是 OK → (None, [])。
    外資＝外陸資（不含外資自營商）＋外資自營商；自營商＝自行買賣＋避險（官方「自營商買賣超股數」）。"""
    if not isinstance(payload, dict) or str(payload.get("stat") or "").upper() != "OK":
        return None, []
    fields = [str(f) for f in (payload.get("fields") or [])]
    idx = {name: i for i, name in enumerate(fields)}

    def col(row, name):
        i = idx.get(name)
        return _num(row[i]) if i is not None and i < len(row) else 0

    need = ("證券代號", "外陸資買賣超股數(不含外資自營商)", "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數")
    if any(name not in idx for name in need):
        raise RuntimeError(f"T86 欄位不符: {fields}")
    raw_date = str(payload.get("date") or "")
    trade_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 else None
    rows = []
    for row in payload.get("data") or []:
        if not isinstance(row, list) or len(row) < 2:
            continue
        code = str(row[0]).strip().upper()
        if not code:
            continue
        rows.append({
            "code": code, "name": str(row[1]).strip(),
            "foreign": col(row, "外陸資買賣超股數(不含外資自營商)") + col(row, "外資自營商買賣超股數"),
            "trust": col(row, "投信買賣超股數"),
            "dealer": col(row, "自營商買賣超股數"),
            "total": col(row, "三大法人買賣超股數"),
            "self": col(row, SELF_FIELD) if SELF_FIELD in idx else None,
            "hedge": col(row, HEDGE_FIELD) if HEDGE_FIELD in idx and SELF_FIELD in idx else None,      # 沒有這兩欄＝不知道，不是 0
        })
    return trade_date, rows


def _default_fetcher(url: str, timeout: int = 30) -> Any:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json, text/plain, */*", "Accept-Language": "zh-TW,zh;q=0.9",
        "User-Agent": "Mozilla/5.0 (compatible; HanStock/1.0)",
        "Referer": "https://www.tpex.org.tw/" if "tpex" in url else "https://www.twse.com.tw/",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def fetch_twse_t86(trade_date: str, fetcher: Callable[[str], Any] | None = None) -> list[dict[str, Any]]:
    call = fetcher or _default_fetcher
    payload = call(TWSE_T86_URL.format(ymd=trade_date.replace("-", "")))
    parsed_date, rows = parse_twse_t86(payload)
    if parsed_date and parsed_date != trade_date:
        raise RuntimeError(f"T86 回的日期 {parsed_date} 不是 {trade_date}")
    return rows


# ------------------------------------------------------------------ 櫃買中心（上櫃）

def _roc_to_iso(value: Any) -> str | None:
    text = str(value or "").strip()
    if len(text) == 7 and text.isdigit():
        return f"{int(text[:3]) + 1911:04d}-{text[3:5]}-{text[5:7]}"
    if len(text) == 10 and text[4] == "-":
        return text
    return None


def parse_tpex_3insti(payload: Any) -> tuple[str | None, list[dict[str, Any]]]:
    """櫃買中心開放資料（tpex_3insti_daily_trading）：欄位名有奇怪的空白，比對時把空白拿掉。
    外資＝含外資自營商的合計欄；沒有就用「不含」＋外資自營商。回 (交易日, rows)，單位股。"""
    items = payload.get("rows") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return None, []
    rows = []
    dates: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        flat = {str(k).replace(" ", ""): v for k, v in item.items()}
        code = str(flat.get("SecuritiesCompanyCode") or "").strip().upper()
        day = _roc_to_iso(flat.get("Date"))
        if not code or not day:
            continue
        foreign_all = flat.get("ForeignInvestorsIncludeMainlandAreaInvestors-Difference")
        if foreign_all is None:
            foreign = _num(flat.get("ForeignInvestorsincludeMainlandAreaInvestors(ForeignDealersexcluded)-Difference")) + _num(flat.get("ForeignDealers-Difference"))
        else:
            foreign = _num(foreign_all)
        trust = _num(flat.get("SecuritiesInvestmentTrustCompanies-Difference"))
        dealer = _num(flat.get("Dealers-Difference"))
        total_raw = flat.get("TotalDifference")
        total = _num(total_raw) if total_raw is not None else foreign + trust + dealer
        rows.append({"code": code, "name": str(flat.get("CompanyName") or "").strip(), "date": day,
                     "foreign": foreign, "trust": trust, "dealer": dealer, "total": total})
        dates[day] = dates.get(day, 0) + 1
    if not rows:
        return None, []
    latest = max(dates)
    return latest, [r for r in rows if r["date"] == latest]


DAILY_TRADE_TOTAL_FIELD = "三大法人買賣超股數合計"


def parse_tpex_daily_trade(payload: Any) -> tuple[str | None, list[dict[str, Any]]]:
    """櫃買「三大法人日交易資訊」（insti/dailyTrade，sect=EW）：欄位名重複，只能照位置讀。
    0 代號、1 名稱、2～4 外資（不含外資自營商）、5～7 外資自營商、8～10 外資合計、11～13 投信、14～16 自營商自行買賣、
    17～19 自營商避險、20～22 自營商合計、23 三大法人合計；每組是 買進、賣出、買賣超（股）。回 (交易日, rows)，休市回 (日期, [])。"""
    if not isinstance(payload, dict) or str(payload.get("stat") or "").lower() != "ok":
        return None, []
    tables = payload.get("tables") or []
    table = tables[0] if tables and isinstance(tables[0], dict) else {}
    raw_date = str(payload.get("date") or "")
    trade_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 and raw_date.isdigit() else None
    data = table.get("data") or []
    if not data:
        return trade_date, []
    fields = [str(f).strip() for f in (table.get("fields") or [])]
    if len(fields) != 24 or fields[0] != "代號" or fields[23] != DAILY_TRADE_TOTAL_FIELD:
        raise RuntimeError(f"櫃買 dailyTrade 欄位不符: {fields}")
    rows = []
    for row in data:
        if not isinstance(row, list) or len(row) < 24:
            continue
        code = str(row[0]).strip().upper()
        if not code:
            continue
        rows.append({"code": code, "name": str(row[1]).strip(), "date": trade_date,
                     "foreign": _num(row[10]), "trust": _num(row[13]), "dealer": _num(row[22]), "total": _num(row[23]),
                     "self": _num(row[16]), "hedge": _num(row[19])})
    return trade_date, rows


def fetch_tpex_daily_trade(trade_date: str, fetcher: Callable[[str], Any] | None = None) -> list[dict[str, Any]] | None:
    """直接抓櫃買 dailyTrade 指定日期；被擋（或 6 小時內被擋過）回 None，休市／還沒公布回 []。"""
    global _daily_trade_blocked_until
    if time.time() < _daily_trade_blocked_until:
        return None
    call = fetcher or _default_fetcher
    try:
        day, rows = parse_tpex_daily_trade(call(TPEX_DAILY_TRADE_URL.format(slash=trade_date.replace("-", "/"))))
    except Exception as error:  # noqa: BLE001
        _daily_trade_blocked_until = time.time() + DAILY_TRADE_BACKOFF_SECONDS
        logger.info("櫃買 dailyTrade 直接抓不到（%s），6 小時內改用開放資料／鏡像", f"{type(error).__name__}: {error}"[:120])
        return None
    if day and day != trade_date:
        return []
    return rows


def _mirror_url(name: str, *, volatile: bool) -> str:
    """鏡像檔案網址。index.json 跟 3insti-latest.json 會一直變，GitHub 的內容快取約 5 分鐘，排程主機推完馬上戳
    後端時會拿到舊的，所以加時間參數避開快取；每天一份的檔案寫了就不會改，照常快取。"""
    url = f"{TPEX_MIRROR_BASE}/{name}"
    return f"{url}?v={int(time.time())}" if volatile else url


def fetch_tpex_latest(fetcher: Callable[[str], Any] | None = None) -> tuple[str | None, list[dict[str, Any]], str]:
    """先直接抓櫃買中心，抓不到（正式站主機被擋）就用 tw-groups data 分支的鏡像。回 (日期, rows, 來源)。"""
    call = fetcher or _default_fetcher
    try:
        day, rows = parse_tpex_3insti(call(TPEX_OPENAPI_URL))
        if day and len(rows) >= 600:
            return day, rows, "tpex"
    except Exception as error:  # noqa: BLE001
        logger.info("櫃買中心直接抓不到（%s），改用鏡像", f"{type(error).__name__}: {error}"[:120])
    day, rows = parse_tpex_3insti(call(_mirror_url("3insti-latest.json", volatile=True)))
    return day, rows, "mirror"


def fetch_tpex_mirror_index(fetcher: Callable[[str], Any] | None = None) -> list[str]:
    """鏡像裡有哪些日子（tpex/index.json）；抓不到就當空的，缺的日子這一輪就不問。"""
    call = fetcher or _default_fetcher
    try:
        payload = call(_mirror_url("index.json", volatile=True))
    except Exception:  # noqa: BLE001
        return []
    return [str(d) for d in payload if isinstance(d, str)] if isinstance(payload, list) else []


def fetch_tpex_mirror_date(trade_date: str, fetcher: Callable[[str], Any] | None = None) -> list[dict[str, Any]]:
    """鏡像裡某一天的檔案（沒有那天就回空）。"""
    call = fetcher or _default_fetcher
    try:
        day, rows = parse_tpex_3insti(call(_mirror_url(f"3insti-{trade_date}.json", volatile=False)))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return []
        raise
    return rows if day == trade_date else []


# ------------------------------------------------------------------ 主力大單（自己的資料）與收盤價

def main_force_daily(trade_date: str, codes: list[str]) -> dict[str, dict[str, Any]]:
    """{代號: {net(張), buyAmount, sellAmount, totalAmount, netAmount, pct}}：main_force_bars 5 分K依交易日加總。"""
    if not codes:
        return {}
    initialize_database()
    out: dict[str, dict[str, Any]] = {}
    with get_connection() as connection:
        exists = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'main_force_bars'").fetchone()
        if not exists:
            return {}
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            rows = fetch_rows(
                connection,
                f"""SELECT stock_code, SUM(main_net_volume) AS net, SUM(main_buy_amount) AS buy_amount, SUM(main_sell_amount) AS sell_amount,
                           MAX(total_amount) AS total_amount
                    FROM main_force_bars WHERE trade_date = ? AND interval = '5m' AND stock_code IN ({','.join('?' for _ in batch)})
                    GROUP BY stock_code""",
                (trade_date, *batch),
            )
            for row in rows:
                buy = float(row["buy_amount"] or 0)
                sell = float(row["sell_amount"] or 0)
                total = float(row["total_amount"] or 0)
                out[str(row["stock_code"]).upper()] = {
                    "net": int(row["net"] or 0), "buyAmount": round(buy), "sellAmount": round(sell), "netAmount": round(buy - sell),
                    "totalAmount": round(total), "pct": round((buy - sell) / total * 100, 1) if total > 0 else None,
                }
    return out


# 主力連買天數只要每天的淨張數：過去的日子不會變，照 main_force_store 的版本記著，有寫進新資料的那天才重算。
# 版本是這個行程自己記的；萬一有別的程式直接改資料庫，最晚 MF_CACHE_SECONDS 後也會重算。
MF_CACHE_SECONDS = 6 * 3600
_mf_lock = threading.Lock()
_mf_net_cache: dict[str, dict[str, Any]] = {}      # 日期 → {ver, at, codes, net}
_mf_dates_cache: dict[int, dict[str, Any]] = {}    # 幾天 → {ver, at, dates}


def _fresh(entry: dict[str, Any] | None, version: tuple[Any, ...]) -> bool:
    return bool(entry) and entry["ver"] == version and time.time() - entry["at"] < MF_CACHE_SECONDS


def main_force_net_by_date(dates: list[str], codes: list[str]) -> dict[str, dict[str, int]]:
    """{日期: {代號: 主力淨張數}}（連買天數用）。同時好幾個人問只算一次：後面的等前面的算完直接拿。"""
    if not codes:
        return {d: {} for d in dates}
    wanted = frozenset(codes)
    out: dict[str, dict[str, int]] = {}
    with _mf_lock:
        for day in dates:
            version, entry = main_force_store.day_version(day), _mf_net_cache.get(day)
            if not _fresh(entry, version) or entry["codes"] != wanted:
                net = {code: row["net"] for code, row in main_force_daily(day, codes).items()}
                entry = _mf_net_cache[day] = {"ver": version, "at": time.time(), "codes": wanted, "net": net}
            out[day] = entry["net"]
        for day in sorted(_mf_net_cache)[:-2 * STREAK_DAYS]:   # 舊的日子不用一直留著
            del _mf_net_cache[day]
    return out


def main_force_dates(limit: int = STREAK_DAYS) -> list[str]:
    """最近幾個有主力 5 分K 的交易日（新的在前）。要掃整張表，所以照版本記著。"""
    version, entry = main_force_store.dates_version(), _mf_dates_cache.get(limit)
    if not _fresh(entry, version):
        entry = _mf_dates_cache[limit] = {"ver": version, "at": time.time(), "dates": _main_force_dates(limit)}
    return list(entry["dates"])


def _main_force_dates(limit: int) -> list[str]:
    initialize_database()
    with get_connection() as connection:
        exists = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'main_force_bars'").fetchone()
        if not exists:
            return []
        rows = connection.execute("SELECT DISTINCT trade_date FROM main_force_bars WHERE interval = '5m' ORDER BY trade_date DESC LIMIT ?", (limit,)).fetchall()
    return [str(row["trade_date"]) for row in rows]


def daily_quotes(trade_date: str, codes: list[str]) -> dict[str, dict[str, Any]]:
    """{代號: {close, prevClose, changePct, volume(張)}}：那天的日K與前一根；除權息、減資那天的 prevClose 是交易所的基準價（day_base）。"""
    if not codes:
        return {}
    initialize_database()
    since = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=14)).strftime("%Y-%m-%d")
    bars: dict[str, list[tuple[str, float, int]]] = {}
    with get_connection() as connection:
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            rows = fetch_rows(
                connection,
                f"""SELECT stock_code, substr(bar_time, 1, 10) AS d, close, volume FROM bars_1d
                    WHERE stock_code IN ({','.join('?' for _ in batch)}) AND bar_time < ? || 'z' AND bar_time >= ?
                    ORDER BY stock_code, d""",
                (*batch, trade_date, since),
                by="stock_code",
            )
            for row in rows:
                bars.setdefault(str(row["stock_code"]).upper(), []).append((str(row["d"]), float(row["close"]), int(row["volume"] or 0)))
    out: dict[str, dict[str, Any]] = {}
    bases = day_base.load(since, trade_date)
    for code, series in bars.items():
        if not series or series[-1][0] != trade_date:
            continue
        close, volume = series[-1][1], series[-1][2]
        prev = day_base.base_price(bases.get(code), series[-2][0], series[-2][1], trade_date) if len(series) >= 2 else None
        out[code] = {"close": close, "prevClose": prev, "volume": volume,
                     "changePct": round((close / prev - 1) * 100, 2) if prev else None}
    return out


# ------------------------------------------------------------------ 組合給前端

MEASURES = ("foreign", "trust", "dealer", "total")


def _institutional_by_date(dates: list[str], codes: list[str]) -> dict[str, dict[str, dict[str, Any]]]:
    """{date: {code: {foreign, trust, dealer, total(股), market, name}}}"""
    if not dates or not codes:
        return {}
    initialize_database()
    out: dict[str, dict[str, dict[str, Any]]] = {d: {} for d in dates}
    with get_connection() as connection:
        _schema(connection)
        for start in range(0, len(codes), 300):
            batch = codes[start:start + 300]
            rows = fetch_rows(
                connection,
                f"""SELECT trade_date, stock_code, market, stock_name, foreign_net, trust_net, dealer_net, total_net FROM institutional_daily
                    WHERE trade_date IN ({','.join('?' for _ in dates)}) AND stock_code IN ({','.join('?' for _ in batch)})""",
                (*dates, *batch),
                by="trade_date",
            )
            for row in rows:
                out[str(row["trade_date"])][str(row["stock_code"]).upper()] = {
                    "foreign": int(row["foreign_net"]), "trust": int(row["trust_net"]), "dealer": int(row["dealer_net"]), "total": int(row["total_net"]),
                    "market": str(row["market"]), "name": row["stock_name"],
                }
    return out


def _streak(values: list[int | None]) -> int:
    """values 新的在前：連續同方向的天數，買超為正、賣超為負；第一天是 0 或沒資料就是 0。"""
    if not values or not values[0]:
        return 0
    sign = 1 if values[0] > 0 else -1
    n = 0
    for v in values:
        if v is None or v == 0 or (v > 0) != (sign > 0):
            break
        n += 1
    return n * sign


def _retail(foreign: int | None, trust: int | None) -> int | None:
    """散戶買賣超（張）＝－（外資＋投信），近似值；跟 K 線圖「散戶買賣超」副圖（instNet）同一個算法，先加起來再四捨五入成張。"""
    return None if foreign is None or trust is None else -round((foreign + trust) / 1000)


def _ma_scores(trade_date: str) -> dict[str, dict[str, Any]]:
    """那天收盤的均線分數（2026-10-13 使用者：放空籌碼的均線分數欄都是「—」）：黑龍表 heilong_daily 的 score2
    （內定算法：站上 6 條均線＋創 6 個天期新高＋多頭排列 3 分，滿分 15，全站同一套），ma_bits 第 3 位＝收盤站上月線。
    黑龍表收盤後跟籌碼日報一起整理；讀不到（表還沒建、那天還沒整理）就回空的，前端照舊顯示「—」。"""
    try:
        with get_connection() as connection:
            rows = fetch_rows(connection, "SELECT stock_code, score2, ma_bits FROM heilong_daily WHERE trade_date = ?", (trade_date,))
    except Exception:  # noqa: BLE001
        return {}
    return {str(r["stock_code"]).strip().upper(): {"score": r["score2"], "aboveMa20": None if r["ma_bits"] is None else bool(int(r["ma_bits"]) & 4)}
            for r in rows if r["score2"] is not None}


def chips_daily(trade_date: str | None = None) -> dict[str, Any]:
    """一天的盤後籌碼：只回 67 個族群的股票。date 沒給就用最新有法人資料的那天（都沒有就用最新有主力資料的那天）。"""
    from brew_launch_history import group_and_name

    inst_dates = stored_dates(STREAK_DAYS)
    mf_dates = main_force_dates(STREAK_DAYS)
    all_dates = sorted(set(inst_dates) | set(mf_dates), reverse=True)
    if not trade_date:
        trade_date = inst_dates[0] if inst_dates else (mf_dates[0] if mf_dates else None)
    if not trade_date:
        return {"status": "empty", "date": None, "dates": [], "stocks": {}, "sources": {}}
    codes = sorted(industry_group_codes() | TICK_ADD_CODES)   # 2026-12-05：族群股（法人資料照舊都要）＋XQ 細產業新增逐筆的（主力大單要）
    # 連續天數：從這一天往前看最近 STREAK_DAYS 個有資料的交易日
    inst_window = [d for d in inst_dates if d <= trade_date][:STREAK_DAYS]
    mf_window = [d for d in mf_dates if d <= trade_date][:STREAK_DAYS]
    inst = _institutional_by_date(inst_window, codes)
    mf_net = main_force_net_by_date(mf_window, codes)
    quotes = daily_quotes(trade_date, codes)
    scores = _ma_scores(trade_date)
    today_inst = inst.get(trade_date, {})
    today_mf = main_force_daily(trade_date, codes) if trade_date in mf_net else {}
    stocks: dict[str, Any] = {}
    for code in codes:
        row_inst = today_inst.get(code)
        row_mf = today_mf.get(code)
        if not row_inst and not row_mf:
            continue
        group, name = group_and_name(code)
        streak = {m: _streak([(inst.get(d, {}).get(code) or {}).get(m) for d in inst_window]) for m in MEASURES}
        streak["mf"] = _streak([mf_net[d].get(code) for d in mf_window])
        retail = [_retail(x.get("foreign"), x.get("trust")) for x in ((inst.get(d, {}).get(code) or {}) for d in inst_window)]
        streak["retail"] = _streak(retail)
        entry: dict[str, Any] = {
            "name": (row_inst or {}).get("name") or name, "group": group,
            "market": (row_inst or {}).get("market"),
            "streak": streak,
            **(quotes.get(code) or {"close": None, "prevClose": None, "changePct": None, "volume": None}),
        }
        for m in MEASURES:
            entry[m] = round(row_inst[m] / 1000, 3) if row_inst else None   # 張；2027-01-02 例行檢查：只留一位的話，前端再四捨五入一次會差 1 張（383,460 股 → 383.5 → 384）
        entry["retail"] = _retail(row_inst["foreign"], row_inst["trust"]) if row_inst else None
        entry["mf"] = row_mf
        sc = scores.get(code)
        entry["score"] = sc["score"] if sc else None            # 那天收盤的均線分數（內定 15 分）
        entry["aboveMa20"] = sc["aboveMa20"] if sc else None    # 那天收盤在月線之上
        stocks[code] = entry
    with get_connection() as connection:
        _schema(connection)
        src_rows = connection.execute(
            "SELECT market, source, COUNT(*) AS n, MAX(updated_at) AS at FROM institutional_daily WHERE trade_date = ? GROUP BY market, source", (trade_date,)
        ).fetchall()
    sources = {str(r["market"]): {"source": str(r["source"]), "rows": int(r["n"]), "updatedAt": r["at"]} for r in src_rows}
    return {
        "status": "ok", "date": trade_date, "dates": all_dates, "institutionalDates": inst_dates, "mainForceDates": mf_dates,
        "sources": sources, "mainForceRows": len(today_mf), "stockCount": len(stocks), "stocks": stocks,
        "generatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
    }


# ------------------------------------------------------------------ 外資／投信買賣超排行（研究室，2026-11-05 使用者）
# 使用者：研究室右邊加「外資買賣超」「投信買賣超」兩個分頁；可以選日期往回查、上市／上櫃分開看、
# 還有「外資跟投信同買、同賣」的篩選。範圍是全市場的一般股票（4 碼數字；ETF、特別股、權證不算），不只 67 個族群。
RANK_DATES = 90                        # 日期選單回看幾個有資料的交易日
RANK_STREAK_WINDOW = STREAK_DAYS       # 連買／連賣天數、近 5 日累計用這個窗口
RANK_CACHE_SECONDS = 120               # 最新那天（收盤價、上櫃資料晚上還會補）
RANK_CACHE_SECONDS_PAST = 30 * 60      # 往日的不會再變
RANK_CACHE_ENTRIES = 4                 # 選股頁一打開就同時問當天和前一天：只記一份的話兩份一直互相蓋掉
_COMMON_STOCK = re.compile(r"^[1-9]\d{3}$")
_rank_cache: dict[str, Any] = {}


def _lots(shares: int | float | None) -> int:
    """股 → 張（四捨五入到整張）。"""
    return int(round((shares or 0) / 1000))


def inst_rank(trade_date: str | None = None) -> dict[str, Any]:
    """一天全市場（上市＋上櫃）一般股票的外資、投信買賣超（張），附收盤、漲跌幅、成交量、族群、連買／連賣天數、近 5 日累計。
    rows 只放外資或投信有買賣的股票；排序、篩選（上市／上櫃、同買同賣）交給前端。
    dates＝日期選單（新的在前），每個日期帶有哪幾個市場已經有資料（上櫃常比上市晚一些才進來）。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        cover = connection.execute(
            "SELECT trade_date, market FROM institutional_daily GROUP BY trade_date, market ORDER BY trade_date DESC"
        ).fetchall()
    markets_by_date: dict[str, list[str]] = {}
    for row in cover:
        markets_by_date.setdefault(str(row["trade_date"]), []).append(str(row["market"]))
    all_dates = list(markets_by_date)[:RANK_DATES]
    if not all_dates:
        return {"status": "empty", "date": None, "dates": [], "rows": []}
    if not trade_date:
        trade_date = all_dates[0]
    if trade_date not in markets_by_date:
        return {"status": "empty", "date": trade_date, "dates": [{"date": d, "markets": sorted(markets_by_date[d])} for d in all_dates], "rows": []}
    window = [d for d in all_dates if d <= trade_date][:RANK_STREAK_WINDOW]
    cache_key = f"{trade_date}|{window[0]}|{len(window)}|{sorted(markets_by_date[trade_date])}"
    hit = _rank_cache.get(cache_key)
    if hit and time.time() - hit["at"] < (RANK_CACHE_SECONDS if trade_date == all_dates[0] else RANK_CACHE_SECONDS_PAST):
        return {**hit["data"], "dates": [{"date": d, "markets": sorted(markets_by_date[d])} for d in all_dates]}
    series: dict[str, dict[str, list[int | None]]] = {}
    names: dict[str, tuple[str, str]] = {}
    with get_connection() as connection:
        rows = fetch_rows(
            connection,
            f"""SELECT trade_date, stock_code, market, stock_name, foreign_net, trust_net FROM institutional_daily
                WHERE trade_date IN ({','.join('?' for _ in window)})""",
            tuple(window),
            by="trade_date",
        )
    index = {d: i for i, d in enumerate(window)}
    for row in rows:
        code = str(row["stock_code"]).strip().upper()
        if not _COMMON_STOCK.match(code):
            continue
        entry = series.setdefault(code, {"foreign": [None] * len(window), "trust": [None] * len(window)})
        entry["foreign"][index[str(row["trade_date"])]] = int(row["foreign_net"])
        entry["trust"][index[str(row["trade_date"])]] = int(row["trust_net"])
        if str(row["trade_date"]) == trade_date:
            names[code] = (str(row["market"]), str(row["stock_name"] or ""))
    codes = sorted(code for code in names if series[code]["foreign"][0] or series[code]["trust"][0])
    quotes = daily_quotes(trade_date, codes)
    grouped = industry_group_codes()
    from brew_launch_history import group_and_name
    out_rows: list[dict[str, Any]] = []
    for code in codes:
        foreign, trust = series[code]["foreign"], series[code]["trust"]    # window[0] 就是 trade_date（新的在前）
        market, name = names[code]
        f, t = _lots(foreign[0]), _lots(trust[0])
        if f == 0 and t == 0:
            continue
        quote = quotes.get(code) or {}
        retail = [_retail(a, b) for a, b in zip(foreign, trust)]
        out_rows.append({
            "code": code, "name": name, "mkt": market,
            "f": f, "t": t, "r": retail[0],                                         # r＝散戶（近似）
            "fs": _streak(foreign), "ts": _streak(trust), "rs": _streak(retail),    # 連買（正）／連賣（負）天數
            "f5": _lots(sum(v or 0 for v in foreign[:5])), "t5": _lots(sum(v or 0 for v in trust[:5])),   # 近 5 個交易日累計（張）
            "c": quote.get("close"), "p": quote.get("changePct"), "v": quote.get("volume"),
            "g": group_and_name(code)[0] if code in grouped else "",
        })
    data = {
        "status": "ok", "date": trade_date, "markets": sorted(markets_by_date[trade_date]),
        "counts": {m: sum(1 for r in out_rows if r["mkt"] == m) for m in ("TSE", "OTC")},
        "streakDays": len(window), "rows": out_rows,
        "generatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
    }
    _rank_cache.pop(cache_key, None)
    _rank_cache[cache_key] = {"at": time.time(), "data": data}
    for old in list(_rank_cache)[:-RANK_CACHE_ENTRIES]:
        _rank_cache.pop(old, None)
    return {**data, "dates": [{"date": d, "markets": sorted(markets_by_date[d])} for d in all_dates]}


# ------------------------------------------------------------------ 大戶＋投信同買／同賣（首頁第一欄，2026-11-22 使用者）
# 使用者：「大戶跟投信同時買超的個股前二十大」放首頁第一欄週轉率觀察下面，上面按鈕切換買超／賣超。
# 大戶＝首頁大戶力同一套（老師算法：同秒同方向併單 ≥7 張、開盤第一筆算賣）那天的淨額，main_force_bars 的 big_*，
#   只有收集器追蹤的股票才有；那天有一根 5 分K 沒老師版資料（舊資料、只存半天）就不算。
# 投信＝三大法人買賣超（上市 T86、上櫃鏡像）。同買＝兩邊都 > 0，照合計金額（大戶淨額＋投信買超張數 × 收盤價）由大到小排；同賣反過來。
TRUST_BIG_TOP = 20
TRUST_BIG_LOOKBACK = 5        # 最新的法人日期還沒有大戶資料時，往前找幾個有法人資料的交易日
_trust_big_cache: dict[str, Any] = {}


def big_net_daily(trade_date: str, codes: list[str]) -> dict[str, float]:
    """{代號: 那天老師版大戶淨額（元，正＝買超）}；沒追蹤到、或那天老師版資料不完整的不在裡面。"""
    if not codes:
        return {}
    initialize_database()
    out: dict[str, float] = {}
    with get_connection() as connection:
        if not connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'main_force_bars'").fetchone():
            return {}
        if "big_available" not in {str(r["name"]) for r in connection.execute("PRAGMA table_info(main_force_bars)").fetchall()}:
            return {}
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            rows = connection.execute(
                f"""SELECT stock_code, SUM(big_buy_amount) AS b, SUM(big_sell_amount) AS s, MIN(big_available) AS ok
                    FROM main_force_bars WHERE stock_code IN ({','.join('?' for _ in batch)}) AND interval = '5m' AND trade_date = ?
                    GROUP BY stock_code""",
                (*batch, trade_date),
            ).fetchall()
            for row in rows:
                if int(row["ok"] or 0) == 1:
                    out[str(row["stock_code"]).upper()] = float(row["b"] or 0) - float(row["s"] or 0)
    return out


def _trust_by_code(trade_date: str) -> dict[str, tuple[int, str, str]]:
    """{代號: (投信買賣超股數, 市場, 名稱)}：那天投信有買賣的一般股票（4 碼數字）。"""
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT stock_code, market, stock_name, trust_net FROM institutional_daily WHERE trade_date = ? AND trust_net != 0", (trade_date,)
        ).fetchall()
    out = {}
    for row in rows:
        code = str(row["stock_code"]).strip().upper()
        if _COMMON_STOCK.match(code):
            out[code] = (int(row["trust_net"]), str(row["market"]), str(row["stock_name"] or ""))
    return out


def trust_big_rank(trade_date: str | None = None, top: int = TRUST_BIG_TOP) -> dict[str, Any]:
    """大戶跟投信同買、同賣的前 top 名（buy／sell 一次都給，前端按鈕切換不用再抓）。
    date 沒給就用最新一個有法人資料、而且有大戶資料的交易日（上櫃法人比上市晚進來，markets 說那天有哪幾個市場）。"""
    top = max(1, min(50, int(top)))
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        cover = connection.execute("SELECT trade_date, market FROM institutional_daily GROUP BY trade_date, market ORDER BY trade_date DESC").fetchall()
    markets_by_date: dict[str, list[str]] = {}
    for row in cover:
        markets_by_date.setdefault(str(row["trade_date"]), []).append(str(row["market"]))
    if not markets_by_date:
        return {"status": "empty", "message": "還沒有法人買賣超資料", "date": None, "buy": [], "sell": []}
    dates = list(markets_by_date)
    candidates = ([trade_date] if trade_date in markets_by_date else []) if trade_date else dates[:TRUST_BIG_LOOKBACK]
    if not candidates:
        return {"status": "empty", "message": "這天沒有法人買賣超資料", "date": trade_date, "buy": [], "sell": []}
    key = f"{trade_date}|{top}|{candidates[0]}|{sorted(markets_by_date[candidates[0]])}"
    hit = _trust_big_cache.get("entry")
    if hit and hit["key"] == key and time.time() - hit["at"] < RANK_CACHE_SECONDS:
        return hit["data"]
    day, trust, big = None, {}, {}
    for candidate in candidates:
        trust = _trust_by_code(candidate)
        big = big_net_daily(candidate, sorted(trust))
        if big:
            day = candidate
            break
    if not day:
        data = {"status": "empty", "message": "這幾天沒有大戶資料可以對", "date": candidates[0], "buy": [], "sell": []}
        _trust_big_cache["entry"] = {"key": key, "at": time.time(), "data": data}
        return data
    both = [code for code, (shares, _m, _n) in trust.items() if code in big and _lots(shares) != 0 and big[code] != 0 and (shares > 0) == (big[code] > 0)]
    quotes = daily_quotes(day, both)
    grouped = industry_group_codes()
    from brew_launch_history import group_and_name
    rows = []
    for code in both:
        shares, market, name = trust[code]
        quote = quotes.get(code) or {}
        close = quote.get("close")
        trust_amount = shares * close / 1e8 if close else None          # 億（買賣超股數 × 收盤估的）
        big_amount = big[code] / 1e8
        rows.append({
            "code": code, "name": name, "mkt": market,
            "trust": _lots(shares), "trustAmt": round(trust_amount, 2) if trust_amount is not None else None,
            "big": round(big_amount, 2), "total": round(big_amount + (trust_amount or 0), 2),
            "close": close, "chg": quote.get("changePct"),
            "group": group_and_name(code)[0] if code in grouped else "",
        })
    buy = sorted((r for r in rows if r["trust"] > 0), key=lambda r: (-r["total"], r["code"]))
    sell = sorted((r for r in rows if r["trust"] < 0), key=lambda r: (r["total"], r["code"]))
    data = {
        "status": "ok", "date": day, "markets": sorted(markets_by_date[day]), "top": top,
        "counts": {"buy": len(buy), "sell": len(sell)}, "trustStocks": len(trust), "bigStocks": len(big),
        "buy": buy[:top], "sell": sell[:top], "generatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
    }
    _trust_big_cache["entry"] = {"key": key, "at": time.time(), "data": data}
    return data


# ------------------------------------------------------------------ 收集

def _recent_trading_days(now: datetime, count: int) -> list[str]:
    """now 之前（含當天，若已過公布時間）最近 count 個交易日，新的在前。"""
    today = now.date()
    days: list[date] = []
    cursor = today if (is_trading_day(today) and now.hour * 60 + now.minute >= PUBLISH_MINUTE) else previous_trading_day(today)
    while len(days) < count:
        days.append(cursor)
        cursor = previous_trading_day(cursor)
    return [d.isoformat() for d in days]


def collect_once(now: datetime | None = None, fetcher: Callable[[str], Any] | None = None, delay: float = 2.0) -> dict[str, Any]:
    """抓還沒存的日子：上市直接抓證交所（可指定日期）；上櫃抓最新一天（直接／鏡像），缺的日子再問鏡像有沒有那天的檔。"""
    now = now or datetime.now(TW_TZ)
    result: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "twse": [], "tpex": [], "errors": []}
    wanted = _recent_trading_days(now, BACKFILL_DAYS)
    # 上市
    for day in wanted:
        if has_market(day, "TSE"):
            continue
        try:
            rows = fetch_twse_t86(day, fetcher)
        except Exception as error:  # noqa: BLE001
            result["errors"].append(f"TSE {day}: {type(error).__name__}: {error}"[:200])
            break  # 連不上就先停，下一輪再試，不要連續打
        if rows:
            save_institutional(day, "TSE", rows, "twse")
            result["twse"].append({"date": day, "rows": len(rows)})
            _keep_hedge(result, day, "TSE", rows, "twse")
        else:
            result["twse"].append({"date": day, "rows": 0, "note": "尚未公布或休市"})
        time.sleep(delay)
    # 上櫃：最新一天。2026-12-11 例行檢查：先直接抓櫃買 dailyTrade（指定日期、修正後的版本），抓不到才用開放資料／鏡像；
    # 存過的也每輪比一次，櫃買事後修正（鏡像 18:40、20:40 會再推一次）就換掉，原本只在「這天還沒存」時才寫、之後永遠不再看
    try:
        direct = fetch_tpex_daily_trade(wanted[0], fetcher) if wanted else None
        if direct and len(direct) >= 300:
            day, rows, source = wanted[0], direct, "tpex-daily"
        else:
            day, rows, source = fetch_tpex_latest(fetcher)
        if day and rows:
            fresh = not has_market(day, "OTC")
            changed = save_if_changed(day, "OTC", rows, source)
            if changed:
                result["tpex"].append({"date": day, "rows": len(rows), "source": source, **({} if fresh else {"changed": changed})})
            _keep_hedge(result, day, "OTC", rows, source)
    except Exception as error:  # noqa: BLE001
        result["errors"].append(f"OTC latest: {type(error).__name__}: {error}"[:200])
    # 上櫃：缺的日子問鏡像（先看鏡像的日期清單，沒有的日子不用一個個試）
    missing = [day for day in wanted if not has_market(day, "OTC")]
    available = set(fetch_tpex_mirror_index(fetcher)) if missing else set()
    for day in missing:
        if day not in available:
            continue
        try:
            rows = fetch_tpex_mirror_date(day, fetcher)
        except Exception as error:  # noqa: BLE001
            result["errors"].append(f"OTC mirror {day}: {type(error).__name__}: {error}"[:200])
            break
        if rows:
            save_institutional(day, "OTC", rows, "mirror")
            result["tpex"].append({"date": day, "rows": len(rows), "source": "mirror"})
    if not result["errors"] and _meta_get(OTC_RECHECK_KEY) is None:
        result["otcRecheck"] = recheck_recent_otc(wanted, fetcher, delay=max(delay, 2.0) if delay else 0.0)
    return result


def recheck_recent_otc(days: list[str], fetcher: Callable[[str], Any] | None = None, *, delay: float = 2.0,
                       sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """2026-12-11 例行檢查（只跑一次）：最近幾個交易日已經存的上櫃法人，跟修正後的版本（dailyTrade 直接抓，抓不到用鏡像那天的檔）比，
    不一樣就換掉。請求間隔 delay 秒，出錯就停、不記完成（下一輪再試）。"""
    out: dict[str, Any] = {"checked": [], "changed": {}, "error": None}
    for position, day in enumerate(d for d in days if has_market(d, "OTC")):
        if position and delay:
            sleep(delay)
        try:
            rows = fetch_tpex_daily_trade(day, fetcher)
            source = "tpex-daily"
            if not rows:
                rows, source = fetch_tpex_mirror_date(day, fetcher), "mirror"
        except Exception as error:  # noqa: BLE001
            out["error"] = f"{day}: {type(error).__name__}: {error}"[:200]
            break
        out["checked"].append(day)
        changed = save_if_changed(day, "OTC", rows, source) if rows else 0
        if changed:
            out["changed"][day] = changed
        _keep_hedge(out, day, "OTC", rows or [], source)
    if not out["error"]:
        _meta_set(OTC_RECHECK_KEY, json.dumps({**out, "at": datetime.now(TW_TZ).isoformat(timespec="seconds")}, ensure_ascii=False))
    logger.info("上櫃法人核對最近幾天：%s", out)
    return out


def _hedge_from_mirror(day: str, call: Callable[[str], Any]) -> list[dict[str, Any]]:
    got, rows = parse_tpex_daily_trade(call(_mirror_url(HEDGE_DAY.format(day=day), volatile=False)))
    return rows if got == day else []


def backfill_hedge(now: datetime | None = None, fetcher: Callable[[str], Any] | None = None, *, pause: float = HEDGE_PAUSE,
                   sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """補最近 BACKFILL_DAYS 個交易日缺的自營商避險（那天的三大法人早就存了、只是沒存避險）：一個市場一輪最多 HEDGE_PER_RUN 天，出錯就停。
    上市用同一張 T86；上櫃先直接問網站報表，被擋就看鏡像有沒有那天的報表。補不到就放著。"""
    global _hedge_index_blocked_until, _hedge_tries_on
    now = now or datetime.now(TW_TZ)
    call = fetcher or _default_fetcher
    result: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "errors": []}
    if is_trading_day(now) and HEDGE_QUIET[0] <= now.hour * 60 + now.minute < HEDGE_QUIET[1]:
        return {**result, "note": "盤中不補"}
    if _hedge_tries_on != now.date().isoformat():
        _hedge_tries_on = now.date().isoformat()
        _hedge_tries.clear()
    have, asked = hedge_days(BACKFILL_DAYS * 2), 0

    def ask(day: str, market: str, get: Callable[[], list[dict[str, Any]] | None]) -> list[dict[str, Any]] | None:
        nonlocal asked
        if asked:
            sleep(pause)
        asked += 1
        _hedge_tries[(day, market)] = _hedge_tries.get((day, market), 0) + 1
        return get()

    for market in ("TSE", "OTC"):
        missing = [d for d in _recent_trading_days(now, BACKFILL_DAYS)
                   if market not in have.get(d, {}) and _hedge_tries.get((d, market), 0) < HEDGE_MAX_TRIES and has_market(d, market)]
        listed: list[str] = []
        try:
            if market == "OTC" and missing and time.time() < _daily_trade_blocked_until:
                if time.time() < _hedge_index_blocked_until:
                    continue
                try:
                    raw = call(_mirror_url(HEDGE_INDEX, volatile=True))
                    listed = [str(d) for d in raw] if isinstance(raw, list) else []
                except Exception as error:  # noqa: BLE001 - 還沒有這份鏡像：6 小時後再看
                    _hedge_index_blocked_until = time.time() + DAILY_TRADE_BACKOFF_SECONDS
                    result["errors"].append(f"OTC 鏡像清單: {type(error).__name__}: {error}"[:200])
                    continue
                missing = [d for d in missing if d in listed]
            for day in missing[:HEDGE_PER_RUN]:
                if market == "TSE":
                    rows, source = ask(day, market, lambda d=day: fetch_twse_t86(d, call)), "twse"
                elif day in listed:
                    rows, source = ask(day, market, lambda d=day: _hedge_from_mirror(d, call)), "mirror"
                else:
                    rows, source = ask(day, market, lambda d=day: fetch_tpex_daily_trade(d, call)), "tpex-daily"
                    if rows is None:                                     # 剛被擋：這一輪不再問，下一輪改看鏡像
                        break
                if rows and all(r.get("hedge") is None for r in rows):
                    raise RuntimeError(f"{day} 的表沒有「{HEDGE_FIELD}」欄")
                _keep_hedge(result, day, market, rows or [], source)
        except Exception as error:  # noqa: BLE001
            result["errors"].append(f"{market}: {type(error).__name__}: {error}"[:200])
    return result


def collector_status() -> dict[str, Any]:
    return {"enabled": _enabled(), "pollSeconds": POLL_SECONDS, "backfillDays": BACKFILL_DAYS, "mirrorBase": TPEX_MIRROR_BASE, **_state,
            "hedge": {**_hedge_state, "days": hedge_days(BACKFILL_DAYS)}}


def run_collect() -> dict[str, Any]:
    now = datetime.now(TW_TZ)
    try:
        result = collect_once(now)
        _state.update({"lastRunAt": now.isoformat(timespec="seconds"), "lastResult": result, "lastError": None})
    except Exception as error:  # noqa: BLE001
        _state.update({"lastRunAt": now.isoformat(timespec="seconds"), "lastError": f"{type(error).__name__}: {error}"[:300]})
        logger.exception("盤後籌碼收集失敗")
        result = {"error": _state["lastError"]}
    return result


def run_hedge_backfill() -> dict[str, Any]:
    now = datetime.now(TW_TZ)
    try:
        result = backfill_hedge(now)
    except Exception as error:  # noqa: BLE001
        logger.exception("自營商避險回補失敗")
        result = {"errors": [f"{type(error).__name__}: {error}"[:300]]}
    _hedge_state.update({"lastRunAt": now.isoformat(timespec="seconds"), "lastResult": result})
    return result


def _loop() -> None:
    while True:
        run_collect()
        time.sleep(POLL_SECONDS)
        run_hedge_backfill()              # 開機 15 分鐘後才開始補，之後每一輪補幾天


def start_chips_collector() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        if not _enabled():
            logger.info("盤後籌碼收集已停用")
            return False
        threading.Thread(target=_loop, name="hanstock-chips-daily", daemon=True).start()
        _started = True
        return True
