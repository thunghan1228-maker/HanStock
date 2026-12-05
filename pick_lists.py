"""每日名單（做多／做空）。2026-12-04 新增。

使用者要的：每個交易日收盤後，做多、做空各給最多 5 檔。
做多的目標是 3～5 天內漲 10%、停損 10%；做空是現股當沖、停損 5%。

規則是先拿三年日K 考過才定的（設計說明：docs/superpowers/specs/2026-12-04-daily-pick-lists-design.md）：
  做多＝大盤在月線上 ＋ 最強 5 個族群 ＋ 近 20 日漲 15% 以上 ＋ 連 2 天量縮 ＋ 站上樞紐線、DIF 在零軸上
  做空＝大盤在月線下 ＋ 今天剛跌破轉換線和樞紐線 ＋ DIF 剛翻負（5 天內）＋ 券資比不超過 30%
這個檔的程式拿同一份三年日K 重播（2024-01～2026-12，扣成本）：做多 733 筆、勝率 54.4%、每筆 +1.15%；做空 545 筆、勝率 58.2%、每筆 +0.50%。

這個檔只放算法（純 Python，不加 numpy／pandas）和一張實盤紀錄表；
什麼時候算由 stock_models.run_once() 決定（收盤後跟選股模型一起算，用同一份日K，不另外讀資料）。
"""

from __future__ import annotations

import json
import logging
from bisect import bisect_left
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from time import monotonic
from typing import Any, Callable

from database import get_connection
from stock_models import COST_PCT, DAYTRADE_COST_PCT, LIMIT_UP_GAP_PCT, TW_TZ, StockSeries

logger = logging.getLogger(__name__)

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
MARGIN_ARRIVED_SHARE = 0.9 # 昨天有融資融券資料的股票，今天也有的要到這個比例才算「今天的表到齊了」（上市、上櫃分兩次進來，只到一邊大約五六成）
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


def _margin_row(s: StockSeries, d: str) -> bool:
    """這檔那天有沒有自己的融資或融券資料。"""
    return d in s.margin or d in s.short


def short_ratio_at(s: StockSeries, i: int) -> float | None:
    """第 i 天的券資比（%）；None＝那天不能判斷。
    官方的融資融券表上市晚上 9 點、上櫃約 10 點才公布，收盤後先算名單時還沒有；兩邊也不是同時到。
    所以「別的股票今天有了、這檔昨天也有、偏偏今天沒有」是還沒到，不能當成 0%（2026-12-04 複查）；
    昨天也沒有的是本來就不能融資融券，照舊算 0%。"""
    ratio = s.short_ratio(i)
    if ratio is not None and i > 0 and not _margin_row(s, s.dates[i]) and _margin_row(s, s.dates[i - 1]):
        return None
    return ratio


def margin_counts(series: dict[str, StockSeries], until: str) -> tuple[int, int]:
    """(前一根日K 那天有融資融券資料的股票有幾檔, 其中 until 那天也有的有幾檔)。
    2026-12-05 拆出來：尾盤預告是一批一批看的，要把每一批數到的加起來再判斷；它的日K 後面還多接了今天那一根，
    所以從後面往回找 until 那一根（收盤名單的最後一根就是 until，不會多找）。"""
    had = have = 0
    for s in series.values():
        i = len(s.dates) - 1
        while i >= 0 and s.dates[i] > until:
            i -= 1
        if i < 1 or s.dates[i] != until or not _margin_row(s, s.dates[i - 1]):
            continue
        had += 1
        have += _margin_row(s, until)
    return had, have


def margin_enough(had: int, have: int) -> bool:
    """數出來的夠不夠算「到齊了」；前一天完全沒有資料可以比就當還沒到。"""
    return had > 0 and have >= had * MARGIN_ARRIVED_SHARE


def margin_arrived(series: dict[str, StockSeries], until: str) -> bool:
    """until 那天的融資融券資料到齊了沒（到齊了，做空名單的「券資比 30% 以下」才算真的篩過）。
    看前一個交易日有資料的股票裡，今天也有資料的比例；前一天完全沒有資料就當還沒到。"""
    return margin_enough(*margin_counts(series, until))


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
    short_ratio = short_ratio_at(s, i)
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
    # 哪一天、哪一邊的名單公布過（空名單也算）：定案後重算時要分得出「那天公布的是空名單」和「那天根本沒算到」
    # ratio_checked：做空那份公布時有沒有用券資比篩過（1／0；當天的融資融券晚上才到，一直沒到就是 0），做多那邊是 NULL
    connection.execute(
        "CREATE TABLE IF NOT EXISTS pick_list_days (list_date TEXT NOT NULL, side TEXT NOT NULL, picks INTEGER NOT NULL, logged_at TEXT NOT NULL, "
        "ratio_checked INTEGER, PRIMARY KEY (list_date, side))"
    )


@contextmanager
def _log_db(connection: Any = None):
    """實盤紀錄用的連線。connection 有給＝接著用那一條：同一筆交易裡讀得到自己剛寫的，出錯就跟前面寫的一起退回；
    沒給就自己開一條，離開時送出。"""
    if connection is not None:
        _log_schema(connection)
        yield connection
        return
    with get_connection() as own:
        _log_schema(own)
        yield own


def _taipei(now: datetime) -> datetime:
    """台北的牆上時間（不帶時區）。沒帶時區的就當它已經是台北時間。"""
    return now.astimezone(TW_TZ).replace(tzinfo=None) if now.tzinfo is not None else now


def freeze_time(list_date: str) -> datetime:
    """list_date 那天的名單什麼時候定案：下一個平日的 08:30（台北時間）。"""
    day = date.fromisoformat(list_date) + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, FREEZE_AT)


def frozen(list_date: str, now: datetime) -> bool:
    """list_date 那天的名單定案了沒：下一個平日的 08:30（開盤前）以後就不能再改。
    收盤當晚到隔天早上之間還會重算（融券資料晚上才進來、族群表可能調整），那段時間以最後一次算的為準。"""
    return _taipei(now) >= freeze_time(list_date)


def _trade_columns(trade: dict[str, Any]) -> tuple:
    return (trade["status"], trade["entryDate"], trade["entry"], trade["exitDate"], trade["exit"], trade["ret"], trade["reason"], trade["days"])


def record(list_date: str, lists: dict[str, list[dict[str, Any]]], names: dict[str, str], now: datetime, *,
           ratio_checked: bool | None = None, connection: Any = None) -> bool:
    """把 list_date 那天的名單寫進實盤紀錄：還沒定案就整份換掉（空名單也照換），定案了就什麼都不動、回 False。
    lists＝{"long": [...], "short": [...]}，給了哪一邊就換哪一邊；全部在同一筆交易裡寫，中途出錯就都不算——
    不會做多換成新的、做空還留著舊的（2026-12-04 複查）。ratio_checked＝做空那份有沒有用券資比篩過，跟名單一起記。"""
    if frozen(list_date, now):
        return False
    stamp = _taipei(now).isoformat(timespec="seconds")
    with _log_db(connection) as db:
        for side, picks in lists.items():
            db.execute("DELETE FROM pick_list_log WHERE list_date = ? AND side = ?", (list_date, side))
            db.executemany(
                "INSERT INTO pick_list_log (list_date, side, stock_code, stock_name, rank, why, status, entry_date, entry, exit_date, exit, ret, reason,"
                " held_days, logged_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(list_date, side, p["code"], names.get(p["code"]) or p["code"], p["rank"], json.dumps(p["why"], ensure_ascii=False),
                  *_trade_columns(p["trade"]), stamp) for p in picks])
            checked = int(ratio_checked) if side == "short" and ratio_checked is not None else None
            db.execute("INSERT OR REPLACE INTO pick_list_days (list_date, side, picks, logged_at, ratio_checked) VALUES (?, ?, ?, ?, ?)",
                       (list_date, side, len(picks), stamp, checked))
    return True


def _day_row(db: Any, list_date: str, side: str) -> Any:
    """list_date 那天、那一邊「公布過名單」的那一列（空名單也算）；沒公布過是 None。"""
    return db.execute("SELECT picks, ratio_checked FROM pick_list_days WHERE list_date = ? AND side = ?", (list_date, side)).fetchone()


def _cannot_day_trade(blocked: Callable[[str, str], str | None], list_date: str, code: str) -> bool:
    try:
        return bool(blocked(list_date, code))
    except Exception:  # noqa: BLE001  查不到就照原本的算（跟 2026-12-05 改版前一樣）
        logger.exception("實盤結算：查 %s（%s 的做空名單）能不能現股當沖的時候出錯，照原本的算", code, list_date)
        return False


def settle(series: dict[str, StockSeries], days: list[str] | None = None, *,
           blocked: Callable[[str, str], str | None] | None = None) -> int:
    """用最新的日K 把還沒結束的紀錄（等開盤的、還抱著的）重算一次；已經結束或沒買到的不再動。回更新了幾筆。
    days＝市場的交易日（舊到新）：選到之後過了 GIVE_UP_DAYS 個交易日這檔都還沒有新的日K（停牌），就記成沒買到。
    blocked(名單日期, 代號)＝做空那一檔在名單要用的那天是不是確定不能現股當沖先賣（回原因，不是回 None）：是的話記成沒做
    （reason "noDayTrade"，不算成績）。2026-12-05 使用者：做空名單裡「不能當沖／處置中」的直接拿掉。
    沒給就用 pick_list_flags.blocked_on（看處置公告和券商的資料）。全部查完才開始寫，查的時候不會佔著寫入。"""
    if blocked is None:
        import pick_list_flags  # 用到才載入

        blocked = pick_list_flags.blocked_on
    with get_connection() as connection:
        _log_schema(connection)
        waiting = connection.execute("SELECT list_date, side, stock_code, status FROM pick_list_log WHERE status IN ('pending', 'open')").fetchall()
        updates = []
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
            elif side == "short" and row["status"] == "pending" and _cannot_day_trade(blocked, list_date, code):
                trade = {"status": "skipped", "entryDate": trade["entryDate"], "entry": None, "exitDate": None, "exit": None, "ret": None,
                         "reason": "noDayTrade", "days": None}
            updates.append((*_trade_columns(trade), list_date, side, code))
        connection.executemany(
            "UPDATE pick_list_log SET status = ?, entry_date = ?, entry = ?, exit_date = ?, exit = ?, ret = ?, reason = ?, held_days = ?"
            " WHERE list_date = ? AND side = ? AND stock_code = ?", updates)
    return len(updates)


def _log_row(row: Any) -> dict[str, Any]:
    """紀錄表的一列 → 跟回測交易同樣的欄位名稱（signal＝名單日期），summarize()／months() 可以直接吃。"""
    return {"signal": row["list_date"], "side": row["side"], "code": row["stock_code"], "name": row["stock_name"], "rank": row["rank"],
            "why": json.loads(row["why"]), "status": row["status"], "reason": row["reason"],
            "entryDate": row["entry_date"], "entry": row["entry"], "exitDate": row["exit_date"], "exit": row["exit"], "ret": row["ret"],
            "days": row["held_days"], "loggedAt": row["logged_at"]}


def log_rows(*, limit: int | None = 300, connection: Any = None) -> list[dict[str, Any]]:
    """實盤紀錄，新到舊（同一天：做多在前、照名次）。limit=None＝全部。"""
    with _log_db(connection) as db:
        rows = db.execute("SELECT * FROM pick_list_log ORDER BY list_date DESC, side, rank LIMIT ?", (-1 if limit is None else limit,)).fetchall()
    return [_log_row(r) for r in rows]


def logged_picks(list_date: str, side: str, *, connection: Any = None) -> list[dict[str, Any]]:
    """實盤紀錄裡 list_date 那天、那一邊的名單（照名次）。"""
    with _log_db(connection) as db:
        rows = db.execute("SELECT * FROM pick_list_log WHERE list_date = ? AND side = ? ORDER BY rank", (list_date, side)).fetchall()
    return [_log_row(r) for r in rows]


# ------------------------------------------------------------------ 給網站的整包資料

LONG_RULES = [
    "大盤：加權指數收盤在月線（20 日均線）之上才出名單",
    "族群：屬於當天最強的 5 個族群（各族群近 5 日、近 20 日平均漲幅的排名）",
    "強勢股：近 20 個交易日漲 15% 以上",
    "量縮：今天和昨天的成交量，都不到自己 20 日均量的七成",
    "線型：收盤站在樞紐線之上、MACD 的 DIF 在零軸之上",
    "門檻：股價 10 元以上、20 日均成交值 5,000 萬以上；實盤紀錄裡還抱著的不重複選",
    "排序：今天量縮得最多的排前面，每天最多 5 檔",
]
LONG_BACKTEST_RULES = [
    "選到的隔天開盤價買進（開盤就漲停買不到，不算）",
    "漲 10% 停利、跌 10% 停損；同一天兩個價位都碰到算停損",
    "都沒碰到：第 5 個交易日收盤賣出",
    "買進隔天起，開盤直接跳過停利或停損價的，照開盤價算",
    "已扣手續費（2.8 折）和證交稅，一來一回約 0.38%；沒有算滑價",
]
LONG_ENTRY_TIP = [
    "名單是收盤後選的；進場點照你自己的 5 分 K 規則：站上 5 分 K 的 5MA 再買",
    "近三個月的 5 分 K 測試：等站上再買，平均會買貴 0.2～0.3%，但可以避開開盤後直接往下掉的日子（只有 59 天的樣本，僅供參考）",
]
SHORT_RULES = [
    "大盤：加權指數收盤在月線之下才出名單",
    "剛跌破：今天收盤同時跌破轉換線和樞紐線（昨天還沒有）",
    "DIF：MACD 的 DIF 在零軸之下，而且是最近 5 天內才翻負的",
    "券資比 30% 以下（太高容易被軋空）",
    "門檻：股價 10 元以上、20 日均成交值 5,000 萬以上",
    "排序：成交值最大的排前面（好券、好回補），每天最多 5 檔",
    "當沖：確定不能現股當沖先賣的不列（處置中、暫停交易、暫停融券、券商標示不能當沖或只能先買後賣），拿掉就少幾檔、不補下一名；"
    "還不確定的照列，標「當沖？」",
]
SHORT_BACKTEST_RULES = [
    "選到的隔天開盤價放空（開盤就跌停空不到，不算）",
    "當天最高價碰到 +5% 停損，不然收盤回補（現股當沖，不留倉）",
    "已扣手續費（2.8 折）和當沖證交稅，一來一回約 0.23%；沒有算滑價",
    "回測和三年成績沒有排除不能當沖的股票（查不到過去每一天能不能當沖）；實盤成績裡，因為不能當沖被拿掉的記成「沒做」，不算成績",
]
SHORT_ENTRY_TIP = [
    "進場點照你自己的 5 分 K 規則：跌破 5 分 K 的 20MA、而且 20MA 往下彎再空",
    "近三個月的 5 分 K 測試：照這個規則進場，被停損的比例從 14% 降到 6%，平均賺的差不多；"
    "09:30 以前出現的訊號最好，11:00 以後才出現的不要做（只有 59 天的樣本，僅供參考）",
    "名單上的股票，下單前要自己確認當天可以現股當沖先賣",
]
CAVEATS = [
    "這是照固定規則算出來的統計，不是保證。勝率大約五成五，靠的是賺的時候比賠的時候多一點，一定會遇到連續賠。",
    "回測是拿現在的族群表去看過去，會比當時實際能知道的樂觀一些；真正算數的是「實盤成績」：名單隔天 08:30 定案後就不能改。",
    "回測照開盤價成交、沒有算滑價，實際買賣的價格可能比較差。",
    "每個月的成績差很多（看「按月份」那張表），有連續幾個月都賠的時候。",
]
# 三年日K（2024-01～2026-12，709 個交易日）用這個檔的程式重播的成績，給網站當對照：
# 網站上的回測只有近一年，容易剛好碰到特別好或特別壞的一段（2026-12-04 重播時近一年做多是每筆 +1.70%，三年平均只有 +1.15%）
EXAM = {
    "period": "2024-01～2026-12",
    "long": {"trades": 733, "winRate": 54.4, "targetRate": 39.7, "stopRate": 24.6, "avgRet": 1.15, "avgWin": 8.6, "avgLoss": -7.75,
             "byYear": [{"year": "2024", "trades": 191, "winRate": 55.0, "avgRet": 1.25}, {"year": "2025", "trades": 199, "winRate": 49.7, "avgRet": 0.31},
                        {"year": "2026", "trades": 342, "winRate": 56.7, "avgRet": 1.56}]},
    "short": {"trades": 545, "winRate": 58.2, "stopRate": 6.4, "avgRet": 0.5, "avgWin": 2.25, "avgLoss": -1.94,
              "byYear": [{"year": "2024", "trades": 184, "winRate": 57.6, "avgRet": 0.39}, {"year": "2025", "trades": 174, "winRate": 54.6, "avgRet": 0.2},
                         {"year": "2026", "trades": 187, "winRate": 62.0, "avgRet": 0.87}]},
}
LAST_TRADES = 20           # 回測最近幾筆交易給網站看
LIVE_ROWS = 60             # 實盤紀錄最近幾筆給網站看


def taiex_rows(ctx: dict[str, Any]) -> list[tuple[str, float]]:
    """加權指數每天的收盤（舊到新）：選股模型那份（FinMind，一天補兩次）再疊上資金水位那份（fund_umbrella：收盤後每 20 分鐘抓到有為止，
    通常比較早有今天的）。兩份是同一個數字（2026-12-04 核對過 250 天完全一樣）；同一天兩邊都有用後者。"""
    rows = {str(d): float(v) for d, v in (ctx.get("index", {}).get("TAIEX") or [])}
    try:
        from fund_umbrella import _schema as fund_umbrella_schema

        with get_connection() as connection:
            fund_umbrella_schema(connection)
            for row in connection.execute("SELECT trade_date, value FROM fund_umbrella_series WHERE series = 'taiex' AND trade_date >= ?", (ctx["since"],)):
                rows[str(row["trade_date"])] = float(row["value"])
    except Exception:  # noqa: BLE001  那張表讀不到就只用選股模型那份
        logger.exception("每日名單：讀資金水位的加權指數失敗")
    return sorted(rows.items())


def _pick_view(code: str, name: str, rank: int, why: dict[str, Any], series: dict[str, StockSeries]) -> dict[str, Any]:
    """名單上的一檔（給網站）：最新收盤和當天漲跌幅從日K 拿；這檔已經不在資料裡（停牌）就留空。"""
    s = series.get(code)
    close = pct = None
    if s:
        close = round(s.close[-1], 2)
        if len(s.close) > 1 and s.close[-2] > 0:
            pct = round((s.close[-1] / s.close[-2] - 1) * 100, 2)
    return {"code": code, "name": name, "close": close, "pct": pct, "rank": rank, "why": why}


def _publish(db: Any, until: str, today: dict[str, list[dict[str, Any]]], series: dict[str, StockSeries], names: dict[str, str],
             now: datetime, ratio_checked: bool) -> dict[str, dict[str, Any]]:
    """把今天算出來的做多、做空名單寫進實盤紀錄（同一筆交易），回每一邊
    {"picks": 網站要顯示的名單, "logged": 這份名單有沒有列入實盤成績, "ratioChecked": 有沒有用券資比篩過（做空才有意義）}。
    已經定案的日子不改紀錄，而且顯示的是紀錄裡那一份——不能讓人早上看到一份、之後重算又變成另一份。
    第一次算就已經過了定案時間（那天沒算到）：照樣顯示，但不列入實盤成績。"""
    fresh = record(until, today, names, now, ratio_checked=ratio_checked, connection=db)
    out: dict[str, dict[str, Any]] = {}
    for side, picks in today.items():
        day = None if fresh else _day_row(db, until, side)
        if day is not None:                                # 定案了，那天公布過：照紀錄
            shown = [_pick_view(r["code"], r["name"], r["rank"], r["why"], series) for r in logged_picks(until, side, connection=db)]
            checked = ratio_checked if day["ratio_checked"] is None else bool(day["ratio_checked"])
        else:
            shown = [_pick_view(p["code"], names.get(p["code"]) or p["code"], p["rank"], p["why"], series) for p in picks]
            checked = ratio_checked
        out[side] = {"picks": shown, "logged": fresh or day is not None, "ratioChecked": checked}
    return out


def _trade_view(t: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    return {"code": t["code"], "name": names.get(t["code"]) or t["code"], "signal": t["signal"], "status": t["status"], "reason": t["reason"],
            "entryDate": t["entryDate"], "entry": t["entry"], "exitDate": t["exitDate"], "exit": t["exit"], "ret": t["ret"], "days": t["days"]}


def _side_section(bt: dict[str, Any], names: dict[str, str], **extra: Any) -> dict[str, Any]:
    trades = bt["trades"]
    return {**extra, "stats": summarize(trades), "months": months(trades),
            "lastTrades": [_trade_view(t, names) for t in reversed(trades[-LAST_TRADES:])],
            "skipped": sum(1 for day in bt["picks"].values() for p in day if p["trade"]["status"] == "skipped")}


def _holding(rows: list[dict[str, Any]], series: dict[str, StockSeries]) -> list[dict[str, Any]]:
    """實盤紀錄裡還抱著的做多：買進價、目前損益、停利停損價、還能抱幾天、今天還符不符合選股條件（不看大盤）。"""
    out = []
    for r in rows:
        if r["side"] != "long" or r["status"] != "open" or not r["entry"]:
            continue
        s = series.get(r["code"])
        out.append({"code": r["code"], "name": r["name"], "signal": r["signal"], "entryDate": r["entryDate"], "entry": r["entry"],
                    "last": round(s.close[-1], 2) if s else r["exit"], "ret": r["ret"], "days": r["days"],
                    "daysLeft": max(0, LONG_HOLD_DAYS - (r["days"] or 0)),
                    "target": round(r["entry"] * (1 + LONG_TARGET_PCT / 100), 2), "stop": round(r["entry"] * (1 - LONG_STOP_PCT / 100), 2),
                    "stillOk": bool(s and long_signal(s, len(s.dates) - 1, None, need_market=False))})
    return out


def _live_section(rows: list[dict[str, Any]], connection: Any = None) -> dict[str, Any]:
    """實盤成績：名單定案後就不能改的那份紀錄。rows＝全部紀錄（新到舊）。"""
    with _log_db(connection) as db:
        meta = db.execute("SELECT MIN(list_date) AS since, COUNT(DISTINCT list_date) AS days FROM pick_list_days").fetchone()
    keep = ("signal", "side", "code", "name", "rank", "status", "reason", "entryDate", "entry", "exitDate", "exit", "ret", "days")
    return {"since": meta["since"], "days": meta["days"],
            "long": summarize([r for r in rows if r["side"] == "long"]), "short": summarize([r for r in rows if r["side"] == "short"]),
            "waiting": sum(1 for r in rows if r["status"] in ("pending", "open")),
            "rows": [{k: r[k] for k in keep} for r in rows[:LIVE_ROWS]]}


def build(ctx: dict[str, Any], now: datetime | None = None, *, connection: Any = None) -> dict[str, Any]:
    """整包給網站的資料。ctx＝stock_models.prepare_inputs() 讀好的那份（日K、指數、族群名次、融資券都在裡面）。
    順序：先用最新日K 結算舊紀錄 → 逐日回測（順便得到今天的名單）→ 今天的名單寫進實盤紀錄、讀回來組資料。
    今天的加權指數收盤還沒進來：不能判斷大盤燈號，先回 pending（舊紀錄照樣結算、照樣給）。
    connection＝呼叫的人開好的連線（stock_models._run_pick_lists）：名單寫進紀錄、讀回來組資料都用它，由呼叫的人在整包資料存好之後才送出，
    其中一步出錯就整筆退回——「實盤紀錄」和「網站顯示的名單」一定是同一份（2026-12-04 複查）。沒給就自己開一條。"""
    if ctx.get("status") != "ok":
        return ctx
    started = monotonic()
    now = _taipei(now or datetime.now(TW_TZ))
    until, days, series, names = ctx["until"], ctx["bt_days"], ctx["series"], ctx["names"]
    settle(series, days)
    base = {"asOf": until, "generatedAt": now.isoformat(timespec="seconds")}
    index_rows = taiex_rows(ctx)
    light = market_light(index_rows, until)
    if light["status"] != "ok":
        rows = log_rows(limit=None)
        return {"status": "pending", "reason": "今天的名單還在等加權指數的收盤資料（通常 16:00 前後會有），到了才能判斷大盤燈號",
                "indexDate": light["date"], **base, "long": {"holding": _holding(rows, series)}, "live": _live_section(rows)}
    market = market_map(index_rows)
    held = {r["code"] for r in log_rows(limit=None) if r["side"] == "long" and r["status"] == "open"}
    long_bt = run_backtest(series, days, market, side="long", hold_out=held)
    short_bt = run_backtest(series, days, market, side="short")
    watch: list[dict[str, Any]] = []
    if not light["above"]:                             # 大盤在月線下不出做多名單，但把「條件都符合、只差大盤」的列出來給人觀察
        candidates = run_backtest(series, [until], market, side="long", hold_out=held, need_market=False)["picks"].get(until, [])
        watch = [_pick_view(p["code"], names.get(p["code"]) or p["code"], p["rank"], p["why"], series) for p in candidates]
    # 跟實盤紀錄無關的先全部算好；最後才開一筆交易把名單寫進去、讀回來組資料
    long_out = _side_section(long_bt, names, enabled=light["above"], watch=watch, exam=EXAM["long"], rules=LONG_RULES,
                             backtestRules=LONG_BACKTEST_RULES, entryTip=LONG_ENTRY_TIP)
    short_out = _side_section(short_bt, names, enabled=not light["above"], exam=EXAM["short"], rules=SHORT_RULES,
                              backtestRules=SHORT_BACKTEST_RULES, entryTip=SHORT_ENTRY_TIP)
    backtest = {"from": days[0], "to": days[-1], "days": len(days),
                "aboveDays": sum(1 for d in days if market.get(d) is True), "belowDays": sum(1 for d in days if market.get(d) is False)}
    today = {"long": long_bt["picks"].get(until, []), "short": short_bt["picks"].get(until, [])}
    with _log_db(connection) as db:
        shown = _publish(db, until, today, series, names, now, margin_arrived(series, until))
        rows = log_rows(limit=None, connection=db)
        return {
            "status": "ok", **base, "final": frozen(until, now), "freezeAt": freeze_time(until).isoformat(timespec="minutes"),
            "market": light, "backtest": backtest,
            "long": {**long_out, "picks": shown["long"]["picks"], "logged": shown["long"]["logged"], "holding": _holding(rows, series)},
            "short": {**short_out, **shown["short"]},
            "live": _live_section(rows, db), "examPeriod": EXAM["period"], "caveats": CAVEATS,
            "computeSeconds": round(monotonic() - started, 1),
        }
