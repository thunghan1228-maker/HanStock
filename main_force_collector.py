"""每分鐘把所有已訂閱股票的主力副圖 K 棒寫入 Railway Volume。"""

from __future__ import annotations

import logging
import os
import threading
import time

from main_force_store import mark_io_partial, prune_old_bars, purge_out_of_session_bars, save_main_force_batches

logger = logging.getLogger("hanstock.main_force_collector")
POLL_SECONDS = max(30, int(os.getenv("HANSTOCK_MAIN_FORCE_COLLECTOR_SECONDS", "60")))
LATEST_BARS_PER_CYCLE = max(1, int(os.getenv("HANSTOCK_MAIN_FORCE_LATEST_BARS", "2")))
KEEP_DAYS = max(1, int(os.getenv("HANSTOCK_MAIN_FORCE_KEEP_DAYS", "30")))
_started = False
_lock = threading.Lock()
_last_pruned_date: str | None = None


def _maybe_prune_old_bars() -> None:
    """一天只清理一次舊資料，避免每個收集週期都下 DELETE。"""
    global _last_pruned_date
    from otc_index import TW_TZ
    from datetime import datetime

    today = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    if _last_pruned_date == today:
        return
    try:
        deleted = prune_old_bars(KEEP_DAYS)
        if deleted:
            logger.info("主力副圖已清理超過 %s 個交易日的舊資料: %s 筆", KEEP_DAYS, deleted)
        _last_pruned_date = today
    except Exception:  # noqa: BLE001
        logger.exception("主力副圖舊資料清理失敗")


def collect_once(*, service=None, hub=None) -> dict[str, int]:
    if service is None:
        from quote_service import get_quote_service
        service = get_quote_service()
    if hub is None:
        from market_data_hub import get_market_data_hub
        hub = get_market_data_hub()
    codes = list(service.get_active_stock_codes() or [])
    partial_ts = getattr(hub, "io_partial_bar_ts", None)
    rows_1m = []
    rows_5m = []
    for code in codes:
        # 每輪只更新目前棒與前一棒；較早的分鐘已永久保存，不需整天重寫。
        # 2026-12-21 使用者（後端存內外盤）：1 分K 多寫一根。一輪是睡 60 秒＋收集時間，m:58 寫完、下一輪 (m+2):01 才來的話，
        # 最後兩根已經是 m+1、m+2，第 m 分鐘最後那兩秒永遠沒寫到；多寫一根就一定會在它收完以後再寫一次。
        bars_1m = (hub.get_live_bars_1m(code) or [])[-(LATEST_BARS_PER_CYCLE + 1):]
        bars_5m = (hub.get_live_bars(code) or [])[-LATEST_BARS_PER_CYCLE:]
        # 這個程序第一根、訂閱以前就開始的 K 棒只收到一部分逐筆：內外盤標成不完整（見 main_force_store.IO_PARTIAL_KEY）
        if callable(partial_ts):
            bars_1m = mark_io_partial(bars_1m, partial_ts(code, "1m"))
            bars_5m = mark_io_partial(bars_5m, partial_ts(code, "5m"))
        rows_1m.append((code, "1m", bars_1m))
        rows_5m.append((code, "5m", bars_5m))
    saved_1m = save_main_force_batches(rows_1m)
    saved_5m = save_main_force_batches(rows_5m)
    return {"stockCount": len(codes), "saved1m": saved_1m, "saved5m": saved_5m}


def _loop() -> None:
    while True:
        try:
            result = collect_once()
            if result["saved1m"] or result["saved5m"]:
                logger.info("主力副圖已落盤: %s", result)
        except Exception:  # noqa: BLE001
            logger.exception("主力副圖背景保存失敗")
        _maybe_prune_old_bars()
        time.sleep(POLL_SECONDS)


def start_main_force_collector() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        if os.getenv("HANSTOCK_MAIN_FORCE_COLLECTOR_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
            return False
        try:
            purged = purge_out_of_session_bars()
            if purged:
                logger.info("主力副圖已清除盤中連續交易時段外的髒資料: %s 筆", purged)
        except Exception:  # noqa: BLE001
            logger.exception("主力副圖啟動清理失敗")
        threading.Thread(target=_loop, name="hanstock-main-force-collector", daemon=True).start()
        _started = True
        return True
