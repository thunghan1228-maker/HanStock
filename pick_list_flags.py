"""每日名單上的標示：注意股、快被處置、處置中、（做空名單）能不能現股當沖。2026-12-04 使用者要求。

設計說明：docs/superpowers/specs/2026-12-04-pick-list-flags-design.md

只在 /api/hub/pick-lists 回應的時候把標示貼上去（attach）——名單一天算幾次、存在快取裡，
可是注意／處置公告晚上 6～9 點才陸續進來，當沖資格是券商連線上的資料；回應的時候才查，名單不用重算、公告一到下一次打開就是新的。
不改名單的算法、不碰實盤紀錄。請求路徑只做三個小的 SQLite 查詢＋讀記憶體，不連外。

資料：
- 注意／處置：處置監獄那兩張表（disposition_jail：證交所直抓＋櫃買鏡像，上市上櫃都有）。
  這兩張表沒有、但處置股清單（disposition_stocks：永豐 punish＋證交所）有的，也算（櫃買鏡像晚到時的備援）。
- 能不能現股當沖：可交易條件的背景快取（stock_trading_eligibility）裡的 dayTrade 原始值和 infoDate。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Callable

import disposition_jail as jail
from database import get_connection, initialize_database
from disposition_stocks import get_disposition_map, get_upcoming_map
from stock_trading_eligibility import peek_trading_eligibility
from trading_days import next_trading_day

logger = logging.getLogger(__name__)

NOTICE_DAYS = 60       # 讀幾天內的注意紀錄：累積規則最長看 30 個交易日
PUNISH_DAYS = 180      # 處置紀錄往回看幾天：累積只算「最近一次處置公告之後」的注意，所以要知道上一次是哪天公告的
LATEST_DAYS = 30       # 「公告更新到哪一天」只看最近這麼多天；更舊＝資料斷了，當作沒有
DAY_TRADE_VALUES = ("yes", "onlybuy", "no")


def trade_day(as_of: Any) -> str | None:
    """名單（as_of 那天收盤後選的）要用的那一天＝下一個交易日；日期讀不懂回 None。"""
    if not isinstance(as_of, str):
        return None
    try:
        return next_trading_day(date.fromisoformat(as_of[:10])).isoformat()
    except ValueError:
        return None


def _codes(rows: Any) -> set[str]:
    out: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        code = row.get("code") if isinstance(row, dict) else None
        if isinstance(code, str) and code.strip():
            out.add(code.strip())
    return out


def listed_codes(payload: Any) -> tuple[set[str], set[str]]:
    """(要標示的股票, 其中在做空名單上的)。要標的＝做多名單、觀察名單、還抱著的、做空名單；回測交易和實盤紀錄是歷史，不標。"""
    payload = payload if isinstance(payload, dict) else {}
    long_side = payload.get("long") if isinstance(payload.get("long"), dict) else {}
    short_side = payload.get("short") if isinstance(payload.get("short"), dict) else {}
    short = _codes(short_side.get("picks"))
    return _codes(long_side.get("picks")) | _codes(long_side.get("watch")) | _codes(long_side.get("holding")) | short, short


def load_rows(codes: set[str], as_of: str) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """只讀名單上那幾檔的注意／處置紀錄。回
    ({代號: {"market": "TSE"／"OTC"／None, "notices": {日期: {"clauses": [款], "info": 官方說明}}, "punishes": [{"start","end","announce","minutes"}]}},
     {市場: 注意公告更新到哪一天})。"""
    base = date.fromisoformat(as_of[:10])
    wanted = sorted(codes)
    marks = ",".join("?" * len(wanted))
    initialize_database()
    with get_connection() as connection:
        jail._schema(connection)
        notices = connection.execute(
            f"SELECT code, trade_date, market, clauses, info FROM jail_notice WHERE code IN ({marks}) AND trade_date >= ? ORDER BY trade_date",
            (*wanted, (base - timedelta(days=NOTICE_DAYS)).isoformat())).fetchall()
        punishes = connection.execute(
            f"SELECT code, start_date, end_date, announce_date, minutes FROM jail_punish WHERE code IN ({marks}) AND end_date >= ? ORDER BY start_date",
            (*wanted, (base - timedelta(days=PUNISH_DAYS)).isoformat())).fetchall()
        latest = connection.execute("SELECT market, MAX(trade_date) AS day FROM jail_notice WHERE trade_date >= ? GROUP BY market",
                                    ((base - timedelta(days=LATEST_DAYS)).isoformat(),)).fetchall()
    rows: dict[str, dict[str, Any]] = {}

    def entry(code: str) -> dict[str, Any]:
        return rows.setdefault(code, {"market": None, "notices": {}, "punishes": []})

    for r in notices:
        item = entry(r["code"])
        item["market"] = r["market"]                      # 舊到新：留最後一筆的市場
        item["notices"][r["trade_date"]] = {"clauses": [int(c) for c in str(r["clauses"]).split(",") if c], "info": r["info"]}
    for r in punishes:
        entry(r["code"])["punishes"].append({"start": r["start_date"], "end": r["end_date"], "announce": r["announce_date"], "minutes": r["minutes"]})
    return rows, {r["market"]: r["day"] for r in latest if r["market"] and r["day"]}


def disposition_of(punishes: list[dict[str, Any]], day: str, fallback: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """day 那天在不在處置期間。回 {"start","end","release"（恢復正常交易那天）,"minutes"（幾分鐘撮合一次）,"active"}。
    active=True＝那天在處置期間；False＝已經公告、那天之後才開始。都沒有回 None。
    同一檔接著又被處置（再次處置、期間重疊或緊接著）：迄日和恢復日算到最後一次；minutes 是 day 那天生效的那一次的。
    fallback＝處置股清單那邊的 {"start","end"}，只有 punishes 沒有任何還沒結束的紀錄時才用。"""
    rows = [p for p in punishes if p.get("start") and p.get("end")]
    covering = [p for p in rows if p["start"] <= day <= p["end"]]
    if covering:
        current = max(covering, key=lambda p: p["end"])
        end = current["end"]
        grew = True
        while grew:
            grew = False
            for p in rows:
                if p["end"] > end and p["start"] <= jail.release_day(end):
                    end, grew = p["end"], True
        return {"start": min(p["start"] for p in covering), "end": end, "release": jail.release_day(end), "minutes": current.get("minutes"), "active": True}
    later = [p for p in rows if p["start"] > day]
    if later:
        first = min(later, key=lambda p: p["start"])
        return {"start": first["start"], "end": first["end"], "release": jail.release_day(first["end"]), "minutes": first.get("minutes"), "active": False}
    if fallback and fallback.get("end") and fallback["end"] >= day:
        start = fallback.get("start")
        return {"start": start, "end": fallback["end"], "release": jail.release_day(fallback["end"]), "minutes": None, "active": not start or start <= day}
    return None


def attention_of(notices: dict[str, dict[str, Any]], punishes: list[dict[str, Any]], latest: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(注意股, 快被處置)。latest＝這檔所屬市場的注意公告更新到哪一天。
    注意股：那一天有被列注意 → {"date","clauses","info"}。
    快被處置：照處置監獄同一個累積算法（只算最近一次處置公告之後的、只算第一～八款），下一個交易日再被列一次就會被處置（處置中＝會延長）→ {"text"}。"""
    if not latest or not notices:
        return None, None
    today = notices.get(latest)
    attention = {"date": latest, "clauses": today["clauses"], "info": today["info"]} if today else None
    after = max((p["announce"] for p in punishes if p.get("announce") and p["announce"] <= latest), default=None)
    acc = jail.accumulation({d: n["clauses"] for d, n in notices.items()}, latest, after)
    if acc["pathA"]:
        head = "已經連續 2 個交易日被列注意（第一款）"
    elif acc["pathB"]:
        head = "已經連續 4 個交易日被列注意"
    elif acc["pathC"]:
        head = "最近 9 個交易日被列注意 5 次"
    elif acc["pathD"]:
        head = "最近 29 個交易日被列注意 11 次"
    else:
        return attention, None
    next_day = jail.release_day(latest)                    # latest 的下一個交易日
    jailed = any(p["start"] <= next_day <= p["end"] for p in punishes if p.get("start") and p.get("end"))
    return attention, {"text": head + ("，下一個交易日再被列一次處置就會延長" if jailed else "，下一個交易日再被列一次就會被處置")}


def day_trade_of(info: dict[str, Any] | None, disposition: dict[str, Any] | None, punishes: list[dict[str, Any]]) -> dict[str, Any]:
    """做空名單上的一檔能不能現股當沖先賣。info＝可交易條件快取裡那一筆（沒有＝None）。
    回 {"value": "yes"（可先賣）／"onlybuy"（只能先買後賣）／"no"（不能當沖）／None（還不知道）, "why", "infoDate"（券商那份資料的日期）}。
    名單要用的那天在處置期間 → 一律 no（處置股不得為當沖標的），why="disposition"。
    券商說 no、可是它的資料日期那天正好在處置期間、而名單要用的那天已經出關 → 還不知道，why="released"（要等券商更新）。"""
    info = info if isinstance(info, dict) else {}
    info_date = info.get("infoDate") if isinstance(info.get("infoDate"), str) else None
    if disposition and disposition.get("active"):
        return {"value": "no", "why": "disposition", "infoDate": info_date}
    value = info.get("dayTrade") if info.get("dayTrade") in DAY_TRADE_VALUES else None
    if value == "no" and info_date and any(p["start"] <= info_date <= p["end"] for p in punishes if p.get("start") and p.get("end")):
        return {"value": None, "why": "released", "infoDate": info_date}
    return {"value": value, "why": None, "infoDate": info_date}


def build(payload: Any, *, peek: Callable[[str], dict[str, Any] | None] | None = None, active: dict[str, dict[str, Any]] | None = None,
          upcoming: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """名單那包資料 → 標示：{"status": "ok", "tradeDay", "notice": {市場: 公告更新到哪一天}, "stocks": {代號: {attention?, warn?, disposition?, dayTrade?}}}。
    stocks 只放有東西要標的；dayTrade 只有做空名單上的才有。名單上沒有股票、或名單日期讀不懂：不查表，回空的。
    peek／active／upcoming 是給測試換掉資料來源用的，平常不用給。"""
    day = trade_day(payload.get("asOf") if isinstance(payload, dict) else None)
    codes, short = listed_codes(payload)
    out: dict[str, Any] = {"status": "ok", "tradeDay": day, "notice": {}, "stocks": {}}
    if day is None or not codes:
        return out
    rows, out["notice"] = load_rows(codes, payload["asOf"])
    peek = peek or peek_trading_eligibility
    active = get_disposition_map() if active is None else active
    upcoming = get_upcoming_map() if upcoming is None else upcoming
    for code in sorted(codes):
        row = rows.get(code) or {"market": None, "notices": {}, "punishes": []}
        flags: dict[str, Any] = {}
        disposition = disposition_of(row["punishes"], day, active.get(code) or upcoming.get(code))
        attention, warn = attention_of(row["notices"], row["punishes"], out["notice"].get(row["market"]))
        if attention:
            flags["attention"] = attention
        if warn:
            flags["warn"] = warn
        if disposition:
            flags["disposition"] = disposition
        if code in short:
            flags["dayTrade"] = day_trade_of(peek(code), disposition, row["punishes"])
        if flags:
            out["stocks"][code] = flags
    return out


def attach(payload: Any) -> Any:
    """把標示放進 payload["flags"]，回同一個 payload。標示算不出來不能害名單出不來：flags 變成 {"status": "error"}，網站會寫「暫時讀不到」。"""
    if not isinstance(payload, dict):
        return payload
    try:
        payload["flags"] = build(payload)
    except Exception:  # noqa: BLE001
        logger.exception("每日名單：注意／處置／當沖的標示算不出來")
        payload["flags"] = {"status": "error"}
    return payload


def short_list_codes() -> set[str]:
    """目前快取裡那份做空名單上的股票。做空是全市場選的，可能不在 67 個族群裡：可交易條件的背景暖機要把它們也查一查。"""
    from stock_models import cached

    return listed_codes(cached("pickLists"))[1]
