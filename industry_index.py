"""細產業指數（2026-12-03 使用者：細產業要有「指數點數＋細產業 K 線」）。

分類：tw-groups 的 public/ic-chain.json（櫃買中心產業價值鏈：產業 → 細產業 → 子分類，只收上市櫃；Worker 每月更新）。
算法（跟一般市值加權指數一樣）：
- 每天每檔的漲跌用還原價（分割減資＋除息，跟 K 線圖還原日線同一套），除權息那天不會變成大跌。
- 權重＝前一天收盤市值（原始收盤 × 現在的已發行股數）。
- 指數 = 前一天指數 ×（Σ 權重 × 今天收盤／前一天收盤 ÷ Σ 權重）；開、高、低同樣算法（成分股開高低對前一天收盤的加權）。
- 第一次算的那天＝1000 點；之後每次重算都接著已經存下來的點數（從存著的最早一天往後接），日K只留一年也不會把基期弄掉。
- 量＝成分股成交張數合計，成交值＝Σ 收盤 × 張數（億，估的）。
每天官方日K進來（日期或檔數變了）才在背景重算一次，存進 industry_index_daily。

2026-12-27 使用者：每個族群都要有類股 K 線。同一輪計算多兩種：
- xq:<代號>：XQ 細產業指標（tw-groups 的 public/xq-ic.json）。等權：成分股開高低收對前一天收盤的比值直接平均，
  當天要有一半以上的成分股有資料才算；檔案裡有「某天收盤幾點」就對到那個點數。
- grp:<族群名稱 sha1 前 8 碼>：網站自己的族群（stock_groups.py），跟產業一樣市值加權、1000 點起算。
同一天稍晚使用者：泡泡圖要能只看「4 樓梯呈多方」的族群、也要看 5 日 → 每天多記一欄 stairs（四樓梯：13／21／34／55 根四組，
最後一次亮天燈的那組 +1、亮地燈的 −1，加起來 +4＝四組都是多方、−4＝四組都是空方；規則跟個股同一份，lamp4.stair_sums）。

2026-12-30 使用者：細產業指標的漲跌、成交值要跟他給的參考版面一樣 → 同一份 xq-ic.json 多算一種：
- cap:<代號>：市值加權（跟產業一樣用前一天收盤市值當權重、還原價），100 點起算。成分股用那一項的 own（網站自己整理的），沒有 own 就用 XQ 的 members。
  xq: 照舊是 XQ 的等權，兩種都留著，網頁可以切。只有 own、沒有 members 的項目＝XQ 那邊沒有這一組，只算 cap:。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.request
from array import array
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from database import get_connection, initialize_database
from packed_rows import fetch_rows

logger = logging.getLogger("hanstock.industry_index")
TW_TZ = timezone(timedelta(hours=8))
TW_GROUPS_BASE_URL = os.getenv("TW_GROUPS_BASE_URL", "https://tw-groups.judystock.workers.dev").rstrip("/")
CHAIN_URL = os.getenv("IC_CHAIN_URL", TW_GROUPS_BASE_URL + "/ic-chain.json")
XQ_URL = os.getenv("IC_XQ_URL", TW_GROUPS_BASE_URL + "/xq-ic.json")
CHAIN_TTL_SECONDS = 12 * 3600
XQ_CHECK_SECONDS = 3600     # 每小時看一次名單有沒有改；有改就重算（日K沒變也算），不必等隔天
XQ_RETRY_SECONDS = 600      # XQ 名單抓不到、資料庫也沒有上一份：隔 10 分鐘再試
KEY_PATTERN = r"^(ind|node|sub|xq|cap|grp):[0-9A-Z:]{2,30}$"   # 跟 Worker、persistent_app 的端點同一條
SIG_TTL_SECONDS = 60
HISTORY_DAYS = 400          # 往回讀幾天日K（日K只留一年）
BASE_LEVEL = 1000.0
CAP_BASE_LEVEL = 100.0      # cap: 那一組（市值加權的細產業指標）從 100 點起算
VALUE_DAYS, VALUE_MIN_DAYS = 20, 5   # 20 日均成交值；不到 5 天不給
# 那天、收盤、前一天收盤、成交值（億）、20 日均成交值、四樓梯（+4 都是多方、−4 都是空方）、4／5 個交易日前的收盤、最近 4／5 天成交值合計
LEVEL_FIELDS = ("date", "close", "prevClose", "value", "value20", "stairs", "close4", "close5", "value4", "value5")
DATES_KEPT = 60             # 回幾個交易日給前端選
SUMMARY_CACHE_DAYS = 8      # 摘要留最近問過的幾個日期
RATIO_MIN, RATIO_MAX = 0.3, 3.0   # 一天漲跌超過這個範圍當資料錯誤不算（台股有漲跌幅限制，新上市前五天也很少這樣）

_lock = threading.Lock()
_state: dict[str, Any] = {"chain": None, "chainAt": 0.0, "sig": None, "sigAt": 0.0, "built": None, "building": False,
                          "builtAt": None, "error": None, "summary": None, "xq": None, "xqAt": 0.0}


def _now() -> datetime:
    return datetime.now(TW_TZ)


def ensure_schema() -> None:
    initialize_database()
    with get_connection() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS industry_index_daily (
                group_key TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                value REAL NOT NULL,
                members INTEGER NOT NULL,
                PRIMARY KEY (group_key, trade_date)
            );
            CREATE INDEX IF NOT EXISTS idx_industry_index_date ON industry_index_daily (trade_date);
            CREATE TABLE IF NOT EXISTS industry_chain_cache (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                fetched_at TEXT NOT NULL,
                body TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS industry_xq_cache (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                fetched_at TEXT NOT NULL,
                body TEXT NOT NULL
            );
            """
        )
        if "stairs" not in {row["name"] for row in connection.execute("PRAGMA table_info(industry_index_daily)")}:
            try:
                connection.execute("ALTER TABLE industry_index_daily ADD COLUMN stairs INTEGER")      # 舊的列先空著，重算那天會補上
            except sqlite3.OperationalError as exc:            # 另一個請求剛好先加了
                if "duplicate column" not in str(exc):
                    raise


# ------------------------------------------------------------------ 分類

def _fetch_body(url: str) -> str:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "HanStock/1.0 (+https://tw-groups.judystock.workers.dev)",   # Worker 擋 Python 預設的 User-Agent
    })
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return response.read().decode("utf-8")


def _fetch_chain_body() -> str:
    return _fetch_body(CHAIN_URL)


def _fetch_xq_body() -> str:
    return _fetch_body(XQ_URL)


def parse_groups(chain: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{key: {name, codes}}；key 跟前端一樣：ind:<產業>、node:<細產業>、sub:<細產業>:<子分類>。"""
    out: dict[str, dict[str, Any]] = {}
    for ind in chain.get("industries") or []:
        union: list[str] = []
        for node in ind.get("nodes") or []:
            codes = [str(c).upper() for c in node.get("codes") or []]
            union.extend(codes)
            out[f"node:{node['id']}"] = {"name": node.get("name") or node["id"], "industry": ind.get("name"), "codes": codes}
            for sub in node.get("subs") or []:
                out[f"sub:{node['id']}:{sub['id']}"] = {"name": sub.get("name") or sub["id"], "industry": ind.get("name"),
                                                        "parent": node.get("name"), "codes": [str(c).upper() for c in sub.get("codes") or []]}
        out[f"ind:{ind['id']}"] = {"name": ind.get("name") or ind["id"], "industry": ind.get("name"), "codes": list(dict.fromkeys(union))}
    return out


def load_chain(*, fetcher: Callable[[], str] | None = None, force: bool = False) -> dict[str, Any] | None:
    """抓分類（12 小時一次）；抓不到用資料庫存的上一份。"""
    ensure_schema()
    with _lock:
        if not force and _state["chain"] is not None and time.monotonic() - _state["chainAt"] < CHAIN_TTL_SECONDS:
            return _state["chain"]
    body = None
    try:
        body = (fetcher or _fetch_chain_body)()
        chain = json.loads(body)
        if not chain.get("industries"):
            raise ValueError("分類是空的")
        with get_connection() as connection:
            connection.execute("INSERT INTO industry_chain_cache (id, fetched_at, body) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET fetched_at = excluded.fetched_at, body = excluded.body",
                               (_now().isoformat(timespec="seconds"), body))
    except Exception:  # noqa: BLE001
        logger.exception("細產業分類抓不到，用上一份")
        with get_connection() as connection:
            row = connection.execute("SELECT body FROM industry_chain_cache WHERE id = 1").fetchone()
        if not row:
            return None
        chain = json.loads(row["body"])
    with _lock:
        _state.update({"chain": chain, "chainAt": time.monotonic()})
    return chain


def xq_id(item: dict[str, Any]) -> str:
    """跟網頁的 xqIcId() 一樣：有 XQ 代號用代號；沒有就用名稱算 FNV-1a 32 位元，前面加 N。"""
    if item.get("code"):
        return str(item["code"]).upper()
    h = 2166136261
    for ch in str(item.get("name") or ""):
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return f"N{h:X}"


def parse_xq(xq: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for item in (xq or {}).get("indices") or []:
        codes = list(dict.fromkeys(str(m["code"]).upper() for m in item.get("members") or [] if m.get("code")))
        key = f"xq:{xq_id(item)}"
        if not item.get("name") or not codes or key in out or not re.match(KEY_PATTERN, key):
            continue
        ref = item.get("ref") or {}
        out[key] = {"name": str(item["name"]), "industry": None, "codes": codes, "equal": True,
                    "ref": (str(ref["date"]), float(ref["close"])) if ref.get("date") and ref.get("close") else None}
    return out


def parse_cap(xq: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """市值加權的細產業指標：成分股用 own（網站自己整理的名單），沒有就用 XQ 的 members。"""
    out: dict[str, dict[str, Any]] = {}
    for item in (xq or {}).get("indices") or []:
        codes = list(dict.fromkeys(str(m["code"]).upper() for m in item.get("own") or item.get("members") or [] if m.get("code")))
        if not item.get("name") or not codes:
            continue
        key = f"cap:{xq_id(item)}"
        if key not in out and re.match(KEY_PATTERN, key):
            out[key] = {"name": str(item["name"]), "industry": None, "codes": codes, "base": CAP_BASE_LEVEL}
    return out


def _list_sig(xq: dict[str, Any] | None) -> str:
    """名單的內容（代號、名稱、成分股、對點）；跟上次重算用的不一樣才要重算。"""
    return hashlib.sha1(json.dumps([sorted(parse_xq(xq).items()), sorted(parse_cap(xq).items())], ensure_ascii=False).encode("utf-8")).hexdigest()


def load_xq(*, fetcher: Callable[[], str] | None = None, force: bool = False) -> dict[str, Any] | None:
    """抓 XQ 細產業指標的名單（12 小時一次）；抓不到用資料庫存的上一份，兩邊都沒有就回 None（那就沒有 xq: 這些組）。"""
    ensure_schema()
    with _lock:
        ttl = CHAIN_TTL_SECONDS if _state["xq"] else XQ_RETRY_SECONDS
        if not force and _state["xqAt"] and time.monotonic() - _state["xqAt"] < ttl:
            return _state["xq"]
    try:
        body = (fetcher or _fetch_xq_body)()
        xq = json.loads(body)
        if not parse_xq(xq):
            raise ValueError("XQ 名單是空的")
        with get_connection() as connection:
            connection.execute("INSERT INTO industry_xq_cache (id, fetched_at, body) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET fetched_at = excluded.fetched_at, body = excluded.body",
                               (_now().isoformat(timespec="seconds"), body))
    except Exception as exc:  # noqa: BLE001
        logger.warning("XQ 細產業名單抓不到，用上一份：%s", exc)
        with get_connection() as connection:
            row = connection.execute("SELECT body FROM industry_xq_cache WHERE id = 1").fetchone()
        xq = json.loads(row["body"]) if row else None
    with _lock:
        if xq and (_state.get("info") or {}).get("xq") == 0:
            _state["built"] = None                      # 上次重算時還沒有名單：下次檢查就補算
        _state.update({"xq": xq, "xqAt": time.monotonic()})
    return xq


def site_groups() -> dict[str, dict[str, Any]]:
    """網站自己的族群（stock_groups.py）；代號＝族群名稱 sha1 前 8 碼大寫。"""
    from stock_groups import STOCK_GROUPS

    return {f"grp:{hashlib.sha1(name.encode('utf-8')).hexdigest()[:8].upper()}":
            {"name": name, "industry": None, "codes": list(dict.fromkeys(str(code).upper() for code, _ in stocks))}
            for name, stocks in STOCK_GROUPS.items()}


# ------------------------------------------------------------------ 計算

def _signature() -> tuple[str | None, int]:
    """最新一天官方日K的日期跟檔數（變了才重算）。"""
    with get_connection() as connection:
        row = connection.execute("SELECT substr(MAX(bar_time), 1, 10) AS d FROM bars_1d").fetchone()
        day = row["d"] if row else None
        if not day:
            return None, 0
        count = connection.execute("SELECT COUNT(*) AS n FROM bars_1d WHERE bar_time >= ? AND bar_time < ?", (day, f"{day}z")).fetchone()["n"]
    return str(day), int(count)


def _events(codes: list[str]) -> dict[str, list[tuple[str, float]]]:
    import dividend_adjust
    import price_adjust

    out: dict[str, list[tuple[str, float]]] = {}
    for source in (price_adjust.load_events(codes), dividend_adjust.load_events(codes)):
        for code, events in source.items():
            out.setdefault(code, []).extend(events)
    return {code: sorted(events) for code, events in out.items()}


def compute(chain: dict[str, Any], xq: dict[str, Any] | None = None, *, today: date | None = None) -> dict[str, Any]:
    """從日K算全部族群（產業、細產業、XQ 細產業、網站族群）的指數，接著已存的點數寫回 industry_index_daily；回 {groups, days, rows}。"""
    from fundamentals_daily import shares_map
    from lamp4 import stair_sums
    from price_adjust import adjust_bars

    ensure_schema()
    xq_groups = parse_xq(xq)
    groups = {**parse_groups(chain), **xq_groups, **parse_cap(xq), **site_groups()}
    keys = list(groups)
    equal = [bool(g.get("equal")) for g in groups.values()]
    need = [(len(g["codes"]) + 1) // 2 if g.get("equal") else 1 for g in groups.values()]   # 等權的要一半以上的成分股有資料
    gidx = {k: i for i, k in enumerate(keys)}
    member_of: dict[str, list[int]] = {}
    for k, g in groups.items():
        for code in g["codes"]:
            member_of.setdefault(code, []).append(gidx[k])
    codes = sorted(member_of)
    shares = shares_map(codes)
    events = _events(codes)
    since = ((today or _now().date()) - timedelta(days=HISTORY_DAYS)).isoformat()
    series: dict[str, list[tuple]] = {}
    with get_connection() as connection:
        for start in range(0, len(codes), 200):
            batch = codes[start:start + 200]
            for row in fetch_rows(
                connection,
                f"""SELECT stock_code, substr(bar_time, 1, 10) AS d, open, high, low, close, volume FROM bars_1d
                    WHERE stock_code IN ({','.join('?' for _ in batch)}) AND bar_time >= ? ORDER BY stock_code, bar_time""",
                (*batch, since),
                by="stock_code",
            ):
                series.setdefault(str(row["stock_code"]), []).append(
                    (str(row["d"]), float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), float(row["volume"] or 0)))
    dates = sorted({b[0] for bars in series.values() for b in bars})
    di = {d: i for i, d in enumerate(dates)}
    n_days, n_groups = len(dates), len(keys)
    # 每個細產業每天：Σ權重、Σ權重×開／高／低／收比、量、成交值、檔數
    acc = [[array("d", bytes(8 * n_days)) for _ in range(8)] for _ in range(n_groups)]
    for code, raw in series.items():
        count = shares.get(code) or 0
        gids = [(acc[g], equal[g]) for g in member_of[code] if count or equal[g]]   # 沒有股本的只能進等權的組
        if not gids or len(raw) < 2:
            continue
        adj = adjust_bars(raw, events.get(code)) if events.get(code) else raw
        for k in range(1, len(raw)):
            prev_raw, prev_adj = raw[k - 1][4], adj[k - 1][4]
            if prev_raw <= 0 or prev_adj <= 0:
                continue
            _, o, h, l, c, _v = adj[k]
            rc = c / prev_adj
            if not (RATIO_MIN <= rc <= RATIO_MAX):
                continue
            w = prev_raw * count
            cap = (w, w * o / prev_adj, w * h / prev_adj, w * l / prev_adj, w * rc)
            flat = (1.0, o / prev_adj, h / prev_adj, l / prev_adj, rc)
            lots, value = raw[k][5], raw[k][4] * raw[k][5] / 1e5   # 張；億（收盤 × 張數估的）
            i = di[raw[k][0]]
            for a, is_equal in gids:
                q, qo, qh, ql, qc = flat if is_equal else cap
                a[0][i] += q
                a[1][i] += qo
                a[2][i] += qh
                a[3][i] += ql
                a[4][i] += qc
                a[5][i] += lots
                a[6][i] += value
                a[7][i] += 1
    # 接著已存的點數：每組這段期間裡存著的點數（舊到新），下面挑「這次也算得出來的最早一天」當錨點（第一次算就從 1000 點起算）
    stored: dict[str, list[tuple[str, float]]] = {}
    if dates:
        with get_connection() as connection:
            for row in connection.execute(
                "SELECT group_key, trade_date, close FROM industry_index_daily WHERE trade_date >= ? ORDER BY group_key, trade_date", (dates[0],),
            ):
                stored.setdefault(str(row["group_key"]), []).append((str(row["trade_date"]), float(row["close"])))
    out_rows: list[tuple] = []
    rescale: list[tuple] = []
    for g, key in enumerate(keys):
        a = acc[g]
        days = [i for i in range(n_days) if a[0][i] > 0 and a[7][i] >= need[g]]
        if not days:
            continue
        ratio = {i: (a[1][i] / a[0][i], a[2][i] / a[0][i], a[3][i] / a[0][i], a[4][i] / a[0][i]) for i in days}
        # level[i]＝第 i 天收盤點數；先假設第一天前一天＝1000（cap: 是 100），再整條平移到存著的錨點
        level: dict[int, float] = {}
        base = groups[key].get("base", BASE_LEVEL)
        prev = base
        for i in days:
            prev = prev * ratio[i][3]
            level[i] = prev
        scale = 1.0
        for d, close in stored.get(key, []):
            i = di.get(d)
            if i is not None and i in level and level[i] > 0 and close > 0:
                scale = close / level[i]
                break
        ref = groups[key].get("ref")
        at = di.get(ref[0]) if ref else None
        if at in level and level[at] > 0 and ref[1] > 0:
            stored_scale, scale = scale, ref[1] / level[at]
            factor = scale / stored_scale
            if stored.get(key) and abs(factor - 1) > 1e-4:         # 對到的點數換了：這次算不到的更早那段一起平移，才不會斷開
                rescale.append((factor, factor, factor, factor, key, dates[days[0]]))
        prev = base * scale
        bars = []
        for i in days:
            ro, rh, rl, rc = ratio[i]
            bars.append({"open": prev * ro, "high": prev * max(rh, ro, rc), "low": prev * min(rl, ro, rc), "close": prev * rc})
            prev *= rc
        for i, b, stairs in zip(days, bars, stair_sums(bars)):
            out_rows.append((key, dates[i], round(b["open"], 4), round(b["high"], 4), round(b["low"], 4), round(b["close"], 4),
                             round(a[5][i], 1), round(a[6][i], 3), int(a[7][i]), stairs))
    with get_connection() as connection:
        connection.executemany(
            "UPDATE industry_index_daily SET open = open * ?, high = high * ?, low = low * ?, close = close * ? WHERE group_key = ? AND trade_date < ?", rescale)
        connection.executemany(
            """INSERT INTO industry_index_daily (group_key, trade_date, open, high, low, close, volume, value, members, stairs)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(group_key, trade_date) DO UPDATE SET open = excluded.open, high = excluded.high, low = excluded.low,
                 close = excluded.close, volume = excluded.volume, value = excluded.value, members = excluded.members, stairs = excluded.stairs""",
            out_rows,
        )
    return {"groups": n_groups, "xq": len(xq_groups), "days": n_days, "rows": len(out_rows), "from": dates[0] if dates else None, "to": dates[-1] if dates else None}


def _build(sig: tuple[str | None, int]) -> None:
    started = time.monotonic()
    try:
        chain = load_chain()
        if not chain:
            raise RuntimeError("沒有細產業分類")
        xq = load_xq()
        info = compute(chain, xq)
        with _lock:
            _state.update({"built": sig, "listSig": _list_sig(xq), "builtAt": _now().isoformat(timespec="seconds"), "error": None, "summary": None,
                           "info": {**info, "seconds": round(time.monotonic() - started, 1)}})
        logger.info("細產業指數重算：%s", _state["info"])
    except Exception as exc:  # noqa: BLE001
        logger.exception("細產業指數重算失敗")
        with _lock:
            _state["error"] = str(exc)[:200]
    finally:
        with _lock:
            _state["building"] = False


def _retry_xq(sig: tuple[str | None, int]) -> None:
    try:
        got = load_xq(force=True)
    except Exception:  # noqa: BLE001
        logger.exception("XQ 細產業名單重抓失敗")
        got = None
    if got and _list_sig(got) != _state.get("listSig"):
        _build(sig)
    else:
        with _lock:
            _state["building"] = False


def ensure_fresh(*, background: bool = True) -> None:
    """官方日K的最新日期或檔數變了就重算（背景執行緒；同一時間只算一份）。"""
    ensure_schema()
    with _lock:
        if _state["building"] or (_state["sigAt"] and time.monotonic() - _state["sigAt"] < SIG_TTL_SECONDS):
            return
        _state["sigAt"] = time.monotonic()
    sig = _signature()
    with _lock:
        if not sig[0] or _state["building"]:
            return
        wait = XQ_RETRY_SECONDS if (_state.get("info") or {}).get("xq") == 0 else XQ_CHECK_SECONDS
        retry_xq = sig == _state["built"] and time.monotonic() - _state["xqAt"] >= wait
        if sig == _state["built"] and not retry_xq:
            return
        _state["building"] = True
    if retry_xq:          # 名單：上次重算時沒有就隔 10 分鐘再抓；有就每小時看一次，內容改了才重算
        if background:
            threading.Thread(target=_retry_xq, args=(sig,), name="industry-index", daemon=True).start()
        else:
            _retry_xq(sig)
        return
    if background:
        threading.Thread(target=_build, args=(sig,), name="industry-index", daemon=True).start()
    else:
        _build(sig)


def _read_levels(day: str | None) -> tuple[str | None, dict[str, list[Any]], list[str]]:
    """（日期、{key: 一列（欄位見 LEVEL_FIELDS）}、最近 60 個交易日）；day＝None 是最近一天，沒有那一天就回空的。"""
    ensure_schema()
    with get_connection() as connection:
        dates = [r["d"] for r in connection.execute("SELECT DISTINCT trade_date AS d FROM industry_index_daily ORDER BY d DESC LIMIT ?", (DATES_KEPT,))]
        last = day or (dates[0] if dates else None)
        levels: dict[str, list[Any]] = {}
        if not last:
            return None, levels, dates
        window = [r["d"] for r in connection.execute("SELECT DISTINCT trade_date AS d FROM industry_index_daily WHERE trade_date <= ? ORDER BY d DESC LIMIT ?", (last, VALUE_DAYS))]
        if not window or window[0] != last:
            return last, levels, dates
        # 沒指定日期：那天剛好沒有資料的組給它自己最近一天（20 天內）；指定日期就只給那一天的
        oldest = last if day else (date.fromisoformat(last) - timedelta(days=20)).isoformat()
        values: dict[str, list[float]] = {}
        closes: dict[str, list[float]] = {}
        for key, d, close, value, stairs in map(tuple, fetch_rows(
            connection,
            "SELECT group_key, trade_date, close, value, stairs FROM industry_index_daily WHERE trade_date >= ? AND trade_date <= ? ORDER BY group_key, trade_date",
            (window[-1], last), by="group_key",
        )):
            cur = levels.get(key)
            levels[key] = [d, round(float(close), 2), cur[1] if cur else None, round(float(value), 2), None, stairs]
            values.setdefault(key, []).append(float(value))
            closes.setdefault(key, []).append(round(float(close), 2))
    levels = {key: cur for key, cur in levels.items() if cur[0] >= oldest}
    for key, cur in levels.items():
        if len(values[key]) >= VALUE_MIN_DAYS:
            cur[4] = round(sum(values[key]) / len(values[key]), 2)
        for back in (4, 5):                              # 5 日：盤中那根接在後面時，要用的是「再往前 4 天」的收盤和最近 4 天的成交值
            cur.append(closes[key][-1 - back] if len(closes[key]) > back else None)
        for back in (4, 5):
            cur.append(round(sum(values[key][-back:]), 2) if len(values[key]) >= back else None)
    return last, levels, dates


def summary_payload(day: str | None = None, *, start: bool = True) -> dict[str, Any]:
    """每個族群最近一天（或 day 那天）與前一天的收盤點數、成交值、20 日均成交值（前端表格的指數、漲跌點；盤中用即時漲跌幅接在最後一天後面）。"""
    if start:
        ensure_fresh()
    with _lock:
        if _state["summary"] is None:                   # 重算完會設回 None，等於清掉
            _state["summary"] = OrderedDict()
        cache: OrderedDict[str, tuple] = _state["summary"]
        found = cache.get(day or "")
        if found:
            cache.move_to_end(day or "")
        was_building = _state["building"]
    last, levels, dates = found or _read_levels(day)
    with _lock:
        if levels and not found and not was_building and _state["summary"] is cache and not _state["building"]:
            cache[day or ""] = (last, levels, dates)
            while len(cache) > SUMMARY_CACHE_DAYS:
                cache.popitem(last=False)
        live = {k: _state[k] for k in ("building", "builtAt", "error")}
    return {"status": "ok" if levels else "empty", "date": last, **live, "fields": list(LEVEL_FIELDS), "levels": levels,
            "extra": [{"key": key, "name": g["name"], "codes": g["codes"]} for key, g in site_groups().items()], "dates": dates}


def bars_payload(key: str, limit: int = 260, *, start: bool = True) -> dict[str, Any]:
    """一個族群指數的日K（舊到新，格式跟個股日K一樣，籌碼欄位見 group_chips）＋成分股股本（前端盤中用即時報價接今天那根；等權的 xq: 每檔都給 1）。"""
    from fundamentals_daily import shares_map

    if start:
        ensure_fresh()
    ensure_schema()
    limit = max(1, min(int(limit), 2000))
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT trade_date, open, high, low, close, volume, value, members FROM industry_index_daily WHERE group_key = ? ORDER BY trade_date DESC LIMIT ?",
            (key, limit),
        ).fetchall()
    bars = [{"ts": f"{r['trade_date']}T00:00:00+08:00", "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
             "close": float(r["close"]), "volume": int(round(float(r["volume"]))), "value": float(r["value"]), "members": int(r["members"])} for r in reversed(rows)]
    if key.startswith("grp:"):
        group = site_groups().get(key)
    elif key.startswith(("xq:", "cap:")):
        xq = load_xq()
        group = (parse_xq(xq) if key.startswith("xq:") else parse_cap(xq)).get(key)
    else:
        chain = load_chain()
        group = parse_groups(chain).get(key) if chain else None
    if group:
        from group_chips import attach

        attach(bars, group["codes"])          # 主力、外資、投信、融資…：成分股加總（網頁的副圖用，2027-01-01 使用者）
    members: list[list[Any]] = []
    is_equal = key.startswith("xq:")
    if group and is_equal:
        members = [[code, 1] for code in group["codes"]]
    elif group:
        sh = shares_map(group["codes"])
        members = [[code, round(sh[code] / 1000)] for code in group["codes"] if sh.get(code)]
    with _lock:
        building = _state["building"]
    return {"status": "ok" if bars else ("building" if building else "empty"), "key": key, "name": group["name"] if group else None,
            "industry": group.get("industry") if group else None, "interval": "1d", "bar_count": len(bars), "bars": bars,
            "members": members, "building": building, **({"equal": True} if is_equal else {})}


def status() -> dict[str, Any]:
    with _lock:
        return {k: _state.get(k) for k in ("built", "builtAt", "building", "error", "info")} | {"chainUrl": CHAIN_URL}
