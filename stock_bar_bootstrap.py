"""HanStock 個股 K 線重啟復原層。

目的：MarketDataHub 的 1m/5m K 棒原本只存在記憶體；Railway 重啟後會歸零。
本模組在個股 K 線被讀取時：
1. 自動確保該股票 Tick 已訂閱；
2. 以 Shioaji api.kbars() 補齊今日已完成的正式 1 分 K；
3. 以 Shioaji api.ticks() 回補逐筆成交方向與主力大單欄位；
4. 聚合成今日已完成的 5 分 K；
5. 與 MarketDataHub 的即時 K 棒依 timestamp 合併（live 覆蓋 history）。

這層不修改 QuoteService / MarketDataHub 的穩定即時流程；主力副圖會另行永久落盤。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Optional

from otc_index import (
    TW_TZ,
    ONE_MIN_MS,
    aggregate_1m_to_5m,
    normalize_kbars_1m,
    shioaji_kbar_close_to_start_ms,
    taipei_minute_of_day,
    taipei_trade_date,
)
from market_data_hub import (
    BIG_HOLDER_MIN_LOTS,
    BIG_HOLDER_OPENING_BEFORE_MINUTE,
    _is_main_force_trade,
    _trade_side,
)
from history_cache import HistoryCache
from history_quota import history_quota
from shioaji_contracts import resolve_stock_contract
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.stock_bar_bootstrap")

RETRY_AFTER_SECONDS = 30.0
INTERACTIVE_RESERVE_BYTES = max(0, int(float(os.getenv("HANSTOCK_HISTORY_INTERACTIVE_RESERVE_MB", "100")) * 1_000_000))
SUCCESS_REFRESH_SECONDS = 180.0
# 2026-11-30：掛在共享連線上的股票（台積電、鴻海…）有時一筆即時 Tick 都收不到，5 分K 只能等每 3 分鐘以上的歷史回補，
# 圖會慢一到兩根。沒有即時 K 棒的股票，盤中被看的時候改成最多每 20 秒只抓今天的 kbars（不抓逐筆，省額度），連進行中的那一根一起給。
FAST_KBARS_REFRESH_SECONDS = 20.0
FAST_KBARS_MAX_CODES = 300
REPAIR_TARGET_TTL_SECONDS = 30 * 60.0
REPAIR_BATCH_SIZE = 6


_IO_KEYS = ("buy_volume", "sell_volume", "neutral_volume")


def _trade_date_ms(trade_date: str, hour: int, minute: int) -> int:
    """trade_date（台北）當天 hour:minute 的 UTC 毫秒。"""
    moment = datetime.strptime(trade_date, "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=TW_TZ)
    return int(moment.timestamp() * 1000)


def _latest_weekday_trade_date(now_ms: int) -> str:
    """週末、休市日改抓前一個交易日，避免 Shioaji 查到當日空資料。"""
    trade_day = datetime.fromtimestamp(now_ms / 1000, TW_TZ)
    while not is_trading_day(trade_day):
        trade_day -= timedelta(days=1)
    return trade_day.strftime("%Y-%m-%d")


@dataclass
class _HistoryEntry:
    trade_date: str
    bars_1m: list[dict[str, Any]]
    bars_5m: list[dict[str, Any]]
    fetched_at_monotonic: float
    ok: bool
    error: Optional[str] = None
    main_force_ok: bool = False
    main_force_error: Optional[str] = None
    deferred: bool = False   # 這次根本沒去抓（額度保留、名額滿、連線冷卻），不是抓失敗（2026-12-11 例行檢查）
    # 13:30 收盤撮合那一分鐘逐筆的外盤／內盤／中性量（張）；歷史 1 分K 沒有 13:30 那根，只給落盤用（見 _main_force_save_bars）
    close_match_io: Optional[dict[str, int]] = None
    # 同一分鐘的整組逐筆統計（主力大單、老師版大戶、內外盤、累計成交額）：單日回補用它寫 5 分K 13:25 那根（見 _with_close_match_bar）
    close_match: Optional[dict[str, Any]] = None


_cache_lock = threading.RLock()
# 避免全市場圖表同時回補逐筆資料，佔滿 HTTP 執行緒與主 Shioaji Session。
_history_slots = threading.BoundedSemaphore(2)
_fast_slots = threading.BoundedSemaphore(2)
_fast_lock = threading.Lock()
# code → (trade_date, fetched_at_monotonic, bars_1m, bars_5m)；含進行中的 K 棒
_fast_cache: dict[str, tuple[str, float, list[dict[str, Any]], list[dict[str, Any]]]] = {}
_session_retry_at = 0.0
_history_cache: dict[str, _HistoryEntry] = HistoryCache(max_entries=512, max_bars=170_000)
_code_locks: dict[str, threading.Lock] = {}
_repair_targets: dict[str, float] = {}
_repair_state: dict[str, Any] = {
    "last_run_at": None,
    "last_repaired_codes": [],
    "attempt_count": 0,
    "success_count": 0,
    # 2026-12-11 例行檢查：額度低於保留門檻時每 15 秒都「嘗試」但其實沒抓（不算成功也不算失敗），狀態看不出來
    "deferred_count": 0,          # 輪到了但這次沒去抓（額度保留、名額滿、連線冷卻）
    "skipped_quota_count": 0,     # 整輪因為額度保留直接跳過幾次
    "last_skip_reason": None,
    "last_skip_at": None,
}


def clear_stock_bar_bootstrap_cache() -> None:
    """清空歷史 K 棒快取；主要供測試與日後維運使用。"""
    global _session_retry_at
    with _fast_lock:
        _fast_cache.clear()
    with _cache_lock:
        _session_retry_at = 0.0
        _history_cache.clear()
        _code_locks.clear()
        _repair_targets.clear()
        _repair_state.update({
            "last_run_at": None,
            "last_repaired_codes": [],
            "attempt_count": 0,
            "success_count": 0,
            "deferred_count": 0,
            "skipped_quota_count": 0,
            "last_skip_reason": None,
            "last_skip_at": None,
        })


def _register_repair_target(code: str, now_monotonic: Optional[float] = None) -> None:
    """記住最近開過的股票；背景巡檢只處理這些實際有人看的 K 線。"""
    with _cache_lock:
        _repair_targets[code] = now_monotonic if now_monotonic is not None else time.monotonic()


def _is_transient_session_error(error: Any) -> bool:
    message = str(error or "").lower()
    return any(marker in message for marker in (
        "sessionnotestablished",
        "session not established",
        "notready",
        "unable to wait for session",
    ))


def _request_session_recovery(service: Any, error: Any) -> bool:
    if not _is_transient_session_error(error):
        return False
    recover = getattr(service, "recover_transient_p2p_session", None)
    if not callable(recover):
        return False
    try:
        return recover(f"K 線歷史回補連線異常：{error}") is not False
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock KBar] 觸發行情連線自動復原失敗: %s", exc)
        return False


def _get_code_lock(code: str) -> threading.Lock:
    with _cache_lock:
        lock = _code_locks.get(code)
        if lock is None:
            lock = threading.Lock()
            _code_locks[code] = lock
        return lock


def _default_service() -> Any:
    from quote_service import get_quote_service

    return get_quote_service()


def _default_hub() -> Any:
    from market_data_hub import get_market_data_hub

    return get_market_data_hub()


def _resolve_stock_contract(service: Any, code: str) -> Any:
    """沿用 QuoteService 的股票合約解析；測試 fake service 也可覆寫。"""
    resolver = getattr(service, "_resolve_stock_contract", None)
    if callable(resolver):
        return resolver(code)

    api = getattr(service, "api", None)
    if api is None:
        return None
    return resolve_stock_contract(api, code)


def _safe_bar(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    try:
        ts = int(raw.get("ts"))
        open_ = float(raw.get("open"))
        high = float(raw.get("high"))
        low = float(raw.get("low"))
        close = float(raw.get("close"))
        volume = max(0, int(raw.get("volume", 0) or 0))
        tick_count = max(0, int(raw.get("tick_count", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        return None
    if ts <= 0 or min(open_, high, low, close) <= 0:
        return None
    result = {
        "ts": ts,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "tick_count": tick_count,
    }
    optional_volume_fields = (
        "buy_volume",
        "sell_volume",
        "neutral_volume",
        "main_buy_volume",
        "main_sell_volume",
        "main_tick_count",
    )
    for field in optional_volume_fields:
        if field in raw:
            try:
                result[field] = max(0, int(raw.get(field, 0) or 0))
            except (TypeError, ValueError, OverflowError):
                result[field] = 0
    for field in ("main_buy_amount", "main_sell_amount", "big_buy_amount", "big_sell_amount"):
        if field in raw:
            try:
                result[field] = max(0, round(float(raw.get(field, 0) or 0)))
            except (TypeError, ValueError, OverflowError):
                result[field] = 0
    if "main_net_volume" in raw:
        try:
            result["main_net_volume"] = int(raw.get("main_net_volume", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            result["main_net_volume"] = 0
    if "main_net_amount" in raw:
        try:
            result["main_net_amount"] = round(float(raw.get("main_net_amount", 0) or 0))
        except (TypeError, ValueError, OverflowError):
            result["main_net_amount"] = 0
    if "main_force_available" in raw:
        result["main_force_available"] = bool(raw.get("main_force_available"))
    if "total_amount" in raw:
        # 大戶力%的分母；漏掉這個欄位的話，即使live bar本身有正確的累計
        # 成交額，經過這裡過濾後還是會在main_force_bars裡消失變回0，讓
        # 熱門股也一直卡在「資料累積中」出不去(即使total_amount<=0，也要
        # 保留鍵本身，讓呼叫端能跟「這個欄位根本沒有」區分開來)。
        try:
            result["total_amount"] = max(0.0, round(float(raw.get("total_amount", 0) or 0)))
        except (TypeError, ValueError, OverflowError):
            result["total_amount"] = 0
    return result


def _field_values(payload: Any, *names: str) -> list[Any]:
    """讀取 Shioaji Ticks 的欄位；同時支援物件屬性與 Mapping。"""
    for name in names:
        value = payload.get(name) if isinstance(payload, Mapping) else getattr(payload, name, None)
        if value is None:
            continue
        try:
            return list(value)
        except TypeError:
            return []
    return []


def _shioaji_tick_to_ms(value: Any) -> Optional[int]:
    """把 Shioaji 歷史 tick 的台灣牆鐘 timestamp 轉為真正 UTC epoch ms。"""
    kbar_start = shioaji_kbar_close_to_start_ms(value)
    return kbar_start + ONE_MIN_MS if kbar_start is not None else None


def _fetch_historical_ticks(api: Any, contract: Any, trade_date: str) -> Any:
    """要求整日逐筆；舊版／測試替身若無 AllDay enum 則沿用預設查詢。"""
    kwargs: dict[str, Any] = {
        "contract": contract,
        "date": trade_date,
    }
    try:
        import shioaji as sj

        query_types = getattr(getattr(sj, "constant", None), "TicksQueryType", None)
        all_day = getattr(query_types, "AllDay", None)
        if all_day is not None:
            kwargs["query_type"] = all_day
    except Exception:
        pass
    return api.ticks(**kwargs)


def _historical_tick_metrics(
    ticks: Any,
    *,
    trade_date: str,
) -> dict[int, dict[str, Any]]:
    """將歷史逐筆成交依 1 分鐘彙總成內外盤與主力大單統計（單位：張）。"""
    timestamps = _field_values(ticks, "ts", "datetime")
    closes = _field_values(ticks, "close", "Close")
    volumes = _field_values(ticks, "volume", "Volume")
    tick_types = _field_values(ticks, "tick_type", "TickType")
    amounts = _field_values(ticks, "amount", "Amount")
    simtrades = _field_values(ticks, "simtrade", "Simtrade")
    size = min(len(timestamps), len(closes), len(volumes))
    metrics: dict[int, dict[str, Any]] = {}
    big_ticks: list[tuple[int, str, int, float]] = []

    for index in range(size):
        ts_ms = _shioaji_tick_to_ms(timestamps[index])
        if ts_ms is None or taipei_trade_date(ts_ms) != trade_date:
            continue
        minute_of_day = taipei_minute_of_day(ts_ms)
        if minute_of_day < 9 * 60 or minute_of_day > 13 * 60 + 30:
            continue
        if index < len(simtrades) and bool(simtrades[index]):
            continue
        try:
            close = float(closes[index])
            volume = max(0, int(volumes[index] or 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if close <= 0 or volume <= 0:
            continue

        tick_type: Any = tick_types[index] if index < len(tick_types) else 0
        tick_type = getattr(tick_type, "value", tick_type)
        try:
            tick_type = int(tick_type)
        except (TypeError, ValueError, OverflowError):
            tick_type = 0
        amount: Any = amounts[index] if index < len(amounts) else 0
        minute_ts = ts_ms - (ts_ms % ONE_MIN_MS)
        row = metrics.setdefault(minute_ts, {
            "buy_volume": 0,
            "sell_volume": 0,
            "neutral_volume": 0,
            "main_buy_volume": 0,
            "main_sell_volume": 0,
            "main_net_volume": 0,
            "main_buy_amount": 0.0,
            "main_sell_amount": 0.0,
            "main_net_amount": 0.0,
            "main_tick_count": 0,
            "tick_count": 0,
            "main_force_available": True,
            "total_amount": 0.0,
            "big_buy_amount": 0.0,
            "big_sell_amount": 0.0,
        })
        side = _trade_side({"tick_type": tick_type})
        row[f"{side}_volume"] += volume
        try:
            tick_amount = max(0.0, float(amount or 0))
        except (TypeError, ValueError, OverflowError):
            tick_amount = 0.0
        if tick_amount <= 0:
            tick_amount = close * volume * 1000
        # 大戶力%的分母是「當日累計成交額」，不是只算大單；每一筆(不論是
        # 不是主力大單)都要計入，才會跟即時tick路徑(market_data_hub.py的
        # BarAggregator)算出來的total_amount口徑一致。這裡先存單一分鐘的
        # 增量，收尾時再依時間順序累加成「累計到當下」。
        row["total_amount"] += tick_amount
        is_main_force = _is_main_force_trade({
            "close": close,
            "volume": volume,
            "amount": amount,
        })
        if is_main_force and side in {"buy", "sell"}:
            row[f"main_{side}_volume"] += volume
            row[f"main_{side}_amount"] += tick_amount
            row["main_tick_count"] += 1
        row["tick_count"] += 1
        big_ticks.append((ts_ms, side, volume, tick_amount))

    _attach_big_holder(metrics, big_ticks)
    for row in metrics.values():
        row["main_net_volume"] = row["main_buy_volume"] - row["main_sell_volume"]
        row["main_buy_amount"] = round(row["main_buy_amount"])
        row["main_sell_amount"] = round(row["main_sell_amount"])
        row["main_net_amount"] = row["main_buy_amount"] - row["main_sell_amount"]

    # total_amount要是「累計到當下」而不是單一分鐘的量；先依分鐘桶的時間
    # 順序排好再累加，不能依賴Shioaji歷史ticks() API本身回傳的順序。
    running_total = 0.0
    for minute_ts in sorted(metrics):
        running_total += metrics[minute_ts]["total_amount"]
        metrics[minute_ts]["total_amount"] = round(running_total)
    return metrics


def _attach_big_holder(
    metrics: dict[int, dict[str, Any]],
    ticks: list[tuple[int, str, int, float]],
) -> None:
    """老師版大戶（跟 market_data_hub.Bar 同一套）：同一秒、同方向的成交併成一筆，滿 BIG_HOLDER_MIN_LOTS 張
    才算大戶買／賣；當天第一筆（09:05 前，開盤集合競價）一律算大戶賣。結果加到該秒所在的 1 分鐘。"""
    if not ticks:
        return
    ticks = sorted(ticks, key=lambda tick: tick[0])
    first_ts, _first_side, _first_volume, first_amount = ticks[0]
    rest = ticks
    if taipei_minute_of_day(first_ts) < BIG_HOLDER_OPENING_BEFORE_MINUTE:
        metrics[first_ts - (first_ts % ONE_MIN_MS)]["big_sell_amount"] += first_amount
        rest = ticks[1:]
    seconds: dict[tuple[int, str], list[float]] = {}
    for ts_ms, side, volume, amount in rest:
        if side not in {"buy", "sell"}:
            continue
        slot = seconds.setdefault((ts_ms // 1000, side), [0, 0.0])
        slot[0] += volume
        slot[1] += amount
    for (sec, side), (volume, amount) in seconds.items():
        if volume >= BIG_HOLDER_MIN_LOTS:
            minute_ts = sec * 1000 - (sec * 1000 % ONE_MIN_MS)
            metrics[minute_ts][f"big_{side}_amount"] += amount
    for row in metrics.values():
        row["big_buy_amount"] = round(row["big_buy_amount"])
        row["big_sell_amount"] = round(row["big_sell_amount"])


def _attach_tick_metrics(
    bars_1m: list[dict[str, Any]],
    metrics: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        {**bar, **metrics[bar["ts"]]} if bar.get("ts") in metrics else dict(bar)
        for bar in bars_1m
    ]


def _is_formal_stock_bar(ts_ms: int, interval: str, trade_date: str) -> bool:
    if taipei_trade_date(ts_ms) != trade_date:
        return False
    minute = taipei_minute_of_day(ts_ms)
    if interval == "1m":
        # 收盤撮合可能形成 13:30 起始標記；沿用既有 V7 1m 顯示行為。
        return 9 * 60 <= minute <= 13 * 60 + 30
    # 5m 正式最後一根為 13:25~13:30。
    return 9 * 60 <= minute < 13 * 60 + 30


def _merge_bars(
    history: list[dict[str, Any]],
    live: list[dict[str, Any]],
    *,
    interval: str,
    trade_date: str,
) -> list[dict[str, Any]]:
    """history 先放、live 後放；即時 OHLCV 覆蓋，同分鐘歷史主力欄位可保留。"""
    merged: dict[int, dict[str, Any]] = {}
    for source in (history, live):
        for raw in source:
            bar = _safe_bar(raw)
            if bar is None or not _is_formal_stock_bar(bar["ts"], interval, trade_date):
                continue
            existing = merged.get(bar["ts"])
            if existing is not None:
                merged[bar["ts"]] = {**existing, **bar}
            else:
                merged[bar["ts"]] = bar
    return [merged[ts] for ts in sorted(merged)]


def _in_live_stock_session(now_ms: int) -> bool:
    """台股盤中（09:00～13:35，多留 5 分鐘讓最後一根收完）。"""
    moment = datetime.fromtimestamp(now_ms / 1000, TW_TZ)
    if not is_trading_day(moment):
        return False
    minute = moment.hour * 60 + moment.minute
    return 9 * 60 <= minute <= 13 * 60 + 35


def _fast_current_bars(
    code: str,
    trade_date: str,
    *,
    service: Any,
    now_ms: int,
    monotonic_fn: Callable[[], float],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """沒有即時 Tick 的股票：只抓今天 kbars（含進行中那一根），20 秒內重複讀取用快取。

    回傳 (1 分K, 5 分K, 這次有沒有真的抓)。抓不到或忙碌時回上一份，不讓圖表請求卡住。
    """
    now = monotonic_fn()
    with _fast_lock:
        cached = _fast_cache.get(code)
    if cached is not None and cached[0] != trade_date:
        cached = None
    if cached is not None and now - cached[1] < FAST_KBARS_REFRESH_SECONDS:
        return cached[2], cached[3], False
    stale_1m, stale_5m = (cached[2], cached[3]) if cached is not None else ([], [])
    api = getattr(service, "api", None)
    if api is None or not bool(getattr(getattr(service, "state", None), "logged_in", False)):
        return stale_1m, stale_5m, False
    if not _fast_slots.acquire(blocking=False):
        return stale_1m, stale_5m, False
    try:
        contract = _resolve_stock_contract(service, code)
        if contract is None:
            return stale_1m, stale_5m, False
        try:
            kbars = api.kbars(contract=contract, start=trade_date, end=trade_date)
            bars_1m = normalize_kbars_1m(kbars, trade_date=trade_date, include_current=True, now_ms=now_ms, drop_untraded_open=True)
            bars_5m = aggregate_1m_to_5m(bars_1m, include_current=True, now_ms=now_ms)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Stock KBar] %s 盤中快速 kbars 失敗: %s", code, exc)
            bars_1m, bars_5m = stale_1m, stale_5m   # 失敗也記時間，20 秒內不再重打
        with _fast_lock:
            _fast_cache[code] = (trade_date, monotonic_fn(), bars_1m, bars_5m)
            while len(_fast_cache) > FAST_KBARS_MAX_CODES:
                _fast_cache.pop(min(_fast_cache, key=lambda key: _fast_cache[key][1]))
        return bars_1m, bars_5m, True
    finally:
        _fast_slots.release()


def _cached_entry(code: str, trade_date: str, now_monotonic: float) -> Optional[_HistoryEntry]:
    with _cache_lock:
        entry = _history_cache.get(code)
    if entry is None or entry.trade_date != trade_date:
        return None
    if not entry.ok and now_monotonic - entry.fetched_at_monotonic >= RETRY_AFTER_SECONDS:
        return None
    return entry


def _store_entry(code: str, entry: _HistoryEntry) -> _HistoryEntry:
    with _cache_lock:
        previous = _history_cache.get(code)
        # A queued repair of an earlier date must not replace today's live cache.
        if previous is not None and previous.trade_date > entry.trade_date:
            return entry
        if (not entry.ok and previous is not None
                and previous.trade_date == entry.trade_date and previous.bars_1m):
            entry = replace(entry, bars_1m=previous.bars_1m, bars_5m=previous.bars_5m,
                            close_match_io=previous.close_match_io)
        previous_codes = set(_history_cache)
        _history_cache[code] = entry
        # A capacity eviction must not cause background repairs to immediately
        # fetch the discarded history again. Opening that chart registers it anew.
        for evicted in previous_codes - _history_cache.keys():
            _repair_targets.pop(evicted, None)
    return entry


def _deferred_history(code: str, trade_date: str, now: float, error: str) -> _HistoryEntry:
    with _cache_lock:
        previous = _history_cache.get(code)
        if previous is not None and previous.trade_date == trade_date:
            return replace(previous, ok=False, error=error, deferred=True)
    return _HistoryEntry(trade_date, [], [], now, False, error, deferred=True)


def _bootstrap_history(
    code: str,
    trade_date: str,
    *,
    service: Any,
    now_ms: int,
    monotonic_fn: Callable[[], float],
) -> _HistoryEntry:
    global _session_retry_at
    now = monotonic_fn()
    with _cache_lock:
        cooling_down = now < _session_retry_at
    if cooling_down:
        return _deferred_history(code, trade_date, now, "歷史連線稍後重試；即時行情持續顯示")
    if not _history_slots.acquire(blocking=False):
        return _deferred_history(code, trade_date, now, "歷史回補處理中；即時行情持續顯示")
    try:
        # 今日 kbars＋逐筆是最吃額度的（每檔每 3 分鐘重抓一次）：剩不到保留額度就先停，把額度留給收盤後訊號校正。
        quota_error = history_quota.check_background(getattr(service, "api", None), reserve_bytes=INTERACTIVE_RESERVE_BYTES)
        if quota_error:
            return _deferred_history(code, trade_date, now, quota_error)
        entry = _bootstrap_history_once(
            code, trade_date, service=service, now_ms=now_ms, monotonic_fn=monotonic_fn,
        )
        if _is_transient_session_error(entry.error) or _is_transient_session_error(entry.main_force_error):
            with _cache_lock:
                _session_retry_at = max(_session_retry_at, monotonic_fn() + RETRY_AFTER_SECONDS)
        return entry
    finally:
        _history_slots.release()


def _bootstrap_history_once(
    code: str,
    trade_date: str,
    *,
    service: Any,
    now_ms: int,
    monotonic_fn: Callable[[], float],
) -> _HistoryEntry:
    api = getattr(service, "api", None)
    logged_in = bool(getattr(getattr(service, "state", None), "logged_in", False))
    if api is None or not logged_in:
        return _store_entry(
            code,
            _HistoryEntry(
                trade_date=trade_date,
                bars_1m=[],
                bars_5m=[],
                fetched_at_monotonic=monotonic_fn(),
                ok=False,
                error="Shioaji 尚未登入",
            ),
        )

    contract = _resolve_stock_contract(service, code)
    if contract is None:
        return _store_entry(
            code,
            _HistoryEntry(
                trade_date=trade_date,
                bars_1m=[],
                bars_5m=[],
                fetched_at_monotonic=monotonic_fn(),
                ok=False,
                error=f"找不到股票合約：{code}",
            ),
        )

    try:
        kbars = api.kbars(contract=contract, start=trade_date, end=trade_date)
        bars_1m = normalize_kbars_1m(
            kbars,
            trade_date=trade_date,
            include_current=False,
            now_ms=now_ms,
            drop_untraded_open=True,
        )
        main_force_ok = False
        main_force_error: Optional[str] = None
        close_match_io: Optional[dict[str, int]] = None
        close_match: Optional[dict[str, Any]] = None
        try:
            ticks = _fetch_historical_ticks(api, contract, trade_date)
            metrics = _historical_tick_metrics(ticks, trade_date=trade_date)
            bars_1m = _attach_tick_metrics(bars_1m, metrics)
            close_metrics = metrics.get(_trade_date_ms(trade_date, 13, 30))
            if close_metrics:
                close_match_io = {key: int(close_metrics.get(key, 0) or 0) for key in _IO_KEYS}
                close_match = dict(close_metrics)
            main_force_ok = bool(metrics)
            if not main_force_ok:
                main_force_error = "Shioaji 今日 ticks 暫無資料"
        except Exception as exc:
            main_force_error = str(exc)
            _request_session_recovery(service, exc)
            logger.warning("[Stock Main Force] %s 歷史逐筆回補失敗: %s", code, exc)
        bars_5m = aggregate_1m_to_5m(
            bars_1m,
            include_current=False,
            now_ms=now_ms,
        )
        ok = bool(bars_1m)
        entry = _HistoryEntry(
            trade_date=trade_date,
            bars_1m=bars_1m,
            bars_5m=bars_5m,
            fetched_at_monotonic=monotonic_fn(),
            ok=ok,
            error=None if ok else "Shioaji 今日 Kbars 暫無資料",
            main_force_ok=main_force_ok,
            main_force_error=main_force_error,
            close_match_io=close_match_io,
            close_match=close_match,
        )
        _store_entry(code, entry)
        logger.info(
            "[Stock KBar] %s 歷史補齊完成: 1m=%d, 5m=%d, main_force=%s, date=%s",
            code,
            len(bars_1m),
            len(bars_5m),
            main_force_ok,
            trade_date,
        )
        return entry
    except Exception as exc:
        logger.warning("[Stock KBar] %s 歷史補齊失敗: %s", code, exc)
        recovery_triggered = _request_session_recovery(service, exc)
        return _store_entry(
            code,
            _HistoryEntry(
                trade_date=trade_date,
                bars_1m=[],
                bars_5m=[],
                fetched_at_monotonic=monotonic_fn(),
                ok=False,
                error=(
                    f"{exc}（已啟動行情連線自動復原）"
                    if recovery_triggered else str(exc)
                ),
            ),
        )


def _main_force_save_bars(
    bars: list[dict[str, Any]],
    entry: _HistoryEntry,
    interval: str,
    partial_ts: Any = None,
) -> list[dict[str, Any]]:
    """要寫進 main_force_bars 的那份（2026-12-21 使用者：後端存內外盤）；只改落盤的內外盤欄位，回給圖表的 K 棒不動。
    1. 歷史（kbars＋整天逐筆，只有已經收完的 K 棒）有內外盤的那幾根，內外盤用歷史的：剛訂閱、只收到後半根的即時那根
       不能蓋掉完整的（圖表照舊是即時蓋歷史）。
    2. 5 分K 13:25 那根加上 13:30 收盤撮合：即時路徑本來就把收盤撮合併進這根（market_data_hub），歷史 1 分K 沒有 13:30 那根，
       不補的話回補／巡檢寫進去的這根少了收盤撮合，跟即時收到的口徑不一樣。平常 13:25～13:30 只有試撮、沒有成交，歷史根本
       沒有 13:25 那根，這裡不補（這根從即時路徑來）；單日回補另外用 _with_close_match_bar 補出這根（2026-12-29）。
       1 分K 的 13:30 那根本來就不存，兩條路徑都不含。
    3. 不在歷史裡、又是即時這個程序第一根只收到一部分逐筆的那根（partial_ts，見 MarketDataHub.io_partial_bar_ts）標成不完整。"""
    from main_force_store import IO_PARTIAL_KEY

    history_io: dict[int, dict[str, int]] = {}
    for bar in (entry.bars_5m if interval == "5m" else entry.bars_1m):
        if "buy_volume" not in bar or "sell_volume" not in bar:
            continue
        try:
            history_io[int(bar["ts"])] = {key: max(0, int(bar.get(key, 0) or 0)) for key in _IO_KEYS}
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if interval == "5m" and entry.close_match_io:
        last_ts = _trade_date_ms(entry.trade_date, 13, 25)
        if last_ts in history_io:
            history_io[last_ts] = {
                key: history_io[last_ts][key] + max(0, int(entry.close_match_io.get(key, 0) or 0)) for key in _IO_KEYS
            }
    if not isinstance(partial_ts, int) or isinstance(partial_ts, bool):
        partial_ts = None
    out: list[dict[str, Any]] = []
    for bar in bars:
        ts = bar.get("ts") if isinstance(bar, dict) else None
        if ts in history_io:
            bar = {**bar, **history_io[ts]}
        elif partial_ts is not None and ts == partial_ts:
            bar = {**bar, IO_PARTIAL_KEY: True}
        out.append(bar)
    return out


_CLOSE_MATCH_SUM_KEYS = ("main_buy_volume", "main_sell_volume", "main_net_volume", "main_buy_amount", "main_sell_amount",
                         "main_net_amount", "main_tick_count", "big_buy_amount", "big_sell_amount")


def _with_close_match_bar(bars: list[dict[str, Any]], entry: _HistoryEntry) -> list[dict[str, Any]]:
    """單日回補要寫進 main_force_bars 的 5 分K：13:25 那根補成「13:25～13:29＋13:30 收盤撮合」，跟即時路徑同一個口徑。
    2026-12-29：歷史 1 分K 沒有 13:30 那根；13:25～13:29 平常只有試撮，永豐會補成量 0、沒有逐筆的 K 棒（冷門股可能整根沒有），
    存檔時當成沒資料跳過 → 即時那份多算兩三倍的日子，收盤撮合那筆大量補完還是錯的；只靠回補的日子則是少這根。
    bars 是 _main_force_save_bars 的結果（有逐筆的那根，內外盤已經加過收盤撮合）。"""
    close = entry.close_match
    if not close or any(bar.get("ts") == _trade_date_ms(entry.trade_date, 13, 30) for bar in entry.bars_1m):
        return bars   # 沒有收盤撮合的逐筆，或 1 分K 自己就有 13:30 那根（已經併進 5 分K）
    last_ts = _trade_date_ms(entry.trade_date, 13, 25)
    out = [dict(bar) for bar in bars]
    for bar in out:
        if bar.get("ts") == last_ts:
            if not bar.get("main_force_available"):      # 那 5 分鐘沒有逐筆：這根就只有收盤撮合
                bar.update({**close, "ts": last_ts})
                return out
            for key in _CLOSE_MATCH_SUM_KEYS:
                bar[key] = (bar.get(key) or 0) + (close.get(key) or 0)
            bar["total_amount"] = max(bar.get("total_amount") or 0, close.get("total_amount") or 0)
            return out
    out.append({**close, "ts": last_ts})
    return out


def _live_io_partial_ts(hub: Any, code: str, interval: str) -> Any:
    """即時這個程序第一根只收到一部分逐筆的 K 棒起點（沒有、或是測試替身沒這個方法就 None）。"""
    getter = getattr(hub, "io_partial_bar_ts", None)
    if not callable(getter):
        return None
    try:
        return getter(code, interval)
    except Exception:  # noqa: BLE001
        return None


def repair_recent_stock_bars_once(
    *,
    service: Any = None,
    now_ms: Optional[int] = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    max_codes: int = REPAIR_BATCH_SIZE,
) -> dict[str, Any]:
    """巡檢最近開過的個股 K 線；失敗每 30 秒重試，成功每 3 分鐘補洞。"""
    service = service if service is not None else _default_service()
    now_value = now_ms if now_ms is not None else int(datetime.now(TW_TZ).timestamp() * 1000)
    trade_date = _latest_weekday_trade_date(now_value)
    now_monotonic = monotonic_fn()
    local_now = datetime.fromtimestamp(now_value / 1000, TW_TZ)
    minute = local_now.hour * 60 + local_now.minute
    active = is_trading_day(local_now) and 8 * 60 + 45 <= minute < 14 * 60 + 35
    with _cache_lock:
        expired = [
            code for code, seen_at in _repair_targets.items()
            if now_monotonic - seen_at > REPAIR_TARGET_TTL_SECONDS
        ]
        for code in expired:
            _repair_targets.pop(code, None)
            _history_cache.pop(code, None)
        candidates: list[tuple[int, float, float, str]] = []
        for code, seen_at in _repair_targets.items():
            entry = _history_cache.get(code)
            if entry is None or entry.trade_date != trade_date:
                candidates.append((0, -seen_at, 0.0, code))
                continue
            age = now_monotonic - entry.fetched_at_monotonic
            threshold = (SUCCESS_REFRESH_SECONDS if entry.ok else RETRY_AFTER_SECONDS) if active else (1800 if entry.ok else 300)
            if age >= threshold:
                candidates.append((0 if not entry.ok else 1, -seen_at, entry.fetched_at_monotonic, code))

    # 先補目前仍在看的失敗圖，再輪巡已成功但到了定期補洞時間的圖。
    selected = [code for _, _, _, code in sorted(candidates)[:max(1, max_codes)]]
    # 2026-12-11 例行檢查：額度低於保留門檻時 _bootstrap_history 一定是「延後」，每 15 秒白跑一輪、狀態還顯示 0 成功 0 失敗。
    # 有要補的才查一次額度（usage 有 60 秒快取）；保留中就整輪跳過、記下原因。
    if selected:
        quota_error = history_quota.check_background(getattr(service, "api", None), reserve_bytes=INTERACTIVE_RESERVE_BYTES)
        if quota_error:
            with _cache_lock:
                _repair_state["last_run_at"] = datetime.now(TW_TZ).isoformat(timespec="seconds")
                _repair_state["skipped_quota_count"] = int(_repair_state.get("skipped_quota_count") or 0) + 1
                _repair_state["last_skip_reason"] = quota_error
                _repair_state["last_skip_at"] = _repair_state["last_run_at"]
                tracked_count = len(_repair_targets)
                failed_count = sum(1 for entry in _history_cache.values() if not entry.ok)
            return {
                "trackedCount": tracked_count, "checkedCount": 0, "repairedCount": 0, "repairedCodes": [],
                "failedCount": failed_count, "errors": {}, "deferredCodes": [], "skippedQuota": quota_error,
            }
    repaired: list[str] = []
    deferred: list[str] = []
    errors: dict[str, str] = {}
    for code in selected:
        lock = _get_code_lock(code)
        if not lock.acquire(blocking=False):
            continue
        try:
            entry = _bootstrap_history(
                code,
                trade_date,
                service=service,
                now_ms=now_value,
                monotonic_fn=monotonic_fn,
            )
            if entry.ok:
                repaired.append(code)
                try:
                    from main_force_store import save_main_force_bars
                    save_main_force_bars(code, "1m", _main_force_save_bars(entry.bars_1m, entry, "1m"))
                    save_main_force_bars(code, "5m", _main_force_save_bars(entry.bars_5m, entry, "5m"))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[Stock Main Force] %s 巡檢回補落盤失敗: %s", code, exc)
            elif entry.deferred:
                deferred.append(code)
            else:
                errors[code] = str(entry.error or "歷史 K 線暫無資料")
        finally:
            lock.release()

    with _cache_lock:
        _repair_state["last_run_at"] = datetime.now(TW_TZ).isoformat(timespec="seconds")
        _repair_state["last_repaired_codes"] = repaired
        _repair_state["attempt_count"] = int(_repair_state["attempt_count"]) + len(selected)
        _repair_state["success_count"] = int(_repair_state["success_count"]) + len(repaired)
        _repair_state["deferred_count"] = int(_repair_state.get("deferred_count") or 0) + len(deferred)
        tracked_count = len(_repair_targets)
        failed_count = sum(1 for entry in _history_cache.values() if not entry.ok)
    return {
        "trackedCount": tracked_count,
        "checkedCount": len(selected),
        "repairedCount": len(repaired),
        "repairedCodes": repaired,
        "failedCount": failed_count,
        "errors": errors,
        "deferredCodes": deferred,
    }


def stock_bar_repair_status() -> dict[str, Any]:
    with _cache_lock:
        failed = {
            code: str(entry.error or "")
            for code, entry in _history_cache.items()
            if not entry.ok
        }
        return {
            "trackedCount": len(_repair_targets),
            "failedCount": len(failed),
            "failedCodes": list(sorted(failed))[:50],
            **_repair_state,
        }


def backfill_main_force_date(
    stock_code: str,
    trade_date: str,
    *,
    service: Any = None,
    now_ms: Optional[int] = None,
) -> dict[str, Any]:
    """用 Shioaji 真實 Kbars/ticks 回補指定交易日，無 ticks 時不建立假資料。"""
    code = str(stock_code).strip().upper()
    datetime.strptime(trade_date, "%Y-%m-%d")
    service = service if service is not None else _default_service()
    # 歷史日期的 include_current 判斷需使用該日收盤後時間。
    effective_now = now_ms or int(datetime.now(TW_TZ).timestamp() * 1000)
    entry = _bootstrap_history(
        code, trade_date, service=service, now_ms=effective_now, monotonic_fn=time.monotonic,
    )
    saved_1m = saved_5m = 0
    closing_bar = entry.main_force_ok and bool(entry.close_match)
    if entry.main_force_ok:
        from main_force_store import save_main_force_bars
        saved_1m = save_main_force_bars(code, "1m", _main_force_save_bars(entry.bars_1m, entry, "1m"))
        saved_5m = save_main_force_bars(code, "5m", _with_close_match_bar(_main_force_save_bars(entry.bars_5m, entry, "5m"), entry))
    return {
        "code": code, "trade_date": trade_date, "history_ok": entry.ok,
        "main_force_ok": entry.main_force_ok, "error": entry.main_force_error or entry.error,
        "saved_1m": saved_1m, "saved_5m": saved_5m, "closing_bar": closing_bar,
    }


_STORED_SKIP_KEYS = frozenset({"trade_date", "ts", "buy_volume", "sell_volume", "neutral_volume"})


def _stored_today_bars_5m(code: str, trade_date: str) -> list[dict[str, Any]]:
    """資料庫裡這檔 trade_date 已經存好的 5 分K：開高低收量來自 bars_5m（即時路徑每根走完就存、收盤後校正會重寫），
    主力欄位來自 main_force_bars（有的話併上去）。讀不到就回空的，不影響原本流程。"""
    try:
        from stock_bars_5m_store import load_stock_bars_5m_on

        bars = load_stock_bars_5m_on(code, trade_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock KBar] %s 讀資料庫今天 5 分K 失敗: %s", code, exc)
        return []
    if not bars:
        return []
    try:
        from main_force_store import load_main_force_bars

        force = {int(row["ts"]): row for row in load_main_force_bars(code, "5m", trade_date=trade_date)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Stock KBar] %s 讀資料庫主力副圖失敗: %s", code, exc)
        force = {}
    out: list[dict[str, Any]] = []
    for bar in bars:
        row = {**bar, "tick_count": 0}
        extra = force.get(int(bar["ts"]))
        if extra:
            # 2026-12-21 使用者（後端存內外盤）：load_main_force_bars 現在也會帶 buy_volume／sell_volume／neutral_volume；
            # 這條備援只併主力欄位、維持原本給圖表的 K 棒內容，內外盤不併進來。
            row.update({key: value for key, value in extra.items() if key not in _STORED_SKIP_KEYS})
        out.append(row)
    return out


def get_resilient_stock_bars(
    stock_code: str,
    interval: str,
    *,
    service: Any = None,
    hub: Any = None,
    now_ms: Optional[int] = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """取得可跨 Railway 重啟復原的今日個股 1m/5m K 棒。"""
    code = str(stock_code).strip().upper()
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")

    service = service if service is not None else _default_service()
    hub = hub if hub is not None else _default_hub()
    now_value = now_ms if now_ms is not None else int(datetime.now(TW_TZ).timestamp() * 1000)
    trade_date = _latest_weekday_trade_date(now_value)
    _register_repair_target(code, monotonic_fn())

    subscription: Any = None
    try:
        subscription = service.ensure_stock_subscriptions([code])
    except Exception as exc:
        logger.warning("[Stock KBar] %s 自動訂閱失敗: %s", code, exc)
        subscription = {"requested": [code], "failed": {code: str(exc)}}

    now_monotonic = monotonic_fn()
    entry = _cached_entry(code, trade_date, now_monotonic)
    if entry is None:
        lock = _get_code_lock(code)
        if lock.acquire(blocking=False):
            # 1m/5m 可能同時進來；進鎖後再查一次避免雙重 kbars()。
            try:
                entry = _cached_entry(code, trade_date, monotonic_fn())
                if entry is None:
                    entry = _bootstrap_history(
                        code,
                        trade_date,
                        service=service,
                        now_ms=now_value,
                        monotonic_fn=monotonic_fn,
                    )
            finally:
                lock.release()
        else:
            entry = _deferred_history(code, trade_date, now_monotonic, "此股歷史回補處理中")

    if interval == "1m":
        history = entry.bars_1m
        live = list(hub.get_live_bars_1m(code) or [])
    else:
        history = entry.bars_5m
        live = list(hub.get_live_bars(code) or [])

    fast_kbars = False
    if not live and entry.ok and _in_live_stock_session(now_value):
        fast_1m, fast_5m, _ = _fast_current_bars(
            code, trade_date, service=service, now_ms=now_value, monotonic_fn=monotonic_fn,
        )
        fast = fast_1m if interval == "1m" else fast_5m
        if fast:
            # kbars 的開高低收量蓋過歷史那份（歷史的主力欄位留著）；進行中那一根也補上
            history = _merge_bars(history, fast, interval=interval, trade_date=trade_date)
            fast_kbars = True

    bars = _merge_bars(history, live, interval=interval, trade_date=trade_date)
    # API 被讀取時也立即落盤，避免尚未等到背景收集週期就重啟而遺失（只存這次真的抓到／即時的，資料庫讀回來的不再寫回去）。
    if bars:
        try:
            from main_force_store import save_main_force_bars
            # 落盤那份的內外盤：歷史有的那根用歷史的、即時只收到一部分的那根標不完整（見 _main_force_save_bars）；回給圖表的 bars 不變
            save_main_force_bars(code, interval, _main_force_save_bars(
                bars, entry, interval, _live_io_partial_ts(hub, code, interval),
            ))
        except Exception as exc:
            logger.warning("[Stock Main Force] %s %s 永久保存失敗: %s", code, interval, exc)
    # 2026-12-11 例行檢查：額度低於保留門檻時 _bootstrap_history 回空的「延後」，重啟後 Hub 也是空的 → 整晚 0 根，
    # 網站一直重試。今天的 kbars 拿不到就先用資料庫存好的今天 5 分K 頂著（即時那幾根照樣蓋過去）。
    # 1 分K 沒有存開高低收，只能等 kbars／即時。
    stored_count = 0
    if interval == "5m" and not history:
        stored = _stored_today_bars_5m(code, trade_date)
        if stored:
            stored_count = len(stored)
            bars = _merge_bars(stored, bars, interval=interval, trade_date=trade_date)
    return {
        "status": "ok",
        "code": code,
        "interval": interval,
        "bar_count": len(bars),
        "bars": bars,
        "bootstrap": {
            "trade_date": trade_date,
            "history_1m": len(entry.bars_1m),
            "history_5m": len(entry.bars_5m),
            "stored_5m": stored_count,
            "live_count": len(live),
            "fast_kbars": fast_kbars,
            "history_ok": entry.ok,
            "error": entry.error,
            "main_force_history_ok": entry.main_force_ok,
            "main_force_error": entry.main_force_error,
            "auto_repair": {
                "enabled": True,
                "waiting": not entry.ok,
                "retry_after_seconds": RETRY_AFTER_SECONDS if not entry.ok else SUCCESS_REFRESH_SECONDS,
            },
            "subscription": subscription,
            "source": "shioaji_kbars+shioaji_ticks+realtime_hub" + ("+db_bars_5m" if stored_count else ""),
        },
    }
