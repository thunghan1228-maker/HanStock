"""巡檢最近開啟過的個股 K 線，遇到缺漏或斷線後自動回補。"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from history_quota import history_quota
from stock_bar_bootstrap import repair_recent_stock_bars_once
from main_force_backfill_jobs import process_main_force_backfill_job

logger = logging.getLogger("hanstock.stock_bar_repair_collector")
POLL_SECONDS = max(10, int(os.getenv("HANSTOCK_STOCK_BAR_REPAIR_SECONDS", "15")))
# 全族群(664檔股票)一次排進回補佇列後，一輪只處理1個工作要跑好幾個小時
# 才能全部補完；每輪多處理幾個，配合既有的history_quota共用額度保護，
# 不會因為調高這個數字就超用Shioaji歷史查詢額度。
BACKFILL_JOBS_PER_CYCLE = max(1, int(os.getenv("HANSTOCK_MAIN_FORCE_BACKFILL_JOBS_PER_CYCLE", "5")))
# 背景回補只能用到「剩餘額度 > 保留值」為止：2026-09-22 實際發生全族群30天
# 回補在早盤就把 Shioaji 一天 500MB 燒到 -4MB，之後櫃買指數歷史、個股K線
# 歷史、收盤後5分K訊號校正整天全部拿不到資料。
BACKFILL_RESERVE_BYTES = max(0, int(float(os.getenv("HANSTOCK_MAIN_FORCE_BACKFILL_RESERVE_MB", "150")) * 1_000_000))
# 2026-12-11 使用者：全族群 30 天主力回補很吃 Shioaji 一天 500MB 的歷史流量，白天跑會把開圖要用的額度吃光
# （12/11 下午只剩 50MB）→ 交易日只在收盤後（預設 13:40～23:59）跑，非交易日整天都可以跑。
# 過了半夜就算隔天的額度，所以不在開盤前跑。巡檢最近開過的個股 K 線（repair_recent_stock_bars_once）不受影響。
BACKFILL_FROM = os.getenv("HANSTOCK_MAIN_FORCE_BACKFILL_FROM", "13:40")
BACKFILL_UNTIL = os.getenv("HANSTOCK_MAIN_FORCE_BACKFILL_UNTIL", "23:59")
TW_TZ = timezone(timedelta(hours=8))
_started = False
_lock = threading.Lock()
_pause_reason: str | None = None
_pause_logged_at = float("-inf")


def backfill_pause_reason() -> str | None:
    return _pause_reason


def repair_collector_running() -> bool:
    """巡檢執行緒真的有啟動（狀態頁原本寫死 stockBarAutoRepairEnabled=false，執行緒明明在跑；2026-12-11 例行檢查）。"""
    return _started


def _backfill_gate(service) -> str | None:
    global _pause_reason, _pause_logged_at
    if service is None:
        from quote_service import get_quote_service
        service = get_quote_service()
    reason = history_quota.check_background(getattr(service, "api", None), reserve_bytes=BACKFILL_RESERVE_BYTES)
    _pause_reason = reason
    if reason and time.monotonic() - _pause_logged_at > 300:
        _pause_logged_at = time.monotonic()
        logger.warning("主力回補暫停: %s", reason)
    return reason


def _hm(text: str, default: int) -> int:
    try:
        hour, minute = str(text).strip().split(":")
        return max(0, min(23 * 60 + 59, int(hour) * 60 + int(minute)))
    except (TypeError, ValueError):
        return default


def backfill_window_open(now: datetime | None = None) -> bool:
    """30 天主力回補可以跑的時段：交易日收盤後（BACKFILL_FROM～BACKFILL_UNTIL），非交易日整天。"""
    current = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    trading = current.weekday() < 5
    if trading:
        try:
            from trading_days import is_trading_day
            trading = bool(is_trading_day(current.date()))
        except Exception:  # noqa: BLE001 — 休市日表讀不到就照平日處理
            pass
    if not trading:
        return True
    minute = current.hour * 60 + current.minute
    return _hm(BACKFILL_FROM, 13 * 60 + 40) <= minute <= _hm(BACKFILL_UNTIL, 23 * 60 + 59)


def collect_once(*, service=None, now: datetime | None = None) -> dict:
    global _pause_reason
    jobs = []
    if not backfill_window_open(now):
        _pause_reason = f"等收盤後再回補（交易日 {BACKFILL_FROM}～{BACKFILL_UNTIL}）"
    elif not _backfill_gate(service):
        for _ in range(BACKFILL_JOBS_PER_CYCLE):
            job = process_main_force_backfill_job(service=service)
            if job is None:
                break
            jobs.append(job)
    if jobs:
        logger.info("指定交易日主力回補: %s", jobs)
    return repair_recent_stock_bars_once(service=service)


def _loop() -> None:
    while True:
        try:
            result = collect_once()
            if result["checkedCount"] or result["failedCount"]:
                logger.info("個股 K 線自動巡檢: %s", result)
        except Exception:  # noqa: BLE001
            logger.exception("個股 K 線自動巡檢失敗")
        time.sleep(POLL_SECONDS)


def start_stock_bar_repair_collector() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        disabled = os.getenv("HANSTOCK_STOCK_BAR_REPAIR_ENABLED", "true").strip().lower()
        if disabled in {"0", "false", "no", "off"}:
            return False
        threading.Thread(
            target=_loop,
            name="hanstock-stock-bar-repair-collector",
            daemon=True,
        ).start()
        _started = True
        logger.info("個股 K 線自動巡檢已啟動，間隔=%ss", POLL_SECONDS)
        return True
