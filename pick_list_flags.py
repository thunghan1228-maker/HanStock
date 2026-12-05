"""每日名單上的標示：注意股、快被處置、處置中、（做空名單）能不能現股當沖。2026-12-04 使用者要求。

設計說明：docs/superpowers/specs/2026-12-04-pick-list-flags-design.md

只在 /api/hub/pick-lists 回應的時候把標示貼上去（attach）——名單一天算幾次、存在快取裡，
可是注意／處置公告晚上 6～9 點才陸續進來，當沖資格是券商連線上的資料；回應的時候才查，名單不用重算、公告一到下一次打開就是新的。
不改名單的算法。請求路徑只做三個小的 SQLite 查詢＋讀記憶體，不連外。

2026-12-05 使用者：做空名單裡「不能當沖／處置中」的直接拿掉。
- 回應的時候（attach）：確定不能現股當沖先賣的（dayTrade 是 no／onlybuy：處置中、暫停交易、暫停融券、券商說不能當沖或只能先買後賣）
  從做空名單拿掉，剩下的名次重排，拿掉的放在 short.removed（網站寫出拿掉了哪幾檔、為什麼）。還不確定的（網站上的「當沖？」）照列。
  不補下一名（名單是收盤後照成交值排的前 5 名，拿掉就是少幾檔）；快取和實盤紀錄裡的名單不動。
- 實盤結算的時候（pick_lists.settle → blocked_on）：照名單要用的那一天的狀況，確定不能當沖的記成沒做（noDayTrade），不算成績。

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
BLOCKED_VALUES = ("no", "onlybuy")      # 確定不能先賣當沖（2026-12-05 使用者：做空名單裡這些直接拿掉）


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


def _md(day: str) -> str:
    """'2026-12-04' → '12/04'（跟網站上其他日期同一個寫法）。"""
    return day[5:7] + "/" + day[8:10]


def _span(rows: list[dict[str, Any]], day: str) -> dict[str, Any] | None:
    """rows（每筆都有 end；start 可以沒有＝已經開始了）裡 day 那天的處置：在期間內的優先，接著的幾次接起來算；都還沒開始就講最早開始的那一次。"""
    def began(p: dict[str, Any]) -> bool:
        return not p.get("start") or p["start"] <= day

    covering = [p for p in rows if began(p) and day <= p["end"]]
    if covering:
        current = max(covering, key=lambda p: p["end"])
        end = current["end"]
        grew = True
        while grew:
            grew = False
            for p in rows:
                if p["end"] > end and (not p.get("start") or p["start"] <= jail.release_day(end)):
                    end, grew = p["end"], True
        starts = [p["start"] for p in covering if p.get("start")]
        return {"start": min(starts) if len(starts) == len(covering) else None, "end": end, "release": jail.release_day(end),
                "minutes": current.get("minutes"), "active": True}
    later = [p for p in rows if not began(p)]
    if later:
        first = min(later, key=lambda p: p["start"])
        return {"start": first["start"], "end": first["end"], "release": jail.release_day(first["end"]), "minutes": first.get("minutes"), "active": False}
    return None


def disposition_of(punishes: list[dict[str, Any]], day: str, fallback: Any = None) -> dict[str, Any] | None:
    """day 那天在不在處置期間。回 {"start","end","release"（恢復正常交易那天）,"minutes"（幾分鐘撮合一次）,"active"}。
    active=True＝那天在處置期間；False＝已經公告、那天之後才開始。都沒有回 None。
    同一檔接著又被處置（再次處置、期間重疊或緊接著）：迄日和恢復日算到最後一次；minutes 是 day 那天生效的那一次的。
    fallback＝處置股清單那邊的 {"start","end"}（一筆，或「目前處置中」「已公告還沒開始」兩筆一起給），只有 punishes 沒有任何還沒結束的紀錄時才用。
    2026-12-05 複查：兩筆要一起看——處置到名單那天結束、隔天又開始新的一次時，只看「目前處置中」那一筆會以為已經沒事。"""
    found = _span([p for p in punishes if p.get("start") and p.get("end")], day)
    if found:
        return found
    backups = fallback if isinstance(fallback, (list, tuple)) else [fallback]
    found = _span([{"start": f.get("start"), "end": f["end"], "minutes": None} for f in backups if isinstance(f, dict) and f.get("end") and f["end"] >= day], day)
    return found


def _after(punishes: list[dict[str, Any]], day: str) -> str | None:
    """day 那天（含）以前最近一次處置公告日：累積只算那之後的注意。"""
    return max((p["announce"] for p in punishes if p.get("announce") and p["announce"] <= day), default=None)


def _met_head(counted: dict[str, list[int]], punishes: list[dict[str, Any]], latest: str) -> str | None:
    """latest 那天被列的這一次是不是已經把處置標準湊滿了、而處置公告還沒存進來。是的話回湊滿的是哪一條（白話），不是回 None。
    算法：到前一個交易日為止「再一次就會被處置」，而 latest 又被列了（連續第一款那一條要列的是第一款，其他只要第一～八款）。
    處置公告已經進表（公告日是 latest 或更晚、或起日在 latest 之後）就不算——那由處置的標示去講。"""
    today = set(counted.get(latest) or [])
    if not today & jail.ACCUM_CLAUSES:
        return None
    if any((p.get("announce") or "") >= latest or (p.get("start") or "") > latest for p in punishes):
        return None
    before = jail.trading_days_back(latest, 2)[1]
    acc = jail.accumulation(counted, before, _after(punishes, before))
    if acc["pathA"] and 1 in today:
        return "已經連續 3 個交易日被列注意（第一款）"
    if acc["pathB"]:
        return "已經連續 5 個交易日被列注意"
    if acc["pathC"]:
        return "最近 10 個交易日被列注意 6 次"
    if acc["pathD"]:
        return "最近 30 個交易日被列注意 12 次"
    return None


def attention_of(notices: dict[str, dict[str, Any]], punishes: list[dict[str, Any]], latest: str | None,
                 as_of: str | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(注意股, 快被處置)。latest＝這檔所屬市場的注意公告更新到哪一天；as_of＝名單那一天（用來分辨「下一份公告」是還沒開盤、還是已經收盤只是還沒公布）。
    注意股：latest 那一天有被列注意 → {"date","clauses","info"}。
    快被處置：照處置監獄同一個累積算法（只算最近一次處置公告之後的、只算第一～八款），再被列一次就會被處置（處置中＝會延長）→ {"text"}。
    已經達到處置標準：latest 那一次就湊滿了、可是處置公告還沒存進來 → {"text","met": True,"from": 最快哪一天開始處置}。
    說明裡都寫出日期（2026-12-05 複查：只寫「下一個交易日」，收盤後、公告進來之前看會被讀成隔天）。"""
    if not latest or not notices:
        return None, None
    today = notices.get(latest)
    attention = {"date": latest, "clauses": today["clauses"], "info": today["info"]} if today else None
    counted = {d: n["clauses"] for d, n in notices.items()}
    deciding = jail.release_day(latest)                    # latest 的下一個交易日：再被列一次的那一天；已經湊滿的話就是處置開始那一天
    jailed = any(p["start"] <= deciding <= p["end"] for p in punishes if p.get("start") and p.get("end"))
    met = _met_head(counted, punishes, latest)
    if met:
        tail = "，又達到處置標準；處置公告還沒進來，處置很可能延長" if jailed else f"，達到處置標準；處置公告還沒進來，{_md(deciding)} 起很可能開始處置"
        return attention, {"text": f"到 {_md(latest)} {met}{tail}", "met": True, "from": deciding}
    acc = jail.accumulation(counted, latest, _after(punishes, latest))
    which = "注意（第一～八款）"
    if acc["pathA"]:
        head, which = "已經連續 2 個交易日被列注意（第一款）", "第一款注意"
    elif acc["pathB"]:
        head = "已經連續 4 個交易日被列注意"
    elif acc["pathC"]:
        head = "最近 9 個交易日被列注意 5 次"
    elif acc["pathD"]:
        head = "最近 29 個交易日被列注意 11 次"
    else:
        return attention, None
    result = "處置就會延長" if jailed else f"{_md(jail.release_day(deciding))} 起就會被處置"
    if isinstance(as_of, str) and deciding <= as_of[:10]:      # 那一天已經收盤了，只是公告還沒進來
        return attention, {"text": f"到 {_md(latest)} {head}；{_md(deciding)} 的公告還沒進來，如果那天又被列{which}，{result}"}
    return attention, {"text": f"到 {_md(latest)} {head}；{_md(deciding)} 再被列一次{which}，{result}"}


def _iso_day(value: Any) -> str | None:
    """'YYYY-MM-DD' 開頭的字串才算日期，其他回 None。"""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _level(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def day_trade_of(info: dict[str, Any] | None, disposition: dict[str, Any] | None, punishes: list[dict[str, Any]], *,
                 as_of: str | None = None, pending: bool = False) -> dict[str, Any]:
    """做空名單上的一檔能不能現股當沖先賣。info＝可交易條件快取裡那一筆（沒有＝None）；as_of＝名單那一天；
    pending＝已經達到處置標準、處置公告還沒進來。
    回 {"value": "yes"（可先賣）／"onlybuy"（只能先買後賣）／"no"（不能當沖）／None（還不知道）, "why", "infoDate"（券商那份資料的日期）}。
    「可以」要有把握才寫（2026-12-05 複查），所以依序：
    - 名單要用的那天在處置期間 → no，why="disposition"（處置股不得為當沖標的）
    - 已經達到處置標準、公告還沒進來 → 還不知道，why="pending"
    - 券商還沒查到 → 還不知道
    - 券商那份資料沒有日期 → 還不知道，why="undated"（合約還沒下載完的空白資料分不出來）
    - 券商那份資料比名單那天還舊 → 還不知道，why="stale"，另外用 "broker" 帶出它當時怎麼說
    - 暫停交易 → no，why="suspended"
    - 券商說不行／標成處置中，可是它的資料日期正好在一段「名單要用的那天已經結束」的處置期間 → 還不知道，why="released"（要等券商更新）
    - 券商標成處置中、處置公告裡卻沒有 → 還不知道，why="brokerDisposition"
    - 券商說可以，但暫停融券（停券期間不能先賣）→ onlybuy，why="shortSuspended"
    - 其他照券商說的。"""
    info = info if isinstance(info, dict) else {}
    info_date = _iso_day(info.get("infoDate"))
    if disposition and disposition.get("active"):
        return {"value": "no", "why": "disposition", "infoDate": info_date}
    if pending:
        return {"value": None, "why": "pending", "infoDate": info_date}
    value = info.get("dayTrade") if info.get("dayTrade") in DAY_TRADE_VALUES else None
    if value is None:
        return {"value": None, "why": None, "infoDate": info_date}
    if not info_date:
        return {"value": None, "why": "undated", "infoDate": None}
    listed = _iso_day(as_of)
    if listed and info_date < listed:
        return {"value": None, "why": "stale", "infoDate": info_date, "broker": value}
    if info.get("tradingSuspended") is True:
        return {"value": "no", "why": "suspended", "infoDate": info_date}
    level = _level(info.get("dispositionLevel"))
    if (value == "no" or level > 0) and any(p["start"] <= info_date <= p["end"] for p in punishes if p.get("start") and p.get("end")):
        return {"value": None, "why": "released", "infoDate": info_date}
    if level > 0:
        return {"value": None, "why": "brokerDisposition", "infoDate": info_date}
    if value == "yes" and info.get("shortSellingSuspended") is True:
        return {"value": "onlybuy", "why": "shortSuspended", "infoDate": info_date}
    return {"value": value, "why": None, "infoDate": info_date}


def _reason(trade: Any) -> str | None:
    """dayTrade 標示 → 確定不能先賣當沖的原因：why 有寫就用 why（disposition／suspended／shortSuspended），沒寫就用券商的值（no／onlybuy）。
    不是確定不能的（可以、還不知道）回 None。"""
    if not isinstance(trade, dict) or trade.get("value") not in BLOCKED_VALUES:
        return None
    return trade.get("why") or trade["value"]


def build(payload: Any, *, peek: Callable[[str], dict[str, Any] | None] | None = None, active: dict[str, dict[str, Any]] | None = None,
          upcoming: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """名單那包資料 → 標示：{"status": "ok", "tradeDay", "notice": {市場: 注意公告更新到哪一天}, "stocks": {代號: {attention?, warn?, disposition?, dayTrade?}}}。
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
        disposition = disposition_of(row["punishes"], day, [active.get(code), upcoming.get(code)])
        attention, warn = attention_of(row["notices"], row["punishes"], out["notice"].get(row["market"]), payload["asOf"])
        if attention:
            flags["attention"] = attention
        if warn:
            flags["warn"] = warn
        if disposition:
            flags["disposition"] = disposition
        if code in short:
            pending = bool(warn and warn.get("met") and warn["from"] <= day)        # 最快名單要用的那天就開始處置
            flags["dayTrade"] = day_trade_of(peek(code), disposition, row["punishes"], as_of=payload["asOf"], pending=pending)
        if flags:
            out["stocks"][code] = flags
    return out


def blocked(flags: Any, code: Any) -> str | None:
    """build() 給的標示裡，做空名單上的 code 是不是確定不能現股當沖先賣：是的話回原因，不是、還不確定、標示不是 ok 的都回 None。"""
    stocks = flags.get("stocks") if isinstance(flags, dict) and flags.get("status") == "ok" else None
    entry = stocks.get(code) if isinstance(stocks, dict) and isinstance(code, str) else None
    return _reason(entry.get("dayTrade")) if isinstance(entry, dict) else None


def drop_blocked(rows: list[Any], flags: Any) -> tuple[list[Any], list[dict[str, Any]]]:
    """名單（rows）裡確定不能先賣當沖的拿掉。回 (留下的——名次照順序重排成 1、2、3…, 拿掉的 [{"code","name","rank"（原本的名次）,"reason"}])。
    rows 本身不動；沒有要拿掉的就原樣回。"""
    kept: list[Any] = []
    removed: list[dict[str, Any]] = []
    for row in rows:
        why = blocked(flags, row.get("code")) if isinstance(row, dict) else None
        if why:
            removed.append({"code": row["code"], "name": row.get("name") or row["code"], "rank": row.get("rank"), "reason": why})
        else:
            kept.append(row)
    if not removed:
        return rows, []
    return [{**r, "rank": k} if isinstance(r, dict) and "rank" in r else r for k, r in enumerate(kept, 1)], removed


def _not_done(payload: dict[str, Any], removed: list[dict[str, Any]]) -> None:
    """拿掉的那幾檔：實盤紀錄裡這份名單還在等開盤的那一列，畫面上先寫成沒做（noDayTrade），「等開盤」的數目跟著減。
    結算的時候 pick_lists.settle() 會照名單要用的那天的狀況正式記。"""
    live = payload.get("live")
    if not removed or not isinstance(live, dict) or not isinstance(live.get("rows"), list):
        return
    gone = {r["code"] for r in removed}
    changed = 0
    for row in live["rows"]:
        if (isinstance(row, dict) and row.get("side") == "short" and row.get("signal") == payload.get("asOf") and row.get("status") == "pending"
                and row.get("code") in gone):
            row["status"], row["reason"] = "skipped", "noDayTrade"
            changed += 1
    if changed and isinstance(live.get("waiting"), int):
        live["waiting"] = max(0, live["waiting"] - changed)


def attach(payload: Any) -> Any:
    """把標示放進 payload["flags"]，回同一個 payload。標示算不出來不能害名單出不來：flags 變成 {"status": "error"}，網站會寫「暫時讀不到」。
    標示算得出來：做空名單裡確定不能先賣當沖的拿掉，放在 short.removed（2026-12-05 使用者）；算不出來就不拿（沒有 removed，網站要提醒）。"""
    if not isinstance(payload, dict):
        return payload
    try:
        payload["flags"] = build(payload)
    except Exception:  # noqa: BLE001
        logger.exception("每日名單：注意／處置／當沖的標示算不出來")
        payload["flags"] = {"status": "error"}
        return payload
    try:
        short = payload.get("short")
        if isinstance(short, dict) and isinstance(short.get("picks"), list):
            short["picks"], short["removed"] = drop_blocked(short["picks"], payload["flags"])
            _not_done(payload, short["removed"])
    except Exception:  # noqa: BLE001
        logger.exception("每日名單：做空名單拿掉不能當沖的股票時出錯")
    return payload


def blocked_on(list_date: str, code: str, *, peek: Callable[[str], dict[str, Any] | None] | None = None,
               active: dict[str, dict[str, Any]] | None = None, upcoming: dict[str, dict[str, Any]] | None = None) -> str | None:
    """實盤結算用：list_date 那天的做空名單上的 code，在名單要用的那一天（下一個交易日）是不是確定不能現股當沖先賣。
    是的話回原因（跟 short.removed 的 reason 一樣），不是、還不知道回 None。
    處置照公告的期間算；券商的資料只認名單那天到要用的那天之間的（更新的那份講的是之後的事，不能拿來說那一天）。
    peek／active／upcoming 是給測試換掉資料來源用的，平常不用給。"""
    day = trade_day(list_date)
    if day is None:
        return None
    rows, _ = load_rows({code}, list_date)
    row = rows.get(code) or {"market": None, "notices": {}, "punishes": []}
    active = get_disposition_map() if active is None else active
    upcoming = get_upcoming_map() if upcoming is None else upcoming
    disposition = disposition_of(row["punishes"], day, [active.get(code), upcoming.get(code)])
    info = (peek or peek_trading_eligibility)(code)
    if isinstance(info, dict) and (_iso_day(info.get("infoDate")) or "") > day:
        info = None
    return _reason(day_trade_of(info, disposition, row["punishes"], as_of=list_date))


def short_list_codes() -> set[str]:
    """目前快取裡那份做空名單上的股票。做空是全市場選的，可能不在 67 個族群裡：可交易條件的背景暖機要把它們也查一查。"""
    from stock_models import cached

    return listed_codes(cached("pickLists"))[1]
