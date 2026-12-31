"""隔日沖盤中追蹤＋警示（2026-12-31 使用者：「抽了名單出來之後，隔天盤中去追蹤這隔日沖的是不是有賣壓，要跳出警示」「一般都是一開盤左右，大概在三十分鐘內會有賣壓」）。

名單＝前一個交易日那份「隔日沖」（tw-groups data 分支 tpex/daytrade/日期.json 的 gap：漲 7% 以上的股票，隔日沖分點買超幾張 net、占那天成交量幾 % pct）；
只收 pct ≥ 5、量 ≥ 300 張的，網頁再用使用者選的 % 過濾。不是前一個交易日的不能用。
三種警示（175 個「隔日沖 ≥ 10%」的股票日回測，5 分K）：
  - a 開高走低：開盤價 ≥ 參考價 ×1.02，而且現價 ≤ 開盤價 ×0.99。90 檔次開高、72 檔次跳，94% 在前 30 分鐘；到收盤平均再跌 3.2%、65% 續跌。
  - c 翻黑：開盤價 ≥ 參考價 ×1.02，而且現價 < 參考價。48 檔次跳，71% 在前 30 分鐘；到收盤平均再跌 2.8%、81% 續跌（最準）。
  - b 大單在倒：大單賣出累計 ≥ 手上張數 ×50%，而且現價 < 開盤價（沒開高也算）。只當參考：沒開高的，後面漲跌各半。
參考價＝平常就是昨收，除權息日是交易所的參考價（不是名單檔裡的收盤）。同一檔同一種一天一筆，第一次的時間和價不再變，on＝現在還符不符合；late 跟 pick_pops 同一套。
**不是買賣訊號。盤中看不到是哪一家分點在賣**：大單賣出是全部的大單（主力那份，單筆 20 張以上的內盤），不能寫成「隔日沖已賣」。

兩條執行緒：
  - 名單那條（prepare）：08:30 起抓名單，抓不到每 5 分鐘再試到 13:30；抓到就存資料庫，09:30 以前每 30 分鐘再看一次有沒有補；08:45～13:30 請後端訂名單前 60 檔（≥ 10% 的）逐筆。網路慢、訂閱卡住都不影響盤中那條。
  - 盤中那條（tick）：09:00～13:35 每 5 秒比一輪；之後到 17:30 每 5 分鐘用官方日K對一次（只改 on 和最後的值，不新增）。
報價只用手上有的：band_board.live_quotes（逐筆最後一筆正式成交，沒有逐筆的用證交所那份；兩種都不收試撮）、最小阻力線每 30 秒那份共用報價（add_quote_listener）。
大單：每分鐘的大單張數，即時的（market_data_hub）加上落盤的（main_force_bars，重新啟動以前的），同一分鐘取比較多的。
**永豐歷史流量**：訂閱逐筆本身不會去抓歷史；但是「今天有逐筆」的股票，四項精選（盤中）、主力翻多空和 88／87 的收盤後重播會照那份名單去抓歷史 K 線。
只因為這裡才訂的（gap_pop_extra，當天記了就不取消）那幾支程式都跳過，見 without_extra()，所以不會多花。

給網頁：/api/hub/gap-pops（persistent_app.py）。
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Callable, Iterable

import database
from database import get_connection, initialize_database
from pick_pops import CHECK_END, CHECK_SECONDS, CLOSE, IDLE_SECONDS, KEEP_DAYS, OPEN, SAVE_SECONDS, SHARED_MAX_AGE, TW_TZ, PopEngine, _in_session, _now
from trading_days import is_trading_day, previous_trading_day

logger = logging.getLogger("hanstock.gap_pops")
GAP_UP, FALL, DUMP = 2.0, 1.0, 50              # 開高幾 %、從開盤價跌幾 %、大單賣掉手上的幾 %（門檻改了，網頁的說明會跟著 rules 變）
MIN_PCT, MIN_VOL = 5.0, 300                    # 名單只收隔佔比 ≥ 5%、那天成交 ≥ 300 張的
SUB_PCT, SUB_LIMIT = 10.0, 60                  # 訂逐筆的：隔佔比 ≥ 10%，最多 60 檔
LIST_START, LIST_END, RECHECK_END = dt_time(8, 30), dt_time(13, 30), dt_time(9, 30)
SUB_START, SUB_END = dt_time(8, 45), dt_time(13, 30)
RETRY_SECONDS, RECHECK_SECONDS, FETCH_TIMEOUT = 300, 1800, 20
SUB_SECONDS = 300
ROUND_SECONDS = 5
SAVED_SECONDS, SAVED_BACK = 60, 300            # 落盤的大單：第一次整天讀，之後每分鐘只看最近 5 分鐘（部署時舊的那台還會再寫一兩分鐘）
EPS = 1e-6                                     # 剛好 2.00%、1.00% 要算，浮點數會差一點點
FIELDS = ["code", "name", "kind", "time", "late", "price", "on"]
WFIELDS = ["code", "name", "pct", "net", "vol0", "lock", "price", "chg", "open", "ochg", "oc", "sold", "bought", "live"]
NOTE = ("kind＝a 開高走低／c 翻黑／b 大單在倒；time＝今天第一次符合的時間、price＝那時的價、late＝1：開始看的時候就已經符合（真正的時間更早）、on＝1 現在還符合；"
        "watch：pct＝隔佔比%、net＝隔日沖分點那天買超（張）、vol0＝那天成交量、lock＝1 那天鎖漲停（那天＝from）；chg＝現在漲跌%、open＝開盤價、ochg＝開盤漲跌%（都對參考價）、oc＝現價比開盤漲跌%、"
        "sold／bought＝今天大單賣出／買進累計（張；沒有逐筆＝null，盤中才訂到的只有訂到以後的）、live＝1 有逐筆。大單是全部的大單，看不出是不是隔日沖那幾家在賣。只是提醒，不是買賣訊號。")
_LIST_COLS = ["name", "pct", "net", "vol0", "is_lock"]                          # 名單那條寫的
_LIVE_COLS = ["price", "ref", "open", "vol", "sold", "bought", "live"]          # 盤中那條寫的

_ready_path: str | None = None


def enabled() -> bool:
    return os.getenv("HANSTOCK_GAP_POPS_ENABLED", "1").strip().lower() not in ("0", "false", "off", "no")


# ------------------------------------------------------------------ 規則

def judge(r: dict[str, Any]) -> dict[str, bool | None]:
    """一檔現在符合哪幾種。None＝不知道（還沒成交、沒有開盤價或參考價、沒有逐筆），不是不符合。"""
    price, opening, ref, sold, net = r["price"], r["open"], r["ref"], r["sold"], r["net"]
    if not price or price <= 0 or not opening or opening <= 0:
        return {"a": None, "c": None, "b": None}
    up = opening >= ref * (1 + GAP_UP / 100) - EPS if ref and ref > 0 else None      # 開高
    return {"a": up and price <= opening * (1 - FALL / 100) + EPS,
            "c": up and price < ref - EPS,
            "b": sold * 100 >= net * DUMP and price < opening - EPS if sold is not None and net > 0 else None}


def newer(q: dict[str, Any] | None, s: dict[str, Any] | None) -> dict[str, Any] | None:
    """位階那份（逐筆、證交所）和共用報價，用當天的量比較多（＝比較新）的那個價。
    開盤價、參考價先用位階那份的；共用報價沒有開盤價時會拿現價頂替，跟現價一樣就當作沒有，不猜。"""
    if not (q and q.get("price") and q["price"] > 0 and q.get("volume")):
        q = None
    if not (s and s.get("price") and s["price"] > 0 and s.get("volume")):
        return q
    opening = s["open"] if s.get("open") and s["open"] > 0 and s["open"] != s["price"] else None
    base = q or {"open": None, "ref": None, "volume": 0}
    out = {**base, "open": base.get("open") or opening, "ref": base.get("ref") or s.get("ref")}
    if s["volume"] > base["volume"]:
        out.update({"price": s["price"], "volume": s["volume"], "mid": s.get("mid")})      # mid＝那個價是估的（證交所那份委買委賣取中間）
    return out


def parse_list(payload: Any, day: str) -> list[dict[str, Any]] | None:
    """鏡像 day 那一份 → 要追蹤的（隔佔比大到小）。日期不對、舊檔沒有 gap、分點一檔都沒讀到＝None（還沒有名單）。"""
    gap = payload.get("gap") if isinstance(payload, dict) and payload.get("date") == day else None
    if not isinstance(gap, dict) or not isinstance(gap.get("rows"), list) or not gap.get("fields") or (gap.get("miss") and not gap["rows"]):
        return None
    out = {}
    for row in gap["rows"]:
        try:
            r = dict(zip(gap["fields"], row))
            code, item = str(r["code"]), {"name": str(r["name"]), "pct": float(r["pct"]), "net": int(r["net"]), "vol0": int(r["vol"]), "lock": int(bool(r["lock"]))}
        except (KeyError, TypeError, ValueError):
            continue
        if re.fullmatch(r"[1-9]\d{3}", code) and item["pct"] >= MIN_PCT and item["vol0"] >= MIN_VOL:
            out[code] = {"code": code, **item}
    return sorted(out.values(), key=lambda r: (-r["pct"], r["code"]))


# ------------------------------------------------------------------ 資料來源（測試換掉）

def _fetch(day: str) -> Any:
    from chips_daily import _default_fetcher, _mirror_url

    return _default_fetcher(_mirror_url(f"daytrade/{day}.json", volatile=True), timeout=FETCH_TIMEOUT)


def _quotes(day: str, now: datetime) -> dict[str, dict[str, Any]]:
    """位階那份用的原始報價（價、參考價、開盤價都沒有四捨五入過，剛好 2.00% 才判得準；也不用每 5 秒重算全市場的位階）。"""
    import band_board

    band_board._refresh_market(now)                        # 證交所那份在背景更新：跟位階、週轉率共用同一個 3 分鐘快取，不多抓
    return band_board.live_quotes(day)


def _board(now: datetime) -> dict[str, Any]:
    from band_board import payload as board

    return board(now=now)


def _live_force(code: str, tail: int | None) -> list[dict[str, Any]]:
    """即時每分鐘的大單。tail＝上一輪那一分鐘：還在同一分鐘就只拿這一根，換分鐘（或第一次）才整天拿一次。"""
    from market_data_hub import get_market_data_hub

    bars = get_market_data_hub().bars_1m
    last = bars.get_current_bar(code)
    if last is None:
        return []
    return [last] if last["ts"] == tail else bars.get_bars(code)


def _saved_force(codes: list[str], since_ms: int) -> list[tuple[str, int, int, int]]:
    """落盤的每分鐘大單：[(代號, 那一分鐘, 賣出張數, 買進張數)]，一次問完。"""
    from main_force_store import _ensure_table

    _ensure_table()
    with get_connection() as connection:
        return [tuple(r) for r in connection.execute(
            "SELECT stock_code, bar_ts, main_sell_volume, main_buy_volume FROM main_force_bars "
            f"WHERE stock_code IN ({', '.join('?' * len(codes))}) AND interval = '1m' AND bar_ts >= ?", (*codes, since_ms))]


def _service() -> Any:
    from quote_service import get_quote_service

    return get_quote_service()


def _active() -> set[str]:
    return set(_service().get_active_stock_codes())


# ------------------------------------------------------------------ 一天的紀錄

class GapEngine:
    def __init__(self, quotes: Callable[[str, datetime], dict[str, dict[str, Any]]] = _quotes, live_force: Callable[[str, int | None], list[dict[str, Any]]] = _live_force,
                 saved_force: Callable[[list[str], int], list[tuple[str, int, int, int]]] = _saved_force, active: Callable[[], set[str]] = _active,
                 board: Callable[[datetime], dict[str, Any]] = _board) -> None:
        self._quotes, self._live_force, self._saved_force, self._active, self._board = quotes, live_force, saved_force, active, board
        self._lock = threading.Lock()                      # 下面這些；裡面不碰資料庫
        self._clear(None, [], [], {})
        self._shared: tuple[str, datetime, dict[str, dict[str, Any]]] | None = None

    def _clear(self, day: str | None, rows: list[dict[str, Any]], watch: list[dict[str, Any]], info: dict[str, Any]) -> None:
        self.day = day
        self.source: str | None = info.get("from_date")    # 名單是哪一天的
        self.listed_at: str | None = info.get("listed_at")
        self.since: str | None = info.get("since")
        self.as_of: str | None = info.get("as_of")
        self._rows: dict[tuple[str, str], dict[str, Any]] = {(r["code"], r["kind"]): r for r in rows}
        self._watch: dict[str, dict[str, Any]] = {r["code"]: r for r in watch}
        self._dirty: set[tuple[str, str]] = set()          # 新的、on 變了、還沒存的
        self._judged: dict[tuple[str, str], datetime] = {} # 每一檔每一種上一次比得出來是什麼時候（判斷 late）
        self._blind: dict[str, tuple[datetime, dict[str, Any]]] = {}   # 還沒有開盤價的：上一次看到的時間和那時的價（開盤價有了再回頭比，判斷 late）
        self._bars: dict[str, dict[int, tuple[int, int]]] = {}         # 代號 → {那一分鐘: (大單賣, 大單買)}
        self._tail: dict[str, int] = {}
        self._saved_read: datetime | None = None
        self._saved_at: datetime | None = None

    def on_shared_quotes(self, day: str, now: datetime, quotes: dict[str, dict[str, Any]]) -> None:
        """最小阻力線每一輪的報價（在它的執行緒裡）：只留最新一份，不算、不寫資料庫。"""
        self._shared = (day, now, quotes)

    def load(self, day: str) -> None:
        """換日、重新啟動：先把資料庫裡當天的名單、警示讀回來（第一次的時間不能變）。讀不到會丟例外，下一輪再試。"""
        if self.day == day:
            return
        rows, watch, info = _load(day)
        with self._lock:
            if self.day != day:                            # 另一條執行緒先讀好了就不動
                self._clear(day, rows, watch, info)

    # ---------------------------------------------------------------- 名單

    def set_list(self, day: str, source: str, items: list[dict[str, Any]], at: datetime, missed: bool = False) -> None:
        """今天要追蹤的（source＝名單是哪一天的）。同一天再給一次＝更新：現在的價、大單留著；已經跳過警示的就算被拿掉也留著。
        missed＝這一份有幾檔的分點沒讀到：少掉的可能就是那幾檔，全部留著。"""
        self.load(day)
        listed_at = at.isoformat(timespec="seconds")
        with self._lock:
            old, alerted = dict(self._watch), {code for code, _ in self._rows}
        have = {r["code"] for r in items}
        items = [*items, *(old[c] for c in sorted(old.keys() - have) if missed or c in alerted)]
        _save_list(day, source, listed_at, items)
        with self._lock:
            self._watch = {r["code"]: {**dict.fromkeys(_LIVE_COLS), "live": 0, **self._watch.get(r["code"], {}), **{k: r[k] for k in ("code", "name", "pct", "net", "vol0", "lock")}}
                           for r in items}
            self.source, self.listed_at = source, listed_at

    def wanted(self, day: str) -> list[str]:
        """day 那天要訂逐筆的：隔佔比 ≥ 10% 的前 60 檔，大到小。"""
        with self._lock:
            rows = [r for r in self._watch.values() if r["pct"] >= SUB_PCT] if self.day == day else []
        return [r["code"] for r in sorted(rows, key=lambda r: (-r["pct"], r["code"]))[:SUB_LIMIT]]

    # ---------------------------------------------------------------- 一輪

    def step(self, now: datetime) -> dict[str, int] | None:
        """比一輪；今天沒有名單回 None。"""
        day = now.date().isoformat()
        self.load(day)
        with self._lock:
            codes = list(self._watch)
        if not codes:
            return None
        live, item = self._quotes(day, now), self._shared
        shared = item[2] if item and item[0] == day and (now - item[1]).total_seconds() <= SHARED_MAX_AGE else {}
        quotes = {c: q for c in codes if (q := newer(live.get(c), shared.get(c)))}
        active = self._active()
        force = self._force_of_day(now, codes, active)
        with self._lock:
            new = self._apply(now, quotes, active, force)
            every = self._saved_at is None or (now - self._saved_at).total_seconds() >= SAVE_SECONDS
            keys = set(self._dirty)
            rows, watch = [dict(self._rows[k]) for k in keys], [dict(w) for w in self._watch.values()] if every else []
            info = (self.since, self.as_of, day)
        if rows or every:
            _save(info, rows, watch)                       # 寫不進去會丟例外：_dirty 還在，下一輪再寫
            with self._lock:
                self._dirty -= keys
                if every:
                    self._saved_at = now
        return {"rows": len(self._rows), "new": new}

    def _force_of_day(self, now: datetime, codes: list[str], active: set[str]) -> dict[str, tuple[int, int]]:
        """{代號: (大單賣出累計, 買進累計)}，09:00 起；沒有逐筆的不在裡面，訂了、還沒有大單的是 0。13:30 收盤撮合那根資料庫不存，這裡也不算（重新啟動前後才會一樣）。
        同一分鐘即時的、落盤的都有就取比較多的：平常即時的比較多；重新啟動那一分鐘即時的只有後半段，落盤的比較多。"""
        def put(bars: dict[int, tuple[int, int]], ts: int, sell: int, buy: int) -> None:
            old = bars.get(ts, (0, 0))
            bars[ts] = (max(old[0], sell), max(old[1], buy))

        first = int(datetime.combine(now.date(), OPEN, TW_TZ).timestamp() * 1000)
        last = int(datetime.combine(now.date(), LIST_END, TW_TZ).timestamp() * 1000)
        ask, since = [c for c in codes if c not in self._bars], first
        if not ask and (self._saved_read is None or (now - self._saved_read).total_seconds() >= SAVED_SECONDS):
            ask, since = codes, max(first, int(now.timestamp() - SAVED_BACK) * 1000)
        if ask:
            try:
                saved = self._saved_force(ask, since)
            except Exception:  # noqa: BLE001 - 讀不到：還沒讀過的這一輪先不算大單（當作不知道，不是 0），其他的照舊
                logger.warning("隔日沖追蹤：落盤的大單讀不到，下一輪再試", exc_info=True)
            else:
                self._saved_read = now
                for code in ask:
                    self._bars.setdefault(code, {})
                for code, ts, sell, buy in saved:
                    if first <= ts < last:
                        put(self._bars[code], ts, sell, buy)
        out = {}
        for code in codes:
            bars = self._bars.get(code)
            if bars is None:
                continue
            for b in self._live_force(code, self._tail.get(code)):
                if first <= b["ts"] < last:                # 還沒有今天第一筆以前，手上可能還是昨天的
                    put(bars, b["ts"], b["main_sell_volume"], b["main_buy_volume"])
                    self._tail[code] = b["ts"]
            if bars or code in active:
                out[code] = (sum(b[0] for b in bars.values()), sum(b[1] for b in bars.values()))
        return out

    def _apply(self, now: datetime, quotes: dict[str, dict[str, Any]], active: set[str], force: dict[str, tuple[int, int]]) -> int:
        clock = now.strftime("%H:%M:%S")
        self.since, self.as_of = self.since or clock, clock
        before = len(self._rows)
        for code, w in self._watch.items():
            w["live"] = int(code in active)
            if code in force:                              # 累計只會變多；沒有逐筆的留著 null
                sell, buy = force[code]
                w["sold"], w["bought"] = max(sell, w["sold"] or 0), max(buy, w["bought"] or 0)
            q = quotes.get(code)
            if q is None or q["volume"] < (w["vol"] or 0):  # 還沒成交；比記下的舊（當天的量不會變少）
                continue
            w.update({"price": round(float(q["price"]), 2), "vol": int(q["volume"]), "open": q["open"] or w["open"], "ref": q["ref"] or w["ref"]})
            # 價格是委買委賣取中間的：要賣的那一邊也跌過了才算符合，要買的那一邊也回到線上才算不符合；卡在中間的不動
            bid, ask = q.get("mid") or (w["price"], w["price"])
            self._look_back(code, {**w, "price": ask}, now)
            maybe = judge({**w, "price": bid})
            for kind, hit in judge({**w, "price": ask}).items():
                if hit is None:
                    continue
                key = (code, kind)
                if key in self._rows:
                    if hit or not maybe[kind]:
                        self._turn(key, hit)
                elif hit:
                    self._rows[key] = {"code": code, "kind": kind, "name": w["name"], "time": clock, "late": PopEngine._late(now, self._judged.get(key)), "price": w["price"], "on": 1}
                    self._dirty.add(key)
                self._judged[key] = now
        return len(self._rows) - before

    def _look_back(self, code: str, seen: dict[str, Any], now: datetime) -> None:
        """只有共用報價的，現價剛好等於開盤價時分不出開盤價是不是頂替的：先記著，開盤價有了再回頭比那時符不符合——那時還不符合＝後面的時間是真的，不是 late。"""
        if not seen["open"]:
            self._blind[code] = (now, seen)
        elif code in self._blind:
            at, old = self._blind.pop(code)
            for kind, hit in judge({**old, "open": seen["open"], "ref": seen["ref"]}).items():
                if hit is False:
                    self._judged[(code, kind)] = at

    def _turn(self, key: tuple[str, str], hit: bool) -> None:
        if self._rows[key]["on"] != int(hit):
            self._rows[key]["on"] = int(hit)
            self._dirty.add(key)

    def close(self, now: datetime) -> dict[str, int] | None:
        """收盤後拿官方日K對一次：改最後的價和 on，不新增。官方的還沒到＝不動。"""
        day = now.date().isoformat()
        self.load(day)
        if not self._watch:
            return {"rows": 0, "new": 0}
        board = self._board(now)
        if board.get("status") != "ok" or board.get("date") != day:
            return None
        ix = {f: i for i, f in enumerate(board["fields"])}
        with self._lock:
            for a in board["rows"]:
                w, price = self._watch.get(a[0]), a[ix["close"]]
                if w is None or a[ix["src"]] != "k" or not price or price <= 0:
                    continue
                chg, oc = a[ix["chg"]], a[ix["oc"]]        # 盤中沒看到參考價、開盤價的才從漲跌幅推回去
                w.update({"price": price, "vol": a[ix["vol"]], "ref": w["ref"] or (round(price / (1 + chg / 100), 2) if chg is not None else None),
                          "open": w["open"] or (round(price / (1 + oc / 100), 2) if oc is not None else None)})
                for kind, hit in judge(w).items():
                    if hit is not None and (a[0], kind) in self._rows:
                        self._turn((a[0], kind), hit)
            self.as_of = now.strftime("%H:%M:%S")
            rows, watch, info = [dict(r) for r in self._rows.values()], [dict(w) for w in self._watch.values()], (self.since, self.as_of, day)
        _save(info, rows, watch)
        with self._lock:
            self._dirty.clear()
        return {"rows": len(rows), "new": 0}

    def snapshot(self) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        with self._lock:
            return self.day, [dict(r) for r in self._rows.values()], [dict(w) for w in self._watch.values()], {
                "from_date": self.source, "since": self.since, "as_of": self.as_of, "listed_at": self.listed_at}


# ------------------------------------------------------------------ 資料表

def _schema() -> None:
    global _ready_path
    path = str(database.DATABASE_PATH)
    if _ready_path == path:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS gap_pops (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
                name TEXT, time TEXT NOT NULL, late INTEGER NOT NULL, price REAL, is_on INTEGER NOT NULL,
                PRIMARY KEY (trade_date, code, kind)
            ) WITHOUT ROWID"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS gap_pop_watch (
                trade_date TEXT NOT NULL, code TEXT NOT NULL,
                name TEXT, pct REAL NOT NULL, net INTEGER NOT NULL, vol0 INTEGER NOT NULL, is_lock INTEGER NOT NULL,
                price REAL, ref REAL, open REAL, vol INTEGER, sold INTEGER, bought INTEGER, live INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (trade_date, code)
            ) WITHOUT ROWID"""
        )
        connection.execute("CREATE TABLE IF NOT EXISTS gap_pop_days (trade_date TEXT PRIMARY KEY, from_date TEXT NOT NULL, listed_at TEXT NOT NULL, since TEXT, as_of TEXT)")
        connection.execute("CREATE TABLE IF NOT EXISTS gap_pop_extra (trade_date TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY (trade_date, code)) WITHOUT ROWID")
    _ready_path = path


def _load(day: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    _schema()
    with get_connection() as connection:
        rows = [dict(r) for r in connection.execute("SELECT code, kind, name, time, late, price, is_on AS 'on' FROM gap_pops WHERE trade_date = ?", (day,))]
        watch = [dict(r) for r in connection.execute(
            f"SELECT code, name, pct, net, vol0, is_lock AS lock, {', '.join(_LIVE_COLS)} FROM gap_pop_watch WHERE trade_date = ?", (day,))]
        info = connection.execute("SELECT from_date, listed_at, since, as_of FROM gap_pop_days WHERE trade_date = ?", (day,)).fetchone()
    return rows, watch, dict(info) if info else {}


def _save_list(day: str, source: str, listed_at: str, items: list[dict[str, Any]]) -> None:
    """名單：新的加進去、不在這一份的拿掉；盤中那幾欄不動。"""
    _schema()
    keep = ", ".join(f"{c} = excluded.{c}" for c in _LIST_COLS)
    with get_connection() as connection:
        connection.execute("INSERT INTO gap_pop_days (trade_date, from_date, listed_at) VALUES (?, ?, ?) "
                           "ON CONFLICT(trade_date) DO UPDATE SET from_date = excluded.from_date, listed_at = excluded.listed_at", (day, source, listed_at))
        gone = {r[0] for r in connection.execute("SELECT code FROM gap_pop_watch WHERE trade_date = ?", (day,))} - {r["code"] for r in items}
        connection.executemany("DELETE FROM gap_pop_watch WHERE trade_date = ? AND code = ?", [(day, c) for c in gone])
        connection.executemany(f"INSERT INTO gap_pop_watch (trade_date, code, {', '.join(_LIST_COLS)}) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(trade_date, code) DO UPDATE SET {keep}",
                               [(day, r["code"], r["name"], r["pct"], r["net"], r["vol0"], r["lock"]) for r in items])


def mark_extra(day: str, codes: Iterable[str]) -> None:
    """記下哪幾檔是只因為這裡才訂的（見 without_extra）。跟名單分開存：名單更新把它拿掉了，逐筆還是訂到隔天才退。"""
    _schema()
    with get_connection() as connection:
        connection.executemany("INSERT OR IGNORE INTO gap_pop_extra (trade_date, code) VALUES (?, ?)", [(day, c) for c in codes])


def _save(info: tuple[str | None, str | None, str], rows: list[dict[str, Any]], watch: list[dict[str, Any]]) -> None:
    """已經有的警示只更新 on：第一次的時間、價格、late 不會被蓋掉。"""
    _schema()
    day = info[2]
    with get_connection() as connection:
        connection.execute("UPDATE gap_pop_days SET since = ?, as_of = ? WHERE trade_date = ?", info)
        connection.executemany("INSERT INTO gap_pops (trade_date, code, kind, name, time, late, price, is_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                               "ON CONFLICT(trade_date, code, kind) DO UPDATE SET is_on = excluded.is_on",
                               [(day, r["code"], r["kind"], r["name"], r["time"], r["late"], r["price"], r["on"]) for r in rows])
        connection.executemany(f"UPDATE gap_pop_watch SET {', '.join(f'{c} = ?' for c in _LIVE_COLS)} WHERE trade_date = ? AND code = ?",
                               [(*(w[c] for c in _LIVE_COLS), day, w["code"]) for w in watch])


def _latest_day() -> str | None:
    _schema()
    with get_connection() as connection:
        return connection.execute("SELECT MAX(trade_date) FROM gap_pop_days").fetchone()[0]


def prune(today: date, keep_days: int = KEEP_DAYS) -> int:
    _schema()
    cutoff = (today - timedelta(days=keep_days)).isoformat()
    with get_connection() as connection:
        connection.execute("DELETE FROM gap_pop_days WHERE trade_date < ?", (cutoff,))
        connection.execute("DELETE FROM gap_pop_watch WHERE trade_date < ?", (cutoff,))
        connection.execute("DELETE FROM gap_pop_extra WHERE trade_date < ?", (cutoff,))
        return int(connection.execute("DELETE FROM gap_pops WHERE trade_date < ?", (cutoff,)).rowcount or 0)


def without_extra(codes: Iterable[str], day: str) -> list[str]:
    """拿掉「day 那天只因為隔日沖追蹤才有逐筆」的。給會照「今天有逐筆的股票」去抓永豐歷史的程式用（四項精選、主力翻多空和 88／87 的收盤後重播），才不會多花流量。"""
    codes = list(codes)
    try:
        with get_connection() as connection:
            extra = {r[0] for r in connection.execute("SELECT code FROM gap_pop_extra WHERE trade_date = ?", (day,))}
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):                # 還沒有這張表＝沒開過隔日沖追蹤；其他的錯照丟，寧可這一輪不做也不要多抓
            raise
        return codes
    return [c for c in codes if c not in extra]


# ------------------------------------------------------------------ 名單、訂閱（自己的執行緒）

engine = GapEngine()
_lock = threading.Lock()
_status: dict[str, Any] = {"running": False, "lastRound": None, "lastList": None, "lastSubscribe": None, "lastError": None}
_loop_state: dict[str, Any] = {"pruned": None, "checked": None}
_prep: dict[str, Any] = {"tried": None, "asked": None}      # 上一次抓名單、上一次訂逐筆是什麼時候
_subs: dict[str, Any] = {"day": "", "codes": set()}         # 這個程序那天只因為這裡才訂的（隔天要退掉）


def _elapsed(now: datetime, last: datetime | None) -> float:
    """離上一次多久；換日、沒有上一次＝很久。"""
    return (now - last).total_seconds() if last is not None and last.date() == now.date() else float("inf")


def refresh_list(now: datetime, fetch: Callable[[str], Any] = _fetch) -> str:
    """抓前一個交易日那份名單。回做了什麼：""＝還不用抓、ok、none＝還沒有（檔案沒有、沒有 gap、日期不對）、error＝抓不到。"""
    clock, day = now.time().replace(tzinfo=None), now.date().isoformat()
    source = previous_trading_day(day).isoformat()
    engine.load(day)
    if engine.source == source:
        listed = datetime.fromisoformat(engine.listed_at) if engine.listed_at else None
        if clock >= RECHECK_END or min(_elapsed(now, listed), _elapsed(now, _prep["tried"])) < RECHECK_SECONDS:
            return ""
    elif _elapsed(now, _prep["tried"]) < RETRY_SECONDS:
        return ""
    try:
        payload = fetch(source)
    except Exception as exc:  # noqa: BLE001 - 還沒公布是 404；網路慢、GitHub 壞掉也一樣，等一下再試
        logger.info("隔日沖追蹤：%s 的名單抓不到（%s），等一下再試", source, f"{type(exc).__name__}: {exc}"[:120])
        return "error"
    finally:
        _prep["tried"] = now
    items = parse_list(payload, source)
    if items is None:
        return "none"
    engine.set_list(day, source, items, now, missed=bool(payload["gap"].get("miss")))
    return "ok"


def take_over(codes: Iterable[str], day: str) -> set[str]:
    """昨天的熱門股今天要退的那幾檔裡，隔日沖追蹤也要的由這裡接手（算是這裡訂的，明天由這裡退）。回接手了哪幾檔。"""
    kept = set(codes) & set(engine.wanted(day))
    _subs["codes"] |= kept
    return kept


def subscribe(now: datetime, service: Any = None) -> dict[str, Any]:
    """名單前 60 檔請後端訂逐筆（一般請求：名額滿了就算了，不擠掉族群股、熱門股）。換一天先把昨天只有這裡要的退掉。"""
    import stock_universe_subscriber as universe
    from stock_groups import tick_scan_codes

    service = service or _service()
    if not bool(getattr(getattr(service, "state", None), "logged_in", False)):
        return {"skipped": "shioaji_not_ready"}
    day = now.date().isoformat()
    codes, active = engine.wanted(day), set(service.get_active_stock_codes())
    usual = tick_scan_codes() | set(universe._busy["codes"] if universe._busy["day"] == day else universe.busy_codes(day))      # 平常就訂的：族群股、今天的熱門股
    ours = _subs["codes"]
    if _subs["day"] != day:
        gone = sorted(ours - set(codes) - usual)
        _subs.update(day=day, codes=set())
        if gone:
            service.release_stocks(gone)
    if not codes:
        return {"requested": 0, "failed": 0}
    extra = set(codes) - usual - (active - ours - set(universe._busy["codes"]))      # 別人已經先訂的（自選股、點開看的）也不算；昨天的熱門股還沒退的不是
    mark_extra(day, extra)                                 # 先記再訂；之後別人（自選股、K 線圖）也要的分不出來，還是算 extra：寧可四項精選少看一檔，也不多花歷史流量
    _subs["codes"] |= extra
    result = service.ensure_stock_subscriptions(codes)
    failed = result.get("failed") or {}
    return {"requested": len(codes), "extra": len(extra), "newly": len(result.get("newly_subscribed") or []), "failed": len(failed), "failedSample": dict(list(failed.items())[:3])}


def prepare(now: datetime | None = None, service: Any = None) -> str:
    """名單那條執行緒醒來一次要做的事；回做了什麼（"" ＝沒有要做的）。"""
    now = now or _now()
    clock = now.time().replace(tzinfo=None)
    if not is_trading_day(now.date()) or not LIST_START <= clock < LIST_END:
        return ""
    did = refresh_list(now)
    if did:
        _status["lastList"] = {"at": now.isoformat(timespec="seconds"), "did": did, "count": len(engine._watch)}
    if SUB_START <= clock < SUB_END and _elapsed(now, _prep["asked"]) >= SUB_SECONDS and (_subs["codes"] or engine.wanted(now.date().isoformat())):
        _status["lastSubscribe"] = {"at": now.isoformat(timespec="seconds"), **(done := subscribe(now, service))}
        if "skipped" not in done:                          # 還沒登入：下一次醒來再看
            _prep["asked"] = now
            did = f"{did}+sub" if did else "sub"
    return did


# ------------------------------------------------------------------ 盤中（自己的執行緒）

def tick(now: datetime | None = None) -> str:
    """醒來一次要做的事；回做了什麼（"" ＝休市、盤前盤後，什麼都沒做）。"""
    now = now or _now()
    if _loop_state["pruned"] != now.date():
        prune(now.date())
        _loop_state["pruned"] = now.date()
    if _in_session(now):
        return "live" if engine.step(now) else "wait"
    if not is_trading_day(now.date()) or not CLOSE <= now.time().replace(tzinfo=None) <= CHECK_END or 0 <= _elapsed(now, _loop_state["checked"]) < CHECK_SECONDS:
        return ""
    if engine.close(now) is None:
        return "wait"
    _loop_state["checked"] = now
    return "close"


def _nap(now: datetime) -> float:
    """盤外睡多久：快開盤了就剛好睡到 09:00，不要晚半分鐘才開始看。"""
    left = (datetime.combine(now.date(), OPEN, TW_TZ) - now).total_seconds()
    return min(IDLE_SECONDS, left) if left > 0 else IDLE_SECONDS


def _loop() -> None:
    while True:
        started, now = time.monotonic(), _now()
        try:
            did = tick(now)
            if did:
                _status.update({"lastRound": {"at": now.isoformat(timespec="seconds"), "did": did, "seconds": round(time.monotonic() - started, 3)}, "lastError": None})
        except Exception as exc:  # noqa: BLE001
            logger.exception("隔日沖追蹤這一輪出錯，下一輪再試")
            _status["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        time.sleep(max(1.0, ROUND_SECONDS - (time.monotonic() - started)) if _in_session(now) else max(1.0, _nap(_now())))


def _list_loop() -> None:
    while True:
        try:
            prepare()
        except Exception as exc:  # noqa: BLE001
            logger.exception("隔日沖追蹤：名單、訂閱這一輪出錯，等一下再試")
            _status["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        time.sleep(IDLE_SECONDS)


def start_gap_pops_collector() -> bool:
    if not enabled():
        return False
    with _lock:
        if _status["running"]:
            return False
        _status["running"] = True
    from mrl_daily_live import add_quote_listener

    add_quote_listener(engine.on_shared_quotes)
    threading.Thread(target=_list_loop, name="gap-pops-list", daemon=True).start()
    threading.Thread(target=_loop, name="gap-pops", daemon=True).start()
    return True


# ------------------------------------------------------------------ 給網頁

def _pct(a: float | None, b: float | None) -> float | None:
    return round((a / b - 1) * 100, 2) if a and b and b > 0 else None


def payload(date: str | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """GET /api/hub/gap-pops。不給 date＝交易日 08:30 起是今天（盤前就有 watch），其他時候是最近有名單的一天。
    status：ok／none 那天沒有名單（原因寫在 note）／warming 剛開機、名單還沒去抓／off 關掉了。"""
    now = now or _now()
    out = {"status": "off", "date": None, "from": None, "live": False, "asOf": None, "since": None, "rules": {"up": GAP_UP, "fall": FALL, "dump": DUMP},
           "fields": FIELDS, "rows": [], "wfields": WFIELDS, "watch": [], "note": NOTE}
    if not enabled():
        return out
    today = now.date().isoformat()
    due = is_trading_day(now.date()) and now.time().replace(tzinfo=None) >= LIST_START      # 今天該有名單了：沒有就說沒有，不拿前幾天的充數
    day, rows, watch, info = engine.snapshot()
    want = date or (today if due else _latest_day())
    if want != day or not info["from_date"]:
        rows, watch, info = _load(want) if want else ([], [], {})
    if not info.get("from_date"):
        out.update({"status": "none", "date": want})
        if want == today and due:
            source = previous_trading_day(today).isoformat()
            waiting = now.time().replace(tzinfo=None) < LIST_END
            out.update({"from": source, "note": f"{source} 的隔日沖名單還沒有{'，每 5 分鐘再看一次' if waiting else ''}。"})
            if waiting and _elapsed(now, _prep["tried"]) == float("inf"):
                out["status"] = "warming"
        return out
    rows.sort(key=lambda r: (r["code"], r["kind"]))
    rows.sort(key=lambda r: r["time"], reverse=True)       # 新的在前
    watch.sort(key=lambda w: (-w["pct"], w["code"]))
    for w in watch:
        w.update({"chg": _pct(w["price"], w["ref"]), "ochg": _pct(w["open"], w["ref"]), "oc": _pct(w["price"], w["open"])})
    return {**out, "status": "ok", "date": want, "from": info["from_date"], "live": want == today and _in_session(now), "asOf": info["as_of"], "since": info["since"],
            "rows": [[r[f] for f in FIELDS] for r in rows], "watch": [[w[f] for f in WFIELDS] for w in watch]}
