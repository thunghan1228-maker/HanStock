"""選股頁條件分頁的後端名單（2026-12-27）：均線、K線、指標、萬紫千紅、量、籌碼每一條，全市場哪幾檔符合。給 /api/hub/pick-conds；
均線分頁換參數用的原料（每檔的指數均線、布林、轉換線…）一起算好，給 /api/hub/pick-ma。

  - 規則：技術類在 pick_cond_rules.py，籌碼類在 pick_cond_chips.py；這裡管「全市場跑一遍、存起來、回給網頁」。
  - 名單範圍跟四組天燈（lamp4.py）一樣：最近 10 個交易日有日K的一般股票裡，那天有成交的；除權息事件還沒補進來、還原價不對的幾檔不列。
  - 日線用最近 365 根還原日K（跟天燈、K 線圖同一份；只有九尾狐和換參數的原料用 780 根，越長越準）；
    週線、月線用還原日K 合成，還沒走完的這週、這個月也算一根：2021 年起的日K 收齊以後（older_bars.py）從那裡接到最新，月線 72 根起；
    還沒收齊就跟 K 線圖的週線、月線一樣，只用最近 780 根日K。日線那一份不受影響。
  - 最新一天和前兩個交易日各一份，日線、週線、月線三種，存在資料庫 pick_conds_daily（壓縮的 JSON）：重新啟動直接讀，不用重算。
    同一天的條件和原料、日週月都是同一次算好、一次存進去：codes 一樣、sig 一樣；網頁分開抓的幾份 sig 相同才可以拿索引互相對。
  - 什麼時候算：背景每分鐘看一次日K有沒有新的（flip_live.book_key），連續兩次看到一樣的（資料停下來了）才算；盤中（交易日 08:25～13:35）不算。
    上櫃還沒到齊的先等 20 分鐘，還是不齊就照有的算、complete＝False，到齊了再算一次。籌碼晚上才陸續公布，只重算籌碼那幾條（一兩秒）。
  - 一檔一檔算、算完就丟，每幾檔停一下，不佔記憶體也不擋別的請求；全部約 2000 檔。
  - ETF 專區（2026-12-30 使用者）：同一套規則、同樣的格式，名單換成 ETF（etf_list.is_etf），另外存一份（part 前面加 etf_）；問的時候帶 u=etf。
    ETF 沒有的（籌碼那幾條、漲跌停）寫在 none 裡。那一份的版本跟一般股票分開記，改 ETF 不會讓一般股票整份重算。
  - 不問永豐、不問 FinMind、不連外。這些只是名單，不是買賣訊號。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

import pick_cond_chips as chips
import pick_cond_rules as rules
import etf_list
import older_bars
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from pick_cond_rules import Series
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.pick_conds")
TW_TZ = timezone(timedelta(hours=8))

VERSION = 1
RULES_VERSION = 7                  # 規則改了就加一：存著的全部重算
FRAMES = ("d", "w", "m")
MA = "ma_"                         # 資料庫裡換參數原料那幾份叫 ma_d、ma_w、ma_m
ETF = "etf_"                       # ETF 那幾份叫 etf_d、etf_ma_d…
ETF_VERSION = 1                    # 只有 ETF 那幾份的算法改了就加一
FRAME_LABEL = {"d": "日", "w": "週", "m": "月"}
NO_DR = ("k_", "k3_", "tw_", "god5_", "hi", "near240", "up2", "up3", "up4", "up5", "limit", "v_", "lamp", "sup_turn", "near20_", "near_top")      # 這幾條（網頁「K線」「量價」那兩頁）不列存託憑證（名稱最後是 -DR）：跟著國外的股票跑，跟台股的比沒有意義
SHOW_DAYS = 3                      # 最新一天＋前兩個交易日
KEEP_DAYS = 6                      # 資料庫留幾個交易日
LONG_WINDOW = 780                  # 日線最多讀 780 根（九尾狐、換參數的原料）；更早的日K 還沒收齊時，週線、月線也用這 780 根，跟 K 線圖（long=1）一樣
ALL_WINDOW = 2000                  # 更早的日K 收齊以後，週線、月線要把 bars_1d 裡有的全部接上（那張表最多留八百多天）
START_DELAY_SECONDS = 10 * 60      # 剛開機先讓建狀態、日K回補那些重的做完
LOOP_SECONDS = 60
PARTIAL_WAIT_SECONDS = 20 * 60     # 日K沒到齊最多等這麼久
RETRY_SECONDS = 30 * 60            # 算失敗的隔這麼久再試
PAUSE_EVERY, PAUSE_SECONDS = 5, 0.01
QUIET = (8 * 60 + 25, 13 * 60 + 35)
LISTING_DAYS = 5                   # 新上市前五個交易日沒有漲跌幅限制
ABLE_PART = 0.2                    # 名單裡不到兩成的股票 K 棒夠算＝那一條不列（月線剛好差幾根的，只會列出幾檔常常沒成交、日K才拉得比較久的）
NOTE = ("每一條條件符合的股票（codes 的索引）；_u＝多方、_d＝空方。quad＝乖離／均線四項亮哪幾項：[索引, 組合]，組合照 bits 的順序加 1、2、4、8，都沒亮的不列。"
        "runs＝每檔一個數字（跟 codes 一檔對一檔）：ha 平均K線連續幾根同色（紅正、綠負）、hb 今天剛翻色時前面連續幾根不是這個顏色（不是剛翻＝0）、up 收盤連漲（正）連跌（負）幾根。"
        "sig 一樣的幾份（日、週、月、/api/hub/pick-ma）codes 才一樣。只是名單，不是買賣訊號。")
MA_FIELDS = [*rules.ROW_FIELDS, "v", "v20"]
MA_NOTE = ("rows 跟 codes 一檔對一檔，每一列照 fields 的順序；_1＝前一根。c＝還原收盤、e＝指數均線、m＝均線、s＝收盤的標準差（母體）、t9＝轉換線、k26＝樞紐線，"
           "v＝當天量、v20＝20 日均量（含當天）：真的成交張數（沒還原），週線、月線給的也是當天的。K 棒不夠＝null，數字留 6 位有效數字。只是算條件的原料，不是買賣訊號。")

_started = False
_lock = threading.Lock()
_run_lock = threading.Lock()       # 同時只算一次
_state: dict[str, Any] = {"lastLook": None, "lastBuild": None, "lastEtf": None, "lastChips": None, "lastError": None}
_bodies: "OrderedDict[tuple, bytes]" = OrderedDict()     # (資料庫, 日期, tf, 技術版本, 籌碼版本) → 回應（JSON bytes）
MAX_BODIES = SHOW_DAYS * len(FRAMES) * 2      # 一般股票、ETF


def enabled() -> bool:
    return os.getenv("HANSTOCK_PICK_CONDS_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


# ------------------------------------------------------------------ 存、讀

def _schema(connection: Any) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS pick_conds_daily (
            trade_date TEXT NOT NULL,
            part TEXT NOT NULL,
            version TEXT NOT NULL,
            payload BLOB NOT NULL,
            built_at TEXT NOT NULL,
            PRIMARY KEY (trade_date, part)
        )"""
    )


def _save(day: str, version: str, parts: Mapping[str, dict[str, Any] | bytes]) -> None:
    """parts＝{哪一份: 內容}：d／w／m（技術類）、ma_d／ma_w／ma_m（換參數的原料，已經是 JSON bytes）、c（籌碼；裡面記著它照哪一份 codes 排的）。
    一次存進去：不會有人讀到日線是新的、週線還是舊的。"""
    at = _now().isoformat(timespec="seconds")
    rows = [(day, part, version, gzip.compress(x if isinstance(x, bytes) else _pack(x), 6), at) for part, x in parts.items()]
    with get_connection() as connection:
        _schema(connection)
        connection.executemany("INSERT OR REPLACE INTO pick_conds_daily (trade_date, part, version, payload, built_at) VALUES (?, ?, ?, ?, ?)", rows)


def _blob(day: str, part: str) -> bytes | None:
    """存著的那一份，還是壓縮的。"""
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT payload FROM pick_conds_daily WHERE trade_date = ? AND part = ?", (day, part)).fetchone()
    return bytes(row[0]) if row else None


def _read(day: str, part: str) -> dict[str, Any] | None:
    blob = _blob(day, part)
    return json.loads(gzip.decompress(blob)) if blob else None


def _versions() -> dict[str, dict[str, str]]:
    """存著哪幾天：{日期: {part: 版本}}。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT trade_date, part, version FROM pick_conds_daily").fetchall()
    out: dict[str, dict[str, str]] = {}
    for day, part, version in rows:
        out.setdefault(str(day), {})[str(part)] = str(version)
    return out


def prune(keep: int = KEEP_DAYS) -> None:
    old = sorted(_versions())[:-keep]
    if old:
        with get_connection() as connection:
            connection.executemany("DELETE FROM pick_conds_daily WHERE trade_date = ?", [(d,) for d in old])


# ------------------------------------------------------------------ 技術類：全市場跑一遍

class _Ref:
    """lamp4._check_refs 核對參考價要看的那幾個欄位（跟 flip_live.Entry 同名）。"""

    __slots__ = ("code", "events", "last_date", "prev_date", "raw_prev")

    def __init__(self, code: str, events: Sequence[tuple[str, float]], last_date: str, prev_date: str | None, raw_prev: float | None) -> None:
        self.code, self.events, self.last_date, self.prev_date, self.raw_prev = code, events, last_date, prev_date, raw_prev

    def factor_between(self, after: str | None, upto: str) -> float:
        import flip_live

        return flip_live.Entry.factor_between(self, after, upto)  # type: ignore[arg-type]


class _Sheet:
    """一個日期、一種週期的結果：邊跑邊記第幾檔符合。"""

    def __init__(self, keys: Sequence[str]) -> None:
        self.keys = keys
        self.codes: list[str] = []
        self.up: list[list[int]] = [[] for _ in keys]
        self.down: list[list[int]] = [[] for _ in keys]
        self.able = [0] * len(keys)
        self.most = 0                                   # 最多的那一檔有幾根
        self.quads: list[tuple[int, int]] = []          # 每一檔乖離／均線四項亮哪幾項：(多方, 空方)
        self.runs: list[Sequence[int]] = []             # 每一檔的連續根數，順序跟 rules.RUNS 一樣
        self.rows: list[str] = []                       # 每一檔換參數的原料：直接記成 JSON 的一列（幾十萬個數字留著太佔記憶體）

    def add(self, code: str, marks: Iterable[int | None], bars: int, quad: tuple[int, int], row: Sequence[float | None], runs: Sequence[int]) -> None:
        at = len(self.codes)
        self.codes.append(code)
        self.quads.append(quad)
        self.runs.append(runs)
        self.rows.append("[" + ",".join(["null" if x is None else f"{x:.6g}" for x in row]) + "]")
        self.most = max(self.most, bars)
        for k, mark in enumerate(marks):
            if mark is None:
                continue
            self.able[k] += 1
            if mark & 1:
                self.up[k].append(at)
            if mark & 2:
                self.down[k].append(at)

    def kept(self, skip: set[str]) -> list[str]:
        return [c for c in self.codes if c not in skip]

    def raw(self, day: str, frame: str, complete: bool, skip: set[str], sig: str) -> bytes:
        """/api/hub/pick-ma 那一天那一種週期的整個回應。"""
        head = _empty_ma("ok", day, frame) | {"complete": complete, "sig": sig, "codes": self.kept(skip)}
        head.pop("rows")
        rows = ",".join(row for code, row in zip(self.codes, self.rows) if code not in skip)
        return _pack(head)[:-1] + f',"rows":[{rows}]}}'.encode()

    def payload(self, day: str, frame: str, complete: bool, skip: set[str], sig: str, dr: set[str], etf: bool = False) -> dict[str, Any]:
        keep = [i for i, c in enumerate(self.codes) if c not in skip]
        foreign = {i for i in keep if self.codes[i] in dr}
        place = {old: new for new, old in enumerate(keep)}
        conds: dict[str, list[int]] = {}
        none: dict[str, str] = {}
        for k, key in enumerate(self.keys):
            why = None
            if frame != "d" and not rules.on_long_tf(key):
                why = "只有日線有這一條"
            elif etf and key == "limit":
                why = "ETF 沒有這一條（每一種 ETF 的漲跌幅限制不一樣）"
            elif frame != "d" and key == "limit":
                why = "週線、月線沒有漲停、跌停"
            elif not self.able[k]:
                why = f"要 {rules.NEED.get(key, 2)} 根{FRAME_LABEL[frame]}K，現在最多只有 {self.most} 根"
            elif self.able[k] < len(self.codes) * ABLE_PART:
                why = f"要 {rules.NEED.get(key, 2)} 根{FRAME_LABEL[frame]}K，現在大部分{' ETF ' if etf else '股票'}都不夠"
            for suffix, hits in (("u", self.up[k]), ("d", self.down[k])):
                if why:
                    none[f"{key}_{suffix}"] = why
                else:
                    conds[f"{key}_{suffix}"] = [place[i] for i in hits if i in place and not (i in foreign and key.startswith(NO_DR))]
        lit = {"bits": list(rules.QUAD_BITS), **{s: [[place[i], q[k]] for i, q in enumerate(self.quads) if q[k] and i in place] for k, s in enumerate("ud")}}
        return {"date": day, "tf": frame, "complete": complete, "unchecked": len(self.codes) - len(keep), "sig": sig,
                "codes": [self.codes[i] for i in keep], "conds": conds, "none": none, "quad": lit,
                "runs": {name: [0 if i in foreign else self.runs[i][k] for i in keep] for k, name in enumerate(rules.RUNS)}}


def _sig(version: str, codes: Sequence[str]) -> str:
    return hashlib.sha1(f"{version}|{','.join(codes)}".encode()).hexdigest()[:12]


KEYS = [key for key, _need, _fn in rules.RULES] + ["limit"]


def _period_keys(days: Iterable[str]) -> dict[str, tuple[str, str]]:
    """日期 → (那一週的星期一, 那個月)；跟網頁 aggregateChartBars 一樣，週一開始。"""
    out = {}
    for d in days:
        day = date.fromisoformat(d)
        out[d] = ((day - timedelta(days=day.weekday())).isoformat(), d[:7])
    return out


class _Older:
    """更早的日K（older_bars.py）：一檔的整段還原日K＝更早的＋bars_1d 的，用同一份事件從頭乘一次，接縫的價格才會連著。"""

    def __init__(self, codes: Sequence[str]) -> None:
        self.events = older_bars.load_events(codes)

    def joined(self, connection: Any, code: str, bars: Sequence[dict[str, Any]]) -> tuple[Series, list[str]]:
        """bars＝這一檔在 bars_1d 的全部日K（舊到新）。回 (整段, 每一根的日期)。同一天兩邊都有＝用 bars_1d 的。"""
        from price_adjust import adjust_bars

        recent = [(str(b["ts"])[:10], b["open"], b["high"], b["low"], b["close"], b["volume"]) for b in bars]
        have = {r[0] for r in recent}
        rows = [r for r in older_bars.rows_of(connection, code, recent[-1][0]) if r[0] not in have]
        rows = sorted([*rows, *recent]) if rows else recent
        days, *columns = zip(*adjust_bars(rows, self.events.get(code)))
        return Series(*columns), list(days)


class _Long:
    """一檔的日K 合成週線、月線。last＝看到第幾根日K為止（那一週、那個月還沒走完的也算一根）。"""

    def __init__(self, series: Series, marks: Sequence[str]) -> None:
        self.s = series
        self.starts = [i for i, m in enumerate(marks) if not i or m != marks[i - 1]]
        ends = self.starts[1:] + [len(marks)]
        s = series
        self.bars = ([s.O[a] for a in self.starts], [max(s.H[a:b]) for a, b in zip(self.starts, ends)], [min(s.L[a:b]) for a, b in zip(self.starts, ends)],
                     [s.C[b - 1] for b in ends], [sum(s.V[a:b]) for a, b in zip(self.starts, ends)])

    def upto(self, last: int) -> Series:
        s = self.s
        k = next(n for n in range(len(self.starts) - 1, -1, -1) if self.starts[n] <= last)
        a, b = self.starts[k], last + 1
        tail = (s.O[a], max(s.H[a:b]), min(s.L[a:b]), s.C[last], sum(s.V[a:b]))
        return Series(*(column[:k] + [x] for column, x in zip(self.bars, tail)))


def _limit_mark(raw: Sequence[dict[str, Any]], i: int, events: Sequence[Any], adjusts: Sequence[tuple[str, float]], full_history: bool) -> int | None:
    """收盤是不是真的漲停（1）／跌停（2）：用沒還原的價格和交易所的升降單位。除權息、減資那天、新上市前五天不算（0）。"""
    import day_base
    import session_close

    if not i:
        return None
    day, before = str(raw[i]["ts"])[:10], str(raw[i - 1]["ts"])[:10]
    if i < LISTING_DAYS and full_history:
        return 0
    if any(before < e[0] <= day for e in events) or any(before < e[0] <= day for e in adjusts):
        return 0
    up_base, down_base = day_base.limit_bases(events, before, float(raw[i - 1]["close"]), day)
    up, down, close = session_close.limit_prices(up_base)[0], session_close.limit_prices(down_base)[1], float(raw[i]["close"])
    return rules.pair(abs(close - up) < 0.005, abs(close - down) < 0.005)


def build_day(days: Sequence[str], *, codes: Sequence[str] | None = None, pause: float = PAUSE_SECONDS,
              keep_going: Callable[[], bool] = lambda: True, versions: Mapping[str, str] | None = None, etf: bool = False) -> dict[str, dict[str, Any]]:
    """days＝要哪幾天的（都在最近 SHOW_DAYS 個交易日裡）。回 {日期: {哪一份: 內容}}，每一份直接交給 _save。keep_going 回 False 就中途停（快開盤了），回空的。
    versions＝{日期: 技術版本}，跟名單一起做成 sig。etf＝名單換成 ETF，每一份的名字前面加 etf_。"""
    import day_base
    import flip_live
    import lamp4
    from daily_bars_store import adjust_daily_bar_dicts, recent_bar_dates

    recent = recent_bar_dates(flip_live.RECENT_DAYS)
    wanted = [d for d in recent[:SHOW_DAYS] if d in set(days)]
    if not wanted:
        return {}
    until = recent[0] + "z"
    with get_connection() as connection:
        if codes is None:
            codes = [str(r[0]).strip().upper() for r in connection.execute(
                "SELECT DISTINCT stock_code FROM bars_1d WHERE bar_time >= ? AND bar_time < ?", (recent[-1], until))]
    codes = sorted({c for c in codes if (etf_list.is_etf if etf else lamp4._is_stock)(c)})
    events = flip_live._load_events(codes)
    older = _Older(codes) if older_bars.usable() else None
    bases = day_base.load(recent[-1], recent[0])
    names = flip_live._names()
    dr = {c for c in codes if c.startswith("91") and str(names(c) or "").strip().endswith("-DR")}
    sheets = {d: {f: _Sheet(KEYS) for f in FRAMES} for d in wanted}
    refs: dict[str, dict[str, _Ref]] = {d: {} for d in wanted}
    marks: dict[str, tuple[str, str]] = {}
    total = 0
    with get_connection() as connection:
        for position, code in enumerate(codes):
            if pause and position and position % PAUSE_EVERY == 0:
                time.sleep(pause)
                if not keep_going():
                    return {}
            rows = fetch_rows(connection, "SELECT bar_time, open, high, low, close, volume FROM bars_1d WHERE stock_code = ? AND bar_time < ? "
                                          "ORDER BY bar_time DESC LIMIT ?", (code, until, ALL_WINDOW if older else LONG_WINDOW))
            try:
                stored = flip_live._rows_to_bars(rows)
                raw = stored[-LONG_WINDOW:]
                if not raw:
                    continue
                total += 1
                stamps = [str(b["ts"])[:10] for b in raw]
                at = {d: i for i, d in enumerate(stamps[-SHOW_DAYS:], max(len(stamps) - SHOW_DAYS, 0)) if d in sheets}
                if not at:
                    continue
                full = Series.of(adjust_daily_bar_dicts(code, raw, events=events.get(code, []))[0])
                daily = full.tail(flip_live.WINDOW)
                cut = full.n - daily.n
                whole, dates = older.joined(connection, code, stored) if older else (full, stamps)
                before = whole.n - full.n                                                # 週線、月線那一段比日線多幾根
                fresh = [d for d in dates if d not in marks]
                if fresh:
                    marks.update(_period_keys(fresh))
                longer = {f: _Long(whole, [marks[d][k] for d in dates]) for k, f in enumerate(("w", "m"))}
                done: list[tuple[_Sheet, tuple]] = []                                    # 整檔都算好才一起放進去：算到一半壞掉的，每一份都不列
                for d, i in at.items():
                    limit = None if etf else _limit_mark(raw, i, bases.get(code, ()), events.get(code, ()), len(raw) < LONG_WINDOW)
                    traded = [b["volume"] for b in raw[max(i - 19, 0):i + 1]]            # 真的成交張數（沒還原），跟 lamp4 名單上的 vol、v20 一樣
                    volume = (traded[-1], sum(traded) / 20 if len(traded) == 20 else None)
                    done.append((sheets[d]["d"], ([*rules.evaluate(daily, i - cut), limit], i - cut + 1, rules.quad(daily, i - cut), [*rules.ma_row(full, i), *volume], rules.runs(daily, i - cut))))
                    for f, long in longer.items():
                        t = long.upto(before + i)
                        done.append((sheets[d][f], ([*rules.evaluate(t, t.n - 1), None], t.n, rules.quad(t, t.n - 1), [*rules.ma_row(t, t.n - 1), *volume], rules.runs(t, t.n - 1))))
                for sheet, row in done:
                    sheet.add(code, *row)
                for d, i in at.items():
                    refs[d][code] = _Ref(code, events.get(code, ()), d, stamps[i - 1] if i else None, float(raw[i - 1]["close"]) if i else None)
            except Exception:  # noqa: BLE001 - 一檔算不出來不擋別檔
                logger.warning("條件名單：%s 算不出來", code, exc_info=True)
    out: dict[str, dict[str, Any]] = {}
    for d in wanted:
        skip, _bases = lamp4._check_refs(flip_live, d, refs[d], lamp4.exchange_bases({"key": f"pick_conds:{flip_live.book_key(d)}"}, d))
        listed = len(refs[d])
        complete = bool(listed) and listed >= total * flip_live.COMPLETE_RATIO
        sig = _sig((versions or {}).get(d, ""), sheets[d]["d"].kept(skip))
        out[d], head = {}, ETF if etf else ""
        for f, sheet in sheets.pop(d).items():
            out[d][head + f], out[d][head + MA + f] = sheet.payload(d, f, complete, skip, sig, dr, etf), sheet.raw(d, f, complete, skip, sig)
    return out


# ------------------------------------------------------------------ 什麼時候算

def _now() -> datetime:
    return datetime.now(TW_TZ)


def quiet_time(now: datetime) -> bool:
    return is_trading_day(now) and QUIET[0] <= now.hour * 60 + now.minute < QUIET[1]


def _tech_version(day: str, etf: bool = False) -> str:
    import flip_live

    older = older_bars.version()         # 更早的日K 收齊了：週線、月線整份重算（跟平常一樣，盤中不算）
    return f"{RULES_VERSION}|{flip_live.book_key(day)}" + (f"|old{older}" if older else "") + (f"|etf{ETF_VERSION}" if etf else "")


def _bars_ready(day: str, before: str | None) -> bool:
    """那天的日K檔數到前一天的九成＝上市、上櫃都進來了。"""
    import flip_live

    with get_connection() as connection:
        counts = [connection.execute("SELECT COUNT(*) FROM bars_1d WHERE bar_time >= ? AND bar_time < ?", (d, d + "z")).fetchone()[0] if d else 0 for d in (day, before)]
    return counts[0] >= counts[1] * flip_live.COMPLETE_RATIO


class Watcher:
    """背景每分鐘看一次；記著上次看到的版本，停下來（連續兩次一樣）才算。"""

    def __init__(self) -> None:
        self.seen: dict[str, tuple[str, float]] = {}        # 日期 → (上次看到的版本, 第一次看到這個版本的時間)
        self.retry: dict[str, tuple[str, float]] = {}       # 哪一份 → (失敗的版本, 這之前不再試)

    def _failed(self, name: str, version: str) -> bool:
        hit = self.retry.get(name)
        return bool(hit) and hit[0] == version and time.monotonic() < hit[1]

    def look(self, now: datetime | None = None, *, pause: float = PAUSE_SECONDS) -> str:
        """回這次做了什麼：""、"wait"、"tech"、"chips"（可以同時有）。"""
        from daily_bars_store import recent_bar_dates

        now = now or _now()
        if quiet_time(now):
            return ""
        days = recent_bar_dates(SHOW_DAYS + chips.LOOK_DAYS + chips.WINDOW)
        if not days:
            return ""
        shown, stored, did, stale = days[:SHOW_DAYS], _versions(), [], {"": [], ETF: []}
        for k, day in enumerate(shown):
            version = _tech_version(day)
            due = [(head, v) for head, v in (("", version), (ETF, _tech_version(day, True)))
                   if stored.get(day, {}).get(head + "d") != v and not self._failed(f"tech:{head}{day}", v)]      # 一天的每一份是一起存的，看一份就好
            if not due:
                continue
            last, since = self.seen.get(day, ("", 0.0))
            if last != version:                                                       # 還在一批一批進來：下次再看
                self.seen[day] = (version, time.monotonic())
                did.append("wait")
            elif not k and not _bars_ready(day, days[1] if len(days) > 1 else None) and time.monotonic() - since < PARTIAL_WAIT_SECONDS:
                did.append("wait")
            else:
                for head, v in due:
                    stale[head].append((day, v))
        if "wait" not in did and any([self._tech(items, pause, head) for head, items in stale.items() if items]):      # 股票先算；其中一份壞了，另一份照樣算
            did.append("tech")
            stored = _versions()
        for day in shown:
            if stored.get(day, {}).get("d") and self._chips(day, days[days.index(day):], stored[day], now):
                did.append("chips")
        return ",".join(did)

    def _tech(self, stale: Sequence[tuple[str, str]], pause: float, head: str = "") -> bool:
        started, etf = time.monotonic(), head == ETF
        try:
            built = build_day([d for d, _v in stale], pause=pause, keep_going=lambda: not quiet_time(_now()), versions=dict(stale), etf=etf)
            for day, version in stale:
                if day in built:
                    _save(day, version, built[day])
            prune()
        except Exception as error:  # noqa: BLE001
            logger.exception("條件名單%s這次算不出來", "（ETF）" if etf else "")
            if not etf or not _state["lastError"]:            # 兩份都壞：留股票那個
                _state["lastError"] = ("ETF：" if etf else "") + f"{type(error).__name__}: {error}"[:300]
            for day, version in stale:
                self.retry[f"tech:{head}{day}"] = (version, time.monotonic() + RETRY_SECONDS)
            return False
        if not built:
            return False
        which = "lastEtf" if etf else "lastBuild"
        if etf == str(_state["lastError"] or "").startswith("ETF："):      # 只清掉自己上次的錯誤
            _state["lastError"] = None
        _state[which] = {"at": _now().isoformat(timespec="seconds"), "days": sorted(built), "seconds": round(time.monotonic() - started, 1),
                         "codes": max(len(x[head + "d"]["codes"]) for x in built.values())}
        logger.info("條件名單%s：算好 %s", "（ETF）" if etf else "", _state[which])
        return True

    def _chips(self, day: str, days: Sequence[str], stored: dict[str, str], now: datetime) -> bool:
        with get_connection() as connection:
            version = f"{stored['d']}|{chips.version(connection, days[:chips.LOOK_DAYS + chips.WINDOW])}"
        if stored.get("c") == version or self._failed("chips:" + day, version):
            return False
        try:
            tech = _read(day, "d") or {}
            with get_connection() as connection:
                codes = tech.get("codes") or []
                _save(day, version, {"c": {**chips.build(connection, day, codes, days), "codes": codes}})
        except Exception as error:  # noqa: BLE001
            logger.exception("條件名單：%s 的籌碼算不出來", day)
            _state["lastError"] = f"籌碼 {day}：{type(error).__name__}: {error}"[:300]
            self.retry["chips:" + day] = (version, time.monotonic() + RETRY_SECONDS)
            return False
        _state["lastChips"] = {"at": now.isoformat(timespec="seconds"), "day": day}
        _fixed(f"籌碼 {day}")
        return True


def _fixed(what: str) -> None:
    """上次的錯誤是這一件、這次好了：清掉，狀態端點不要一直掛著舊的。"""
    if str(_state["lastError"] or "").startswith(what):
        _state["lastError"] = None


# ------------------------------------------------------------------ 回應

def _empty(status: str, day: str | None, frame: str) -> dict[str, Any]:
    return {"status": status, "v": VERSION, "date": day, "tf": frame, "complete": False, "sig": None, "asOf": {}, "codes": [], "conds": {}, "none": {},
            "quad": _no_quad(), "runs": {}, "note": NOTE}


def _no_quad() -> dict[str, list]:
    return {"bits": list(rules.QUAD_BITS), "u": [], "d": []}


def _empty_ma(status: str, day: str | None, frame: str) -> dict[str, Any]:
    return {"status": status, "v": VERSION, "date": day, "tf": frame, "complete": False, "sig": None, "note": MA_NOTE, "fields": MA_FIELDS, "codes": [], "rows": []}


def _merge(day: str, frame: str, etf: bool = False) -> dict[str, Any]:
    tech = _read(day, (ETF if etf else "") + frame)
    if tech is None:
        return _empty("warming", day, frame)
    as_of = {"price": day, "inst": None, "margin": None, "lend": None, "holder": None, "hedge": None}
    out = {"status": "ok", "v": VERSION, "date": day, "tf": frame, "complete": tech["complete"], "unchecked": tech.get("unchecked", 0),
           "sig": tech.get("sig"), "asOf": as_of, "codes": tech["codes"], "conds": tech["conds"], "none": tech["none"], "quad": tech.get("quad") or _no_quad(),
           "runs": tech.get("runs") or {}, "note": NOTE}
    listed = {f"{k}_{s}" for k in KEYS for s in "ud"}
    out["none"].update({name: "這一天是規則更新前算的，還沒有這一條" for name in listed - set(out["conds"]) - set(out["none"])})
    if etf or frame != "d":
        why = "ETF 專區沒有籌碼這幾條" if etf else "籌碼只有日線有"
        out["none"].update({f"{k}_{s}": why for k in chips.KEYS for s in ("u", "d")})
        return out
    part = _read(day, "c")
    if part is None or part.get("codes") != tech["codes"]:      # 名單剛換過（上櫃晚到），籌碼那份的索引還是舊名單的：拿來用會指到別檔
        out["none"].update({f"{k}_{s}": "籌碼還在算，等一下再看" for k in chips.KEYS for s in ("u", "d")})
        return out
    as_of.update(part["asOf"])
    out["conds"].update(part["conds"])
    out["none"].update(part["none"])
    return out


def _which(day: str | None, frame: str, part: str) -> tuple[str, str | None, dict[str, str]]:
    """(狀態, 哪一天, 那天每一份的版本)。day 沒給＝最新算好的那天；還沒算的最近三天＝warming；其他日子＝none（跟 lamp4 一樣，不拿別天的充數）。"""
    from daily_bars_store import recent_bar_dates

    if frame not in FRAMES:
        raise ValueError(f"tf 只有 {FRAMES}")
    if not enabled():
        return "off", None, {}
    stored = {d: parts for d, parts in _versions().items() if part in parts}
    day = day or max(stored, default=None)
    if day in stored:
        return "ok", day, stored[day]
    return "warming" if day is None or day in recent_bar_dates(SHOW_DAYS) else "none", day, {}


def ma_blob(day: str | None = None, frame: str = "d", etf: bool = False) -> bytes:
    """GET /api/hub/pick-ma 的回應（JSON，gzip 壓好的）：算條件的時候就整包壓好存起來，這裡只拿出來，不解開、不重算。"""
    part = (ETF if etf else "") + MA + frame
    status, day, _parts = _which(day, frame, part)
    return (_blob(day, part) if status == "ok" else None) or gzip.compress(_pack(_empty_ma("warming" if status == "ok" else status, day, frame)))


def body(day: str | None = None, frame: str = "d", etf: bool = False) -> bytes:
    """GET /api/hub/pick-conds 的回應（JSON bytes；整包有幾萬個數字，直接回存好的字串，不要每個人問都重新轉一次）。"""
    import database

    part = (ETF if etf else "") + frame
    status, day, parts = _which(day, frame, part)
    if status != "ok":
        return _pack(_empty(status, day, frame))
    key = (str(database.DATABASE_PATH), day, part, parts[part], *(() if etf else (parts.get("c"), parts.get("d"))))
    with _lock:
        hit = _bodies.get(key)
        if hit is not None:
            _bodies.move_to_end(key)
            return hit
    out = _pack(_merge(day, frame, etf))
    with _lock:
        _bodies[key] = out
        while len(_bodies) > MAX_BODIES:
            _bodies.popitem(last=False)
    return out


def _pack(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def payload(day: str | None = None, frame: str = "d", etf: bool = False) -> dict[str, Any]:
    return json.loads(body(day, frame, etf))


def status() -> dict[str, Any]:
    """收集和計算的狀態：最近算好哪幾天、每一天有幾條算不出來和原因、避險和借券各收到哪幾天。"""
    import chips_daily
    import sbl_balance

    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT trade_date, part, built_at, LENGTH(payload) FROM pick_conds_daily ORDER BY trade_date DESC, part").fetchall()
    days: dict[str, dict[str, Any]] = {}
    for day, part, built_at, size in rows:
        days.setdefault(str(day), {})[str(part)] = {"builtAt": built_at, "kb": round(size / 1024, 1)}
    latest = payload() if enabled() else _empty("off", None, "d")
    return {"enabled": enabled(), "running": _started, "rulesVersion": RULES_VERSION, "older": older_bars.usable(), "days": days,
            "latest": {k: latest[k] for k in ("status", "date", "complete", "sig", "asOf")} | {
                "codes": len(latest["codes"]), "conds": len(latest["conds"]), "none": latest["none"]},
            **_state, "hedge": chips_daily.collector_status()["hedge"], "sbl": sbl_balance.collector_status()}


# ------------------------------------------------------------------ 背景

def _loop() -> None:
    time.sleep(START_DELAY_SECONDS)
    watcher = Watcher()
    while True:
        try:
            with _run_lock:
                did = watcher.look()
            _state["lastLook"] = {"at": _now().isoformat(timespec="seconds"), "did": did}
            _fixed("這一輪")
        except Exception as error:  # noqa: BLE001 - 資料庫剛好讀不到：下一輪再看
            _state["lastError"] = f"這一輪：{type(error).__name__}: {error}"[:300]
            logger.warning("條件名單：這一輪失敗", exc_info=True)
        time.sleep(LOOP_SECONDS)


def start_pick_conds() -> bool:
    global _started
    with _lock:
        if _started or not enabled():
            return False
        _started = True
    threading.Thread(target=_loop, name="hanstock-pick-conds", daemon=True).start()
    return True
