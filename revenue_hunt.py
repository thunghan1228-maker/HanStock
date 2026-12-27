"""營收獵股＋個股營收卡（2026-12-17 使用者：照「先探 VIP 營收獵股班｜④ 個股營收圖」做個股營收卡，再加營收排行、選股）。

全市場（上市＋上櫃，4 碼一般股＋KY；ETF、特別股不算）每檔一列，各家用自己最新一個已公布月份（每月 1～10 號陸續公布，
各家可能不同月；比全市場最新月份還舊兩個月以上的＝下市／停止公布，不列）。算法在 revenue_metrics，個股營收卡
（/api/hub/revenue-chart 的 card）用同一套、同一份資料，兩邊數字一樣。

資料都是我們自己已經存的表（不打 FinMind、不打永豐）：
- 月營收序列：觀測站營收彙總表 revenue_month（千元）優先，沒有的月份才用 FinMind 回補的 model_revenue、個股營收圖抓過的
  revenue_chart_cache（元）補。
- 單季毛利率／營益率：季報彙總表 financials.all_singles()，最新一季跟去年同季。
- 單季 EPS、去年同季、近 4 季 EPS、近 8 季高低：同一份季報（financials.eps_summary）；本益比、殖利率、股價淨值比：交易所每天公布的
  stock_pe_daily（上市證交所、上櫃櫃買，各用自己最近一天；最外層 peDate＝比較新的那天）。選股頁「EPS・本益比」那一組用（2026-12-25）。
- 收盤（未還原）、近 5 日平均成交值：日K bars_1d（成交量是「張」：收盤 × 張數 × 1000 ÷ 1 億＝億元）。
- 離月線／年線、均線分數：黑龍表 heilong_daily（分割減資還原、除權息不還原的價，每檔自己最近 20／240 根；不足 240 根年線 → null），
  跟全站均線分數同一份。黑龍表要等收盤後日報（15:05 起）才有當天，日K上市 13:30 就有 → 日K比黑龍表剛好新一天時離月線／年線用當天收盤補算
  （_ma_on_price_day），maDate＝這兩個數字實際算到哪一天；均線分數 score2 不補算、仍是黑龍表那天（payload 的 techDate）。
- 籌碼分數：個股健檢 checkup_daily 最新一天的 scores.chip（0～100）。
- 族群：brew_launch_history.group_and_name；同族群（沒有族群就用同產業別）當月年增中位數。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import revenue_metrics as rm
from database import get_connection, initialize_database

logger = logging.getLogger("hanstock.revenue_hunt")
TW_TZ = timezone(timedelta(hours=8))
CACHE_SECONDS = 600
PRICE_DAYS = 10               # 收盤、5 日均成交值：看最近 10 個交易日的日K
VAL_DAYS = 5
MA_SHORT, MA_LONG = 20, 240
MA_GUARD_PCT = 11.0           # 補算均線時，當天收盤跟黑龍表最後一根差超過這個 %（漲跌停 10%）＝疑似還原事件還沒入表，不補算
BATCH = 400
MARKET_LABEL = {"TSE": "上市", "OTC": "上櫃"}
FIELDS = ["code", "name", "market", "industry", "group", "ym", "revYi", "yoy", "mom", "cumYoy", "y1", "y2", "y3",
          "streak", "turnYm", "gm", "gmLY", "om", "omLY", "close", "ma20Pct", "ma240Pct", "score2", "chip",
          "revScore", "nextLowYi", "val5", "groupMedYoy", "maDate",
          # 2026-12-25 使用者：選股頁要能勾 EPS、本益比——最新一季（epsQ）的單季 EPS、去年同季、近 4 季合計、
          # 近 8 季的高低（epsHi：1 最高／-1 最低／0）、交易所公布的本益比、殖利率 %、股價淨值比（日期在最外層 peDate）。只加在最後面，舊的前端照欄名讀不受影響。
          "epsQ", "eps", "epsLY", "eps4", "epsHi", "pe", "dy", "pbr"]
CARD_FIELDS = ["ym", "revYi", "yoy", "y3", "mom", "cumYoy", "streak", "turnYm", "nextLow", "gm", "gmLY", "om", "omLY",
               "season", "seasonLY", "close", "closeDate", "ma20Pct", "ma240Pct", "score2", "chip", "val5", "revScore",
               "revParts", "group", "industry", "note", "groupMedYoy", "groupN", "maDate"]

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "key": None, "data": None}


def _common_stock(code: str) -> bool:
    from chips_daily import _COMMON_STOCK   # 4 碼、不是 0 開頭（ETF 00xx、特別股 2881A 這類都不算）

    return bool(_COMMON_STOCK.match(code))


def _select(connection, sql: str, column: str, codes: list[str] | None, params: tuple = ()) -> list[sqlite3.Row]:
    """codes=None：全部；給代號就分批 IN（sql 本身已經有 WHERE 就用 AND 接）。"""
    if codes is None:
        return connection.execute(sql, params).fetchall()
    joiner = " AND " if " WHERE " in sql.upper() else " WHERE "
    out: list[sqlite3.Row] = []
    for start in range(0, len(codes), BATCH):
        batch = codes[start:start + BATCH]
        out += connection.execute(f"{sql}{joiner}{column} IN ({','.join('?' for _ in batch)})", (*params, *batch)).fetchall()
    return out


# ------------------------------------------------------------------ 讀資料（一次整批，不逐檔查）

def load_revenue(codes: list[str] | None = None) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, dict[str, Any]], str | None]:
    """({代號: 營收序列}, {代號: 觀測站最新那列的 name／market／industry／ym}, 全市場最新月份)。"""
    from revenue_rank import _schema as revenue_schema

    initialize_database()
    with get_connection() as connection:
        revenue_schema(connection)
        latest = connection.execute("SELECT MAX(ym) AS m FROM revenue_month").fetchone()["m"]
        mops = _select(connection, "SELECT code, ym, market, name, industry, rev, prev_rev, last_year_rev, cum_rev, cum_last, note FROM revenue_month",
                       "code", codes)
        try:
            model = _select(connection, "SELECT stock_code, ym, revenue FROM model_revenue", "stock_code", codes)
        except sqlite3.OperationalError:   # 股票模型還沒建表
            model = []
        try:
            charts = _select(connection, "SELECT code, revenue FROM revenue_chart_cache", "code", codes)
        except sqlite3.OperationalError:   # 還沒人點過個股營收圖
            charts = []
    by_code: dict[str, list[dict[str, Any]]] = {}
    info: dict[str, dict[str, Any]] = {}
    for r in mops:
        code = str(r["code"]).strip().upper()
        row = dict(r)
        by_code.setdefault(code, []).append(row)
        if code not in info or row["ym"] > info[code]["ym"]:
            info[code] = {"ym": row["ym"], "name": row["name"], "market": row["market"], "industry": row["industry"]}
    finmind: dict[str, dict[str, float]] = {}
    for r in model:
        finmind.setdefault(str(r["stock_code"]).strip().upper(), {})[str(r["ym"])] = r["revenue"]
    chart: dict[str, dict[str, float]] = {}
    for r in charts:
        try:
            got = json.loads(r["revenue"])
        except (TypeError, ValueError):
            continue
        if isinstance(got, dict):
            chart[str(r["code"]).strip().upper()] = got
    wanted = set(codes) if codes is not None else set(by_code)
    series = {code: rm.build_series(by_code.get(code, []), finmind.get(code, {}), chart.get(code, {})) for code in wanted}
    return {c: s for c, s in series.items() if s}, info, latest


def load_tech(codes: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """{代號: {date, score2, ma20Pct, ma240Pct, last, sShort, cShort, sLong, cLong}}：黑龍表每檔自己最近 240 根（還原價）。
    last＝黑龍表最後一根的收盤；sShort／cShort、sLong／cLong＝最近 19／239 根的收盤加總與根數（補算到當天收盤用，見 _ma_on_price_day）。"""
    from heilong_backtest import _schema as heilong_schema

    where = ""
    params: tuple = ()
    if codes is not None:
        if not codes:
            return {}
        where = f" WHERE stock_code IN ({','.join('?' for _ in codes)})"
        params = tuple(codes)
    initialize_database()
    with get_connection() as connection:
        heilong_schema(connection)
        rows = connection.execute(
            f"""SELECT stock_code, MAX(CASE WHEN rn = 1 THEN trade_date END) AS d, MAX(CASE WHEN rn = 1 THEN close END) AS close,
                       MAX(CASE WHEN rn = 1 THEN score2 END) AS score2,
                       AVG(CASE WHEN rn <= {MA_SHORT} THEN close END) AS ma_short, SUM(rn <= {MA_SHORT}) AS n_short,
                       SUM(CASE WHEN rn <= {MA_SHORT - 1} THEN close END) AS s_short, SUM(rn <= {MA_SHORT - 1}) AS c_short,
                       SUM(CASE WHEN rn <= {MA_LONG - 1} THEN close END) AS s_long, SUM(rn <= {MA_LONG - 1}) AS c_long,
                       AVG(close) AS ma_long, COUNT(*) AS n_long
                FROM (SELECT stock_code, trade_date, close, score2,
                             ROW_NUMBER() OVER (PARTITION BY stock_code ORDER BY trade_date DESC) AS rn
                      FROM heilong_daily{where})
                WHERE rn <= {MA_LONG} GROUP BY stock_code""",
            params,
        ).fetchall()
    out = {}
    for r in rows:
        close = float(r["close"]) if r["close"] else None
        out[str(r["stock_code"]).strip().upper()] = {
            "date": r["d"], "score2": int(r["score2"]) if r["score2"] is not None else None,
            "ma20Pct": rm.ma_pct(close, r["ma_short"]) if r["n_short"] >= MA_SHORT else None,
            "ma240Pct": rm.ma_pct(close, r["ma_long"]) if r["n_long"] >= MA_LONG else None,
            "last": close, "sShort": r["s_short"], "cShort": int(r["c_short"] or 0), "sLong": r["s_long"], "cLong": int(r["c_long"] or 0),
        }
    return out


def load_prices(codes: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """{代號: {close, date, val5}}：日K（未還原）最新收盤、每檔自己最近 5 根的平均成交值（億；成交量是張）。
    成交值用未還原收盤＝當天真的成交金額。黑龍表 heilong_daily.val5（全站其他成交值濾網用的）是還原價算的，
    公式一樣，只有最近 5 天內有除權息時舊那幾天會差一點；這裡的 5 日均成交值以這個（未還原）為準。"""
    from daily_bars_store import recent_bar_dates

    dates = recent_bar_dates(PRICE_DAYS)
    if not dates or (codes is not None and not codes):
        return {}
    with get_connection() as connection:
        rows = _select(connection, "SELECT stock_code, substr(bar_time, 1, 10) AS d, close, volume FROM bars_1d WHERE bar_time >= ?",
                       "stock_code", codes, (dates[-1],))
    bars: dict[str, list[tuple[str, float, float]]] = {}
    for r in rows:
        if r["close"] is None:
            continue
        bars.setdefault(str(r["stock_code"]).strip().upper(), []).append((str(r["d"]), float(r["close"]), float(r["volume"] or 0)))
    out = {}
    for code, items in bars.items():
        items.sort()
        last = items[-VAL_DAYS:]
        out[code] = {"close": round(items[-1][1], 2), "date": items[-1][0],
                     "val5": round(sum(c * v * 1000 for _, c, v in last) / len(last) / 1e8, 2)}
    return out


def load_chip(codes: list[str] | None = None) -> tuple[dict[str, int], str | None]:
    """({代號: 籌碼分數}, 日期)：個股健檢最新一天的 scores.chip。"""
    from stock_checkup import _schema as checkup_schema

    initialize_database()
    with get_connection() as connection:
        checkup_schema(connection)
        day = connection.execute("SELECT MAX(trade_date) AS d FROM checkup_daily").fetchone()["d"]
        if not day or (codes is not None and not codes):
            return {}, day
        try:
            rows = _select(connection, "SELECT stock_code, json_extract(payload, '$.scores.chip') AS chip FROM checkup_daily WHERE trade_date = ?",
                           "stock_code", codes, (day,))
            pairs = [(r["stock_code"], r["chip"]) for r in rows]
        except sqlite3.OperationalError:   # 沒有 JSON 函式（或有壞掉的 payload）：自己解析
            rows = _select(connection, "SELECT stock_code, payload FROM checkup_daily WHERE trade_date = ?", "stock_code", codes, (day,))
            pairs = []
            for r in rows:
                try:
                    pairs.append((r["stock_code"], ((json.loads(r["payload"]) or {}).get("scores") or {}).get("chip")))
                except (TypeError, ValueError, AttributeError):
                    continue
    out = {}
    for code, chip in pairs:
        if isinstance(chip, (int, float)) and not isinstance(chip, bool):
            out[str(code).strip().upper()] = int(chip)
    return out, day


# ------------------------------------------------------------------ 計算

def _prev_month(ym: str) -> str:
    return rm.ym_add(ym, -1)


def _revenue_records(codes: list[str] | None, keep: str | None = None) -> tuple[dict[str, dict[str, Any]], str | None]:
    """營收面＋族群＋同族群年增中位數：{代號: 紀錄}、全市場最新月份。
    只留 4 碼一般股（含 KY）、最新月份不早於全市場最新月份的上一個月的；keep＝這檔一定留（個股營收卡）。"""
    from brew_launch_history import group_and_name

    series_by, info, latest = load_revenue(codes)
    start = _prev_month(latest) if latest else None
    records: dict[str, dict[str, Any]] = {}
    for code, series in series_by.items():
        metrics = rm.revenue_metrics(series)
        if not metrics:
            continue
        if code != keep and (not _common_stock(code) or not start or metrics["ym"] < start):
            continue
        meta = info.get(code, {})
        group, gname = group_and_name(code)
        y = {m: rm.yoy_of(series, m) for m in (rm.ym_add(metrics["ym"], -2), rm.ym_add(metrics["ym"], -1))}
        records[code] = {
            "code": code, "name": meta.get("name") or (gname if gname != code else code),
            "market": MARKET_LABEL.get(meta.get("market"), meta.get("market")), "industry": meta.get("industry") or "", "group": group or "",
            **metrics, "y1": y[rm.ym_add(metrics["ym"], -2)], "y2": y[rm.ym_add(metrics["ym"], -1)], "y3": metrics["yoy"],
            "y3list": metrics["y3"], "nextLowYi": metrics["nextLow"]["yi"] if metrics["nextLow"] else None,
        }
    meds = rm.group_medians((c, r["group"], r["industry"], r["ym"], r["yoy"]) for c, r in records.items())
    for code, (med, n) in meds.items():
        records[code]["groupMedYoy"], records[code]["groupN"] = med, n
    return records, latest


def _ma_on_price_day(t: dict[str, Any], p: dict[str, Any], dates: list[str], events: dict[str, list[tuple[str, float]]] | None,
                     code: str) -> tuple[float | None, float | None, str | None]:
    """(ma20Pct, ma240Pct, maDate)：離月線、年線算到哪一天的收盤。
    2026-12-18 例行檢查：卡片的收盤用日K表（上市 13:30 收盤後就有當天那根），均線卻來自黑龍表（要等 15:05 之後日報重算才有當天）——
    每個交易日約 13:30～15:10 同一張卡有兩個基準日（台積電收盤 2125 卻拿 12-17 的 2090 算出 -2.5%，用 2125 是 -1.1%）。
    日K最新一天剛好是黑龍表最後一天的下一個交易日時，用黑龍表最近 19／239 根收盤加當天收盤補算（黑龍表的價是分割減資還原、除權息不還原，
    當天收盤是原始價，兩邊同一個基準）；底下任何一項不成立就維持黑龍表的值（maDate 照實寫黑龍表那天，兩個數字都算不出來就是 None）：
    這檔在黑龍表最後一天之後有還原事件（含還沒到期的事件：黑龍表會把它以前的每一根都乘上因子，當天原始收盤沒乘，混著算會錯）、
    事件表讀不到、當天收盤跟黑龍表最後一根差超過 MA_GUARD_PCT（疑似事件還沒入表）、黑龍表根數不夠、
    兩天不相鄰（黑龍表落後超過一個交易日，中間缺的日子不能略過）。"""
    base = (t.get("ma20Pct"), t.get("ma240Pct"), t.get("date") if t.get("ma20Pct") is not None or t.get("ma240Pct") is not None else None)
    tech_date, price_date, close, last = t.get("date"), p.get("date"), p.get("close"), t.get("last")
    if not tech_date or not price_date or not close or close <= 0 or not last or last <= 0 or price_date <= tech_date:
        return base
    if price_date not in dates or dates.index(price_date) == 0 or dates[dates.index(price_date) - 1] != tech_date:
        return base
    if events is None or any(d > tech_date for d, _f in events.get(code, [])):   # 上限不設：未來日期的事件黑龍表也已經乘進去了
        return base
    if abs(close / last - 1) * 100 > MA_GUARD_PCT:
        return base
    ma20 = rm.ma_pct(close, (t["sShort"] + close) / MA_SHORT) if t.get("cShort", 0) >= MA_SHORT - 1 and t.get("sShort") is not None else None
    ma240 = rm.ma_pct(close, (t["sLong"] + close) / MA_LONG) if t.get("cLong", 0) >= MA_LONG - 1 and t.get("sLong") is not None else None
    if ma20 is None and ma240 is None:
        return base
    return ma20, ma240, price_date


def _load_valuation() -> tuple[dict[str, dict[str, Any]], str | None]:
    """交易所公布的本益比、殖利率、股價淨值比（每檔自己市場最近一天）；那張表讀不到就整份當沒有，不要拖垮營收名單。"""
    try:
        from fundamentals_daily import latest_valuation

        return latest_valuation()
    except Exception:  # noqa: BLE001
        logger.warning("本益比那張表讀不到，營收名單的本益比、殖利率、淨值比先空著", exc_info=True)
        return {}, None


def _attach_details(records: dict[str, dict[str, Any]], codes: list[str] | None) -> dict[str, str | None]:
    """單季利益率、EPS、本益比、收盤、成交值、均線、籌碼、營收分數；codes=None＝全市場一次查。回各資料的日期。"""
    from financials import all_singles, eps_summary

    singles = all_singles()
    valuation, pe_day = _load_valuation() if codes is None else ({}, None)   # 營收卡（一檔）用不到本益比：不要每開一張卡就讀全市場
    pe_days: dict[str, str] = {}   # 上市、上櫃各自的本益比是哪一天的（上櫃常晚幾個小時到）
    from daily_bars_store import recent_bar_dates

    tech = load_tech(codes)
    prices = load_prices(codes)
    chip, chip_day = load_chip(codes)
    bar_dates = sorted(recent_bar_dates(PRICE_DAYS))   # 舊到新
    try:
        from price_adjust import load_events

        events: dict[str, list[tuple[str, float]]] | None = load_events(codes)
    except Exception:  # noqa: BLE001  事件表讀不到：不補算（寧可用黑龍表那天的數字）
        logger.warning("還原事件讀不到，離月線年線不補算到當天", exc_info=True)
        events = None
    for code in (codes if codes is not None else list(records)):
        rec = records.get(code)
        if rec is None:
            continue
        margins = rm.quarter_margins(singles.get(code))
        t, p = tech.get(code, {}), prices.get(code, {})
        score, parts = rm.rev_score({"y3": rec["y3list"], "prev3": rec["prev3"], "streak": rec["streak"], "cumYoy": rec["cumYoy"]}, margins)
        rec.update(margins)
        rec.update(eps_summary(singles.get(code)))
        v = valuation.get(code) or {}
        rec.update({"pe": v.get("pe"), "dy": v.get("yield"), "pbr": v.get("pbr")})
        if v.get("date") and rec.get("market"):
            pe_days[rec["market"]] = max(pe_days.get(rec["market"], ""), v["date"])
        ma20, ma240, ma_date = _ma_on_price_day(t, p, bar_dates, events, code)
        rec.update({"close": p.get("close"), "closeDate": p.get("date"), "val5": p.get("val5"),
                    "ma20Pct": ma20, "ma240Pct": ma240, "maDate": ma_date, "score2": t.get("score2"),
                    "chip": chip.get(code), "revScore": score, "revParts": parts})
    return {"price": max((p["date"] for p in prices.values()), default=None), "tech": max((t["date"] for t in tech.values() if t["date"]), default=None),
            "chip": chip_day, "pe": pe_day, "peDays": pe_days}


def _sort_key(rec: dict[str, Any]) -> tuple:
    score, yoy = rec.get("revScore"), rec.get("yoy")
    return (score is None, -(score or 0), yoy is None, -(yoy or 0), rec["code"])


def _months() -> list[str]:
    from revenue_rank import load_months

    return load_months()


def build() -> dict[str, Any]:
    records, latest = _revenue_records(None)
    if not records:
        return {"status": "empty", "message": "營收資料還在抓，晚一點再看", "fields": FIELDS, "rows": []}
    dates = _attach_details(records, None)
    ordered = sorted(records.values(), key=_sort_key)
    return {
        "status": "ok", "asOf": datetime.now(TW_TZ).isoformat(timespec="minutes"), "latestYm": latest, "months": _months(),
        "fields": FIELDS, "rows": [[rec.get(f) for f in FIELDS] for rec in ordered], "count": len(ordered),
        "priceDate": dates["price"], "techDate": dates["tech"], "chipDate": dates["chip"], "peDate": dates["pe"], "peDates": dates["peDays"],
    }


def _data_key() -> tuple:
    """資料變了才重算：營收（筆數、最新月份、最新公布、最後一次抓鏡像）、FinMind 回補筆數、個股營收圖抓過的 FinMind、季報、
    黑龍表、健檢、日K、本益比的最新日期。
    2026-12-17：個股營收圖（revenue_chart_cache）也要算進來——有人點開營收卡新抓了 FinMind，卡片馬上用新序列，名單也要跟著重算，
    不然最多 10 分鐘兩邊的連續成長、年增對不上。"""
    import revenue_rank
    from daily_bars_store import recent_bar_dates

    initialize_database()
    key: list[Any] = [revenue_rank.collector_status().get("lastCollect")]
    with get_connection() as connection:
        for sql in ("SELECT COUNT(*), MAX(ym), MAX(first_seen) FROM revenue_month", "SELECT COUNT(*), MAX(ym) FROM model_revenue",
                    "SELECT COUNT(*), MAX(fetched_at) FROM revenue_chart_cache",
                    "SELECT COUNT(*), MAX(updated_at) FROM fin_season_cum", "SELECT MAX(trade_date) FROM heilong_daily",
                    "SELECT MAX(trade_date) FROM checkup_daily",
                    # 本益比：每存一次（新的一天、晚到的那個市場、同一天更正）最大的 rowid 都會變；不掃整張表
                    "SELECT MAX(rowid) FROM stock_pe_daily"):
            try:
                row = tuple(connection.execute(sql).fetchone())
                key.append(row if any(row) else None)   # 空表跟還沒建表當成一樣（本益比那張表第一次讀才建：不要因為「建了空表」多重算一次）
            except sqlite3.OperationalError:   # 表還沒建
                key.append(None)
    key.append(tuple(recent_bar_dates(1)))
    try:
        import share_changes

        key.append(share_changes.version())   # 還原事件有變：補算均線的守門條件也變；除權事件有變：單季 EPS 換算的股數也變
    except Exception:  # noqa: BLE001
        key.append(None)
    return tuple(key)


def payload() -> dict[str, Any]:
    """營收獵股（快取 10 分鐘；資料變了才重算）。"""
    key = _data_key()
    with _lock:
        if _cache["data"] is not None and _cache["key"] == key and time.monotonic() - _cache["at"] < CACHE_SECONDS:
            return _cache["data"]
        data = build()
        _cache.update({"at": time.monotonic(), "key": key, "data": data})
    return data


# ------------------------------------------------------------------ 個股營收卡

def _peers(code: str, group: str) -> list[str]:
    """同族群（族群名單裡主族群一樣的）；沒有族群：觀測站最近兩個月產業別一樣的公司。"""
    import brew_launch_history as blh
    from revenue_rank import _schema as revenue_schema

    if group:
        members = [str(m).strip().upper() for m, _name in blh.STOCK_GROUPS.get(group, [])]
        return [m for m in members if blh.group_and_name(m)[0] == group]
    with get_connection() as connection:
        revenue_schema(connection)
        row = connection.execute("SELECT industry, ym FROM revenue_month WHERE code = ? ORDER BY ym DESC LIMIT 1", (code,)).fetchone()
        latest = connection.execute("SELECT MAX(ym) AS m FROM revenue_month").fetchone()["m"]
        if not row or not row["industry"] or not latest:
            return []
        rows = connection.execute("SELECT DISTINCT code FROM revenue_month WHERE industry = ? AND ym >= ?", (row["industry"], _prev_month(latest))).fetchall()
    return [str(r["code"]).strip().upper() for r in rows]


def card(code: str) -> dict[str, Any] | None:
    """個股營收卡：跟營收獵股同一套算法、同一份資料（同族群中位數只拿同族群那幾檔來算，結果跟全市場算的一樣）。"""
    from brew_launch_history import group_and_name

    code = str(code or "").strip().upper()
    if not code:
        return None
    group, _name = group_and_name(code)
    codes = sorted(set(_peers(code, group)) | {code})
    records, _latest = _revenue_records(codes, keep=code)
    rec = records.get(code)
    if rec is None:
        return None
    _attach_details(records, [code])
    return {f: (rec.get("y3list") if f == "y3" else rec.get(f)) for f in CARD_FIELDS}


def rows_as_dicts(data: dict[str, Any]) -> list[dict[str, Any]]:
    """（測試、除錯用）fields＋rows → 一列一個 dict。"""
    fields: Iterable[str] = data.get("fields") or []
    return [dict(zip(fields, row)) for row in data.get("rows") or []]
