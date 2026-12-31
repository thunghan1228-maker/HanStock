"""盤中選股跳窗：四種名單「今天幾點第一次符合」（2026-12-31 使用者：資金關注焦點、大量換手高危、兩種紅線盤中都沒看到跳出來）。

以前是網頁自己比：打開（重新整理）時已經符合的只能默默記住、跳出來 5 分鐘就不見，一天各只有兩三檔，很容易錯過。改成這裡記、網頁只畫：
  - f＝資金關注焦點、h＝大量換手高危：規則跟網頁 bndDefs 那兩條一模一樣（改門檻要兩邊一起改），見 judge()。
  - u＝紅線・首次天燈（flip_live 的 firstUp）、v＝紅線・長線翻多（flipUp）：今天盤中出現過的，加同一個「量夠不夠」；ETF 不列（band_board 沒有的代號就不列）。
  - 同一檔同一種一天一筆：第一次符合的時間、那時的價不再變；掉出去的留著、on＝0，回來又是 1。
  - late＝1：這一檔第一次看得到（重新啟動、證交所報價晚到、中間斷了一段）就已經符合，真正的時間更早。
盤中（09:00～13:35）每 10 秒一輪；之後到 17:30 每 5 分鐘用官方日K把當天的列再對一次（只改 on 和最後的值，不再新增）；其他時間什麼都不做。

資料只用手上有的：band_board（位階那份：盤中的價、量、前一天的量和漲跌）、fundamentals_daily 的發行股數（每個代號一天讀一次）、flip_live 存的紅線；
最小阻力線每 30 秒那份共用報價（add_quote_listener）比較新的話先用它的價、量。**不問永豐、不多連外。**
給網頁：/api/hub/pick-pops（persistent_app.py）。只是提醒，不是買賣訊號。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Callable, Iterable

from database import get_connection, initialize_database
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.pick_pops")
TW_TZ = timezone(timedelta(hours=8))
OPEN, CLOSE, CHECK_END = dt_time(9, 0), dt_time(13, 35), dt_time(17, 30)
ON_TIME = dt_time(9, 2)            # 這個時間以前就開始看的：第一輪符合的時間就是真的
ROUND_SECONDS = 10
IDLE_SECONDS = 30
CHECK_SECONDS = 300                # 收盤後多久對一次官方日K
GAP_SECONDS = 120                  # 中間斷了這麼久才又看到的，跟重新啟動一樣算 late
SAVE_SECONDS = 180                 # 現價、量那些最後值多久存一次
SHARES_RETRY_SECONDS = 300
SHARED_MAX_AGE = 90                # 共用報價超過幾秒就不用
KEEP_DAYS = 45
MIN_TURN, MIN_LOTS = 10.0, 500     # 週轉率 %、張數
FLIP_KINDS = {"firstUp": "u", "flipUp": "v"}
FLIP_ON = ("live", "confirmed")    # 盤中還在、收盤確認還在
FIELDS = ["code", "name", "kind", "time", "late", "price", "on", "now", "chg", "vol", "turn", "vol1", "chg1"]
NOTE = ("kind＝f 資金關注焦點／h 大量換手高危／u 紅線・首次天燈／v 紅線・長線翻多；time＝今天第一次符合的時間、price＝那時的價、late＝1：開始看的時候就已經符合（真正的時間更早）；"
        "on＝1 現在還符合、0 現在不符合了；now、chg、vol（張）、turn（週轉率%）、vol1（前一天量）、chg1（前一天漲跌%）＝現在的，收盤後是最後的。只是提醒，不是買賣訊號。")

_table_ready = False


def enabled() -> bool:
    return os.getenv("HANSTOCK_PICK_POPS_ENABLED", "1").strip().lower() not in ("0", "false", "off", "no")


def _now() -> datetime:
    return datetime.now(TW_TZ)


def _in_session(now: datetime) -> bool:
    return is_trading_day(now.date()) and OPEN <= now.time().replace(tzinfo=None) < CLOSE


# ------------------------------------------------------------------ 規則

def lots_of(shares: float | None) -> int:
    """發行股數 → 發行張數（四捨五入，跟網頁一樣）。"""
    return int(shares / 1000 + 0.5) if shares and shares > 0 else 0


def turnover(vol: float | None, lots: int) -> float | None:
    return vol / lots * 100 if vol and lots > 0 else None


def enough(vol: float | None, av: float | None, session: bool) -> bool:
    """量夠不夠：500 張以上；盤中量還沒走完，平常（20 日均量）就有 500 張的也算。"""
    return bool(vol and vol > 0 and (vol >= MIN_LOTS or (session and av is not None and av >= MIN_LOTS)))


def judge(r: dict[str, Any], lots: int, session: bool) -> str:
    """一檔符合哪幾種："" ／"f"／"h"（兩種不會同時成立：前一天漲跌的門檻不重疊）。"""
    x = turnover(r["vol"], lots)
    if x is None or x < MIN_TURN or r["oc"] is None or r["chg1"] is None or not enough(r["vol"], r["av"], session):
        return ""
    if r["vol1"] and r["vol1"] > 0 and r["vol"] >= 2 * r["vol1"] and r["oc"] >= 2 and r["chg1"] < 5:
        return "f"
    if (r["chg1"] >= 8.5 and r["oc"] < 1.5) or (r["chg1"] >= 5 and r["chg"] is not None and r["chg"] <= -9.5):
        return "h"
    return ""


def fresher(r: dict[str, Any], q: dict[str, Any] | None) -> dict[str, Any]:
    """共用報價的量比較多＝比較新：用它的價、量重算漲跌和 K 棒（前一天的那幾個不變；它沒有參考價就不改漲跌）。"""
    price, vol = (q or {}).get("price"), (q or {}).get("volume")
    if not price or price <= 0 or not vol or vol <= r["vol"]:
        return r
    opening, ref, oc = q.get("open"), q.get("ref"), r["oc"]
    if not opening or opening <= 0 or opening == price:    # 那份沒有開盤價時會拿現價頂替：改用位階那份的開盤價，分不出來就不猜
        opening = r["close"] / (1 + oc / 100) if oc is not None and oc > -100 else None
    return {**r, "close": float(price), "vol": int(round(vol)), "oc": round((price / opening - 1) * 100, 2) if opening else None,
            "chg": round((price / ref - 1) * 100, 2) if ref and ref > 0 else r["chg"]}


# ------------------------------------------------------------------ 資料來源（測試換掉）

def _board(now: datetime) -> dict[str, Any]:
    from band_board import payload as board

    return board(now=now)


def _flips(day: str, now: datetime) -> list[dict[str, Any]]:
    from flip_live import api_payload

    return api_payload(day, limit=20000, now=now)["events"]


def _shares(codes: list[str]) -> dict[str, int]:
    from fundamentals_daily import shares_map

    return shares_map(codes)


# ------------------------------------------------------------------ 一天的紀錄

class PopEngine:
    def __init__(self, board: Callable[[datetime], dict[str, Any]] = _board, flips: Callable[[str, datetime], list[dict[str, Any]]] = _flips,
                 shares: Callable[[list[str]], dict[str, int]] = _shares) -> None:
        self._board, self._flips, self._shares = board, flips, shares
        self._lock = threading.Lock()                      # 下面這些；裡面不碰資料庫
        self.day: str | None = None
        self.since: str | None = None
        self.as_of: str | None = None
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._waiting: set[tuple[str, str]] = set()        # 紅線已經出現、量還不夠的：量夠的那一刻才算第一次
        self._dirty: set[tuple[str, str]] = set()          # 新的、on 變了、還沒存的
        self._judged: dict[str, datetime] = {}             # 每一檔上一次比 f、h、上一次看紅線是什麼時候（判斷 late）：剛啟動時只有訂逐筆的有報價，其他的晚一兩輪才到
        self._looked: datetime | None = None
        self._saved_at: datetime | None = None
        self._lots: dict[str, int] = {}
        self._asked: set[str] = set()
        self._lots_day: str | None = None
        self._lots_try: datetime | None = None
        self._shared: tuple[str, datetime, dict[str, dict[str, Any]]] | None = None

    # ---------------------------------------------------------------- 資料

    def on_shared_quotes(self, day: str, now: datetime, quotes: dict[str, dict[str, Any]]) -> None:
        """最小阻力線每一輪的報價（在它的執行緒裡）：只留最新一份，不算、不寫資料庫。"""
        self._shared = (day, now, quotes)

    def _shared_now(self, day: str, now: datetime) -> dict[str, dict[str, Any]]:
        item = self._shared
        return item[2] if item and item[0] == day and (now - item[1]).total_seconds() <= SHARED_MAX_AGE else {}

    def _lots_of_day(self, day: str, now: datetime, codes: list[str]) -> dict[str, int]:
        """發行張數，每個代號一天只問一次資料庫（剛開盤只有一部分股票有成交，後面才出來的那時再補問）；讀不到 5 分鐘後再試，全都沒有的時候回空的（f、h 先不判斷）。"""
        if self._lots_day != day:
            self._lots, self._asked, self._lots_day, self._lots_try = {}, set(), day, None
        ask = [c for c in codes if c not in self._asked]
        if not ask or (self._lots_try is not None and (now - self._lots_try).total_seconds() < SHARES_RETRY_SECONDS):
            return self._lots
        try:
            got = {code: lots_of(n) for code, n in self._shares(ask).items()}
        except Exception:  # noqa: BLE001
            logger.warning("盤中選股跳窗：發行股數讀不到，5 分鐘後再試", exc_info=True)
            got = None
        if got is None or not (got or self._lots):
            self._lots_try = now
            return self._lots
        self._lots_try = None
        self._lots.update(got)
        self._asked.update(ask)
        return self._lots

    def load(self, day: str) -> None:
        """換日、重新啟動：先把資料庫裡當天的讀回來（第一次的時間不能變）。讀不到會丟例外，下一輪再試。"""
        if self.day == day:
            return
        rows, info = _load(day)
        with self._lock:
            self.day, self.since, self.as_of = day, info.get("since"), info.get("as_of")
            self._rows = {(r["code"], r["kind"]): r for r in rows}
            self._waiting.clear()
            self._dirty.clear()
            self._judged.clear()
            self._looked = self._saved_at = None

    # ---------------------------------------------------------------- 一輪

    def step(self, now: datetime, closing: bool = False) -> dict[str, int] | None:
        """比一輪；手上的報價還不是今天的（剛開盤、剛開機、停在昨天）回 None。closing＝收盤後拿官方日K對，只改 on 和最後的值。"""
        day = now.date().isoformat()
        if closing:
            self.load(day)
            if not self._rows:
                return {"rows": 0, "new": 0}
        board = self._board(now)
        if board.get("status") != "ok" or board.get("date") != day or not (closing or board.get("live")):
            return None
        self.load(day)
        ix, shared = {f: i for i, f in enumerate(board["fields"])}, {} if closing else self._shared_now(day, now)
        cols = [(f, ix[f]) for f in ("name", "close", "chg", "vol", "av", "oc", "vol1", "chg1", "src")]
        quotes = {}
        for a in board["rows"]:
            r = {f: a[i] for f, i in cols}
            if r["close"] and r["close"] > 0 and r["vol"] and r["vol"] > 0:
                quotes[a[0]] = fresher(r, shared.get(a[0]))
        for (code, _kind), r in self._rows.items():        # 共用報價停了（13:31 以後）會退回位階那份，證交所的可能舊很多：當天的量不會變少，比記下的少＝舊的，這一輪不看（官方日K照用）
            q = quotes.get(code)
            if q and q["src"] != "k" and q["vol"] < (r["vol"] or 0):
                del quotes[code]
        session = bool(board.get("session"))
        lots = self._lots_of_day(day, now, sorted(quotes))
        hits = {(code, k) for code, r in quotes.items() if (k := judge(r, lots.get(code, 0), session))} if lots else set()
        try:
            flips = self._flips(day, now)
        except Exception:  # noqa: BLE001 - 紅線讀不到：這一輪 u、v 不動，f、h 照比
            logger.warning("盤中選股跳窗：紅線讀不到，下一輪再試", exc_info=True)
            flips = None
        with self._lock:
            new = self._apply(now, closing, quotes, lots, session, hits, flips)
            every = closing or self._saved_at is None or (now - self._saved_at).total_seconds() >= SAVE_SECONDS
            keys = set(self._rows) if every else set(self._dirty)
            rows = [dict(self._rows[k]) for k in keys]
            info = (day, self.since, self.as_of)
        if rows or every:
            _save(info, rows)                              # 寫不進去會丟例外：_dirty 還在，下一輪再寫
            with self._lock:
                self._dirty -= keys
                if every:
                    self._saved_at = now
        return {"rows": len(self._rows), "new": new}

    def _apply(self, now: datetime, closing: bool, quotes: dict[str, dict[str, Any]], lots: dict[str, int], session: bool,
               hits: set[tuple[str, str]], flips: list[dict[str, Any]] | None) -> int:
        clock = now.strftime("%H:%M:%S")
        self.since, self.as_of = self.since or clock, clock
        before = len(self._rows)
        able = {code for code, r in quotes.items() if code in lots and r["oc"] is not None}     # 這一輪比得出來的；缺發行股數、開盤價＝不知道，不是不符合
        for key, r in self._rows.items():
            if key[1] in "fh" and key[0] in able:
                self._turn(key, r, key in hits)
        if not closing:
            for key in hits - self._rows.keys():
                self._add(key, clock, self._late(now, self._judged.get(key[0])), quotes[key[0]]["close"], True)
        self._judged.update(dict.fromkeys(able, now))
        if flips is not None:
            late = self._late(now, self._looked)
            self._looked = now
            for e in flips:
                kind, first = FLIP_KINDS.get(e["kind"]), e.get("firstTs")
                if kind is None or not first:              # 綠線；收盤才出現的
                    continue
                key, on, q = (e["code"], kind), e["status"] in FLIP_ON, quotes.get(e["code"])
                if key in self._rows:
                    self._turn(key, self._rows[key], on)
                elif closing or q is None:
                    continue
                elif not enough(q["vol"], q["av"], session):
                    self._waiting.add(key)
                elif key not in self._waiting:
                    self._add(key, datetime.fromtimestamp(first / 1000, TW_TZ).strftime("%H:%M:%S"), 0, e.get("price") or q["close"], on)
                elif on:
                    self._add(key, clock, late, q["close"], True)
        for (code, _kind), r in self._rows.items():
            q = quotes.get(code)
            if q:
                x = turnover(q["vol"], lots.get(code, 0))
                r.update({"name": q["name"] or r["name"], "now": q["close"], "chg": q["chg"], "vol": q["vol"], "vol1": q["vol1"], "chg1": q["chg1"],
                          "turn": round(x, 2) if x is not None else r["turn"]})
        return len(self._rows) - before

    @staticmethod
    def _late(now: datetime, last: datetime | None) -> int:
        return int(now.time().replace(tzinfo=None) >= ON_TIME and (last is None or (now - last).total_seconds() > GAP_SECONDS))

    def _turn(self, key: tuple[str, str], r: dict[str, Any], on: bool) -> None:
        if r["on"] != int(on):
            r["on"] = int(on)
            self._dirty.add(key)

    def _add(self, key: tuple[str, str], clock: str, late: int, price: float, on: bool) -> None:
        self._rows[key] = {**dict.fromkeys(FIELDS), "code": key[0], "name": "", "kind": key[1], "time": clock, "late": late, "price": price, "on": int(on)}
        self._dirty.add(key)

    # ---------------------------------------------------------------- 讀

    def snapshot(self) -> tuple[str | None, dict[str, Any], list[dict[str, Any]]]:
        with self._lock:
            return self.day, {"since": self.since, "as_of": self.as_of}, [dict(r) for r in self._rows.values()]


# ------------------------------------------------------------------ 資料表

_COLS = ["name", "time", "late", "price", "is_on", "now", "chg", "vol", "turn", "vol1", "chg1"]


def _schema() -> None:
    global _table_ready
    if _table_ready:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS pick_pops (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
                name TEXT, time TEXT NOT NULL, late INTEGER NOT NULL, price REAL, is_on INTEGER NOT NULL,
                now REAL, chg REAL, vol INTEGER, turn REAL, vol1 INTEGER, chg1 REAL,
                PRIMARY KEY (trade_date, code, kind)
            ) WITHOUT ROWID"""
        )
        connection.execute("CREATE TABLE IF NOT EXISTS pick_pop_days (trade_date TEXT PRIMARY KEY, since TEXT NOT NULL, as_of TEXT NOT NULL)")
    _table_ready = True


def _load(day: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    _schema()
    with get_connection() as connection:
        rows = [dict(r) for r in connection.execute(f"SELECT code, kind, {', '.join(_COLS)} FROM pick_pops WHERE trade_date = ?", (day,))]
        info = connection.execute("SELECT since, as_of FROM pick_pop_days WHERE trade_date = ?", (day,)).fetchone()
    for r in rows:
        r["on"] = r.pop("is_on")
    return rows, dict(info) if info else {}


def _save(info: tuple[str, str | None, str | None], rows: Iterable[dict[str, Any]]) -> None:
    """已經有的那一筆只更新 on 和最後的值：第一次的時間、價格、late 不會被蓋掉。"""
    _schema()
    day = info[0]
    keep = ", ".join(f"{c} = excluded.{c}" for c in _COLS if c not in ("time", "late", "price"))
    with get_connection() as connection:
        connection.execute("INSERT INTO pick_pop_days (trade_date, since, as_of) VALUES (?, ?, ?) ON CONFLICT(trade_date) DO UPDATE SET as_of = excluded.as_of", info)
        connection.executemany(
            f"INSERT INTO pick_pops (trade_date, code, kind, {', '.join(_COLS)}) VALUES ({', '.join('?' * (len(_COLS) + 3))}) "
            f"ON CONFLICT(trade_date, code, kind) DO UPDATE SET {keep}",
            [(day, r["code"], r["kind"], *(r["on" if c == "is_on" else c] for c in _COLS)) for r in rows])


def _latest_day() -> str | None:
    _schema()
    with get_connection() as connection:
        return connection.execute("SELECT MAX(trade_date) FROM pick_pop_days").fetchone()[0]


def prune(today: date, keep_days: int = KEEP_DAYS) -> int:
    _schema()
    cutoff = (today - timedelta(days=keep_days)).isoformat()
    with get_connection() as connection:
        connection.execute("DELETE FROM pick_pop_days WHERE trade_date < ?", (cutoff,))
        return int(connection.execute("DELETE FROM pick_pops WHERE trade_date < ?", (cutoff,)).rowcount or 0)


# ------------------------------------------------------------------ 背景執行緒

engine = PopEngine()
_lock = threading.Lock()
_status: dict[str, Any] = {"running": False, "lastRound": None, "lastError": None}
_loop_state: dict[str, Any] = {"pruned": None, "checked": None}


def tick(now: datetime | None = None) -> str:
    """醒來一次要做的事；回做了什麼（"" ＝休市、盤前盤後，什麼都沒做）。"""
    now = now or _now()
    if _loop_state["pruned"] != now.date():
        prune(now.date())
        _loop_state["pruned"] = now.date()
    if not is_trading_day(now.date()):
        return ""
    if _in_session(now):
        return "live" if engine.step(now) else "wait"
    if not CLOSE <= now.time().replace(tzinfo=None) <= CHECK_END:
        return ""
    last = _loop_state["checked"]
    if last is not None and 0 <= (now - last).total_seconds() < CHECK_SECONDS:
        return ""
    if engine.step(now, closing=True) is None:
        return "wait"
    _loop_state["checked"] = now
    return "close"


def _loop() -> None:
    while True:
        started, now = time.monotonic(), _now()
        try:
            did = tick(now)
            if did:
                _status.update({"lastRound": {"at": now.isoformat(timespec="seconds"), "did": did, "seconds": round(time.monotonic() - started, 3)}, "lastError": None})
        except Exception as exc:  # noqa: BLE001
            logger.exception("盤中選股跳窗這一輪出錯，下一輪再試")
            _status["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        time.sleep(max(1.0, ROUND_SECONDS - (time.monotonic() - started)) if _in_session(now) else IDLE_SECONDS)


def start_pick_pops_collector() -> bool:
    if not enabled():
        return False
    with _lock:
        if _status["running"]:
            return False
        _status["running"] = True
    from mrl_daily_live import add_quote_listener

    add_quote_listener(engine.on_shared_quotes)
    threading.Thread(target=_loop, name="pick-pops", daemon=True).start()
    return True


# ------------------------------------------------------------------ 給網頁

def payload(date: str | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """GET /api/hub/pick-pops。不給 date＝今天有資料就今天，不然最近有資料的一天；那天沒有＝status none。"""
    now = now or _now()
    out = {"status": "off", "date": None, "live": False, "asOf": None, "since": None, "fields": FIELDS, "rows": [], "note": NOTE}
    if not enabled():
        return out
    today = now.date().isoformat()
    day, info, rows = engine.snapshot()
    if not info["since"]:                                  # 今天一輪都還沒比到（例如臨時停止交易）：不算有資料
        day = None
    want = date or (day if day == today else max(filter(None, (day, _latest_day())), default=None))
    if want != day:
        rows, info = _load(want) if want else ([], {})
    if not info.get("since"):
        return {**out, "status": "none", "date": want}
    rows.sort(key=lambda r: (r["code"], r["kind"]))
    rows.sort(key=lambda r: r["time"], reverse=True)       # 新的在前
    return {**out, "status": "ok", "date": want, "live": want == today and _in_session(now), "asOf": info["as_of"], "since": info["since"],
            "rows": [[r[f] for f in FIELDS] for r in rows]}
