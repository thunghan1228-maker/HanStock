"""更早的日K（2021-01-04 起，2026-12-31 使用者：月線條件要六年）：只給選股頁條件名單的「週線、月線」用（pick_conds.py）。

日K表 bars_1d 只有三年多，月線最多 39 根，要 50／60 根的月線條件（季線、四樓梯、多頭排列…）、要 240 根的週線條件全部算不出來。
bars_1d 不加長：很多功能是「有幾根讀幾根」，加長會讓它們的結果、記憶體、速度都變。更早的另外存在這裡，別的功能讀不到：
  - bars_older_days：抓回來的原始資料，一天一個市場一列（壓縮的文字，一行一檔：代號,開,高,低,收,張）。n＝0 是休市。
  - bars_older：真正給人讀的，一檔一列（欄位排在一起再壓縮）。全部收齊才一次寫好，所以不會有人讀到只補一半的。
  - bars_older_events：那段期間的還原事件（減資、變更面額、ETF 分割、除權息）。原本那兩張事件表不動，免得黑龍表那些跟著整張重算。
  - bars_older_meta：seam＝開始補的時候 bars_1d 的第一天、events＝哪幾份事件表抓過了、ready＝收齊了（從哪天到哪天、幾檔、版本）。

資料從哪裡來
  - 上市：證交所每日行情，跟 bars_history 同一支，一天一個請求、隔 4 秒，約 700 天。從 START 抓到 bars_1d 第一天的前一天。
  - 上櫃：tw-groups data 分支的鏡像 tpex/quotes/YYYY-MM.json.gz。沒有的月份要手動跑一次 tpex-quotes.yml（months＝2021-01:2023-09）。
  - 休市日兩邊對：一邊沒資料、另一邊有開盤＝沒資料那邊那次沒回好，再問（最多 3 次）；還是不一樣就列在 doubts，超過 MAX_DOUBT 天就不算收齊。
    收齊以後，鏡像那幾個月要是又補過，會自己再讀那幾天、重新整理一次。
  - 事件：證交所減資、變更面額、ETF 分割一年一份，除權息一個月一份；櫃買減資、除權息一年一份（鏡像）；上櫃變更面額看漲跌反推；
    最後看日K推測停止買賣後整數倍的跳空（ETF 分割）。規則全部用 price_adjust、dividend_adjust 那幾支，跟 bars_1d 同一套。

接縫
  - bars_1d 的第一天常常在一週、一個月的中間（2023-10-04 是星期三）：前面的 10/02、10/03 由這裡補，那一週、那個月才完整。
  - 同一檔同一天兩邊都有＝用 bars_1d 的，不會算兩次。
  - bars_1d 只留 800 個交易日，舊的會一天一天刪掉：這裡先從 bars_1d 多抄 HANDOVER_DAYS 天放著，快用完再抄一段（不用連外），中間不會斷。
    真的斷了（關掉太久、一直失敗）：usable() 回 None，名單照舊只用 bars_1d，缺的那一段回去問來源，補好才再用。
  - 還原：整段（更早的＋bars_1d 的）用同一份事件從頭乘一次，價格在接縫是連的。

什麼時候跑：開機 30 分鐘後開始；交易日只有 18:00～隔天 07:30 抓，不開盤的日子整天都可以；bars_history 在跑的時候等它（同一個網站不要兩邊一起問）。
連續失敗 5 次或一輪失敗 12 次就收工，6 小時後再來。一天一天存，重新啟動接著補。補完版本（version）會變，條件名單在盤後自己重算一次。
進度看 GET /api/hub/bars-history/status 的 older。不問永豐、不問 FinMind。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
import time
import zlib
from array import array
from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import Any, Callable, Iterable, Sequence

import bars_history
import dividend_adjust
import price_adjust
from database import get_connection, initialize_database
from official_daily_bars import TWSE_DAILY_URL, fetch_json, parse_market_payload, shares_to_lots
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.older_bars")
TW_TZ = timezone(timedelta(hours=8))

START = date(2021, 1, 4)              # 2021 年第一個交易日、剛好是星期一：最前面那一週、那個月都是完整的。到 2026-12 是 72 根月K
FORMAT = 1                            # 存法改了就加一：舊的不讀，下一輪用 bars_older_days 重排
SCALE = 10000                         # 價格存成整數（小數四位以內不差）
TSE_MIN, OTC_MIN = 500, 300           # 一天的檔數少於這樣＝沒收好（2021 年上市加 ETF 約 1100 檔、上櫃約 870 檔）
MAX_TRIES = 3                         # 兩邊休市對不起來的那天、整份是空的那個月，最多問幾次
MAX_DOUBT = 5                         # 問了還是對不起來的超過這麼多天＝不算收齊
HANDOVER_DAYS, HANDOVER_LOW = 125, 40      # 從 bars_1d 多抄幾個交易日；剩不到 40 天就再抄
TWSE_DELAY = float(os.getenv("HANSTOCK_OLDER_BARS_TWSE_DELAY", "4.0"))
PAUSE_AFTER, STOP_STREAK, STOP_TOTAL = 3, 5, 12
OPEN_FROM, OPEN_UNTIL = 18 * 60, 7 * 60 + 30         # 交易日這個時間以後、這個時間以前才抓
START_DELAY_SECONDS = 30 * 60
WAIT = {"done": 6 * 3600, "waiting": 3600, "stopped": 6 * 3600, "error": 6 * 3600, "quiet": 15 * 60, "busy": 10 * 60}
JUMP = 0.105                          # 還原以後，隔天收盤還差超過 10.5%＝可能漏了事件（一般股票一天最多一成）；只數幾次給狀態看
EPOCH = date(2000, 1, 1).toordinal()
DAY = "day"                           # bars_older_days 的 market：TSE、OTC 是抓的，day 是從 bars_1d 抄的（兩個市場一起）
TABLES = (("reduction", bars_history.TWSE_REDUCTION_URL), ("par", bars_history.TWSE_PAR_URL), ("split", bars_history.TWSE_ETF_SPLIT_URL))

_started = False
_lock = threading.Lock()
_run_lock = threading.Lock()
_ready_schema: str | None = None
_state: dict[str, Any] = {"running": False, "stage": None, "note": None, "lastRunAt": None, "lastResult": None, "lastError": None, "nextRunAt": None,
                          "failures": 0, "otcMissing": [], "first": None}
_mirror_seen: tuple[str, list[str]] = ("", [])      # 上次讀完還缺日子的那份鏡像（月份清單, 缺哪幾天）：鏡像沒有變就不用整批重讀


class Stop(Exception):
    """這一輪先收工（失敗太多次、到了不能抓的時間）；args[0]＝結果的名字。"""


def enabled() -> bool:
    return os.getenv("HANSTOCK_OLDER_BARS_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def _now() -> datetime:
    return datetime.now(TW_TZ)


def may_fetch(now: datetime) -> bool:
    """交易日的 07:30～18:00 不抓（盤前、盤中、收盤後別的收集器正忙）；不開盤的日子都可以。"""
    minute = now.hour * 60 + now.minute
    return not is_trading_day(now) or minute >= OPEN_FROM or minute < OPEN_UNTIL


# ------------------------------------------------------------------ 存、讀

def _schema(connection: Any) -> None:
    global _ready_schema
    import database

    path = str(database.DATABASE_PATH)
    if _ready_schema == path:
        return
    connection.execute(
        """CREATE TABLE IF NOT EXISTS bars_older_days (
            trade_date TEXT NOT NULL, market TEXT NOT NULL, n INTEGER NOT NULL, tries INTEGER NOT NULL, noted_at TEXT NOT NULL, payload BLOB NOT NULL,
            PRIMARY KEY (trade_date, market)
        )"""
    )
    connection.execute("CREATE TABLE IF NOT EXISTS bars_older (stock_code TEXT PRIMARY KEY, n INTEGER NOT NULL, payload BLOB NOT NULL)")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS bars_older_events (
            kind TEXT NOT NULL, stock_code TEXT NOT NULL, ex_date TEXT NOT NULL, factor REAL NOT NULL, source TEXT NOT NULL, note TEXT,
            PRIMARY KEY (kind, stock_code, ex_date)
        )"""
    )
    connection.execute("CREATE TABLE IF NOT EXISTS bars_older_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    _ready_schema = path


def _get(key: str) -> Any:
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT value FROM bars_older_meta WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _put(connection: Any, key: str, value: Any) -> None:
    connection.execute("INSERT OR REPLACE INTO bars_older_meta (key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))


def _pack_day(rows: Iterable[tuple[str, float, float, float, float, int]]) -> tuple[int, bytes]:
    lines = [f"{code},{','.join(str(round(x * SCALE)) for x in prices)},{int(volume)}" for code, *prices, volume in rows]
    return len(lines), zlib.compress("\n".join(sorted(lines)).encode("ascii"), 9) if lines else b""


def _save_day(day: str, market: str, rows: Sequence[tuple[str, float, float, float, float, int]]) -> None:
    n, blob = _pack_day(rows)
    with get_connection() as connection:
        _schema(connection)
        connection.execute("""INSERT INTO bars_older_days (trade_date, market, n, tries, noted_at, payload) VALUES (?, ?, ?, 1, ?, ?)
                              ON CONFLICT(trade_date, market) DO UPDATE SET n = excluded.n, tries = tries + 1, noted_at = excluded.noted_at, payload = excluded.payload""",
                           (day, market, n, _now().isoformat(timespec="seconds"), blob))


def _have() -> dict[tuple[str, str], tuple[int, int]]:
    """{(日期, 市場): (幾檔, 問過幾次)}。"""
    with get_connection() as connection:
        _schema(connection)
        return {(str(d), str(m)): (int(n), int(t)) for d, m, n, t in connection.execute("SELECT trade_date, market, n, tries FROM bars_older_days").fetchall()}


COLUMNS = "HIIIII"                    # 日期（2000-01-01 起第幾天）、開、高、低、收、張


def _pack_stock(columns: Sequence[array]) -> bytes:
    if sys.byteorder != "little":     # 固定存小端序，換機器也讀得回來
        columns = [array(c.typecode, c) for c in columns]
        for column in columns:
            column.byteswap()
    return zlib.compress(b"".join(c.tobytes() for c in columns), 6)


def _unpack_stock(n: int, blob: bytes) -> list[array]:
    raw, out, at = zlib.decompress(blob), [], 0
    for kind in COLUMNS:
        column = array(kind)
        size = column.itemsize * n
        column.frombytes(raw[at:at + size])
        if sys.byteorder != "little":
            column.byteswap()
        out.append(column)
        at += size
    return out


def ready() -> dict[str, Any] | None:
    """收齊了＝{version, start, until, days, codes, bars, doubts, …}；還沒＝None。"""
    out = _get("ready")
    return out if out and out.get("format") == FORMAT and out.get("start") == START.isoformat() else None


def usable() -> dict[str, Any] | None:
    """條件名單可不可以用：收齊了、開關開著、跟 bars_1d 接得起來。抄過來的那一段用完了還沒再抄（關掉太久），中間會缺一段：
    寧可照舊只用 bars_1d，不拿缺一段的去算；補好以後自己恢復。"""
    done = ready() if enabled() else None
    if done:
        with get_connection() as connection:
            first = _bar_day(connection, "0000")
        if first is None or first > done["until"]:
            return None
    return done


def version() -> str:
    """條件名單的版本要接這個：還不能用＝空的；收齊、重抓過會變。從 bars_1d 抄過來的不影響（內容一樣，只是換地方放）。"""
    done = usable()
    return done["version"] if done else ""


def rows_of(connection: Any, code: str, before: str) -> list[tuple[str, float, float, float, float, int]]:
    """這一檔 before 那天以前（不含）的日K，沒還原：[(日期, 開, 高, 低, 收, 張)]，舊到新。"""
    row = connection.execute("SELECT n, payload FROM bars_older WHERE stock_code = ?", (code,)).fetchone()
    if not row:
        return []
    days, *prices, volumes = _unpack_stock(int(row[0]), row[1])
    end = bisect_left(days, date.fromisoformat(before).toordinal() - EPOCH)
    return [(date.fromordinal(d + EPOCH).isoformat(), o / SCALE, h / SCALE, lo / SCALE, c / SCALE, v)
            for d, o, h, lo, c, v in zip(days[:end], *(p[:end] for p in prices), volumes[:end])]


def load_events(codes: Iterable[str]) -> dict[str, list[tuple[str, float]]]:
    """還原事件：原本那兩張表的＋這裡存的更早的（同一檔同一天以原本的為準；分割減資照舊 20 天內不同來源只留一筆）。格式跟 flip_live._load_events 一樣。"""
    codes = list(codes)
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT kind, stock_code, ex_date, factor, source FROM bars_older_events ORDER BY ex_date").fetchall()
    splits = price_adjust.load_events(codes, extra=[(str(c), str(d), float(f), str(s)) for kind, c, d, f, s in rows if kind == "adjust"])
    dividends = {c: dict(v) for c, v in dividend_adjust.load_events(codes, include_rights=True).items()}
    wanted = set(codes)
    for kind, code, day, factor, _source in rows:
        if kind == "dividend" and code in wanted:
            dividends.setdefault(str(code), {}).setdefault(str(day), float(factor))
    return {c: sorted([*splits.get(c, ()), *dividends.get(c, {}).items()]) for c in codes}


def _save_events(kind: str, events: Iterable[dict[str, Any]], done: str | None = None) -> int:
    """寫入事件；同一檔同一天已經有來源等級更高的分割減資就不蓋。done＝這一份抓過了，一起記下來。"""
    count = 0
    with get_connection() as connection:
        _schema(connection)
        old = {(str(c), str(d)): str(s) for c, d, s in connection.execute("SELECT stock_code, ex_date, source FROM bars_older_events WHERE kind = ?", (kind,))}
        rank = price_adjust.SOURCE_RANK
        for e in events:
            key = (str(e["code"]).strip().upper(), str(e["date"])[:10])
            if key in old and rank.get(old[key], 9) < rank.get(e["source"], 9):
                continue
            connection.execute("INSERT OR REPLACE INTO bars_older_events (kind, stock_code, ex_date, factor, source, note) VALUES (?, ?, ?, ?, ?, ?)",
                               (kind, *key, round(float(e["factor"]), 8), e["source"], e.get("note")))
            old[key] = e["source"]
            count += 1
        if done:
            row = connection.execute("SELECT value FROM bars_older_meta WHERE key = 'events'").fetchone()
            _put(connection, "events", sorted({*(json.loads(row[0]) if row else []), done}))
    return count


# ------------------------------------------------------------------ bars_1d 從哪天開始、還缺哪幾天

def _bar_day(connection: Any, after: str) -> str | None:
    """bars_1d 裡 after 之後（不含）最早有資料的那天。"""
    row = connection.execute("SELECT substr(MIN(bar_time), 1, 10) FROM bars_1d WHERE bar_time > ?", (after + "z",)).fetchone()
    return str(row[0]) if row and row[0] else None


def first_full_day() -> str | None:
    """bars_1d 第一個上市、上櫃都收齊的日子（前面零星幾檔的不算）。"""
    with get_connection() as connection:
        day = _bar_day(connection, "0000")
        while day:
            counts = {str(m): int(n) for m, n in connection.execute(
                """SELECT s.market, COUNT(*) FROM bars_1d b JOIN stocks s ON s.stock_code = b.stock_code
                   WHERE b.bar_time >= ? AND b.bar_time < ? GROUP BY s.market""", (day, day + "z"))}
            if counts.get("TSE", 0) >= TSE_MIN and counts.get("OTC", 0) >= OTC_MIN:
                return day
            day = _bar_day(connection, day)
    return None


def plan(have: dict[tuple[str, str], tuple[int, int]], first: str) -> dict[str, list[str]]:
    """START～first 前一天的平日，還要做什麼：{tse: 要問證交所的, otc: 要從鏡像讀的, doubts: 問完了兩邊休市還是對不起來的}。"""
    out: dict[str, list[str]] = {"tse": [], "otc": [], "doubts": []}
    for day in bars_history._weekdays(START, date.fromisoformat(first) - timedelta(days=1)):
        iso = day.isoformat()
        if (iso, DAY) in have:
            continue
        tse, otc = have.get((iso, "TSE")), have.get((iso, "OTC"))
        if otc is None:
            out["otc"].append(iso)
        if tse is None:
            out["tse"].append(iso)
        elif otc is not None and (tse[0] > 0) != (otc[0] > 0):
            side, asked = ("otc", otc[1]) if tse[0] else ("tse", tse[1])        # 沒資料的那一邊
            out[side if asked < MAX_TRIES else "doubts"].append(iso)
    return out


# ------------------------------------------------------------------ 抓

class _Pace:
    """每次連外之前先問可不可以、之後隔一下；失敗太多次就收工。"""

    def __init__(self, sleep: Callable[[float], None], now: Callable[[], datetime]) -> None:
        self.sleep, self.now, self.failures, self.streak = sleep, now, 0, 0

    def wait_turn(self) -> None:
        while True:
            if not may_fetch(self.now()):
                raise Stop("quiet")
            if not bars_history._run_lock.locked():
                return
            self.sleep(15.0)

    def ok(self) -> None:
        self.streak = 0
        self.sleep(TWSE_DELAY)

    def failed(self, what: str, error: Exception) -> None:
        self.failures += 1
        self.streak += 1
        _state["failures"], _state["lastError"] = self.failures, f"{what}：{type(error).__name__}: {error}"[:300]
        logger.warning("更早的日K：%s", _state["lastError"])
        if self.streak >= STOP_STREAK or self.failures >= STOP_TOTAL:
            raise Stop("stopped")
        self.sleep(60.0 if self.streak >= PAUSE_AFTER else TWSE_DELAY * 2)


def fetch_tse_day(day: date, fetcher: Callable[..., Any] = partial(fetch_json, retries=0)) -> list[dict[str, Any]]:
    """證交所那天的全市場行情；沒資料（休市）＝空的。看不懂的、別天的、只有幾檔的一律丟錯，不可以當成休市。"""
    payload = fetcher(TWSE_DAILY_URL, {"date": f"{day:%Y%m%d}", "type": "ALLBUT0999", "response": "json"})
    if not isinstance(payload, dict):
        raise ValueError("回的不是資料")
    shown = str(payload.get("date") or "")
    if len(shown) == 8 and shown.isdigit() and shown != f"{day:%Y%m%d}":
        raise ValueError(f"回的是 {shown} 的")
    rows = parse_market_payload(payload, day, "TSE")
    if len(rows) < TSE_MIN and (rows or any((t or {}).get("data") for t in payload.get("tables") or [])):
        raise ValueError(f"只讀到 {len(rows)} 檔")
    return rows


def _collect_tse(todo: Sequence[str], pace: _Pace, fetcher: Callable[[date], list[dict[str, Any]]]) -> None:
    for k, iso in enumerate(todo):
        _state["note"] = f"上市 {iso}（這一輪第 {k + 1} 天，共 {len(todo)} 天）"
        pace.wait_turn()
        try:
            rows = fetcher(date.fromisoformat(iso))
        except Exception as error:  # noqa: BLE001
            pace.failed(f"證交所 {iso}", error)
            continue
        _save_day(iso, "TSE", [(r["stock_code"], r["open"], r["high"], r["low"], r["close"], r["volume"]) for r in rows])
        pace.ok()


def _months(first: date, last: date) -> list[str]:
    return [f"{a:%Y-%m}" for a, _b in dividend_adjust.month_ranges(first, last)]


def _mirror_months(first: str, raw: Callable[[str], bytes]) -> tuple[list[str], dict[str, Any]]:
    """(要讀的月份：從頭到 bars_1d 第一天的下個月, 鏡像目錄裡每個月有幾天)。"""
    listed = json.loads(bars_history._mirror_get("quotes/index.json", volatile=True, raw=raw).decode("utf-8")).get("months") or {}
    return _months(START, _after(first)), listed


def _after(first: str) -> date:
    return (date.fromisoformat(first).replace(day=1) + timedelta(days=32)).replace(day=28)


def _mended(first: str, raw: Callable[[str], bytes]) -> bool:
    """收齊以後還有對不起來的日子（doubts）：鏡像那幾個月後來有沒有補過。只看一眼目錄；連不到＝沒有。"""
    try:
        months, listed = _mirror_months(first, raw)
    except Exception:  # noqa: BLE001
        logger.warning("更早的日K：鏡像目錄讀不到", exc_info=True)
        return False
    return {ym: (listed.get(ym) or {}).get("days") for ym in months} != _get("mirror")


def _collect_otc(todo: Sequence[str], first: str, raw: Callable[[str], bytes]) -> list[str]:
    """上櫃：從鏡像一個月一份讀，補 todo 那幾天；順便從頭到 bars_1d 第一天（first）的下個月用漲跌反推變更面額。回鏡像還沒有的月份、日子（空的＝都有）。
    每次都從 START 開始讀（要接著前一次成交的收盤），少了哪個月就先不做，等鏡像補好。"""
    global _mirror_seen
    after = _after(first)
    months, listed = _mirror_months(first, raw)
    missing = [ym for ym in months if ym not in listed]
    if missing:
        return missing
    look = json.dumps({ym: listed[ym] for ym in months}, sort_keys=True)
    if _mirror_seen[0] == look and set(_mirror_seen[1]) <= set(todo):
        return _mirror_seen[1]
    wanted, before, trading, events = set(todo), {}, [], []
    for ym in months:
        month = bars_history.load_mirror_month(ym, volatile=True, raw=raw)
        closed = set(month.get("closed") or [])
        for iso in [d.isoformat() for d in bars_history._weekdays(max(START, date.fromisoformat(ym + "-01")), after) if f"{d:%Y-%m}" == ym]:
            rows = month["days"].get(iso)
            if not rows:
                if iso in wanted and iso in closed:
                    _save_day(iso, "OTC", [])
                elif iso in wanted:
                    missing.append(iso)
                continue
            if len(rows) < OTC_MIN:
                missing.append(iso)
                continue
            events.extend(price_adjust.quote_ref_events(iso, rows, before, trading[-5:][::-1]))
            trading.append(iso)
            for row in rows:
                before[str(row[0]).strip().upper()] = (iso, float(row[5]))
            if iso in wanted:
                _save_day(iso, "OTC", [(str(r[0]).strip().upper(), *map(float, r[2:6]), shares_to_lots(r[7])) for r in rows])
        time.sleep(0.05)
    _save_events("adjust", events)
    with get_connection() as connection:
        _put(connection, "mirror", {ym: listed[ym].get("days") for ym in months})
    _mirror_seen = (look, missing) if missing else ("", [])
    return missing


def _event_jobs(seam: str) -> list[tuple[str, str, str, Callable[..., list[dict[str, Any]]]]]:
    """接縫以前要抓的每一份事件表：(名字, 哪一種, 要不要有東西, 怎麼抓)。接縫以後的 bars_history 已經收了。"""
    last = date.fromisoformat(seam)
    jobs: list[tuple[str, str, str, Callable[..., list[dict[str, Any]]]]] = []
    for year in range(START.year, last.year + 1):
        params = {"startDate": f"{year}0101", "endDate": f"{year}1231", "response": "json"}
        for kind, url in TABLES:
            jobs.append((f"twse-{kind}-{year}", "adjust", "some" if kind == "reduction" else "any",
                         lambda table, _raw, url=url, params=params, kind=kind: price_adjust.parse_official_table(table(url, params), source="twse", kind=kind)))
        jobs.append((f"tpex-reduction-{year}", "adjust", "some", lambda _table, raw, year=year: price_adjust.parse_official_table(
            json.loads(bars_history._mirror_get(f"actions/revivt-{year}.json", volatile=True, raw=raw).decode("utf-8")), source="tpex", kind="reduction")))
        jobs.append((f"tpex-dividend-{year}", "dividend", "some", lambda _table, raw, year=year: dividend_adjust.parse_table(
            json.loads(bars_history._mirror_get(f"actions/exdiv-{year}.json", volatile=True, raw=raw).decode("utf-8")), source="tpex")))
    for first, end in dividend_adjust.month_ranges(START, (last.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)):
        params = {"startDate": f"{first:%Y%m%d}", "endDate": f"{end:%Y%m%d}", "response": "json"}
        jobs.append((f"twse-dividend-{first:%Y-%m}", "dividend", "some",
                     lambda table, _raw, params=params: dividend_adjust.parse_table(table(dividend_adjust.TWSE_DIVIDEND_URL, params), source="twse")))
    return jobs


def _collect_events(seam: str, pace: _Pace, table: Callable[..., Any], raw: Callable[[str], bytes]) -> list[str]:
    """還沒抓過的事件表。回還缺的名字（鏡像那幾份還沒有的）。"""
    done, tries, missing = set(_get("events") or []), dict(_get("tries") or {}), []
    for name, kind, expect, get in _event_jobs(seam):
        if name in done:
            continue
        _state["note"] = f"還原事件 {name}"
        pace.wait_turn()
        try:
            rows = get(table, raw)
            if not rows and expect == "some" and tries.get(name, 0) + 1 < MAX_TRIES:      # 整份是空的：可能是對方那次沒回好，下一輪再問，問三次都空的才相信
                tries[name] = tries.get(name, 0) + 1
                with get_connection() as connection:
                    _put(connection, "tries", tries)
                raise ValueError("一筆都沒有")
        except Exception as error:  # noqa: BLE001
            missing.append(name)
            if name.startswith("tpex") and getattr(error, "code", None) == 404:           # 鏡像還沒有這一份：不是連線壞掉
                continue
            pace.failed(name, error)
            continue
        _save_events(kind, rows, name)
        if name.startswith("twse"):
            pace.ok()
    return missing


# ------------------------------------------------------------------ 從 bars_1d 抄、整理成一檔一列

def _handover(first: str, sleep: Callable[[float], None]) -> str:
    """把 bars_1d 開頭 HANDOVER_DAYS 個交易日抄一份過來（它的舊日子會被刪掉）。回抄到哪一天。"""
    have, days, day = _have(), [], first
    with get_connection() as connection:
        while day and len(days) < HANDOVER_DAYS:
            days.append(day)
            day = _bar_day(connection, day)
    for before, iso in zip([None, *days], days):
        if (iso, DAY) in have:
            continue
        with get_connection() as connection:
            rows = [tuple(r) for r in connection.execute(
                "SELECT stock_code, open, high, low, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ?", (iso, iso + "z"))]
        _save_day(iso, DAY, rows)
        for d in bars_history._weekdays(date.fromisoformat(before) + timedelta(days=1), date.fromisoformat(iso) - timedelta(days=1)) if before else ():
            if (d.isoformat(), DAY) not in have:
                _save_day(d.isoformat(), DAY, [])        # 中間沒有日K的平日＝休市：之後 bars_1d 刪到這裡也不用再問
        sleep(0.05)
    return days[-1]


def _margin(first: str, until: str) -> int:
    """抄過來的還剩幾個交易日是 bars_1d 也有的。"""
    n, day = 0, first
    with get_connection() as connection:
        while day and day <= until and n < HANDOVER_LOW:
            n, day = n + 1, _bar_day(connection, day)
    return n


def _pivot(sleep: Callable[[float], None]) -> tuple[dict[str, list[array]], list[str]]:
    """每天一份 → 每檔一份：({代號: 六個欄位}, 有開盤的日子)。只留 bars_1d 裡還有的股票。約 200 萬根，陣列存著約 45 MB。"""
    with get_connection() as connection:
        listed = {str(r[0]) for r in connection.execute("SELECT DISTINCT stock_code FROM bars_1d")}
        days = [str(r[0]) for r in connection.execute("SELECT DISTINCT trade_date FROM bars_older_days WHERE n > 0 ORDER BY trade_date")]
    out: dict[str, list[array]] = {}
    for iso in days:
        at = date.fromisoformat(iso).toordinal() - EPOCH
        with get_connection() as connection:
            blobs = [bytes(r[0]) for r in connection.execute("SELECT payload FROM bars_older_days WHERE trade_date = ? AND n > 0", (iso,))]
        for blob in blobs:
            for line in zlib.decompress(blob).decode("ascii").split("\n"):
                code, *values = line.split(",")
                if code not in listed:
                    continue
                columns = out.get(code)
                if columns is None:
                    columns = out[code] = [array(kind) for kind in COLUMNS]
                if columns[0] and columns[0][-1] == at:          # 同一天兩個市場都有同一檔（轉上市那天）：只留一筆
                    continue
                for column, value in zip(columns, (at, *map(int, values))):
                    column.append(value)
        sleep(0.005)
    return out, days


def _bars(columns: Sequence[array]) -> list[tuple[str, float, float, float, float, int]]:
    return [(date.fromordinal(d + EPOCH).isoformat(), o / SCALE, h / SCALE, lo / SCALE, c / SCALE, v) for d, o, h, lo, c, v in zip(*columns)]


def _infer(stocks: dict[str, list[array]], days: list[str], sleep: Callable[[float], None]) -> int:
    """看日K推測：停止買賣後開盤跳成整數倍、又沒有別的來源的（ETF 分割）。跟 bars_history.infer_events 同一條，看的是這裡的日子。"""
    known = {c: [d for d, _f in v] for c, v in price_adjust.load_events(list(stocks), extra=_split_rows()).items()}
    found: list[dict[str, Any]] = []
    for code, columns in stocks.items():
        found.extend(price_adjust.detect_halt_jumps({code: _bars(columns)}, days, known))
        sleep(0)
    return _save_events("adjust", found)


def _split_rows() -> list[tuple[str, str, float, str]]:
    with get_connection() as connection:
        _schema(connection)
        return [(str(c), str(d), float(f), str(s)) for c, d, f, s in connection.execute("SELECT stock_code, ex_date, factor, source FROM bars_older_events WHERE kind = 'adjust'")]


def _jumps(stocks: dict[str, list[array]], days: list[str]) -> list[list[Any]]:
    """還原以後，相鄰兩個交易日的收盤還差超過 10.5% 的（一般股票；上市前五天不算）：應該接近 0，多了＝漏抓事件。"""
    place, events, out = {d: i for i, d in enumerate(days)}, load_events(stocks), []
    for code, columns in stocks.items():
        if len(code) != 4 or code.startswith("00"):
            continue
        rows = price_adjust.adjust_bars(_bars(columns), events.get(code))
        new = 0 if place[rows[0][0]] == 0 else 6                                         # 第一天就有的＝老股票
        for k, (a, b) in enumerate(zip(rows, rows[1:]), 1):
            if k >= new and place[b[0]] - place[a[0]] == 1 and a[4] > 0 and abs(b[4] / a[4] - 1) > JUMP:
                out.append([code, b[0], round((b[4] / a[4] - 1) * 100, 1)])
    return sorted(out, key=lambda x: x[1])


def _source_key() -> str:
    """抓回來的東西和事件有沒有變（從 bars_1d 抄的不算）。"""
    digest = hashlib.sha1(f"{FORMAT}|{START}".encode())
    with get_connection() as connection:
        for row in connection.execute("SELECT trade_date, market, n, payload FROM bars_older_days WHERE market <> ? ORDER BY trade_date, market", (DAY,)):
            digest.update(f"{row[0]}{row[1]}{row[2]}{zlib.crc32(row[3])}".encode())
        for row in connection.execute("SELECT kind, stock_code, ex_date, factor FROM bars_older_events ORDER BY kind, stock_code, ex_date"):
            digest.update(f"{row[0]}{row[1]}{row[2]}{row[3]}".encode())
    return digest.hexdigest()[:10]


def _publish(first: str, doubts: list[str], sleep: Callable[[float], None], *, infer: bool) -> dict[str, Any]:
    """都到齊了：抄 bars_1d 開頭那一段、整理成一檔一列，一次寫進去（讀的人不會讀到一半新一半舊）。"""
    until = _handover(first, sleep)
    stocks, days = _pivot(sleep)
    if infer:
        _infer(stocks, days, sleep)
    jumps = _jumps(stocks, days)
    blobs = []
    for code, columns in stocks.items():
        blobs.append((code, len(columns[0]), _pack_stock(columns)))
    done = {"version": _source_key(), "format": FORMAT, "start": START.isoformat(), "until": until, "days": len(days), "codes": len(blobs), "bars": sum(b[1] for b in blobs),
            "kb": round(sum(len(b[2]) for b in blobs) / 1024), "doubts": doubts, "jumps": len(jumps), "jumpSamples": jumps[-5:], "builtAt": _now().isoformat(timespec="seconds")}
    with get_connection() as connection:
        connection.execute("DELETE FROM bars_older")
        connection.executemany("INSERT INTO bars_older (stock_code, n, payload) VALUES (?, ?, ?)", blobs)
        _put(connection, "ready", done)
    logger.info("更早的日K：整理好 %s", done)
    return done


# ------------------------------------------------------------------ 一輪

def run_round(*, now: Callable[[], datetime] = _now, tse: Callable[[date], list[dict[str, Any]]] = fetch_tse_day, table: Callable[..., Any] = partial(fetch_json, retries=0),
              raw: Callable[[str], bytes] = bars_history._download, sleep: Callable[[float], None] = time.sleep) -> str:
    """跑一輪，回結果：done 收齊了、waiting 在等別的（日K三年回補、鏡像）、quiet 現在不能抓、busy 有人在跑、stopped 失敗太多次、error。"""
    if not _run_lock.acquire(blocking=False):
        return "busy"
    _state.update(running=True, stage=None, note=None, failures=0, lastRunAt=now().isoformat(timespec="seconds"))
    try:
        result = _round(_Pace(sleep, now), tse, table, raw, sleep)
        if result == "done":
            _state["lastError"] = None
    except Stop as stop:
        result = str(stop.args[0])
    except Exception as error:  # noqa: BLE001
        logger.exception("更早的日K：這一輪失敗")
        _state["lastError"] = f"{type(error).__name__}: {error}"[:300]
        result = "error"
    finally:
        _state["running"] = False
        _run_lock.release()
    _state["lastResult"] = result
    return result


def _round(pace: _Pace, tse: Callable[[date], list[dict[str, Any]]], table: Callable[..., Any], raw: Callable[[str], bytes], sleep: Callable[[float], None]) -> str:
    initialize_database()
    if not may_fetch(pace.now()):
        return "quiet"
    first, seam = first_full_day(), _get("seam")
    if first is None or seam is None and date.fromisoformat(first) > bars_history.target_start(pace.now().date()) + timedelta(days=14):
        _state["note"] = "等日K三年回補先補完"
        return "waiting"
    if seam is None:
        seam = first
        with get_connection() as connection:
            _put(connection, "seam", seam)
    _state["first"] = first
    have = _have()
    left = plan(have, first)
    done = ready()
    if done and left["doubts"] and not left["otc"] and _mended(max(seam, first), raw):
        left["otc"] = [day for day in left["doubts"] if not have[day, "OTC"][0]]              # 鏡像後來補過：記成休市的那幾天再讀一次
    if done and not left["tse"] and not left["otc"]:
        if _margin(first, done["until"]) < HANDOVER_LOW:
            _state["stage"] = "handover"
            _publish(first, done["doubts"], sleep, infer=False)
        _state.update(stage="done", note=None)
        return "done"
    waiting = []
    if left["otc"]:
        _state["stage"] = "otc"
        pace.wait_turn()
        try:
            waiting = _collect_otc(left["otc"], max(seam, first), raw)                 # 鏡像很晚才補好的話，bars_1d 開頭可能已經刪掉好幾個月
        except Exception as error:  # noqa: BLE001 - 鏡像連不到：上市照樣補
            waiting = left["otc"]
            _state["lastError"] = f"上櫃鏡像：{type(error).__name__}: {error}"[:300]
        _state["otcMissing"] = waiting[:40]
    _state["stage"] = "tse"
    _collect_tse(plan(_have(), first)["tse"], pace, tse)
    _state["stage"] = "events"
    waiting = [*waiting, *_collect_events(seam, pace, table, raw)]
    left = plan(_have(), first)
    if waiting or left["tse"] or left["otc"] or len(left["doubts"]) > MAX_DOUBT:
        _state["note"] = "還缺：" + "、".join([*dict.fromkeys([*waiting, *left["tse"], *left["otc"], *left["doubts"]])][:8])
        return "waiting"
    _state.update(stage="pack", note="整理成一檔一列")
    _publish(first, left["doubts"], sleep, infer=True)
    _state.update(stage="done", note=None)
    return "done"


def status() -> dict[str, Any]:
    """進度（唯讀）：上市、上櫃各收了幾天、還缺幾天、事件表抓了幾份、收齊了沒。"""
    initialize_database()
    have, seam, done = _have(), _get("seam"), ready()
    out: dict[str, Any] = {"enabled": enabled(), "started": _started, **_state, "start": START.isoformat(), "seam": seam, "ready": done}
    for market in ("TSE", "OTC"):
        days = {d: n for (d, m), (n, _t) in have.items() if m == market}
        out[market.lower()] = {"days": sum(1 for n in days.values() if n), "closed": sum(1 for n in days.values() if not n), "last": max(days, default=None)}
    if seam:
        left = plan(have, max(seam, _state["first"] or seam))
        for market in ("tse", "otc"):
            out[market]["left"] = len(left[market])
        jobs = [name for name, *_rest in _event_jobs(seam)]
        out["doubts"], out["events"] = left["doubts"], {"done": len(set(jobs) & set(_get("events") or [])), "total": len(jobs)}
    return out


# ------------------------------------------------------------------ 背景

def _loop() -> None:
    time.sleep(START_DELAY_SECONDS)
    while True:
        try:
            wait = WAIT.get(run_round(), 3600)
        except Exception:  # noqa: BLE001
            logger.exception("更早的日K：背景失敗")
            wait = WAIT["error"]
        _state["nextRunAt"] = (_now() + timedelta(seconds=wait)).isoformat(timespec="seconds")
        time.sleep(wait)


def start_older_bars() -> bool:
    global _started
    with _lock:
        if _started or not enabled():
            return False
        _started = True
    threading.Thread(target=_loop, name="hanstock-older-bars", daemon=True).start()
    return True
