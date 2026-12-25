"""連次、連量、買賣盤竭盡（2026-12-24 使用者：選股頁名單多列「連次連量」，再加買盤竭盡、賣盤竭盡兩組）。

只看後端本來就訂著的逐筆（約 780 檔），不多問永豐：
  - 連次＝到現在為止連續幾筆都是同一邊（外盤成交＝買、內盤成交＝賣）；連量＝這幾筆合計幾張。分不出內外盤的那筆：歸零重數。
  - 亮燈：連次 ≥ 10 而且連量金額 ≥ 1,000 萬＝亮燈（買＝紅燈、賣＝綠燈）；只有金額夠、次數不夠＝只亮「量」。
  - 竭盡＝亮著的燈熄了（出現反方向的一筆；分不出內外盤的那筆只歸零、不算竭盡，因為看不出是哪一邊接手）：紅燈熄＝買盤竭盡（偏空）、綠燈熄＝賣盤竭盡（偏多）。
  - 成交在漲停價、跌停價的那幾筆：歸零、不亮燈（鎖住的時候內外盤沒有意義，打開那一刻不能當成竭盡）；只看 09:00～13:25 的逐筆交易，13:30 收盤撮合那一筆不算。
  - 斷線漏掉幾筆的（總量跳過）：從接上那一筆重新數。
重開機以後先列關機前存的連次連量，有新的成交就從那一筆重新數；當天已經記下的竭盡從資料庫讀回來。

每一次竭盡都存起來（tick_exhausts），並記下 5、15、30 分鐘後的價位，累積約兩週後拿來算勝率——在那之前不知道準不準，不是買賣訊號。
盤中每 3 分鐘存一份每檔最後的連次連量（tick_runs_last，只寫有變的）：選股頁切前一天、重開機時用。
給網頁：/api/hub/tick-runs、/api/hub/tick-runs/events（persistent_app.py）。
"""

from __future__ import annotations

import heapq
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from database import get_connection, initialize_database

logger = logging.getLogger("hanstock.tick_runs")
TW_TZ = timezone(timedelta(hours=8))
MIN_COUNT = 10                     # 亮燈：連續幾筆
MIN_AMOUNT = 10_000_000            # 亮燈：這幾筆合計多少錢（元）
AFTER_MINUTES = (5, 15, 30)        # 竭盡之後幾分鐘的價位要記下來
FLUSH_SECONDS = 10
KEEP_DAYS = 45
DAY_MS = 86_400_000
TZ_MS = 8 * 3_600_000
CLOSE_MINUTE = 13 * 60 + 35        # 30 分鐘後超過收盤的：記收盤價（收盤撮合最晚 13:34 還會到）
SAVE_LAST_SECONDS = 180            # 每檔最後的連次連量多久存一次
LATE_PRICE_MS = 60_000             # 重開機後還沒有新成交：到期的價位最多等這麼久
FIELDS = ["code", "side", "n", "lots", "amt", "lit", "price", "time", "xSide", "xTime", "xPrice", "xn", "xLots", "xAmt", "xBuy", "xSell"]
NOTE = ("side＝1 連續外盤（買）／−1 連續內盤（賣）、n＝連次、lots＝連量（張）、amt＝連量金額（萬）、lit＝2 亮燈（10 筆以上而且 1,000 萬以上）／1 只有金額夠／0 沒亮；"
        "x 開頭＝今天最後一次竭盡：xSide＝1 買盤竭盡（紅燈熄，偏空）／−1 賣盤竭盡（綠燈熄，偏多）、xPrice＝熄燈那一筆的成交價、xBuy／xSell＝今天買盤、賣盤各竭盡幾次。"
        "漲停價、跌停價的成交和收盤撮合不算。還沒有勝率，不是買賣訊號。")

_table_ready = False


def enabled() -> bool:
    return os.getenv("HANSTOCK_TICK_RUNS_ENABLED", "1").strip().lower() not in ("0", "false", "off", "no")


def _day_text(day_no: int) -> str:
    return (datetime(1970, 1, 1) + timedelta(days=day_no)).strftime("%Y-%m-%d")


def _clock(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, TW_TZ).strftime("%H:%M:%S")


def lit(count: int, amount: float) -> int:
    """2＝亮燈、1＝只有金額夠、0＝沒亮。"""
    return 0 if amount < MIN_AMOUNT else 2 if count >= MIN_COUNT else 1


class _Run:
    """一檔現在的狀態。"""
    __slots__ = ("side", "n", "lots", "amount", "run_ts", "price", "ts", "ref", "up", "down", "total", "old", "open")

    def __init__(self) -> None:
        self.side = self.n = self.lots = self.run_ts = self.ts = self.total = 0
        self.amount = self.price = 0.0
        self.ref = self.up = self.down = None              # 今天的參考價、漲停價、跌停價
        self.open = None                                   # 今天的開盤價（逐筆本來就帶著）
        self.old = False                                   # 重開機讀回來的：只拿來列，下一筆成交重新數

    def clear(self) -> None:
        self.side = self.n = self.lots = self.run_ts = 0
        self.amount = 0.0

    def saved(self) -> tuple:
        return self.side, self.n, self.lots, self.amount, self.price, self.run_ts


class RunMonitor:
    def __init__(self, recording: bool = True) -> None:
        self.recording = recording                         # 有沒有執行緒在存（沒開就不記，免得一直堆在記憶體）
        self.restored = False                              # 今天已經存的讀回來了沒
        self._lock = threading.Lock()
        self._day = 0                                      # 台北日序號
        self._runs: dict[str, _Run] = {}
        self._last: dict[str, list[Any]] = {}              # 代號 → [xSide, ts, price, n, lots, amount, 買盤竭盡次數, 賣盤竭盡次數]
        self._new: list[dict[str, Any]] = []               # 還沒寫進資料庫的竭盡
        self._due: list[tuple[int, int, int, str, int]] = []   # (到期時間, 流水號, 第幾個價位, 代號, 竭盡時間)
        self._after: list[tuple[str, int, float, str, int]] = []   # 到時間、價位抓好了還沒寫的：(哪天, 第幾個價位, 價, 代號, 竭盡時間)
        self._seq = 0
        self._saved: dict[str, tuple] = {}                 # 上一次存的每檔連次連量（沒變的不重寫）
        self._saved_ms = 0
        self.trades = self.gaps = 0

    # ---------------------------------------------------------------- 逐筆（在報價執行緒裡，只做加減，不碰資料庫）

    def on_trade(self, code: str, side: str, price: float, lots: int, total_volume: int, ts_ms: int, tick: dict[str, Any], closing: bool = False) -> None:
        """一筆正式成交（試撮、零股、盤前盤後不要送進來）。closing＝13:30 收盤撮合：只更新價位和總量。"""
        day = (ts_ms + TZ_MS) // DAY_MS
        with self._lock:
            if day != self._day:
                if day < self._day:
                    return
                self._reset(day)
            r = self._runs.get(code)
            if r is None:
                r = self._runs[code] = _Run()
            if total_volume and total_volume <= r.total:   # 斷線重連補送的舊筆：不重複數
                return
            gap = bool(total_volume and r.total and total_volume - lots > r.total)   # 中間漏了幾筆
            if total_volume:
                r.total = total_volume
            else:
                r.total += lots
            self.trades += 1
            r.price, r.ts = price, ts_ms
            if r.ref is None:
                self._limits(r, price, tick)
            if r.open is None:
                r.open = tick.get("open") or None
            if closing or lots <= 0:
                return
            if gap or r.old:
                self.gaps += gap
                r.old = False
                r.clear()
            sign = 1 if side == "buy" else -1 if side == "sell" else 0
            if not sign or self._locked(r, price):
                r.clear()
                return
            if sign == r.side:
                r.n += 1
                r.lots += lots
                r.amount += price * lots * 1000
                r.run_ts = ts_ms
                return
            if r.side and lit(r.n, r.amount) == 2:
                self._exhaust(code, r, price, ts_ms)
            r.side, r.n, r.lots, r.amount, r.run_ts = sign, 1, lots, price * lots * 1000, ts_ms

    @staticmethod
    def _limits(r: _Run, price: float, tick: dict[str, Any]) -> None:
        chg = tick.get("price_chg")
        if chg is None:
            return
        ref = round(price - float(chg), 2)
        if ref > 0:
            from session_close import limit_prices

            r.ref = ref
            r.up, r.down = limit_prices(ref)

    @staticmethod
    def _locked(r: _Run, price: float) -> bool:
        return r.up is not None and (price >= r.up - 1e-6 or price <= r.down + 1e-6)

    def _exhaust(self, code: str, r: _Run, price: float, ts_ms: int) -> None:
        old = self._last.get(code)
        buys, sells = (old[6], old[7]) if old else (0, 0)
        self._last[code] = [r.side, ts_ms, price, r.n, r.lots, r.amount, buys + (r.side > 0), sells + (r.side < 0)]
        if not self.recording:
            return
        self._new.append({"day": _day_text(self._day), "code": code, "ts": ts_ms, "side": r.side, "price": price, "n": r.n, "lots": r.lots, "amount": r.amount})
        self._wait(code, ts_ms, ts_ms)

    def _wait(self, code: str, ts_ms: int, after_ms: int) -> None:
        """這一次竭盡之後的幾個價位排進等候（after_ms 以前就該記的不排：那時候沒看到價）。"""
        close = self._day * DAY_MS - TZ_MS + CLOSE_MINUTE * 60_000
        for k, minutes in enumerate(AFTER_MINUTES):
            due = min(ts_ms + minutes * 60_000, close)
            if due >= after_ms:
                self._seq += 1
                heapq.heappush(self._due, (due, self._seq, k, code, ts_ms))

    def _reset(self, day: int) -> None:
        self._day = day
        self._runs.clear()
        self._last.clear()
        self._due.clear()
        self._saved.clear()

    # ---------------------------------------------------------------- 讀

    def day(self) -> str | None:
        with self._lock:
            return _day_text(self._day) if self._day and self._runs else None

    def quotes(self, day: str) -> dict[str, dict[str, Any]]:
        """day 那天每一檔最後一筆正式成交：{代號: {price, ref, open, volume(張), src}}。"""
        with self._lock:
            if not self._day or _day_text(self._day) != day:
                return {}
            return {code: {"price": r.price, "ref": r.ref, "open": r.open, "volume": float(r.total), "src": "t"} for code, r in self._runs.items() if r.price > 0 and r.total > 0}

    def rows(self) -> tuple[str | None, list[list[Any]]]:
        with self._lock:
            if not self._day:
                return None, []
            runs = [(c, r.side, r.n, r.lots, r.amount, r.price, r.run_ts) for c, r in self._runs.items()]
            last = {c: tuple(x) for c, x in self._last.items()}
            day = _day_text(self._day)
        have = {x[0] for x in runs}
        runs += [(c, 0, 0, 0, 0.0, None, 0) for c in last if c not in have]   # 重開機以後還沒有成交、但今天竭盡過的
        return day, [_row(*x, last.get(x[0])) for x in sorted(runs)]

    # ---------------------------------------------------------------- 寫（自己的執行緒）

    def restore(self, day: str) -> int:
        """重開機：今天已經記下的竭盡、關機前存的連次連量讀回來。讀不到會丟例外（_round 下一輪再試）；讀回來以前不要 flush，不然次數會重複算。"""
        day_no = (datetime.strptime(day, "%Y-%m-%d") - datetime(1970, 1, 1)).days
        now_ms = int(time.time() * 1000)
        _schema()
        with get_connection() as connection:
            rows = connection.execute("SELECT code, ts, side, price, n, lots, amount FROM tick_exhausts WHERE trade_date = ? ORDER BY ts", (day,)).fetchall()
            runs = connection.execute("SELECT * FROM tick_runs_last WHERE trade_date = ?", (day,)).fetchall()
        with self._lock:
            self.restored = True
            if self._day > day_no or not (rows or runs):
                return 0
            if self._day < day_no:
                self._reset(day_no)
            for x in runs:
                if x["code"] not in self._runs:
                    r = self._runs[x["code"]] = _Run()
                    r.side, r.n, r.lots, r.amount, r.price, r.run_ts = x["side"], x["n"], x["lots"], x["amount"], x["price"] or 0.0, x["ts"] or 0
                    r.old = True
                    self._saved[x["code"]] = r.saved()
            fresh = self._last
            self._last = {}
            for r in rows:
                old = self._last.get(r["code"])
                b, s = (old[6], old[7]) if old else (0, 0)
                self._last[r["code"]] = [r["side"], r["ts"], r["price"], r["n"], r["lots"], r["amount"], b + (r["side"] > 0), s + (r["side"] < 0)]
                self._wait(r["code"], r["ts"], now_ms)
            for code, x in fresh.items():                  # 讀的這段時間裡新發生的接在後面
                old = self._last.get(code)
                self._last[code] = [*x[:6], x[6] + (old[6] if old else 0), x[7] + (old[7] if old else 0)]
        return len(rows)

    def flush(self, now_ms: int | None = None, final: bool = False) -> dict[str, int]:
        """新的竭盡寫進資料庫、到時間的價位補上；每 3 分鐘（final＝關機前馬上）存每檔最後的連次連量。"""
        now_ms = now_ms or int(time.time() * 1000)
        with self._lock:
            new, self._new = self._new, []
            after, self._after = self._after, []
            day, late = _day_text(self._day) if self._day else "", []
            while self._due and self._due[0][0] <= now_ms:
                item = heapq.heappop(self._due)
                due, _seq, k, code, ts = item
                r = self._runs.get(code)
                if r is not None and r.ts and r.price > 0:
                    after.append((day, k, r.price, code, ts))
                elif now_ms - due <= LATE_PRICE_MS:        # 剛重開機、這檔還沒有新的成交：等一下
                    late.append(item)
            for item in late:
                heapq.heappush(self._due, item)
            last = {}
            if final or now_ms - self._saved_ms >= SAVE_LAST_SECONDS * 1000:
                last = {c: r.saved() for c, r in self._runs.items() if r.price > 0 and r.saved() != self._saved.get(c)}
        if not (new or after or last):
            return {"new": 0, "after": 0, "last": 0}
        try:
            _schema()
            with get_connection() as connection:
                connection.executemany(
                    "INSERT OR IGNORE INTO tick_exhausts (trade_date, code, ts, side, price, n, lots, amount) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(x["day"], x["code"], x["ts"], x["side"], x["price"], x["n"], x["lots"], x["amount"]) for x in new])
                for k, minutes in enumerate(AFTER_MINUTES):
                    connection.executemany(f"UPDATE tick_exhausts SET p{minutes} = ? WHERE trade_date = ? AND code = ? AND ts = ?",
                                           [(price, d, code, ts) for d, kk, price, code, ts in after if kk == k])
                connection.executemany(
                    "INSERT OR REPLACE INTO tick_runs_last (trade_date, code, side, n, lots, amount, price, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(day, c, *x) for c, x in last.items()])
        except Exception:
            with self._lock:                               # 寫不進去：新的、抓好的價位都放回去，下一輪再寫
                self._new = new + self._new
                self._after = after + self._after
            raise
        if last:
            with self._lock:
                self._saved_ms = now_ms
                if _day_text(self._day) == day:
                    self._saved.update(last)
        return {"new": len(new), "after": len(after), "last": len(last)}


def _row(code: str, side: int, n: int, lots: int, amount: float, price: float | None, ts: int, x: Iterable[Any] | None) -> list[Any]:
    out = [code, side, n, lots, int(round(amount / 1e4)), lit(n, amount), price, _clock(ts) if ts else None]
    if not x:
        return out + [0, None, None, 0, 0, 0, 0, 0]
    xs, xts, xp, xn, xl, xa, buys, sells = x
    return out + [xs, _clock(xts), xp, xn, xl, int(round(xa / 1e4)), buys, sells]


# ------------------------------------------------------------------ 資料表

def _schema() -> None:
    global _table_ready
    if _table_ready:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS tick_exhausts (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, ts INTEGER NOT NULL, side INTEGER NOT NULL,
                price REAL NOT NULL, n INTEGER NOT NULL, lots INTEGER NOT NULL, amount REAL NOT NULL,
                p5 REAL, p15 REAL, p30 REAL,
                PRIMARY KEY (trade_date, code, ts)
            ) WITHOUT ROWID"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS tick_runs_last (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, side INTEGER NOT NULL, n INTEGER NOT NULL, lots INTEGER NOT NULL,
                amount REAL NOT NULL, price REAL, ts INTEGER,
                PRIMARY KEY (trade_date, code)
            ) WITHOUT ROWID"""
        )
    _table_ready = True


def prune(keep_days: int = KEEP_DAYS, today: str | None = None) -> int:
    _schema()
    base = datetime.strptime(today, "%Y-%m-%d") if today else datetime.now(TW_TZ)
    cutoff = (base - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    with get_connection() as connection:
        n = int(connection.execute("DELETE FROM tick_exhausts WHERE trade_date < ?", (cutoff,)).rowcount or 0)
        connection.execute("DELETE FROM tick_runs_last WHERE trade_date < ?", (cutoff,))
    return n


def _saved_rows(day: str) -> list[list[Any]]:
    """那天存下來的：每檔最後的連次連量＋最後一次竭盡。"""
    _schema()
    with get_connection() as connection:
        runs = {r["code"]: (r["side"], r["n"], r["lots"], r["amount"], r["price"], r["ts"] or 0)
                for r in connection.execute("SELECT * FROM tick_runs_last WHERE trade_date = ?", (day,))}
        last: dict[str, list[Any]] = {}
        for r in connection.execute("SELECT code, ts, side, price, n, lots, amount FROM tick_exhausts WHERE trade_date = ? ORDER BY code, ts", (day,)):
            old = last.get(r["code"])
            b, s = (old[6], old[7]) if old else (0, 0)
            last[r["code"]] = [r["side"], r["ts"], r["price"], r["n"], r["lots"], r["amount"], b + (r["side"] > 0), s + (r["side"] < 0)]
    return [_row(code, *runs.get(code, (0, 0, 0, 0.0, None, 0)), last.get(code)) for code in sorted(set(runs) | set(last))]


def _saved_days(limit: int = 5) -> list[str]:
    _schema()
    with get_connection() as connection:
        return [r[0] for r in connection.execute("SELECT DISTINCT trade_date FROM tick_exhausts ORDER BY trade_date DESC LIMIT ?", (limit,))]


# ------------------------------------------------------------------ 給主程式、網頁

monitor = RunMonitor(recording=False)                      # start_tick_runs_collector 打開才開始記
_started = False
_status: dict[str, Any] = {"running": False, "lastFlush": None, "lastError": None}
_past_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def quotes(day: str) -> dict[str, dict[str, Any]]:
    return monitor.quotes(day)


def _round() -> None:
    if not monitor.restored:
        monitor.restore(datetime.now(TW_TZ).strftime("%Y-%m-%d"))
    monitor.flush()


def flush_on_exit() -> None:
    """關機、部署前：還沒寫的竭盡、每檔最後的連次連量先存起來。"""
    if _started:
        monitor.flush(final=True)


def _loop() -> None:
    pruned = None
    while True:
        try:
            _round()
            _status.update({"lastFlush": datetime.now(TW_TZ).isoformat(timespec="seconds"), "lastError": None})
            if datetime.now(TW_TZ).date() != pruned:
                pruned = datetime.now(TW_TZ).date()
                prune()
        except Exception as exc:  # noqa: BLE001
            logger.exception("連次連量：資料庫讀寫失敗，下一輪再試")
            _status["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        time.sleep(FLUSH_SECONDS)


def start_tick_runs_collector() -> bool:
    global _started
    if _started or not enabled():
        return False
    _started = monitor.recording = True
    _status["running"] = True
    threading.Thread(target=_loop, name="tick-runs", daemon=True).start()
    return True


def payload(date: str | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """GET /api/hub/tick-runs。不給 date＝最新的（今天有成交就是今天；還沒開盤、剛重開機＝資料庫裡最近的一天）。那天沒有存＝status none。"""
    base = {"fields": FIELDS, "note": NOTE, "minCount": MIN_COUNT, "minAmount": MIN_AMOUNT}
    if not enabled():
        return {"status": "off", "date": None, "count": 0, "rows": [], **base}
    day = monitor.day()
    if day and date in (None, day):
        d, rows = monitor.rows()
        now = now or datetime.now(TW_TZ)
        live = d == now.strftime("%Y-%m-%d")               # 半夜到隔天第一筆成交以前，手上還是昨天的：不是即時，也不能拿現在幾點當它的時間
        return {"status": "ok", "date": d, "live": live, "asOf": now.strftime("%H:%M:%S") if live else None, "count": len(rows), "rows": rows, **base}
    want = date or next(iter(_saved_days(1)), None)
    if not want:
        return {"status": "none", "date": date, "count": 0, "rows": [], **base}
    hit = _past_cache.get(want)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    rows = _saved_rows(want)
    out = {"status": "ok" if rows else "none", "date": want, "live": False, "asOf": None, "count": len(rows), "rows": rows, **base}
    if len(_past_cache) > 8:
        _past_cache.clear()
    _past_cache[want] = (time.monotonic(), out)
    return out


EVENT_FIELDS = ["code", "ts", "side", "price", "n", "lots", "amount", "p5", "p15", "p30"]


def events_payload(date: str | None = None, code: str | None = None, limit: int = 50_000) -> dict[str, Any]:
    """GET /api/hub/tick-runs/events：那一天的每一次竭盡（算勝率用；最多 limit 筆，照時間）。"""
    _schema()
    days = _saved_days(60)
    want = date or (days[0] if days else None)
    where, args = "trade_date = ?", [want]
    if code:
        where, args = where + " AND code = ?", [want, code]
    with get_connection() as connection:
        rows = [list(r) for r in connection.execute(f"SELECT {', '.join(EVENT_FIELDS)} FROM tick_exhausts WHERE {where} ORDER BY ts, code LIMIT ?", (*args, limit))]
    return {"status": "ok" if rows else "none", "date": want, "days": days, "count": len(rows), "fields": EVENT_FIELDS, "rows": rows}


def status() -> dict[str, Any]:
    day, rows = monitor.rows()
    return {**_status, "enabled": enabled(), "date": day, "codes": len(rows), "trades": monitor.trades, "gaps": monitor.gaps,
            "buyExhausts": sum(r[14] for r in rows), "sellExhausts": sum(r[15] for r in rows)}
