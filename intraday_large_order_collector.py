"""前後 20 族群即時大單候選訂閱維護器。"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, time as dtime, timedelta, timezone

from intraday_large_order import get_intraday_large_order_monitor, refresh_intraday_large_order_candidates
from reconnect_monitor import tick_session_start
from trading_days import is_trading_day

logger = logging.getLogger("hanstock.intraday_large_order_collector")
POLL_SECONDS = max(5, int(os.getenv("HANSTOCK_INSTANT_LARGE_REFRESH_SECONDS", "15")))
STALE_SECONDS = max(45, int(os.getenv("HANSTOCK_STOCK_TICK_STALE_SECONDS", "90")))
RECOVERY_COOLDOWN_SECONDS = max(
    120,
    int(os.getenv("HANSTOCK_STOCK_TICK_RECOVERY_COOLDOWN_SECONDS", "180")),
)
TW_TZ = timezone(timedelta(hours=8))
PREOPEN_TICKS_FROM = dtime(8, 30)                              # 開盤前試撮從 08:30 開始
PREOPEN_CHECK = (dtime(8, 45), dtime(8, 50))                   # 這 5 分鐘裡看一次（重連約 1～2 分鐘，開盤前來得及）
_started = False
_lock = threading.Lock()
_prepared_at: float | None = None
PREOPEN_SETTLE_SECONDS = 120                                   # 登入、訂閱好至少這麼久還是一筆都沒有才算（剛重新啟動的先等一下）
_preopen_done = ""                   # 今天的盤前檢查做過了（YYYY-MM-DD）
_subscribed_at: float | None = None  # 這個程式第一次看到「已登入、有訂閱」是什麼時候（monotonic）
_last_recovery_at = float("-inf")   # 還沒重連過（0.0 的話，剛開機 monotonic 還不到冷卻秒數，第一次重連會被當成冷卻中跳過）


def _market_session_open(now: datetime | None = None) -> bool:
    """可以判斷「斷流」的時段：交易日盤中（09:00～13:25，跟 reconnect_monitor 同一套），而且開盤已經超過 STALE_SECONDS。

    2026-12-20 例行檢查：原本是平日 08:55～13:35、只看星期幾，收盤後 13:30 最後一筆成交過 90 秒（13:31～13:35）
    一定被判成斷流，登出重登主連線、重建共享連線，正好撞上 13:35 起的回補；平日休市日也每 3 分鐘重登一次。
    開盤那段：沒成交的秒數等於從今天 09:00 起算（昨天收盤到今天開盤那段不算）。"""
    start = tick_session_start(now)
    if start is None:
        return False
    current = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    return current.timestamp() - start > STALE_SECONDS


def _ticks_expected(now: datetime | None = None) -> bool:
    """候選還沒好時的看門狗時段：跟 _market_session_open 一樣（交易日開盤 STALE_SECONDS 後～13:25）。"""
    return _market_session_open(now)


def _recover_if_stock_ticks_stale(service, status: dict) -> dict:
    """盤中候選已就緒卻 90 秒無任何台股 Tick 時，自動重建行情連線。

    2026-11-19：前一晚收盤後重新部署，行情 Session 斷了一整個早上（主連線＋共享池都沒有 Tick，共享池 Session down）。
    候選名單要靠 Tick 算族群排名（要 48 族以上），沒有 Tick 就永遠「waiting_group_snapshot」，看門狗原本只在候選就緒後才檢查，
    變成死結、整個早上都沒重連（12空、905／1+2 突破、大戶力全停）。候選還沒好時，只要有訂閱、開盤後（09:02 起）一筆 Tick 都沒有，也要重連。"""
    global _prepared_at, _last_recovery_at
    monitor = get_intraday_large_order_monitor()
    now_mono = time.monotonic()
    prepared = bool(status.get("prepared"))
    health = service.get_stock_health()
    age = health.get("stock_quote_age_seconds")
    subscribed = int(health.get("active_subscription_count") or 0) > 0
    if not prepared and not (subscribed and _ticks_expected()):
        _prepared_at = None
        monitor.update_status(watchdogState="waiting_candidates")
        return status
    if _prepared_at is None:
        _prepared_at = now_mono

    stale = age is None or float(age) > STALE_SECONDS
    monitor.update_status(
        watchdogState=("stale" if stale else "healthy") if prepared else ("stale_waiting_candidates" if stale else "waiting_candidates"),
        stockQuoteAgeSeconds=age,
        stockQuoteStale=stale,
        stockActiveSubscriptionCount=health.get("active_subscription_count"),
        stockCachedQuoteCount=health.get("cached_quote_count"),
        mainConnectionNeverTicked=bool(health.get("main_connection_never_ticked")),   # 只有主連線斷：reconnect_monitor 只重連主連線，不動共享連線
        watchdogThresholdSeconds=STALE_SECONDS,
    )
    if not _market_session_open() or not stale:
        return status
    if now_mono - _prepared_at < STALE_SECONDS:
        return status
    if now_mono - _last_recovery_at < RECOVERY_COOLDOWN_SECONDS:
        return status

    try:
        from stock_futures_service import get_stock_futures_quote_service

        reason = f"台股即時 Tick 已逾時 {age if age is not None else '無資料'} 秒"
        triggered = get_stock_futures_quote_service().trigger_stale_stock_recovery(
            service,
            reason,
        )
        if triggered:
            _last_recovery_at = now_mono
            monitor.update_status(
                watchdogState="recovering",
                recoveryTriggeredAt=datetime.now(TW_TZ).isoformat(),
                recoveryReason=reason,
            )
            logger.warning("盤中即時大單行情斷流，已啟動自動重連：%s", reason)
    except Exception:
        logger.exception("盤中即時大單行情斷流自動恢復失敗")
    return status


def _check_preopen_session(service, now: datetime | None = None) -> bool:
    """交易日 08:45～08:50：後端啟動後一筆報價都沒收過、試撮開始（08:30）後也還是沒有，開盤前先重連一次（一天最多一次）。回傳有沒有重連。

    2026-12-26 例行檢查：週末部署後行情 Session 斷掉，原本要等開盤後 90 秒（09:03 前後）才發現、再重連一兩分鐘，
    開盤那幾分鐘的大單、主力都沒收到。只要收到任何一檔的試撮就算連線正常。永豐的試撮有時候很少（11/23 只有 2 檔），所以
    啟動後收過報價的（前一天正常）不在這裡重連，照舊交給開盤後的檢查。2026-12-27：共享連線收過、主連線從啟動到現在一筆都沒有，
    就只重連主連線（共享連線好好的，不重建）。每天 08:45 有沒有試撮記在狀態 preopenTicksSeen、preopenTickStocks（幾檔），之後才知道正常的日子會不會是 0。"""
    global _preopen_done, _subscribed_at
    current = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    today = current.strftime("%Y-%m-%d")
    if _subscribed_at is None and int(service.get_stock_health().get("active_subscription_count") or 0) > 0:
        _subscribed_at = time.monotonic()
    if _preopen_done == today or not (PREOPEN_CHECK[0] <= current.time() < PREOPEN_CHECK[1]) or not is_trading_day(current.date()):
        return False
    health = service.get_stock_health()
    if int(health.get("active_subscription_count") or 0) <= 0:
        return False
    age = health.get("stock_quote_age_seconds")
    since = datetime.combine(current.date(), PREOPEN_TICKS_FROM, TW_TZ).timestamp()
    settled = _subscribed_at is not None and time.monotonic() - _subscribed_at >= PREOPEN_SETTLE_SECONDS
    if age is not None and health.get("main_connection_never_ticked"):
        if not settled or not service.recover_transient_p2p_session("盤前主連線啟動後一筆都沒收過，開盤前先重連主連線"):
            return False
        _preopen_done = today
        get_intraday_large_order_monitor().update_status(preopenMainRecoveryAt=current.isoformat(timespec="seconds"))
        logger.warning("盤前主連線啟動後一筆都沒收過（共享連線有），開盤前先重連主連線")
        return True
    if age is not None:
        _preopen_done = today
        monitor = get_intraday_large_order_monitor()
        alive = current.timestamp() - float(age) >= since
        monitor.update_status(preopenCheckedAt=current.isoformat(timespec="seconds"), preopenTicksSeen=alive,
                              preopenTickStocks=health.get("cached_quote_count"))
        if not alive:
            logger.warning("盤前 08:30 起一筆試撮都沒有（啟動後收過報價，先不重連）")
        return False
    if not settled:
        return False
    from stock_futures_service import get_stock_futures_quote_service

    if not get_stock_futures_quote_service().trigger_stale_stock_recovery(service, "盤前試撮一筆都沒有進來，開盤前先重連"):
        return False
    _preopen_done = today
    get_intraday_large_order_monitor().update_status(preopenRecoveryAt=current.isoformat(timespec="seconds"))
    logger.warning("盤前 08:30 起一筆試撮都沒有，開盤前先重連行情")
    return True


def collect_once() -> dict:
    from quote_service import get_quote_service
    service = get_quote_service()
    if not bool(getattr(getattr(service, "state", None), "logged_in", False)):
        return {"prepared": False, "reason": "shioaji_not_ready"}
    try:
        _check_preopen_session(service)
    except Exception:  # noqa: BLE001
        logger.exception("盤前行情連線檢查失敗")
    status = refresh_intraday_large_order_candidates(service)
    get_intraday_large_order_monitor().flush_pending_signals()
    return _recover_if_stock_ticks_stale(service, status)


def collector_status() -> dict:
    return get_intraday_large_order_monitor().status()


def _loop() -> None:
    while True:
        try:
            collect_once()
        except Exception:  # noqa: BLE001
            logger.exception("前後 20 族群即時大單候選更新失敗")
        time.sleep(POLL_SECONDS)


def start_intraday_large_order_collector() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        if os.getenv("HANSTOCK_INSTANT_LARGE_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
            return False
        threading.Thread(target=_loop, name="hanstock-instant-large-order", daemon=True).start()
        _started = True
        return True
