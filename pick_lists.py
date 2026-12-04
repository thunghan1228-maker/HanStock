"""每日名單（做多／做空）。2026-12-04 新增。

使用者要的：每個交易日收盤後，做多、做空各給最多 5 檔。
做多的目標是 3～5 天內漲 10%、停損 10%；做空是現股當沖、停損 5%。

規則是先拿三年日K 考過才定的（設計說明：docs/superpowers/specs/2026-12-04-daily-pick-lists-design.md）：
  做多＝大盤在月線上 ＋ 最強 5 個族群 ＋ 近 20 日漲 15% 以上 ＋ 連 2 天量縮 ＋ 站上樞紐線、DIF 在零軸上
  做空＝大盤在月線下 ＋ 今天剛跌破轉換線和樞紐線 ＋ DIF 剛翻負（5 天內）＋ 券資比不超過 30%
三年考試（扣成本）：做多 730 筆、勝率 54.7%、每筆 +1.21%；做空 546 筆、勝率 58.1%、每筆 +0.50%。

這個檔只放算法（純 Python，不加 numpy／pandas）和一張實盤紀錄表；
什麼時候算由 stock_models.run_once() 決定（收盤後跟選股模型一起算，用同一份日K，不另外讀資料）。
"""

from __future__ import annotations

import json
from bisect import bisect_left
from datetime import date, datetime, time, timedelta
from typing import Any

from database import get_connection
from stock_models import COST_PCT, DAYTRADE_COST_PCT, LIMIT_UP_GAP_PCT, TW_TZ, StockSeries

# ── 做多 ──
LONG_TARGET_PCT = 10.0     # 停利
LONG_STOP_PCT = 10.0       # 停損
LONG_HOLD_DAYS = 5         # 最多抱幾個交易日（含買進那天）
LONG_MIN_GAIN20 = 15.0     # 近 20 日漲幅門檻（%）
QUIET_RATIO = 0.7          # 量縮：當天量 ≤ 自己 20 日均量 × 0.7
QUIET_DAYS = 2             # 要連續幾天量縮（考試：只縮 1 天的每筆 +0.28%，第 2 天起 +1.35%）
# ── 做空（現股當沖）──
SHORT_STOP_PCT = 5.0       # 停損
SHORT_MAX_RATIO = 30.0     # 券資比超過這個不選（容易被軋）
DIF_FRESH_DAYS = 5         # DIF 翻負幾天內才算「剛翻負」
# ── 共同 ──
MIN_PRICE = 10.0           # 收盤價
MIN_VALUE = 50_000_000     # 20 日均成交值（元）
MIN_BARS = 60              # 至少要有幾根日K
MAX_PICKS = 5              # 每天每張名單最多幾檔
GROUP_TOP = 5              # 最強幾個族群
TENKAN_DAYS = 9            # 轉換線
KIJUN_DAYS = 26            # 樞紐線
MA_DAYS = 20               # 月線
# ── 實盤紀錄 ──
FREEZE_AT = time(8, 30)    # 名單隔天（下一個平日）這個時間定案，之後不能改
GIVE_UP_DAYS = 5           # 選到之後這麼多個交易日都沒有日K（停牌）就當沒買到


def _midline(high: list[float], low: list[float], n: int) -> list[float | None]:
    """(n 根最高價 ＋ n 根最低價) ÷ 2；不滿 n 根是 None。跟網站 K 線圖的轉換線／樞紐線同一個算法。"""
    out: list[float | None] = [None] * len(high)
    for i in range(n - 1, len(high)):
        out[i] = (max(high[i - n + 1:i + 1]) + min(low[i - n + 1:i + 1])) / 2
    return out


def _ema(values: list[float], n: int) -> list[float]:
    out, alpha, prev = [], 2 / (n + 1), None
    for v in values:
        prev = v if prev is None else alpha * v + (1 - alpha) * prev
        out.append(prev)
    return out


def features(s: StockSeries) -> dict[str, list]:
    """這檔每天的轉換線、樞紐線、DIF（EMA12 − EMA26，第一根收盤當起點）、量比（當天量 ÷ 20 日均量）。
    算一次就記在 s._pl，同一輪計算裡做多、做空、觀察名單都會用到。"""
    got = getattr(s, "_pl", None)
    if got is not None:
        return got
    e12, e26 = _ema(s.close, 12), _ema(s.close, 26)
    got = {
        "tenkan": _midline(s.high, s.low, TENKAN_DAYS),
        "kijun": _midline(s.high, s.low, KIJUN_DAYS),
        "dif": [a - b for a, b in zip(e12, e26)],
        "vol_ratio": [v / m if m else None for v, m in zip(s.vol, s.v20)],
    }
    s._pl = got
    return got


def _index_series(index_rows: list[tuple[str, float]]) -> list[tuple[str, float, float | None]]:
    """[(日期, 收盤, 月線或 None)]，舊到新；同一天重複的留後面那筆，收盤不是正數的丟掉。"""
    clean = {str(d): float(v) for d, v in index_rows if v is not None and float(v) > 0}
    out, window = [], []
    for d in sorted(clean):
        window.append(clean[d])
        if len(window) > MA_DAYS:
            window.pop(0)
        out.append((d, clean[d], sum(window) / MA_DAYS if len(window) == MA_DAYS else None))
    return out


def market_map(index_rows: list[tuple[str, float]]) -> dict[str, bool]:
    """{日期: 加權指數那天收盤在月線之上}。只有算得出月線的日期才有；剛好等於月線不算站上。"""
    return {d: close > ma for d, close, ma in _index_series(index_rows) if ma is not None}


def market_light(index_rows: list[tuple[str, float]], until: str) -> dict[str, Any]:
    """名單那天（until）的大盤燈號。那天的指數還沒進來就回 pending——不能拿前一天的燈號出名單。"""
    rows = _index_series(index_rows)
    if not rows:
        return {"status": "pending", "date": None}
    at = next((k for k, row in enumerate(rows) if row[0] == until), None)
    if at is None or rows[at][2] is None:
        return {"status": "pending", "date": rows[-1][0]}
    _d, close, ma = rows[at]
    above = close > ma
    streak = 0
    for d, c, m in reversed(rows[:at + 1]):
        if m is None or (c > m) != above:
            break
        streak += 1
    return {"status": "ok", "date": until, "close": round(close, 2), "ma20": round(ma, 2), "above": above,
            "gapPct": round((close / ma - 1) * 100, 2), "streak": streak}


def _basic_ok(s: StockSeries, i: int) -> bool:
    """做多、做空共同的門檻：夠多根日K、股價、成交值，而且今天有交易（停牌那天的 K 棒不能拿來發訊號）。"""
    value = s.value20[i]
    return i >= MIN_BARS - 1 and s.close[i] >= MIN_PRICE and value is not None and value >= MIN_VALUE and s.vol[i] > 0


def long_signal(s: StockSeries, i: int, market: dict[str, bool] | None, *, need_market: bool = True) -> dict[str, Any] | None:
    """第 i 天收盤後這檔符不符合做多名單；符合就回「為什麼」（_sort 是排序用的量比，越小越前面）。
    market＝market_map() 的結果；None＝不判斷大盤（單元測試）。need_market=False＝大盤在月線下時的觀察名單用。"""
    d = s.dates[i]
    if need_market and market is not None and market.get(d) is not True:
        return None
    rank = s.hot_rank.get(d)
    if rank is None or rank >= GROUP_TOP or not _basic_ok(s, i):
        return None
    base = s.close[i - 20]
    if base <= 0:
        return None
    gain = (s.close[i] / base - 1) * 100
    if gain < LONG_MIN_GAIN20 - 1e-9:
        return None
    f = features(s)
    ratio = f["vol_ratio"]
    quiet = 0
    while i - quiet >= 0 and ratio[i - quiet] is not None and ratio[i - quiet] <= QUIET_RATIO:
        quiet += 1
    if quiet < QUIET_DAYS:
        return None
    tenkan, kijun = f["tenkan"][i], f["kijun"][i]
    if tenkan is None or kijun is None or s.close[i] <= kijun or f["dif"][i] <= 0:
        return None
    # 站上轉換線只顯示、不當條件：三年考試加了這條反而少賺（強勢股量縮整理時常常就在轉換線附近）
    return {"group": s.hot_group.get(d), "groupRank": rank + 1, "gain20": round(gain, 1), "volRatio": round(ratio[i], 2), "quietDays": quiet,
            "aboveTenkan": s.close[i] > tenkan, "tenkan": round(tenkan, 2), "kijun": round(kijun, 2), "_sort": ratio[i]}


def short_signal(s: StockSeries, i: int, market: dict[str, bool] | None) -> dict[str, Any] | None:
    """第 i 天收盤後這檔符不符合做空（隔天現股當沖）名單。_sort 是排序用的：20 日均成交值越大越前面（好券、好回補）。"""
    d = s.dates[i]
    if market is not None and market.get(d) is not False:
        return None
    if not _basic_ok(s, i):
        return None
    f = features(s)
    tenkan, kijun, dif = f["tenkan"], f["kijun"], f["dif"]
    if tenkan[i] is None or kijun[i] is None or not (s.close[i] < tenkan[i] and s.close[i] < kijun[i]):
        return None
    if tenkan[i - 1] is not None and kijun[i - 1] is not None and s.close[i - 1] < tenkan[i - 1] and s.close[i - 1] < kijun[i - 1]:
        return None                                    # 昨天就在兩條線下面了：不是「剛跌破」
    if dif[i] >= 0:
        return None
    neg = 1                                            # DIF 連續第幾天是負的
    while neg <= DIF_FRESH_DAYS and i - neg >= 0 and dif[i - neg] < 0:
        neg += 1
    if neg > DIF_FRESH_DAYS:
        return None
    short_ratio = s.short_ratio(i)
    if short_ratio is not None and short_ratio > SHORT_MAX_RATIO:
        return None
    prev = s.close[i - 1]
    return {"tenkan": round(tenkan[i], 2), "kijun": round(kijun[i], 2), "dayPct": round((s.close[i] / prev - 1) * 100, 2) if prev > 0 else None,
            "difDays": neg, "shortRatio": None if short_ratio is None else round(short_ratio, 1), "group": s.cold_group.get(d),
            "_sort": -s.value20[i]}


def _trade(s: StockSeries, i: int, status: str, reason: str | None = None, *, entry_idx: int | None = None, exit_idx: int | None = None,
           entry: float | None = None, exit_px: float | None = None, cost: float = 0.0, short: bool = False,
           entry_date: str | None = None) -> dict[str, Any]:
    """一筆交易的固定格式。ret 是 %（已扣成本）；還沒進場的（pending／skipped）價格欄位都是 None。"""
    ret = None
    if entry and exit_px is not None:
        ret = round(((entry - exit_px) if short else (exit_px - entry)) / entry * 100 - cost, 2)
    return {"code": s.code, "signal": s.dates[i], "status": status, "reason": reason,
            "entryDate": entry_date if entry_idx is None else s.dates[entry_idx], "entry": None if entry is None else round(entry, 2),
            "exitDate": None if exit_idx is None else s.dates[exit_idx], "exit": None if exit_px is None else round(exit_px, 2),
            "ret": ret, "days": None if entry_idx is None or exit_idx is None else exit_idx - entry_idx + 1,
            "entryIdx": entry_idx, "exitIdx": exit_idx}


def simulate_long(s: StockSeries, i: int) -> dict[str, Any]:
    """第 i 天收盤選到 → 隔天開盤買（開盤就漲停買不到）→ 漲 10% 賣、跌 10% 賣、都沒碰到第 5 個交易日收盤賣。
    同一天兩個價位都碰到算停損（日K 分不出先後，往保守算）；買進隔天起開盤直接跳過價位的，照開盤價算。
    日K 還不夠判斷的回 open（先照最新收盤算目前損益），隔天的 K 都還沒有的回 pending。"""
    e, n = i + 1, len(s.dates)
    if e >= n:
        return _trade(s, i, "pending")
    entry = s.open[e]
    if entry <= 0:
        return _trade(s, i, "skipped", "noPrice", entry_date=s.dates[e])
    if entry >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100):
        return _trade(s, i, "skipped", "limitUp", entry_date=s.dates[e])
    stop, target = entry * (1 - LONG_STOP_PCT / 100), entry * (1 + LONG_TARGET_PCT / 100)
    last = e + LONG_HOLD_DAYS - 1
    for j in range(e, min(last, n - 1) + 1):
        exit_px, reason = None, None
        if j > e and s.open[j] <= stop:
            exit_px, reason = s.open[j], "stop"
        elif j > e and s.open[j] >= target:
            exit_px, reason = s.open[j], "target"
        elif s.low[j] <= stop:
            exit_px, reason = stop, "stop"
        elif s.high[j] >= target:
            exit_px, reason = target, "target"
        elif j == last:
            exit_px, reason = s.close[j], "time"
        if reason:
            return _trade(s, i, "closed", reason, entry_idx=e, exit_idx=j, entry=entry, exit_px=exit_px, cost=COST_PCT)
    return _trade(s, i, "open", entry_idx=e, exit_idx=n - 1, entry=entry, exit_px=s.close[n - 1], cost=COST_PCT)


def simulate_short(s: StockSeries, i: int) -> dict[str, Any]:
    """第 i 天收盤選到 → 隔天開盤放空（開盤就跌停空不到）→ 當天最高碰到 +5% 停損，不然收盤回補（現股當沖，不留倉）。"""
    e = i + 1
    if e >= len(s.dates):
        return _trade(s, i, "pending")
    entry = s.open[e]
    if entry <= 0:
        return _trade(s, i, "skipped", "noPrice", entry_date=s.dates[e])
    if entry <= s.close[i] * (1 - LIMIT_UP_GAP_PCT / 100):
        return _trade(s, i, "skipped", "limitDown", entry_date=s.dates[e])
    stop = entry * (1 + SHORT_STOP_PCT / 100)
    exit_px, reason = (stop, "stop") if s.high[e] >= stop else (s.close[e], "close")
    return _trade(s, i, "closed", reason, entry_idx=e, exit_idx=e, entry=entry, exit_px=exit_px, cost=DAYTRADE_COST_PCT, short=True)


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 1)


def summarize(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """已經結束的交易的成績（還抱著的、沒買到的不算）。剛好 0 算賠。"""
    closed = [t for t in trades if t.get("status") == "closed" and t.get("ret") is not None]
    if not closed:
        return {"trades": 0, "wins": 0, "winRate": None, "targetRate": None, "stopRate": None,
                "avgRet": None, "avgWin": None, "avgLoss": None, "total": None}
    rets = [t["ret"] for t in closed]
    wins, losses = [r for r in rets if r > 0], [r for r in rets if r <= 0]
    return {"trades": len(rets), "wins": len(wins), "winRate": _pct(len(wins), len(rets)),
            "targetRate": _pct(sum(1 for t in closed if t.get("reason") == "target"), len(rets)),
            "stopRate": _pct(sum(1 for t in closed if t.get("reason") == "stop"), len(rets)),
            "avgRet": round(sum(rets) / len(rets), 2), "avgWin": round(sum(wins) / len(wins), 2) if wins else None,
            "avgLoss": round(sum(losses) / len(losses), 2) if losses else None, "total": round(sum(rets), 2)}


def months(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按選到的月份分開看（舊到新），讓人看得出哪幾個月不靈。"""
    by_month: dict[str, list[float]] = {}
    for t in trades:
        if t.get("status") == "closed" and t.get("ret") is not None:
            by_month.setdefault(str(t["signal"])[:7], []).append(t["ret"])
    return [{"ym": ym, "trades": len(rets), "winRate": _pct(sum(1 for r in rets if r > 0), len(rets)), "avgRet": round(sum(rets) / len(rets), 2)}
            for ym, rets in sorted(by_month.items())]


def run_backtest(series: dict[str, StockSeries], days: list[str], market: dict[str, bool] | None, *, side: str,
                 hold_out: set[str] | None = None, need_market: bool = True) -> dict[str, Any]:
    """照日期一天一天走（days 舊到新）：當天符合的先照排序值取前 MAX_PICKS 檔，名單定了才去看隔天以後的日K 算輸贏——
    回測不能因為「隔天開盤漲停買不到」就回頭換一檔，那是偷看答案。
    做多：還抱著的不重複選（賣掉的隔天才可以再選），也不佔名額。hold_out＝最後一天另外不選的代號（實盤紀錄裡還抱著的）。
    做空是當沖不留倉，沒有持有中這回事。
    回 {"trades": 有成交的交易（照選到的日期、名次）, "picks": {日期: [{"code", "rank", "i", "why", "trade"}]}}。"""
    if not days:
        return {"trades": [], "picks": {}}
    wanted, first, last = set(days), days[0], days[-1]
    is_long = side == "long"
    found: dict[str, list[tuple[float, str, int, dict[str, Any]]]] = {}
    for code, s in series.items():
        for i in range(bisect_left(s.dates, first), len(s.dates)):
            d = s.dates[i]
            if d > last:
                break
            if d not in wanted:
                continue
            why = long_signal(s, i, market, need_market=need_market) if is_long else short_signal(s, i, market)
            if why:
                found.setdefault(d, []).append((why["_sort"], code, i, why))
    busy: dict[str, int] = {}                          # 做多：代號 → 抱到第幾根（那一根以前的訊號都不選）
    trades: list[dict[str, Any]] = []
    picks: dict[str, list[dict[str, Any]]] = {}
    for d in days:
        candidates = found.get(d, [])
        if is_long:
            candidates = [c for c in candidates if c[2] > busy.get(c[1], -1) and not (d == last and hold_out and c[1] in hold_out)]
        candidates.sort(key=lambda c: (c[0], c[1]))
        for rank, (_key, code, i, why) in enumerate(candidates[:MAX_PICKS], 1):
            s = series[code]
            t = simulate_long(s, i) if is_long else simulate_short(s, i)
            if t["status"] in ("open", "closed"):
                trades.append(t)
                if is_long:
                    busy[code] = t["exitIdx"]
            picks.setdefault(d, []).append({"code": code, "rank": rank, "i": i, "why": {k: v for k, v in why.items() if k != "_sort"}, "trade": t})
    return {"trades": trades, "picks": picks}


# ------------------------------------------------------------------ 實盤紀錄（公布後不能改）

def _log_schema(connection: Any) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS pick_list_log (
            list_date TEXT NOT NULL, side TEXT NOT NULL, stock_code TEXT NOT NULL, stock_name TEXT NOT NULL,
            rank INTEGER NOT NULL, why TEXT NOT NULL, status TEXT NOT NULL,
            entry_date TEXT, entry REAL, exit_date TEXT, exit REAL, ret REAL, reason TEXT, held_days INTEGER,
            logged_at TEXT NOT NULL,
            PRIMARY KEY (list_date, side, stock_code)
        )
        """
    )


def _taipei(now: datetime) -> datetime:
    """台北的牆上時間（不帶時區）。沒帶時區的就當它已經是台北時間。"""
    return now.astimezone(TW_TZ).replace(tzinfo=None) if now.tzinfo is not None else now


def frozen(list_date: str, now: datetime) -> bool:
    """list_date 那天的名單定案了沒：下一個平日的 08:30（開盤前）以後就不能再改。
    收盤當晚到隔天早上之間還會重算（融券資料晚上才進來、族群表可能調整），那段時間以最後一次算的為準。"""
    day = date.fromisoformat(list_date) + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return _taipei(now) >= datetime.combine(day, FREEZE_AT)


def _trade_columns(trade: dict[str, Any]) -> tuple:
    return (trade["status"], trade["entryDate"], trade["entry"], trade["exitDate"], trade["exit"], trade["ret"], trade["reason"], trade["days"])


def record(list_date: str, side: str, picks: list[dict[str, Any]], names: dict[str, str], now: datetime) -> bool:
    """把 list_date 那天的名單寫進實盤紀錄：還沒定案就整份換掉（空名單也照換），定案了就什麼都不動、回 False。"""
    if frozen(list_date, now):
        return False
    stamp = _taipei(now).isoformat(timespec="seconds")
    with get_connection() as connection:
        _log_schema(connection)
        connection.execute("DELETE FROM pick_list_log WHERE list_date = ? AND side = ?", (list_date, side))
        connection.executemany(
            "INSERT INTO pick_list_log (list_date, side, stock_code, stock_name, rank, why, status, entry_date, entry, exit_date, exit, ret, reason,"
            " held_days, logged_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(list_date, side, p["code"], names.get(p["code"]) or p["code"], p["rank"], json.dumps(p["why"], ensure_ascii=False),
              *_trade_columns(p["trade"]), stamp) for p in picks])
    return True


def settle(series: dict[str, StockSeries], days: list[str] | None = None) -> int:
    """用最新的日K 把還沒結束的紀錄（等開盤的、還抱著的）重算一次；已經結束或沒買到的不再動。回更新了幾筆。
    days＝市場的交易日（舊到新）：選到之後過了 GIVE_UP_DAYS 個交易日這檔都還沒有新的日K（停牌），就記成沒買到。"""
    with get_connection() as connection:
        _log_schema(connection)
        waiting = connection.execute("SELECT list_date, side, stock_code, status FROM pick_list_log WHERE status IN ('pending', 'open')").fetchall()
        updated = 0
        for row in waiting:
            list_date, side, code = row["list_date"], row["side"], row["stock_code"]
            s = series.get(code)
            i = bisect_left(s.dates, list_date) if s else -1
            trade = None
            if s and i < len(s.dates) and s.dates[i] == list_date:
                trade = simulate_long(s, i) if side == "long" else simulate_short(s, i)
            if trade is None or trade["status"] == "pending":
                if row["status"] == "pending" and days and sum(1 for d in days if d > list_date) >= GIVE_UP_DAYS:
                    trade = {"status": "skipped", "entryDate": None, "entry": None, "exitDate": None, "exit": None, "ret": None,
                             "reason": "noBar", "days": None}
                else:
                    continue
            connection.execute(
                "UPDATE pick_list_log SET status = ?, entry_date = ?, entry = ?, exit_date = ?, exit = ?, ret = ?, reason = ?, held_days = ?"
                " WHERE list_date = ? AND side = ? AND stock_code = ?", (*_trade_columns(trade), list_date, side, code))
            updated += 1
    return updated


def _log_row(row: Any) -> dict[str, Any]:
    """紀錄表的一列 → 跟回測交易同樣的欄位名稱（signal＝名單日期），summarize()／months() 可以直接吃。"""
    return {"signal": row["list_date"], "side": row["side"], "code": row["stock_code"], "name": row["stock_name"], "rank": row["rank"],
            "why": json.loads(row["why"]), "status": row["status"], "reason": row["reason"],
            "entryDate": row["entry_date"], "entry": row["entry"], "exitDate": row["exit_date"], "exit": row["exit"], "ret": row["ret"],
            "days": row["held_days"], "loggedAt": row["logged_at"]}


def log_rows(*, limit: int | None = 300) -> list[dict[str, Any]]:
    """實盤紀錄，新到舊（同一天：做多在前、照名次）。limit=None＝全部。"""
    with get_connection() as connection:
        _log_schema(connection)
        rows = connection.execute("SELECT * FROM pick_list_log ORDER BY list_date DESC, side, rank LIMIT ?", (-1 if limit is None else limit,)).fetchall()
    return [_log_row(r) for r in rows]


def logged_picks(list_date: str, side: str) -> list[dict[str, Any]]:
    """實盤紀錄裡 list_date 那天、那一邊的名單（照名次）。"""
    with get_connection() as connection:
        _log_schema(connection)
        rows = connection.execute("SELECT * FROM pick_list_log WHERE list_date = ? AND side = ? ORDER BY rank", (list_date, side)).fetchall()
    return [_log_row(r) for r in rows]
