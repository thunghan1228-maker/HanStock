"""最小阻力線・日線盤中提醒改在後端算（2026-12-08 使用者：兩台電腦的日線提醒不一樣——原本是每台網頁用自己拿到的即時價算，
網頁沒開的時候不算、比較晚開的少很多）。

做法跟網頁原本的 mrlDailyEvents 一模一樣（規則一個字都沒改），只是搬到後端、存起來：
  - 收盤後選股模型已經算好每檔的狀態、關鍵點、提醒線、均線、停損、20 天均量（stock_models.mrl_snapshot 的 live）
  - 盤中每 POLL_SECONDS 秒拿每檔現在的價格（最高、最低、量）去比，有事件就存進 mrl_daily_signals
  - 一檔一種訊號一天只記一次（PRIMARY KEY），重開機也不會重記；假突破／假跌破要今天先記過突破／跌破
  - 網頁 /api/hub/mrl-signals?tf=daily 讀這份，每台電腦看到的一樣

報價：後端本來就訂著逐筆的股票（族群股五百多檔）直接用，不花永豐的查詢額度；剩下的才問永豐 Snapshot（問不到再問證交所）。
同一份報價也分給翻轉直線盤中提醒（flip_live.py，add_quote_listener），不為它多問一次永豐（2026-12-12）。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from database import get_connection, initialize_database
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.mrl_daily_live")
TW_TZ = timezone(timedelta(hours=8))
POLL_SECONDS = 30               # 多久比一次（網頁原本跟著首頁報價 15 秒一次；後端 30 秒，永豐查詢額度省一半）
START, END = (9, 0), (13, 31)   # 盤中（13:30 收盤那筆也看得到）
MODEL_RELOAD_SECONDS = 600      # 選股模型那包多久重讀一次（收盤後才會變，不用每次讀）
TICK_MAX_AGE = 900              # 逐筆報價超過 15 分鐘沒更新就不信（冷門股可能真的沒成交，改問 Snapshot）
EMA_ALPHA = 2 / 101             # 日線百日 EMA
EXIT_BUF = 0.25                 # 出場：跌破／站上「均線 ± 0.25 ATR」
COLS = ["pos", "state", "prevClose", "keyUp", "keyDn", "ema", "atr", "slope", "stop", "emaBack", "above", "below", "watchUp", "watchDn", "volAvg20"]

_table_ready = False
_lock = threading.RLock()
_state: dict[str, Any] = {"running": False, "lastRun": None, "lastError": None}


# ------------------------------------------------------------------ 規則（跟網頁 mrlDailyEvents 一樣）

def _col(row: list[Any], name: str) -> Any:
    k = COLS.index(name)
    return row[k] if k < len(row) else None


def daily_events(row: list[Any], quote: dict[str, Any], seen: set[str], params: dict[str, Any] | None = None) -> list[tuple[str, float | None]]:
    """一檔的盤中事件：row＝選股模型 mrl.live 那一列、quote＝{price, high, low, volume(張)}、seen＝這檔今天已經記過的種類。
    回 [(種類, 關鍵點／均線)]，最多兩筆（趨勢翻轉 TB／TS 一筆＋其他一筆）。"""
    p = quote.get("price")
    if not row or not p or p <= 0:
        return []
    params = params or {}
    pos, st, pc, ku, kd, ema, atr = (_col(row, c) for c in ("pos", "state", "prevClose", "keyUp", "keyDn", "ema", "atr"))
    stop, ema_back, above, below = (_col(row, c) for c in ("stop", "emaBack", "above", "below"))
    wu = _col(row, "watchUp") if len(row) > COLS.index("watchUp") else ku   # 空手時的突破／跌破看提醒線；舊資料沒有就用關鍵點
    wd = _col(row, "watchDn") if len(row) > COLS.index("watchDn") else kd
    va = _col(row, "volAvg20")
    vol = quote.get("volume") or 0
    vol_ok_short = (not va) if (not va or not vol > 0) else vol >= 2 * va   # 日線空單要今天的量 ≥ 20 天均量 2 倍（量還沒到不算進場）
    high, low = quote.get("high") or 0, quote.get("low") or 0
    out: list[tuple[str, float | None]] = []
    # 趨勢剛翻轉：拿現價算今天收盤的均線、斜率、連續收在均線上／下幾根
    if ema and atr and ema_back is not None and above is not None:
        thr = params.get("slopeThr", 0.1)
        cf = params.get("confirm", 3) or 3
        e_t = ema + EMA_ALPHA * (p - ema)
        sl_t = (e_t - ema_back) / atr
        dir_t = 1 if sl_t > thr else -1 if sl_t < -thr else 0
        if dir_t == 1:
            st_t = "b" if ((above + 1) if p > e_t else 0) >= cf else "w"
        elif dir_t == -1:
            st_t = "d" if ((below + 1) if p < e_t else 0) >= cf else "w"
        else:
            st_t = "f"
        fk = "TB" if st_t == "b" and st != "b" else "TS" if st_t == "d" and st != "d" else None
        if fk and fk not in seen:
            out.append((fk, ku if fk == "TB" else kd))
    kind, ref = None, None
    if pos == 0 and st == "b" and ku and p > ku and pc <= ku:
        kind, ref = "LE", ku                       # 偏多＋突破關鍵點＝多單進場
    elif pos == 0 and st == "d" and kd and p < kd and pc >= kd and vol_ok_short:
        kind, ref = "SE", kd                       # 偏空＋跌破關鍵點＋放量＝空單進場
    elif pos == 0 and wu and p >= wu and pc < wu:
        kind, ref = "KU", wu                       # 空手時站上上方提醒線（等於也算）
    elif pos == 0 and wd and p <= wd and pc > wd:
        kind, ref = "KD", wd                       # 空手時跌破下方提醒線（等於也算）
    elif pos == 0 and wu and p < wu and "KU" in seen:
        kind, ref = "FU", wu                       # 今天突破過、又跌回去＝假突破
    elif pos == 0 and wd and p > wd and "KD" in seen:
        kind, ref = "FD", wd                       # 今天跌破過、又站回去＝假跌破
    elif pos == 0 and wu and pc < wu and p < wu and high >= wu:
        kind, ref = "HU", wu                       # 最高價碰到上方提醒線、現價還在下面
    elif pos == 0 and wd and pc > wd and p > wd and low > 0 and low <= wd:
        kind, ref = "HD", wd                       # 最低價碰到下方提醒線、現價還在上面
    elif pos == 1 and ema and atr:
        e = ema + EMA_ALPHA * (p - ema)
        if stop and p < stop:
            kind, ref = "LX", stop                 # 多單：跌破停損（最近 15 天最低點）
        elif p < e - EXIT_BUF * atr:
            kind, ref = "LX", e                    # 多單：跌破均線
    elif pos == -1 and ema and atr:
        e = ema + EMA_ALPHA * (p - ema)
        if stop and p > stop:
            kind, ref = "SX", stop
        elif p > e + EXIT_BUF * atr:
            kind, ref = "SX", e
    if kind and kind not in seen:
        out.append((kind, ref))
    return out


# ------------------------------------------------------------------ 存、讀

def _schema() -> None:
    global _table_ready
    if _table_ready:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS mrl_daily_signals (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL, ts INTEGER NOT NULL,
                price REAL NOT NULL, ref REAL, name TEXT, created_at TEXT,
                PRIMARY KEY (trade_date, code, kind)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_mrl_daily_date ON mrl_daily_signals (trade_date, ts)")
    _table_ready = True


def save_signals(rows: Iterable[dict[str, Any]]) -> int:
    _schema()
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    data = [(r["tradeDate"], r["code"], r["kind"], int(r["ts"]), float(r["price"]), r.get("ref"), r.get("name", ""), now) for r in rows]
    if not data:
        return 0
    with get_connection() as connection:
        cursor = connection.executemany(
            "INSERT OR IGNORE INTO mrl_daily_signals (trade_date, code, kind, ts, price, ref, name, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", data)
        return int(cursor.rowcount or 0)


def seen_today(trade_date: str) -> dict[str, set[str]]:
    """今天已經記過的：{代號: {種類}}。"""
    _schema()
    out: dict[str, set[str]] = {}
    with get_connection() as connection:
        for r in connection.execute("SELECT code, kind FROM mrl_daily_signals WHERE trade_date = ?", (trade_date,)):
            out.setdefault(str(r["code"]), set()).add(str(r["kind"]))
    return out


def load_signals(trade_date: str, limit: int = 2000) -> list[dict[str, Any]]:
    """跟 5 分K 那份同一個樣子（barTs＝看到的時間、key＝關鍵點／均線），新的在前。"""
    from mrl_intraday import KIND_NAMES, _db_name

    _schema()
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT code, kind, ts, price, ref, name FROM mrl_daily_signals WHERE trade_date = ? ORDER BY ts DESC, code LIMIT ?",
            (str(trade_date)[:10], int(limit))).fetchall()
    return [{"code": r["code"], "kind": r["kind"], "label": KIND_NAMES.get(r["kind"], r["kind"]), "barTs": int(r["ts"]), "price": r["price"], "ema": None,
             "key": r["ref"], "name": r["name"] if r["name"] and r["name"] != r["code"] else (_db_name(r["code"]) or r["code"]), "groupName": ""} for r in rows]


def prune(keep_days: int = 10) -> int:
    _schema()
    cutoff = (datetime.now(TW_TZ).date() - timedelta(days=keep_days)).isoformat()
    with get_connection() as connection:
        return int(connection.execute("DELETE FROM mrl_daily_signals WHERE trade_date < ?", (cutoff,)).rowcount or 0)


# ------------------------------------------------------------------ 報價

def _tick_quotes(codes: list[str], day: str) -> dict[str, dict[str, Any]]:
    """後端本來就訂著逐筆的股票：{代號: {price, high, low, volume(張)}}。今天的、夠新的才算。"""
    try:
        from quote_service import get_quote_service

        ticks = get_quote_service().get_stock_quotes(codes)
    except Exception:  # noqa: BLE001
        logger.warning("日線盤中提醒：讀逐筆報價失敗", exc_info=True)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for code, t in ticks.items():
        if not t or t.get("simtrade") or t.get("intraday_odd"):
            continue
        age = t.get("quote_age_seconds")
        tt = str(t.get("tick_time") or t.get("received_at") or "")
        if (age is not None and age > TICK_MAX_AGE) or (tt[:10] and tt[:10] != day):
            continue
        price = t.get("close")
        if not price or price <= 0:
            continue
        chg = t.get("price_chg")
        ref = price - chg if chg is not None and price - chg > 0 else None   # 參考價＝現價−漲跌（翻轉直線用來認除權息日）
        out[code] = {"price": price, "high": t.get("high") or price, "low": t.get("low") or price, "volume": t.get("total_volume") or 0,
                     "open": t.get("open") or price, "ref": ref}
    return out


def _snapshot_quotes(codes: list[str], day: str) -> dict[str, dict[str, Any]]:
    """沒訂逐筆的：永豐 Snapshot（問不到再問證交所），只收今天的K棒。"""
    if not codes:
        return {}
    try:
        import grail_radar
        from pick_list_preview import live_quotes

        listed = grail_radar._universe()
        universe = {c: listed.get(c, {"name": c, "market": "TSE"}) for c in codes}
        bars = live_quotes(universe, day=day)
    except Exception:  # noqa: BLE001
        logger.warning("日線盤中提醒：問 Snapshot／證交所失敗", exc_info=True)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for code, b in (bars or {}).items():
        if not isinstance(b, dict) or (b.get("date") and b.get("date") != day) or not b.get("close"):
            continue
        out[code] = {"price": b["close"], "high": b.get("high") or b["close"], "low": b.get("low") or b["close"], "volume": b.get("volume") or 0,
                     "open": b.get("open") or b["close"], "ref": b.get("prevClose"), **({"mid": b["mid"]} if b.get("mid") else {})}
    return out


def live_quotes(codes: list[str], day: str) -> dict[str, dict[str, Any]]:
    quotes = _tick_quotes(codes, day)
    quotes.update(_snapshot_quotes([c for c in codes if c not in quotes], day))
    return quotes


# ------------------------------------------------------------------ 一輪

_model: dict[str, Any] = {"at": 0.0, "mrl": None}
# 每輪拿到的報價分給別的盤中引擎用（翻轉直線 flip_live.py，2026-12-12）：同一份報價、不多問永豐一次。
# 收到的是 (交易日, 現在, {代號: {price, high, low, volume(張), open, ref, mid（價格是估的才有：[委買, 委賣]）}})，不要改它；出錯不影響最小阻力線這一輪。
# listener 是在這裡的執行緒同步叫的：只把報價交出去、叫醒自己的執行緒（翻轉直線就是這樣），不要在這裡算或寫資料庫，免得拖慢這一輪的提醒。
_quote_listeners: list[Callable[[str, datetime, dict[str, dict[str, Any]]], None]] = []


def add_quote_listener(fn: Callable[[str, datetime, dict[str, dict[str, Any]]], None]) -> None:
    with _lock:
        if fn not in _quote_listeners:
            _quote_listeners.append(fn)


def remove_quote_listener(fn: Callable[[str, datetime, dict[str, dict[str, Any]]], None]) -> None:
    with _lock:
        if fn in _quote_listeners:
            _quote_listeners.remove(fn)


def _mrl_block() -> dict[str, Any] | None:
    if _model["mrl"] is None or time.monotonic() - _model["at"] > MODEL_RELOAD_SECONDS:
        from stock_models import cached

        payload = cached() or {}
        mrl = payload.get("mrl") if isinstance(payload, dict) else None
        _model.update({"at": time.monotonic(), "mrl": mrl if isinstance(mrl, dict) and mrl.get("live") else None})
    return _model["mrl"]


def run_once(now: datetime | None = None, *, quotes: Callable[[list[str], str], dict[str, dict[str, Any]]] | None = None,
             mrl: dict[str, Any] | None = None, persist: bool = True) -> list[dict[str, Any]]:
    """比一輪，回這一輪新記的事件。quotes／mrl 是給測試換掉的。"""
    now = now or datetime.now(TW_TZ)
    day = now.strftime("%Y-%m-%d")
    mrl = mrl if mrl is not None else _mrl_block()
    if not mrl or not mrl.get("live") or str(mrl.get("asOf") or "") >= day:   # 今天收盤後重算過（asOf＝今天）就不用再比
        return []
    live = mrl["live"]
    codes = sorted(live)
    got = (quotes or live_quotes)(codes, day)
    with _lock:
        listeners = list(_quote_listeners)
    for fn in listeners:
        try:
            fn(day, now, got)
        except Exception:  # noqa: BLE001
            logger.exception("盤中報價分給翻轉直線時出錯")
    seen = seen_today(day) if persist else {}
    params = mrl.get("params") or {}
    ts = int(now.timestamp() * 1000)
    from mrl_intraday import _db_name

    rows: list[dict[str, Any]] = []
    for code in codes:
        q = got.get(code)
        if not q:
            continue
        for kind, ref in daily_events(live[code], q, seen.get(code, set()), params):
            rows.append({"tradeDate": day, "code": code, "kind": kind, "ts": ts, "price": round(float(q["price"]), 2),
                         "ref": round(float(ref), 2) if ref else None, "name": _db_name(code) if persist else ""})
    if rows and persist:
        save_signals(rows)
    return rows


def _in_window(clock: datetime) -> bool:
    m = clock.hour * 60 + clock.minute
    return START[0] * 60 + START[1] <= m < END[0] * 60 + END[1]


def _loop() -> None:
    pruned = ""
    while True:
        try:
            now = datetime.now(TW_TZ)
            if is_trading_day(now) and _in_window(now):
                if pruned != now.strftime("%Y-%m-%d"):
                    pruned = now.strftime("%Y-%m-%d")
                    prune()
                started = time.monotonic()
                rows = run_once(now)
                with _lock:
                    _state["lastRun"] = {"at": now.isoformat(timespec="seconds"), "new": len(rows), "seconds": round(time.monotonic() - started, 1)}
        except Exception as exc:  # noqa: BLE001
            logger.exception("日線盤中提醒這一輪出錯")
            with _lock:
                _state["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        time.sleep(POLL_SECONDS)


def start_mrl_daily_live_collector() -> bool:
    with _lock:
        if _state["running"]:
            return False
        _state["running"] = True
    threading.Thread(target=_loop, name="mrl-daily-live", daemon=True).start()
    return True


def status() -> dict[str, Any]:
    with _lock:
        return dict(_state)
