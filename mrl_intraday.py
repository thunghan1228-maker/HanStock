"""最小阻力線・5 分K 盤中即時偵測（2026-12-06 使用者：Trading Mind 影片的方法，5 分K 也要用，盤中有訊號要跳出來；5 分K 的均線是 20 根 EMA，日線才是 100 根）。

演算法在 min_resistance.py（日線、5 分K 共用，用 K 棒根數算）。這裡只做「盤中一根 5 分K 收完就跑一次」：
  - 每檔記最近 KEEP_BARS 根 5 分K（第一次看到這檔時，用 bars_5m 本機資料庫裡昨天以前＋今天已經存的補起來，所以不用等 20 根）
  - 每根收完（只認完整收盤）跑一次 analyze，最新那根有進場／出場事件才記一筆
  - 事件存進自己的表 mrl_5m_signals（不放進 intraday_signals：那張表是訊號中心各分頁的來源，新種類會混進去）；前端 /api/hub/mrl-signals 讀

不新增任何永豐訂閱，也不打任何歷史流量：只用 market_data_hub 已經湊好的 5 分K（跟 intraday_kline_signals 同一個來源）。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import min_resistance
from database import get_connection, initialize_database
from otc_index import taipei_trade_date
from stock_bars_5m_store import load_stock_bars_5m_before, load_stock_bars_5m_on

logger = logging.getLogger("hanstock.mrl_intraday")
TW_TZ = timezone(timedelta(hours=8))
BAR_MS = 5 * 60 * 1000
KEEP_BARS = 320          # 每檔留幾根（EMA20 ＋ 斜率 ＋ 關鍵點往回看 108 根，320 根綽綽有餘）
HISTORY_BARS = 300       # 第一次看到這檔時，從資料庫補幾根昨天以前的 5 分K
KIND_NAMES = {"KU": "空手時收盤突破上方關鍵點（趨勢還不是偏多，先注意）", "KD": "空手時收盤跌破下方關鍵點（趨勢還不是偏空，先注意）",
              "HU": "碰到上方關鍵點（收盤沒站上）", "HD": "碰到下方關鍵點（收盤沒跌破）", "FU": "突破後又跌回上方關鍵點下面（假突破）", "FD": "跌破後又站回下方關鍵點上面（假跌破）",
              "TB": "趨勢剛轉成偏多（等收盤突破關鍵點）", "TS": "趨勢剛轉成偏空（等收盤跌破關鍵點）", "LE": "多單進場（突破關鍵點）", "SE": "空單進場（跌破關鍵點）", "LX": "多單出場（跌破關鍵點停損／破線／斜率轉平）", "SX": "空單回補（站回關鍵點／站上均線／斜率轉平）"}
_table_ready = False
_lock = threading.RLock()


def _schema() -> None:
    global _table_ready
    if _table_ready:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS mrl_5m_signals (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL, bar_ts INTEGER NOT NULL,
                price REAL NOT NULL, ema REAL, key_level REAL, name TEXT, group_name TEXT, created_at TEXT,
                PRIMARY KEY (trade_date, code, kind, bar_ts)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_mrl_5m_date ON mrl_5m_signals (trade_date, bar_ts)")
    _table_ready = True


def save_signals(rows: Iterable[dict[str, Any]]) -> int:
    _schema()
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    data = [(r["tradeDate"], r["code"], r["kind"], int(r["barTs"]), float(r["price"]), r.get("ema"), r.get("key"), r.get("name", ""), r.get("groupName", ""), now) for r in rows]
    if not data:
        return 0
    with get_connection() as connection:
        cursor = connection.executemany(
            "INSERT OR IGNORE INTO mrl_5m_signals (trade_date, code, kind, bar_ts, price, ema, key_level, name, group_name, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", data)
        return int(cursor.rowcount or 0)


def load_signals(trade_date: str, limit: int = 2000) -> list[dict[str, Any]]:
    _schema()
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT code, kind, bar_ts, price, ema, key_level, name, group_name FROM mrl_5m_signals WHERE trade_date = ? ORDER BY bar_ts DESC, code LIMIT ?",
            (str(trade_date)[:10], int(limit))).fetchall()
    # 讀出來時再補一次股名：修好之前已經存進去「代號當名字」的那幾筆，也會顯示中文名
    return [{"code": r["code"], "kind": r["kind"], "label": KIND_NAMES.get(r["kind"], r["kind"]), "barTs": int(r["bar_ts"]), "price": r["price"], "ema": r["ema"], "key": r["key_level"],
             "name": r["name"] if r["name"] and r["name"] != r["code"] else (_db_name(r["code"]) or r["code"]), "groupName": r["group_name"]} for r in rows]


def prune(keep_days: int = 10) -> int:
    _schema()
    cutoff = (datetime.now(TW_TZ).date() - timedelta(days=keep_days)).isoformat()
    with get_connection() as connection:
        return int(connection.execute("DELETE FROM mrl_5m_signals WHERE trade_date < ?", (cutoff,)).rowcount or 0)


_name_cache: dict[str, str] | None = None
_name_cache_day = ""


def _db_name(code: str) -> str:
    """全市場 stocks 表的中文股名（一天讀一次整張表、放記憶體；讀不到就回空字串）。"""
    global _name_cache, _name_cache_day
    today = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    if _name_cache is None or _name_cache_day != today:
        try:
            with get_connection() as connection:
                _name_cache = {str(r["stock_code"]).upper(): str(r["stock_name"]) for r in connection.execute("SELECT stock_code, stock_name FROM stocks") if r["stock_name"]}
        except Exception:  # noqa: BLE001
            _name_cache = {}
        _name_cache_day = today
    return _name_cache.get(str(code).upper(), "")


def _group_and_name(code: str) -> tuple[str, str]:
    """族群名＋股名。不在族群表裡的股票（2026-12-07 使用者：1101、2301、2351 提醒裡只有代號）改從全市場 stocks 表補中文名。"""
    try:
        from intraday_kline_signals import _group_and_name as lookup
        group, name = lookup(code)
    except Exception:  # noqa: BLE001
        group, name = "", code
    if not name or name == code:
        name = _db_name(code) or code
    return group, name


class MrlIntradayMonitor:
    def __init__(self) -> None:
        self._bars: dict[str, list[dict[str, Any]]] = {}
        self._day: dict[str, str] = {}
        self._pruned_day = ""
        self._lvl_seen: dict[str, set[tuple[str, str, float]]] = {}   # 交易日 → 今天已經記過的（代號, 碰到／假突破種類, 價位）

    def _warm(self, code: str, trade_date: str, ts: int) -> list[dict[str, Any]]:
        """第一次看到這檔（或換日）：昨天以前的 5 分K＋今天已經存起來、在這根之前的，接成一串。"""
        try:
            hist = load_stock_bars_5m_before(code, trade_date, HISTORY_BARS)
            today = [b for b in load_stock_bars_5m_on(code, trade_date) if int(b["ts"]) < ts]
        except Exception:  # noqa: BLE001
            logger.warning("最小阻力線補歷史 5 分K 失敗 code=%s", code, exc_info=True)
            return []
        merged: dict[int, dict[str, Any]] = {int(b["ts"]): b for b in hist + today}
        return [merged[k] for k in sorted(merged)]

    def on_bar_completed(self, code: str, bar: dict[str, Any], *, persist: bool = True) -> list[dict[str, Any]]:
        """一根完整的 5 分K（bar-start ts）。最新那根有進場／出場事件才回傳（也存進 mrl_5m_signals）。"""
        code = str(code).strip().upper()
        ts = int(bar["ts"])
        trade_date = taipei_trade_date(ts + BAR_MS)
        if persist and self._pruned_day != trade_date:   # 一天清一次太舊的訊號
            self._pruned_day = trade_date
            self._lvl_seen = {k: v for k, v in self._lvl_seen.items() if k == trade_date}
            try:
                prune()
            except Exception:  # noqa: BLE001
                logger.warning("最小阻力線 5 分K 訊號清舊資料失敗", exc_info=True)
        with _lock:
            if code not in self._bars:   # 第一次看到這檔（程式剛開）：用資料庫補歷史；之後一直接著算，換日也不用重讀
                self._bars[code] = self._warm(code, trade_date, ts)
            self._day[code] = trade_date
            lst = self._bars[code]
            while lst and int(lst[-1]["ts"]) >= ts:   # 同一根重送／補算：蓋掉舊的
                lst.pop()
            lst.append({"ts": ts, "open": float(bar["open"]), "high": float(bar["high"]), "low": float(bar["low"]), "close": float(bar["close"]), "volume": bar.get("volume") or 0})
            if len(lst) > KEEP_BARS:
                del lst[: len(lst) - KEEP_BARS]
            res = min_resistance.analyze([b["open"] for b in lst], [b["high"] for b in lst], [b["low"] for b in lst], [b["close"] for b in lst], "m5")
        n = len(lst)
        out: list[dict[str, Any]] = []
        group, name = _group_and_name(code)
        for i, kind in res["events"]:
            if i != n - 1:
                continue
            key = (res["keyUp"] if kind == "LE" else res["keyDn"] if kind == "SE" else None)
            key_level = key[i - 1] if key and i else None
            if kind in ("SX", "LX") and i and res["stop"][i - 1]:
                sb = res["params"]["stopBuf"] * (res["atr"][i] or 0)
                trig = res["stop"][i - 1] + (sb if kind == "SX" else -sb)
                if (kind == "SX" and lst[-1]["close"] > trig) or (kind == "LX" and lst[-1]["close"] < trig):
                    key_level = trig   # 停損出場／回補：key 欄放停損觸發價，前端顯示「站回／跌破 xx」
            out.append({"tradeDate": trade_date, "code": code, "name": name, "groupName": group, "kind": kind, "barTs": ts + BAR_MS, "price": lst[-1]["close"],
                        "ema": round(res["ema"][i], 3) if res["ema"][i] is not None else None, "key": round(key_level, 3) if key_level else None})
        # 空手時看「提醒線」（2026-12-07 使用者：關鍵點離收盤至少 1 個 ATR，價格一靠近就跳走，台指期夜盤明明穿過去卻沒跳）：
        # 收盤突破上方／跌破下方（KU／KD，不管現在偏多、偏空還是盤整都跳；剛好是進場 LE／SE 的不重複）、影線碰到（HU／HD）、突破／跌破後又收回去（FU／FD 假突破／假跌破）
        if n >= 2:
            w = min_resistance.watch(res, [b["high"] for b in lst], [b["low"] for b in lst], [b["close"] for b in lst])["ev"][n - 1]
            if w and w[0] not in ("LE", "SE"):
                kind, lvl = w
                seen = self._lvl_seen.setdefault(trade_date, set())
                tag = (code, kind, round(lvl, 3))
                if kind in ("KU", "KD") or tag not in seen:   # 碰到、假突破：同一檔同一個價位一天記一次（影線一直碰同一條線不會一直記）
                    seen.add(tag)
                    out.append({"tradeDate": trade_date, "code": code, "name": name, "groupName": group, "kind": kind, "barTs": ts + BAR_MS, "price": lst[-1]["close"],
                                "ema": round(res["ema"][n - 1], 3) if res["ema"][n - 1] is not None else None, "key": round(lvl, 3)})
        # 趨勢剛轉成多頭確認／空頭確認（2026-12-06 使用者：轉折突然跑出來，要有警示）：最新這一根的狀態跟前一根不一樣、而且新狀態是多頭／空頭
        if n >= 2:
            ps, cs = res["state"][n - 2], res["state"][n - 1]
            for kind, target, key_arr in (("TB", "bull", res["keyUp"]), ("TS", "bear", res["keyDn"])):
                if cs == target and ps not in (target, "na"):
                    kv = key_arr[n - 2]
                    out.append({"tradeDate": trade_date, "code": code, "name": name, "groupName": group, "kind": kind, "barTs": ts + BAR_MS, "price": lst[-1]["close"],
                                "ema": round(res["ema"][n - 1], 3) if res["ema"][n - 1] is not None else None, "key": round(kv, 3) if kv else None})
        if out and persist:
            try:
                save_signals(out)
            except Exception:  # noqa: BLE001
                logger.exception("最小阻力線 5 分K 訊號保存失敗 code=%s", code)
        return out


_monitor: MrlIntradayMonitor | None = None


def get_mrl_intraday_monitor() -> MrlIntradayMonitor:
    global _monitor
    if _monitor is None:
        _monitor = MrlIntradayMonitor()
    return _monitor
