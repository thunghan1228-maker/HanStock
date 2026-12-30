"""選股頁「ETF 專區」的名單（2026-12-30 使用者：只看 ETF 自己，用同一套量價、指標、均線、K線條件去篩）。給 /api/hub/etf-list。

  - 哪些算 ETF：代號 00 開頭、4～6 碼（0050、00878、006208、00679B、00631L…）。02 開頭的 ETN 不算。
  - 名單＝最近十個交易日有日K的；那一天沒成交的照列、量是 0、沒有漲跌（條件名單 pick_conds 只列那天有成交的）。
  - 類型用代號最後一個字母分（證交所、櫃買的編碼規則）：L、M 槓桿，R、S 反向，B、C 債券，D 主動式的債券（算債券），A 主動式（股票），
    U、V 期貨商品，T 多資產平衡，K 加掛外幣，沒有字母＝股票型。
  - 漲跌跟參考價比：除息、分割那天＝前一天收盤 × 那天的還原因子（flip_live 那一份事件），跟天燈名單一樣。成交值＝收盤 × 張數，是估的。
  - 只讀資料庫，不連外、不問永豐。
"""

from __future__ import annotations

import html
import re
import threading
import time
from typing import Any

from database import get_connection

CODE = re.compile(r"00\d{2}(\d{1,2}|\d[A-Z])?\Z")
KINDS = {"": "股票型", "A": "主動式", "B": "債券", "C": "債券", "D": "債券", "L": "槓桿", "M": "槓桿", "R": "反向", "S": "反向", "U": "期貨商品", "V": "期貨商品",
         "T": "平衡型", "K": "外幣"}
FIELDS = ["code", "name", "mkt", "kind", "close", "chg", "pct", "vol", "v20", "vr", "value", "foreign", "trust", "dealer"]
NOTE = ("mkt＝市（上市）、櫃（上櫃）；chg、pct 跟參考價比（除息、分割那天已經換算）；vol、v20 是張數，v20＝含當天的 20 日均量；vr＝量比，當天的量 ÷ 前 20 個交易日的平均（不含當天，跟「量比大於幾」同一種算法）；value＝收盤 × 張數，億元，估的；"
        "foreign、trust、dealer＝三大法人那天買賣超張數，instDate 是哪一天的，那天還沒公布＝null。只是名單，不是買賣訊號。")
RECENT = 10                 # 最近幾個交易日有成交的才列
KEEP_SECONDS = 60
_lock = threading.Lock()
_kept: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def is_etf(code: str) -> bool:
    return CODE.match(code) is not None


def kind_of(code: str) -> str:
    return KINDS.get(code[-1] if code[-1].isalpha() else "", "其他")


def _build(day: str, first: str, start: str) -> list[list[Any]]:
    """day＝哪一天、first＝最近十個交易日最早那天、start＝算 20 日均量要從哪天讀。"""
    import flip_live

    bars: dict[str, list[tuple[str, float, float]]] = {}
    with get_connection() as connection:
        for code, at, close, volume in connection.execute(
                "SELECT stock_code, substr(bar_time, 1, 10), close, volume FROM bars_1d WHERE stock_code >= '00' AND stock_code < '01' AND bar_time >= ? AND bar_time < ? ORDER BY bar_time",
                (start, day + "z")):
            if is_etf(str(code)) and close:
                bars.setdefault(str(code), []).append((str(at), float(close), float(volume or 0)))
        known = {str(c): (str(n or ""), str(m or "")) for c, n, m in connection.execute("SELECT stock_code, stock_name, market FROM stocks WHERE stock_code >= '00' AND stock_code < '01'")}
        inst = _institutions(connection, day)
    listed = {c: b for c, b in bars.items() if b[-1][0] >= first}
    events = flip_live._load_events(sorted(listed))
    out = []
    for code, rows in listed.items():
        name, market = known.get(code, ("", ""))
        (last, close, volume), before = rows[-1], rows[-2] if len(rows) > 1 else None
        traded = last == day and volume > 0
        chg = pct = None
        if traded and before:
            ref = before[1]
            for when, factor in events.get(code, ()):
                if before[0] < when <= day:
                    ref *= factor
            chg, pct = round(close - ref, 2), round((close / ref - 1) * 100, 2)
        volume = volume if traded else 0.0
        recent, prior = [v for _d, _c, v in rows[-20:]], [v for _d, _c, v in rows[-21:-1]]
        out.append([code, html.unescape(name) if name and name != code else "", {"TSE": "市", "OTC": "櫃"}.get(market, ""), kind_of(code), close, chg, pct, int(volume),
                    round(sum(recent) / 20) if len(recent) == 20 else None,
                    round(volume * 20 / sum(prior), 2) if traded and len(prior) == 20 and sum(prior) > 0 else None, round(close * volume / 1e5, 3), *inst.get(code, (None, None, None))])
    out.sort(key=lambda r: (-r[FIELDS.index("value")], r[0]))
    return out


def _institutions(connection: Any, day: str) -> dict[str, tuple[int, int, int]]:
    from chips_daily import _lots, _schema      # 資料庫存的是股，這裡跟端點一樣回張

    _schema(connection)
    return {str(c): (_lots(f), _lots(t), _lots(d)) for c, f, t, d in connection.execute(
        "SELECT stock_code, foreign_net, trust_net, dealer_net FROM institutional_daily WHERE trade_date = ? AND stock_code >= '00' AND stock_code < '01'", (day,))}


def payload(day: str | None = None) -> dict[str, Any]:
    import database
    import pick_conds
    from daily_bars_store import recent_bar_dates

    dates = recent_bar_dates(RECENT + 25)
    if day is None:
        day = pick_conds._which(None, "d", pick_conds.ETF + "d")[1] or (dates[0] if dates else None)
    base = {"date": day, "prev": None, "fields": FIELDS, "note": NOTE}
    if day not in dates[:RECENT]:
        return {"status": "none", **base, "instDate": None, "rows": []}
    key, now = (str(database.DATABASE_PATH), day), time.monotonic()
    with _lock:
        hit = _kept.get(key)
        if hit and now - hit[0] < KEEP_SECONDS:
            return hit[1]
    at = dates.index(day)
    span = dates[at:]
    base["prev"] = span[1] if len(span) > 1 else None            # 前一個交易日：網頁「前一天」那顆用
    rows = _build(day, span[min(RECENT, len(span)) - 1], span[min(20 + RECENT, len(span)) - 1])
    out = {"status": "ok", **base, "instDate": day if any(r[FIELDS.index("foreign")] is not None for r in rows) else None, "rows": rows}
    with _lock:
        if len(_kept) > 6:
            _kept.clear()
        _kept[key] = (now, out)
    return out
