"""HanStock 盤中策略專用的 Shioaji 多日 5 分 K 歷史服務。

用途：把網站盤中訊號所需的 MA20／昨日高低／昨收脈絡也統一搬回 HanStock Hub，
不再依賴 Yahoo 歷史 5 分 K。正式觸發仍由 MarketDataHub 即時資料接續。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from otc_index import TW_TZ, aggregate_1m_to_5m, normalize_kbars_1m, taipei_minute_of_day, taipei_trade_date
from stock_bar_bootstrap import _default_hub, _default_service, _history_slots, _resolve_stock_contract
from history_cache import HistoryCache
from history_quota import QUOTA_RESERVED, history_quota
from stock_bars_5m_store import (
    check_day_bars_5m,
    load_official_daily_prices,
    load_stock_bars_5m_before,
    load_stock_bars_5m_on,
    merge_fallback_bar,
)
from history_sources import fetch_minute_bars_chain, stock_market
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.stock_history_service")

DEFAULT_CALENDAR_DAYS = 14
MAX_HISTORY_5M = 300  # 5分K每個交易日約54根（09:00-13:30），300根約可涵蓋5個交易日
MAX_HISTORY_1M = 1500  # 1分K每個交易日約270根，1500根約可涵蓋5個交易日
RETRY_AFTER_SECONDS = 30.0
# 永豐一天 500MB 歷史流量：開圖、今日缺口這些「即時」需求剩不到這麼多時就改走 FinMind／Yahoo，
# 把額度留給收盤後訊號校正（priority="backfill"，全部股票都要今天的 K 棒）。2026-09-23 額度在
# 13:35 前就被用光，校正抓不到今天的 K 棒，整天 12空／創高黑龍都是 0。
INTERACTIVE_RESERVE_BYTES = max(0, int(float(os.getenv("HANSTOCK_HISTORY_INTERACTIVE_RESERVE_MB", "100")) * 1_000_000))
PRIORITY_INTERACTIVE = "interactive"
PRIORITY_BACKFILL = "backfill"
# 跟 interactive 一樣守保留額度，但「量不到剩多少」（usage() 從沒成功過）也當成不夠、直接走備援。
# 收盤後校正新加的那幾百檔（逐筆股、只有價格對不上的）用這個：重新部署後 usage() 剛好失敗，
# check_background 會放行，一晚就可能把最後那點額度燒光（2026-12-11 例行檢查）。
PRIORITY_INTERACTIVE_STRICT = "interactive_strict"
QUOTA_UNKNOWN = f"{QUOTA_RESERVED}: 量不到永豐剩餘額度，先走備援"


def _quota_error(api: Any, priority: str) -> Optional[str]:
    if priority == PRIORITY_BACKFILL:
        return history_quota.check(api)
    error = history_quota.check_background(api, reserve_bytes=INTERACTIVE_RESERVE_BYTES)
    if error or priority != PRIORITY_INTERACTIVE_STRICT or INTERACTIVE_RESERVE_BYTES <= 0:
        return error
    if (history_quota.last_usage or {}).get("remaining_bytes") is None:
        return QUOTA_UNKNOWN
    return None


@dataclass
class _History5mEntry:
    trade_date: str
    start_date: str
    bars_5m: list[dict[str, Any]]
    bars_1m: list[dict[str, Any]]
    fetched_at_monotonic: float
    ok: bool
    error: Optional[str] = None
    source: str = "shioaji"
    settled: bool = False  # 收盤後（13:35+）抓的，已含「今天」；盤中抓的收盤後要重抓一次


# 永豐拿不到、備援也都失敗時，這檔 5 分鐘內不再重打 FinMind/Yahoo（前端每 15 秒輪詢、
# 失敗快取只有 30 秒，不擋的話會一直打外部 API）。
FALLBACK_RETRY_SECONDS = 300.0

_lock = threading.RLock()
_code_locks: dict[str, threading.Lock] = {}
_cache: dict[str, _History5mEntry] = HistoryCache(max_entries=512, max_bars=72_000)
_fallback_failed_at: dict[str, float] = {}


def clear_stock_history_cache() -> None:
    with _lock:
        _cache.clear()
        _code_locks.clear()
        _fallback_failed_at.clear()
        _gap_cache.clear()
        _gap_fallback_failed_at.clear()


def _code_lock(code: str) -> threading.Lock:
    with _lock:
        lock = _code_locks.get(code)
        if lock is None:
            lock = threading.Lock()
            _code_locks[code] = lock
        return lock


def _is_settled(now_ms: int) -> bool:
    """13:35 收盤後 kbars 對「今天」已經穩定；跟 kline_signal_backfill_collector 的門檻一致。週末、休市日沒有「今天」，整天都算。"""
    now_local = datetime.fromtimestamp(now_ms / 1000, TW_TZ)
    return not is_trading_day(now_local) or (now_local.hour, now_local.minute) >= (13, 35)


def _cached(code: str, trade_date: str, start_date: str, now_mono: float, now_ms: Optional[int] = None) -> Optional[_History5mEntry]:
    with _lock:
        entry = _cache.get(code)
    if entry is None or entry.trade_date != trade_date:
        return None
    # 已快取的起日更早（或相同）就足以滿足本次需求。
    if entry.start_date > start_date:
        return None
    # 盤中抓的不含「今天」；收盤後要重抓一次把今天含進來，不然 2408 這種盤中開過圖的股票，
    # 收盤後整天的 K 棒都不見（Hub 又剛好重啟過就什麼都沒有）。
    if now_ms is not None and _is_settled(now_ms) and not entry.settled:
        return None
    if not entry.ok and now_mono - entry.fetched_at_monotonic >= RETRY_AFTER_SECONDS:
        return None
    return entry


def _store(code: str, entry: _History5mEntry) -> _History5mEntry:
    with _lock:
        previous = _cache.get(code)
        if not entry.ok and previous is not None and previous.trade_date == entry.trade_date:
            entry = replace(entry, bars_5m=previous.bars_5m, bars_1m=previous.bars_1m)
        _cache[code] = entry
    return entry


def _deferred_history(code: str, trade_date: str, start_date: str, now: float) -> _History5mEntry:
    error = "歷史回補處理中；即時行情持續顯示"
    with _lock:
        previous = _cache.get(code)
        if previous is not None and previous.trade_date == trade_date:
            return replace(previous, ok=False, error=error)
    return _History5mEntry(trade_date, start_date, [], [], now, False, error)


def _safe_bar(raw: Any, *, allow_close_match: bool = False) -> Optional[dict[str, Any]]:
    """allow_close_match=True（1 分K）：留 13:30 那根收盤撮合（即時 Hub、Yahoo 都有），不然 1 分K 每天停在 13:29、
    最後收盤價不對（2026-12-11 例行檢查）。5 分K 的收盤撮合已經併進 13:25 那根，不會有 13:30。"""
    if not isinstance(raw, dict):
        return None
    try:
        ts = int(raw.get("ts"))
        # 價格四捨五入到兩位：Yahoo float32 雜訊（85.4000015258789）可能已經存進資料庫（2026-12-11 例行檢查）
        open_ = round(float(raw.get("open")), 2)
        high = round(float(raw.get("high")), 2)
        low = round(float(raw.get("low")), 2)
        close = round(float(raw.get("close")), 2)
        volume = max(0, int(raw.get("volume", 0) or 0))
        tick_count = max(0, int(raw.get("tick_count", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        return None
    if ts <= 0 or min(open_, high, low, close) <= 0:
        return None
    minute = taipei_minute_of_day(ts)
    if not (9 * 60 <= minute < 13 * 60 + 30) and not (allow_close_match and minute == 13 * 60 + 30):
        return None
    return {
        "ts": ts,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "tick_count": tick_count,
    }


def _fetch_history(
    code: str,
    trade_date: str,
    start_date: str,
    *,
    service: Any,
    now_ms: int,
    monotonic_fn: Callable[[], float],
    priority: str = PRIORITY_INTERACTIVE,
) -> _History5mEntry:
    # Share the broker budget with same-day backfill. Requests must not queue
    # behind slow SDK calls while current Hub bars are already available.
    if not _history_slots.acquire(blocking=False):
        return _deferred_history(code, trade_date, start_date, monotonic_fn())
    try:
        quota_error = _quota_error(getattr(service, "api", None), priority)
        if quota_error:
            fallback = _fallback_history(
                code, trade_date, start_date, now_ms=now_ms, monotonic_fn=monotonic_fn, reason=quota_error,
            )
            if fallback is not None:
                return fallback
            return replace(_deferred_history(code, trade_date, start_date, monotonic_fn()), error=quota_error)
        return _fetch_history_once(
            code, trade_date, start_date,
            service=service, now_ms=now_ms, monotonic_fn=monotonic_fn,
        )
    finally:
        _history_slots.release()


def _fetch_history_once(
    code: str,
    trade_date: str,
    start_date: str,
    *,
    service: Any,
    now_ms: int,
    monotonic_fn: Callable[[], float],
) -> _History5mEntry:
    api = getattr(service, "api", None)
    logged_in = bool(getattr(getattr(service, "state", None), "logged_in", False))

    def failed(error: str) -> _History5mEntry:
        fallback = _fallback_history(code, trade_date, start_date, now_ms=now_ms, monotonic_fn=monotonic_fn, reason=error)
        if fallback is not None:
            return fallback
        return _store(code, _History5mEntry(
            trade_date=trade_date, start_date=start_date, bars_5m=[], bars_1m=[],
            fetched_at_monotonic=monotonic_fn(), ok=False, error=error,
        ))

    if api is None or not logged_in:
        return failed("Shioaji 尚未登入")
    contract = _resolve_stock_contract(service, code)
    if contract is None:
        return failed(f"找不到股票合約：{code}")

    try:
        # 一檔股票一天只做一次多日 kbars 查詢；normalize 不指定 trade_date，保留整段正式盤資料。
        kbars = api.kbars(contract=contract, start=start_date, end=trade_date)
        # keep_close_match：13:30 那根（收盤撮合）也留著，併進 13:25 那根（2026-12-11 例行檢查）
        bars_1m = normalize_kbars_1m(kbars, trade_date=None, include_current=False, now_ms=now_ms, keep_close_match=True, drop_untraded_open=True)
        bars_5m = aggregate_1m_to_5m(bars_1m, include_current=False, now_ms=now_ms)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock History5m] %s 多日 Kbars 失敗: %s", code, exc)
        return failed(str(exc))
    bars_5m, bars_1m = _trim_to_settled_window(bars_5m, bars_1m, trade_date, start_date, now_ms)
    if not bars_5m:
        return failed("Shioaji 多日 Kbars 暫無資料")
    entry = _store(code, _History5mEntry(
        trade_date=trade_date, start_date=start_date, bars_5m=bars_5m, bars_1m=bars_1m,
        fetched_at_monotonic=monotonic_fn(), ok=True, error=None, settled=_is_settled(now_ms),
    ))
    logger.info("[Stock History5m] %s 多日補齊: start=%s end=%s bars=%d", code, start_date, trade_date, len(bars_5m))
    return entry


def _trim_to_settled_window(
    bars_5m: list[dict[str, Any]],
    bars_1m: list[dict[str, Any]],
    trade_date: str,
    start_date: str,
    now_ms: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """今天(trade_date)盤中查詢kbars常常還沒到齊(有落後)，早上剛開盤第一次查詢抓到
    的今天前幾根若被快取一整天，靠後面merge時的即時Hub資料永遠補不回來，變成固定
    在某個交易日開盤附近少了好幾根K棒。但如果現在已經收盤(13:35後，留5分鐘緩衝)，
    歷史對「今天」應該已經穩定不會再變，這時候放心含進來一起快取，否則收盤後才
    第一次查看、當天完全沒被即時追蹤過的股票(Hub也沒有資料)會整天完全看不到今天
    的K棒。收盤前一律不含「今天」，交給即時Hub負責(get_stock_history_bars_5m/1m
    每次都會重新讀Hub，不會有這個快取過期問題)。"""
    today_settled = _is_settled(now_ms)
    upper_date = trade_date if today_settled else (
        datetime.strptime(trade_date, "%Y-%m-%d").date() - timedelta(days=1)
    ).isoformat()
    bars_5m = [bar for bar in bars_5m if start_date <= taipei_trade_date(int(bar["ts"])) <= upper_date][-MAX_HISTORY_5M:]
    bars_1m = [bar for bar in bars_1m if start_date <= taipei_trade_date(int(bar["ts"])) <= upper_date][-MAX_HISTORY_1M:]
    return bars_5m, bars_1m


def _fallback_history(
    code: str,
    trade_date: str,
    start_date: str,
    *,
    now_ms: int,
    monotonic_fn: Callable[[], float],
    reason: str,
) -> Optional[_History5mEntry]:
    """永豐拿不到（額度用完、沒登入、沒合約、查詢失敗、沒資料）時改走 FinMind → Yahoo。
    備援也都失敗的話這檔 FALLBACK_RETRY_SECONDS 內不再重試。"""
    now = monotonic_fn()
    with _lock:
        failed_at = _fallback_failed_at.get(code)
    if failed_at is not None and now - failed_at < FALLBACK_RETRY_SECONDS:
        return None
    try:
        bars_1m, source = fetch_minute_bars_chain(code, start_date, trade_date, market=stock_market(code))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock History5m] %s 備援來源失敗: %s", code, exc)
        bars_1m, source = [], None
    current_minute_start = now_ms - (now_ms % 60_000)
    bars_1m = [bar for bar in bars_1m if int(bar["ts"]) < current_minute_start]
    bars_5m = aggregate_1m_to_5m(bars_1m, include_current=False, now_ms=now_ms)
    bars_5m, bars_1m = _trim_to_settled_window(bars_5m, bars_1m, trade_date, start_date, now_ms)
    if source is None or not bars_5m:
        with _lock:
            _fallback_failed_at[code] = now
        return None
    with _lock:
        _fallback_failed_at.pop(code, None)
    logger.info("[Stock History5m] %s 永豐不可用（%s），改用 %s 補齊: bars=%d", code, reason, source, len(bars_5m))
    return _store(code, _History5mEntry(
        trade_date=trade_date, start_date=start_date, bars_5m=bars_5m, bars_1m=bars_1m,
        fetched_at_monotonic=monotonic_fn(), ok=True, error=None, source=source, settled=_is_settled(now_ms),
    ))


# ---------------------------------------------------------------------------
# 今天開盤到 Hub 第一根之前的缺口（Railway 中途重啟／部署後最常見）
# ---------------------------------------------------------------------------
# 收盤前多日歷史刻意不含「今天」（見 _trim_to_settled_window），今天整段交給即時 Hub；但 Hub 只活在
# 記憶體裡，Railway 中途重啟（例如部署）之後只從重啟那一刻開始累積，開盤到重啟之間那幾個小時的
# K 棒就整段消失，要到收盤後才會從多日歷史補回來（2026-09-23 11:25 部署後，8054 的 5 分 K 只剩
# 11:30 以後）。這裡在 Hub 今天的第一根不是 09:00 那根時，用 Shioaji 當日 kbars 只補「開盤到 Hub
# 第一根之前」這段；Hub 有的部分永遠以 Hub 為準。補到的結果快取到收盤，補不齊（盤中 kbars 常落後）
# 才隔一段時間再抓一次。
GAP_RETRY_SECONDS = 120.0
GAP_MIN_MINUTES_AFTER_OPEN = 5
FIVE_MIN_MS = 5 * 60_000


@dataclass
class _TodayGapEntry:
    trade_date: str
    bars_1m: list[dict[str, Any]]
    bars_5m: list[dict[str, Any]]
    covers_until_ms: Optional[int]  # 這次抓到的最後一根 5 分 K（bar-start）
    fetched_at_monotonic: float
    ok: bool
    error: Optional[str] = None
    source: str = "shioaji"


_gap_cache: dict[str, _TodayGapEntry] = {}
_gap_fallback_failed_at: dict[str, float] = {}  # 跟多日歷史的備援冷卻分開：多日抓不到不代表今天也抓不到


def _session_open_ms(trade_date: str) -> int:
    return int(datetime.strptime(trade_date, "%Y-%m-%d").replace(hour=9, minute=0, tzinfo=TW_TZ).timestamp() * 1000)


def _first_ts_on(bars: list[dict[str, Any]], trade_date: str) -> Optional[int]:
    """這批 bars 裡屬於 trade_date 的最早一根 bar-start ts；沒有就 None。"""
    first: Optional[int] = None
    for raw in bars:
        try:
            ts = int(raw["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if taipei_trade_date(ts) != trade_date:
            continue
        if first is None or ts < first:
            first = ts
    return first


def _store_gap(code: str, entry: _TodayGapEntry) -> _TodayGapEntry:
    with _lock:
        _gap_cache[code] = entry
    return entry


def _today_gap_bars(
    code: str,
    trade_date: str,
    live_first_ts: Optional[int],
    *,
    service: Any,
    now_ms: int,
    monotonic_fn: Callable[[], float],
    fetch: bool = True,
    priority: str = PRIORITY_INTERACTIVE,
) -> Optional[_TodayGapEntry]:
    """live_first_ts＝Hub 今天第一根的 bar-start ts；None 代表 Hub 今天完全沒有這檔的資料。
    fetch=False（同一檔的多日歷史正被另一個請求抓著）時只回已快取的，不再多打一次 kbars。
    回 None 代表不需要補：還沒開盤／已收盤（多日歷史自己就含今天）／週末、休市日／Hub 從開盤就有。"""
    now_dt = datetime.fromtimestamp(now_ms / 1000, TW_TZ)
    if now_dt.strftime("%Y-%m-%d") != trade_date or not is_trading_day(now_dt):
        return None
    open_ms = _session_open_ms(trade_date)
    if now_ms < open_ms + GAP_MIN_MINUTES_AFTER_OPEN * 60_000:
        return None
    if (now_dt.hour, now_dt.minute) >= (13, 35):
        return None
    if live_first_ts is not None and live_first_ts <= open_ms:
        return None
    need_until = live_first_ts if live_first_ts is not None else now_ms
    now = monotonic_fn()
    with _lock:
        entry = _gap_cache.get(code)
    if entry is not None and entry.trade_date == trade_date:
        complete = entry.ok and entry.covers_until_ms is not None and entry.covers_until_ms >= need_until - FIVE_MIN_MS
        if complete or now - entry.fetched_at_monotonic < GAP_RETRY_SECONDS:
            return entry
    else:
        entry = None
    if not fetch or not _history_slots.acquire(blocking=False):
        return entry
    try:
        return _fetch_today_gap_once(
            code, trade_date, service=service, now_ms=now_ms, monotonic_fn=monotonic_fn, previous=entry, priority=priority,
        )
    finally:
        _history_slots.release()


def _fetch_today_gap_once(
    code: str,
    trade_date: str,
    *,
    service: Any,
    now_ms: int,
    monotonic_fn: Callable[[], float],
    previous: Optional[_TodayGapEntry],
    priority: str = PRIORITY_INTERACTIVE,
) -> _TodayGapEntry:
    def failed(error: str) -> _TodayGapEntry:
        fallback = _fallback_today_gap(code, trade_date, now_ms=now_ms, monotonic_fn=monotonic_fn, reason=error)
        if fallback is not None:
            return fallback
        # 抓不到就先留著上一次補到的，不要把已經補回來的又清掉。
        return _store_gap(code, _TodayGapEntry(
            trade_date=trade_date,
            bars_1m=previous.bars_1m if previous is not None else [],
            bars_5m=previous.bars_5m if previous is not None else [],
            covers_until_ms=previous.covers_until_ms if previous is not None else None,
            fetched_at_monotonic=monotonic_fn(), ok=False, error=error,
            source=previous.source if previous is not None else "shioaji",
        ))

    api = getattr(service, "api", None)
    logged_in = bool(getattr(getattr(service, "state", None), "logged_in", False))
    if api is None or not logged_in:
        return failed("Shioaji 尚未登入")
    quota_error = _quota_error(api, priority)
    if quota_error:
        return failed(quota_error)
    contract = _resolve_stock_contract(service, code)
    if contract is None:
        return failed(f"找不到股票合約：{code}")
    try:
        kbars = api.kbars(contract=contract, start=trade_date, end=trade_date)
        bars_1m = normalize_kbars_1m(kbars, trade_date=trade_date, include_current=False, now_ms=now_ms, keep_close_match=True, drop_untraded_open=True)
        bars_5m = aggregate_1m_to_5m(bars_1m, include_current=False, now_ms=now_ms)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock History5m] %s 今日缺口 kbars 失敗: %s", code, exc)
        return failed(str(exc))
    covers = max((int(bar["ts"]) for bar in bars_5m), default=None)
    entry = _store_gap(code, _TodayGapEntry(
        trade_date=trade_date, bars_1m=bars_1m, bars_5m=bars_5m, covers_until_ms=covers,
        fetched_at_monotonic=monotonic_fn(), ok=True, error=None,
    ))
    logger.info("[Stock History5m] %s 今日缺口補齊: bars_5m=%d", code, len(bars_5m))
    return entry


def _fallback_today_gap(
    code: str, trade_date: str, *, now_ms: int, monotonic_fn: Callable[[], float], reason: str,
) -> Optional[_TodayGapEntry]:
    """永豐拿不到今天的 kbars 時改走 FinMind → Yahoo（跟多日歷史同一條備援鏈，各自的失敗冷卻）。"""
    now = monotonic_fn()
    with _lock:
        failed_at = _gap_fallback_failed_at.get(code)
    if failed_at is not None and now - failed_at < FALLBACK_RETRY_SECONDS:
        return None
    try:
        bars_1m, source = fetch_minute_bars_chain(code, trade_date, trade_date, market=stock_market(code))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock History5m] %s 今日缺口備援來源失敗: %s", code, exc)
        bars_1m, source = [], None
    current_minute_start = now_ms - (now_ms % 60_000)
    bars_1m = [bar for bar in bars_1m if int(bar["ts"]) < current_minute_start and taipei_trade_date(int(bar["ts"])) == trade_date]
    bars_5m = aggregate_1m_to_5m(bars_1m, include_current=False, now_ms=now_ms)
    if source is None or not bars_5m:
        with _lock:
            _gap_fallback_failed_at[code] = now
        return None
    with _lock:
        _gap_fallback_failed_at.pop(code, None)
    logger.info("[Stock History5m] %s 今日缺口永豐不可用（%s），改用 %s 補齊: bars=%d", code, reason, source, len(bars_5m))
    return _store_gap(code, _TodayGapEntry(
        trade_date=trade_date, bars_1m=bars_1m, bars_5m=bars_5m,
        covers_until_ms=max((int(bar["ts"]) for bar in bars_5m), default=None),
        fetched_at_monotonic=monotonic_fn(), ok=True, error=None, source=source,
    ))


def _gap_info(gap: Optional[_TodayGapEntry], filled: int, live_first_ts: Optional[int]) -> Optional[dict[str, Any]]:
    if gap is None:
        return None
    return {
        "filled": filled, "ok": gap.ok, "error": gap.error, "source": gap.source,
        "covers_until": gap.covers_until_ms, "live_first": live_first_ts,
    }


_bg_running: set[str] = set()


def _run_in_background(key: str, fn: Callable[[], Any]) -> None:
    """圖表請求不等 kbars：Shioaji kbars 常常 30 秒才逾時（2026-11-02 實測 Timeout Topic: api/v1/data/kbars 30000ms），
    請求卡著就是 30 秒空白圖。改丟背景做（同一個 key 同時只跑一個），補到的資料下一次請求（前端每 6 秒重抓）就有。"""
    with _lock:
        if key in _bg_running:
            return
        _bg_running.add(key)

    def run() -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Stock History] 背景回補 %s 失敗: %s", key, exc)
        finally:
            with _lock:
                _bg_running.discard(key)

    threading.Thread(target=run, name=f"history-bg-{key}", daemon=True).start()


def _background_history(code: str, trade_date: str, start_date: str, *, service: Any, now_ms: int, monotonic_fn: Callable[[], float], priority: str) -> None:
    code_lock = _code_lock(code)
    if not code_lock.acquire(blocking=False):
        return
    try:
        if _cached(code, trade_date, start_date, monotonic_fn(), now_ms=now_ms) is None:
            _fetch_history(code, trade_date, start_date, service=service, now_ms=now_ms, monotonic_fn=monotonic_fn, priority=priority)
    finally:
        code_lock.release()


def _db_history_5m(code: str, trade_date: str) -> list[dict[str, Any]]:
    """本機資料庫 bars_5m 裡已經存好的前幾天 5 分K（即時路徑每走完一根就存、保留約 15 天）。

    2026-11-02 使用者：很多股票開 5 分K 圖只有今天兩三根。原因是前幾天要靠 Shioaji kbars 回補，但同時只有 2 個名額（拿不到就回「歷史回補處理中」、
    不排隊）、記憶體快取又只放得下約 44 檔，重新部署還會整個清空，抽樣 80 檔只有 6 檔拿得到歷史。kbars 還沒補好的時候先用資料庫這份，馬上就有前幾天；
    kbars 補到了照舊用 kbars（兩邊都有的時間點，kbars 為準）。"""
    try:
        return load_stock_bars_5m_before(code, trade_date, MAX_HISTORY_5M)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock History5m] %s 讀資料庫 5 分K 失敗: %s", code, exc)
        return []


def _db_today_5m(code: str, trade_date: str) -> list[dict[str, Any]]:
    """今天已經走完、已存進 bars_5m 的 5 分K（即時路徑每走完一根就排隊、約 30 秒寫入一次）。

    2026-11-02 09:25 部署重啟後，Hub（只在記憶體）從 09:25 才重新累積，開盤到重啟之間的 09:00～09:20 要等 kbars 補缺口；
    kbars 常常 30 秒逾時、同時只有 2 個名額，很多股票十幾分鐘都補不到（使用者：5 分K 還停在 09:15、沒回補）。
    這些 K 棒其實重啟前已經存在資料庫，直接拿來補，不用等 kbars。"""
    try:
        return load_stock_bars_5m_on(code, trade_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock History5m] %s 讀資料庫今天 5 分K 失敗: %s", code, exc)
        return []


def _is_fallback_source(source: Optional[str]) -> bool:
    """FinMind／Yahoo 備援（含 "finmind+yahoo"）；永豐 kbars 是 "shioaji"。"""
    return bool(source) and source != "shioaji"


def _safe_bars_by_day(bars: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_day: dict[str, list[dict[str, Any]]] = {}
    for raw in bars:
        bar = _safe_bar(raw)
        if bar is not None:
            by_day.setdefault(taipei_trade_date(bar["ts"]), []).append(bar)
    return by_day


def _fallback_override_days(code: str, db_bars: list[dict[str, Any]], fallback_bars: list[dict[str, Any]]) -> set[str]:
    """哪幾天可以讓備援蓋過資料庫：資料庫那天「有的那幾根」價格就跟官方日K對不上（例：12/11 09:00 重新部署漏掉開盤，
    09:00 那根開 303、官方 306），而且備援自己那天的價格跟官方對得上（2026-12-11 例行檢查：沒對過備援就蓋，
    備援也錯的話等於拿錯的換錯的）。其他天備援只補資料庫沒有的時間點；蓋的那幾天也是一根一根合（merge_fallback_bar）。"""
    db_by_day = _safe_bars_by_day(db_bars)
    fallback_by_day = _safe_bars_by_day(fallback_bars)
    days = set(db_by_day) & set(fallback_by_day)
    if not days:
        return set()
    try:
        official = load_official_daily_prices(code, min(days), max(days))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock History5m] %s 讀官方日K失敗: %s", code, exc)
        return set()
    return {
        day for day in days
        if official.get(day)
        and check_day_bars_5m(db_by_day[day], official[day])["pricesOk"] is False
        and check_day_bars_5m(fallback_by_day[day], official[day])["pricesOk"] is True
    }


def _db_today_covers(db_today: list[dict[str, Any]], live_first: Optional[int], now_ms: int) -> bool:
    """資料庫今天的 K 棒跟 Hub 的第一根（沒有 Hub 就跟現在）幾乎接得上（最多差一根）→ 缺口已經補了，不必再打 kbars。"""
    if not db_today:
        return False
    try:
        last_db = max(int(bar["ts"]) for bar in db_today)
    except (KeyError, TypeError, ValueError):
        return False
    reference = live_first if live_first is not None else now_ms - (now_ms % FIVE_MIN_MS)
    return last_db >= reference - 2 * FIVE_MIN_MS


def get_stock_history_bars_5m(
    stock_code: str,
    *,
    calendar_days: int = DEFAULT_CALENDAR_DAYS,
    service: Any = None,
    hub: Any = None,
    now_ms: Optional[int] = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    priority: str = PRIORITY_INTERACTIVE,
    blocking: bool = True,
) -> dict[str, Any]:
    """取得策略用多日 5 分 K；歷史由 Shioaji kbars，今天即時由 Hub 覆蓋。
    priority="backfill"（收盤後訊號校正）可以用到永豐留給它的保留額度，其他呼叫剩不到保留額度就走備援。
    blocking=False（圖表請求）：kbars 沒快取就丟背景去補、這次先回資料庫＋即時 Hub，不等 kbars（它常常 30 秒才逾時）。"""
    code = str(stock_code).strip().upper()
    days = max(3, min(int(calendar_days), 31))
    service = service if service is not None else _default_service()
    hub = hub if hub is not None else _default_hub()
    now_value = now_ms if now_ms is not None else int(datetime.now(TW_TZ).timestamp() * 1000)
    now_dt = datetime.fromtimestamp(now_value / 1000, TW_TZ)
    trade_date = now_dt.strftime("%Y-%m-%d")
    start_date = (now_dt.date() - timedelta(days=days - 1)).isoformat()

    subscription: Any = None
    try:
        subscription = service.ensure_stock_subscriptions([code])
    except Exception as exc:  # noqa: BLE001
        # 歷史 Kbars 仍可能可用；訂閱失敗不阻斷整段歷史。
        subscription = {"requested": [code], "failed": {code: str(exc)}}

    entry = _cached(code, trade_date, start_date, monotonic_fn(), now_ms=now_value)
    fetch_gap = True
    if entry is None and not blocking:
        _run_in_background(f"hist:{code}", lambda: _background_history(
            code, trade_date, start_date, service=service, now_ms=now_value, monotonic_fn=monotonic_fn, priority=priority))
        entry = _deferred_history(code, trade_date, start_date, monotonic_fn())
        fetch_gap = False
    elif entry is None:
        code_lock = _code_lock(code)
        if not code_lock.acquire(blocking=False):
            entry = _deferred_history(code, trade_date, start_date, monotonic_fn())
            fetch_gap = False  # 這檔正在抓歷史，這次不再多打一次 kbars
        else:
            try:
                entry = _cached(code, trade_date, start_date, monotonic_fn(), now_ms=now_value)
                if entry is None:
                    entry = _fetch_history(
                        code,
                        trade_date,
                        start_date,
                        service=service,
                        now_ms=now_value,
                        monotonic_fn=monotonic_fn,
                        priority=priority,
                    )
            finally:
                code_lock.release()

    # 歷史先放、今天開盤到 Hub 第一根之前的缺口次之、即時最後；同 timestamp 由即時 Hub 覆蓋。
    live = list(hub.get_live_bars(code) or [])
    live_first = _first_ts_on(live, trade_date)
    db_today = _db_today_5m(code, trade_date)
    db_today_ok = _db_today_covers(db_today, live_first, now_value)   # 重啟前已存的今天 K 棒接得上 Hub：缺口不必再等 kbars
    gap = None
    if not db_today_ok:
        if not blocking:      # 缺口也丟背景補，這次只用已快取的
            _run_in_background(f"gap:{code}", lambda: _today_gap_bars(
                code, trade_date, live_first, service=service, now_ms=now_value, monotonic_fn=monotonic_fn, fetch=True, priority=priority))
            fetch_gap = False
        gap = _today_gap_bars(code, trade_date, live_first, service=service, now_ms=now_value, monotonic_fn=monotonic_fn, fetch=fetch_gap, priority=priority)
    gap_bars = [bar for bar in gap.bars_5m if live_first is None or int(bar["ts"]) < live_first] if gap is not None else []
    # 前幾天：資料庫那份先放、kbars 蓋過去（同一根以 kbars 為準）。原本 kbars 補到了就完全不讀資料庫，
    # 2026-11-24 查到永豐「一次抓好幾天」的 kbars 過去每天都少收盤撮合那根（13:25～13:30，只剩 53 根、最後一根 13:20），
    # 資料庫裡收盤後校正存的那根是對的（54 根）——不讀資料庫的話 K 線圖、隔天 20MA 的種子、收盤後校正重算訊號都少算收盤價。
    db_bars = _db_history_5m(code, trade_date)
    # 2026-12-11 例行檢查：永豐額度保留時歷史改走 Yahoo，Yahoo 那份原本整份蓋過資料庫（2317 12/11 13:25 那根被 Yahoo 單一分鐘蓋成 206.5，
    # 官方收 206.0）。備援來源改成只補資料庫沒有的時間點；只有資料庫那天的價格本身就跟官方日K對不上時，那天才讓備援蓋過去。
    entry_fill_only = _is_fallback_source(entry.source)
    gap_fill_only = gap is not None and _is_fallback_source(gap.source)
    override_days: set[str] = set()
    if (entry_fill_only and entry.bars_5m) or (gap_fill_only and gap_bars):
        fallback_bars = (list(entry.bars_5m) if entry_fill_only else []) + (gap_bars if gap_fill_only else [])
        override_days = _fallback_override_days(code, db_bars + db_today, fallback_bars)
    merged: dict[int, dict[str, Any]] = {}
    for source, fill_only in ((db_bars, False), (db_today, False), (entry.bars_5m, entry_fill_only), (gap_bars, gap_fill_only), (live, False)):
        for raw in source:
            bar = _safe_bar(raw)
            if bar is None:
                continue
            date_text = taipei_trade_date(bar["ts"])
            if not (start_date <= date_text <= trade_date):
                continue
            if fill_only and bar["ts"] in merged:
                if date_text not in override_days:
                    continue
                # 2026-12-11 例行檢查：蓋過去的那天也不能整根換成 Yahoo——Yahoo 13:25 那根（13:30 收盤撮合那分鐘）量是 0，
                # 收盤撮合的量會不見；一根一根合，量比較多的那根為準
                bar = merge_fallback_bar(merged[bar["ts"]], bar)
            merged[bar["ts"]] = bar

    bars = [merged[ts] for ts in sorted(merged)][-MAX_HISTORY_5M:]
    return {
        "status": "ok",
        "code": code,
        "interval": "5m",
        "bar_count": len(bars),
        "bars": bars,
        "bootstrap": {
            "trade_date": trade_date,
            "start_date": start_date,
            "history_5m": len(entry.bars_5m),
            "db_history_5m": len(db_bars),
            "db_today_5m": len(db_today),
            "history_ok": entry.ok,
            "history_source": entry.source if entry.bars_5m or not db_bars else "db_bars_5m",
            "fallback_fill_only": entry_fill_only,
            "db_days_price_mismatch": sorted(override_days),
            "error": entry.error,
            "today_gap": _gap_info(gap, len(gap_bars), live_first),
            "subscription": subscription,
            "source": ("shioaji_kbars_range+" if entry.bars_5m else "") + ("db_bars_5m+" if db_bars else "") + "realtime_hub",
            "max_history_5m": MAX_HISTORY_5M,
        },
    }


def get_stock_history_bars_1m(
    stock_code: str,
    *,
    calendar_days: int = 5,
    service: Any = None,
    hub: Any = None,
    now_ms: Optional[int] = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    priority: str = PRIORITY_INTERACTIVE,
    blocking: bool = True,
) -> dict[str, Any]:
    """取得個股多日1分K；歷史由Shioaji kbars，今天即時由Hub覆蓋（blocking=False：圖表請求不等 kbars，丟背景補）。跟5分K共用
    同一份多日kbars抓取快取（_fetch_history*一次抓kbars同時產出1分/5分兩種，
    不會為了1分K多打一次Shioaji API）。"""
    code = str(stock_code).strip().upper()
    days = max(3, min(int(calendar_days), 10))
    service = service if service is not None else _default_service()
    hub = hub if hub is not None else _default_hub()
    now_value = now_ms if now_ms is not None else int(datetime.now(TW_TZ).timestamp() * 1000)
    now_dt = datetime.fromtimestamp(now_value / 1000, TW_TZ)
    trade_date = now_dt.strftime("%Y-%m-%d")
    start_date = (now_dt.date() - timedelta(days=days - 1)).isoformat()

    subscription: Any = None
    try:
        subscription = service.ensure_stock_subscriptions([code])
    except Exception as exc:  # noqa: BLE001
        subscription = {"requested": [code], "failed": {code: str(exc)}}

    entry = _cached(code, trade_date, start_date, monotonic_fn(), now_ms=now_value)
    fetch_gap = True
    if entry is None and not blocking:
        _run_in_background(f"hist:{code}", lambda: _background_history(
            code, trade_date, start_date, service=service, now_ms=now_value, monotonic_fn=monotonic_fn, priority=priority))
        entry = _deferred_history(code, trade_date, start_date, monotonic_fn())
        fetch_gap = False
    elif entry is None:
        code_lock = _code_lock(code)
        if not code_lock.acquire(blocking=False):
            entry = _deferred_history(code, trade_date, start_date, monotonic_fn())
            fetch_gap = False  # 這檔正在抓歷史，這次不再多打一次 kbars
        else:
            try:
                entry = _cached(code, trade_date, start_date, monotonic_fn(), now_ms=now_value)
                if entry is None:
                    entry = _fetch_history(
                        code,
                        trade_date,
                        start_date,
                        service=service,
                        now_ms=now_value,
                        monotonic_fn=monotonic_fn,
                        priority=priority,
                    )
            finally:
                code_lock.release()

    live = list(hub.get_live_bars_1m(code) or [])
    live_first = _first_ts_on(live, trade_date)
    if not blocking:
        _run_in_background(f"gap:{code}", lambda: _today_gap_bars(
            code, trade_date, live_first, service=service, now_ms=now_value, monotonic_fn=monotonic_fn, fetch=True, priority=priority))
        fetch_gap = False
    gap = _today_gap_bars(code, trade_date, live_first, service=service, now_ms=now_value, monotonic_fn=monotonic_fn, fetch=fetch_gap, priority=priority)
    gap_bars = [bar for bar in gap.bars_1m if live_first is None or int(bar["ts"]) < live_first] if gap is not None else []
    merged: dict[int, dict[str, Any]] = {}
    # 1 分K 沒有資料庫那份（只有歷史 kbars／備援、今日缺口、即時），不會有「備援蓋掉資料庫」的問題；
    # 13:30 收盤撮合那根要留（2026-12-11 例行檢查）。
    for source in (entry.bars_1m, gap_bars, live):
        for raw in source:
            bar = _safe_bar(raw, allow_close_match=True)
            if bar is None:
                continue
            date_text = taipei_trade_date(bar["ts"])
            if not (start_date <= date_text <= trade_date):
                continue
            merged[bar["ts"]] = bar

    bars = [merged[ts] for ts in sorted(merged)][-MAX_HISTORY_1M:]
    return {
        "status": "ok",
        "code": code,
        "interval": "1m",
        "bar_count": len(bars),
        "bars": bars,
        "bootstrap": {
            "trade_date": trade_date,
            "start_date": start_date,
            "history_1m": len(entry.bars_1m),
            "history_ok": entry.ok,
            "history_source": entry.source,
            "error": entry.error,
            "today_gap": _gap_info(gap, len(gap_bars), live_first),
            "subscription": subscription,
            "source": "shioaji_kbars_range+realtime_hub",
            "max_history_1m": MAX_HISTORY_1M,
        },
    }
