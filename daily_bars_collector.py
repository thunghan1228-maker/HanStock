"""日K背景收集器：資料來源是官方 TWSE/TPEx 盤後資料（official_daily_bars.py），
跟 Shioaji 完全無關，不佔用即時報價訂閱額度。第一次啟動（bars_1d 是空的）會回補
約一年份；之後每次只補最近幾天，避免每輪都重新下載一整年。"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone

from daily_bars_store import daily_bars_storage_status, prune_old_daily_bars
from official_daily_bars import REFRESH_TODAY_FROM, download_official_daily_bars, download_progress, start_volume_fix_later, volume_fix_status

logger = logging.getLogger("hanstock.daily_bars_collector")
POLL_SECONDS = max(1800, int(os.getenv("HANSTOCK_DAILY_BARS_COLLECTOR_SECONDS", str(60 * 60))))
BACKFILL_DAYS = max(30, int(os.getenv("HANSTOCK_DAILY_BARS_BACKFILL_DAYS", "370")))
CATCHUP_DAYS = max(1, int(os.getenv("HANSTOCK_DAILY_BARS_CATCHUP_DAYS", "5")))
# 2026-10-04 創高黑選股要三年日K（bars_history 補到三年），保留從 365 放寬到 800 個交易日（約 3.2 年）；
# 正式站要是有設 HANSTOCK_DAILY_BARS_KEEP_DAYS（例如以前的 365），也不能比「補幾年」還短，不然補進來的歷史隔一輪就被刪掉。
HISTORY_YEARS = max(1, int(os.getenv("HANSTOCK_DAILY_BARS_HISTORY_YEARS", "3")))
KEEP_DAYS = max(30, int(os.getenv("HANSTOCK_DAILY_BARS_KEEP_DAYS", "800")), HISTORY_YEARS * 252 + 30)
# 2026-11-19 使用者：強勢紅K／創高黑龍（系統選股）收盤後一直停在前一天——官方日K 14:00～15:00 才公布，原本 60 分鐘才抓一次，
# 名單要到 15:00～16:00 才換。交易日 13:35～16:30、今天的日K還沒抓齊（上市＋上櫃）時，改成每 FAST_POLL_SECONDS 秒抓一次。
FAST_POLL_SECONDS = max(300, int(os.getenv("HANSTOCK_DAILY_BARS_FAST_SECONDS", "600")))
FAST_FROM = dt_time(13, 35)
FAST_UNTIL = dt_time(16, 30)
FAST_COMPLETE_RATIO = 0.9   # 今天的檔數到前一個交易日的九成＝上市、上櫃都進來了
TW_TZ = timezone(timedelta(hours=8))
_started = False
_lock = threading.Lock()
_last_run: dict = {"running": False, "startedAt": None, "finishedAt": None, "result": None, "error": None}


def _needs_full_backfill(status: dict, *, today: date | None = None) -> bool:
    """barCount==0時當然要做全量回補；但就算barCount>0，只要最早的交易日
    比「全量回補天數」往前推算出來的門檻還新，就代表上次的全量回補中途被
    中斷過（例如Railway重新部署，背景執行緒直接被砍掉），資料只補了一部分
    就永遠卡住，之後每輪只做5天catchup，缺口永遠補不回來。official_daily_
    bars.py的_save_day是ON CONFLICT DO NOTHING、只補缺口，重跑全量範圍
    不會造成重複資料，成本可控，所以偵測到覆蓋範圍不夠就直接重跑全量。"""
    if status.get("barCount", 0) == 0:
        return True
    first_date_text = status.get("firstTradeDate")
    if not first_date_text:
        return True
    try:
        earliest = date.fromisoformat(str(first_date_text)[:10])
    except ValueError:
        return True
    # 留7天餘裕，避免剛好卡在門檻邊緣時被假日/停市影響誤判成沒補完。
    expected_earliest = (today or date.today()) - timedelta(days=BACKFILL_DAYS - 7)
    return earliest > expected_earliest


def collect_once() -> dict:
    needs_backfill = _needs_full_backfill(daily_bars_storage_status())
    days = BACKFILL_DAYS if needs_backfill else CATCHUP_DAYS
    result = download_official_daily_bars(days=days, run_triangle_scan=False)
    result["mode"] = "backfill" if needs_backfill else "catchup"
    result["pruned"] = prune_old_daily_bars(KEEP_DAYS)
    return result


def _now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def collector_status() -> dict:
    """最近一輪收集的摘要（給 /api/hub/persistence/status 看上櫃備援有沒有補到）。"""
    result = _last_run.get("result") or {}
    failures = result.get("source_failures") or []
    return {
        "running": _last_run["running"], "startedAt": _last_run["startedAt"], "finishedAt": _last_run["finishedAt"],
        "error": _last_run["error"], "mode": result.get("mode"), "insertedBars": result.get("inserted_bars"),
        "sourceFailureCount": len(failures), "lastSourceFailures": failures[-3:],
        "yahooOtc": result.get("yahoo_otc"),
        "yahooOtcGap": result.get("yahoo_otc_gap"),
        "finalRefresh": result.get("final_refresh"),   # 2026-12-11 例行檢查：最近兩個交易日 16:30 後／隔天早上重抓最終量
        "volumeFix": volume_fix_status(),              # 2026-12-11 例行檢查：最近 30 個交易日成交量一次補正
        "progress": download_progress(),
        "nextSleepSeconds": _last_run.get("nextSleepSeconds"),
    }


def _day_counts(today: str) -> tuple[int, int]:
    """(今天的日K檔數, 前一個有日K的交易日檔數)。"""
    from database import get_connection

    since = (date.fromisoformat(today) - timedelta(days=14)).isoformat()
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT substr(bar_time, 1, 10) AS d, COUNT(*) AS n FROM bars_1d WHERE bar_time >= ? GROUP BY d ORDER BY d DESC LIMIT 3",
            (since,),
        ).fetchall()
    counts = {str(r["d"]): int(r["n"]) for r in rows}
    prev = next((n for d, n in counts.items() if d < today), 0)
    return counts.get(today, 0), prev


def _is_trading_day(day: date) -> bool:
    if day.weekday() >= 5:
        return False
    try:
        from trading_days import is_trading_day

        return bool(is_trading_day(day))
    except Exception:  # noqa: BLE001 — 休市日表讀不到就照平日處理
        return True


def next_sleep_seconds(now: datetime | None = None, counts: tuple[int, int] | None = None) -> int:
    """下一輪等多久：交易日 13:35～16:30 今天的日K還沒抓齊 → FAST_POLL_SECONDS；13:35 前不超過 13:35；其他照舊 POLL_SECONDS。"""
    now = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    if not _is_trading_day(now.date()):
        return POLL_SECONDS
    clock = now.time().replace(tzinfo=None)
    if clock < FAST_FROM:
        until = datetime.combine(now.date(), FAST_FROM, tzinfo=TW_TZ) - now
        return max(60, min(POLL_SECONDS, int(until.total_seconds()) + 1))
    if clock > FAST_UNTIL:
        return POLL_SECONDS
    try:
        today_n, prev_n = counts if counts is not None else _day_counts(now.strftime("%Y-%m-%d"))
    except Exception:  # noqa: BLE001
        return FAST_POLL_SECONDS
    if today_n and today_n >= prev_n * FAST_COMPLETE_RATIO:
        # 2026-12-11 例行檢查：16:30 後要重抓一次最終成交量（盤後定價、鉅額交易），不要睡過頭
        final_at = datetime.combine(now.date(), REFRESH_TODAY_FROM, tzinfo=TW_TZ) + timedelta(minutes=1)
        return max(60, min(POLL_SECONDS, int((final_at - now).total_seconds()) + 1))
    return FAST_POLL_SECONDS


def _loop() -> None:
    while True:
        _last_run.update({"running": True, "startedAt": _now_text(), "error": None})
        try:
            result = collect_once()
            _last_run["result"] = result
            logger.info("日K已更新: %s", result)
        except Exception as error:  # noqa: BLE001
            _last_run["error"] = f"{type(error).__name__}: {error}"[:300]
            logger.exception("日K背景收集失敗")
        finally:
            _last_run.update({"running": False, "finishedAt": _now_text()})
        try:
            wait = next_sleep_seconds()
        except Exception:  # noqa: BLE001
            wait = POLL_SECONDS
        _last_run["nextSleepSeconds"] = wait
        time.sleep(wait)


def start_daily_bars_collector() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        if os.getenv("HANSTOCK_DAILY_BARS_COLLECTOR_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
            logger.info("日K背景收集器已停用")
            return False
        threading.Thread(target=_loop, name="hanstock-daily-bars-collector", daemon=True).start()
        _started = True
        try:
            start_volume_fix_later()   # 2026-12-11 例行檢查：啟動 20 分鐘後補正最近 30 個交易日的成交量（只跑一次）
        except Exception:  # noqa: BLE001
            logger.exception("日K成交量補正排程失敗")
        logger.info("日K背景收集器已啟動，間隔=%ss，保留=%s個交易日", POLL_SECONDS, KEEP_DAYS)
        return True
