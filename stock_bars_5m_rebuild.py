"""過去幾天個股 5 分K 重建工具（2026-12-11 例行檢查）。

為什麼要有：資料庫 bars_5m 裡 12/07～12/11 有兩種壞掉的日子，收盤後校正（backfill_today_kline_signals）只重算「今天」、
用的 kbars 範圍也是從現在往回 3 天，週一就碰不到上週的日子了：
  - 台積電和其他逐筆股（tick_scan_codes 多出來那些）每天少 13:25 收盤撮合那根（53 根、收盤價對不上官方）；
  - 12/11 09:00 重新部署漏掉開盤那幾分鐘的族群股（09:00 那根開盤、當天最高跟官方日K對不上）；
  - 額度保留時收盤後校正用 Yahoo 補的 13:25 那根：價格對、量是 0（kind=close_volume_zero，只有永豐補得回來）。
  - 12/29 同一檔在兩三條連線都有訂閱，量多算兩三倍：價格對、加總比官方日K 還多（kind=volume_over，也只有永豐補得回來）。

怎麼用（不會自己跑，只有人打 POST 才動）：
  1. 先試算：POST /api/hub/stock-bars/rebuild-days?dates=2026-12-07,...&dry_run=1 → 列出哪些「檔×天」沒過檢查、估要用多少永豐流量；
  2. 真的跑：dry_run=0（預設 source=shioaji，週一 08:00 額度重置後、08:45 前；或 source=yahoo 完全不吃永豐額度）；
  3. 看進度：GET /api/hub/stock-bars/rebuild-days/status。
只重建沒過 check_day_bars_5m 的檔×天；每打一次永豐就停一下；剩餘額度低於保留值、或這次用掉的流量到了上限就停。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Optional

from history_quota import history_quota
from otc_index import TW_TZ, aggregate_1m_to_5m, normalize_kbars_1m, taipei_trade_date
from stock_bars_5m_store import (
    KEEP_CALENDAR_DAYS,
    check_day_bars_5m,
    coverage_reports_for_day,
    load_official_daily_prices,
    load_stock_bars_5m_on,
    merge_fallback_bar,
    save_stock_bars_5m,
)

logger = logging.getLogger("hanstock.stock_bars_5m_rebuild")

# 一檔一天的永豐 1 分K 大概多少 bytes：沒實測過，先抓寬一點；跑起來以後每 PROBE_EVERY 檔用 usage() 實際量一次。
BYTES_PER_CODE_DAY = max(1_000, int(os.getenv("HANSTOCK_REBUILD_BYTES_PER_CODE_DAY", "40000")))
PROBE_EVERY = 10
MAX_DATES = 10
MIN_RESERVE_MB = 100.0          # 不能比背景回補的保留門檻還低
SESSION_BLOCK = ((8, 45), (13, 40))   # 交易日這段時間不用永豐跑（把額度留給盤中）
SESSION_STOP_REASON = "到了盤中時段（08:45～13:40），先停下來（額度留給盤中）；收盤後可以再跑一次接著修"
SOURCES = ("shioaji", "yahoo")

_lock = threading.Lock()
_state: dict[str, Any] = {"running": False, "startedAt": None, "finishedAt": None, "params": None,
                          "selection": None, "progress": None, "result": None}


# --------------------------------------------------------------------------- 選哪些檔×天

def correction_universe() -> list[str]:
    """跟收盤後校正同一份：一般族群股＋逐筆股（tick_scan_codes）。"""
    from stock_groups import SPECIAL_GROUP_NAMES, STOCK_GROUPS, tick_scan_codes

    base = {str(code).strip().upper() for name, stocks in STOCK_GROUPS.items() if name not in SPECIAL_GROUP_NAMES for code, _ in stocks}
    return sorted(base | {str(code).strip().upper() for code in tick_scan_codes()})


def _kind(report: dict[str, Any]) -> str:
    if not report.get("barCount"):
        return "no_bars"
    if report.get("pricesOk") is False:
        return "price_mismatch" if report.get("structureOk") else "missing_and_price"
    return "missing_bars"


CLOSE_VOLUME_ZERO = "close_volume_zero"
CLOSE_VOLUME_ZERO_PROBLEM = "13:25 收盤撮合那根量是 0（Yahoo 補的，要用永豐重抓）"


def _close_volume_missing(report: dict[str, Any], official_available: bool) -> bool:
    """價格都對、根數也齊，只是 13:25 那根量是 0（Yahoo 補的收盤撮合）。只有重建工具挑這種：每天的收盤後校正不挑
    （它剩不到保留額度就走 Yahoo，補不了量，只會每天白抓一次）（2026-12-11 例行檢查）。"""
    return bool(report.get("complete")) and bool(report.get("closeVolumeZero")) and bool(official_available)


VOLUME_OVER = "volume_over"


def _volume_over(report: dict[str, Any]) -> bool:
    """5 分K 加總比官方日K 的量還多（2026-12-29）：官方多算盤後定價、鉅額交易，正常只會比較少；多出 5% 又超過 2 張就是重複算。"""
    official = float(report.get("officialVolume") or 0)
    return official > 0 and float(report.get("volumeSum") or 0) > official * 1.05 + 2


def select_rebuild_targets(
    dates: Iterable[str],
    codes: Optional[Iterable[str]] = None,
    *,
    include_empty: bool = False,
    reports_fn: Callable[[str, Any], dict[str, dict[str, Any]]] = coverage_reports_for_day,
) -> dict[str, Any]:
    """每一天把這些代號的 5 分K 跟官方日K對一次（check_day_bars_5m），只挑沒過的。
    include_empty=False：那天資料庫一根都沒有的（從來沒追蹤過）不重建，免得多吃額度。"""
    universe = sorted({str(code).strip().upper() for code in codes}) if codes is not None else correction_universe()
    targets: list[dict[str, Any]] = []
    skipped_complete = skipped_empty = 0
    by_kind: Counter = Counter()
    by_date: Counter = Counter()
    for day in dates:
        reports = reports_fn(day, universe)
        for code in universe:
            report = reports.get(code) or {"barCount": 0, "structureOk": False, "pricesOk": None, "complete": False, "problems": []}
            problems = list(report.get("problems") or [])
            if _volume_over(report):
                kind = VOLUME_OVER
                problems.append(f"量 {report['volumeSum']}，比官方 {report['officialVolume']:g} 還多")
            elif _close_volume_missing(report, bool(report.get("officialAvailable"))):
                kind = CLOSE_VOLUME_ZERO
                problems.append(CLOSE_VOLUME_ZERO_PROBLEM)
            elif report.get("complete"):
                skipped_complete += 1
                continue
            elif not report.get("barCount") and not include_empty:
                skipped_empty += 1
                continue
            else:
                kind = _kind(report)
            by_kind[kind] += 1
            by_date[day] += 1
            targets.append({"code": code, "date": day, "kind": kind, "barCount": report.get("barCount", 0),
                            "problems": problems})
    return {
        "count": len(targets), "codesChecked": len(universe), "skippedComplete": skipped_complete,
        "skippedEmpty": skipped_empty, "byKind": dict(by_kind), "byDate": dict(by_date), "targets": targets,
    }


def estimate_bytes(count: int, source: str, bytes_per_code_day: int = BYTES_PER_CODE_DAY) -> int:
    return 0 if source == "yahoo" else int(count) * int(bytes_per_code_day)


# --------------------------------------------------------------------------- 一檔一天

def _shioaji_day_bars(service: Any, code: str, day: str, now_ms: int) -> list[dict[str, Any]]:
    from stock_bar_bootstrap import _resolve_stock_contract

    api = getattr(service, "api", None)
    contract = _resolve_stock_contract(service, code)
    if api is None or contract is None:
        raise LookupError(f"找不到股票合約：{code}")
    # 一次只抓一天（多天一起抓的 kbars 以前每天都少收盤撮合那根）；13:30 那分鐘留著併進 13:25
    kbars = api.kbars(contract=contract, start=day, end=day)
    bars_1m = normalize_kbars_1m(kbars, trade_date=day, include_current=False, now_ms=now_ms, keep_close_match=True, drop_untraded_open=True)
    return aggregate_1m_to_5m(bars_1m, include_current=False, now_ms=now_ms)


class _YahooRangeFetcher:
    """Yahoo 一檔一次抓整段日期（最多 7 天一次），同一檔的其他天直接用，不用每天各打一次。"""

    def __init__(self, dates: list[str], now_ms: int) -> None:
        self.start, self.end = min(dates), max(dates)
        self.now_ms = now_ms
        self.code: Optional[str] = None
        self.by_day: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, code: str, day: str) -> list[dict[str, Any]]:
        if code != self.code:
            from history_sources import fetch_yahoo_minute_bars, stock_market

            self.code, self.by_day = code, {}
            bars_1m = fetch_yahoo_minute_bars(code, self.start, self.end, market=stock_market(code))
            for bar in aggregate_1m_to_5m(bars_1m, include_current=False, now_ms=self.now_ms):
                self.by_day.setdefault(taipei_trade_date(int(bar["ts"])), []).append(bar)
        return list(self.by_day.get(day, []))


def apply_day(code: str, day: str, new_bars: list[dict[str, Any]], source: str) -> dict[str, Any]:
    """把重抓的一天寫回 bars_5m。新的那份價格跟官方對得上，而且（永豐，或資料庫那天價格本來就錯）→ 整天蓋過去
    （永豐整根換；Yahoo 一根一根合，merge_fallback_bar：Yahoo 13:25 那根量是 0，不能蓋掉資料庫收盤撮合的量）；
    不然只補資料庫沒有的時間點（不拿可能更差的資料蓋掉原本對的）。回傳 before/after 檢查結果。"""
    day_bars = [bar for bar in new_bars if taipei_trade_date(int(bar["ts"])) == day]
    existing = load_stock_bars_5m_on(code, day)
    official = load_official_daily_prices(code, day, day).get(day)
    before = check_day_bars_5m(existing, official)
    if not day_bars:
        return {"outcome": "no_data", "before": before, "after": before, "saved": 0}
    fresh = check_day_bars_5m(day_bars, official)
    if fresh["pricesOk"] is not False and (source == "shioaji" or before["pricesOk"] is False):
        if source == "shioaji":
            to_save = day_bars
        else:
            have_bars = {int(bar["ts"]): bar for bar in existing}
            to_save = [merge_fallback_bar(have_bars.get(int(bar["ts"])), bar) for bar in day_bars]
    else:
        have = {int(bar["ts"]) for bar in existing}
        to_save = [bar for bar in day_bars if int(bar["ts"]) not in have]
    saved = save_stock_bars_5m(code, to_save) if to_save else 0
    merged = {int(bar["ts"]): bar for bar in existing}
    merged.update({int(bar["ts"]): bar for bar in to_save})
    after = check_day_bars_5m(list(merged.values()), official)
    has_official = official is not None
    if after["complete"] and not _close_volume_missing(after, has_official):
        outcome = "fixed"
    elif (after["missing"] < before["missing"] or (before["pricesOk"] is False and after["pricesOk"] is not False)
          or (_close_volume_missing(before, has_official) and not _close_volume_missing(after, has_official))):
        outcome = "improved"
    else:
        outcome = "still_incomplete"
    return {"outcome": outcome, "before": before, "after": after, "saved": saved}


# --------------------------------------------------------------------------- 執行

def _remaining_bytes(api: Any) -> Optional[float]:
    usage = getattr(api, "usage", None)
    if not callable(usage):
        return None
    try:
        result = usage()
        read = result.get if isinstance(result, dict) else (lambda key: getattr(result, key, None))
        value = read("remaining_bytes")
        return float(value) if value is not None else None
    except Exception:  # noqa: BLE001
        return None


def _in_session_block(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    minute = now.hour * 60 + now.minute
    (h1, m1), (h2, m2) = SESSION_BLOCK
    return h1 * 60 + m1 <= minute < h2 * 60 + m2


def run_rebuild(
    targets: list[dict[str, Any]],
    *,
    source: str,
    service: Any = None,
    budget_bytes: int,
    reserve_bytes: int,
    spacing_seconds: float,
    bytes_per_code_day: int = BYTES_PER_CODE_DAY,
    fetch_day: Optional[Callable[[str, str], list[dict[str, Any]]]] = None,
    apply_fn: Callable[..., dict[str, Any]] = apply_day,
    sleep: Callable[[float], None] = time.sleep,
    progress: Optional[dict[str, Any]] = None,
    allow_during_session: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(TW_TZ),
) -> dict[str, Any]:
    """一檔一天照順序重建。永豐：開始前和每 PROBE_EVERY 檔用 usage() 量一次剩餘額度，
    剩餘低於 reserve_bytes、或這次用掉的（量到的＋還沒量的估計）再一檔就超過 budget_bytes 就停；量不到剩餘額度就不跑。
    永豐每打一次前也看時間：08:45 前開始、跑到 08:45 就停（2026-12-11 例行檢查：原本只在開始時檢查一次）。"""
    api = getattr(service, "api", None) if service is not None else None
    now_ms = int(datetime.now(TW_TZ).timestamp() * 1000)
    if fetch_day is None:
        if source == "shioaji":
            fetch_day = lambda code, day: _shioaji_day_bars(service, code, day, now_ms)  # noqa: E731
        else:
            fetch_day = _YahooRangeFetcher([t["date"] for t in targets] or ["1970-01-01"], now_ms)
    progress = progress if progress is not None else {}
    outcomes: Counter = Counter()
    items: list[dict[str, Any]] = []
    stopped: Optional[str] = None
    start_remaining = _remaining_bytes(api) if source == "shioaji" else None
    measured_spent = 0.0
    unmeasured = 0
    calls = 0
    progress.update({"total": len(targets), "done": 0, "spentBytes": 0, "startRemainingBytes": start_remaining,
                     "lastCode": None, "lastDate": None, "outcomes": {}})
    if source == "shioaji" and start_remaining is None:
        stopped = "量不到永豐剩餘額度（usage），不跑"
        targets = []
    elif source == "shioaji" and start_remaining < reserve_bytes:
        stopped = f"剩餘額度 {start_remaining / 1e6:.0f} MB 低於保留 {reserve_bytes / 1e6:.0f} MB"
        targets = []
    for index, target in enumerate(targets):
        if source == "shioaji":
            if not allow_during_session and _in_session_block(clock().astimezone(TW_TZ)):
                stopped = SESSION_STOP_REASON
                break
            if calls and calls % PROBE_EVERY == 0:
                current = _remaining_bytes(api)
                if current is not None:
                    measured_spent, unmeasured = max(0.0, start_remaining - current), 0
                    if current < reserve_bytes:
                        stopped = f"剩餘額度 {current / 1e6:.0f} MB 低於保留 {reserve_bytes / 1e6:.0f} MB"
                        break
            gate = history_quota.check_background(api, reserve_bytes=reserve_bytes)
            # 別的執行緒剛好在量 usage → 不算擋（上面自己量的剩餘額度已經守住保留值）
            if gate and gate != "history_usage_check_pending":
                stopped = gate
                break
            if measured_spent + (unmeasured + 1) * bytes_per_code_day > budget_bytes:
                stopped = f"這次用量上限 {budget_bytes / 1e6:.0f} MB 到了"
                break
        code, day = target["code"], target["date"]
        try:
            bars = fetch_day(code, day)
            calls += 1
            unmeasured += 1
            result = apply_fn(code, day, bars, source)
            outcome = result["outcome"]
            item = {"code": code, "date": day, "outcome": outcome, "saved": result.get("saved", 0),
                    "problemsBefore": result["before"]["problems"], "problemsAfter": result["after"]["problems"]}
        except Exception as exc:  # noqa: BLE001
            outcome = "error"
            item = {"code": code, "date": day, "outcome": outcome, "error": str(exc)[:300]}
            logger.warning("[Rebuild5m] %s %s 重建失敗: %s", code, day, exc)
        outcomes[outcome] += 1
        if outcome != "fixed" or len(items) < 200:
            items.append(item)
        spent = measured_spent + unmeasured * bytes_per_code_day if source == "shioaji" else 0
        progress.update({"done": index + 1, "lastCode": code, "lastDate": day, "spentBytes": int(spent),
                         "outcomes": dict(outcomes)})
        if index + 1 < len(targets):
            sleep(max(0.0, spacing_seconds))
    end_remaining = _remaining_bytes(api) if source == "shioaji" and calls else None
    if end_remaining is not None and start_remaining is not None:
        measured_spent, unmeasured = max(0.0, start_remaining - end_remaining), 0
    spent = measured_spent + unmeasured * bytes_per_code_day if source == "shioaji" else 0
    return {
        "source": source, "total": len(targets), "done": int(progress.get("done", 0)), "outcomes": dict(outcomes),
        "stoppedReason": stopped, "spentBytes": int(spent), "startRemainingBytes": start_remaining,
        "endRemainingBytes": end_remaining,
        "measuredBytesPerCodeDay": round(spent / calls) if source == "shioaji" and calls and end_remaining is not None else None,
        "items": items[-500:],
    }


def _parse_dates(dates: Iterable[str], today: date) -> list[str]:
    out: list[str] = []
    for text in dates:
        text = str(text).strip()
        if not text:
            continue
        day = datetime.strptime(text, "%Y-%m-%d").date()
        if day >= today:
            raise ValueError(f"只能重建今天以前的日子：{text}")
        if day < today - timedelta(days=KEEP_CALENDAR_DAYS):
            raise ValueError(f"太久以前了（5 分K只留 {KEEP_CALENDAR_DAYS} 天）：{text}")
        if day.weekday() < 5 and text not in out:
            out.append(text)
    if not out:
        raise ValueError("dates 至少要一個平日（YYYY-MM-DD，逗號分開）")
    if len(out) > MAX_DATES:
        raise ValueError(f"一次最多 {MAX_DATES} 天")
    return sorted(out)


def start_rebuild(
    dates: Iterable[str],
    codes: Optional[Iterable[str]] = None,
    *,
    dry_run: bool = True,
    source: str = "shioaji",
    budget_mb: float = 40.0,
    reserve_mb: float = 150.0,
    spacing_seconds: float = 1.0,
    include_empty: bool = False,
    max_code_days: int = 2000,
    allow_during_session: bool = False,
    service: Any = None,
    now: Optional[datetime] = None,
    run_in_thread: bool = True,
    select_fn: Callable[..., dict[str, Any]] = select_rebuild_targets,
    run_fn: Callable[..., dict[str, Any]] = run_rebuild,
) -> dict[str, Any]:
    """試算（dry_run，預設）或在背景執行緒真的重建。永遠不會自己跑：只有這個函式（POST 端點）會啟動。"""
    if source not in SOURCES:
        raise ValueError(f"source 只能是 {'、'.join(SOURCES)}")
    current = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    day_list = _parse_dates(dates, current.date())
    code_list = [str(code).strip().upper() for code in codes if str(code).strip()] if codes is not None else None
    reserve_bytes = int(max(MIN_RESERVE_MB, float(reserve_mb)) * 1_000_000)
    budget_bytes = int(max(0.0, float(budget_mb)) * 1_000_000)
    params = {"dates": day_list, "codes": code_list, "source": source, "budgetMB": budget_mb,
              "reserveMB": reserve_bytes / 1_000_000, "spacingSeconds": spacing_seconds, "includeEmpty": include_empty,
              "maxCodeDays": max_code_days, "dryRun": dry_run}
    with _lock:
        if _state["running"]:
            return {"started": False, "reason": "already_running", "params": _state["params"]}
    selection = select_fn(day_list, code_list, include_empty=include_empty)
    candidates = list(selection["targets"])
    skipped_for_source = 0
    if source == "yahoo":   # Yahoo 13:30 那分鐘的量一律 0，補不回收盤撮合的量；價格對的日子也不蓋：這兩種只能用永豐
        kept = [t for t in candidates if t.get("kind") not in (CLOSE_VOLUME_ZERO, VOLUME_OVER)]
        skipped_for_source, candidates = len(candidates) - len(kept), kept
    # 永豐：最近的日子先做（額度不夠時至少週一要用的前一天先修好）；Yahoo：同一檔排在一起（一檔只打一次）
    ordered = sorted(candidates, key=(lambda t: (t["code"], t["date"])) if source == "yahoo"
                     else (lambda t: (-int(t["date"].replace("-", "")), t["code"])))
    targets = ordered[:max(1, int(max_code_days))]
    summary = {key: value for key, value in selection.items() if key != "targets"}
    summary["skippedNeedShioaji"] = skipped_for_source
    summary["willRebuild"] = len(targets)
    summary["estimatedBytes"] = estimate_bytes(len(targets), source)
    summary["estimatedMB"] = round(summary["estimatedBytes"] / 1_000_000, 1)
    summary["bytesPerCodeDayAssumed"] = BYTES_PER_CODE_DAY if source == "shioaji" else 0
    if dry_run:
        return {"started": False, "dryRun": True, "params": params, **summary, "targets": targets[:500]}
    if source == "shioaji" and not allow_during_session and _in_session_block(current):
        return {"started": False, "reason": "交易日 08:45～13:40 不用永豐重建（額度留給盤中）；要跑請帶 allow_during_session=1",
                "params": params, **summary}
    if service is None and source == "shioaji":
        from quote_service import get_quote_service

        service = get_quote_service()
    with _lock:
        if _state["running"]:
            return {"started": False, "reason": "already_running", "params": _state["params"]}
        progress: dict[str, Any] = {"total": len(targets), "done": 0, "spentBytes": 0, "startRemainingBytes": None,
                                    "lastCode": None, "lastDate": None, "outcomes": {}}
        _state.update({"running": True, "startedAt": current.isoformat(timespec="seconds"), "finishedAt": None,
                       "params": params, "selection": summary, "progress": progress, "result": None})

    def work() -> None:
        try:
            result = run_fn(targets, source=source, service=service, budget_bytes=budget_bytes,
                            reserve_bytes=reserve_bytes, spacing_seconds=spacing_seconds, progress=progress,
                            allow_during_session=allow_during_session)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[Rebuild5m] 重建整體失敗")
            result = {"error": str(exc)}
        with _lock:
            _state.update({"running": False, "finishedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"), "result": result})
        logger.info("[Rebuild5m] 重建完成: %s", {k: v for k, v in result.items() if k != "items"})

    if run_in_thread:
        threading.Thread(target=work, name="hanstock-bars5m-rebuild", daemon=True).start()
    else:
        work()
    return {"started": True, "params": params, **summary}


def rebuild_status() -> dict[str, Any]:
    with _lock:
        out = dict(_state)
        out["progress"] = dict(_state["progress"]) if _state["progress"] else None
    return out


def _reset_state_for_tests() -> None:
    with _lock:
        _state.update({"running": False, "startedAt": None, "finishedAt": None, "params": None,
                       "selection": None, "progress": None, "result": None})
