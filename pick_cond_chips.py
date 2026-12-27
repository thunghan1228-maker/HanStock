"""選股頁條件分頁：籌碼那幾條（外資、投信、自營商、三大法人、融資、資券對鎖、借券、千張大戶、權證）（2026-12-27）。

只讀已經存在資料庫的：三大法人和自營商避險（chips_daily.py）、融資融券（margin_balance.py）、借券賣出餘額（sbl_balance.py）、
集保股權分散（fundamentals_daily.py）、股本、日K收盤。不問證交所、永豐、FinMind。
  - 每一種資料各自算到「上市、上櫃都到齊」的最近一天（asOf）；5 個交易日內沒有一天到齊、或連續天數中間缺一天＝算不出來，放進 none 寫原因，不當成 0。
  - 那天有資料、但表上沒有這一檔＝那天沒有買賣（0）；融資、借券表上沒有的＝不能融資（借券），不列。
  - 前百大：在這份名單的一般股票裡排，買超（正的）才列、賣超那邊反過來；一樣大的成交值大的在前。沒有先用量過濾。
  - 金額＝每一天的張數 × 那天的收盤（沒還原），5 日是一天一天加起來。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Sequence

from packed_rows import fetch_rows

TOP = 100
LOOK_DAYS = 5              # 往回找幾個交易日有沒有到齊的
WINDOW = 6                 # 最多要看幾天（使用率比 5 天前＝6 天）
HOLDER_STEP = 0.3          # 千張大戶一週多幾個百分點才算
HOLDER_GAP_DAYS = 16       # 兩次結算隔超過這麼多天＝中間少了一週（春節會隔兩週）
LOCK_PART, LOCK_MIN = 0.05, 20
MARKETS = {"TSE": "上市", "OTC": "上櫃"}
FLOWS = (("fi", "外資"), ("ti", "投信"), ("de", "自營商"), ("in", "三大法人"))
FLOW_KEYS = ("3", "5", "s1", "s5", "a1", "a5")
KEYS = tuple(f"{p}_{k}" for p, _n in FLOWS for k in FLOW_KEYS) + ("in_all", "in_ft") + tuple(f"mg_{k}" for k in (*FLOW_KEYS, "u1", "du5")) + (
    "ml_lock1", "ml_lock2", "sb_dn1", "sb_dn3", "bh_w1", "bh_w2") + tuple(f"wr_{k}" for k in FLOW_KEYS)

DayMap = dict[str, dict[str, tuple]]        # 日期 → {代號: 那幾欄}


def _md(day: str) -> str:
    return f"{int(day[5:7])}/{int(day[8:10])}"


class Feed:
    """一種資料最近幾天的內容。days＝從 asOf 往回的交易日（新到舊）；why(k)＝前 k 天有沒有缺，缺的話是什麼原因。"""

    def __init__(self, name: str, days: Sequence[str], rows: DayMap, markets: dict[str, set[str]]) -> None:
        start = next((i for i, d in enumerate(days[:LOOK_DAYS]) if len(markets.get(d, ())) == len(MARKETS)), None)
        self.name, self.rows, self.markets = name, rows, markets
        self.as_of = days[start] if start is not None else None
        self.days = list(days[start:]) if start is not None else []
        self._looked = list(days[:LOOK_DAYS])

    def why(self, count: int) -> str | None:
        if self.as_of is None:
            got = set().union(*(self.markets.get(d, set()) for d in self._looked)) if self._looked else set()
            lack = [label for m, label in MARKETS.items() if m not in got]
            return f"最近 {LOOK_DAYS} 個交易日沒有{'、'.join(lack)}的{self.name}資料" if lack else f"最近 {LOOK_DAYS} 個交易日上市、上櫃的{self.name}沒有一天到齊"
        for d in self.days[:count]:
            lack = [label for m, label in MARKETS.items() if m not in self.markets.get(d, ())]
            if lack:
                return f"缺 {_md(d)} {'、'.join(lack)}的{self.name}資料，算不出來"
        return None if len(self.days) >= count else f"{self.name}只有 {len(self.days)} 天，要 {count} 天"

    def at(self, k: int) -> dict[str, tuple]:
        return self.rows.get(self.days[k], {})


def _load(connection: Any, table: str, columns: str, days: Sequence[str], wanted: set[str]) -> tuple[DayMap, dict[str, set[str]]]:
    rows: DayMap = {d: {} for d in days}
    markets: dict[str, set[str]] = {d: set() for d in days}
    if not days or not connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
        return rows, markets
    sql = f"SELECT trade_date, stock_code, market, {columns} FROM {table} WHERE trade_date IN ({','.join('?' for _ in days)})"
    for row in fetch_rows(connection, sql, tuple(days), by="trade_date"):
        day, code = str(row[0]), str(row[1]).strip().upper()
        markets[day].add(str(row[2]))
        if code in wanted:
            rows[day][code] = tuple(row)[3:]
    return rows, markets


class _Out:
    def __init__(self, codes: Sequence[str], turnover: dict[str, float]) -> None:
        self.codes, self.turnover = codes, turnover
        self.conds: dict[str, list[int]] = {}
        self.none: dict[str, str] = {}

    def skip(self, keys: Iterable[str], why: str) -> None:
        for key in keys:
            self.none[f"{key}_u"] = self.none[f"{key}_d"] = why

    def flags(self, key: str, test: Callable[[str], int]) -> None:
        """test(代號)＝1 多方、−1 空方、2 兩邊都放、0 沒有。"""
        got = [test(code) for code in self.codes]
        self.conds[f"{key}_u"] = [i for i, s in enumerate(got) if s in (1, 2)]
        self.conds[f"{key}_d"] = [i for i, s in enumerate(got) if s in (-1, 2)]

    def rank(self, key: str, value: Callable[[str], float | None]) -> None:
        got = [(i, code, v) for i, code in enumerate(self.codes) if (v := value(code))]
        for suffix, sign in (("u", 1), ("d", -1)):
            best = sorted((x for x in got if x[2] * sign > 0), key=lambda x: (-x[2] * sign, -self.turnover.get(x[1], 0), x[1]))
            self.conds[f"{key}_{suffix}"] = sorted(x[0] for x in best[:TOP])


def _same_side(values: Sequence[float | None]) -> int:
    """每一天都是正的＝1、都是負的＝−1、其他（含缺資料、0）＝0。"""
    if any(v is None for v in values):
        return 0
    return 1 if min(values) > 0 else -1 if max(values) < 0 else 0


def _flow(out: _Out, prefix: str, feed: Feed, net: Callable[[int, str], float | None], closes: dict[str, dict[str, tuple]], shares: dict[str, int]) -> None:
    """一種買賣超（或增減）的六條：連 3、5 天，1、5 日占股本、金額前百大。net(第幾天, 代號)＝那天的股數。"""
    def amount(k: int, code: str) -> float:
        price = closes.get(feed.days[k], {}).get(code)
        return (net(k, code) or 0) * price[0] if price else 0.0

    few_shares = "股本資料不夠，算不出占股本多少" if sum(1 for c in out.codes if shares.get(c)) * 2 < len(out.codes) else None
    for key, days in (("3", 3), ("5", 5), ("s1", 1), ("s5", 5), ("a1", 1), ("a5", 5)):
        name, why = f"{prefix}_{key}", feed.why(days) or (few_shares if key[0] == "s" else None)
        if why:
            out.skip([name], why)
        elif key[0] == "s":
            out.rank(name, lambda c, n=days: sum(net(k, c) or 0 for k in range(n)) / shares[c] if shares.get(c) else None)
        elif key[0] == "a":
            out.rank(name, lambda c, n=days: sum(amount(k, c) for k in range(n)))
        else:
            out.flags(name, lambda c, n=days: _same_side([net(k, c) for k in range(n)]))


def _institutional(out: _Out, feed: Feed, closes: dict, shares: dict[str, int]) -> None:
    for position, (prefix, _label) in enumerate(FLOWS):
        _flow(out, prefix, feed, lambda k, c, p=position: feed.at(k).get(c, (0, 0, 0, 0))[p], closes, shares)
    why = feed.why(1)
    if why:
        out.skip(("in_all", "in_ft"), why)
        return
    today = feed.at(0)
    out.flags("in_all", lambda c: _same_side(today.get(c, (0, 0, 0))[:3]))
    out.flags("in_ft", lambda c: _same_side(today.get(c, (0, 0))[:2]))


def _margin(out: _Out, feed: Feed, closes: dict, shares: dict[str, int]) -> None:
    """融資（張）：(餘額, 前日餘額, 限額, 融券餘額)。"""
    def change(k: int, code: str) -> int | None:
        row = feed.at(k).get(code)
        if row is None:
            return None
        before = row[1] or (feed.at(k + 1).get(code, (0,))[0] if k + 1 < len(feed.days) else 0)      # 前日餘額欄是空的：跟前一天的比
        return row[0] - before

    def lots(k: int, code: str) -> int | None:
        x = change(k, code)
        return None if x is None else x * 1000

    def usage(k: int, code: str) -> float | None:
        row = feed.at(k).get(code)
        return row[0] / row[2] if row and row[2] > 0 else None

    def locked(k: int, code: str) -> bool:
        now, before = feed.at(k).get(code), feed.at(k + 1).get(code)
        if now is None or before is None or not (change(k, code) or 0) > 0:
            return False
        more = now[3] - before[3]
        return more >= LOCK_MIN and more >= before[3] * LOCK_PART

    def growth(code: str) -> float | None:
        now, before = usage(0, code), usage(5, code)
        return None if now is None or before is None else round(now - before, 9)

    _flow(out, "mg", feed, lots, closes, shares)
    why = feed.why(1)
    if why:
        out.none["mg_u1_u"] = why
    else:
        out.rank("mg_u1", lambda c: usage(0, c))
        del out.conds["mg_u1_d"]
    out.none["mg_u1_d"] = "使用率只排最高的，空方這邊沒有這一條"
    if feed.why(6):
        out.skip(["mg_du5"], feed.why(6) or "")
    else:
        out.rank("mg_du5", growth)
    for key, days in (("ml_lock1", 1), ("ml_lock2", 2)):
        why = feed.why(days + 1)
        if why:
            out.skip([key], why)
        else:
            out.flags(key, lambda c, n=days: 2 if all(locked(k, c) for k in range(n)) else 0)


def _lending(out: _Out, feed: Feed, closes: dict) -> None:
    """借券賣出餘額（股）：(前日餘額, 當日餘額)。減少＝多方。"""
    def drop(k: int, code: str) -> int | None:
        row = feed.at(k).get(code)
        return None if row is None else row[0] - row[1]

    def amount(code: str) -> float:
        price = closes.get(feed.days[0], {}).get(code)
        return (drop(0, code) or 0) * price[0] if price else 0.0

    if feed.why(1):
        out.skip(["sb_dn1"], feed.why(1) or "")
    else:
        out.rank("sb_dn1", amount)
    if feed.why(3):
        out.skip(["sb_dn3"], feed.why(3) or "")
    else:
        out.flags("sb_dn3", lambda c: _same_side([drop(k, c) for k in range(3)]))


def _holders(out: _Out, connection: Any, day: str) -> str | None:
    """千張大戶（集保第 15 級）持股比例，跟前一週、前兩週比。回最近一次結算日。"""
    from fundamentals_daily import THOUSAND_LOT_LEVEL, _schema

    _schema(connection)
    dates: list[str] = []
    upper = day + "z"
    while len(dates) < 3:
        row = connection.execute("SELECT MAX(data_date) FROM tdcc_weekly WHERE data_date < ?", (upper,)).fetchone()
        if not row or not row[0]:
            break
        dates.append(upper := str(row[0]))
    pct = [{str(r[0]).strip().upper(): float(r[1]) for r in fetch_rows(
        connection, "SELECT stock_code, pct FROM tdcc_weekly WHERE data_date = ? AND level = ?", (d, THOUSAND_LOT_LEVEL))} for d in dates]

    def step(k: int, code: str) -> float | None:
        a, b = pct[k].get(code), pct[k + 1].get(code)
        return None if a is None or b is None else round(a - b, 4)

    for key, weeks in (("bh_w1", 2), ("bh_w2", 3)):
        if len(dates) < weeks:
            out.skip([key], f"集保資料只有 {len(dates)} 週，要 {weeks} 週" if dates else "還沒有集保股權分散資料")
        elif any(_apart(a, b) > HOLDER_GAP_DAYS for a, b in zip(dates[:weeks], dates[1:weeks])) or _apart(day, dates[0]) > HOLDER_GAP_DAYS:
            out.skip([key], "集保資料中間少了一週，算不出每週增減")
        elif key == "bh_w1":
            out.flags(key, lambda c: 0 if (x := step(0, c)) is None or abs(x) < HOLDER_STEP else 1 if x > 0 else -1)
        else:
            out.flags(key, lambda c: _same_side([step(0, c), step(1, c)]))
    return dates[0] if dates else None


def _apart(later: str, earlier: str) -> int:
    from datetime import date

    return (date.fromisoformat(later) - date.fromisoformat(earlier)).days


def build(connection: Any, day: str, codes: Sequence[str], days: Sequence[str]) -> dict[str, Any]:
    """day 那天（收盤後看到的）籌碼條件。codes＝名單的代號（索引照它），days＝day 往回的交易日（新到舊，含 day，至少 LOOK_DAYS＋WINDOW 天才夠看）。
    回 {asOf, conds, none}。"""
    from fundamentals_daily import _schema as fundamentals_schema

    wanted, days = set(codes), list(days[:LOOK_DAYS + WINDOW])
    closes: dict[str, dict[str, tuple]] = {d: {} for d in days}
    for row in fetch_rows(connection, "SELECT stock_code, substr(bar_time, 1, 10) AS d, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ?",
                          (days[-1], day + "z"), by="stock_code"):
        if row[1] in closes and row[0] in wanted:
            closes[row[1]][row[0]] = (float(row[2]), int(row[3] or 0))
    fundamentals_schema(connection)
    shares = {str(r[0]).strip().upper(): int(r[1]) for r in fetch_rows(connection, "SELECT stock_code, shares FROM stock_shares") if r[1]}
    out = _Out(codes, {c: p * v for c, (p, v) in closes.get(day, {}).items()})

    def feed(name: str, table: str, columns: str) -> Feed:
        return Feed(name, days, *_load(connection, table, columns, days, wanted))

    inst = feed("三大法人", "institutional_daily", "foreign_net, trust_net, dealer_net, total_net")
    _institutional(out, inst, closes, shares)
    margin = feed("融資融券", "margin_daily", "margin_balance, margin_prev, margin_limit, short_balance")
    _margin(out, margin, closes, shares)
    lend = feed("借券賣出餘額", "sbl_daily", "prev_balance, balance")
    _lending(out, lend, closes)
    hedge = feed("自營商避險買賣超", "dealer_hedge_daily", "hedge_net")
    _flow(out, "wr", hedge, lambda k, c: hedge.at(k).get(c, (0,))[0], closes, shares)
    holder = _holders(out, connection, day)
    return {"asOf": {"inst": inst.as_of, "margin": margin.as_of, "lend": lend.as_of, "holder": holder, "hedge": hedge.as_of},
            "conds": out.conds, "none": out.none}


def version(connection: Any, days: Sequence[str]) -> str:
    """這幾天的籌碼資料有沒有變：每一張表的（天數, 檔數, 最後更新）。便宜，背景每一輪都可以看。"""
    parts = []
    marks = ",".join("?" for _ in days)
    have = {str(r[0]) for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    for table in ("institutional_daily", "margin_daily", "sbl_daily", "dealer_hedge_daily"):
        row = connection.execute(f"SELECT COUNT(*), MAX(updated_at), COUNT(DISTINCT trade_date || market) FROM {table} WHERE trade_date IN ({marks})",
                                 tuple(days)).fetchone() if table in have else (0, None, 0)
        parts.append(f"{row[0]}:{row[2]}:{row[1] or ''}")
    last = connection.execute("SELECT MAX(data_date) FROM tdcc_weekly WHERE data_date < ?", (days[0] + "z",)).fetchone()[0] if "tdcc_weekly" in have else None
    parts.append(f"{last}:{connection.execute('SELECT COUNT(*) FROM tdcc_weekly WHERE data_date = ?', (last,)).fetchone()[0] if last else 0}")
    parts.append(str(connection.execute("SELECT COUNT(*) FROM stock_shares").fetchone()[0] if "stock_shares" in have else 0))      # 還沒有表＝0，建了空表版本不變
    return "|".join(parts)
