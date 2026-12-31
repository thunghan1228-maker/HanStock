"""個股借券賣出餘額（2026-12-27：選股頁條件「借券賣出餘額減少最多」「連三天減少」）。

每天收盤後存每一檔的借券賣出餘額（股）：前日餘額、當日餘額。一次一天一張表，每天每個市場只存一次。
  - 上市：證交所「融券借券賣出餘額」（TWT93U）。
  - 上櫃：櫃買中心「融券借券餘額」（margin/sbl）。正式站主機常被櫃買擋，擋了就問 tw-groups data 分支的鏡像
    （tpex/sbl-stock-<日期>.json＝櫃買回的原始 JSON，日期清單 tpex/sbl-stock-index.json；跟融資餘額同一套做法）。
開發環境連不到這兩個網站，欄位是照公開說明寫的，所以寧可丟錯也不亂填，四道檢查都要過才存：
  1. 欄位名稱：第二個「前日餘額」後面依序要是 賣出、還券、調整、餘額；有分組標題的話那一組要是「借券」。
  2. 前日餘額＋賣出－還券＋調整＝當日餘額，對不上的超過 5% 就不收。
  3. 單位：表上有寫「單位：股／張」就照寫的。
  4. 同一張表的融券餘額，加起來要跟 margin_daily（融資融券表，張）對得上：差約 1000 倍＝股、差不多＝張；都不是就不收。
慢、有上限：開機 12 分鐘後才開始、盤中不抓、最多往回補 6 個交易日、每次之間停幾秒、同一天的表同一市場一天最多試 8 次；抓不到就放著，
用到它的條件會寫「沒有資料」，不影響別的。
K 線圖副圖「借券」要看一段時間：最近 6 天都好了，再慢慢往回補到 60 個交易日（一輪最多問 8 次、一天的表一天最多試 2 次；上櫃只看鏡像有哪些日子，
不為了舊的日子直接問櫃買）。補完就不再問。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import margin_balance
from chips_daily import _default_fetcher, _mirror_url, _num
from database import get_connection, initialize_database
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.sbl_balance")
TW_TZ = timezone(timedelta(hours=8))

TWSE_SBL_URL = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date={ymd}&response=json"
TPEX_SBL_URL = "https://www.tpex.org.tw/www/zh-tw/margin/sbl?date={slash}&response=json"
MIRROR_INDEX = "sbl-stock-index.json"
MIRROR_DAY = "sbl-stock-{day}.json"
BACKFILL_DAYS = 6
DEEP_DAYS = 60                        # K 線圖副圖「借券」：往回補到這麼多個交易日
DEEP_PER_RUN = 8                      # 舊的日子一輪（30 分鐘）最多問幾次，兩個市場合計
DEEP_TRIES = 2                        # 舊的日子同一天的表，同一市場一天最多試幾次
KEEP_DAYS = 120                       # 日曆天（60 個交易日大約 90 天，過年也夠）
START_DELAY_SECONDS = 12 * 60
POLL_SECONDS = 30 * 60
REQUEST_PAUSE = 6.0
MAX_TRIES = 8                         # 同一天的表，同一市場一天最多試幾次（隔天、重新啟動重算：一晚剛好連不上，不要就一直缺那天）
BLOCKED_SECONDS = 12 * 3600           # 櫃買直接抓不到、鏡像沒有清單：隔這麼久才再試
QUIET = (8 * 60, 14 * 60)             # 交易日這段時間不抓
MARKETS = ("TSE", "OTC")

_started = False
_lock = threading.Lock()
_state: dict[str, Any] = {"lastRunAt": None, "lastResult": None, "lastError": None}
_tries: dict[tuple[str, str], int] = {}
_tries_on = ""                        # 上面那些次數是哪一天試的
_blocked: dict[str, float] = {}


def _enabled() -> bool:
    return os.getenv("HANSTOCK_SBL_COLLECTOR_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


# ------------------------------------------------------------------ 資料表

def _schema(connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sbl_daily (
            trade_date TEXT NOT NULL,
            stock_code TEXT NOT NULL,
            market TEXT NOT NULL,
            prev_balance INTEGER NOT NULL,
            balance INTEGER NOT NULL,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (trade_date, stock_code)
        )"""
    )
    # 開 K 線圖按代號查（balances_of）：主鍵以日期開頭用不上，沒有這個會整張掃
    connection.execute("CREATE INDEX IF NOT EXISTS idx_sbl_daily_code ON sbl_daily (stock_code, trade_date)")


def save(trade_date: str, market: str, rows: list[dict[str, Any]], source: str) -> int:
    """rows＝[{code, prev, balance}]（股）。"""
    if not rows:
        return 0
    initialize_database()
    now = datetime.now(TW_TZ)
    oldest = (now - timedelta(days=KEEP_DAYS)).date().isoformat()
    with get_connection() as connection:
        _schema(connection)
        connection.executemany(
            "INSERT OR REPLACE INTO sbl_daily (trade_date, stock_code, market, prev_balance, balance, source, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(trade_date, r["code"], market, r["prev"], r["balance"], source, now.isoformat(timespec="seconds")) for r in rows])
        connection.execute("DELETE FROM sbl_daily WHERE trade_date < ?", (min(oldest, trade_date),))
    return len(rows)


def balances_of(code: str) -> dict[str, int]:
    """這一檔每天的借券賣出餘額（張）：{日期: 張}。只讀資料庫；表裡存的是股，四捨五入成張。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT trade_date, balance FROM sbl_daily WHERE stock_code = ?", (str(code).strip().upper(),)).fetchall()
    return {str(r[0]): (int(r[1]) + 500) // 1000 for r in rows}


def stored(limit: int = 12) -> dict[str, dict[str, int]]:
    """{日期: {市場: 檔數}}，新到舊。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT trade_date, market, COUNT(*) FROM sbl_daily GROUP BY trade_date, market ORDER BY trade_date DESC LIMIT ?",
                                  (limit * len(MARKETS),)).fetchall()
    out: dict[str, dict[str, int]] = {}
    for day, market, count in rows:
        out.setdefault(str(day), {})[str(market)] = int(count)
    return out


# ------------------------------------------------------------------ 解析

def _squeeze(text: Any) -> str:
    return re.sub(r"<[^>]*>|\s", "", str(text or ""))


def _table(payload: dict[str, Any]) -> dict[str, Any] | None:
    tables = [t for t in payload.get("tables") or [] if isinstance(t, dict)] or [payload]
    return next((t for t in tables if t.get("fields") and t.get("data")), None)


def _iso(raw: Any) -> str | None:
    """20261224、2026/12/24、115/12/24 → 2026-12-24。"""
    digits = re.findall(r"\d+", str(raw or ""))
    if len(digits) == 1 and len(digits[0]) == 8:
        text = digits[0]
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    if len(digits) == 3:
        year = int(digits[0]) + (1911 if int(digits[0]) < 1911 else 0)
        return f"{year:04d}-{int(digits[1]):02d}-{int(digits[2]):02d}"
    return None


def _columns(table: dict[str, Any]) -> tuple[int, int, int]:
    """(代號在第幾欄, 融券今日餘額在第幾欄, 借券賣出那組的「前日餘額」在第幾欄)；欄位名稱對不上就丟錯。"""
    fields = [_squeeze(f) for f in table["fields"]]
    prev = [i for i, f in enumerate(fields) if "前日餘額" in f]
    code = next((i for i, f in enumerate(fields) if f in ("代號", "證券代號", "股票代號")), None)
    if code is None or len(prev) != 2:
        raise RuntimeError(f"借券賣出餘額表欄位不符: {fields}")
    short, p = prev
    want = ("賣出", "還券", "調整", "餘額")
    if len(fields) < p + 5 or any(w not in fields[p + 1 + k] for k, w in enumerate(want)) or "餘額" not in fields[short + 4]:
        raise RuntimeError(f"借券賣出餘額表欄位不符: {fields}")
    for group in table.get("groups") or []:
        start, span = group.get("start"), group.get("span")
        if isinstance(start, int) and isinstance(span, int) and start <= p < start + span and "借券" not in _squeeze(group.get("title")):
            raise RuntimeError(f"借券賣出餘額表分組不符: {table.get('groups')}")
    return code, short + 4, p


def parse(payload: Any) -> tuple[str | None, list[dict[str, Any]], str | None]:
    """回 (交易日, rows, 單位)；rows＝[{code, prev, balance, short}]（照表上的單位），單位＝「股」「張」或表上沒寫（None）。
    休市、還沒公布＝(日期或 None, [], None)。"""
    if not isinstance(payload, dict) or str(payload.get("stat") or "").upper() != "OK":
        return None, [], None
    table = _table(payload)
    day = _iso(payload.get("date"))
    if table is None:
        return day, [], None
    code_at, short_at, p = _columns(table)
    rows, checked, wrong = [], 0, 0
    for row in table["data"]:
        code = str(row[code_at]).strip().upper() if isinstance(row, list) and len(row) >= p + 5 else ""
        if not re.fullmatch(r"[0-9A-Z]{4,6}", code):         # 合計、備註列
            continue
        prev, sold, back, change, balance = (_num(row[p + k]) for k in range(5))
        if any((prev, sold, back, balance)):
            checked += 1
            wrong += prev + sold - back + change != balance
        rows.append({"code": code, "prev": prev, "balance": balance, "short": _num(row[short_at])})
    if rows and not checked:
        raise RuntimeError("借券賣出餘額表整張都是 0")
    if wrong > checked * 0.05:
        raise RuntimeError(f"借券賣出餘額表加減對不起來：{checked} 檔有 {wrong} 檔")
    texts = " ".join(_squeeze(json.dumps(x, ensure_ascii=False)) for x in (table.get("title"), table.get("hints"), table.get("notes"), table.get("subtitle"),
                                                                       payload.get("title"), payload.get("hints"), payload.get("notes")) if x)
    said = re.search(r"單位[:：]?(千股|股|張)", texts)
    return day, rows, {"千股": "張"}.get(said.group(1), said.group(1)) if said else None


def to_shares(rows: list[dict[str, Any]], unit: str | None, margin_lots: dict[str, int]) -> list[dict[str, Any]]:
    """換成股。margin_lots＝同一天融資融券表的融券餘額（張）：拿來確認單位；跟表上寫的不合、或表上沒寫又沒得對就丟錯。"""
    same = [r for r in rows if margin_lots.get(r["code"])]
    base = sum(margin_lots[r["code"]] for r in same)
    seen = None
    if base:
        ratio = sum(r["short"] for r in same) / base
        seen = "股" if 500 <= ratio <= 2000 else "張" if 0.5 <= ratio <= 2 else "?"
    if seen == "?" or (seen and unit and seen != unit):
        raise RuntimeError(f"借券賣出餘額表的融券餘額跟融資融券表對不上（表上寫 {unit}）")
    unit = unit or seen
    if unit is None:
        raise RuntimeError("借券賣出餘額表沒寫單位，那天也還沒有融券餘額可以對，先不存")
    times = 1 if unit == "股" else 1000
    return [{"code": r["code"], "prev": r["prev"] * times, "balance": r["balance"] * times} for r in rows]


def _margin_lots(day: str, market: str) -> dict[str, int]:
    """那天的融券餘額（張）：官方融資融券表；舊的日子官方表沒收，用選股模型回補的那份（model_short_daily，也是張）。"""
    initialize_database()
    with get_connection() as connection:
        margin_balance._schema(connection)
        rows = connection.execute("SELECT stock_code, short_balance FROM margin_daily WHERE trade_date = ? AND market = ? AND short_balance > 0", (day, market)).fetchall()
        if not rows and connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'model_short_daily'").fetchone():
            rows = connection.execute("SELECT stock_code, balance FROM model_short_daily WHERE trade_date = ? AND balance > 0", (day,)).fetchall()
    return {str(r[0]).strip().upper(): int(r[1]) for r in rows}


# ------------------------------------------------------------------ 抓取

def _checked(payload: Any, day: str, market: str) -> list[dict[str, Any]]:
    got, rows, unit = parse(payload)
    if not rows:
        return []
    if got != day:
        raise RuntimeError(f"借券賣出餘額表回的日期 {got} 不是 {day}")
    return to_shares(rows, unit, _margin_lots(day, market))


def _otc_listed(call: Callable[[str], Any], result: dict[str, Any]) -> list[str]:
    """上櫃：鏡像有哪些日子（一輪只問一次）；連清單都沒有就停 12 小時。"""
    if time.time() < _blocked.get("mirror", 0):
        return []
    try:
        listed = call(_mirror_url(MIRROR_INDEX, volatile=True))
    except Exception as error:  # noqa: BLE001
        _blocked["mirror"] = time.time() + BLOCKED_SECONDS
        result["errors"].append(f"OTC 鏡像清單: {type(error).__name__}: {error}"[:200])
        return []
    return [str(d) for d in listed] if isinstance(listed, list) else []


def _otc_direct(day: str, call: Callable[[str], Any], result: dict[str, Any]) -> list[dict[str, Any]]:
    """上櫃直接問櫃買：連不上（被擋）就 12 小時內不再試；欄位不符的錯照樣丟出去。"""
    try:
        payload = call(TPEX_SBL_URL.format(slash=day.replace("-", "/")))
    except Exception as error:  # noqa: BLE001
        _blocked["tpex"] = time.time() + BLOCKED_SECONDS
        result["errors"].append(f"OTC {day} 直接抓: {type(error).__name__}: {error}"[:200])
        return []
    return _checked(payload, day, "OTC")


def quiet_time(now: datetime) -> bool:
    return is_trading_day(now) and QUIET[0] <= now.hour * 60 + now.minute < QUIET[1]


def collect_once(now: datetime | None = None, fetcher: Callable[[str], Any] | None = None, *, pause: float = REQUEST_PAUSE,
                 sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """補最近 BACKFILL_DAYS 個交易日還沒存的（新的先）。一個市場出錯就停那個市場，下一輪再試。"""
    global _tries_on
    now = now or datetime.now(TW_TZ)
    call = fetcher or _default_fetcher
    result: dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "saved": [], "empty": [], "errors": []}
    if quiet_time(now):
        return {**result, "note": "盤中不抓"}
    if _tries_on != now.date().isoformat():
        _tries_on = now.date().isoformat()
        _tries.clear()
    days = margin_balance._recent_trading_days(now, BACKFILL_DAYS)      # 21:00 以後才算今天的（跟融資融券表同一個時間公布）
    older = margin_balance._recent_trading_days(now, max(DEEP_DAYS, BACKFILL_DAYS))[BACKFILL_DAYS:]
    have = stored(DEEP_DAYS + BACKFILL_DAYS * 2)
    listed: list[str] | None = None
    asked = 0

    def ask(day: str, market: str, source: str, get: Callable[[], list[dict[str, Any]]]) -> bool:
        """問一次；有存到回 True。"""
        nonlocal asked
        if asked:
            sleep(pause)
        asked += 1
        _tries[(day, market)] = _tries.get((day, market), 0) + 1
        rows = get()
        if rows:
            save(day, market, rows, source)
            result["saved"].append({"date": day, "market": market, "rows": len(rows), "source": source})
        else:
            result["empty"].append(f"{market} {day}")
        return bool(rows)

    for market in MARKETS:
        for day in days:
            if market in have.get(day, {}) or _tries.get((day, market), 0) >= MAX_TRIES:
                continue
            try:
                if market == "TSE":
                    ask(day, market, "twse", lambda d=day: _checked(call(TWSE_SBL_URL.format(ymd=d.replace("-", ""))), d, "TSE"))
                    continue
                if time.time() >= _blocked.get("tpex", 0) and ask(day, market, "tpex", lambda d=day: _otc_direct(d, call, result)):
                    continue
                if listed is None:
                    listed = _otc_listed(call, result)
                if day in listed:
                    ask(day, market, "mirror", lambda d=day: _checked(call(_mirror_url(MIRROR_DAY.format(day=d), volatile=False)), d, "OTC"))
            except Exception as error:  # noqa: BLE001
                result["errors"].append(f"{market} {day}: {type(error).__name__}: {error}"[:300])
                break
    recent = stored(BACKFILL_DAYS * 2)
    if any("TSE" not in recent.get(d, {}) for d in days):              # 最近幾天的上市還沒好（連不上、還沒公布）：舊的先不補
        return result
    left = DEEP_PER_RUN
    for market in MARKETS:
        for day in older:
            if left <= 0:
                break
            if market in have.get(day, {}) or _tries.get((day, market), 0) >= DEEP_TRIES:
                continue
            if market == "OTC":
                if listed is None:
                    listed = _otc_listed(call, result)
                if day not in listed:
                    continue
            left -= 1
            url = TWSE_SBL_URL.format(ymd=day.replace("-", "")) if market == "TSE" else _mirror_url(MIRROR_DAY.format(day=day), volatile=False)
            try:
                ask(day, market, "twse" if market == "TSE" else "mirror", lambda u=url, d=day, m=market: _checked(call(u), d, m))
            except Exception as error:  # noqa: BLE001
                result["errors"].append(f"{market} {day}（補舊的）: {type(error).__name__}: {error}"[:300])
                if not isinstance(error, RuntimeError):                # 連不上：這一輪停；那天的表對不上：跳過那天
                    break
    return result


def collector_status() -> dict[str, Any]:
    return {"enabled": _enabled(), "pollSeconds": POLL_SECONDS, "backfillDays": BACKFILL_DAYS, "deepDays": DEEP_DAYS, "storedDays": len(stored(KEEP_DAYS)), "days": stored(BACKFILL_DAYS),
            "tries": {f"{m} {d}": n for (d, m), n in sorted(_tries.items(), reverse=True)[:12]},
            "waitMinutes": {k: round((until - time.time()) / 60) for k, until in _blocked.items() if until > time.time()}, **_state}


def run_collect() -> dict[str, Any]:
    now = datetime.now(TW_TZ)
    try:
        result = collect_once(now)
        _state.update({"lastRunAt": now.isoformat(timespec="seconds"), "lastResult": result, "lastError": (result["errors"] or [None])[-1]})
    except Exception as error:  # noqa: BLE001
        _state.update({"lastRunAt": now.isoformat(timespec="seconds"), "lastError": f"{type(error).__name__}: {error}"[:300]})
        logger.exception("借券賣出餘額收集失敗")
        result = {"error": _state["lastError"]}
    return result


def _loop() -> None:
    time.sleep(START_DELAY_SECONDS)
    while True:
        run_collect()
        time.sleep(POLL_SECONDS)


def start_sbl_collector() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        if not _enabled():
            logger.info("借券賣出餘額收集已停用")
            return False
        threading.Thread(target=_loop, name="hanstock-sbl-balance", daemon=True).start()
        _started = True
        return True
