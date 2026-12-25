"""細產業指數（2026-12-03 使用者：細產業要有「指數點數＋細產業 K 線」）。

分類：tw-groups 的 public/ic-chain.json（櫃買中心產業價值鏈：產業 → 細產業 → 子分類，只收上市櫃；Worker 每月更新）。
算法（跟一般市值加權指數一樣）：
- 每天每檔的漲跌用還原價（分割減資＋除息，跟 K 線圖還原日線同一套），除權息那天不會變成大跌。
- 權重＝前一天收盤市值（原始收盤 × 現在的已發行股數）。
- 指數 = 前一天指數 ×（Σ 權重 × 今天收盤／前一天收盤 ÷ Σ 權重）；開、高、低同樣算法（成分股開高低對前一天收盤的加權）。
- 第一次算的那天＝1000 點；之後每次重算都接著已經存下來的點數（從存著的最早一天往後接），日K只留一年也不會把基期弄掉。
- 量＝成分股成交張數合計，成交值＝Σ 收盤 × 張數（億，估的）。
每天官方日K進來（日期或檔數變了）才在背景重算一次，存進 industry_index_daily。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from database import get_connection, initialize_database
from packed_rows import fetch_rows

logger = logging.getLogger("hanstock.industry_index")
TW_TZ = timezone(timedelta(hours=8))
CHAIN_URL = os.getenv("IC_CHAIN_URL", os.getenv("TW_GROUPS_BASE_URL", "https://tw-groups.judystock.workers.dev").rstrip("/") + "/ic-chain.json")
CHAIN_TTL_SECONDS = 12 * 3600
SIG_TTL_SECONDS = 60
HISTORY_DAYS = 400          # 往回讀幾天日K（日K只留一年）
BASE_LEVEL = 1000.0
RATIO_MIN, RATIO_MAX = 0.3, 3.0   # 一天漲跌超過這個範圍當資料錯誤不算（台股有漲跌幅限制，新上市前五天也很少這樣）

_lock = threading.Lock()
_state: dict[str, Any] = {"chain": None, "chainAt": 0.0, "sig": None, "sigAt": 0.0, "built": None, "building": False,
                          "builtAt": None, "error": None, "summary": None}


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
            """
        )


# ------------------------------------------------------------------ 分類

def _fetch_chain_body() -> str:
    request = urllib.request.Request(CHAIN_URL, headers={
        "Accept": "application/json",
        "User-Agent": "HanStock/1.0 (+https://tw-groups.judystock.workers.dev)",   # Worker 擋 Python 預設的 User-Agent
    })
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return response.read().decode("utf-8")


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


def compute(chain: dict[str, Any], *, today: date | None = None) -> dict[str, Any]:
    """從日K算全部細產業的指數，接著已存的點數寫回 industry_index_daily；回 {groups, days, rows}。"""
    from fundamentals_daily import shares_map
    from price_adjust import adjust_bars

    ensure_schema()
    groups = parse_groups(chain)
    keys = list(groups)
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
    acc = [[[0.0] * n_days for _ in range(8)] for _ in range(n_groups)]
    for code, raw in series.items():
        count = shares.get(code)
        if not count or len(raw) < 2:
            continue
        adj = adjust_bars(raw, events.get(code)) if events.get(code) else raw
        gids = member_of[code]
        for k in range(1, len(raw)):
            prev_raw, prev_adj = raw[k - 1][4], adj[k - 1][4]
            if prev_raw <= 0 or prev_adj <= 0:
                continue
            _, o, h, l, c, _v = adj[k]
            rc = c / prev_adj
            if not (RATIO_MIN <= rc <= RATIO_MAX):
                continue
            w = prev_raw * count
            wo, wh, wl, wc = w * o / prev_adj, w * h / prev_adj, w * l / prev_adj, w * rc
            lots, value = raw[k][5], raw[k][4] * raw[k][5] / 1e5   # 張；億（收盤 × 張數估的）
            i = di[raw[k][0]]
            for g in gids:
                a = acc[g]
                a[0][i] += w
                a[1][i] += wo
                a[2][i] += wh
                a[3][i] += wl
                a[4][i] += wc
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
    for g, key in enumerate(keys):
        a = acc[g]
        days = [i for i in range(n_days) if a[0][i] > 0]
        if not days:
            continue
        ratio = {i: (a[1][i] / a[0][i], a[2][i] / a[0][i], a[3][i] / a[0][i], a[4][i] / a[0][i]) for i in days}
        # level[i]＝第 i 天收盤點數；先假設第一天前一天＝1000，再整條平移到存著的錨點
        level: dict[int, float] = {}
        prev = BASE_LEVEL
        for i in days:
            prev = prev * ratio[i][3]
            level[i] = prev
        scale = 1.0
        for d, close in stored.get(key, []):
            i = di.get(d)
            if i is not None and i in level and level[i] > 0 and close > 0:
                scale = close / level[i]
                break
        prev = BASE_LEVEL * scale
        for i in days:
            ro, rh, rl, rc = ratio[i]
            close = prev * rc
            out_rows.append((key, dates[i], round(prev * ro, 4), round(prev * max(rh, ro, rc), 4), round(prev * min(rl, ro, rc), 4), round(close, 4),
                             round(a[5][i], 1), round(a[6][i], 3), int(a[7][i])))
            prev = close
    with get_connection() as connection:
        connection.executemany(
            """INSERT INTO industry_index_daily (group_key, trade_date, open, high, low, close, volume, value, members)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(group_key, trade_date) DO UPDATE SET open = excluded.open, high = excluded.high, low = excluded.low,
                 close = excluded.close, volume = excluded.volume, value = excluded.value, members = excluded.members""",
            out_rows,
        )
    return {"groups": n_groups, "days": n_days, "rows": len(out_rows), "from": dates[0] if dates else None, "to": dates[-1] if dates else None}


def _build(sig: tuple[str | None, int]) -> None:
    started = time.monotonic()
    try:
        chain = load_chain()
        if not chain:
            raise RuntimeError("沒有細產業分類")
        info = compute(chain)
        with _lock:
            _state.update({"built": sig, "builtAt": _now().isoformat(timespec="seconds"), "error": None, "summary": None,
                           "info": {**info, "seconds": round(time.monotonic() - started, 1)}})
        logger.info("細產業指數重算：%s", _state["info"])
    except Exception as exc:  # noqa: BLE001
        logger.exception("細產業指數重算失敗")
        with _lock:
            _state["error"] = str(exc)[:200]
    finally:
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
        if not sig[0] or sig == _state["built"] or _state["building"]:
            return
        _state["building"] = True
    if background:
        threading.Thread(target=_build, args=(sig,), name="industry-index", daemon=True).start()
    else:
        _build(sig)


def summary_payload(*, start: bool = True) -> dict[str, Any]:
    """每個細產業最近兩天的收盤點數（前端表格的指數、漲跌點；盤中用即時漲跌幅接在最後一天後面）。"""
    if start:
        ensure_fresh()
    with _lock:
        cached = _state["summary"]
        if cached is not None:
            return cached
    ensure_schema()
    with get_connection() as connection:
        row = connection.execute("SELECT MAX(trade_date) AS d FROM industry_index_daily").fetchone()
        last = row["d"] if row else None
        levels: dict[str, list[Any]] = {}
        if last:
            since = (date.fromisoformat(last) - timedelta(days=20)).isoformat()
            for r in connection.execute("SELECT group_key, trade_date, close, value FROM industry_index_daily WHERE trade_date >= ? ORDER BY group_key, trade_date", (since,)):
                cur = levels.get(r["group_key"])
                if cur is None:
                    levels[r["group_key"]] = [r["trade_date"], round(float(r["close"]), 2), None, round(float(r["value"]), 2)]
                else:
                    levels[r["group_key"]] = [r["trade_date"], round(float(r["close"]), 2), cur[1], round(float(r["value"]), 2)]
    with _lock:
        payload = {"status": "ok" if levels else "empty", "date": last, "building": _state["building"], "builtAt": _state["builtAt"],
                   "error": _state["error"], "fields": ["date", "close", "prevClose", "value"], "levels": levels}
        if levels and not _state["building"]:
            _state["summary"] = payload
    return payload


def bars_payload(key: str, limit: int = 260, *, start: bool = True) -> dict[str, Any]:
    """一個細產業指數的日K（舊到新，格式跟個股日K一樣）＋成分股股本（前端盤中用即時報價接今天那根）。"""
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
    chain = load_chain()
    group = parse_groups(chain).get(key) if chain else None
    members: list[list[Any]] = []
    if group:
        sh = shares_map(group["codes"])
        members = [[code, round(sh[code] / 1000)] for code in group["codes"] if sh.get(code)]
    with _lock:
        building = _state["building"]
    return {"status": "ok" if bars else ("building" if building else "empty"), "key": key, "name": group["name"] if group else None,
            "industry": group.get("industry") if group else None, "interval": "1d", "bar_count": len(bars), "bars": bars,
            "members": members, "building": building}


def status() -> dict[str, Any]:
    with _lock:
        return {k: _state.get(k) for k in ("built", "builtAt", "building", "error", "info")} | {"chainUrl": CHAIN_URL}
