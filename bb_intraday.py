"""布林擠壓突破・盤中名單（2026-12-10 使用者的核心操作：擠壓後第一根碰上軌／下軌，兩軌要同時張開、而且持續張開，不然是假的）。

每根 5 分K 收完看兩件事（定義在 bb_squeeze.py，跟 K 線圖、盤後選股同一套）：
  5 分K：這一根是不是「擠壓後第一根碰上軌／下軌＋兩軌一起張開」        → U5／D5
         第一根之後繼續追蹤第 2、3、4 根（共四根）：那一根收完，兩軌還在往外張開＝開、沒有＝縮
                                                                        → U5F2O／U5F2S、U5F3O／U5F3S、U5F4O／U5F4S（D5 一樣）
  日線：以前收完的日K＋今天到目前為止的走勢（今天這根還沒收完，最高最低收盤用到這一刻的）
         今天這根是不是「擠壓後第一根碰上軌／下軌＋兩軌一起張開」        → UD／DD（盤中即時；收盤前可能又縮回去，以收盤為準）
         前 1～3 個交易日是第一根：今天是第 2～4 根，13:15 以後（快收盤）才記今天是開還是縮 → UDF2O／UDF2S…（DD 一樣）
         開口突破↑（2026-12-10 使用者：選股名單和提醒也要收）：之前沒擠壓，但今天第一次碰上軌＋兩軌一起張開 → OD（盤中即時）；
         前 1～3 個交易日是開口突破的第一根：一樣 13:15 以後記今天是開還是縮 → ODF2O／ODF2S…。只有日線、只有往上（回測見 bb_squeeze.py）
每檔每天每種只記一次（PRIMARY KEY；追蹤的開／縮算同一種，不會兩個都記），重開機也不會重記。兩軌沒一起張開的（假突破／假跌破）不記，免得名單太長。

跟 RSI 共振（rsi_intraday.py）一樣：market_data_hub 每根 5 分K 收完叫 on_bar_completed，不新增訂閱、不打歷史流量。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import bb_squeeze as bq
from database import get_connection, initialize_database
from otc_index import taipei_trade_date

logger = logging.getLogger("hanstock.bb_intraday")
TW_TZ = timezone(timedelta(hours=8))
BAR_MS = 5 * 60 * 1000
KEEP_BARS = 420          # 每檔留幾根 5 分K：擠壓要看近 125 根的帶寬＋20 根布林，多留一點
HISTORY_BARS = 360       # 第一次看到這檔時，從資料庫補幾根昨天以前的 5 分K
DAILY_BARS = 200         # 日線擠壓用的日K 根數
KIND_NAMES = {
    "U5": "5分K 擠壓突破↑（第一根碰上軌＋兩軌張開）", "D5": "5分K 擠壓跌破↓（第一根碰下軌＋兩軌張開）",
    "UD": "日線 擠壓突破↑（盤中即時）", "DD": "日線 擠壓跌破↓（盤中即時）",
    "OD": "日線 開口突破↑（盤中即時；沒擠壓、第一次碰上軌＋兩軌張開）",
}
FOLLOW_BARS = 3          # 第一根之後再追蹤幾根（共四根）
DAILY_FOLLOW_FROM = 13 * 60 + 15   # 日線的追蹤：幾點以後的 5 分K 才記（今天這根快收完，開／縮才不會變來變去）


def kind_label(kind: str) -> str:
    """U5F2O → 「5分K 擠壓突破↑ 第 2 根：開（兩軌繼續張開）」。"""
    if kind in KIND_NAMES:
        return KIND_NAMES[kind]
    if len(kind) == 5 and kind[2] == "F" and kind[0] in "UDO" and kind[1] in "5D" and kind[4] in "OS":
        head = ("5分K " if kind[1] == "5" else "日線 ") + {"U": "擠壓突破↑", "D": "擠壓跌破↓", "O": "開口突破↑"}[kind[0]]
        return f"{head} 第 {kind[3]} 根：" + ("開（兩軌繼續張開）" if kind[4] == "O" else "縮（縮回）")
    return kind


def kind_base(kind: str) -> str:
    """追蹤的開／縮算同一種（U5F2O、U5F2S → U5F2），一天只記其中一個。"""
    return kind[:4] if len(kind) == 5 and kind[2] == "F" else kind
_table_ready = False
_lock = threading.RLock()


def _schema() -> None:
    global _table_ready
    if _table_ready:
        return
    initialize_database()
    with get_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS bb_squeeze_signals (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL, bar_ts INTEGER NOT NULL,
                price REAL NOT NULL, band REAL, stop REAL, out INTEGER, vol_x REAL, regime TEXT, name TEXT, group_name TEXT, created_at TEXT,
                PRIMARY KEY (trade_date, code, kind)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_bb_squeeze_date ON bb_squeeze_signals (trade_date, bar_ts)")
    _table_ready = True


def save_signals(rows: Iterable[dict[str, Any]]) -> int:
    _schema()
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    data = [(r["tradeDate"], r["code"], r["kind"], int(r["barTs"]), float(r["price"]), r.get("band"), r.get("stop"), 1 if r.get("out") else 0, r.get("volX"),
             r.get("regime", ""), r.get("name", ""), r.get("groupName", ""), now) for r in rows]
    if not data:
        return 0
    with get_connection() as connection:
        cursor = connection.executemany(
            "INSERT OR IGNORE INTO bb_squeeze_signals (trade_date, code, kind, bar_ts, price, band, stop, out, vol_x, regime, name, group_name, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", data)
        return int(cursor.rowcount or 0)


def seen_today(trade_date: str) -> set[tuple[str, str]]:
    """今天已經記過的（代號, 種類）。"""
    _schema()
    with get_connection() as connection:
        rows = connection.execute("SELECT code, kind FROM bb_squeeze_signals WHERE trade_date = ?", (trade_date,)).fetchall()
    return {(r["code"], kind_base(r["kind"])) for r in rows}


def load_signals(trade_date: str, limit: int = 2000) -> list[dict[str, Any]]:
    _schema()
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT code, kind, bar_ts, price, band, stop, out, vol_x, regime, name, group_name FROM bb_squeeze_signals WHERE trade_date = ? ORDER BY bar_ts DESC, code LIMIT ?",
            (str(trade_date)[:10], int(limit))).fetchall()
    return [{"code": r["code"], "kind": r["kind"], "label": kind_label(r["kind"]), "barTs": int(r["bar_ts"]), "price": r["price"], "key": r["band"],
             "band": r["band"], "stop": r["stop"], "out": bool(r["out"]), "volX": r["vol_x"], "regime": r["regime"] or "", "regimeName": bq.REGIME_NAMES.get(r["regime"] or "", ""),
             "name": r["name"] or r["code"], "groupName": r["group_name"]} for r in rows]


def prune(keep_days: int = 10) -> int:
    _schema()
    cutoff = (datetime.now(TW_TZ).date() - timedelta(days=keep_days)).isoformat()
    with get_connection() as connection:
        return int(connection.execute("DELETE FROM bb_squeeze_signals WHERE trade_date < ?", (cutoff,)).rowcount or 0)


def _minute(ts: int) -> tuple[str, int]:
    t = datetime.fromtimestamp(ts / 1000, TW_TZ)
    return t.date().isoformat(), t.hour * 60 + t.minute


def _sma_last(values: list[float], n: int) -> float | None:
    return sum(values[-n:]) / n if len(values) >= n else None


def detect(bars: list[dict[str, Any]], open_too: bool = False) -> list[dict[str, Any]]:
    """一串 K 棒（最後一根是剛收完／正在走的那根）有沒有訊號。
    回 [{"k": "U"|"D"（第一根）或 "UF2O"／"UF2S"…"DF4S"（第一根之後第 2～4 根：O＝兩軌繼續張開、S＝縮回）, "band", "stop", "out", "volX", "regime"}]。
    open_too（日線才開）：沒擠壓的「開口突破↑」也看 → "O"（第一根）、"OF2O"／"OF2S"…（第 2～4 根）。"""
    n = len(bars)
    if n < bq.MIN_BARS + 1:
        return []
    high = [float(b["high"]) for b in bars]
    low = [float(b["low"]) for b in bars]
    close = [float(b["close"]) for b in bars]
    vol = [float(b.get("volume") or 0) for b in bars]
    mid, up, lo = bq.bands(close)
    bw = bq.bandwidth(mid, up, lo)
    i = n - 1
    v20 = sum(vol[i - 20:i]) / 20 if i >= 20 else 0
    reg = bq.regime(_sma_last(close, 5), _sma_last(close, 10), mid[i], _sma_last(close, 60), bq.ema_diff(close)[i])
    out: list[dict[str, Any]] = []
    for side, tag in ((1, "U"), (-1, "D")):
        ev = bq.squeeze_touch(high, low, close, up, lo, bw, i, side)
        if ev and ev["real"]:
            stop = min(low[i - 9:i + 1]) if side > 0 else max(high[i - 9:i + 1])
            out.append({"k": tag, "band": ev["band"], "stop": stop, "out": ev["out"], "volX": round(vol[i] / v20, 1) if v20 > 0 else None, "regime": reg})
        # 繼續追蹤：前 1～3 根是「擠壓後第一根碰軌＋兩軌張開」→ 這一根是第 2～4 根，兩軌還在往外張開＝O（開），沒有＝S（縮）
        for back in range(1, FOLLOW_BARS + 1):
            ev0 = bq.squeeze_touch(high, low, close, up, lo, bw, i - back, side)
            if not ev0 or not ev0["real"]:
                continue
            j = i - back
            stop = min(low[j - 9:j + 1]) if side > 0 else max(high[j - 9:j + 1])   # 停損還是第一根那時候的
            band = up[i] if side > 0 else lo[i]
            out.append({"k": f"{tag}F{back + 1}" + ("O" if bq.opening(up, lo, i) else "S"), "band": band, "stop": stop,
                        "out": (close[i] > band) if side > 0 else (close[i] < band), "volX": round(vol[i] / v20, 1) if v20 > 0 else None, "regime": reg})   # type: ignore[operator]
            break
    if open_too:   # 開口突破↑：沒擠壓、第一次碰上軌＋兩軌一起張開（跟上面的 U 不會同時成立）
        vol_x = round(vol[i] / v20, 1) if v20 > 0 else None
        ev1 = bq.open_touch(high, low, close, up, lo, bw, i)
        if ev1:
            out.append({"k": "O", "band": ev1["band"], "stop": min(low[i - 9:i + 1]), "out": ev1["out"], "volX": vol_x, "regime": reg})
        for back in range(1, FOLLOW_BARS + 1):
            if not bq.open_touch(high, low, close, up, lo, bw, i - back):
                continue
            j = i - back
            out.append({"k": f"OF{back + 1}" + ("O" if bq.opening(up, lo, i) else "S"), "band": up[i], "stop": min(low[j - 9:j + 1]),
                        "out": close[i] > up[i], "volX": vol_x, "regime": reg})   # type: ignore[operator]
            break
    return out


def _group_and_name(code: str) -> tuple[str, str]:
    try:
        from mrl_intraday import _group_and_name as lookup
        return lookup(code)
    except Exception:  # noqa: BLE001
        return "", code


class BbIntradayMonitor:
    def __init__(self, *, load_5m_before: Callable[..., list[dict[str, Any]]] | None = None, load_5m_on: Callable[..., list[dict[str, Any]]] | None = None,
                 load_daily: Callable[[str], list[dict[str, Any]]] | None = None) -> None:
        self._bars: dict[str, list[dict[str, Any]]] = {}
        self._daily: dict[str, tuple[str, list[dict[str, Any]]]] = {}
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
            logger.warning("布林擠壓補歷史 5 分K 失敗 code=%s", code, exc_info=True)
            return []
        merged = {int(b["ts"]): b for b in hist + today}
        return [merged[k] for k in sorted(merged)]

    def _daily_bars(self, code: str, trade_date: str) -> list[dict[str, Any]]:
        """今天以前收完的日K（舊到新）。"""
        hit = self._daily.get(code)
        if hit and hit[0] == trade_date:
            return hit[1]
        try:
            if self._load_daily is not None:
                rows = self._load_daily(code)
            else:
                from daily_bars_store import load_daily_bars
                rows = load_daily_bars(code, DAILY_BARS)
            rows = [b for b in rows if str(b["ts"])[:10] < trade_date]
        except Exception:  # noqa: BLE001
            logger.warning("布林擠壓讀日K 失敗 code=%s", code, exc_info=True)
            rows = []
        self._daily[code] = (trade_date, rows)
        return rows

    def _seen_set(self, trade_date: str, persist: bool) -> set[tuple[str, str]]:
        if trade_date not in self._seen:
            self._seen = {trade_date: seen_today(trade_date) if persist else set()}
        return self._seen[trade_date]

    def on_bar_completed(self, code: str, bar: dict[str, Any], *, persist: bool = True) -> list[dict[str, Any]]:
        """一根完整的 5 分K（bar-start ts）。有新訊號才回傳（也存進 bb_squeeze_signals）。"""
        code = str(code).strip().upper()
        ts = int(bar["ts"])
        trade_date = taipei_trade_date(ts + BAR_MS)
        if persist and self._pruned_day != trade_date:
            self._pruned_day = trade_date
            try:
                prune()
            except Exception:  # noqa: BLE001
                logger.warning("布林擠壓訊號清舊資料失敗", exc_info=True)
        with _lock:
            if code not in self._bars:
                self._bars[code] = self._warm(code, trade_date, ts)
            lst = self._bars[code]
            while lst and int(lst[-1]["ts"]) >= ts:
                lst.pop()
            lst.append({"ts": ts, "open": float(bar["open"]), "high": float(bar["high"]), "low": float(bar["low"]), "close": float(bar["close"]), "volume": bar.get("volume") or 0})
            if len(lst) > KEEP_BARS:
                del lst[: len(lst) - KEEP_BARS]
            bars = list(lst)
        found: list[tuple[str, dict[str, Any]]] = [(ev["k"][0] + "5" + ev["k"][1:], ev) for ev in detect(bars)]
        # 日線：以前的日K＋今天到這一刻的走勢。第一根隨時記；第 2～4 根（前幾天是第一根）等 13:15 以後才記今天是開還是縮
        today = [b for b in bars if taipei_trade_date(int(b["ts"]) + BAR_MS) == trade_date]
        past = self._daily_bars(code, trade_date)
        if today and len(past) >= bq.MIN_BARS:
            day_bar = {"ts": trade_date, "open": today[0]["open"], "high": max(b["high"] for b in today), "low": min(b["low"] for b in today),
                       "close": today[-1]["close"], "volume": sum(float(b.get("volume") or 0) for b in today)}
            late = _minute(ts)[1] >= DAILY_FOLLOW_FROM
            for ev in detect(past + [day_bar], open_too=True):
                if ev["k"] in ("U", "D", "O") or late:
                    found.append((ev["k"][0] + "D" + ev["k"][1:], {**ev, "volX": None}))   # 今天的量還沒走完，不比
        if not found:
            return []
        seen = self._seen_set(trade_date, persist)
        group, name = _group_and_name(code)
        rows = []
        for kind, ev in found:
            if (code, kind_base(kind)) in seen:
                continue
            seen.add((code, kind_base(kind)))
            rows.append({"tradeDate": trade_date, "code": code, "name": name, "groupName": group, "kind": kind, "barTs": ts + BAR_MS, "price": bars[-1]["close"],
                         "band": round(float(ev["band"]), 3), "stop": round(float(ev["stop"]), 3), "out": bool(ev["out"]), "volX": ev.get("volX"), "regime": ev.get("regime", "")})
        if rows and persist:
            try:
                save_signals(rows)
            except Exception:  # noqa: BLE001
                logger.exception("布林擠壓訊號保存失敗 code=%s", code)
        return rows


_monitor: BbIntradayMonitor | None = None


def get_bb_intraday_monitor() -> BbIntradayMonitor:
    global _monitor
    if _monitor is None:
        _monitor = BbIntradayMonitor()
    return _monitor
