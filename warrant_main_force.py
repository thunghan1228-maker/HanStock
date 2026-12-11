"""權證主力（K 線圖溫老師版第 4 格的箭頭，2026-12-02 使用者）。

使用者選的算法（1a、2a）：
- 範圍：只算有人在 K 線圖打開的股票（打開時登記，之後 14 天每天收盤後更新），第一次打開補最近約 3 個月。
- 每天先抓證交所／櫃買的權證收盤行情（一天一次，不吃 FinMind 額度），挑出這檔股票成交金額前 TOP_WARRANTS 大的權證，
  再用 FinMind 權證分點（TaiwanStockWarrantTradingDailyReport，Sponsor）逐檔查當天每家券商分點的買賣。
- 認購權證買進算多、認售權證買進算空（金額＝(買 − 賣) × 價格），每家分點加總；
  「買超前 15 家合計＋賣超前 15 家合計」＞ 0＝權證主力買進（↑）、＜ 0＝權證主力賣出（↓）。

FinMind 呼叫共用券商分點收集器的每小時額度（finmind_broker_branch_collector._request_json）。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from database import get_connection

logger = logging.getLogger("hanstock.warrant_main_force")
TAIPEI = ZoneInfo("Asia/Taipei")
TWSE_DAILY_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX_DAILY_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
FINMIND_WARRANT_URL = "https://api.finmindtrade.com/api/v4/taiwan_stock_warrant_trading_daily_report"
TOP_WARRANTS = max(1, int(os.getenv("HANSTOCK_WARRANT_TOP_WARRANTS", "15")))
TOP_BROKERS = max(1, int(os.getenv("HANSTOCK_WARRANT_TOP_BROKERS", "15")))
BACKFILL_DAYS = max(5, int(os.getenv("HANSTOCK_WARRANT_BACKFILL_DAYS", "60")))
WATCH_DAYS = max(1, int(os.getenv("HANSTOCK_WARRANT_WATCH_DAYS", "14")))
FIRST_DATE = "2023-06-21"   # FinMind 權證分點從這天開始有資料
DAILY_READY = (18, 20)      # FinMind 權證分點每天 18:00 更新

_lock = threading.RLock()
PLAN_PAUSE_SECONDS = max(600, int(os.getenv("HANSTOCK_WARRANT_PLAN_PAUSE_SECONDS", str(6 * 3600))))
_paused_until = 0.0   # FinMind 回「方案等級不夠」：先停 PLAN_PAUSE_SECONDS，不再一直打（2026-12-03：免費帳號查權證分點回 400 Your level is register）
_queue: deque[str] = deque()
_queued: set[str] = set()
_started = False
_runtime: dict[str, Any] = {"running": False, "current": None, "lastError": None, "lastSuccessAt": None,
                            "apiCalls": 0, "quoteDays": 0, "computed": 0}


def ensure_schema() -> None:
    with get_connection() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS warrant_quotes_daily (
                trade_date TEXT NOT NULL,
                warrant_code TEXT NOT NULL,
                underlying TEXT NOT NULL,
                name TEXT,
                is_put INTEGER NOT NULL DEFAULT 0,
                value REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (trade_date, warrant_code)
            );
            CREATE INDEX IF NOT EXISTS idx_warrant_quotes_under ON warrant_quotes_daily (underlying, trade_date);
            CREATE TABLE IF NOT EXISTS warrant_quote_days (
                trade_date TEXT PRIMARY KEY,
                twse_rows INTEGER,
                tpex_rows INTEGER,
                fetched_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS warrant_main_force_daily (
                stock_code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                net REAL NOT NULL,
                top_buy REAL NOT NULL,
                top_sell REAL NOT NULL,
                warrants INTEGER NOT NULL,
                brokers INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (stock_code, trade_date)
            );
            CREATE TABLE IF NOT EXISTS warrant_main_force_watch (
                stock_code TEXT PRIMARY KEY,
                requested_at TEXT NOT NULL
            );
            """
        )


def _num(value: Any) -> float:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return 0.0


def parse_twse_warrants(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """證交所 MI_INDEX type=0999（認購）／0999P（認售）：欄位有證券代號、證券名稱、成交金額、標的代號。只留有成交的。"""
    out: list[dict[str, Any]] = []
    for table in (payload or {}).get("tables") or []:
        fields = [str(f).strip() for f in (table.get("fields") or [])]
        if "證券代號" not in fields or "成交金額" not in fields or "標的代號" not in fields:
            continue
        i_code, i_name, i_value, i_under = (fields.index("證券代號"), fields.index("證券名稱") if "證券名稱" in fields else None,
                                            fields.index("成交金額"), fields.index("標的代號"))
        title = str(table.get("title") or "")
        for row in table.get("data") or []:
            try:
                code = str(row[i_code]).strip().upper()
                value = _num(row[i_value])
                under = str(row[i_under]).strip().upper()
                name = str(row[i_name]).strip() if i_name is not None else ""
            except (IndexError, TypeError):
                continue
            if not code or value <= 0 or not under:
                continue
            is_put = "售" in name or "認售" in title
            out.append({"warrant_code": code, "underlying": under, "name": name, "is_put": is_put, "value": value})
    return out


def parse_tpex_warrants(payload: dict[str, Any], stock_names: dict[str, str]) -> list[dict[str, Any]]:
    """櫃買 dailyQuotes：沒有標的代號欄位，用權證名稱開頭比對股票名稱（取最長的）找標的。只留有成交的權證。"""
    names = sorted(((n, c) for n, c in stock_names.items() if len(n) >= 2), key=lambda t: -len(t[0]))
    out: list[dict[str, Any]] = []
    for table in (payload or {}).get("tables") or []:
        fields = [str(f).strip() for f in (table.get("fields") or [])]
        if "代號" not in fields or "名稱" not in fields:
            continue
        i_value = next((k for k, f in enumerate(fields) if f.startswith("成交金額")), None)
        if i_value is None:
            continue
        i_code, i_name = fields.index("代號"), fields.index("名稱")
        for row in table.get("data") or []:
            try:
                code = str(row[i_code]).strip().upper()
                name = str(row[i_name]).strip()
                value = _num(row[i_value])
            except (IndexError, TypeError):
                continue
            if len(code) != 6 or value <= 0 or ("購" not in name and "售" not in name):
                continue
            under = next((c for n, c in names if name.startswith(n)), None)
            if not under:
                continue
            out.append({"warrant_code": code, "underlying": under, "name": name, "is_put": "售" in name, "value": value})
    return out


def _fetch_json(url: str, params: dict[str, str]) -> dict[str, Any]:
    from official_daily_bars import fetch_json

    return fetch_json(url, params, timeout=45.0, retries=2)


def _stock_names() -> dict[str, str]:
    with get_connection() as connection:
        rows = connection.execute("SELECT stock_code, stock_name FROM stocks").fetchall()
    return {str(r["stock_name"]).strip(): str(r["stock_code"]).strip() for r in rows
            if r["stock_name"] and len(str(r["stock_code"]).strip()) == 4}


def ensure_quotes(trade_date: str, *, fetcher: Callable[[str, dict[str, str]], dict[str, Any]] = _fetch_json,
                  names: dict[str, str] | None = None) -> int:
    """這一天的權證行情抓過就不再抓；回傳這一天存了幾檔有成交的權證。"""
    ensure_schema()
    with get_connection() as connection:
        hit = connection.execute("SELECT twse_rows, tpex_rows FROM warrant_quote_days WHERE trade_date = ?", (trade_date,)).fetchone()
    if hit is not None:
        return int(hit["twse_rows"] or 0) + int(hit["tpex_rows"] or 0)
    d = date.fromisoformat(trade_date)
    twse: list[dict[str, Any]] = []
    for kind in ("0999", "0999P"):
        twse += parse_twse_warrants(fetcher(TWSE_DAILY_URL, {"date": d.strftime("%Y%m%d"), "type": kind, "response": "json"}))
        time.sleep(float(os.getenv("HANSTOCK_WARRANT_TWSE_PAUSE", "1.2")))
    tpex: list[dict[str, Any]] = []
    try:
        tpex = parse_tpex_warrants(fetcher(TPEX_DAILY_URL, {"date": d.strftime("%Y/%m/%d"), "id": "", "response": "json"}),
                                   names if names is not None else _stock_names())
    except Exception as error:  # noqa: BLE001 — 櫃買抓不到就只用上市權證
        logger.warning("櫃買權證行情 %s 抓不到：%s", trade_date, error)
    rows = twse + tpex
    with get_connection() as connection:
        connection.executemany(
            "INSERT OR REPLACE INTO warrant_quotes_daily (trade_date, warrant_code, underlying, name, is_put, value) VALUES (?, ?, ?, ?, ?, ?)",
            [(trade_date, r["warrant_code"], r["underlying"], r["name"], 1 if r["is_put"] else 0, r["value"]) for r in rows],
        )
        if twse:   # 證交所整天沒資料（休市、還沒公布）不記成抓過，之後再試
            connection.execute(
                "INSERT OR REPLACE INTO warrant_quote_days (trade_date, twse_rows, tpex_rows, fetched_at) VALUES (?, ?, ?, ?)",
                (trade_date, len(twse), len(tpex), datetime.now(TAIPEI).isoformat(timespec="seconds")),
            )
    with _lock:
        _runtime["quoteDays"] = int(_runtime.get("quoteDays") or 0) + 1
    return len(rows)


def top_warrants(stock_code: str, trade_date: str, limit: int = TOP_WARRANTS) -> list[dict[str, Any]]:
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT warrant_code, name, is_put, value FROM warrant_quotes_daily WHERE underlying = ? AND trade_date = ? ORDER BY value DESC LIMIT ?",
            (stock_code, trade_date, int(limit)),
        ).fetchall()
    return [{"warrant_code": r["warrant_code"], "name": r["name"], "is_put": bool(r["is_put"]), "value": float(r["value"])} for r in rows]


def _finmind_warrant_rows(warrant_code: str, trade_date: str) -> list[dict[str, Any]]:
    import urllib.error

    from finmind_broker_branch_collector import _request_json

    try:
        payload = _request_json(FINMIND_WARRANT_URL, {"data_id": warrant_code, "date": trade_date})
    except urllib.error.HTTPError as error:   # 2026-12-03 上線後回 400：把 FinMind 回的訊息（例如方案等級不夠、參數錯）記下來，才知道問題在哪
        try:
            body = error.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            body = ""
        raise RuntimeError(f"FinMind 權證分點 HTTP {error.code}（{warrant_code} {trade_date}）：{body}") from error
    with _lock:
        _runtime["apiCalls"] = int(_runtime.get("apiCalls") or 0) + 1
    data = payload.get("data")
    return data if isinstance(data, list) else []


def aggregate_main_force(warrants: Iterable[dict[str, Any]], broker_rows: Callable[[str], list[dict[str, Any]]],
                         top_brokers: int = TOP_BROKERS) -> dict[str, Any]:
    """認購買進算多、認售買進算空；每家分點金額加總，買超前 N 家＋賣超前 N 家＝權證主力淨額（元）。"""
    net: dict[str, float] = defaultdict(float)
    used = 0
    for w in warrants:
        rows = broker_rows(w["warrant_code"])
        if rows:
            used += 1
        sign = -1.0 if w.get("is_put") else 1.0
        for r in rows:
            broker = str(r.get("securities_trader_id") or r.get("securities_trader") or "").strip()
            if not broker:
                continue
            net[broker] += sign * (_num(r.get("buy")) - _num(r.get("sell"))) * _num(r.get("price"))
    values = sorted(net.values())
    top_buy = sum(v for v in values[::-1][:top_brokers] if v > 0)
    top_sell = sum(v for v in values[:top_brokers] if v < 0)
    return {"net": top_buy + top_sell, "top_buy": top_buy, "top_sell": top_sell, "warrants": used, "brokers": len(net)}


def compute_day(stock_code: str, trade_date: str, *, broker_rows: Callable[[str, str], list[dict[str, Any]]] = _finmind_warrant_rows) -> dict[str, Any]:
    ensure_quotes(trade_date)
    ws = top_warrants(stock_code, trade_date)
    result = aggregate_main_force(ws, lambda code: broker_rows(code, trade_date))
    with get_connection() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO warrant_main_force_daily (stock_code, trade_date, net, top_buy, top_sell, warrants, brokers, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (stock_code, trade_date, result["net"], result["top_buy"], result["top_sell"], result["warrants"], result["brokers"],
             datetime.now(TAIPEI).isoformat(timespec="seconds")),
        )
    with _lock:
        _runtime["computed"] = int(_runtime.get("computed") or 0) + 1
    return result


def recent_trading_dates(limit: int) -> list[str]:
    """最近的交易日（用 2330 的日K日期，官方盤後資料）。"""
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT DISTINCT substr(bar_time, 1, 10) AS d FROM bars_1d WHERE stock_code = '2330' ORDER BY d DESC LIMIT ?", (int(limit),)
        ).fetchall()
    return [r["d"] for r in rows if r["d"] and r["d"] >= FIRST_DATE]


def _finmind_ready(trade_date: str, now: datetime | None = None) -> bool:
    """FinMind 權證分點 18:00 才更新：今天的資料 18:20 以後才算。"""
    now = (now or datetime.now(TAIPEI)).astimezone(TAIPEI)
    if trade_date < now.date().isoformat():
        return True
    return (now.hour, now.minute) >= DAILY_READY


def missing_dates(stock_code: str, days: int = BACKFILL_DAYS, now: datetime | None = None) -> list[str]:
    ensure_schema()
    dates = [d for d in recent_trading_dates(days) if _finmind_ready(d, now)]
    if not dates:
        return []
    with get_connection() as connection:
        have = {r["trade_date"] for r in connection.execute(
            "SELECT trade_date FROM warrant_main_force_daily WHERE stock_code = ? AND trade_date >= ?", (stock_code, min(dates))).fetchall()}
    return [d for d in dates if d not in have]


def plan_paused(now: float | None = None) -> bool:
    return (now if now is not None else time.time()) < _paused_until


def _plan_resume_at(now: float) -> float:
    """方案不夠時要停到幾點：隔天台北 08:00（至少 PLAN_PAUSE_SECONDS）。2026-12-11 例行檢查：原本只停 6 小時，晚上會一直重打"""
    tomorrow = datetime.fromtimestamp(now, TAIPEI).date() + timedelta(days=1)
    morning = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 8, 0, tzinfo=TAIPEI).timestamp()
    return max(now + PLAN_PAUSE_SECONDS, morning)


def _note_error(error: Exception, now: float | None = None) -> None:
    """FinMind 說方案等級不夠（Your level is ...）：暫停到隔天早上、清掉排隊；升級後最晚到那時候恢復（不會更早）。"""
    global _paused_until
    text = str(error)
    if "Your level is" in text:
        _paused_until = _plan_resume_at(now if now is not None else time.time())
        match = re.search(r"Your level is\s+([A-Za-z0-9_]+)", text)
        level = match.group(1) if match else ""
        until = datetime.fromtimestamp(_paused_until, TAIPEI)
        with _lock:
            _queue.clear()
            _queued.clear()
            _runtime["pausedReason"] = (
                f"FinMind 帳號等級{('是 ' + level + '，') if level else '不夠，'}權證分點資料要 Sponsor 等級才查得到，"
                f"先暫停，{until.strftime('%m/%d %H:%M')} 再試（升級的話，最晚那時候就會恢復）")   # 2026-12-11 例行檢查（複查）：升級後不會馬上恢復，要等到這個時間
            _runtime["pausedUntil"] = until.isoformat(timespec="minutes")


def enqueue(stock_code: str) -> None:
    if plan_paused():
        return
    with _lock:
        if stock_code not in _queued:
            _queued.add(stock_code)
            _queue.append(stock_code)


def _fill(stock_code: str) -> None:
    for d in sorted(missing_dates(stock_code)):
        with _lock:
            _runtime.update(current=f"{stock_code} {d}")
        compute_day(stock_code, d)


def _watched_codes(now: datetime | None = None) -> list[str]:
    since = ((now or datetime.now(TAIPEI)) - timedelta(days=WATCH_DAYS)).isoformat(timespec="seconds")
    with get_connection() as connection:
        return [r["stock_code"] for r in connection.execute(
            "SELECT stock_code FROM warrant_main_force_watch WHERE requested_at >= ? ORDER BY requested_at DESC", (since,)).fetchall()]


def _loop() -> None:
    last_daily = 0.0
    while True:
        code = None
        with _lock:
            if _queue:
                code = _queue.popleft()
        try:
            if code:
                with _lock:
                    _runtime.update(running=True, current=code)
                _fill(code)
                with _lock:
                    _queued.discard(code)
                    _runtime.update(running=False, current=None, lastSuccessAt=datetime.now(TAIPEI).isoformat(timespec="seconds"), lastError=None)
                continue
            if time.time() - last_daily > 1800:   # 每 30 分鐘看一次：關注中的股票有沒有新的交易日要補（18:20 後才有當天的）
                last_daily = time.time()
                for c in _watched_codes():
                    enqueue(c)
        except Exception as error:  # noqa: BLE001
            logger.exception("權證主力計算失敗")
            with _lock:
                if code:
                    _queued.discard(code)
                _runtime.update(running=False, current=None, lastError=str(error))
            _note_error(error)
            time.sleep(60)
        time.sleep(5)


def start_warrant_main_force_collector() -> bool:
    global _started
    if not os.getenv("FINMIND_TOKEN", "").strip():
        return False
    with _lock:
        if _started:
            return True
        ensure_schema()
        threading.Thread(target=_loop, name="hanstock-warrant-main-force", daemon=True).start()
        _started = True
    return True


def warrant_main_force_payload(stock_code: str, days: int = 120, *, start: bool = True) -> dict[str, Any]:
    """K 線圖用：回傳這檔最近 days 個交易日的權證主力淨額；登記關注、缺的日子排進背景補（第一次打開會補約 3 個月）。"""
    ensure_schema()
    now_text = datetime.now(TAIPEI).isoformat(timespec="seconds")
    with get_connection() as connection:
        connection.execute("INSERT OR REPLACE INTO warrant_main_force_watch (stock_code, requested_at) VALUES (?, ?)", (stock_code, now_text))
        rows = connection.execute(
            "SELECT trade_date, net, top_buy, top_sell, warrants, brokers FROM warrant_main_force_daily WHERE stock_code = ? ORDER BY trade_date DESC LIMIT ?",
            (stock_code, int(days)),
        ).fetchall()
    missing = missing_dates(stock_code)
    if missing and start and start_warrant_main_force_collector():
        enqueue(stock_code)
    with _lock:
        runtime = dict(_runtime)
        queued = stock_code in _queued
    runtime["paused"] = plan_paused()
    if not runtime["paused"]:   # 2026-12-11 例行檢查：暫停過了就不要再顯示舊的暫停原因
        runtime.pop("pausedReason", None)
        runtime.pop("pausedUntil", None)
    return {
        "status": "ok", "code": stock_code,
        "rows": [{"date": r["trade_date"], "net": r["net"], "topBuy": r["top_buy"], "topSell": r["top_sell"],
                  "warrants": r["warrants"], "brokers": r["brokers"]} for r in reversed(rows)],
        "missing": len(missing), "pending": bool(missing) and queued,
        "method": f"成交金額前 {TOP_WARRANTS} 大權證的分點，認購買進算多、認售買進算空；買超前 {TOP_BROKERS} 家＋賣超前 {TOP_BROKERS} 家",
        "runtime": runtime,
    }
