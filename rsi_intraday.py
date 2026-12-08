"""RSI 共振・15 分K 盤中名單（2026-12-08 使用者：共振的時候跳出來，但怕訊號太多）。

只記這三種，而且「全週期共振」同方向才記（共振本身只是狀態，不單獨跳）：
  AL＝15 分K 50中軸進多＋全週期共振多、AS＝50中軸進空＋全週期共振空、FS＝擺盪加碼空＋全週期共振空
  （2026-12-08 回測：分K 做多扣掉當沖成本都賠；只有 15 分K 擺盪加碼空前後兩段都比隨便做空好，所以空方多列一種）
全週期共振＝這一刻看得到的 5 分、10 分、15 分、30 分、60 分、日、週、月 RSI 至少 7 顆有資料、而且全部同一邊（50 上／下）。
  大週期那根還沒收完就用現價算（跟 K 線圖「RSI版」一樣，不偷看）；後端沒有 1 分K，九顆燈少 1 分那顆。
每檔每天同一個方向只記一次。

跟最小阻力線 5 分K（mrl_intraday.py）一樣：market_data_hub 每根 5 分K 收完叫 on_bar_completed，不新增訂閱、不打歷史流量；
剛好湊滿一根 15 分K（09:15、09:30…13:30）才算。演算法在 rsi_strategy.py（跟網頁同一套）。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import rsi_strategy as rs
from database import get_connection, initialize_database
from otc_index import taipei_trade_date

logger = logging.getLogger("hanstock.rsi_intraday")
TW_TZ = timezone(timedelta(hours=8))
BAR_MS = 5 * 60 * 1000
KEEP_BARS = 960          # 每檔留幾根 5 分K：15 分K 的 200 根均線要 600 根 5 分K（約 11 個交易日），多留一點
HISTORY_BARS = 900       # 第一次看到這檔時，從資料庫補幾根昨天以前的 5 分K（stock_bars_5m_store 留 25 個日曆天）
DAILY_BARS = 420         # 日／週／月 RSI 用的日K 根數（月線 RSI 要 15 個月以上）
MIN_LIGHTS = 7           # 全週期共振：至少幾顆燈有資料
LIGHT_TFS = ("m5", "m10", "m15", "m30", "m60", "daily", "week", "month")
KIND_NAMES = {"AL": "15分K 50中軸進多＋全週期共振多", "AS": "15分K 50中軸進空＋全週期共振空", "FS": "15分K 擺盪加碼空＋全週期共振空"}
_table_ready = False
_lock = threading.RLock()


def _schema() -> None:
    global _table_ready
    if _table_ready:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS rsi_15m_signals (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL, bar_ts INTEGER NOT NULL,
                price REAL NOT NULL, stop REAL, rsi REAL, lights TEXT, name TEXT, group_name TEXT, created_at TEXT,
                PRIMARY KEY (trade_date, code, kind)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_rsi_15m_date ON rsi_15m_signals (trade_date, bar_ts)")
    _table_ready = True


def save_signals(rows: Iterable[dict[str, Any]]) -> int:
    _schema()
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    data = [(r["tradeDate"], r["code"], r["kind"], int(r["barTs"]), float(r["price"]), r.get("stop"), r.get("rsi"), r.get("lights", ""), r.get("name", ""), r.get("groupName", ""), now) for r in rows]
    if not data:
        return 0
    with get_connection() as connection:
        cursor = connection.executemany(
            "INSERT OR IGNORE INTO rsi_15m_signals (trade_date, code, kind, bar_ts, price, stop, rsi, lights, name, group_name, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", data)
        return int(cursor.rowcount or 0)


def seen_today(trade_date: str) -> set[tuple[str, str]]:
    """今天已經記過的（代號, 方向）：程式重開也不會再記一次。"""
    _schema()
    with get_connection() as connection:
        rows = connection.execute("SELECT code, kind FROM rsi_15m_signals WHERE trade_date = ?", (trade_date,)).fetchall()
    return {(r["code"], _side(r["kind"])) for r in rows}


def load_signals(trade_date: str, limit: int = 2000) -> list[dict[str, Any]]:
    _schema()
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT code, kind, bar_ts, price, stop, rsi, lights, name, group_name FROM rsi_15m_signals WHERE trade_date = ? ORDER BY bar_ts DESC, code LIMIT ?",
            (str(trade_date)[:10], int(limit))).fetchall()
    return [{"code": r["code"], "kind": r["kind"], "label": KIND_NAMES.get(r["kind"], r["kind"]), "barTs": int(r["bar_ts"]), "price": r["price"], "key": r["stop"],
             "stop": r["stop"], "rsi": r["rsi"], "lights": r["lights"], "name": r["name"] or r["code"], "groupName": r["group_name"]} for r in rows]


def prune(keep_days: int = 10) -> int:
    _schema()
    cutoff = (datetime.now(TW_TZ).date() - timedelta(days=keep_days)).isoformat()
    with get_connection() as connection:
        return int(connection.execute("DELETE FROM rsi_15m_signals WHERE trade_date < ?", (cutoff,)).rowcount or 0)


def _side(kind: str) -> str:
    return "long" if kind == "AL" else "short"


def _minute(ts: int) -> tuple[str, int]:
    t = datetime.fromtimestamp(ts / 1000, TW_TZ)
    return t.date().isoformat(), t.hour * 60 + t.minute


def aggregate(bars: list[dict[str, Any]], minutes: int) -> list[dict[str, Any]]:
    """5 分K 合成 N 分K（同一天、從午夜算起每 N 分鐘一根，跟網頁 aggregateChartBars 一樣）。"""
    out: list[dict[str, Any]] = []
    key = None
    for b in bars:
        day, m = _minute(int(b["ts"]))
        k = (day, m // minutes)
        if k != key:
            out.append({"ts": int(b["ts"]), "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "volume": b.get("volume") or 0})
            key = k
        else:
            c = out[-1]
            c["high"], c["low"], c["close"] = max(c["high"], b["high"]), min(c["low"], b["low"]), b["close"]
            c["volume"] = (c["volume"] or 0) + (b.get("volume") or 0)
    return out


def lights(bars5: list[dict[str, Any]], daily: list[tuple[str, float]], today: str) -> dict[str, float | None]:
    """最後一根 5 分K 收完這一刻的八顆燈（RSI）：分K 那幾個是「到這根為止」的那根（可能還沒收完）、日／週／月是以前收完的＋今天的現價。"""
    price = float(bars5[-1]["close"])
    out: dict[str, float | None] = {}
    r5 = rs.rsi([float(b["close"]) for b in bars5])
    out["m5"] = r5[-1]
    for tf, mins in (("m10", 10), ("m15", 15), ("m30", 30), ("m60", 60)):
        agg = aggregate(bars5, mins)
        w = rs.Wilder()
        for b in agg[:-1]:
            w.push(float(b["close"]))
        out[tf] = w.peek(price)[0]
    past = [(d, c) for d, c in daily if d < today]
    for tf, key in (("daily", lambda d: d), ("week", rs.week_key), ("month", lambda d: d[:7])):
        w = rs.Wilder()
        cur_key, cur_close = None, None
        for d, c in past:
            k = key(d)
            if cur_key is not None and k != cur_key:
                w.push(cur_close)   # type: ignore[arg-type]
            cur_key, cur_close = k, c
        if cur_key is not None and cur_key != key(today):
            w.push(cur_close)   # type: ignore[arg-type]   前一個日（週、月）已經收完
        out[tf] = w.peek(price)[0]   # 今天（這週、這個月）還沒收完：收盤先用現價
    return out


def full_side(lt: dict[str, float | None]) -> int:
    vals = [v for v in lt.values() if v is not None]
    if len(vals) < MIN_LIGHTS:
        return 0
    return 1 if all(v >= 50 for v in vals) else -1 if all(v < 50 for v in vals) else 0


def _lights_text(lt: dict[str, float | None]) -> str:
    names = {"m5": "5分", "m10": "10分", "m15": "15分", "m30": "30分", "m60": "60分", "daily": "日", "week": "週", "month": "月"}
    return " ".join(f"{names[k]}{round(v)}" for k, v in lt.items() if v is not None)


def _group_and_name(code: str) -> tuple[str, str]:
    try:
        from mrl_intraday import _group_and_name as lookup
        return lookup(code)
    except Exception:  # noqa: BLE001
        return "", code


class RsiIntradayMonitor:
    def __init__(self, *, load_5m_before: Callable[..., list[dict[str, Any]]] | None = None, load_5m_on: Callable[..., list[dict[str, Any]]] | None = None,
                 load_daily: Callable[[str], list[tuple[str, float]]] | None = None) -> None:
        self._bars: dict[str, list[dict[str, Any]]] = {}
        self._daily: dict[str, tuple[str, list[tuple[str, float]]]] = {}
        self._seen: dict[str, set[tuple[str, str]]] = {}
        self._pruned_day = ""
        self._load_5m_before = load_5m_before
        self._load_5m_on = load_5m_on
        self._load_daily = load_daily

    def _warm(self, code: str, trade_date: str, ts: int) -> list[dict[str, Any]]:
        try:
            before, on = self._load_5m_before, self._load_5m_on
            if before is None or on is None:
                from stock_bars_5m_store import load_stock_bars_5m_before, load_stock_bars_5m_on
                before, on = before or load_stock_bars_5m_before, on or load_stock_bars_5m_on
            hist = before(code, trade_date, HISTORY_BARS)
            today = [b for b in on(code, trade_date) if int(b["ts"]) < ts]
        except Exception:  # noqa: BLE001
            logger.warning("RSI 共振補歷史 5 分K 失敗 code=%s", code, exc_info=True)
            return []
        merged = {int(b["ts"]): b for b in hist + today}
        return [merged[k] for k in sorted(merged)]

    def _daily_closes(self, code: str, trade_date: str) -> list[tuple[str, float]]:
        hit = self._daily.get(code)
        if hit and hit[0] == trade_date:
            return hit[1]
        try:
            if self._load_daily is not None:
                rows = self._load_daily(code)
            else:
                from daily_bars_store import load_daily_bars
                rows = [(str(b["ts"])[:10], float(b["close"])) for b in load_daily_bars(code, DAILY_BARS)]
        except Exception:  # noqa: BLE001
            logger.warning("RSI 共振讀日K 失敗 code=%s", code, exc_info=True)
            rows = []
        self._daily[code] = (trade_date, rows)
        return rows

    def _seen_set(self, trade_date: str, persist: bool) -> set[tuple[str, str]]:
        if trade_date not in self._seen:
            self._seen = {trade_date: seen_today(trade_date) if persist else set()}
        return self._seen[trade_date]

    def on_bar_completed(self, code: str, bar: dict[str, Any], *, persist: bool = True) -> list[dict[str, Any]]:
        """一根完整的 5 分K（bar-start ts）。剛好湊滿一根 15 分K、而且有訊號才回傳（也存進 rsi_15m_signals）。"""
        code = str(code).strip().upper()
        ts = int(bar["ts"])
        trade_date = taipei_trade_date(ts + BAR_MS)
        if persist and self._pruned_day != trade_date:
            self._pruned_day = trade_date
            try:
                prune()
            except Exception:  # noqa: BLE001
                logger.warning("RSI 共振訊號清舊資料失敗", exc_info=True)
        with _lock:
            if code not in self._bars:
                self._bars[code] = self._warm(code, trade_date, ts)
            lst = self._bars[code]
            while lst and int(lst[-1]["ts"]) >= ts:
                lst.pop()
            lst.append({"ts": ts, "open": float(bar["open"]), "high": float(bar["high"]), "low": float(bar["low"]), "close": float(bar["close"]), "volume": bar.get("volume") or 0})
            if len(lst) > KEEP_BARS:
                del lst[: len(lst) - KEEP_BARS]
            day, m = _minute(ts)
            if (m + 5) % 15:   # 這根 5 分K 收完還沒湊滿一根 15 分K
                return []
            bars = list(lst)
        k15 = aggregate(bars, 15)
        ev = rs.axis_events([b["open"] for b in k15], [b["high"] for b in k15], [b["low"] for b in k15], [b["close"] for b in k15],
                            [float(b["volume"] or 0) for b in k15], swing=True).get(len(k15) - 1)
        if not ev or ev[0] not in ("L", "S", "FS"):
            return []
        kind = {"L": "AL", "S": "AS", "FS": "FS"}[ev[0]]
        side = 1 if kind == "AL" else -1
        lt = lights(bars, self._daily_closes(code, trade_date), day)
        if full_side(lt) != side:
            return []
        seen = self._seen_set(trade_date, persist)
        tag = (code, _side(kind))
        if tag in seen:
            return []
        seen.add(tag)
        group, name = _group_and_name(code)
        r15 = rs.rsi([b["close"] for b in k15])[-1]
        row = {"tradeDate": trade_date, "code": code, "name": name, "groupName": group, "kind": kind, "barTs": ts + BAR_MS, "price": bars[-1]["close"],
               "stop": round(ev[1], 3), "rsi": round(r15, 1) if r15 is not None else None, "lights": _lights_text(lt)}
        if persist:
            try:
                save_signals([row])
            except Exception:  # noqa: BLE001
                logger.exception("RSI 共振訊號保存失敗 code=%s", code)
        return [row]


_monitor: RsiIntradayMonitor | None = None


def get_rsi_intraday_monitor() -> RsiIntradayMonitor:
    global _monitor
    if _monitor is None:
        _monitor = RsiIntradayMonitor()
    return _monitor
