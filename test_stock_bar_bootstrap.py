from __future__ import annotations

import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from otc_index import TW_TZ
from stock_bar_bootstrap import (
    _historical_tick_metrics,
    _safe_bar,
    clear_stock_bar_bootstrap_cache,
    get_resilient_stock_bars,
    repair_recent_stock_bars_once,
)


def ts(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TW_TZ).timestamp() * 1000)


class FakeApi:
    def __init__(self) -> None:
        self.kbars_calls = 0
        self.ticks_calls = 0
        self.kbars_dates: list[tuple[str, str]] = []
        self.ticks_dates: list[str] = []
        self.kbars_error: Exception | None = None

    def kbars(self, *, contract, start: str, end: str):
        self.kbars_calls += 1
        self.kbars_dates.append((start, end))
        if self.kbars_error is not None:
            raise self.kbars_error
        # Shioaji KBars 的 ts 是「收棒時間」；09:01 代表 09:00~09:01。
        closes = [
            datetime(2026, 8, 7, 9, 1, tzinfo=TW_TZ),
            datetime(2026, 8, 7, 9, 2, tzinfo=TW_TZ),
            datetime(2026, 8, 7, 9, 3, tzinfo=TW_TZ),
            datetime(2026, 8, 7, 9, 4, tzinfo=TW_TZ),
            datetime(2026, 8, 7, 9, 5, tzinfo=TW_TZ),
            datetime(2026, 8, 7, 9, 6, tzinfo=TW_TZ),
        ]
        return {
            "ts": closes,
            "Open": [100, 101, 102, 103, 104, 105],
            "High": [101, 102, 103, 104, 105, 106],
            "Low": [99, 100, 101, 102, 103, 104],
            "Close": [100.5, 101.5, 102.5, 103.5, 104.5, 105.5],
            "Volume": [10, 20, 30, 40, 50, 60],
        }

    def ticks(self, *, contract, date: str, **_kwargs):
        self.ticks_calls += 1
        self.ticks_dates.append(date)
        return {
            "ts": [
                datetime(2026, 8, 7, 9, 0, 10, tzinfo=TW_TZ),
                datetime(2026, 8, 7, 9, 0, 20, tzinfo=TW_TZ),
                datetime(2026, 8, 7, 9, 1, 10, tzinfo=TW_TZ),
                datetime(2026, 8, 7, 9, 2, 10, tzinfo=TW_TZ),
            ],
            "close": [100, 100, 600, 102],
            "volume": [25, 30, 2, 3],
            "tick_type": [1, 2, 1, 0],
            "simtrade": [0, 0, 0, 0],
        }


class FakeService:
    def __init__(self) -> None:
        self.api = FakeApi()
        self.state = SimpleNamespace(logged_in=True)
        self.subscription_calls: list[list[str]] = []
        self.contract = object()
        self.recovery_reasons: list[str] = []

    def ensure_stock_subscriptions(self, codes):
        codes = list(codes)
        self.subscription_calls.append(codes)
        return {
            "requested": codes,
            "newly_subscribed": codes if len(self.subscription_calls) == 1 else [],
            "already_subscribed": [] if len(self.subscription_calls) == 1 else codes,
            "failed": {},
        }

    def _resolve_stock_contract(self, code: str):
        return self.contract if code == "2344" else None

    def recover_transient_p2p_session(self, reason: str):
        self.recovery_reasons.append(reason)


class FakeHub:
    def __init__(self) -> None:
        self.live_1m = {
            "2344": [
                # 舊交易日資料必須被排除。
                {
                    "ts": ts(2026, 8, 6, 9, 0),
                    "open": 80,
                    "high": 81,
                    "low": 79,
                    "close": 80.5,
                    "volume": 1,
                    "tick_count": 1,
                },
                # 09:05 與歷史重複；live 必須覆蓋 history。
                {
                    "ts": ts(2026, 8, 7, 9, 5),
                    "open": 105,
                    "high": 111,
                    "low": 104,
                    "close": 110,
                    "volume": 99,
                    "tick_count": 9,
                },
                # 新的即時分鐘。
                {
                    "ts": ts(2026, 8, 7, 9, 6),
                    "open": 110,
                    "high": 112,
                    "low": 109,
                    "close": 111,
                    "volume": 12,
                    "tick_count": 4,
                },
            ]
        }
        self.live_5m = {
            "2344": [
                {
                    "ts": ts(2026, 8, 7, 9, 5),
                    "open": 105,
                    "high": 112,
                    "low": 104,
                    "close": 111,
                    "volume": 111,
                    "tick_count": 13,
                }
            ]
        }

    def get_live_bars_1m(self, code: str):
        return list(self.live_1m.get(code, []))

    def get_live_bars(self, code: str):
        return list(self.live_5m.get(code, []))


class StockBarBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_stock_bar_bootstrap_cache()
        self.service = FakeService()
        self.hub = FakeHub()
        self.now_ms = ts(2026, 8, 7, 9, 7)
        # 這裡的 tick 樣本是照「單筆 ≥ 20 張或金額 ≥ 100 萬」設計的；主力大單預設已改成只看
        # 張數（跟另一台工具對照後），這組測試只驗證回補的管線，門檻沿用舊值就好。
        import market_data_hub

        self.amount_patch = patch.object(market_data_hub, "MAIN_FORCE_MIN_AMOUNT", 1_000_000.0)
        self.amount_patch.start()

    def tearDown(self) -> None:
        self.amount_patch.stop()

    def test_history_concurrency_is_bounded_and_live_data_does_not_wait(self):
        release = threading.Event()
        both_started = threading.Event()
        active = []
        guard = threading.Lock()
        original = self.service.api.kbars
        self.service._resolve_stock_contract = lambda code: object()
        def slow_kbars(**kwargs):
            with guard:
                active.append(1)
                if len(active) == 2:
                    both_started.set()
            if not release.wait(timeout=3):
                raise TimeoutError("test did not release history")
            return original(**kwargs)
        def read(code):
            return get_resilient_stock_bars(code, "1m", service=self.service,
                                           hub=self.hub, now_ms=self.now_ms)
        with patch.object(self.service.api, "kbars", side_effect=slow_kbars):
            with ThreadPoolExecutor(max_workers=4) as pool:
                first = pool.submit(read, "2344")
                second = pool.submit(read, "2330")
                try:
                    self.assertTrue(both_started.wait(timeout=1))
                    # A different stock cannot start a third SDK call, and a duplicate
                    # stock must return the live bars without waiting for its lock.
                    third = pool.submit(read, "2408").result(timeout=0.5)
                    duplicate = pool.submit(read, "2344").result(timeout=0.5)
                    self.assertFalse(third["bootstrap"]["history_ok"])
                    self.assertEqual(duplicate["bar_count"], 2)
                    self.assertEqual(len(active), 2)
                finally:
                    release.set()
                self.assertTrue(first.result(timeout=2)["bootstrap"]["history_ok"])
                self.assertTrue(second.result(timeout=2)["bootstrap"]["history_ok"])

    def test_session_failure_cools_down_other_stock_history_requests(self):
        self.service._resolve_stock_contract = lambda code: object()
        self.service.api.kbars_error = RuntimeError("NotReady SessionNotEstablished")
        for code, now in [("2344", 100), ("2330", 110)]:
            get_resilient_stock_bars(code, "1m", service=self.service,
                                    hub=self.hub, now_ms=self.now_ms,
                                    monotonic_fn=lambda: now)
        self.assertEqual(self.service.api.kbars_calls, 1)
        self.assertEqual(len(self.service.recovery_reasons), 1)
        get_resilient_stock_bars("2330", "1m", service=self.service,
                                hub=self.hub, now_ms=self.now_ms,
                                monotonic_fn=lambda: 131)
        self.assertEqual(self.service.api.kbars_calls, 2)

    def test_failed_refresh_preserves_completed_history(self):
        first = get_resilient_stock_bars("2344", "1m", service=self.service,
                                        hub=self.hub, now_ms=self.now_ms,
                                        monotonic_fn=lambda: 100)
        self.service.api.kbars_error = RuntimeError("temporary transport failure")
        repair_recent_stock_bars_once(service=self.service, now_ms=self.now_ms,
                                      monotonic_fn=lambda: 281)
        after = get_resilient_stock_bars("2344", "1m", service=self.service,
                                        hub=self.hub, now_ms=self.now_ms,
                                        monotonic_fn=lambda: 282)
        self.assertFalse(after["bootstrap"]["history_ok"])
        self.assertEqual(after["bars"], first["bars"])

    def test_one_minute_bootstrap_subscribes_and_live_overrides_history(self):
        result = get_resilient_stock_bars(
            "2344",
            "1m",
            service=self.service,
            hub=self.hub,
            now_ms=self.now_ms,
        )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.service.subscription_calls, [["2344"]])
        self.assertEqual(self.service.api.kbars_calls, 1)
        self.assertEqual(self.service.api.ticks_calls, 1)
        self.assertEqual(result["bootstrap"]["history_1m"], 6)
        self.assertTrue(result["bootstrap"]["history_ok"])
        self.assertTrue(result["bootstrap"]["main_force_history_ok"])

        bars = result["bars"]
        self.assertEqual([bar["ts"] for bar in bars], [ts(2026, 8, 7, 9, minute) for minute in range(7)])
        bar_0905 = next(bar for bar in bars if bar["ts"] == ts(2026, 8, 7, 9, 5))
        self.assertEqual(bar_0905["close"], 110)
        self.assertEqual(bar_0905["tick_count"], 9)
        bar_0900 = next(bar for bar in bars if bar["ts"] == ts(2026, 8, 7, 9, 0))
        self.assertEqual(bar_0900["main_buy_volume"], 25)
        self.assertEqual(bar_0900["main_sell_volume"], 30)
        self.assertEqual(bar_0900["main_net_volume"], -5)
        self.assertEqual(bar_0900["main_buy_amount"], 2_500_000)
        self.assertEqual(bar_0900["main_sell_amount"], 3_000_000)
        self.assertEqual(bar_0900["main_net_amount"], -500_000)
        self.assertTrue(bar_0900["main_force_available"])
        bar_0901 = next(bar for bar in bars if bar["ts"] == ts(2026, 8, 7, 9, 1))
        self.assertEqual(bar_0901["main_buy_volume"], 2, "金額超過 100 萬的小張數交易也應列為大單")
        self.assertEqual(bar_0901["main_buy_amount"], 1_200_000)
        self.assertNotIn(ts(2026, 8, 6, 9, 0), [bar["ts"] for bar in bars])

    def test_five_minute_reuses_history_cache_and_keeps_live_current_bucket(self):
        first = get_resilient_stock_bars(
            "2344",
            "1m",
            service=self.service,
            hub=self.hub,
            now_ms=self.now_ms,
        )
        second = get_resilient_stock_bars(
            "2344",
            "5m",
            service=self.service,
            hub=self.hub,
            now_ms=self.now_ms,
        )

        self.assertGreater(first["bar_count"], 0)
        self.assertEqual(self.service.api.kbars_calls, 1, "1m/5m 同時讀取不可重複打 kbars()")
        self.assertEqual(self.service.api.ticks_calls, 1, "1m/5m 同時讀取不可重複打 ticks()")
        self.assertEqual(second["bootstrap"]["history_5m"], 1)
        self.assertEqual([bar["ts"] for bar in second["bars"]], [
            ts(2026, 8, 7, 9, 0),
            ts(2026, 8, 7, 9, 5),
        ])
        self.assertEqual(second["bars"][-1]["close"], 111)
        first_five = second["bars"][0]
        self.assertEqual(first_five["main_buy_volume"], 27)
        self.assertEqual(first_five["main_sell_volume"], 30)
        self.assertEqual(first_five["main_net_volume"], -3)
        self.assertEqual(first_five["main_buy_amount"], 3_700_000)
        self.assertEqual(first_five["main_sell_amount"], 3_000_000)
        self.assertEqual(first_five["main_net_amount"], 700_000)
        self.assertTrue(first_five["main_force_available"])

    def test_weekend_uses_previous_friday_and_restores_main_force_amounts(self):
        self.hub.live_1m = {}
        self.hub.live_5m = {}

        result = get_resilient_stock_bars(
            "2344",
            "5m",
            service=self.service,
            hub=self.hub,
            now_ms=ts(2026, 8, 9, 12, 0),
        )

        self.assertEqual(result["bootstrap"]["trade_date"], "2026-08-07")
        self.assertEqual(self.service.api.kbars_dates, [("2026-08-07", "2026-08-07")])
        self.assertEqual(self.service.api.ticks_dates, ["2026-08-07"])
        self.assertTrue(result["bootstrap"]["main_force_history_ok"])
        self.assertEqual(result["bars"][0]["main_buy_amount"], 3_700_000)
        self.assertEqual(result["bars"][0]["main_sell_amount"], 3_000_000)
        self.assertEqual(result["bars"][0]["main_net_amount"], 700_000)

    def test_failed_contract_returns_live_data_and_throttles_bootstrap_retry(self):
        self.service._resolve_stock_contract = lambda code: None
        self.hub.live_1m["9999"] = [{
            "ts": ts(2026, 8, 7, 9, 6),
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10.5,
            "volume": 3,
            "tick_count": 2,
        }]

        first = get_resilient_stock_bars(
            "9999",
            "1m",
            service=self.service,
            hub=self.hub,
            now_ms=self.now_ms,
            monotonic_fn=lambda: 100.0,
        )
        second = get_resilient_stock_bars(
            "9999",
            "1m",
            service=self.service,
            hub=self.hub,
            now_ms=self.now_ms,
            monotonic_fn=lambda: 110.0,
        )

        self.assertFalse(first["bootstrap"]["history_ok"])
        self.assertEqual(first["bar_count"], 1)
        self.assertEqual(second["bar_count"], 1)
        self.assertIn("找不到股票合約", first["bootstrap"]["error"])

    def test_session_failure_triggers_reconnect_then_background_patrol_backfills(self):
        self.service.api.kbars_error = RuntimeError(
            "NotReady SessionNotEstablished Unable to wait for session"
        )
        first = get_resilient_stock_bars(
            "2344",
            "1m",
            service=self.service,
            hub=self.hub,
            now_ms=self.now_ms,
            monotonic_fn=lambda: 100.0,
        )
        self.assertFalse(first["bootstrap"]["history_ok"])
        self.assertTrue(first["bootstrap"]["auto_repair"]["waiting"])
        self.assertEqual(len(self.service.recovery_reasons), 1)
        self.assertIn("自動復原", first["bootstrap"]["error"])

        self.service.api.kbars_error = None
        repaired = repair_recent_stock_bars_once(
            service=self.service,
            now_ms=self.now_ms,
            monotonic_fn=lambda: 131.0,
        )
        self.assertEqual(repaired["repairedCodes"], ["2344"])
        after = get_resilient_stock_bars(
            "2344",
            "1m",
            service=self.service,
            hub=self.hub,
            now_ms=self.now_ms,
            monotonic_fn=lambda: 132.0,
        )
        self.assertTrue(after["bootstrap"]["history_ok"])
        self.assertEqual(after["bar_count"], 7)

    def test_no_live_ticks_uses_fast_kbars_with_current_bar(self):
        """共享連線收不到 Tick（hub 沒有即時 K 棒）：盤中改抓今天 kbars，進行中的 5 分K 也要出來，20 秒內不重打。"""
        empty_hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])
        clock = [100.0]
        result = get_resilient_stock_bars("2344", "5m", service=self.service, hub=empty_hub,
                                          now_ms=self.now_ms, monotonic_fn=lambda: clock[0])
        self.assertTrue(result["bootstrap"]["fast_kbars"])
        self.assertEqual(result["bootstrap"]["history_5m"], 1)   # 歷史那份只到收完的 09:00
        self.assertEqual([bar["ts"] for bar in result["bars"]], [ts(2026, 8, 7, 9, 0), ts(2026, 8, 7, 9, 5)])
        self.assertEqual(result["bars"][-1]["close"], 105.5)
        self.assertTrue(result["bars"][0]["main_force_available"])   # 歷史的主力欄位保留
        calls = self.service.api.kbars_calls
        self.assertEqual(calls, 2)   # 歷史一次＋快速一次

        clock[0] = 110.0
        again = get_resilient_stock_bars("2344", "1m", service=self.service, hub=empty_hub,
                                         now_ms=self.now_ms, monotonic_fn=lambda: clock[0])
        self.assertTrue(again["bootstrap"]["fast_kbars"])
        self.assertEqual(self.service.api.kbars_calls, calls)   # 20 秒內用快取
        self.assertEqual(again["bars"][-1]["ts"], ts(2026, 8, 7, 9, 5))

        clock[0] = 121.0
        get_resilient_stock_bars("2344", "5m", service=self.service, hub=empty_hub,
                                 now_ms=self.now_ms, monotonic_fn=lambda: clock[0])
        self.assertEqual(self.service.api.kbars_calls, calls + 1)   # 過了 20 秒重抓

    def test_fast_kbars_skipped_with_live_ticks_or_after_close(self):
        get_resilient_stock_bars("2344", "5m", service=self.service, hub=self.hub, now_ms=self.now_ms)
        self.assertEqual(self.service.api.kbars_calls, 1)   # 有即時 K 棒：不多抓
        empty_hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])
        after_close = get_resilient_stock_bars("2344", "5m", service=self.service, hub=empty_hub,
                                               now_ms=ts(2026, 8, 7, 14, 0))
        self.assertFalse(after_close["bootstrap"]["fast_kbars"])
        self.assertEqual(self.service.api.kbars_calls, 1)


TW = timezone(timedelta(hours=8))


def tw_dt(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 9, 21, hour, minute, second, tzinfo=TW)


class HistoricalTickMetricsTotalAmountTests(unittest.TestCase):
    """大戶力%的分母(累計成交額)之前只在即時tick路徑(market_data_hub.py)
    才會算，歷史回補路徑(這個函式)完全沒有算，導致熱門股只要是透過「打開
    K線圖回補歷史資料」拿到主力資料，total_amount永遠是0，卡在門檻進不去
    強多/強空分類。"""

    def test_total_amount_accumulates_every_tick_not_just_main_force_ones(self) -> None:
        # tick1量小(5張)、金額落回退(500,000)，不到主力大單門檻，但還是要
        # 算進累計成交額；tick2量夠(30張)才算主力大單。
        ticks = {
            "ts": [tw_dt(9, 0, 10), tw_dt(9, 0, 40)],
            "close": [100.0, 100.0],
            "volume": [5, 30],
            "tick_type": [0, 1],
            "amount": [0, 3_000_000],
        }
        metrics = _historical_tick_metrics(ticks, trade_date="2026-09-21")
        minute_ts = int(tw_dt(9, 0, 0).timestamp() * 1000)
        row = metrics[minute_ts]
        # 500,000(tick1的close*volume*1000回退值) + 3,000,000(tick2) = 3,500,000。
        self.assertEqual(row["total_amount"], 3_500_000)
        # 主力大單統計不能被我改動的地方影響：只有tick2(30張)算主力大單。
        self.assertEqual(row["main_buy_volume"], 30)
        self.assertEqual(row["main_buy_amount"], 3_000_000)

    def test_total_amount_is_cumulative_across_minute_buckets_not_per_minute(self) -> None:
        ticks = {
            "ts": [tw_dt(9, 0, 10), tw_dt(9, 1, 5)],
            "close": [100.0, 101.0],
            "volume": [30, 10],
            "tick_type": [1, 2],
            "amount": [3_000_000, 1_010_000],
        }
        metrics = _historical_tick_metrics(ticks, trade_date="2026-09-21")
        minute_0 = int(tw_dt(9, 0, 0).timestamp() * 1000)
        minute_1 = int(tw_dt(9, 1, 0).timestamp() * 1000)
        self.assertEqual(metrics[minute_0]["total_amount"], 3_000_000)
        # 09:01這根要是「累計到09:01為止」= 3,000,000 + 1,010,000，
        # 不是只有這一分鐘自己的1,010,000。
        self.assertEqual(metrics[minute_1]["total_amount"], 4_010_000)

    def test_total_amount_survives_out_of_order_ticks(self) -> None:
        # Shioaji歷史ticks() API不保證回傳順序；就算輸入順序是反的，
        # 累計結果也要跟照時間正序輸入時一樣，不能依賴輸入本身有序。
        ticks = {
            "ts": [tw_dt(9, 1, 5), tw_dt(9, 0, 10)],
            "close": [101.0, 100.0],
            "volume": [10, 30],
            "tick_type": [2, 1],
            "amount": [1_010_000, 3_000_000],
        }
        metrics = _historical_tick_metrics(ticks, trade_date="2026-09-21")
        minute_0 = int(tw_dt(9, 0, 0).timestamp() * 1000)
        minute_1 = int(tw_dt(9, 1, 0).timestamp() * 1000)
        self.assertEqual(metrics[minute_0]["total_amount"], 3_000_000)
        self.assertEqual(metrics[minute_1]["total_amount"], 4_010_000)


class SafeBarTotalAmountTests(unittest.TestCase):
    """_safe_bar是_merge_bars(合併live/history bar後存檔前)的過濾器；
    之前它的欄位allowlist漏了total_amount，即使live bar本身有正確的
    累計成交額，經過這裡也會被拿掉，導致存進main_force_bars的還是0。"""

    def test_total_amount_is_kept_when_present(self) -> None:
        raw = {
            "ts": 1_700_000_000_000, "open": 100.0, "high": 101.0, "low": 99.0,
            "close": 100.5, "volume": 10, "tick_count": 1,
            "main_force_available": True, "total_amount": 123_456_789.0,
        }
        bar = _safe_bar(raw)
        self.assertIsNotNone(bar)
        self.assertEqual(bar["total_amount"], 123_456_789)

    def test_total_amount_absent_when_not_in_raw(self) -> None:
        raw = {
            "ts": 1_700_000_000_000, "open": 100.0, "high": 101.0, "low": 99.0,
            "close": 100.5, "volume": 10, "tick_count": 1,
        }
        bar = _safe_bar(raw)
        self.assertIsNotNone(bar)
        self.assertNotIn("total_amount", bar)

    def test_negative_total_amount_clamped_to_zero(self) -> None:
        raw = {
            "ts": 1_700_000_000_000, "open": 100.0, "high": 101.0, "low": 99.0,
            "close": 100.5, "volume": 10, "tick_count": 1,
            "total_amount": -5.0,
        }
        bar = _safe_bar(raw)
        self.assertEqual(bar["total_amount"], 0)


class CloseMatchApi(FakeApi):
    """尾盤：13:20、13:25 兩根 1 分K（13:25 那根是假設的分盤撮合），13:30 收盤撮合 400 張。"""

    def kbars(self, *, contract, start: str, end: str):
        closes = [datetime(2026, 8, 7, 13, minute, tzinfo=TW_TZ) for minute in (21, 26, 31)]
        return {"ts": closes, "Open": [50, 50, 50], "High": [51, 51, 51], "Low": [49, 49, 49],
                "Close": [50, 50, 50], "Volume": [5, 6, 400]}

    def ticks(self, *, contract, date: str, **_kwargs):
        return {
            "ts": [datetime(2026, 8, 7, 13, 20, 10, tzinfo=TW_TZ), datetime(2026, 8, 7, 13, 25, 0, tzinfo=TW_TZ),
                   datetime(2026, 8, 7, 13, 30, 0, tzinfo=TW_TZ)],
            "close": [50, 50, 50], "volume": [5, 6, 400], "tick_type": [1, 2, 1], "simtrade": [0, 0, 0],
        }


class MainForceSaveIoTests(unittest.TestCase):
    """2026-12-21 使用者（後端存內外盤）：寫進 main_force_bars 的那份內外盤——歷史有的那根用歷史的（不讓剛訂閱、
    只收到後半根的即時那根蓋掉）、即時第一根只收到一部分的標成不完整、5 分K 13:25 那根含 13:30 收盤撮合；
    回給圖表的 K 棒不變。"""

    def setUp(self) -> None:
        clear_stock_bar_bootstrap_cache()
        self.service = FakeService()
        self.service._resolve_stock_contract = lambda code: object()
        self.hub = FakeHub()
        self.saved: dict[str, list[dict]] = {}

    def _record(self, code, interval, bars):
        self.saved[interval] = list(bars)
        return len(self.saved[interval])

    @staticmethod
    def _live(minute: int, buy: int, sell: int) -> dict:
        return {"ts": ts(2026, 8, 7, 9, minute), "open": 100, "high": 100, "low": 100, "close": 100, "volume": buy + sell,
                "tick_count": 1, "buy_volume": buy, "sell_volume": sell, "neutral_volume": 0, "main_force_available": True}

    def test_history_io_wins_in_saved_copy_and_live_partial_bar_is_marked(self):
        self.hub.live_1m = {"9101": [self._live(0, 3, 0), self._live(6, 7, 5)]}   # 09:00 那根：剛訂閱只收到 3 張
        self.hub.io_partial_bar_ts = lambda code, interval: ts(2026, 8, 7, 9, 6) if interval == "1m" else None
        with patch("main_force_store.save_main_force_bars", side_effect=self._record):
            result = get_resilient_stock_bars("9101", "1m", service=self.service, hub=self.hub,
                                              now_ms=ts(2026, 8, 7, 9, 7))
        client = {bar["ts"]: bar for bar in result["bars"]}
        saved = {bar["ts"]: bar for bar in self.saved["1m"]}
        first, last = ts(2026, 8, 7, 9, 0), ts(2026, 8, 7, 9, 6)
        self.assertEqual((client[first]["buy_volume"], client[first]["sell_volume"]), (3, 0))   # 給圖表的照舊是即時蓋歷史
        self.assertEqual((saved[first]["buy_volume"], saved[first]["sell_volume"], saved[first]["neutral_volume"]), (25, 30, 0))
        self.assertNotIn("io_partial", saved[first])
        self.assertTrue(saved[last]["io_partial"])                         # 歷史還沒有、即時又只收到一部分的那根
        self.assertNotIn("io_partial", client[last])
        self.assertEqual(saved[first]["main_buy_volume"], client[first]["main_buy_volume"])   # 主力欄位跟以前一樣

    def test_partial_mark_is_ignored_when_history_has_that_bar(self):
        self.hub.live_1m = {"9101": [self._live(0, 3, 0)]}
        self.hub.io_partial_bar_ts = lambda code, interval: ts(2026, 8, 7, 9, 0)
        with patch("main_force_store.save_main_force_bars", side_effect=self._record):
            get_resilient_stock_bars("9101", "1m", service=self.service, hub=self.hub, now_ms=ts(2026, 8, 7, 9, 7))
        saved = {bar["ts"]: bar for bar in self.saved["1m"]}
        self.assertNotIn("io_partial", saved[ts(2026, 8, 7, 9, 0)])
        self.assertEqual(saved[ts(2026, 8, 7, 9, 0)]["buy_volume"], 25)

    def test_backfill_adds_close_match_io_to_last_five_minute_bar_only_when_saving(self):
        from stock_bar_bootstrap import _history_cache, backfill_main_force_date

        self.service.api = CloseMatchApi()
        with patch("main_force_store.save_main_force_bars", side_effect=self._record):
            result = backfill_main_force_date("9101", "2026-08-07", service=self.service, now_ms=ts(2026, 8, 7, 13, 40))
        self.assertTrue(result["main_force_ok"])
        saved = {bar["ts"]: bar for bar in self.saved["5m"]}
        last = saved[ts(2026, 8, 7, 13, 25)]
        self.assertEqual((last["buy_volume"], last["sell_volume"], last["neutral_volume"]), (400, 6, 0))
        self.assertEqual((saved[ts(2026, 8, 7, 13, 20)]["buy_volume"], saved[ts(2026, 8, 7, 13, 20)]["sell_volume"]), (5, 0))
        # 快取（也是給圖表的歷史）那根不動；1 分K 不存 13:30，也不加
        cached = {bar["ts"]: bar for bar in _history_cache.get("9101").bars_5m}
        self.assertEqual((cached[ts(2026, 8, 7, 13, 25)]["buy_volume"], cached[ts(2026, 8, 7, 13, 25)]["sell_volume"]), (0, 6))
        self.assertEqual([(bar["buy_volume"], bar["sell_volume"]) for bar in self.saved["1m"]], [(5, 0), (0, 6)])


class CloseMatchBarTests(unittest.TestCase):
    """2026-12-29：單日回補要連 5 分K 13:25 那根（收盤撮合）一起重寫，不然即時那份多算兩三倍的日子，收盤那筆大量補完還是錯的。"""

    CLOSE = {"buy_volume": 1500, "sell_volume": 0, "neutral_volume": 1, "main_buy_volume": 1500, "main_sell_volume": 0,
             "main_net_volume": 1500, "main_buy_amount": 900, "main_sell_amount": 0, "main_net_amount": 900, "main_tick_count": 1,
             "total_amount": 5000, "big_buy_amount": 900, "big_sell_amount": 0, "main_force_available": True}

    def _entry(self, bars_1m=(), close=None):
        from stock_bar_bootstrap import _HistoryEntry
        return _HistoryEntry("2026-08-07", list(bars_1m), [], 0.0, True, main_force_ok=True, close_match=close)

    def test_bar_is_created_when_history_has_none(self):
        from stock_bar_bootstrap import _with_close_match_bar
        before = {"ts": ts(2026, 8, 7, 13, 20), "main_buy_volume": 3}
        out = _with_close_match_bar([before], self._entry(close=self.CLOSE))
        self.assertEqual(out, [before, {**self.CLOSE, "ts": ts(2026, 8, 7, 13, 25)}])

    def test_existing_bar_gets_the_close_added_but_not_io_twice(self):
        from stock_bar_bootstrap import _with_close_match_bar
        bar = {"ts": ts(2026, 8, 7, 13, 25), "main_force_available": True, "main_buy_volume": 30, "main_sell_volume": 20, "main_net_volume": 10, "big_buy_amount": 5,
               "total_amount": 4100, "buy_volume": 1540, "sell_volume": 20}      # 內外盤 _main_force_save_bars 已經加過收盤撮合
        out = _with_close_match_bar([bar], self._entry(close=self.CLOSE))[0]
        self.assertEqual((out["main_buy_volume"], out["main_sell_volume"], out["main_net_volume"]), (1530, 20, 1510))
        self.assertEqual((out["big_buy_amount"], out["total_amount"], out["buy_volume"], out["sell_volume"]), (905, 5000, 1540, 20))
        self.assertEqual(bar["main_buy_volume"], 30, "不能改到快取裡那根")

    def test_left_alone_without_close_trade_or_when_already_merged(self):
        from stock_bar_bootstrap import _with_close_match_bar
        bars = [{"ts": ts(2026, 8, 7, 13, 25), "main_buy_volume": 30}]
        self.assertIs(_with_close_match_bar(bars, self._entry()), bars)
        self.assertIs(_with_close_match_bar(bars, self._entry([{"ts": ts(2026, 8, 7, 13, 30)}], self.CLOSE)), bars)

    def test_repair_end_to_end_when_history_pads_the_untraded_minutes(self):
        """正式環境的樣子：永豐歷史 1 分K 把沒成交的 13:25～13:29 也補成量 0 的 K 棒，所以 5 分K 13:25 那根在、只是沒有逐筆。"""
        import tempfile
        from pathlib import Path
        import database
        from main_force_store import load_main_force_bars, save_main_force_bars
        from stock_bar_bootstrap import backfill_main_force_date

        class PaddedApi(CloseMatchApi):
            def kbars(self, *, contract, start, end):
                ends = [datetime(2026, 8, 7, 13, minute, tzinfo=TW_TZ) for minute in range(21, 31)]
                return {"ts": ends, "Open": [50] * 10, "High": [50] * 10, "Low": [50] * 10, "Close": [50] * 10, "Volume": [5] + [0] * 9}

            def ticks(self, *, contract, date, **_kwargs):
                return {"ts": [datetime(2026, 8, 7, 13, 20, 10, tzinfo=TW_TZ), datetime(2026, 8, 7, 13, 30, 0, tzinfo=TW_TZ)],
                        "close": [50, 50], "volume": [5, 400], "tick_type": [1, 1], "simtrade": [0, 0]}

        clear_stock_bar_bootstrap_cache()
        service = FakeService()
        service._resolve_stock_contract = lambda code: object()
        service.api = PaddedApi()
        with tempfile.TemporaryDirectory() as folder, patch.object(database, "DATABASE_PATH", Path(folder) / "t.db"):
            save_main_force_bars("9101", "5m", [{**self.CLOSE, "main_buy_volume": 1200, "buy_volume": 1200, "ts": ts(2026, 8, 7, 13, 25)}])
            result = backfill_main_force_date("9101", "2026-08-07", service=service, now_ms=ts(2026, 8, 7, 14, 40))
            rows = {row["ts"]: row for row in load_main_force_bars("9101", "5m", trade_date="2026-08-07")}
        last = rows[ts(2026, 8, 7, 13, 25)]
        self.assertEqual((last["main_buy_volume"], last["buy_volume"], last["total_amount"]), (400, 400, 405 * 50 * 1000))
        self.assertEqual((result["saved_5m"], result["closing_bar"]), (2, True))

    def test_repair_replaces_a_tripled_closing_bar_in_the_database(self):
        import tempfile
        from pathlib import Path
        import database
        from main_force_store import load_main_force_bars, save_main_force_bars
        from stock_bar_bootstrap import _with_close_match_bar
        with tempfile.TemporaryDirectory() as folder, patch.object(database, "DATABASE_PATH", Path(folder) / "t.db"):
            tripled = {k: (v * 3 if isinstance(v, int) and k != "main_force_available" and k != "total_amount" else v) for k, v in self.CLOSE.items()}
            save_main_force_bars("9101", "5m", [{**tripled, "ts": ts(2026, 8, 7, 13, 25)}])
            save_main_force_bars("9101", "5m", _with_close_match_bar([], self._entry(close=self.CLOSE)))
            row = load_main_force_bars("9101", "5m", trade_date="2026-08-07")[-1]
        self.assertEqual((row["main_buy_volume"], row["big_buy_amount"], row["buy_volume"]), (1500, 900, 1500))


class StoredTodayBarsIoTests(unittest.TestCase):
    """2026-12-21 使用者（後端存內外盤）：main_force_bars 讀回來會多帶 buy_volume／sell_volume／neutral_volume，
    資料庫備援的今天 5 分K 只併主力欄位，給圖表的 K 棒內容維持原樣。"""

    def test_stored_bars_merge_main_force_fields_but_not_io(self) -> None:
        from stock_bar_bootstrap import _stored_today_bars_5m

        bar_ts = ts(2026, 8, 7, 9, 0)
        stored = [{"ts": bar_ts, "open": 50.0, "high": 51.0, "low": 49.5, "close": 50.5, "volume": 900}]
        force = [{
            "trade_date": "2026-08-07", "ts": bar_ts, "main_buy_volume": 40, "main_sell_volume": 10,
            "main_net_volume": 30, "main_force_available": True,
            "buy_volume": 600, "sell_volume": 280, "neutral_volume": 20,
        }]
        with patch("stock_bars_5m_store.load_stock_bars_5m_on", return_value=stored), \
                patch("main_force_store.load_main_force_bars", return_value=force):
            rows = _stored_today_bars_5m("9101", "2026-08-07")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["main_net_volume"], 30)
        self.assertTrue(rows[0]["main_force_available"])
        for key in ("buy_volume", "sell_volume", "neutral_volume", "trade_date"):
            self.assertNotIn(key, rows[0])


if __name__ == "__main__":
    unittest.main()
