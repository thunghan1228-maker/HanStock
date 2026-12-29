"""HanStock Market Data Hub — 即時行情核心。

統一行情資料源：Shioaji Tick → 記憶體快取 → 1 分／5 分 K 聚合 → WebSocket 廣播。
所有消費者（Rule1、Rule2、905 戰法、LINE Bot、族群排行、K 線、警示）
都從此核心取得資料，不需要每增加一個功能就重新串一次 Shioaji。

架構：
  Shioaji ↔ QuoteService（既有）
       ↓ tick callback
  MarketDataHub（本模組）
       ├── Tick Cache（最新一筆 per code）
       ├── Bar Aggregator（1 分／5 分 K 即時聚合）
       ├── WebSocket Broadcaster（即時推送到前端/其他服務）
       └── REST Query（查詢與備援）
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from otc_index import is_regular_otc_session, taipei_minute_of_day

logger = logging.getLogger("hanstock.market_data_hub")

TW_TZ = timezone(timedelta(hours=8))

# K 棒聚合間隔（毫秒）
BAR_INTERVAL_1M_MS = 60 * 1000
RECENT_TRADES_KEPT = 128   # 每檔記最近幾筆成交，用來認出「同一筆從兩條連線進來」
BAR_INTERVAL_5M_MS = 5 * 60 * 1000
# 向下相容：既有程式若引用 BAR_INTERVAL_MS，仍代表 5 分 K。
BAR_INTERVAL_MS = BAR_INTERVAL_5M_MS

# 盤中主力進出：單筆成交達門檻即列入主力大單。
# 股票 volume 依目前 Hub 規格為「張」，amount 為該筆成交金額（元）。
# 2026-09-22 跟另一台工具的主力累計逐筆對照：它對應的是「單筆 ≥ 20 張」，沒有金額門檻；舊預設
# 「或金額 ≥ 100 萬」讓 450 元的股票 3 張就算主力，累計比它大好幾倍、翻正時間完全對不上。
# 金額門檻預設關閉，HANSTOCK_MAIN_FORCE_MIN_AMOUNT 設大於 0 才啟用。
MAIN_FORCE_MIN_LOTS = max(1, int(os.getenv("HANSTOCK_MAIN_FORCE_MIN_LOTS", "20")))
MAIN_FORCE_MIN_AMOUNT = max(0.0, float(os.getenv("HANSTOCK_MAIN_FORCE_MIN_AMOUNT", "0") or 0))
# 老師版「大戶%」（2026-10-18 用 10/16 上午 39 筆對過，平均差 0.7）：同一秒、同方向的成交先併成一筆，
# 滿 BIG_HOLDER_MIN_LOTS 張才算大戶；開盤第一筆（集合競價）一律算大戶賣；分母是近 5 日平均成交值（big_holder.py）。
# K 棒裡另存 big_buy_amount／big_sell_amount，跟上面單筆 ≥20 張的 main_* 互不影響。
BIG_HOLDER_MIN_LOTS = max(1, int(os.getenv("HANSTOCK_BIG_HOLDER_MIN_LOTS", "7")))
BIG_HOLDER_OPENING_BEFORE_MINUTE = 9 * 60 + 5   # 當天第一筆在 09:05 前才當開盤那筆（重啟後半路收到的不算）


# 2026-10-20：K 棒收尾要等「下一筆 tick」才會發生，冷門股整根 5 分鐘沒成交就不會有下一筆——老師 09:05 的 123 有燁興
# （09:00 那根衝高 3.26% 又收在 20MA 下），我們卻要等它下一次成交才處理到那根。改成時間到了（K 棒結束後再等幾秒給晚到的 tick）
# 就由背景執行緒把進行中的 K 棒收掉，走跟 tick 收尾一樣的流程。
BAR_FLUSH_GRACE_MS = max(0, int(os.getenv("HANSTOCK_BAR_FLUSH_GRACE_MS", "4000")))
BAR_FLUSH_POLL_SECONDS = 2.0

# 2026-12-11 使用者：台積電收盤 2010，5 分K 最後一根卻收 2020。13:25～13:30 是收盤集合競價（只有試撮、沒有成交），
# 13:30:00 那一筆收盤撮合才是當天收盤價，原本被「正式盤 09:00～13:29」擋在 K 棒外面 → 每天 5 分K 最後一根停在 13:20～13:25、收盤價對不上。
# 收盤撮合那一筆（瞬間價格穩定措施最多延後到 13:32 左右，留到 13:34）併進最後一根：5 分K 的 13:25～13:30、1 分K 的 13:30
# （跟歷史 1 分K、Yahoo 5 分K 一樣，一天 54 根 5 分K）。14:00 以後的盤後定價照舊不收。
CLOSE_MATCH_FIRST_MINUTE = 13 * 60 + 30
CLOSE_MATCH_LAST_MINUTE = 13 * 60 + 34
_DAY_MS = 86_400_000
_TW_OFFSET_MS = 8 * 3_600_000


def _close_match_ms(ts_ms: int) -> int:
    """同一個台北交易日的 13:30:00.000（UTC 毫秒）。"""
    midnight = ts_ms - ((ts_ms + _TW_OFFSET_MS) % _DAY_MS)
    return midnight + CLOSE_MATCH_FIRST_MINUTE * 60_000


def _bar_start_ms(ts_ms: int, interval_ms: int = BAR_INTERVAL_5M_MS) -> int:
    """將 timestamp (ms) 對齊到指定 K 棒週期起始點。"""
    if interval_ms <= 0:
        raise ValueError("interval_ms 必須大於 0")
    return ts_ms - (ts_ms % interval_ms)


def _now_tw() -> datetime:
    return datetime.now(TW_TZ)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _trade_side(tick_data: dict[str, Any]) -> str:
    """Shioaji TickType：1=外盤買進、2=內盤賣出、其餘=中性。"""
    tick_type = tick_data.get("tick_type")
    if tick_type == 1:
        return "buy"
    if tick_type == 2:
        return "sell"
    return "neutral"


def _is_main_force_trade(tick_data: dict[str, Any], *, futures: bool = False) -> bool:
    """以單筆張數或成交金額辨識大單；門檻可由環境變數調整。"""
    try:
        volume = max(0, int(tick_data.get("volume", 0) or 0))
    except (TypeError, ValueError):
        volume = 0
    if volume >= MAIN_FORCE_MIN_LOTS:
        return True
    if futures or MAIN_FORCE_MIN_AMOUNT <= 0:
        return False
    try:
        amount = float(tick_data.get("amount", 0) or 0)
    except (TypeError, ValueError):
        amount = 0.0
    if amount <= 0:
        try:
            amount = float(tick_data.get("close", 0) or 0) * volume * 1000
        except (TypeError, ValueError):
            amount = 0.0
    return amount >= MAIN_FORCE_MIN_AMOUNT


@dataclass(slots=True)
class Bar:
    """通用 OHLCV K 棒。"""
    ts: int  # bar 起始時間 (UTC ms)
    open: float
    high: float
    low: float
    close: float
    volume: int = 0
    tick_count: int = 0
    buy_volume: int = 0
    sell_volume: int = 0
    neutral_volume: int = 0
    main_buy_volume: int = 0
    main_sell_volume: int = 0
    main_buy_amount: float = 0.0
    main_sell_amount: float = 0.0
    main_tick_count: int = 0
    total_amount: float = 0.0
    total_volume: int = 0
    # 老師版大戶：已結算的同秒併單大戶買／賣金額，加上還在累積的那一秒（同一秒一定落在同一根 K 棒）
    big_buy_amount: float = 0.0
    big_sell_amount: float = 0.0
    big_sec: int = -1
    big_pend_buy_volume: int = 0
    big_pend_buy_amount: float = 0.0
    big_pend_sell_volume: int = 0
    big_pend_sell_amount: float = 0.0

    def _flush_big_second(self) -> None:
        if self.big_pend_buy_volume >= BIG_HOLDER_MIN_LOTS:
            self.big_buy_amount += self.big_pend_buy_amount
        if self.big_pend_sell_volume >= BIG_HOLDER_MIN_LOTS:
            self.big_sell_amount += self.big_pend_sell_amount
        self.big_pend_buy_volume = self.big_pend_sell_volume = 0
        self.big_pend_buy_amount = self.big_pend_sell_amount = 0.0

    def _update_big(self, side: str, volume: int, amount: float, tick_sec: int, opening: bool) -> None:
        if opening:
            self.big_sell_amount += max(0.0, amount)
            return
        if side not in ("buy", "sell") or tick_sec < 0:
            return
        if tick_sec != self.big_sec:
            self._flush_big_second()
            self.big_sec = tick_sec
        if side == "buy":
            self.big_pend_buy_volume += volume
            self.big_pend_buy_amount += max(0.0, amount)
        else:
            self.big_pend_sell_volume += volume
            self.big_pend_sell_amount += max(0.0, amount)

    def big_totals(self) -> tuple[float, float]:
        """含還在累積那一秒（已滿門檻的才算）的大戶買、賣金額。"""
        buy = self.big_buy_amount + (self.big_pend_buy_amount if self.big_pend_buy_volume >= BIG_HOLDER_MIN_LOTS else 0.0)
        sell = self.big_sell_amount + (self.big_pend_sell_amount if self.big_pend_sell_volume >= BIG_HOLDER_MIN_LOTS else 0.0)
        return buy, sell

    def update(
        self,
        price: float,
        volume: int = 0,
        side: str = "neutral",
        is_main_force: bool = False,
        amount: float = 0.0,
        total_amount: float = 0.0,
        total_volume: int = 0,
        tick_sec: int = -1,
        opening: bool = False,
    ) -> None:
        if self.tick_count == 0:
            self.open = price
            self.high = price
            self.low = price
        else:
            self.high = max(self.high, price)
            self.low = min(self.low, price)
        self.close = price
        self.volume += volume
        if side == "buy":
            self.buy_volume += volume
            if is_main_force:
                self.main_buy_volume += volume
                self.main_buy_amount += max(0.0, amount)
        elif side == "sell":
            self.sell_volume += volume
            if is_main_force:
                self.main_sell_volume += volume
                self.main_sell_amount += max(0.0, amount)
        else:
            self.neutral_volume += volume
        if is_main_force and side in ("buy", "sell"):
            self.main_tick_count += 1
        self.tick_count += 1
        # Shioaji tick 自帶的 total_amount 是「今日累計成交金額」，同一天內
        # 只會愈來愈大；取這根 bar 收到的所有tick裡最大的一筆即可，不用累加。
        if total_amount > self.total_amount:
            self.total_amount = total_amount
        if total_volume > self.total_volume:
            self.total_volume = total_volume
        self._update_big(side, volume, amount, tick_sec, opening)

    def to_dict(self) -> dict[str, Any]:
        big_buy, big_sell = self.big_totals()
        return {
            "ts": self.ts,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "tick_count": self.tick_count,
            "buy_volume": self.buy_volume,
            "sell_volume": self.sell_volume,
            "neutral_volume": self.neutral_volume,
            "main_buy_volume": self.main_buy_volume,
            "main_sell_volume": self.main_sell_volume,
            "main_net_volume": self.main_buy_volume - self.main_sell_volume,
            "main_buy_amount": round(self.main_buy_amount),
            "main_sell_amount": round(self.main_sell_amount),
            "main_net_amount": round(self.main_buy_amount - self.main_sell_amount),
            "main_tick_count": self.main_tick_count,
            # 即時 bar 與歷史 tick 回補使用同一份資料契約。前端會以此旗標
            # 判斷是否建立盤中主力副圖；缺少旗標時即使淨量已有數字也不會畫。
            "main_force_available": True,
            # 當日累計成交金額（來自tick本身，不是這根bar自己的成交額），
            # 給大戶力等需要「淨額佔當日總成交額比例」的指標當分母用。
            # 沒有這個欄位（例如歷史tick回補資料沒有total_amount）時是0，
            # 呼叫端要自行判斷0是否代表資料缺失。
            "total_amount": round(self.total_amount),
            # 當日累計成交量（張，同樣來自tick本身）；跟total_amount一起可算出不受
            # 訂閱起點影響的當日VWAP，主力累計翻多空的量比也用它。
            "total_volume": self.total_volume,
            # 老師版大戶（同秒同方向併單 ≥ BIG_HOLDER_MIN_LOTS 張，開盤第一筆算賣）
            "big_buy_amount": round(big_buy),
            "big_sell_amount": round(big_sell),
        }


# 向下相容：保留舊類別名稱。
Bar5m = Bar


class BarAggregator:
    """Per-code 即時 K 棒聚合器。保留當日所有已完成 bar + 當前進行中 bar。"""

    def __init__(self, interval_ms: int = BAR_INTERVAL_5M_MS, interval_name: str = "5m", track_big: bool = True) -> None:
        if interval_ms <= 0:
            raise ValueError("interval_ms 必須大於 0")
        self.interval_ms = interval_ms
        self.interval_name = interval_name
        # 老師版大戶只算股票；台指期的 aggregator 不追蹤
        self.track_big = track_big
        self._big_seen: set[str] = set()
        self._lock = threading.RLock()
        # code → list of completed bars (today)
        self._completed: dict[str, list[Bar]] = defaultdict(list)
        # code → current (incomplete) bar
        self._current: dict[str, Bar] = {}
        # code → 已經被 flush_due 時間到收掉的那根 K 棒起點；晚到的 tick 不能再改它，下一根開始時也不能重複收一次
        self._closed_ts: dict[str, int] = {}
        # 當日日期（台北），用於跨日清理
        self._trade_date: str = _now_tw().strftime("%Y-%m-%d")

    def on_tick(
        self,
        code: str,
        price: float,
        volume: int,
        tick_ts_ms: int,
        side: str = "neutral",
        is_main_force: bool = False,
        amount: float = 0.0,
        total_amount: float = 0.0,
        total_volume: int = 0,
    ) -> Optional[Bar]:
        """收到 tick 時更新 bar。若跨 bar 則回傳剛完成的 bar，否則回傳 None。"""
        self._check_day_rollover()
        bar_start = _bar_start_ms(tick_ts_ms, self.interval_ms)
        completed_bar: Optional[Bar] = None
        tick_sec = tick_ts_ms // 1000 if self.track_big else -1

        with self._lock:
            current = self._current.get(code)
            # 忽略比目前 K 棒更早的延遲 tick，避免時間倒退與 K 棒順序錯亂。
            if current is not None and bar_start < current.ts:
                logger.debug(
                    "[%s] 忽略延遲 tick: code=%s tick_bar=%s current_bar=%s",
                    self.interval_name,
                    code,
                    bar_start,
                    current.ts,
                )
                return None
            # 這根已經被時間到收掉了（flush_due），晚到的 tick 不再改它。
            if current is not None and bar_start <= self._closed_ts.get(code, -1):
                logger.debug("[%s] 忽略已收尾那根的晚到 tick: code=%s bar=%s", self.interval_name, code, bar_start)
                return None

            opening = False
            if self.track_big and code not in self._big_seen:
                self._big_seen.add(code)
                local = datetime.fromtimestamp(tick_ts_ms / 1000, TW_TZ)
                opening = local.hour * 60 + local.minute < BIG_HOLDER_OPENING_BEFORE_MINUTE
            if current is None or current.ts != bar_start:
                # 新 bar 開始
                if current is not None and current.tick_count > 0 and self._closed_ts.get(code) != current.ts:
                    self._completed[code].append(current)
                    completed_bar = current
                self._current[code] = Bar(ts=bar_start, open=price, high=price, low=price, close=price)
                self._current[code].update(
                    price, volume, side, is_main_force, amount, total_amount, total_volume, tick_sec, opening
                )
            else:
                current.update(
                    price, volume, side, is_main_force, amount, total_amount, total_volume, tick_sec, opening
                )

        return completed_bar

    def get_bars(self, code: str, include_current: bool = True) -> list[dict[str, Any]]:
        """取得指定股票今日所有 K 棒（含或不含進行中 bar）。"""
        with self._lock:
            bars = [b.to_dict() for b in self._completed.get(code, [])]
            if include_current:
                current = self._current.get(code)
                if current and current.tick_count > 0 and self._closed_ts.get(code) != current.ts:
                    bars.append(current.to_dict())
        return bars

    def flush_due(self, now_ms: int, grace_ms: int = 0, *, only_regular_session: bool = True) -> list[tuple[str, Bar]]:
        """時間到了、卻一直等不到下一筆 tick 的進行中 K 棒（冷門股整根沒成交）：收進已完成清單並回傳 (code, bar)。
        只收正式盤（09:00～13:30）內結束的那幾根；同一根不會收兩次，之後晚到的同一根 tick 會被忽略。"""
        done: list[tuple[str, Bar]] = []
        with self._lock:
            for code, current in list(self._current.items()):
                if current.tick_count <= 0 or self._closed_ts.get(code) == current.ts:
                    continue
                if current.ts + self.interval_ms + grace_ms > now_ms:
                    continue
                if only_regular_session and not is_regular_otc_session(current.ts):
                    continue
                self._completed[code].append(current)
                self._closed_ts[code] = current.ts
                done.append((code, current))
        return done

    def get_current_bar(self, code: str) -> Optional[dict[str, Any]]:
        """取得進行中的 bar。"""
        with self._lock:
            current = self._current.get(code)
            if current and current.tick_count > 0:
                return current.to_dict()
        return None

    def get_all_latest(self) -> dict[str, dict[str, Any]]:
        """取得所有 code 的最新 bar（進行中優先，否則最後完成的）。"""
        result: dict[str, dict[str, Any]] = {}
        with self._lock:
            for code in set(list(self._completed.keys()) + list(self._current.keys())):
                current = self._current.get(code)
                if current and current.tick_count > 0:
                    result[code] = current.to_dict()
                elif code in self._completed and self._completed[code]:
                    result[code] = self._completed[code][-1].to_dict()
        return result

    def _check_day_rollover(self) -> None:
        today = _now_tw().strftime("%Y-%m-%d")
        if today != self._trade_date:
            with self._lock:
                if today == self._trade_date:
                    return   # 等鎖的時候別條報價線已經換好日了：再清一次會把它剛收到的開盤那筆洗掉
                self._completed.clear()
                self._current.clear()
                self._closed_ts.clear()
                self._big_seen.clear()
                self._trade_date = today


class MarketDataHub:
    """統一即時行情核心。

    接收 QuoteService 的 tick callback，維護：
    1. Tick Cache（最新一筆 per code）
    2. 1 分／5 分 K 聚合（BarAggregator）
    3. WebSocket 廣播（asyncio event loop）
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # Tick Cache: code → latest tick dict
        self._tick_cache: dict[str, dict[str, Any]] = {}
        self._tick_timestamps: dict[str, float] = {}
        # code → (最近幾筆成交的指紋集合, 依先後排的同一批)：同一筆從兩條連線進來只算一次，見 _already_counted
        self._recent_trades: dict[str, tuple[set[int], deque[int]]] = {}
        # Bar Aggregators：1 分 K 與既有 5 分 K 同時由同一份 tick 更新。
        self.bars_1m = BarAggregator(BAR_INTERVAL_1M_MS, "1m")
        self.bars = BarAggregator(BAR_INTERVAL_5M_MS, "5m")
        # 台指期使用獨立 aggregator，避免與同名股票代號或股票盤別混在一起。
        self.futures_bars_1m = BarAggregator(BAR_INTERVAL_1M_MS, "futures-1m", track_big=False)
        self.futures_bars = BarAggregator(BAR_INTERVAL_5M_MS, "futures-5m", track_big=False)
        # 2026-12-21 使用者（後端存內外盤）：這個程序今天第一根 K 棒的內外盤是不是只收到一部分，見 _note_io_coverage。
        # code → (台北日序號, 這個程序今天第一次收到這檔任何 tick 的時間)
        self._first_tick_seen: dict[str, tuple[int, int]] = {}
        # code → (台北日序號, 1 分K 只收到一部分的那根起點或 None, 5 分K 同)
        self._io_partial_starts: dict[str, tuple[int, Optional[int], Optional[int]]] = {}
        # WebSocket subscribers: set of asyncio.Queue (one per connected client)
        self._ws_subscribers: set[asyncio.Queue] = set()
        self._ws_lock = threading.Lock()
        # Event loop reference (set by WebSocket server startup)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Stats
        self._total_ticks: int = 0
        self._total_bars_completed: int = 0
        self._total_bars_1m_completed: int = 0
        self._total_bars_flushed: int = 0
        self._flusher_started: bool = False
        self._total_futures_bars_completed: int = 0
        self._total_futures_bars_1m_completed: int = 0

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """設定 asyncio event loop（WebSocket 廣播用）。"""
        self._loop = loop

    # ------------------------------------------------------------------
    # Tick 接收（由 QuoteService callback 呼叫，在 Shioaji 執行緒中）
    # ------------------------------------------------------------------

    def _already_counted(self, code: str, tick_data: dict[str, Any]) -> bool:
        """這筆成交是不是剛剛就算過了（成交時間、累計量、單量、價格都一樣）。
        2026-12-29 盤中：同一檔被訂在兩三條共享連線上，每筆成交進來兩三次，那天的大單量、大戶力、分K 成交量多算兩三倍。
        訂閱那邊已經改成一檔只佔一條，這裡再擋一次。沒有累計量、單量、成交時間的（盤前試撮、測試資料）不判斷，照舊收。"""
        total, volume, tick_time = tick_data.get("total_volume"), tick_data.get("volume"), tick_data.get("tick_time")
        if not total or not volume or not tick_time:
            return False
        key = hash((tick_time, total, volume, tick_data.get("close"), bool(tick_data.get("simtrade")), bool(tick_data.get("intraday_odd"))))
        with self._lock:
            keys, order = self._recent_trades.setdefault(code, (set(), deque()))
            if key in keys:
                return True
            keys.add(key)
            order.append(key)
            if len(order) > RECENT_TRADES_KEPT:
                keys.discard(order.popleft())
        return False

    def on_stock_tick(self, tick_data: dict[str, Any]) -> None:
        """接收台股 tick，更新 cache 與 bar aggregator，並廣播。"""
        code = tick_data.get("code", "")
        if not code:
            return

        price = tick_data.get("close")
        volume = tick_data.get("volume", 0) or 0
        if price is None:
            return
        if self._already_counted(code, tick_data):
            return
        side = _trade_side(tick_data)
        is_main_force = _is_main_force_trade(tick_data)
        try:
            trade_amount = max(0.0, float(tick_data.get("amount", 0) or 0))
        except (TypeError, ValueError):
            trade_amount = 0.0
        if trade_amount <= 0:
            trade_amount = max(0.0, float(price) * max(0, int(volume)) * 1000)
        try:
            total_amount = max(0.0, float(tick_data.get("total_amount", 0) or 0))
        except (TypeError, ValueError):
            total_amount = 0.0
        try:
            total_volume = max(0, int(tick_data.get("total_volume", 0) or 0))
        except (TypeError, ValueError):
            total_volume = 0

        # 更新 Tick Cache
        with self._lock:
            self._tick_cache[code] = tick_data
            self._tick_timestamps[code] = time.time()
            self._total_ticks += 1

        # 計算 tick timestamp (ms)
        tick_ts_ms = self._extract_tick_ts_ms(tick_data)

        # 逐筆 callback 直接送入同秒大單偵測器；不輪詢、不等待分 K 完成。
        try:
            from intraday_large_order import get_intraday_large_order_monitor
            get_intraday_large_order_monitor().on_tick(tick_data, tick_ts_ms)
        except Exception:  # noqa: BLE001
            logger.exception("盤中瞬間大單偵測失敗 code=%s", code)

        # 08:30-09:00盤前試撮(simtrade)跟零股(intraday_odd)不是正式撮合，
        # 歷史路徑(otc_index.is_regular_otc_session／
        # stock_bar_bootstrap._is_formal_stock_bar)已經會濾掉，即時分K
        # aggregator這裡之前完全沒過濾：盤前試撮tick會被聚合成假的
        # 08:xx分K，intraday_kline_signals把收到的第一根bar當成09:00-09:05
        # 基準(905)，誤判成真的905就會讓後面所有訊號的基準都是錯的，且
        # 訊號時間戳會出現不可能的盤前時間。這裡只過濾「餵進分K
        # aggregator」這一步，不影響即時報價快取/廣播(盤前試撮價還是要
        # 正常顯示成目前價格)。
        formal_trade = not bool(tick_data.get("simtrade")) and not bool(tick_data.get("intraday_odd"))
        is_regular_tick = is_regular_otc_session(tick_ts_ms) and formal_trade
        # 收盤撮合（見 CLOSE_MATCH_FIRST_MINUTE）：1 分K 收進 13:30 那根，5 分K 收進 13:25～13:30 那根
        is_close_tick = formal_trade and not is_regular_tick and CLOSE_MATCH_FIRST_MINUTE <= taipei_minute_of_day(tick_ts_ms) <= CLOSE_MATCH_LAST_MINUTE
        close_ms = _close_match_ms(tick_ts_ms) if is_close_tick else 0
        ts_1m = close_ms if is_close_tick else tick_ts_ms
        ts_5m = close_ms - 1 if is_close_tick else tick_ts_ms
        self._note_io_coverage(code, tick_ts_ms, is_regular_tick or is_close_tick, ts_1m, ts_5m, volume, total_volume)

        # 連次連量、買賣盤竭盡（2026-12-24 使用者，tick_runs.py）：只收正式成交，在這裡只做加減，寫資料庫在它自己的執行緒。
        if is_regular_tick or is_close_tick:
            try:
                from tick_runs import monitor as tick_run_monitor
                tick_run_monitor.on_trade(code, side, float(price), int(volume), total_volume, tick_ts_ms, tick_data, closing=is_close_tick)
            except Exception:  # noqa: BLE001
                logger.exception("連次連量計算失敗 code=%s", code)

        # 更新 1 分 K Aggregator
        completed_bar_1m = (
            self.bars_1m.on_tick(
                code, price, volume, ts_1m, side, is_main_force, trade_amount, total_amount, total_volume
            )
            if is_regular_tick or is_close_tick else None
        )
        if completed_bar_1m:
            self._total_bars_1m_completed += 1
            try:
                from main_force_flip_signals import get_main_force_flip_monitor
                from stock_groups import industry_group_codes
                if code in industry_group_codes():  # 只掃 67 個族群的股票（開過圖的 ETF／股期標的不掃）
                    get_main_force_flip_monitor().on_bar_completed(code, completed_bar_1m.to_dict())
            except Exception:  # noqa: BLE001
                logger.exception("主力累計翻多空偵測失敗 code=%s", code)
            try:
                from gap_vwap_signals import get_gap_vwap_monitor
                from stock_groups import industry_group_codes
                if code in industry_group_codes():  # 88 開低站上VWAP／87 開高跌破VWAP（2026-11-02 使用者）
                    get_gap_vwap_monitor().on_bar_completed(code, completed_bar_1m.to_dict())
            except Exception:  # noqa: BLE001
                logger.exception("88/87 開低開高VWAP偵測失敗 code=%s", code)
            self._broadcast({
                "type": "bar1m_completed",
                "interval": "1m",
                "code": code,
                "bar": completed_bar_1m.to_dict(),
            })

        # 更新既有 5 分 K Aggregator
        completed_bar = (
            self.bars.on_tick(
                code, price, volume, ts_5m, side, is_main_force, trade_amount, total_amount, total_volume
            )
            if is_regular_tick or is_close_tick else None
        )
        if completed_bar:
            self._handle_stock_bar_5m_completed(code, completed_bar)

        # 廣播 tick
        self._broadcast({
            "type": "tick",
            "code": code,
            "data": tick_data,
        })

    def _handle_stock_bar_5m_completed(self, code: str, completed_bar: "Bar") -> None:
        """一根股票 5 分 K 收尾後的後續處理（tick 跨根收尾、時間到收尾共用）。"""
        self._total_bars_completed += 1
        try:
            from intraday_kline_signals import get_intraday_kline_signal_monitor
            from stock_groups import industry_group_codes
            if code in industry_group_codes():  # 只掃 67 個族群的股票（開過圖的 ETF／股期標的不掃）
                get_intraday_kline_signal_monitor().on_bar_completed(code, completed_bar.to_dict())
        except Exception:  # noqa: BLE001
            logger.exception("五分鐘K訊號偵測失敗 code=%s", code)
        try:   # 2026-12-06 最小阻力線 5 分K（一百根 EMA 斜率＋關鍵點突破）：有訂逐筆的股票每根收完跑一次，不新增訂閱
            from mrl_intraday import get_mrl_intraday_monitor
            from stock_groups import industry_group_codes, tick_scan_codes
            if code in tick_scan_codes():
                bar_dict = completed_bar.to_dict()
                if code not in industry_group_codes():   # 族群股的 5 分K 上面那個偵測會存；新加的（不在族群裡）要自己存，明天的百日線才有歷史
                    from intraday_kline_signals import flush_pending_bars_5m, queue_bar_5m
                    queue_bar_5m(code, bar_dict)
                    flush_pending_bars_5m()
                get_mrl_intraday_monitor().on_bar_completed(code, bar_dict)
        except Exception:  # noqa: BLE001
            logger.exception("最小阻力線 5 分K 偵測失敗 code=%s", code)
        try:   # 2026-12-08 RSI 共振 15 分K 盤中名單（50中軸／擺盪加碼＋全週期共振）：同一批股票、同一根 5 分K，湊滿 15 分K 才算
            from rsi_intraday import get_rsi_intraday_monitor
            from stock_groups import tick_scan_codes
            if code in tick_scan_codes():
                get_rsi_intraday_monitor().on_bar_completed(code, completed_bar.to_dict())
        except Exception:  # noqa: BLE001
            logger.exception("RSI 共振 15 分K 偵測失敗 code=%s", code)
        try:   # 2026-12-10 布林擠壓突破盤中名單（擠壓後第一根碰上軌／下軌＋兩軌張開；5 分K 和日線盤中即時）：同一批股票、同一根 5 分K
            from bb_intraday import get_bb_intraday_monitor
            from stock_groups import tick_scan_codes
            if code in tick_scan_codes():
                get_bb_intraday_monitor().on_bar_completed(code, completed_bar.to_dict())
        except Exception:  # noqa: BLE001
            logger.exception("布林擠壓突破偵測失敗 code=%s", code)
        self._broadcast({
            "type": "bar_completed",
            "interval": "5m",
            "code": code,
            "bar": completed_bar.to_dict(),
        })

    def flush_due_stock_bars(self, now_ms: int | None = None) -> int:
        """把時間到了卻等不到下一筆 tick 的股票 5 分 K 收掉（冷門股）；回傳這次收了幾根。"""
        now = _now_ms() if now_ms is None else int(now_ms)
        done = self.bars.flush_due(now, BAR_FLUSH_GRACE_MS)
        for code, bar in done:
            self._total_bars_flushed += 1
            self._handle_stock_bar_5m_completed(code, bar)
        return len(done)

    def start_bar_flusher(self) -> bool:
        """啟動背景執行緒，每幾秒檢查一次有沒有要時間到收尾的 5 分 K。已啟動回 False。"""
        with self._lock:
            if self._flusher_started:
                return False
            self._flusher_started = True

        def _loop() -> None:
            while True:
                time.sleep(BAR_FLUSH_POLL_SECONDS)
                try:
                    self.flush_due_stock_bars()
                except Exception:  # noqa: BLE001
                    logger.exception("5 分 K 時間到收尾失敗")

        threading.Thread(target=_loop, name="hanstock-bar-flusher", daemon=True).start()
        return True

    def on_futures_tick(self, tick_data: dict[str, Any]) -> None:
        """接收台指期 tick，更新 cache、1m/5m K 棒並廣播。"""
        code = str(tick_data.get("code", "TXFR1") or "TXFR1").strip().upper()
        price = tick_data.get("close")
        volume = tick_data.get("volume", 0) or 0
        if price is None:
            return
        side = _trade_side(tick_data)
        is_main_force = _is_main_force_trade(tick_data, futures=True)

        with self._lock:
            self._tick_cache[f"FUT:{code}"] = tick_data
            self._tick_timestamps[f"FUT:{code}"] = time.time()
            self._total_ticks += 1

        tick_ts_ms = self._extract_tick_ts_ms(tick_data)
        completed_bar_1m = self.futures_bars_1m.on_tick(
            code, price, volume, tick_ts_ms, side, is_main_force
        )
        if completed_bar_1m:
            self._total_futures_bars_1m_completed += 1
            self._broadcast({
                "type": "futures_bar1m_completed",
                "interval": "1m",
                "code": code,
                "bar": completed_bar_1m.to_dict(),
            })

        completed_bar = self.futures_bars.on_tick(
            code, price, volume, tick_ts_ms, side, is_main_force
        )
        if completed_bar:
            self._total_futures_bars_completed += 1
            self._broadcast({
                "type": "futures_bar_completed",
                "interval": "5m",
                "code": code,
                "bar": completed_bar.to_dict(),
            })

        self._broadcast({
            "type": "futures_tick",
            "code": code,
            "data": tick_data,
        })

    # ------------------------------------------------------------------
    # 查詢 API（REST 備援 + intradayScan 使用）
    # ------------------------------------------------------------------

    def get_tick(self, code: str) -> Optional[dict[str, Any]]:
        """取得最新 tick（REST 查詢用）。"""
        with self._lock:
            tick = self._tick_cache.get(code)
            if tick is None:
                return None
            result = dict(tick)
            ts = self._tick_timestamps.get(code)
            result["hub_age_seconds"] = round(time.time() - ts, 1) if ts else None
            return result

    def get_ticks(self, codes: list[str]) -> dict[str, Optional[dict[str, Any]]]:
        """批次取得多檔最新 tick。"""
        return {code: self.get_tick(code) for code in codes}

    def get_all_ticks(self) -> dict[str, dict[str, Any]]:
        """取得所有已快取的 tick。"""
        with self._lock:
            result = {}
            now = time.time()
            for code, tick in self._tick_cache.items():
                r = dict(tick)
                ts = self._tick_timestamps.get(code)
                r["hub_age_seconds"] = round(now - ts, 1) if ts else None
                result[code] = r
            return result

    def _note_io_coverage(
        self, code: str, tick_ts_ms: int, formal: bool, ts_1m: int, ts_5m: int, volume: Any, total_volume: Any,
    ) -> None:
        """記下這檔今天在這個程序收到的第一根 K 棒，內外盤是不是只收到一部分（2026-12-21 使用者：後端存內外盤）。
        那根開始以前就收過這檔的 tick（開盤前的試撮也算），或這筆就是當天第一筆成交（累計量＝這筆量），那根就是完整的；
        不然（重新部署後、盤中才訂閱）那根前半段的逐筆沒收到，內外盤會少算，落盤時標成不完整（main_force_store.IO_PARTIAL_KEY）。
        只記第一根；被擠掉訂閱又訂回來的那根這裡看不出來。每筆 tick 都會跑，台北日期用整數算、不用 strftime。"""
        day = (tick_ts_ms + _TW_OFFSET_MS) // _DAY_MS
        with self._lock:
            seen = self._first_tick_seen.get(code)
            if seen is None or seen[0] != day:
                seen = self._first_tick_seen[code] = (day, tick_ts_ms)
            known = self._io_partial_starts.get(code)
            if not formal or (known is not None and known[0] == day):
                return
            try:
                first_trade = 0 < int(total_volume) == int(volume)
            except (TypeError, ValueError, OverflowError):
                first_trade = False
            starts: list[Optional[int]] = []
            for ts, interval_ms in ((ts_1m, BAR_INTERVAL_1M_MS), (ts_5m, BAR_INTERVAL_5M_MS)):
                start = _bar_start_ms(ts, interval_ms)
                starts.append(None if first_trade or seen[1] < start else start)
            self._io_partial_starts[code] = (day, starts[0], starts[1])

    def io_partial_bar_ts(self, code: str, interval: str) -> Optional[int]:
        """這檔今天在這個程序的第一根 1m／5m K 棒如果只收到一部分逐筆，回那根的起點；完整、還沒收到就回 None。
        主力副圖落盤（main_force_collector、stock_bar_bootstrap）用來把那根的內外盤標成不完整，不影響給圖表的 K 棒。"""
        with self._lock:
            known = self._io_partial_starts.get(code)
        if known is None:
            return None
        return {"1m": known[1], "5m": known[2]}.get(interval)

    def get_live_bars_1m(self, code: str) -> list[dict[str, Any]]:
        """取得指定股票今日 1 分 K（含進行中的 K 棒）。"""
        return self.bars_1m.get_bars(code, include_current=True)

    def get_live_bars_1m_batch(self, codes: list[str]) -> dict[str, list[dict[str, Any]]]:
        """批次取得多檔今日 1 分 K。"""
        return {code: self.get_live_bars_1m(code) for code in codes}

    def get_live_bars(self, code: str) -> list[dict[str, Any]]:
        """取得指定股票今日 5 分 K（供 intradayScan 使用）。"""
        return self.bars.get_bars(code, include_current=True)

    def get_live_bars_batch(self, codes: list[str]) -> dict[str, list[dict[str, Any]]]:
        """批次取得多檔今日 5 分 K。"""
        return {code: self.get_live_bars(code) for code in codes}

    def get_live_futures_bars_1m(self, code: str) -> list[dict[str, Any]]:
        """取得指定期貨合約本次執行期間的 1 分 K（含進行中 K 棒）。"""
        return self.futures_bars_1m.get_bars(code.strip().upper(), include_current=True)

    def get_live_futures_bars(self, code: str) -> list[dict[str, Any]]:
        """取得指定期貨合約本次執行期間的 5 分 K（含進行中 K 棒）。"""
        return self.futures_bars.get_bars(code.strip().upper(), include_current=True)

    def get_hub_status(self) -> dict[str, Any]:
        """取得 Hub 狀態摘要。"""
        with self._lock:
            tick_count = len(self._tick_cache)
            timestamps = list(self._tick_timestamps.values())
            latest_ts = max(timestamps) if timestamps else None
            age = round(time.time() - latest_ts, 1) if latest_ts else None

        with self._ws_lock:
            ws_count = len(self._ws_subscribers)

        return {
            "cached_tick_count": tick_count,
            "latest_tick_age_seconds": age,
            "total_ticks_received": self._total_ticks,
            "total_bars_completed": self._total_bars_completed,
            "total_bars_1m_completed": self._total_bars_1m_completed,
            "total_bars_flushed": self._total_bars_flushed,
            "total_futures_bars_completed": self._total_futures_bars_completed,
            "total_futures_bars_1m_completed": self._total_futures_bars_1m_completed,
            "websocket_clients": ws_count,
            "bar_aggregator_codes": len(self.bars._current),
            "bar_aggregator_1m_codes": len(self.bars_1m._current),
            "futures_bar_aggregator_codes": len(self.futures_bars._current),
            "futures_bar_aggregator_1m_codes": len(self.futures_bars_1m._current),
        }

    # ------------------------------------------------------------------
    # WebSocket 廣播
    # ------------------------------------------------------------------

    def subscribe_ws(self) -> asyncio.Queue:
        """新增一個 WebSocket 訂閱者，回傳其 message queue。"""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        with self._ws_lock:
            self._ws_subscribers.add(queue)
        logger.info("[Hub] WebSocket 訂閱者加入（目前 %d 人）", len(self._ws_subscribers))
        return queue

    def unsubscribe_ws(self, queue: asyncio.Queue) -> None:
        """移除 WebSocket 訂閱者。"""
        with self._ws_lock:
            self._ws_subscribers.discard(queue)
        logger.info("[Hub] WebSocket 訂閱者離開（目前 %d 人）", len(self._ws_subscribers))

    def _broadcast(self, message: dict[str, Any]) -> None:
        """將訊息廣播到所有 WebSocket 訂閱者（thread-safe）。"""
        if not self._ws_subscribers:
            return

        with self._ws_lock:
            dead_queues: list[asyncio.Queue] = []
            for queue in self._ws_subscribers:
                try:
                    queue.put_nowait(message)
                except asyncio.QueueFull:
                    # 客戶端消費太慢，丟棄最舊的訊息
                    try:
                        queue.get_nowait()
                        queue.put_nowait(message)
                    except Exception:
                        dead_queues.append(queue)
                except Exception:
                    dead_queues.append(queue)

            for q in dead_queues:
                self._ws_subscribers.discard(q)

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_tick_ts_ms(tick_data: dict[str, Any]) -> int:
        """從 tick_data 中提取 timestamp (ms)。"""
        # 優先使用 tick_time ISO string
        tick_time = tick_data.get("tick_time", "")
        if tick_time and isinstance(tick_time, str):
            try:
                dt = datetime.fromisoformat(tick_time)
                return int(dt.timestamp() * 1000)
            except (ValueError, TypeError):
                pass
        # fallback: 使用當前時間
        return _now_ms()


# ------------------------------------------------------------------
# 全域單例
# ------------------------------------------------------------------

_hub: Optional[MarketDataHub] = None


def get_market_data_hub() -> MarketDataHub:
    """取得全域 MarketDataHub 單例。"""
    global _hub
    if _hub is None:
        _hub = MarketDataHub()
    return _hub
