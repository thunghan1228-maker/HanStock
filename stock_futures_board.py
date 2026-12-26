"""股票期貨價格板（2026-10-16 使用者：首頁「股票期貨排名(155)」要跟老師一樣用股期價格算）。

老師的 155 在 08:45～09:00 股票還沒開盤就有漲跌（10/16 08:52 PCB +3.24%），所以用的是股票期貨本身的價格；
空方線切在當下台指期漲跌附近（10/15 08:48 切在 -1.06% 和 -1.17% 之間，那天開盤前台指期約 -1.1%）。

做法：族群（不算排名的除外）裡有股票期貨的標的，每檔取標準型股期近月，一次抓一批成交價／漲跌幅，
外加台指期近月（收盤後給白天盤最後一筆，不給夜盤）。快取 60 秒，老師的機器人也是幾分鐘才更新一次。

2026-12-11 使用者：永豐可能因為這個帳號期貨成交量少，限制／關掉期貨行情 API，每日查詢額度也快用完（官方也不准拿 Snapshot 當即時報價輪詢）→
改用期交所 MIS，完全不碰永豐：
- 標的 → 股期代號：期交所「股票期貨標的」清單（stock_futures_rank.contracts()），每檔取標準型（每口 2000 股；ETF 10000 單位），
  小型（100 股；小型 ETF 1000 單位）不算（台積電 2330 → CDF、不是 QFF；台灣50 0050 → NYF、不是 SRF）；清單也存進資料庫，期交所網站讀不到時用上一份。
- 股期報價：期交所 MIS 整類（股票期貨、ETF 期貨…）日盤近月那一列（stock_futures_rank.live_payload，跟自選股共用快取）。
- 台指期：MIS 臺指期日盤近月那一列（txf_mis.quote_list）。MIS 日盤那一列在收盤後（夜盤時間）就是白天盤收盤，標 day-close。
- 2026-12-11 審查：MIS 擋 Railway（HTTP 520）時，MIS 沒給的股期／台指期改問台灣版 Yahoo 的期貨「近一」（W<商品代號>&、台指期 WTX&），
  只收日盤時段的成交（Yahoo 夜盤時段給的是夜盤價，看板要白天盤）；兩邊都讀不到就給上一份好的看板（stale），不回 503。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger("hanstock.stock_futures_board")
TW_TZ = timezone(timedelta(hours=8))
CACHE_SECONDS = 60

_lock = threading.Lock()
_fetch_lock = threading.Lock()
# good＝上一份算成功的看板：MIS、Yahoo 都讀不到時給它（標 stale），不回 503；連上一份都沒有就記失敗時間，60 秒內不重算（2026-12-11 審查）
_cache: dict[str, Any] = {"at": 0.0, "value": None, "good": None, "failedAt": float("-inf"), "error": ""}
FAIL_BACKOFF_SECONDS = 60
YAHOO_URL = "https://tw.stock.yahoo.com/_td-stock/api/resource/StockServices.stockList;symbols="
YAHOO_CHUNK = 50               # Yahoo 一次超過 70 檔回 HTTP 400（tw-groups Worker 12-11 實測），每 50 檔一批
YAHOO_TIMEOUT_SECONDS = 6
_yahoo_state: dict[str, float] = {"failedAt": float("-inf")}
SF_MAP_KEY = "sf_contract_map"   # 標的 → 標準型股期代號（2026-12-11：期交所網站讀不到時用上一份）
_map_state: dict[str, Any] = {"map": None, "failedAt": float("-inf")}
CONTRACT_MAP_RETRY_SECONDS = 600
_tx_day: dict[str, Any] = {"quote": None, "loaded": False}   # 白天盤最後一筆台指期：收盤後（夜盤時間）空方線用它，老師收盤那份是照日盤收盤畫的
TX_DAY_KEY = "tx_day_quote"   # 也存進資料庫：晚上重新部署、週末重啟後還拿得到白天盤收盤（2026-10-17）
# 個股股期也一樣（2026-12-08 使用者對老師 19:56「收」的 155）：下午 3 點以後永豐 Snapshot 有幾檔的漲跌變成 0（國巨成交 6958 口還是 0.00%、
# 萬海、台勝科也是），有幾檔整個沒回（光聖、信昌電、威剛、華通），收盤後算出來的 155 跟老師的收盤那份對不上。
# 白天（08:45～15:00）記下每檔白天盤最新一筆；之外（收盤後到隔天開盤前、休市日）給記下來的白天盤收盤（session=day-close）。
SF_DAY_KEY = "sf_day_quotes"
SF_DAY_FROM, SF_DAY_UNTIL = "08:45", "15:00"
SF_DAY_SAVE_FROM = "13:25"     # 快收盤才存資料庫（之前只記在記憶體，不用每分鐘寫）
SF_DAY_SAVE_EVERY = 120.0
_sf_day: dict[str, Any] = {"date": None, "quotes": {}, "seen": "", "none": [], "loaded": False, "savedAt": float("-inf")}   # seen＝最後一次真的抓到白天盤的時間（HH:MM）；none＝那次也沒有報價的


def _meta_schema(connection) -> None:
    connection.execute("CREATE TABLE IF NOT EXISTS stock_futures_board_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def _save_tx_day(quote: dict[str, Any]) -> None:
    import json

    from database import get_connection, initialize_database

    try:
        initialize_database()
        with get_connection() as connection:
            _meta_schema(connection)
            connection.execute("INSERT OR REPLACE INTO stock_futures_board_meta (key, value) VALUES (?, ?)", (TX_DAY_KEY, json.dumps(quote, ensure_ascii=False)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Futures Board] 存白天盤台指期失敗：%s", exc)


def _load_tx_day() -> Optional[dict[str, Any]]:
    import json

    from database import get_connection, initialize_database

    try:
        initialize_database()
        with get_connection() as connection:
            _meta_schema(connection)
            row = connection.execute("SELECT value FROM stock_futures_board_meta WHERE key = ?", (TX_DAY_KEY,)).fetchone()
        return json.loads(row["value"]) if row else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Futures Board] 讀白天盤台指期失敗：%s", exc)
        return None


def _save_meta(key: str, value: Any) -> None:
    import json

    from database import get_connection, initialize_database

    try:
        initialize_database()
        with get_connection() as connection:
            _meta_schema(connection)
            connection.execute("INSERT OR REPLACE INTO stock_futures_board_meta (key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Futures Board] 存 %s 失敗：%s", key, exc)


def _load_meta(key: str) -> Any:
    import json

    from database import get_connection, initialize_database

    try:
        initialize_database()
        with get_connection() as connection:
            _meta_schema(connection)
            row = connection.execute("SELECT value FROM stock_futures_board_meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Futures Board] 讀 %s 失敗：%s", key, exc)
        return None


def _with_day_close(quotes: dict[str, Any], clock: datetime, mono: float, asked: Iterable[str] = ()) -> dict[str, Any]:
    """白天盤時間：記下每檔白天盤最新一筆、照樣回現在的；收盤後（15:00 起）到隔天 08:45、休市日：回記下來的白天盤收盤。"""
    from trading_days import is_trading_day

    hm, day = clock.strftime("%H:%M"), clock.date().isoformat()
    if is_trading_day(clock) and SF_DAY_FROM <= hm < SF_DAY_UNTIL:
        if _sf_day["date"] != day:
            _sf_day.update({"date": day, "quotes": {}, "seen": "", "none": []})
        got = False
        for code, quote in quotes.items():
            if quote.get("session") == "day" and str(quote.get("time") or "")[:10] == day:
                _sf_day["quotes"][code] = dict(quote)
                got = True
        if got:
            _sf_day.update({"seen": hm, "none": sorted(set(asked) - set(_sf_day["quotes"]))})
        _sf_day["loaded"] = True
        if hm >= SF_DAY_SAVE_FROM and _sf_day["quotes"] and mono - _sf_day["savedAt"] >= SF_DAY_SAVE_EVERY:
            _save_meta(SF_DAY_KEY, {key: _sf_day[key] for key in ("date", "quotes", "seen", "none")})
            _sf_day["savedAt"] = mono
        return quotes
    if not _sf_day["quotes"] and not _sf_day["loaded"]:
        saved = _load_meta(SF_DAY_KEY)
        if isinstance(saved, dict) and isinstance(saved.get("quotes"), dict):
            _sf_day.update({"date": saved.get("date"), "quotes": saved["quotes"], "seen": saved.get("seen") or "", "none": saved.get("none") or []})
        _sf_day["loaded"] = True
    if not _sf_day["quotes"]:
        return quotes
    out = dict(quotes)
    for code, quote in _sf_day["quotes"].items():
        live = out.get(code)
        # 2026-12-11：MIS 日盤那一列收盤後就是白天盤收盤；比記下來的新（例：白天後端沒在跑、沒記到）就用 MIS 的，一樣舊就用記下來的
        if live is not None and live.get("session") in ("day", "day-close") and str(live.get("time") or "") > str(quote.get("time") or ""):
            continue
        out[code] = dict(quote, session="day-close")
    return out


def board_underlyings() -> list[str]:
    """算族群名次的族群裡，有股票期貨的標的。"""
    from stock_groups import STOCK_GROUPS, UNRANKED_GROUP_NAMES
    from stock_trading_eligibility import has_stock_futures

    codes = {
        str(code).strip().upper()
        # 金融股 2026-10-18 放回族群名次，這裡照舊不抓（股期看板原本就沒有金融股，不多抓一批報價）
        for name, members in STOCK_GROUPS.items() if name not in UNRANKED_GROUP_NAMES and name != "金融股"
        for code, _name in members
    }
    return sorted(code for code in codes if has_stock_futures(code))


def _num(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _snap_dt(snapshot: Any) -> Optional[datetime]:
    """Snapshot.ts 是「台灣當地時間」當成 UTC 的時間戳（13:44 收盤那筆換算出來會是 21:44），不能再加 8 小時。"""
    raw = _num(getattr(snapshot, "ts", None))
    if not raw or raw <= 0:
        return None
    if raw > 1e16:
        raw /= 1e9
    elif raw > 1e12:
        raw /= 1e3
    try:
        return datetime.fromtimestamp(raw, timezone.utc).replace(tzinfo=TW_TZ)
    except (OverflowError, OSError, ValueError):
        return None


def _in_day_session(dt: Optional[datetime]) -> bool:
    if dt is None:
        return False
    hm = dt.strftime("%H:%M")
    return "08:45" <= hm <= "13:45"


def _quote_from_snapshot(snapshot: Any) -> Optional[dict[str, Any]]:
    close = _num(getattr(snapshot, "close", None))
    if not close or close <= 0:
        return None
    change = _num(getattr(snapshot, "change_price", None))
    rate = _num(getattr(snapshot, "change_rate", None))
    reference = close - change if change is not None else None
    if rate is None and reference:
        rate = (close / reference - 1) * 100
    return {
        "price": close,
        "change": change,
        "changePct": round(rate, 3) if rate is not None else None,
        "reference": reference,
        "volume": _num(getattr(snapshot, "total_volume", None)),
        "time": (_snap_dt(snapshot) or datetime.now(TW_TZ)).isoformat(timespec="seconds"),
        "session": "day" if _in_day_session(_snap_dt(snapshot)) else "night",
    }


def standard_contracts(mapping: dict[str, dict[str, Any]]) -> dict[str, str]:
    """期交所股票期貨標的清單 {股期代號: {code, name, shares}} → {標的代號: 標準型股期代號}。
    標準型＝每口 2000 股（ETF 期貨 10000 單位）；小型股期 100 股、小型 ETF 期貨 1000 單位不算（2026-12-11）。"""
    best: dict[str, tuple[int, str]] = {}
    for cid, info in (mapping or {}).items():
        code = str((info or {}).get("code") or "").strip().upper()
        try:
            shares = int((info or {}).get("shares") or 0)
        except (TypeError, ValueError):
            shares = 0
        if not code or shares < 2000:
            continue
        cid = str(cid).strip().upper()
        current = best.get(code)
        if current is None or shares > current[0] or (shares == current[0] and cid < current[1]):
            best[code] = (shares, cid)
    return {code: cid for code, (_shares, cid) in best.items()}


def _contract_map(contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]] = None) -> dict[str, str]:
    """標的 → 標準型股期代號；期交所網站讀不到時用記憶體／資料庫裡上一份（標的清單一天才變一次）。
    讀不到 10 分鐘內不再試（那個網頁逾時 30 秒，不要每分鐘的看板都卡住）。"""
    mapping: dict[str, str] = {}
    if contracts_of is not None or time.monotonic() - _map_state.get("failedAt", float("-inf")) >= CONTRACT_MAP_RETRY_SECONDS:
        if contracts_of is None:
            from stock_futures_rank import contracts as contracts_of  # noqa: N813
        try:
            mapping = standard_contracts(contracts_of())
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Futures Board] 期交所股票期貨標的清單抓不到：%s", exc)
            _map_state["failedAt"] = time.monotonic()
    if mapping:
        if mapping != _map_state.get("map"):
            _map_state["map"] = mapping
            _save_meta(SF_MAP_KEY, mapping)
        return mapping
    if _map_state.get("map"):
        return _map_state["map"]
    saved = _load_meta(SF_MAP_KEY)
    if isinstance(saved, dict) and saved:
        _map_state["map"] = {str(k): str(v) for k, v in saved.items()}
        return _map_state["map"]
    raise RuntimeError("期交所股票期貨標的清單抓不到，也沒有上一份")


def _quote_from_mis(entry: Optional[dict[str, Any]], clock: datetime) -> Optional[dict[str, Any]]:
    """MIS 日盤近月那一列（stock_futures_rank.parse_live 的格式）→ 看板報價。
    session：交易日 08:45～15:00、而且是今天的成交＝day；之外（收盤後到隔天開盤前、休市日）這一列就是白天盤收盤＝day-close。"""
    from trading_days import is_trading_day

    if not entry:
        return None
    last = _num(entry.get("last"))
    if not last or last <= 0:
        return None
    ref = _num(entry.get("ref"))
    change = _num(entry.get("diff"))
    if change is None and ref:
        change = round(last - ref, 4)
    reference = ref if ref else (last - change if change is not None else None)
    rate = _num(entry.get("pct"))
    if rate is None and reference:
        rate = (last / reference - 1) * 100
    day, hms = str(entry.get("date") or ""), str(entry.get("time") or "")
    stamp = f"{day}T{hms}+08:00" if len(day) == 10 and len(hms) == 8 else clock.isoformat(timespec="seconds")
    hm = clock.strftime("%H:%M")
    live_day = is_trading_day(clock) and SF_DAY_FROM <= hm < SF_DAY_UNTIL and day == clock.date().isoformat()
    symbol = str(entry.get("symbol") or "")
    return {
        "price": last,
        "change": change,
        "changePct": round(rate, 3) if rate is not None else None,
        "reference": reference,
        "volume": _num(entry.get("volume")),
        "time": stamp,
        "session": "day" if live_day else "day-close",
        "futuresCode": symbol[:-2] if symbol.endswith("-F") else symbol,
        **({"source": entry["source"]} if entry.get("source") else {}),
    }


def _untraded_quote(entry: Optional[dict[str, Any]], clock: datetime) -> Optional[dict[str, Any]]:
    """2026-12-11 審查：08:45 開盤後還沒成交的股期（MIS 05:00 就清掉日盤成交價）原本整檔沒報價，前端會改用現股漲跌、或整檔不算，
    08:45～09:00 的 155 名次跟原本不一樣。原本永豐 Snapshot 給的是昨天最後一筆，前端照 2026-10-22 的規則（時間不是今天）當 0.00%。
    → 白天盤時間（交易日 08:45～15:00）MIS 有這一列、有參考價、還沒成交的：給參考價、漲跌 0、時間＝前一個交易日收盤，前端一樣當 0.00%。
    白天盤時間以外不給（收盤後用記下來的白天盤收盤，這筆不能蓋掉它）。"""
    from trading_days import is_trading_day, previous_trading_day

    if not entry or _num(entry.get("last")):
        return None
    ref = _num(entry.get("ref"))
    hm = clock.strftime("%H:%M")
    if not ref or ref <= 0 or not (is_trading_day(clock) and SF_DAY_FROM <= hm < SF_DAY_UNTIL):
        return None
    symbol = str(entry.get("symbol") or "")
    return {
        "price": ref, "change": 0.0, "changePct": 0.0, "reference": ref, "volume": 0.0,
        "time": f"{previous_trading_day(clock).isoformat()}T13:45:00+08:00", "session": "day-close",
        "futuresCode": symbol[:-2] if symbol.endswith("-F") else symbol, "untraded": True,
    }


def yahoo_symbol(cid: str) -> str:
    """商品代號 → 台灣版 Yahoo 期貨「近一」代號（跟 tw-groups Worker 的 yahooFutSym 一樣）：台指期 WTX&、小台 WMT&、微台 WTM&、股期 W<商品代號>&。"""
    cid = str(cid or "").strip().upper()
    return {"TXF": "WTX&", "MXF": "WMT&", "TMF": "WTM&"}.get(cid, "W" + cid + "&")


def _yahoo_num(value: Any) -> Optional[float]:
    raw = value.get("raw") if isinstance(value, dict) else value
    if raw is None or str(raw).strip() in ("", "-"):
        return None
    return _num(str(raw).replace(",", ""))


def parse_yahoo(rows: Any, cid_of_symbol: dict[str, str], clock: datetime) -> dict[str, dict[str, Any]]:
    """Yahoo StockServices.stockList → {商品代號: 跟 stock_futures_rank.parse_live 一樣的格式}，_quote_from_mis 直接用。
    只收日盤時段（台北 08:00～14:00）的最新成交：Yahoo 只給最新那一盤，夜盤時段給的是夜盤價，看板要的是白天盤；
    量不給（Yahoo 日盤時段的量含前一晚夜盤，不是日盤那一盤的）；時間在未來的不要（Yahoo 夜盤日期會往後挪）。"""
    out: dict[str, dict[str, Any]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        cid = cid_of_symbol.get(str(row.get("symbol") or ""))
        price = _yahoo_num(row.get("price"))
        try:
            stamp = datetime.fromisoformat(str(row.get("regularMarketTime") or "").replace("Z", "+00:00")).astimezone(TW_TZ)
        except ValueError:
            continue
        if not cid or not price or price <= 0 or stamp > clock + timedelta(minutes=2) or not ("08:00" <= stamp.strftime("%H:%M") < "14:00"):
            continue
        ref = _yahoo_num(row.get("regularMarketPreviousClose"))
        change = _yahoo_num(row.get("change"))
        out[cid] = {
            "last": price, "ref": ref, "diff": change if change is not None else (round(price - ref, 4) if ref else None), "pct": None,
            "volume": None, "time": stamp.strftime("%H:%M:%S"), "date": stamp.date().isoformat(), "symbol": cid, "source": "yahoo",
        }
    return out


def _yahoo_quotes(cids: Iterable[str], clock: datetime) -> dict[str, dict[str, Any]]:
    """MIS 讀不到／沒給的股期、台指期問台灣版 Yahoo（非官方介面，實測是即時價），每 50 檔一批；讀不到 60 秒內不再問。全部失敗丟例外。"""
    import urllib.parse
    import urllib.request

    from txf_mis import read_json

    wanted = sorted({str(c).strip().upper() for c in cids if c})
    if not wanted:
        return {}
    if time.monotonic() - _yahoo_state["failedAt"] < FAIL_BACKOFF_SECONDS:
        raise RuntimeError("Yahoo 期貨報價剛剛讀不到，60 秒內不再問")
    cid_of_symbol = {yahoo_symbol(cid): cid for cid in wanted}
    symbols = sorted(cid_of_symbol)
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(symbols), YAHOO_CHUNK):
        chunk = symbols[start:start + YAHOO_CHUNK]
        request = urllib.request.Request(YAHOO_URL + ",".join(urllib.parse.quote(s, safe="") for s in chunk),
                                         headers={"user-agent": "Mozilla/5.0", "accept": "application/json", "accept-encoding": "gzip"})
        try:
            with urllib.request.urlopen(request, timeout=YAHOO_TIMEOUT_SECONDS) as response:  # noqa: S310
                out.update(parse_yahoo(read_json(response), cid_of_symbol, clock))
        except Exception as exc:  # noqa: BLE001
            _yahoo_state["failedAt"] = time.monotonic()
            logger.warning("[Futures Board] Yahoo 期貨報價讀不到：%s", exc)
            if not out:
                raise
            break   # 前面那幾批有拿到就先用；後面的這次不問了
    return out


def _live_quotes() -> dict[str, dict[str, Any]]:
    """期交所 MIS 全部股期（4 股票期貨、5 ETF 期貨、8／9 小型）日盤近月；15 秒快取、跟自選股的整類代打共用。"""
    from stock_futures_rank import live_payload

    data = live_payload()
    if data.get("status") != "ok":
        raise RuntimeError(str(data.get("message") or "期交所股期報價抓不到"))
    return data.get("quotes") or {}


def _tx_live() -> Optional[dict[str, Any]]:
    """台指期日盤近月那一列（MIS getQuoteList CID=TXF，4 秒快取、跟首頁台指期代打共用）。"""
    from stock_futures_rank import parse_live
    from txf_mis import quote_list

    return parse_live(quote_list("0", "TXF")).get("TXF")


def _pick_tx(quote: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """白天盤就記下來直接用；夜盤時間改給白天最後一筆。
    2026-12-11 改 MIS：收盤後 MIS 日盤那一列就是白天盤收盤（標 day-close），比記下來的新就記下來、用它；
    抓不到才給記下來的（記憶體沒有就讀資料庫），都沒有回 None。"""
    if _tx_day.get("quote") is None and not _tx_day.get("loaded"):
        _tx_day.update({"quote": _load_tx_day(), "loaded": True})
    saved = _tx_day.get("quote")
    if quote is not None and quote.get("session") in ("day", "day-close"):
        if saved and quote.get("session") == "day-close" and str(saved.get("time") or "") > str(quote.get("time") or ""):
            return dict(saved, session="day-close")
        changed = (saved or {}).get("time") != quote.get("time") or (saved or {}).get("price") != quote.get("price")
        _tx_day.update({"quote": dict(quote), "loaded": True})
        if changed:
            _save_tx_day(quote)
        return quote
    if saved:
        return dict(saved, session="day-close")
    return quote


CLOSE_SEEN_AT = "13:45"   # 白天盤 13:45 收盤：要在這之後抓到過一次，記下來的才算是收盤那一份（成交時間 13:44 的不一定是最後一筆）


def closed_day_board(codes: Iterable[str], clock: datetime, *, contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]] = None) -> Optional[dict[str, Any]]:
    """15:00～隔天 08:45、週末、休市日：最近一個交易日的白天盤收盤已經整份記好，就直接用，不問期交所和 Yahoo（2026-12-26 例行檢查：
    休市日每次重算要 2.9 秒，算出來還是記下來的那一份）。記的不是那一天、收盤後沒抓到過、或有哪一檔是收盤後才加進來的 → None，照原本的去抓。"""
    from trading_days import is_trading_day, previous_trading_day

    hm, today = clock.strftime("%H:%M"), clock.date()
    if is_trading_day(clock) and hm >= SF_DAY_FROM:
        if hm < SF_DAY_UNTIL:
            return None
        last = today.isoformat()
    else:
        last = previous_trading_day(today).isoformat()
    _with_day_close({}, clock, time.monotonic())   # 記憶體沒有就從資料庫讀回來
    tx = _pick_tx(None)
    if _sf_day["date"] != last or str(_sf_day["seen"] or "") < CLOSE_SEEN_AT:
        return None
    if tx is None or str(tx.get("time") or "")[:10] != last or str(tx.get("time") or "")[11:16] < "13:44":
        return None
    wanted = [str(c).strip().upper() for c in codes]
    mapping = _contract_map(contracts_of)
    cid_of = {code: mapping[code] for code in wanted if code in mapping}
    quotes = {code: dict(quote, session="day-close") for code, quote in _sf_day["quotes"].items()}
    no_quote = {code: cid for code, cid in cid_of.items() if code not in quotes}
    if not cid_of or set(no_quote) - set(_sf_day["none"]):
        return None
    return {"status": "ok", "requested": len(wanted), "resolved": len(cid_of), "count": len(quotes), "noQuote": no_quote, "quotes": quotes, "tx": tx,
            "source": "taifex_mis", "dayClose": last, "generatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds")}


def compute_board(
    codes: Iterable[str],
    *,
    contracts_of: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
    live_quotes: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
    tx_live: Optional[Callable[[], Optional[dict[str, Any]]]] = None,
    yahoo_quotes: Optional[Callable[[Iterable[str], datetime], dict[str, dict[str, Any]]]] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """2026-12-11：全部用期交所 MIS（不碰永豐），MIS 沒給的問 Yahoo。payload 形狀照舊：status、requested、resolved、count、noQuote、quotes、tx、generatedAt。"""
    now = time.time() if now is None else now
    clock = datetime.fromtimestamp(now, TW_TZ)
    wanted = [str(c).strip().upper() for c in codes]
    mapping = _contract_map(contracts_of)
    cid_of = {code: mapping[code] for code in wanted if code in mapping}

    errors: list[str] = []
    try:
        live = (live_quotes or _live_quotes)()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Futures Board] 期交所股期報價失敗：%s", exc)
        errors.append(f"quotes: {type(exc).__name__}: {exc}"[:200])
        live = None
    quotes: dict[str, Any] = {}
    for code, cid in cid_of.items():
        entry = (live or {}).get(cid)
        quote = _quote_from_mis(entry, clock) or _untraded_quote(entry, clock)
        if quote is not None:
            quotes[code] = quote
    try:
        tx_entry = (tx_live or _tx_live)()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Futures Board] 期交所台指期報價失敗：%s", exc)
        errors.append(f"tx: {type(exc).__name__}: {exc}"[:200])
        tx_entry = None
    # 2026-12-11 審查：MIS 整個讀不到、或沒有那一列的，改問 Yahoo（MIS 有那一列、只是還沒成交的不問：上面已經給 0%／收盤後用記下來的）
    missing = {code: cid for code, cid in cid_of.items() if code not in quotes and cid not in (live or {})}
    yahoo_used = 0
    if missing or tx_entry is None:
        try:
            yahoo = (yahoo_quotes or _yahoo_quotes)(sorted(set(missing.values()) | ({"TXF"} if tx_entry is None else set())), clock)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"yahoo: {type(exc).__name__}: {exc}"[:200])
            yahoo = {}
        for code, cid in missing.items():
            quote = _quote_from_mis(yahoo.get(cid), clock)
            if quote is not None:
                quotes[code] = quote
                yahoo_used += 1
        if tx_entry is None and yahoo.get("TXF"):
            tx_entry = yahoo["TXF"]
            yahoo_used += 1
    tx_quote = _pick_tx(_quote_from_mis(tx_entry, clock))
    no_quote = {code: cid for code, cid in cid_of.items() if code not in quotes}
    if no_quote and live is not None:
        logger.info("[Futures Board] 有股期、沒報價：%s", no_quote)
    quotes = _with_day_close(quotes, clock, time.monotonic(), cid_of)
    if live is None and not quotes:
        raise RuntimeError("期交所股期報價全部抓不到：" + "; ".join(errors))
    return {
        "status": "ok",
        "requested": len(wanted),
        "resolved": len(cid_of),
        "count": len(quotes),
        "noQuote": no_quote,   # 有標準型股期、抓不到報價的（股期代號），之後查問題用
        "quotes": quotes,
        "tx": tx_quote,
        "source": "taifex_mis",
        **({"yahoo": yahoo_used} if yahoo_used else {}),   # 幾筆是 Yahoo 補的（那幾筆 quote 也有 source＝yahoo）
        **({"errors": errors} if errors else {}),
        "generatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
    }


# 2026-12-09：白天盤收盤那筆是「有人來問看板」時順便記的——13:40 之後沒人問，13:40～13:45 的成交（例 亞光期 13:42 114）就沒記到，
# 收盤後顯示成 0%。所以收盤後、15:00 夜盤開始前，後端自己抓幾次，把 13:45 收盤那筆記下來（也存進資料庫）。
# 2026-12-11：看板改期交所 MIS 後，這裡抓的也是 MIS（get_stock_futures_board → compute_board），不碰永豐。
SF_CLOSE_GRABS = ("13:46", "13:52", "14:30", "14:56")
_grab_state: dict[str, Any] = {"running": False, "done": set()}


def _due_grab(clock: datetime, done: set[str]) -> Optional[str]:
    hm, day = clock.strftime("%H:%M"), clock.strftime("%Y-%m-%d")
    for at in SF_CLOSE_GRABS:
        key = day + " " + at
        if at <= hm < SF_DAY_UNTIL and key not in done:
            return key
    return None


def _close_grab_loop() -> None:
    from trading_days import is_trading_day

    while True:
        try:
            now = datetime.now(TW_TZ)
            key = _due_grab(now, _grab_state["done"]) if is_trading_day(now) else None
            if key:
                _grab_state["done"] = {k for k in _grab_state["done"] if k[:10] == key[:10]} | {key}
                with _lock:
                    _cache.update({"at": 0.0, "value": None})   # 不要用快取，一定重抓
                out = get_stock_futures_board()
                logger.info("[Futures Board] 收盤後自己抓一次（%s）：%s 檔", key, out.get("count"))
        except Exception:  # noqa: BLE001
            logger.exception("[Futures Board] 收盤後自己抓失敗")
        time.sleep(30)


def start_stock_futures_close_grabber() -> bool:
    with _lock:
        if _grab_state["running"]:
            return False
        _grab_state["running"] = True
    threading.Thread(target=_close_grab_loop, name="sf-board-close", daemon=True).start()
    return True


def _recent_failure(now_mono: float) -> Optional[str]:
    """沒有上一份可給、剛剛又算失敗：60 秒內直接丟同一個錯（不要每個請求都再打一輪期交所／Yahoo）。"""
    if _cache["value"] is None and now_mono - _cache["failedAt"] < FAIL_BACKOFF_SECONDS:
        return str(_cache["error"] or "股期看板剛剛算不出來")
    return None


def get_stock_futures_board() -> dict[str, Any]:
    now_mono = time.monotonic()
    with _lock:
        if _cache["value"] is not None and now_mono - _cache["at"] < CACHE_SECONDS:
            return _cache["value"]
        failed = _recent_failure(now_mono)
    if failed:
        raise RuntimeError(failed)
    with _fetch_lock:   # 同時好幾個請求只抓一次
        with _lock:
            if _cache["value"] is not None and time.monotonic() - _cache["at"] < CACHE_SECONDS:
                return _cache["value"]
            failed = _recent_failure(time.monotonic())
        if failed:
            raise RuntimeError(failed)
        # 2026-12-11：期交所 MIS，不再拿永豐共享連線（snapshot_api）抓股期 Snapshot
        try:
            codes = board_underlyings()
            value = closed_day_board(codes, datetime.now(TW_TZ)) or compute_board(codes)
        except Exception as exc:
            # 2026-12-11 審查：MIS、Yahoo 都讀不到 → 給上一份好的（stale＝True，generatedAt 是那一份算的時間），一樣快取 60 秒；
            # 連上一份都沒有才往上丟（端點回 503），記下失敗時間，60 秒內不重算
            with _lock:
                good = _cache["good"]
                if good is None:
                    _cache.update({"failedAt": time.monotonic(), "error": f"{type(exc).__name__}: {exc}"[:300]})
            if good is None:
                raise
            logger.warning("[Futures Board] 這次算不出來，先給上一份（%s）：%s", good.get("generatedAt"), exc)
            value = dict(good, stale=True, staleError=f"{type(exc).__name__}: {exc}"[:200])
        else:
            with _lock:
                _cache["good"] = value
        with _lock:
            _cache.update({"at": time.monotonic(), "value": value})
        return value
