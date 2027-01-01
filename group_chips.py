"""族群指數（細產業、產業、XQ 細產業、網站族群）每天的籌碼：成分股加總（2027-01-01 使用者：點族群開指數 K 線圖，下面的主力、外資、投信、融資、連買天數都是空的，要補上）。

欄位名稱跟個股日K（/api/hub/bars1d）一樣，網頁的副圖直接用得上；沒有＝None：
- foreignNet／trustNet／dealerNet／instNet：外資、投信、自營商、外資＋投信買賣超（張）。每檔先四捨五入成張再加，跟個股圖上看到的對得起來
- foreignAmt／trustAmt／brokerAmt：外資、投信、分點主力買賣超（億元；張數 × 當天收盤價）。成分股股價差很多，張數加起來會被低價股蓋過去，看金額比較準
- brokerNet：分點主力買賣超（張；買超前 15 大分點 − 賣超前 15 大分點）；brokerCnt：收集派發（賣出家數 − 買進家數）。兩份都是 tw-groups 每晚整理好的（data 分支）
- marginBal／shortBal／sblBal：融資、融券、借券賣出餘額（張）

那天有資料的成分股，成交值要占全部成分股八成以上才給（上市、上櫃公布時間不一樣，只到一半就先不給，免得拿半份當全部）。
法人買賣超例外：上市、上櫃的官方表都到齊的日子，表上沒有的股票就是法人沒有買賣，當 0、一定給。2026-09-08 以前的官方表在 old_chips（沒搬進來的日子用 stock_models 補過的）。
餘額不能直接加：補資料的那天多了幾檔，整條線會憑空跳一階。所以用「最新一天的合計」往前扣每檔自己每天的增減（沒有資料的那幾天當成沒有變）。
只讀資料庫和 data 分支，不抓永豐、不抓 FinMind。"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from database import get_connection

logger = logging.getLogger("hanstock.group_chips")
COVER = 0.8                    # 有資料的成分股要占當天成交值的幾成
COUNT_FILE = "broker-count/hist.json"   # {date, days: [日期…], rows: {代號: [跟 days 對齊；沒有＝null]}}
COUNT_TTL, COUNT_RETRY = 600, 120
CACHE_TTL, CACHE_MAX = 300, 40
FIELDS = ("instNet", "foreignNet", "trustNet", "dealerNet", "foreignAmt", "trustAmt", "brokerNet", "brokerAmt", "brokerCnt", "marginBal", "shortBal", "sblBal")

_lock = threading.Lock()
_count: dict[str, Any] = {"at": None, "ok": False, "days": [], "rows": {}}
_cache: OrderedDict[tuple, tuple[float, dict[str, dict[str, Any]]]] = OrderedDict()
_full: set[str] = set()          # 上市、上櫃的法人表都到齊的日子（只會變多，看過的不再看）


def _marks(codes: list[str]) -> str:
    return ",".join("?" for _ in codes)


def _main() -> dict[str, Any]:
    """分點主力：跟上榜次數用同一份（stair_streak 已經在記憶體裡）；還沒有就現在抓一次。"""
    import stair_streak

    got = stair_streak._main_now()
    return got if got["days"] else dict(stair_streak.main_history())


def _counts() -> dict[str, Any]:
    from chips_daily import _default_fetcher, _mirror_url

    now = time.monotonic()
    if _count["at"] is not None and now - _count["at"] < (COUNT_TTL if _count["ok"] else COUNT_RETRY):
        return dict(_count)
    try:
        got = _default_fetcher(_mirror_url(COUNT_FILE, volatile=True), timeout=8)
        days, rows = [str(d) for d in got["days"]], got["rows"]
        if not days or days != sorted(set(days)) or not isinstance(rows, dict) or not rows:
            raise ValueError("格式不對")
        _count.update({"ok": True, "days": days, "rows": {str(c): v for c, v in rows.items() if isinstance(v, list) and len(v) == len(days)}})
    except Exception as error:  # noqa: BLE001  # 附加的：讀不到就沿用上一份
        _count["ok"] = False
        logger.warning("族群籌碼：收集派發讀不到（%s）", f"{type(error).__name__}: {error}"[:160])
    _count["at"] = now
    return dict(_count)


def _put(out: dict[str, dict[str, Any]], day: str, field: str, value: Any) -> None:
    out.setdefault(day, {})[field] = value


def _full_days(connection) -> set[str]:
    """整個市場的法人表都有的日子：表上沒有的股票＝那天法人沒有買賣。"""
    days = {str(r[0]) for r in connection.execute("SELECT DISTINCT trade_date FROM institutional_daily").fetchall()}
    for day in days - _full:
        if connection.execute("SELECT COUNT(DISTINCT market) FROM institutional_daily WHERE trade_date = ?", (day,)).fetchone()[0] >= 2:
            _full.add(day)
    return _full | {str(r[0]) for r in connection.execute("SELECT trade_date FROM old_chips_days").fetchall()}


def _institutions(connection, codes: list[str], since: str, out: dict[str, dict[str, Any]]) -> None:
    """法人買賣超：官方表優先，沒有的日子用回補的（跟 stock_models.daily_extras 一樣）。"""
    marks, full = _marks(codes), _full_days(connection)
    rows = connection.execute(
        f"""WITH px AS MATERIALIZED (SELECT stock_code AS c, substr(bar_time, 1, 10) AS d, close AS p, close * volume AS v FROM bars_1d WHERE stock_code IN ({marks}) AND bar_time >= ?),
            net AS MATERIALIZED (
                SELECT stock_code AS c, trade_date AS d, foreign_net AS f, trust_net AS t, dealer_net AS n FROM institutional_daily WHERE stock_code IN ({marks}) AND trade_date >= ?
                UNION ALL
                SELECT o.stock_code, o.trade_date, o.foreign_net, o.trust_net, o.dealer_net FROM old_chips_daily o WHERE o.stock_code IN ({marks}) AND o.trade_date >= ?
                  AND NOT EXISTS (SELECT 1 FROM institutional_daily i WHERE i.trade_date = o.trade_date AND i.stock_code = o.stock_code)
                UNION ALL
                SELECT m.stock_code, m.trade_date, m.foreign_net, m.trust_net, m.dealer_net FROM model_inst_daily m WHERE m.stock_code IN ({marks}) AND m.trade_date >= ?
                  AND m.trade_date NOT IN (SELECT trade_date FROM old_chips_days)
                  AND NOT EXISTS (SELECT 1 FROM institutional_daily i WHERE i.trade_date = m.trade_date AND i.stock_code = m.stock_code))
            SELECT px.d, SUM(px.v), SUM(CASE WHEN net.c IS NULL THEN 0 ELSE px.v END), SUM(ROUND(f / 1000.0)), SUM(ROUND(t / 1000.0)), SUM(ROUND(n / 1000.0)),
                   SUM(ROUND((f + t) / 1000.0)), SUM(f * p) / 1e8, SUM(t * p) / 1e8
            FROM px LEFT JOIN net ON net.c = px.c AND net.d = px.d GROUP BY px.d""",
        (*codes, since, *codes, since, *codes, since, *codes, since)).fetchall()
    for day, total, have, f, t, n, ft, fa, ta in map(tuple, rows):
        if str(day) in full:
            f, t, n, ft, fa, ta = (x or 0 for x in (f, t, n, ft, fa, ta))
        elif f is None or not total or have < total * COVER:
            continue
        for field, value in (("foreignNet", int(f)), ("trustNet", int(t)), ("dealerNet", int(n)), ("instNet", int(ft)), ("foreignAmt", round(fa, 3)), ("trustAmt", round(ta, 3))):
            _put(out, str(day), field, value)


def _balance(connection, sql: str, params: tuple, field: str, out: dict[str, dict[str, Any]]) -> None:
    """sql＝每檔每天的餘額（欄位 c, d, b）→ 每天的合計：最新的合計往前扣每天的增減。"""
    base = f"WITH raw AS MATERIALIZED ({sql}) "
    total = connection.execute(base + "SELECT SUM(b) FROM (SELECT b, ROW_NUMBER() OVER (PARTITION BY c ORDER BY d DESC) AS k FROM raw) WHERE k = 1", params).fetchone()[0]
    if total is None:
        return
    level = int(total)
    for day, move in map(tuple, connection.execute(base + "SELECT d, SUM(b - was) FROM (SELECT d, b, LAG(b) OVER (PARTITION BY c ORDER BY d) AS was FROM raw) GROUP BY d ORDER BY d DESC", params).fetchall()):
        _put(out, str(day), field, level)
        level -= int(move or 0)


def _branches(connection, codes: list[str], out: dict[str, dict[str, Any]]) -> None:
    """分點主力、收集派發：data 分支那兩份（2026-10-19 以後）。"""
    for feed, net, amount in ((_main(), "brokerNet", "brokerAmt"), (_counts(), "brokerCnt", None)):
        rows = {c: feed["rows"][c] for c in codes if c in feed["rows"]}
        if not rows:
            continue
        price: dict[str, dict[str, tuple[float, float]]] = {}
        for code, day, close, value in map(tuple, connection.execute(
                f"SELECT stock_code, substr(bar_time, 1, 10), close, close * volume FROM bars_1d WHERE stock_code IN ({_marks(codes)}) AND bar_time >= ?", (*codes, feed["days"][0])).fetchall()):
            price.setdefault(str(day), {})[str(code)] = (float(close or 0), float(value or 0))
        for i, day in enumerate(feed["days"]):
            today = price.get(day)
            got = [(v[i], today[c]) for c, v in rows.items() if today and c in today and isinstance(v[i], (int, float))]
            total = sum(v for _, v in today.values()) if today else 0
            if not got or total <= 0 or sum(p[1] for _, p in got) < total * COVER:
                continue
            _put(out, day, net, int(sum(n for n, _ in got)))
            if amount:
                _put(out, day, amount, round(sum(n * p[0] for n, p in got) / 1e5, 3))


def daily(codes: list[str], since: str) -> dict[str, dict[str, Any]]:
    """{日期: {欄位: 數字}}；codes＝成分股，since＝從哪一天起。算好的留 5 分鐘。"""
    codes = sorted({str(c).strip().upper() for c in codes if str(c).strip()})
    if not codes:
        return {}
    key, now = (tuple(codes), since), time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            _cache.move_to_end(key)
            return hit[1]
    from chips_daily import _schema as chips_schema
    from margin_balance import _schema as margin_schema
    from old_chips import schema as old_schema
    from sbl_balance import _schema as sbl_schema
    from stock_models import _schema as model_schema

    out: dict[str, dict[str, Any]] = {}
    marks = _marks(codes)
    with get_connection() as connection:
        for schema in (model_schema, chips_schema, margin_schema, sbl_schema, old_schema):
            schema(connection)
        _institutions(connection, codes, since, out)
        for column, was, table, field in (("margin_balance", "margin", "model_margin_daily", "marginBal"), ("short_balance", "short", "model_short_daily", "shortBal")):
            _balance(connection, f"""SELECT stock_code AS c, trade_date AS d, {column} AS b FROM margin_daily WHERE stock_code IN ({marks}) AND trade_date >= ?
                UNION ALL SELECT o.stock_code, o.trade_date, o.{was} FROM old_chips_daily o WHERE o.stock_code IN ({marks}) AND o.trade_date >= ? AND o.{was} IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM margin_daily g WHERE g.trade_date = o.trade_date AND g.stock_code = o.stock_code)
                UNION ALL SELECT m.stock_code, m.trade_date, m.balance FROM {table} m WHERE m.stock_code IN ({marks}) AND m.trade_date >= ?
                  AND m.trade_date NOT IN (SELECT trade_date FROM old_chips_days)
                  AND NOT EXISTS (SELECT 1 FROM margin_daily g WHERE g.trade_date = m.trade_date AND g.stock_code = m.stock_code)""", (*codes, since, *codes, since, *codes, since), field, out)
        _balance(connection, f"SELECT stock_code AS c, trade_date AS d, (balance + 500) / 1000 AS b FROM sbl_daily WHERE stock_code IN ({marks}) AND trade_date >= ?", (*codes, since), "sblBal", out)
        try:
            _branches(connection, codes, out)
        except Exception:  # noqa: BLE001  # 附加的：讀不到，法人、融資照給
            logger.exception("族群籌碼：分點主力加總失敗")
    with _lock:
        _cache[key] = (now, out)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)
    return out


def attach(bars: list[dict[str, Any]], codes: list[str]) -> list[dict[str, Any]]:
    """族群指數的每一根日K補上當天的籌碼；算不出來就照原樣（圖照開）。"""
    if not bars or not codes:
        return bars
    try:
        got = daily(codes, str(bars[0]["ts"])[:10])
    except Exception:  # noqa: BLE001
        logger.exception("族群籌碼加總失敗")
        return bars
    for bar in bars:
        day = got.get(str(bar["ts"])[:10]) or {}
        for field in FIELDS:
            bar[field] = day.get(field)
    return bars
