"""漲跌幅前 20 族群的逐筆「同秒大單」即時偵測。"""

from __future__ import annotations

import os
import re
import threading
from math import isfinite
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any

from group_strength_store import load_group_strength_history, save_group_strength_snapshot
from intraday_signal_store import save_intraday_signals
from main_force_store import compute_holder_strength_pct
from stock_groups import STOCK_GROUPS, tick_scan_codes

TW_TZ = timezone(timedelta(hours=8))
GROUP_LIMIT = max(1, min(50, int(os.getenv("HANSTOCK_INSTANT_LARGE_GROUP_LIMIT", "20"))))
WINDOW_MS = max(250, int(os.getenv("HANSTOCK_INSTANT_LARGE_WINDOW_MS", "1000")))
MIN_TICK_LOTS = max(1, int(os.getenv("HANSTOCK_INSTANT_LARGE_MIN_TICK_LOTS", "20")))
MIN_TICK_AMOUNT = max(1.0, float(os.getenv("HANSTOCK_INSTANT_LARGE_MIN_TICK_AMOUNT", "1000000")))
MIN_BURST_LOTS = max(1, int(os.getenv("HANSTOCK_INSTANT_LARGE_MIN_BURST_LOTS", "100")))
MIN_BURST_AMOUNT = max(1.0, float(os.getenv("HANSTOCK_INSTANT_LARGE_MIN_BURST_AMOUNT", "30000000")))
EXTRA_BURST_LOTS = max(MIN_BURST_LOTS, int(os.getenv("HANSTOCK_INSTANT_EXTRA_LARGE_LOTS", "300")))
EXTRA_BURST_AMOUNT = max(MIN_BURST_AMOUNT, float(os.getenv("HANSTOCK_INSTANT_EXTRA_LARGE_AMOUNT", "50000000")))
# 本地族群排名備援(_ensure_group_universe_subscriptions)只需要每個族群
# 有「至少一檔」即時報價就能算平均漲跌幅，不用整個族群的成員都訂閱。
GROUP_REPRESENTATIVE_COUNT = max(1, min(5, int(os.getenv("HANSTOCK_INSTANT_LARGE_GROUP_REPS", "2"))))
COOLDOWN_MS = max(60_000, int(os.getenv("HANSTOCK_INSTANT_LARGE_COOLDOWN_MS", "300000")))
# 跟bucket_ts本身的顆粒度(5分鐘)一致：族群排名每隔這麼久就該重算一次，
# 不是「完全沒資料才補算」。
GROUP_RANKING_STALE_MS = max(60_000, int(os.getenv("HANSTOCK_INSTANT_LARGE_GROUP_RANKING_STALE_MS", "300000")))
EXCLUDED_GROUPS = {"股期標的", "小型股票期貨", "ETF"}
_RANKABLE_GROUP_COUNT = sum(1 for group in STOCK_GROUPS if group not in EXCLUDED_GROUPS)
# 門檻要跟族群總數連動：族群清單只有43個時，固定要求40個等於幾乎不容許
# 任何族群暫時沒報價，本地排名備援會動不動就整輪算失敗。
MIN_LIVE_GROUPS = max(
    10,
    min(
        _RANKABLE_GROUP_COUNT,
        int(os.getenv("HANSTOCK_INSTANT_LARGE_MIN_LIVE_GROUPS", str(round(_RANKABLE_GROUP_COUNT * 0.7)))),
    ),
)
_SAVED_LOTS_RE = re.compile(r"合計\s*([\d,.]+)\s*張")
_SAVED_AMOUNT_RE = re.compile(r"約\s*([\d,.]+)\s*(億|萬|元)")


def _saved_signal_facts(note: Any) -> tuple[float, float] | None:
    text = str(note or "")
    lots_match = _SAVED_LOTS_RE.search(text)
    amount_match = _SAVED_AMOUNT_RE.search(text)
    if not lots_match or not amount_match:
        return None
    try:
        lots = float(lots_match.group(1).replace(",", ""))
        amount_value = float(amount_match.group(1).replace(",", ""))
    except ValueError:
        return None
    multiplier = {"億": 100_000_000, "萬": 10_000, "元": 1}[amount_match.group(2)]
    return lots, amount_value * multiplier


def normalize_intraday_large_order_signal(signal: dict[str, Any]) -> dict[str, Any] | None:
    """依目前門檻重驗保存的舊訊號；不合格不再由任何公開 API 回傳。"""
    kind = str(signal.get("kind") or "")
    if kind not in {"instantLargeBuy", "instantLargeSell"}:
        return dict(signal)
    facts = _saved_signal_facts(signal.get("note"))
    if facts is None:
        return None
    lots, amount = facts
    if lots < MIN_BURST_LOTS and amount < MIN_BURST_AMOUNT:
        return None
    extra = lots >= EXTRA_BURST_LOTS or amount >= EXTRA_BURST_AMOUNT
    is_buy = kind == "instantLargeBuy"
    normalized = dict(signal)
    normalized["label"] = (
        ("瞬間特大買單敲進" if is_buy else "瞬間特大賣單倒出")
        if extra
        else ("瞬間大單連續敲進" if is_buy else "瞬間大單連續賣出")
    )
    return normalized


def _eligibility_note_fragment(code: str) -> str:
    """融資/融券/可現股當沖/有股期附加在note文字裡，不是獨立欄位：
    intraday_signals資料表schema固定，多的欄位存進去會被_clean_signal
    直接丟掉，跟族群排名資訊(「族群同步...第X名」)一樣走note文字這條
    既有路徑最快最安全，不用另外做欄位遷移。抓不到(Shioaji未登入等)
    就回空字串，不硬塞「未知」之類的字樣。"""
    try:
        from stock_trading_eligibility import get_trading_eligibility

        info = get_trading_eligibility(code)
    except Exception:  # noqa: BLE001
        return ""
    tags = []
    if info.get("marginable"):
        tags.append("可融資")
    if info.get("shortable"):
        tags.append("可融券")
    if info.get("dayTradeEligible"):
        tags.append("可現股當沖")
    if info.get("hasStockFutures"):
        tags.append("有股期")
    return "｜" + " ".join(tags) if tags else ""


def _money(value: float) -> str:
    if value >= 100_000_000:
        return f"{value / 100_000_000:.2f} 億"
    if value >= 10_000:
        return f"{value / 10_000:.1f} 萬"
    return f"{value:,.0f} 元"


def build_group_candidates(ranks: dict[str, int]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    clean = {name: rank for name, rank in ranks.items() if name not in EXCLUDED_GROUPS and isinstance(rank, int) and rank > 0}
    if not clean:
        return {}, {}
    total = max(clean.values())
    rising = {name: rank for name, rank in clean.items() if rank <= GROUP_LIMIT}
    falling = {name: total - rank + 1 for name, rank in clean.items() if total - rank + 1 <= GROUP_LIMIT}
    buy: dict[str, dict[str, Any]] = {}
    sell: dict[str, dict[str, Any]] = {}
    for group, members in STOCK_GROUPS.items():
        if group in rising:
            for ticker, name in members:
                old = buy.get(ticker)
                if old is None or rising[group] < old["rank"]:
                    buy[ticker] = {"name": name, "group": group, "rank": rising[group], "direction": "漲幅"}
        if group in falling:
            for ticker, name in members:
                old = sell.get(ticker)
                if old is None or falling[group] < old["rank"]:
                    sell[ticker] = {"name": name, "group": group, "rank": falling[group], "direction": "跌幅"}
    return buy, sell


def build_live_group_ranks(service: Any) -> dict[str, int]:
    """直接用本機 Shioaji 現貨 Tick 建立族群排名，避免依賴自我 HTTP 回呼。"""
    averages: list[tuple[str, float]] = []
    for group, members in STOCK_GROUPS.items():
        if group in EXCLUDED_GROUPS:
            continue
        changes: list[float] = []
        for ticker, _name in members:
            quote = service.get_stock_quote(ticker)
            if not isinstance(quote, dict) or quote.get("simtrade") or quote.get("intraday_odd"):
                continue
            try:
                value = float(quote.get("pct_chg"))
            except (TypeError, ValueError):
                continue
            if isfinite(value):
                changes.append(value)
        if changes:
            averages.append((group, sum(changes) / len(changes)))
    averages.sort(key=lambda item: (-item[1], item[0]))
    return {group: index + 1 for index, (group, _change) in enumerate(averages)}


def _holder_strength_pct(code: str) -> float | None:
    """讀取這檔股票目前的大戶力%（今日累計大單淨額÷累計成交額×100%），
    供「觸發當時大戶力必須同向」條件使用。只讀已經在記憶體裡的今日1分K
    資料（market_data_hub 的 BarAggregator），不查資料庫、不新增訂閱。
    沒有資料（例如今天才剛開盤、還沒有累計成交額）時回None。"""
    from market_data_hub import get_market_data_hub

    bars = get_market_data_hub().get_live_bars_1m(code) or []
    if not bars:
        return None
    # 2026-10-18 使用者選「全部改成老師版」：K 棒有老師版欄位就用老師算法（同秒併單 ≥7 張大戶淨額 ÷ 近 5 日均成交值）
    if all("big_buy_amount" in b for b in bars):
        from big_holder import avg_turnover

        avg = avg_turnover(code, datetime.now(TW_TZ).strftime("%Y-%m-%d"))
        if not avg:
            return None
        net = sum(float(b.get("big_buy_amount") or 0) - float(b.get("big_sell_amount") or 0) for b in bars)
        return net / avg * 100
    buy_amount = sum(max(0.0, float(b.get("main_buy_amount") or 0)) for b in bars)
    sell_amount = sum(max(0.0, float(b.get("main_sell_amount") or 0)) for b in bars)
    total_amount = max((float(b.get("total_amount") or 0) for b in bars), default=0.0)
    return compute_holder_strength_pct(buy_amount, sell_amount, total_amount)


def _ensure_group_universe_subscriptions(service: Any) -> None:
    """只訂閱每個族群裡的少數代表股(預設2檔)，不要把每個族群的全部成員
    都塞進去搶190檔訂閱上限。族群平均漲跌幅只需要「每個族群至少一檔
    有即時報價」就能算；改之前是整批~550檔(68個族群扣掉股期標的等)
    全部一次送進ensure_stock_subscriptions，遠超過190上限，只有
    STOCK_GROUPS迭代順序排在前面的族群能吃到訂閱額度、把整個族群灌滿，
    排在後面的族群永遠一檔都訂不到——族群涵蓋數量因此長期卡在
    MIN_LIVE_GROUPS門檻之下(例如69個族群裡只有29個有資料)，族群瞬間
    大單/特大買賣單也就跟著整天卡在candidateCount=0。"""
    # 2026-12-05：代表股優先從「有訂逐筆的」成員挑（逐筆名單換過一批，拿掉的 103 檔不再訂）；
    # 不然這 135 檔代表裡有 24 檔是被拿掉的，加上逐筆名單 581 檔會到 605 檔、超過 586 上限，後面的股票（含新加的）訂不到。
    # 整個族群的成員都被拿掉（鋰電池、黃金）時，退回挑該族群第 1 檔，讓每個族群至少有一檔即時報價（多訂 2 檔）。
    scan = tick_scan_codes()
    codes: list[str] = []
    for group, members in STOCK_GROUPS.items():
        if group in EXCLUDED_GROUPS:
            continue
        live = [m for m in members if str(m[0]).strip().upper() in scan]
        for ticker, _name in (live or members)[:GROUP_REPRESENTATIVE_COUNT if live else 1]:
            if ticker not in codes:
                codes.append(ticker)
    service.ensure_stock_subscriptions(codes)


class IntradayLargeOrderMonitor:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._candidates: dict[str, dict[str, dict[str, Any]]] = {"buy": {}, "sell": {}}
        self._windows: dict[tuple[str, str], deque[tuple[int, int, float, float]]] = defaultdict(deque)
        self._last_emitted: dict[tuple[str, str], int] = {}
        self._recent_signals: deque[dict[str, Any]] = deque(maxlen=1000)
        self._pending_signals: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        self._runtime_trade_date = ""
        self._runtime: dict[str, Any] = {}
        self._status: dict[str, Any] = {"prepared": False, "reason": "waiting_group_snapshot"}

    def _reset_runtime(self, trade_date: str) -> None:
        self._runtime_trade_date = trade_date
        self._runtime = {
            "candidateTickCount": 0,
            "eligibleTickCount": 0,
            "burstThresholdCount": 0,
            "persistedSignalCount": 0,
            "persistenceErrorCount": 0,
            "pendingSignalCount": 0,
        }
        self._windows.clear()
        self._last_emitted.clear()
        self._recent_signals.clear()
        self._pending_signals.clear()

    def set_candidates(self, buy: dict[str, dict[str, Any]], sell: dict[str, dict[str, Any]], status: dict[str, Any]) -> None:
        with self._lock:
            trade_date = str(status.get("tradeDate") or "")
            if trade_date and trade_date != self._runtime_trade_date:
                self._reset_runtime(trade_date)
            self._candidates = {"buy": buy, "sell": sell}
            self._status = {**status, "prepared": bool(buy or sell)}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {**self._status, **self._runtime, "pendingSignalCount": len(self._pending_signals)}

    def update_status(self, **values: Any) -> None:
        """補充收集器健康狀態，不改動目前的候選名單。"""
        with self._lock:
            self._status.update(values)

    def on_tick(self, tick: dict[str, Any], tick_ts_ms: int) -> list[dict[str, Any]]:
        code = str(tick.get("code") or "").strip().upper()
        tick_type = int(tick.get("tick_type") or 0)
        side = "buy" if tick_type == 1 else "sell" if tick_type == 2 else ""
        if not code or not side or bool(tick.get("simtrade")) or bool(tick.get("intraday_odd")):
            return []
        with self._lock:
            meta = self._candidates[side].get(code)
        if not meta:
            return []
        with self._lock:
            self._runtime["candidateTickCount"] = int(self._runtime.get("candidateTickCount") or 0) + 1
            self._runtime["lastCandidateTickAt"] = datetime.fromtimestamp(tick_ts_ms / 1000, TW_TZ).isoformat()
        try:
            price = float(tick.get("close") or 0)
            lots = max(0, int(tick.get("volume") or 0))
            amount = max(0.0, float(tick.get("amount") or 0)) or price * lots * 1000
        except (TypeError, ValueError):
            return []
        if price <= 0 or lots <= 0 or (lots < MIN_TICK_LOTS and amount < MIN_TICK_AMOUNT):
            return []
        with self._lock:
            self._runtime["eligibleTickCount"] = int(self._runtime.get("eligibleTickCount") or 0) + 1
        key = (code, side)
        with self._lock:
            window = self._windows[key]
            window.append((tick_ts_ms, lots, amount, price))
            while window and window[0][0] < tick_ts_ms - WINDOW_MS:
                window.popleft()
            total_lots = sum(item[1] for item in window)
            total_amount = sum(item[2] for item in window)
            if total_lots < MIN_BURST_LOTS and total_amount < MIN_BURST_AMOUNT:
                return []
            if tick_ts_ms - self._last_emitted.get(key, 0) < COOLDOWN_MS:
                return []
            # 觸發當時大戶力必須同向（多方>0／空方<0）；沒有大戶力資料時
            # 保守地不發訊號，不consume冷卻時間，讓真正符合條件的下一筆
            # 還有機會觸發。
            strength_pct = _holder_strength_pct(code)
            if strength_pct is None:
                return []
            if side == "buy" and strength_pct <= 0:
                return []
            if side == "sell" and strength_pct >= 0:
                return []
            self._runtime["burstThresholdCount"] = int(self._runtime.get("burstThresholdCount") or 0) + 1
            self._runtime["lastBurstAt"] = datetime.fromtimestamp(tick_ts_ms / 1000, TW_TZ).isoformat()
            self._last_emitted[key] = tick_ts_ms
            snapshot = list(window)
        extra = total_lots >= EXTRA_BURST_LOTS or total_amount >= EXTRA_BURST_AMOUNT
        is_buy = side == "buy"
        signal = {
            "tradeDate": datetime.fromtimestamp(tick_ts_ms / 1000, TW_TZ).strftime("%Y-%m-%d"),
            "ticker": code,
            "name": str(meta.get("name") or code),
            "groupName": str(meta["group"]),
            "kind": "instantLargeBuy" if is_buy else "instantLargeSell",
            "label": ("瞬間特大買單敲進" if is_buy else "瞬間特大賣單倒出") if extra else ("瞬間大單連續敲進" if is_buy else "瞬間大單連續賣出"),
            "barTs": tick_ts_ms,
            "price": price,
            "note": (
                f"同秒 {len(snapshot)} 筆｜合計 {total_lots:,} 張｜約 {_money(total_amount)}｜"
                f"成交價 {min(x[3] for x in snapshot):g}～{max(x[3] for x in snapshot):g}｜"
                f"族群同步 {meta['group']} {meta['direction']}第 {meta['rank']} 名"
                f"{_eligibility_note_fragment(code)}"
            ),
        }
        signal_key = (signal["tradeDate"], signal["ticker"], signal["kind"], signal["barTs"])
        with self._lock:
            self._recent_signals.append(signal)
        try:
            inserted = save_intraday_signals([signal])
        except Exception as exc:  # noqa: BLE001
            # SQLite 被其他盤中收集器短暫鎖住時，訊號先保留在記憶體並排隊
            # 重試，API 仍可立即顯示，不再整筆消失。
            with self._lock:
                self._pending_signals[signal_key] = signal
                self._runtime["persistenceErrorCount"] = int(self._runtime.get("persistenceErrorCount") or 0) + 1
                self._runtime["lastPersistenceError"] = type(exc).__name__
                self._runtime["pendingSignalCount"] = len(self._pending_signals)
            return [signal]
        if inserted:
            with self._lock:
                self._runtime["lastSignal"] = inserted[0]
                self._runtime["persistedSignalCount"] = int(self._runtime.get("persistedSignalCount") or 0) + len(inserted)
        return inserted or [signal]

    def recent_signals(self, trade_date: str, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(row) for row in self._recent_signals if row.get("tradeDate") == trade_date]
        return sorted(rows, key=lambda row: int(row.get("barTs") or 0), reverse=True)[:max(1, limit)]

    def flush_pending_signals(self) -> int:
        with self._lock:
            rows = list(self._pending_signals.values())
        if not rows:
            return 0
        try:
            inserted = save_intraday_signals(rows)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._runtime["persistenceErrorCount"] = int(self._runtime.get("persistenceErrorCount") or 0) + 1
                self._runtime["lastPersistenceError"] = type(exc).__name__
            return 0
        row_keys = {(row["tradeDate"], row["ticker"], row["kind"], row["barTs"]) for row in rows}
        with self._lock:
            for signal_key in row_keys:
                self._pending_signals.pop(signal_key, None)
            self._runtime["pendingSignalCount"] = len(self._pending_signals)
            self._runtime["persistedSignalCount"] = int(self._runtime.get("persistedSignalCount") or 0) + len(inserted)
            self._runtime["lastPersistenceRecoveredAt"] = datetime.now(TW_TZ).isoformat()
        return len(inserted)


_monitor = IntradayLargeOrderMonitor()


def get_intraday_large_order_monitor() -> IntradayLargeOrderMonitor:
    return _monitor


def refresh_intraday_large_order_candidates(service: Any) -> dict[str, Any]:
    trade_date = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    history = load_group_strength_history(trade_date)
    candidate_source = "stored_group_snapshot"
    fallback_status: dict[str, Any] = {"localFallbackAttempted": False}
    now_ms = int(datetime.now(TW_TZ).timestamp() * 1000)
    latest = history[-1] if history else None
    is_stale = latest is None or (now_ms - latest["bucketTs"]) > GROUP_RANKING_STALE_MS
    if is_stale:
        # 外部戰鬥版網站已經停用(資料改放Railway)，改成本地在process內依
        # 族群平均漲跌幅排名。原本只有「完全沒資料才補算」，早上算出第一批
        # 排名之後就再也不重算，等於整天凍結在開盤沒多久的族群強弱——盤中
        # 真正轉強的族群永遠沒機會被納入候選，即使它現在明明排進前20名。
        # 改成每隔GROUP_RANKING_STALE_MS(預設5分鐘，跟bucket本身的顆粒度
        # 一致)就重算一次，讓候選名單跟得上盤中族群輪動。
        try:
            fallback_status["localFallbackAttempted"] = True
            _ensure_group_universe_subscriptions(service)
            live_ranks = build_live_group_ranks(service)
            fallback_status["localRankedGroupCount"] = len(live_ranks)
            fallback_status["localRankedGroupMinimum"] = MIN_LIVE_GROUPS
            if len(live_ranks) >= MIN_LIVE_GROUPS:
                bucket_ts = now_ms // 300_000 * 300_000
                latest = {"bucketTs": bucket_ts, "ranks": live_ranks}
                candidate_source = "local_shioaji_group_ranking"
                try:
                    save_group_strength_snapshot(trade_date, bucket_ts, live_ranks)
                    fallback_status["snapshotPersisted"] = True
                except Exception as exc:  # noqa: BLE001
                    # SQLite 可能被其他盤中收集器短暫鎖住；候選排名已完整時，
                    # 仍須立刻啟用大單偵測，下一輪再補存快照即可。
                    fallback_status["snapshotPersisted"] = False
                    fallback_status["snapshotPersistError"] = type(exc).__name__
            elif latest is not None:
                # 重算沒能達到最低族群涵蓋門檻(例如行情暫時斷流)，但手上
                # 還有前一輪的排名可以沿用——寧可用稍舊的排名繼續偵測，
                # 也不要因為這一輪重算不順就讓候選整批歸零。
                candidate_source = "stored_group_snapshot_stale_fallback"
        except Exception as exc:  # noqa: BLE001
            fallback_status["localFallbackError"] = type(exc).__name__
    if latest is None:
        status = {
            "prepared": False,
            "reason": "waiting_group_snapshot",
            "tradeDate": trade_date,
            "candidateCount": 0,
            **fallback_status,
        }
        _monitor.set_candidates({}, {}, status)
        return status
    buy, sell = build_group_candidates(latest["ranks"])
    # ensure_stock_subscriptions對190檔上限是先到先贏(quote_service.py逐一
    # 檢查main_count>=limit，照傳入list的順序分配)；改成依族群排名由強到
    # 弱排序再送出，名額不夠時犧牲的是排名較後面、較不重要的候選，而不是
    # 誰的代號剛好落在dict插入順序後面這種跟強弱無關的因素。
    unique_codes = dict.fromkeys([*buy, *sell])
    codes = sorted(unique_codes, key=lambda code: (buy.get(code) or sell[code])["rank"])
    subscription = service.ensure_stock_subscriptions(codes)
    failed = subscription.get("failed") or {}
    status = {
        "prepared": True,
        "tradeDate": trade_date,
        "snapshotTs": latest["bucketTs"],
        "candidateSource": candidate_source,
        **fallback_status,
        "groupLimitPerSide": GROUP_LIMIT,
        "windowMs": WINDOW_MS,
        "minBurstLots": MIN_BURST_LOTS,
        "minBurstAmount": MIN_BURST_AMOUNT,
        "extraBurstLots": EXTRA_BURST_LOTS,
        "extraBurstAmount": EXTRA_BURST_AMOUNT,
        "buyCandidateCount": len(buy),
        "sellCandidateCount": len(sell),
        "candidateCount": len(codes),
        "subscriptionCapacity": int(subscription.get("capacity") or 0),
        "activeCount": int(subscription.get("active_count") or len(subscription.get("already_subscribed") or []) + len(subscription.get("newly_subscribed") or [])),
        "failedCount": len(failed),
        "failed": failed,
    }
    _monitor.set_candidates(buy, sell, status)
    return status
