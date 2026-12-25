"""五分鐘K盤中訊號狀態機：905/A8/520/1+2多系列。

規格來源：使用者提供文件《HANSTOCK｜策略定義備份》（整理日期2026-08-13，
以《HanStock 5分鐘K線盤中選股規則》2026/08/04版為底）。範圍限五分鐘盤中
策略；日線Rule1/Rule2不在這裡（使用者已明確指示跳過）。「1+2多」文件裡
沒有寫，使用者後續口頭補充：條件1是905高、條件2是昨日高，5分K收盤同時
站上兩者時成立，一天一次，沒有時間限制（不受長多前置條件約束）。

只認完整收盤的5分鐘K棒，跟主力副圖共用market_data_hub的5分K
aggregator，不新增任何Shioaji訂閱。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from datetime import date

from daily_bars_store import latest_daily_trade_date_before, load_daily_bars
from database import get_connection
from daytrade_flow import limit_down_price, limit_up_price
from intraday_signal_store import delete_kline_signals_for_ticker, save_intraday_signals
from ma_alignment_score import compute_ma_alignment_score
from market_data_hub import BAR_INTERVAL_5M_MS
from otc_index import taipei_minute_of_day, taipei_trade_date
from stock_bars_5m_store import (
    bars_5m_coverage_complete,
    bars_5m_coverage_report,
    load_stock_bars_5m_before,
    load_stock_bars_5m_on,
    prune_stock_bars_5m,
    save_stock_bars_5m,
    save_stock_bars_5m_many,
)
from stock_groups import SPECIAL_GROUP_NAMES, STOCK_GROUPS, tick_scan_codes
from trading_days import is_trading_day, previous_trading_day

logger = logging.getLogger("hanstock.intraday_kline_signals")

LONG_PRECONDITION_MAX_PCT = 6.0  # 905收盤漲幅需<6%（相對昨收）才適用【5】/20MA上彎系列
CUTOFF_MINUTE = 10 * 60 + 30  # A8空／破905D的期限
FIRST_BAR_MAX_CLOSE_MINUTE = 9 * 60 + 10  # 真正的905K收盤時間=09:05，多留5分鐘緩衝
BLACK_DRAGON_START_MINUTE = 9 * 60  # 創高黑龍09:00開盤就開始（2026-10-05 使用者：拿掉以前11:00後才成立的限制）
BLACK_DRAGON_END_MINUTE = 13 * 60 + 30  # 到13:30收盤
BLACK_DRAGON_MIN_MA_SCORE = 10  # 六均線兩兩比較共15組，至少10組排列正確
_LIMIT_EPS = 1e-6


# 2026-12-17 對老師 123：盤中部署重開，重開前最後一根跟重開後第一根中間只要缺一根，以前整檔當晚訂閱、
# 今天最高只從重開後算（7717 重開後最高 +2.6%、2471 +1.0%，其實早上衝過 +5.48%、+5.45%，沒到 2.75% 就不算衝高），123 抓不到。
# 重開造成的缺口（重開後第一根前面）最多 3 根（15 分鐘）照樣用本機 09:00 起的 5 分K 補狀態。
# 2026-12-17 審查：同一天第二次重開時，本機 K 棒裡已經有第一次重開留下的洞（12/17 10:25、11:53 兩次），
# 所以 09:00 之後每個缺口（中間的、重開那個）都一樣最多缺 3 根；冷門股某 5 分鐘一筆都沒成交（沒有那根）也照補。
WARM_START_MAX_GAP_BARS = 3


def _contiguous_from_open(bars: list[dict[str, Any]]) -> bool:
    """今天的 5 分K 是不是從 09:00 那根開始、中間一根都沒缺（重播／補狀態前先確認基準不會算錯）。"""
    if not bars or taipei_minute_of_day(int(bars[0]["ts"])) != 9 * 60:
        return False
    return all(int(cur["ts"]) - int(prev["ts"]) == BAR_INTERVAL_5M_MS for prev, cur in zip(bars, bars[1:]))


def _missing_bars_between(earlier_ts: int, later_ts: int) -> int | None:
    """兩根 5 分K 中間缺幾根；順序不對或沒對齊 5 分鐘回 None。"""
    gap = int(later_ts) - int(earlier_ts)
    if gap <= 0 or gap % BAR_INTERVAL_5M_MS:
        return None
    return gap // BAR_INTERVAL_5M_MS - 1


def _bridgeable_from_open(bars: list[dict[str, Any]], max_missing: int) -> bool:
    """今天的 5 分K 從 09:00 那根開始，而且每個缺口最多缺 max_missing 根（重開補狀態用；收盤後／盤中重播照舊要 _contiguous_from_open）。"""
    if not bars or taipei_minute_of_day(int(bars[0]["ts"])) != 9 * 60:
        return False
    for prev, cur in zip(bars, bars[1:]):
        missing = _missing_bars_between(int(prev["ts"]), int(cur["ts"]))
        if missing is None or missing > max_missing:
            return False
    return True

_group_lookup_cache: dict[str, tuple[str, str]] | None = None


def _group_and_name(code: str) -> tuple[str, str]:
    global _group_lookup_cache
    if _group_lookup_cache is None:
        cache: dict[str, tuple[str, str]] = {}
        # 股期標的是特殊清單不是族群、而且排在最後：以前後面的覆蓋前面，一檔股票會被標成「股期標的」，
        # 只在股期標的清單裡的股票（達發、中華電…）也因此算「有族群」而觸發創高黑龍。改成跳過股期標的、
        # 以第一個出現的一般族群為準（跟 main_force_flip_signals 一致）。
        for group_name, stocks in STOCK_GROUPS.items():
            if group_name in SPECIAL_GROUP_NAMES:
                continue
            for stock_code, stock_name in stocks:
                cache.setdefault(str(stock_code).upper(), (group_name, stock_name))
        _group_lookup_cache = cache
    return _group_lookup_cache.get(code, ("", code))


@dataclass
class _KlineState:
    trade_date: str = ""
    bar_count: int = 0
    closes: list[float] = field(default_factory=list)
    lows: list[float] = field(default_factory=list)
    prev_close: float | None = None
    prev_high: float | None = None
    prev_low: float | None = None
    limit_up: float | None = None
    limit_down: float | None = None
    limit_hit: bool = False
    bar905_high: float | None = None
    bar905_low: float | None = None
    a8: float | None = None
    long_ok: bool = False
    above_20ma: bool | None = None
    above_prev_high: bool = False
    above_905_5ma: bool = False
    ma20_slope: str | None = None
    prev_ma20: float | None = None
    in_520_multi: bool = False
    in_520_short: bool = False
    count_905: int = 0
    count_prev_high: int = 0
    count_20up: int = 0
    count_20down: int = 0
    fired_first_905: bool = False
    fired_first_20up: bool = False
    fired_first_20down: bool = False
    fired_combo12_bull: bool = False
    fired_combo12_bear: bool = False
    fired_a8short: bool = False
    fired_break905d: bool = False
    today_open: float | None = None
    five_day_high: float | None = None
    ma_alignment_score: int | None = None
    fired_black_dragon: bool = False
    late_subscription: bool = False
    seed_count: int = 0  # 昨天種進來的 5 分 K 根數（MA20 跨日接續用），0 = 沒種
    # 1️⃣2️⃣空（機器人 123）目前狀態：今天最高、現在是不是「衝高後收在 20MA 下、20MA 往下彎」
    day_high: float | None = None
    k12_on: bool = False
    k12_since: int | None = None
    last_close: float | None = None
    last_bar_ts: int | None = None
    last_ma20: float | None = None
    # 日K沒有昨天那根（例如信昌電 6173 日K停在 10/06）時，1️⃣2️⃣空改用昨天最後一根 5 分 K 的收盤當昨收
    k12_ref_close: float | None = None
    k12_highs: list[float] = field(default_factory=list)  # 今天每根 5 分 K 的最高（1高用）
    k12_h1: float | None = None   # 1高：破惡前的最高；None = 今天還沒有有效的破惡
    k12_h2: float | None = None   # 2：破惡之後的最高（破惡那根之後才算）


def _moving_average(closes: list[float], length: int) -> float | None:
    if len(closes) < length:
        return None
    window = closes[-length:]
    return sum(window) / length


# 「昨日」日K最多能比今天舊幾個日曆天（連假最多也就這麼長）；再舊就是資料沒跟上，不能當昨高。
MAX_PREV_BAR_AGE_DAYS = 12
# 跨日接續 5 分 K MA20 用的種子：MA20 要 20 根、斜率再多 1 根。
# 2026-11-24 使用者：20MA 轉上彎／轉下彎改照老師角度機器人——20MA 跟 3 根前比（角度由負轉正／由正轉負），不是跟前一根比
MA20_TURN_LAG = 3
SEED_BARS = 20 + MA20_TURN_LAG   # 昨天最後 23 根：今天第一根就算得出 20MA 跟 3 根前比（原本 21 根只夠跟前一根比）
# 1️⃣2️⃣空（機器人 123，2026-10-18 第一版照老師 10/14～10/16 名單反推；2026-10-20 使用者給了老師教學
# 那一頁「12空:2 不過 1高 + 破惡均下彎」，改成照三個條件到齊才列）：
#   ① 1高 ＝ 破惡前的最高（通常不是當日最高，開盤衝的那根高點不算）：取破惡那根往前 K12_PRE_BREAK_BARS 根
#      （含破惡那根）的最高點。
#   ② 破惡 ＋ 均下彎：今天 5 分 K 從 20MA 上面跌破 20MA（收盤），而且現在還收在 20MA 下、20MA 往下彎
#      （20MA 連前幾天一起算）；站回 20MA 上，這次破惡就作廢，之後再跌破才算新的一次。
#   ③ 反彈 2 不過 1高：破惡之後每根的最高點都沒過 1高；過了 1高就不打（拿掉），要再跌破重新算。
# 另外保留第一版反推出來的「今天最高曾衝高 K12_MIN_RUSH_PCT% 以上」（教學頁沒寫、老師名單看起來有）。
K12_MIN_RUSH_PCT = 2.75   # 2026-11-09 老師 13:30 列了佳大（今天最高只到 +2.79%）→ 3.0 降到 2.75
K12_PRE_BREAK_BARS = 12
# 2026-10-29 使用者給了老師今天 09:05～13:30 的 18 份 1️⃣2️⃣空名單校對：我們多列的那些股票（旺宏、光聖、IET-KY、環宇-KY、愛普*、台光電…）
# 前一個交易日收盤的均線分數（官網 15 分）幾乎都 ≤6，老師列的 117 筆全部 ≥7（跟他刀功課的「均線≥7」同一個門檻）；
# 加上這條以後我們多列的從 217 筆掉到 80 筆、老師列的一筆都沒掉。分數算不出來（黑龍表沒有那檔）就不擋。前端用 scoreY 篩。
K12_MIN_PRIOR_SCORE = 7
_market_prev_cache: dict[str, str | None] = {}


def _market_previous_trade_date(trade_date: str) -> str | None:
    if trade_date not in _market_prev_cache:
        try:
            value = latest_daily_trade_date_before(trade_date)
        except Exception:  # noqa: BLE001
            value = None
        _market_prev_cache.clear()
        _market_prev_cache[trade_date] = value
    return _market_prev_cache[trade_date]


def previous_day_bars(code: str, trade_date: str) -> list[dict[str, Any]]:
    """trade_date 之前的日K（最多 5 根、舊到新）。最後一根一定要是市場上一個交易日的那根：
    2026-09-23 的 6218（上櫃）就是因為櫃買來源從 Railway 出去被擋、日K停在更早的日子，
    拿更早那天的高點當「昨日高」，09:10 明明沒過昨高卻發了 1+2多。日K沒跟上就當作沒有昨日資料，
    寧可少發也不要發錯。"""
    try:
        bars = load_daily_bars(code, limit=6)
    except Exception:  # noqa: BLE001
        return []
    prior = [b for b in bars if str(b.get("ts", ""))[:10] < trade_date]
    if not prior:
        return []
    last_date = str(prior[-1].get("ts", ""))[:10]
    if last_date:
        market_prev = _market_previous_trade_date(trade_date)
        if market_prev and last_date < market_prev:
            return []
        try:
            age_days = (date.fromisoformat(trade_date[:10]) - date.fromisoformat(last_date)).days
        except ValueError:
            age_days = 0
        if age_days > MAX_PREV_BAR_AGE_DAYS:
            return []
    return prior[-5:]


def previous_day_bars_5m(
    code: str, trade_date: str, seed_bars: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """trade_date 之前、最後 SEED_BARS 根 5 分 K（舊到新、只留 ts/close/low），給 MA20 跨日接續用。
    seed_bars 有給就直接用（收盤後回補用 Shioaji kbars 拿到的前幾天 bars），沒有就從本機 bars_5m 撈。
    最後一根一定要是市場上一個交易日的（日K知道上一個交易日的話），太舊就當沒有：
    寧可 MA20 晚一點才算得出來，也不要拿上週的 K 棒接到今天後面。"""
    bars = list(seed_bars or [])
    if not bars:
        try:
            bars = load_stock_bars_5m_before(code, trade_date, SEED_BARS)
        except Exception:  # noqa: BLE001
            logger.warning("撈昨天5分K種子失敗 code=%s", code, exc_info=True)
            return []
    prior: list[dict[str, Any]] = []
    for bar in bars:
        try:
            ts = int(bar["ts"])
            close = float(bar["close"])
            low = float(bar["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if close <= 0 or taipei_trade_date(ts) >= trade_date:
            continue
        prior.append({"ts": ts, "close": close, "low": low})
    prior.sort(key=lambda b: b["ts"])
    prior = prior[-SEED_BARS:]
    if not prior:
        return []
    last_date = taipei_trade_date(prior[-1]["ts"])
    market_prev = _market_previous_trade_date(trade_date)
    if market_prev and last_date < market_prev:
        return []
    try:
        age_days = (date.fromisoformat(trade_date[:10]) - date.fromisoformat(last_date)).days
    except ValueError:
        age_days = 0
    if age_days > MAX_PREV_BAR_AGE_DAYS:
        return []
    return prior


def _sync_ma_state(state: _KlineState) -> None:
    """靜默更新 MA 衍生的「目前狀態」（不發訊號）：MA20 值與斜率、收盤在 20MA 上或下、
    五二零多／空。種子種進來時、以及有種子的當天第一根都會呼叫，讓第二根起偵測到的
    跨越／轉彎是相對於昨天連續下來的真實狀態，而不是相對於「今天才開始算」的假 MA。"""
    if not state.closes:
        return
    close = state.closes[-1]
    ma5 = _moving_average(state.closes, 5)
    ma20 = _moving_average(state.closes, 20)
    if ma20 is None:
        return
    ma20_lag = _moving_average(state.closes[:-MA20_TURN_LAG], 20)   # 3 根前的 20MA（轉彎照老師角度：跟 3 根前比）
    if ma20_lag is not None and ma20 != ma20_lag:
        state.ma20_slope = "up" if ma20 > ma20_lag else "down"
    state.prev_ma20 = ma20
    state.above_20ma = close > ma20
    if ma5 is not None:
        state.in_520_multi = close > ma5 and close > ma20
        state.in_520_short = close < ma5 and close < ma20


# 即時路徑每根走完的 5 分 K 先排隊，累積到一定數量或隔一段時間再一次寫進 bars_5m：
# 一百多檔同時走完一根 K，不要在 tick 執行緒上每檔各開一次交易。
PERSIST_FLUSH_SECONDS = 30.0
PERSIST_FLUSH_MAX_BARS = 300
_pending_bars_5m: dict[str, list[dict[str, Any]]] = {}
_pending_bars_count = 0
_pending_bars_lock = threading.Lock()
_pending_last_flush = time.monotonic()
_last_reset_trade_date: str | None = None


def queue_bar_5m(code: str, bar: dict[str, Any]) -> None:
    global _pending_bars_count
    with _pending_bars_lock:
        _pending_bars_5m.setdefault(code, []).append(bar)
        _pending_bars_count += 1


def flush_pending_bars_5m(*, force: bool = False) -> int:
    """把排隊中的 5 分 K 寫進 bars_5m；回傳寫了幾根。"""
    global _pending_bars_count, _pending_last_flush
    with _pending_bars_lock:
        due = force or _pending_bars_count >= PERSIST_FLUSH_MAX_BARS or (
            _pending_bars_count > 0 and time.monotonic() - _pending_last_flush >= PERSIST_FLUSH_SECONDS
        )
        if not due:
            return 0
        batch = dict(_pending_bars_5m)
        _pending_bars_5m.clear()
        _pending_bars_count = 0
        _pending_last_flush = time.monotonic()
    if not batch:
        return 0
    try:
        return save_stock_bars_5m_many(batch)
    except Exception:  # noqa: BLE001
        logger.exception("五分鐘K寫入bars_5m失敗 codes=%d", len(batch))
        return 0


# ---- 1️⃣2️⃣空名單的備份（2026-10-29 使用者：收盤後 123 的資料不見了——要留著，到隔天開盤之後才消失）----
# 引擎的狀態在記憶體裡，程式重開（部署、當機）就沒了；收盤後又沒有新的 5 分 K 進來把狀態補回來，名單就一直空到收盤回補跑完。
# 每次有人打 /api/hub/kill12 而且引擎有今天的狀態，就把這份名單存進資料庫（內容有變、距上次存 ≥20 秒）；
# 引擎沒有狀態（剛重開）時回最後一份備份（restored＝True），直到引擎有更新的交易日（隔天開盤第一根 5 分 K）才換掉。
_k12_save_lock = threading.Lock()
_k12_last_save: dict[str, Any] = {"sig": None, "at": 0.0}
K12_SAVE_MIN_SECONDS = 20.0
K12_KEEP_DAYS = 5
# 重開後引擎最新那根 5 分K 收完（lastBarTs＝那根的結束時間）再過這麼久才算「引擎比備份新」（2026-12-17 審查）：
# 第一檔收完那根時其他檔的同一根還在陸續收（market_data_hub BAR_FLUSH_GRACE_MS 4 秒＋輪詢 2 秒），
# 這時候回引擎的會是很短的名單，worker 快取 10 秒、功課 5 分鐘紀錄又只留第一份（INSERT OR IGNORE），會變成那一格的永久紀錄
K12_BAR_SETTLE_MS = 15_000


def _k12_schema(connection) -> None:
    connection.execute("CREATE TABLE IF NOT EXISTS kill12_snapshot (trade_date TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL)")


def save_k12_snapshot(snapshot: dict[str, Any]) -> bool:
    """存一份（同一交易日覆蓋）；內容沒變或離上次存不到 20 秒就不寫。回 True＝有寫。"""
    import json

    trade_date = snapshot.get("tradeDate")
    if not trade_date or not snapshot.get("tracked") or not is_trading_day(trade_date):
        return False
    sig = (trade_date, snapshot.get("lastBarTs"), tuple((x["code"], x.get("high1"), x.get("high2")) for x in snapshot.get("items", [])))
    with _k12_save_lock:
        now = time.time()
        if _k12_last_save["sig"] == sig or now - float(_k12_last_save["at"]) < K12_SAVE_MIN_SECONDS:
            return False
        _k12_last_save.update({"sig": sig, "at": now})
    try:
        with get_connection() as connection:
            _k12_schema(connection)
            connection.execute(
                "INSERT INTO kill12_snapshot (trade_date, payload, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(trade_date) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
                (trade_date, json.dumps(snapshot, ensure_ascii=False), time.strftime("%Y-%m-%dT%H:%M:%S")),
            )
            old = connection.execute("SELECT trade_date FROM kill12_snapshot ORDER BY trade_date DESC LIMIT -1 OFFSET ?", (K12_KEEP_DAYS,)).fetchall()
            for r in old:
                connection.execute("DELETE FROM kill12_snapshot WHERE trade_date = ?", (r["trade_date"],))
        return True
    except Exception:  # noqa: BLE001
        logger.warning("12空名單備份失敗", exc_info=True)
        return False


def load_k12_snapshot() -> dict[str, Any] | None:
    """最後一份備份（最新交易日）；沒有就 None。休市日存到的（2026-12-25 那份是空的）不算。"""
    import json

    try:
        with get_connection() as connection:
            _k12_schema(connection)
            rows = connection.execute("SELECT trade_date, payload FROM kill12_snapshot ORDER BY trade_date DESC LIMIT 15").fetchall()
        return next((json.loads(r["payload"]) for r in rows if is_trading_day(r["trade_date"])), None)
    except Exception:  # noqa: BLE001
        logger.warning("讀 12空名單備份失敗", exc_info=True)
        return None


def k12_snapshot_with_backup(monitor: "IntradayKlineSignalMonitor", now_ms: int | None = None) -> dict[str, Any]:
    """端點用：引擎有狀態就回現在的（順便備份）；引擎是空的（剛重開）或只有更舊的交易日，回備份的（restored＝True）。
    同一個交易日的備份只在引擎還沒有比備份新、而且已經收齊（收完過 K12_BAR_SETTLE_MS）的 5 分K 時給。"""
    snap = monitor.k12_snapshot()
    stored = load_k12_snapshot()
    if stored and snap.get("tradeDate") and not is_trading_day(snap["tradeDate"]):   # 休市日手動重算過：引擎是空的那一天，照樣給備份
        return {**stored, "restored": True}
    # 剛重開、引擎還在回補（追蹤的檔數還沒到備份那時候的數字）：先給備份，也不拿這份不完整的蓋掉備份
    # （2026-10-29 部署後重開：引擎先追到 40 檔、名單 0 筆，原本會把備份的 36 筆蓋掉、畫面變空）
    # 2026-12-17 對老師 123：盤中 10:25、11:53 部署重開後，引擎追的檔數一直沒回到備份那時候的數字，
    # kill12 整天回 10:25 的備份（restored），123 停在 10:25、老師 8 檔我們 0 檔。
    # 改成只在引擎還沒有比備份新的 5 分K 時給備份；引擎一有更新、而且收齊了的 K 棒就回引擎的（並存成新的備份）。
    if stored and snap.get("tradeDate") and snap.get("tradeDate") == stored.get("tradeDate") and int(stored.get("tracked") or 0) > int(snap.get("tracked") or 0):
        live_ts, stored_ts = int(snap.get("lastBarTs") or 0), int(stored.get("lastBarTs") or 0)
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        engine_has_settled_newer_bar = live_ts > stored_ts and now_ms - live_ts >= K12_BAR_SETTLE_MS
        if not engine_has_settled_newer_bar:
            return {**stored, "restored": True}
    if snap.get("tracked") and snap.get("tradeDate") and (not stored or str(snap["tradeDate"]) >= str(stored.get("tradeDate") or "")):
        save_k12_snapshot(snap)
        return snap
    if stored and str(stored.get("tradeDate") or "") > str(snap.get("tradeDate") or ""):
        return {**stored, "restored": True}
    return snap


class IntradayKlineSignalMonitor:
    def __init__(self) -> None:
        self._states: dict[str, _KlineState] = {}
        self._lock = threading.Lock()

    def _build_fresh_state(
        self, code: str, trade_date: str, seed_bars: list[dict[str, Any]] | None = None,
    ) -> _KlineState:
        """建一個全新、獨立的當日狀態（不寫進 self._states）：_reset_for_new_day 用它建立正式
        的每日狀態，跟正式路徑共用同一份建構邏輯，不會各自維護一份容易兜不起來的複本。"""
        state = _KlineState(trade_date=trade_date)
        prior = previous_day_bars(code, trade_date)
        if prior:
            state.prev_close = float(prior[-1]["close"])
            state.prev_high = float(prior[-1]["high"])
            if prior[-1].get("low") is not None:
                state.prev_low = float(prior[-1]["low"])
            state.limit_up = limit_up_price(state.prev_close)
            state.limit_down = limit_down_price(state.prev_close)
        if len(prior) >= 5:
            state.five_day_high = max(float(b["high"]) for b in prior[-5:])
        try:
            state.ma_alignment_score = compute_ma_alignment_score(code)
        except Exception:  # noqa: BLE001
            state.ma_alignment_score = None
        seeds = previous_day_bars_5m(code, trade_date, seed_bars)
        if seeds:
            # 昨天最後幾根 5 分 K 先放進 closes/lows（今天的 K 棒接在後面），MA20 從今天
            # 第一根起就是跨日連續的看盤軟體算法；種子本身不發任何訊號。
            state.closes = [b["close"] for b in seeds]
            state.lows = [b["low"] for b in seeds]
            state.seed_count = len(seeds)
            state.prev_ma20 = _moving_average(state.closes[:-1], 20)
            _sync_ma_state(state)
            if state.prev_close is None:
                state.k12_ref_close = seeds[-1]["close"]
        return state

    def _reset_for_new_day(
        self, code: str, trade_date: str, seed_bars: list[dict[str, Any]] | None = None,
    ) -> _KlineState:
        state = self._build_fresh_state(code, trade_date, seed_bars)
        self._states[code] = state
        return state

    def _warm_start_from_stored_bars(self, code: str, state: _KlineState, bar: dict[str, Any], trade_date: str) -> bool:
        """2026-10-05：盤中重新部署（程式重開）後，每檔第一根收到的已經不是 905K，以前直接標成晚訂閱，
        當天 905／創高黑龍這些要靠開盤基準的訊號整天都不會再偵測。本機 bars_5m 有今天從 09:00 起連續、
        而且剛好接到這一根前面的 K 棒時，先把它們安靜地重播一遍把狀態補回來（不發訊號、不存——那段時間的
        訊號重開前已經存過，漏掉的收盤後校正會照本機 K 棒重算補齊）；不連續就照舊當晚訂閱。
        2026-12-17：09:00 那根要在，之後每個缺口（重開那段停機＋重新連線、同一天前一次重開留下的洞、冷門股沒成交的 5 分鐘）
        最多缺 WARM_START_MAX_GAP_BARS 根照樣重播，缺的那幾根就跳過（跟程式沒重開、中間幾根沒收到 tick 時引擎照常接下去一樣）。
        只讀本機 bars_5m，不打永豐。
        回 True＝補了狀態、而且重開那段有缺根：缺的那幾根裡真的發生的訊號會在這一根才被偵測到（時間、價格都錯），
        呼叫的人這一根不發訊號（寧可當天沒訊號、也不要給錯的；收盤後校正照本機 K 棒重算補齊）。"""
        try:
            earlier = [b for b in load_stock_bars_5m_on(code, trade_date) if int(b["ts"]) < int(bar["ts"])]
        except Exception:  # noqa: BLE001
            logger.warning("重開後補今天狀態失敗 code=%s", code, exc_info=True)
            return False
        if not _bridgeable_from_open(earlier, WARM_START_MAX_GAP_BARS):
            return False
        restart_missing = _missing_bars_between(int(earlier[-1]["ts"]), int(bar["ts"]))
        if restart_missing is None or restart_missing > WARM_START_MAX_GAP_BARS:
            return False
        for earlier_bar in earlier:
            earlier_close_ts = int(earlier_bar["ts"]) + BAR_INTERVAL_5M_MS
            self._process_bar(code, state, earlier_bar, earlier_close_ts, trade_date, taipei_minute_of_day(earlier_close_ts))
        return restart_missing > 0

    def reset_for_backfill(
        self, code: str, trade_date: str, seed_bars: list[dict[str, Any]] | None = None,
    ) -> None:
        """歷史回補用：強制重建這檔股票在trade_date當天的狀態，避免重複
        呼叫回補（例如重試）時，因為state.trade_date沒變而誤判成「同一天
        繼續累積」，導致bar_count/closes等狀態疊加成兩天份、算出錯誤結果。
        每次回補一檔股票的完整當日bars之前，都要先呼叫這個。"""
        code = str(code).strip().upper()
        with self._lock:
            self._reset_for_new_day(code, trade_date, seed_bars)

    def on_bar_completed(
        self, code: str, bar: dict[str, Any], *, persist: bool = True,
    ) -> list[dict[str, Any]]:
        """persist=True（即時路徑）會把這根 K 排進 bars_5m 寫入佇列，當明天 MA20 的種子；
        收盤後回補自己整批存檔，傳 persist=False。"""
        global _last_reset_trade_date
        code = str(code).strip().upper()
        close_ts = int(bar["ts"]) + BAR_INTERVAL_5M_MS
        trade_date = taipei_trade_date(close_ts)
        minute_of_day = taipei_minute_of_day(close_ts)

        if persist and trade_date != _last_reset_trade_date:
            # 新的一天第一根（整個程序一天一次）：昨天收盤前還排隊中的 K 棒先寫進去，
            # 接下來每檔重置時撈種子才撈得到。
            _last_reset_trade_date = trade_date
            flush_pending_bars_5m(force=True)

        with self._lock:
            state = self._states.get(code)
            bridged_gap = False
            if state is None or state.trade_date != trade_date:
                state = self._reset_for_new_day(code, trade_date)
                if persist and minute_of_day > FIRST_BAR_MAX_CLOSE_MINUTE:
                    bridged_gap = self._warm_start_from_stored_bars(code, state, bar, trade_date)
            signals = self._process_bar(code, state, bar, close_ts, trade_date, minute_of_day)
            if bridged_gap:
                # 重開缺了幾根後的第一根：狀態照更新（12空、一天一次的旗標），訊號不發不存（可能是缺的那幾根裡發生的）
                signals = []

        if persist:
            queue_bar_5m(code, bar)
            flush_pending_bars_5m()

        if signals:
            try:
                save_intraday_signals(signals)
            except Exception:  # noqa: BLE001
                logger.exception("五分鐘K訊號保存失敗 code=%s", code)
        return signals

    def _process_bar(
        self,
        code: str,
        state: _KlineState,
        bar: dict[str, Any],
        close_ts: int,
        trade_date: str,
        minute_of_day: int,
    ) -> list[dict[str, Any]]:
        close = float(bar["close"])
        high = float(bar["high"])
        low = float(bar["low"])

        if state.limit_hit or (
            (state.limit_up is not None and close >= state.limit_up - _LIMIT_EPS)
            or (state.limit_down is not None and close <= state.limit_down + _LIMIT_EPS)
        ):
            # 漲停/跌停鎖死後，連續好幾根K棒收盤價完全相同，MA5/MA20會被這些
            # 沒有實際價格發現意義的平盤K棒拖著「追上」，跨越MA只是算術上的
            # 假象，不是真正的多空轉折。當天鎖住後就不再偵測任何5分鐘K訊號。
            # 2026-11-13 例外：1️⃣2️⃣空照算。老師 11/13 13:30 的 123 列了創意、世芯-KY、誠美材、玉晶光——
            # 都是盤中有一根 5 分K收在漲停、之後打開往下殺、跌破 5 分K 20MA（20MA 下彎、反彈沒過 1高），正是 12空 的樣子；
            # 以前鎖死後連 12空 一起停，這四檔整天都抓不到。12空 要的 20MA 照看盤軟體算（漲停那幾根也算進去）。
            state.limit_hit = True
            state.closes.append(close)
            state.lows.append(low)
            self._update_k12(state, close, high, close_ts)
            return []

        state.bar_count += 1
        state.closes.append(close)
        state.lows.append(low)
        self._update_k12(state, close, high, close_ts)

        group_name, name = _group_and_name(code)
        out: list[dict[str, Any]] = []

        def emit(kind: str, label: str, note: str = "", ma20_down: bool | None = None) -> None:
            out.append({
                "tradeDate": trade_date, "ticker": code, "name": name, "groupName": group_name,
                "kind": kind, "label": label, "barTs": close_ts, "price": close,
                "note": note, "ma20Down": ma20_down,
            })

        if state.bar_count == 1:
            # 這根理論上是當天第一根905K（09:00-09:05），只用來建立基準，
            # 不偵測訊號。但即時路徑的股票訂閱是動態、有上限的，某檔股票
            # 如果比較晚才被訂閱到，這裡收到的「第一根」其實是當天較晚
            # 才完整走完的某根K棒，不是真正的09:00-09:05──用它當905高/
            # 昨日高combo的基準會產生假訊號(跟backfill_today_kline_signals
            # 文件字串描述的是同一個根因)。這裡只用bar自己的收盤時間驗證，
            # 不合理就不建立基準，讓後面所有偵測函式(都已經對905高/a8/
            # today_open是None做防呆)自然整天跳過這檔股票，
            # 寧可當天沒訊號、也不要給錯的訊號；正確結果要靠收盤後的
            # backfill_today_kline_signals用歷史kbars重建。
            if state.seed_count:
                # 有昨天的種子時，MA 衍生狀態（20MA 上下／五二零／斜率）跟著第一根靜默更新，
                # 第二根起偵測到的才是真的跨越；第一根本身照舊不發訊號。
                _sync_ma_state(state)
            if minute_of_day > FIRST_BAR_MAX_CLOSE_MINUTE:
                state.late_subscription = True
                return out
            state.bar905_high = high
            state.bar905_low = low
            state.a8 = (state.bar905_high + state.bar905_low) / 2
            state.today_open = float(bar["open"])
            if state.prev_close is not None and state.prev_close > 0:
                pct = (close / state.prev_close - 1) * 100
                state.long_ok = close > state.prev_close and pct < LONG_PRECONDITION_MAX_PCT
            # 2026-10-05 使用者：創高黑龍 9 點一開盤就開始偵測——第一根905K自己也能觸發（最高價過前5日高、
            # 收盤低於開盤＝開高走低的黑K）；其他訊號第一根照舊只建立基準。
            self._detect_black_dragon(state, close, high, taipei_minute_of_day(int(bar["ts"])), group_name, emit)
            return out

        ma5 = _moving_average(state.closes, 5)
        ma20 = _moving_average(state.closes, 20)

        self._detect_905_cross(state, close, emit)
        self._detect_prev_high_cross(state, close, emit)
        self._detect_combo12_bull(state, close, emit)
        self._detect_combo12_bear(state, close, emit)
        self._detect_20ma_cross(state, close, ma20, emit)
        self._detect_520(state, close, ma5, ma20, emit)
        self._detect_20ma_turn(state, ma20, emit)
        self._detect_a8_and_905d(state, close, minute_of_day, emit)
        bar_start_minute = taipei_minute_of_day(int(bar["ts"]))
        self._detect_black_dragon(state, close, high, bar_start_minute, group_name, emit)

        # 【5】需要ma5，跟其他偵測分開放在最後（依賴上面算好的ma5）。
        self._detect_5ma_905_cross(state, close, ma5, emit)

        return out

    def _update_k12(self, state: _KlineState, close: float, high: float, close_ts: int) -> None:
        """1️⃣2️⃣空的目前狀態（不發訊號、不存檔；機器人 123 用 k12_snapshot 讀）。"""
        state.day_high = high if state.day_high is None else max(state.day_high, high)
        state.last_close = close
        state.last_bar_ts = close_ts
        ma20 = _moving_average(state.closes, 20)
        ma20_prev = _moving_average(state.closes[:-1], 20)
        state.last_ma20 = ma20
        ref = state.prev_close or state.k12_ref_close
        rushed = bool(ref and ref > 0 and (state.day_high / ref - 1) * 100 >= K12_MIN_RUSH_PCT)
        state.k12_highs.append(high)
        index = len(state.k12_highs) - 1
        was_above = (
            len(state.closes) >= 2 and ma20_prev is not None and state.closes[-2] >= ma20_prev
        )
        if ma20 is None or close >= ma20:
            state.k12_h1 = state.k12_h2 = None                    # 站回 20MA 上：這次破惡作廢
        elif state.k12_h1 is None:
            if was_above:                                          # 從 20MA 上面收盤跌破：破惡
                state.k12_h1 = max(state.k12_highs[max(0, index - K12_PRE_BREAK_BARS + 1):])
                state.k12_h2 = None
        else:
            state.k12_h2 = high if state.k12_h2 is None else max(state.k12_h2, high)
        passed_one_high = state.k12_h2 is not None and state.k12_h1 is not None and state.k12_h2 > state.k12_h1
        if passed_one_high:
            state.k12_h1 = state.k12_h2 = None                    # 2 過了 1高：不打，要再跌破才重新算
        on = bool(
            rushed and state.k12_h1 is not None and ma20 is not None and ma20_prev is not None
            and close < ma20 and ma20 < ma20_prev
        )
        if on and not state.k12_on:
            state.k12_since = close_ts
        if not on:
            state.k12_since = None
        state.k12_on = on

    @staticmethod
    def _prior_scores(codes: list[str], trade_date: str | None) -> dict[str, int]:
        """{代號: trade_date 前一個交易日收盤的均線分數（黑龍表 score2）}；黑龍表讀不到就空的（前端不擋）。"""
        if not codes or not trade_date:
            return {}
        try:
            with get_connection() as connection:
                row = connection.execute("SELECT MAX(trade_date) AS d FROM heilong_daily WHERE trade_date < ? AND score2 IS NOT NULL", (trade_date,)).fetchone()
                prior = row["d"] if row else None
                if not prior:
                    return {}
                rows = connection.execute(
                    f"SELECT stock_code, score2 FROM heilong_daily WHERE trade_date = ? AND score2 IS NOT NULL AND stock_code IN ({','.join('?' for _ in codes)})",
                    (prior, *codes),
                ).fetchall()
            return {str(r["stock_code"]).strip().upper(): int(r["score2"]) for r in rows}
        except Exception:  # noqa: BLE001
            logger.warning("12空讀前一天均線分數失敗", exc_info=True)
            return {}

    @staticmethod
    def _prior_scores2(codes: list[str], trade_date: str | None) -> dict[str, int]:
        """{代號: trade_date 前兩個交易日收盤的均線分數}。2026-10-30 老師 12:50、13:25 兩份 123 都列了倍力（前一天 10/29 分數 4、前兩天 10/28 分數 9），
        所以前端的「均線分數 ≥7」改成前一天或前兩天任一天 ≥7 就算（前一天分數 scoreY、前兩天 scoreY2）。"""
        if not codes or not trade_date:
            return {}
        try:
            with get_connection() as connection:
                days = connection.execute(
                    "SELECT DISTINCT trade_date AS d FROM heilong_daily WHERE trade_date < ? AND score2 IS NOT NULL ORDER BY trade_date DESC LIMIT 2",
                    (trade_date,),
                ).fetchall()
                if len(days) < 2:
                    return {}
                prior2 = days[1]["d"]
                rows = connection.execute(
                    f"SELECT stock_code, score2 FROM heilong_daily WHERE trade_date = ? AND score2 IS NOT NULL AND stock_code IN ({','.join('?' for _ in codes)})",
                    (prior2, *codes),
                ).fetchall()
            return {str(r["stock_code"]).strip().upper(): int(r["score2"]) for r in rows}
        except Exception:  # noqa: BLE001
            logger.warning("12空讀前兩天均線分數失敗", exc_info=True)
            return {}

    def k12_snapshot(self) -> dict[str, Any]:
        """現在符合 1️⃣2️⃣空 的股票（最新交易日）。"""
        with self._lock:
            states = list(self._states.items())
        dates = [st.trade_date for _code, st in states if st.trade_date]
        trade_date = max(dates) if dates else None
        items = []
        tracked = 0
        last_ts = None
        for code, st in states:
            if st.trade_date != trade_date:
                continue
            tracked += 1
            if st.last_bar_ts and (last_ts is None or st.last_bar_ts > last_ts):
                last_ts = st.last_bar_ts
            ref = st.prev_close or st.k12_ref_close
            if not st.k12_on or not ref:
                continue
            group_name, name = _group_and_name(code)
            items.append({
                "code": code, "name": name, "groupName": group_name,
                "close": st.last_close, "prevClose": ref,
                "pct": round((st.last_close / ref - 1) * 100, 2) if st.last_close else None,
                "dayHighPct": round((st.day_high / ref - 1) * 100, 2) if st.day_high else None,
                "ma20": round(st.last_ma20, 4) if st.last_ma20 is not None else None,
                "high1": st.k12_h1, "high2": st.k12_h2,
                "since": st.k12_since,
            })
        items.sort(key=lambda x: x["code"])
        scores = self._prior_scores([x["code"] for x in items], trade_date)
        scores2 = self._prior_scores2([x["code"] for x in items], trade_date)
        for x in items:
            x["scoreY"] = scores.get(x["code"])
            x["scoreY2"] = scores2.get(x["code"])
        return {
            "status": "ok", "tradeDate": trade_date, "lastBarTs": last_ts, "tracked": tracked,
            "rushPct": K12_MIN_RUSH_PCT, "minScore": K12_MIN_PRIOR_SCORE, "items": items,
        }

    def _detect_5ma_905_cross(self, state: _KlineState, close: float, ma5: float | None, emit) -> None:
        if state.bar905_high is None:
            return
        if state.above_905_5ma and close <= state.bar905_high:
            state.above_905_5ma = False
        if (
            state.long_ok and ma5 is not None and close > state.bar905_high
            and close > ma5 and not state.above_905_5ma
        ):
            state.count_905 += 1
            state.above_905_5ma = True
            emit("crossUp905", "第%d次站上5MA過905高" % state.count_905, f"第{state.count_905}次")

    def _detect_905_cross(self, state: _KlineState, close: float, emit) -> None:
        if state.bar905_high is None or state.fired_first_905:
            return
        if close > state.bar905_high:
            state.fired_first_905 = True
            emit("firstCross905High", "首次過905高")

    def _detect_prev_high_cross(self, state: _KlineState, close: float, emit) -> None:
        if state.prev_high is None:
            return
        if state.above_prev_high and close <= state.prev_high:
            state.above_prev_high = False
        if close > state.prev_high and not state.above_prev_high:
            state.count_prev_high += 1
            state.above_prev_high = True
            emit("crossUpPrevHigh", "第%d次站上昨日高" % state.count_prev_high, f"第{state.count_prev_high}次")

    def _detect_combo12_bull(self, state: _KlineState, close: float, emit) -> None:
        # 「1+2多」＝5分K收盤同時站上905高(條件1)跟昨日高(條件2)；不受長多
        # 前置條件限制（跟⑨/㊇一樣），一天只發一次，沒有10:30這種時間限制
        # （使用者說明：實務上大部分會在10:30前出現，但不是規則本身要求的）。
        if state.fired_combo12_bull or state.bar905_high is None or state.prev_high is None:
            return
        if close > state.bar905_high and close > state.prev_high:
            state.fired_combo12_bull = True
            emit("combo12Bull", "1+2多")

    def _detect_combo12_bear(self, state: _KlineState, close: float, emit) -> None:
        # 「1+2空」＝1+2多倒過來（2026-11-26 使用者：1+2 跌破廣播）：5分K收盤同時跌破905低
        # （開盤第一根5分K的最低）跟昨日低，一天只發一次；跟1+2多一樣不受長多前置條件、沒有時間限制。
        if state.fired_combo12_bear or state.bar905_low is None or state.prev_low is None:
            return
        if close < state.bar905_low and close < state.prev_low:
            state.fired_combo12_bear = True
            emit("combo12Bear", "1+2空")

    def _detect_20ma_cross(self, state: _KlineState, close: float, ma20: float | None, emit) -> None:
        if ma20 is None:
            return
        is_above = close > ma20
        if state.above_20ma is None:
            state.above_20ma = is_above
            return
        if not state.above_20ma and is_above:
            if state.long_ok:
                state.count_20up += 1
                emit("crossUp20ma", "第%d次站上20MA" % state.count_20up, f"第{state.count_20up}次")
                if not state.fired_first_20up:
                    state.fired_first_20up = True
                    emit("firstCrossUp20ma", "首次站上20MA")
        elif state.above_20ma and not is_above:
            state.count_20down += 1
            emit("crossDown20ma", "第%d次跌破20MA" % state.count_20down, f"第{state.count_20down}次")
            if not state.fired_first_20down:
                state.fired_first_20down = True
                emit("firstCrossDown20ma", "首次跌破20MA")
        state.above_20ma = is_above

    def _detect_520(self, state: _KlineState, close: float, ma5: float | None, ma20: float | None, emit) -> None:
        if ma5 is None or ma20 is None:
            return
        is_multi = close > ma5 and close > ma20
        if is_multi and not state.in_520_multi:
            emit("ma520Up", "五二零上")
        state.in_520_multi = is_multi
        is_short = close < ma5 and close < ma20
        if is_short and not state.in_520_short:
            emit("ma520Down", "五二零下")
        state.in_520_short = is_short

    def _detect_20ma_turn(self, state: _KlineState, ma20: float | None, emit) -> None:
        """20MA 轉上彎／轉下彎：照老師角度機器人，20MA 跟 3 根前比（MA20_TURN_LAG）——比 3 根前高＝上彎、低＝下彎、一樣照舊；
        方向換邊才發（角度由負轉正＝轉上彎、由正轉負＝轉下彎）。原本跟前一根比，走平時一直來回轉，一天轉很多次。"""
        if ma20 is None:
            return
        ma20_lag = _moving_average(state.closes[:-MA20_TURN_LAG], 20)
        if ma20_lag is not None:
            if ma20 > ma20_lag:
                new_slope = "up"
            elif ma20 < ma20_lag:
                new_slope = "down"
            else:
                new_slope = state.ma20_slope
            if state.ma20_slope is not None and new_slope in ("up", "down") and new_slope != state.ma20_slope:
                if new_slope == "up":
                    emit("ma20turnUp", "20MA轉上彎")
                else:
                    emit("ma20turnDown", "20MA轉下彎")
            state.ma20_slope = new_slope
        state.prev_ma20 = ma20

    def _detect_a8_and_905d(self, state: _KlineState, close: float, minute_of_day: int, emit) -> None:
        if minute_of_day >= CUTOFF_MINUTE:
            return
        if not state.fired_a8short and state.a8 is not None and close < state.a8:
            state.fired_a8short = True
            emit("a8short", "A8空")
        if not state.fired_break905d and state.bar905_low is not None and close < state.bar905_low:
            state.fired_break905d = True
            emit("break905d", "破905D")

    def _detect_black_dragon(
        self, state: _KlineState, close: float, high: float, bar_start_minute: int, group_name: str, emit
    ) -> None:
        """創高黑龍(盤中版)：09:00開盤~13:30(用「這根5分K自己的起始時間」判斷；
        2026-10-05 使用者：以前限定11:00後，現在一開盤就算，第一根905K也算)，
        同一根5分K自己的最高價突破前5個完整交易日最高價(平高不算)、該根
        收盤<今日09:00開盤價、六均線(5/10/20/60/120/240)排列分數≥10
        (滿分15)，一天一次。股票要屬於HanStock正式主族群範圍(group_name
        非空)。"""
        if state.fired_black_dragon:
            return
        if not (BLACK_DRAGON_START_MINUTE <= bar_start_minute <= BLACK_DRAGON_END_MINUTE):
            return
        if not group_name:
            return
        if (
            state.today_open is None or state.five_day_high is None
            or state.ma_alignment_score is None or state.ma_alignment_score < BLACK_DRAGON_MIN_MA_SCORE
        ):
            return
        if high > state.five_day_high and close < state.today_open:
            emit("blackDragon", "創高黑龍")
            state.fired_black_dragon = True


_monitor: IntradayKlineSignalMonitor | None = None
_monitor_lock = threading.Lock()


def get_intraday_kline_signal_monitor() -> IntradayKlineSignalMonitor:
    global _monitor
    if _monitor is None:
        with _monitor_lock:
            if _monitor is None:
                _monitor = IntradayKlineSignalMonitor()
    return _monitor


def _correction_priority(code: str, trade_date: str, base_codes: set[str]) -> str:
    """收盤後校正重抓這檔要用哪一份永豐額度（2026-12-11 例行檢查）。

    只有「一般族群股、而且當天根數不齊」（以前就會重抓的那種）用 backfill（可以用到收盤後校正保留的額度）。
    新加進來的逐筆股、或根數齊了只是價格跟官方日K對不上的（新的檢查，12/11 那種一次幾百檔），用 interactive_strict：
    剩不到保留額度（HANSTOCK_HISTORY_INTERACTIVE_RESERVE_MB）、或量不到剩多少，就改走 FinMind／Yahoo，不會把最後那點額度燒光。"""
    if code not in base_codes:
        return "interactive_strict"
    try:
        report = bars_5m_coverage_report(code, trade_date)
    except Exception:  # noqa: BLE001
        return "backfill"
    return "backfill" if not report.get("structureOk") else "interactive_strict"


def backfill_today_kline_signals(
    *, service: Any = None, hub: Any = None, trade_date: str | None = None, delay: float = 0.3,
    local_only: bool = False,
) -> dict[str, Any]:
    """一次性回補：用Shioaji歷史kbars重播trade_date當天已經走完的5分K，
    補回「偵測引擎當天收盤後才上線」這段時間本來會漏掉的訊號。

    回補範圍是STOCK_GROUPS全部股票（前端K線圖搜尋得到的完整清單，
    約660多檔）。原本只挑main_force_bars今天剛好有資料的股票，覆蓋率
    不夠：主力副圖收集器今天沒追蹤到的股票會整檔被跳過（即使它明顯
    有觸發訊號的走勢），跟使用者任意打開一檔股票圖表就期待看到訊號的
    需求不符。

    重播前會先刪掉這檔股票trade_date當天既有的K線訊號紀錄（只刪這個
    家族，不影響大單/四項精選等其他家族），再用歷史kbars重新算過、
    整批寫入。這是刻意設計成「覆蓋」而不是單純「跳過重複」：即時路徑
    的股票訂閱是動態、有上限的（一次最多190檔），某檔股票如果比較晚
    才被訂閱到，它在即時路徑上第一次真正開始被偵測的那根bar會被誤判
    成「當天第一根905K」，導致當天最早的訊號時間算錯、被存成一個偏晚
    的錯誤時間。歷史kbars不受即時訂閱時機影響，永遠看得到當天完整的
    09:00起走勢，用它重算才是準的；只有ONCE_PER_DAY_KINDS去重、不覆蓋
    的話，這筆錯的舊紀錄會一直卡住，回補等於白做。只有當這次確實抓到
    今天的bars時才會刪除重寫，避免用一次抓資料失敗/沒資料的結果把既有
    正確資料整個清空又補不回來。

    524檔逐檔打歷史kbars很吃永豐的歷史流量額度（2026-09-23實測一天500MB額度
    在收盤前就會用完），使用者要求降低「全市場都掃一遍」的頻率。頻率本身沒得降
    ——每天都要跑，訊號才不會整天停在錯的基準；能降的是規模：這裡先看
    bars_5m_coverage_complete，這檔今天從開盤到收盤最後一根都連續追到了（即時
    路徑沒有晚訂閱、沒有缺根）就直接跳過，不打任何外部API；只有真的有缺口
    （晚訂閱、中途斷線、完全沒追蹤到）的股票才重抓歷史kbars。大多數股票多數
    交易日即時路徑其實整天都追得到，實際會重抓的通常是一小部分。"""
    from datetime import datetime

    from otc_index import TW_TZ
    from stock_history_service import get_stock_history_bars_5m

    if not trade_date:   # 休市日＝最近一個交易日（不然整批洗成空的，還白問一次歷史資料）
        now = datetime.now(TW_TZ)
        trade_date = (now.date() if is_trading_day(now) else previous_trading_day(now)).isoformat()
    # 只重算 55 個一般族群的股票（2026-09-24 使用者：不在族群裡的不要掃，浪費 Shioaji 歷史額度）
    base_codes = sorted({
        str(code).strip().upper()
        for name, stocks in STOCK_GROUPS.items() if name not in SPECIAL_GROUP_NAMES
        for code, _ in stocks
    })
    # 2026-12-11 例行檢查：台積電只在「股期標的」、不在一般族群，收盤後校正從來沒重算過它的 5 分K（每天少 13:25 那根）；
    # 「其他」那組、XQ 細產業新增的逐筆股（tick_scan_codes 多出來的 227 檔）也一樣。這些排在族群股後面，
    # 而且一律用 interactive 額度（剩不到保留額度就走 Yahoo 備援），不吃收盤後校正保留給族群股的那份。
    # 這些只修 K 棒、不重算 K 線訊號：即時路徑也只掃族群股（market_data_hub industry_group_codes），
    # 不然收盤後 20MA 轉折、盤中選股會冒出一堆不在族群裡的股票。盤中 local_only 只重播族群股。
    base_set = set(base_codes)
    extra_codes = [] if local_only else sorted({str(code).strip().upper() for code in tick_scan_codes()} - base_set)
    codes = base_codes + extra_codes
    monitor = get_intraday_kline_signal_monitor()
    processed = 0
    codes_interactive = 0
    bars_replayed = 0
    signals_emitted = 0
    bars_stored = 0
    codes_skipped_complete = 0
    codes_skipped_gap = 0
    black_dragon: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    flush_pending_bars_5m(force=True)

    def replay(code: str, todays_bars: list[dict[str, Any]], seed_bars: list[dict[str, Any]] | None = None) -> None:
        nonlocal bars_replayed, signals_emitted
        delete_kline_signals_for_ticker(trade_date, code)
        monitor.reset_for_backfill(code, trade_date, seed_bars=seed_bars)
        for one in todays_bars:
            emitted = monitor.on_bar_completed(code, one, persist=False)
            bars_replayed += 1
            signals_emitted += len(emitted)
            black_dragon.extend({"code": code, "name": s.get("name"), "barTs": s.get("barTs")}
                                for s in emitted if s.get("kind") == "blackDragon")

    for code in codes:
        try:
            if local_only:
                # 2026-10-05 使用者：創高黑龍改成 09:00 起算，今天 9 點到現在的要馬上補，不等收盤後校正。
                # 盤中只用本機已經存好的今天 5 分K（從 09:00 起連續、沒缺根的才重播），不打永豐歷史 API、
                # 不吃額度；重播完這檔的即時狀態也跟著補齊（重新部署後歸零的開盤基準回來了）。
                local_bars = load_stock_bars_5m_on(code, trade_date)
                if _contiguous_from_open(local_bars):
                    replay(code, local_bars)
                else:
                    codes_skipped_gap += 1
                processed += 1
                continue
            if bars_5m_coverage_complete(code, trade_date):
                # 即時路徑今天從開盤到收盤最後一根都連續追到了（沒有晚訂閱、沒有缺根），
                # 不用再打一次歷史 kbars 重抓——全市場524檔逐檔重抓很吃永豐的歷史流量額度，
                # 只有真的有缺口的股票才需要。完整的不打任何外部 API，不需要延遲。
                # 2026-10-05：但不再整檔跳過——改用本機已經存好的今天 5 分K 照最新規則重播一次
                # （創高黑龍改成 09:00 起算當天，早上 9～11 點符合的要補得回來；盤中重新部署
                # 記憶體狀態歸零後漏掉的訊號也一起補齊），跟歷史 kbars 重抓一樣先刪掉這檔今天的
                # K 線訊號再整批重算。
                if code in base_set:
                    local_bars = load_stock_bars_5m_on(code, trade_date)
                    if local_bars:
                        replay(code, local_bars)
                codes_skipped_complete += 1
                processed += 1
                continue
            # priority=backfill：永豐額度留給收盤後校正的那一份也可以用（開圖等即時需求剩不到保留額度就走備援）；
            # 新加的檢查用 interactive_strict（見 _correction_priority）
            priority = _correction_priority(code, trade_date, base_set)
            if priority != "backfill":
                codes_interactive += 1
            result = get_stock_history_bars_5m(code, calendar_days=3, service=service, hub=hub, priority=priority)
            all_bars = sorted(result.get("bars", []), key=lambda b: int(b["ts"]))
            todays_bars = [b for b in all_bars if taipei_trade_date(int(b["ts"])) == trade_date]
            # kbars 裡 trade_date 之前那幾天的 K 棒直接當 MA20 種子（比本機 bars_5m 更不依賴
            # 前一天有沒有存到）；週一 calendar_days=3 抓不到上週五時，reset 會退回本機資料。
            prior_bars = [b for b in all_bars if taipei_trade_date(int(b["ts"])) < trade_date]
            if code in base_set:   # 逐筆股只存 K 棒（下面），不碰訊號、不動偵測狀態（2026-12-11 例行檢查）
                if todays_bars:
                    replay(code, todays_bars, seed_bars=prior_bars)
                else:
                    monitor.reset_for_backfill(code, trade_date, seed_bars=prior_bars)
            # 這幾天的 5 分 K 一併存進 bars_5m：明天開盤 MA20 的種子就齊了，即時路徑
            # 沒訂閱到的股票也有。
            try:
                bars_stored += save_stock_bars_5m(code, all_bars)
            except Exception:  # noqa: BLE001
                logger.warning("五分鐘K存檔失敗 code=%s", code, exc_info=True)
            processed += 1
        except Exception as error:  # noqa: BLE001
            failures.append({"code": code, "error": str(error)})
            logger.exception("五分鐘K訊號回補失敗 code=%s", code)
        time.sleep(max(0.0, delay))
    try:
        bars_pruned = prune_stock_bars_5m()
    except Exception:  # noqa: BLE001
        logger.warning("清除舊的個股5分K失敗", exc_info=True)
        bars_pruned = 0
    return {
        "tradeDate": trade_date,
        "codeCount": len(codes),
        "extraCodeCount": len(extra_codes),
        "codesInteractive": codes_interactive,
        "codesProcessed": processed,
        "codesSkippedComplete": codes_skipped_complete,
        "codesSkippedGap": codes_skipped_gap,
        "localOnly": local_only,
        "blackDragon": black_dragon,
        "barsReplayed": bars_replayed,
        "signalsEmitted": signals_emitted,
        "barsStored": bars_stored,
        "barsPruned": bars_pruned,
        "failures": failures,
    }


_backfill_status: dict[str, Any] = {"running": False, "result": None}
_backfill_status_lock = threading.Lock()


def kline_signal_backfill_status() -> dict[str, Any]:
    with _backfill_status_lock:
        return dict(_backfill_status)


def start_kline_signal_backfill_today(trade_date: str | None = None, *, local_only: bool = False) -> dict[str, Any]:
    """背景執行緒觸發一次性回補；已經在跑就不會重複啟動。trade_date預設
    今天，也可以指定過去幾天內的日期(例如週末想驗證週五的資料)——只要
    在Shioaji歷史kbars查詢範圍內(目前呼叫端calendar_days=3天)就抓得到。"""
    if trade_date and not is_trading_day(trade_date):
        return {"started": False, "reason": "not_trading_day"}
    with _backfill_status_lock:
        if _backfill_status["running"]:
            return {"started": False, "reason": "already_running"}
        _backfill_status["running"] = True
        _backfill_status["result"] = None

    def _run() -> None:
        try:
            result = backfill_today_kline_signals(trade_date=trade_date, local_only=local_only)
        except Exception as error:  # noqa: BLE001
            result = {"error": str(error)}
            logger.exception("五分鐘K訊號回補整體失敗")
        with _backfill_status_lock:
            _backfill_status["running"] = False
            _backfill_status["result"] = result

    threading.Thread(target=_run, name="hanstock-kline-signal-backfill", daemon=True).start()
    return {"started": True}
