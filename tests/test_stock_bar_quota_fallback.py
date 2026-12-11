"""2026-12-11 例行檢查：永豐歷史額度低於保留門檻（剩 33 MB／門檻 100 MB）時的今日 K 棒。

#17 /api/hub/bars/{code} 整晚 0 根：_bootstrap_history 回空的「延後」，Hub 重啟後也是空的，又沒有退回資料庫。
#20 個股 K 線巡檢每 15 秒「嘗試」一次但其實都被延後，狀態只看到 attempt 一直加、成功失敗都是 0。"""
from __future__ import annotations

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import main_force_store
import stock_bar_bootstrap as module
import stock_bar_repair_collector as collector
import stock_bars_5m_store
from history_quota import QUOTA_RESERVED, HistoryQuotaGate
from otc_index import TW_TZ

TRADE_DATE = "2026-12-11"


def ts(hour: int, minute: int) -> int:
    return int(datetime(2026, 12, 11, hour, minute, tzinfo=TW_TZ).timestamp() * 1000)


EVENING_MS = ts(20, 30)


class LowQuotaApi:
    def __init__(self, remaining: int = 33_000_000) -> None:
        self.remaining = remaining
        self.kbars_calls = 0

    def usage(self):
        return {"connections": 1, "bytes": 1, "limit_bytes": 500_000_000, "remaining_bytes": self.remaining}

    def kbars(self, **kwargs):
        self.kbars_calls += 1
        raise AssertionError("額度低於保留門檻，不該打永豐 kbars")

    def ticks(self, **kwargs):
        raise AssertionError("額度低於保留門檻，不該打永豐 ticks")


def service_with(api):
    return SimpleNamespace(
        api=api, state=SimpleNamespace(logged_in=True),
        ensure_stock_subscriptions=lambda codes: {"requested": list(codes), "failed": {}},
        _resolve_stock_contract=lambda code: object(),
    )


def stored_5m() -> list[dict]:
    return [
        {"ts": ts(13, 20), "open": 2020.0, "high": 2020.0, "low": 2010.0, "close": 2020.0, "volume": 946},
        {"ts": ts(13, 25), "open": 2010.0, "high": 2010.0, "low": 2010.0, "close": 2010.0, "volume": 748},
    ]


class StoredFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        module.clear_stock_bar_bootstrap_cache()
        self.saved: list[tuple[str, str, list]] = []
        self.patches = [
            patch.object(module, "history_quota", HistoryQuotaGate()),
            patch.object(stock_bars_5m_store, "load_stock_bars_5m_on", lambda code, trade_date: stored_5m() if code == "2330" else []),
            patch.object(main_force_store, "load_main_force_bars", lambda code, interval, trade_date=None, **k: [
                {"trade_date": TRADE_DATE, "ts": ts(13, 25), "main_buy_volume": 5, "main_sell_volume": 2, "main_net_volume": 3,
                 "main_buy_amount": 10_000_000, "main_sell_amount": 4_000_000, "main_net_amount": 6_000_000,
                 "main_tick_count": 2, "total_amount": 1, "main_force_available": True},
            ]),
            patch.object(main_force_store, "save_main_force_bars", lambda code, interval, bars: self.saved.append((code, interval, list(bars))) or 0),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        module.clear_stock_bar_bootstrap_cache()

    def test_quota_reserved_returns_todays_stored_bars_instead_of_zero(self) -> None:
        api = LowQuotaApi()
        hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])
        result = module.get_resilient_stock_bars("2330", "5m", service=service_with(api), hub=hub, now_ms=EVENING_MS)

        self.assertEqual(api.kbars_calls, 0)
        self.assertIn(QUOTA_RESERVED, result["bootstrap"]["error"])
        self.assertEqual(result["bar_count"], 2)
        self.assertEqual(result["bootstrap"]["stored_5m"], 2)
        self.assertTrue(result["bootstrap"]["source"].endswith("+db_bars_5m"))
        self.assertEqual(result["bars"][-1]["close"], 2010.0)
        self.assertEqual(result["bars"][-1]["main_net_amount"], 6_000_000)   # 主力欄位也從資料庫併回來
        self.assertEqual(self.saved, [])                                      # 讀回來的不再當成新抓到的寫回去

    def test_live_bars_still_override_stored_ones_and_only_live_bars_are_saved(self) -> None:
        live = [{"ts": ts(13, 25), "open": 2010.0, "high": 2015.0, "low": 2010.0, "close": 2015.0, "volume": 800, "tick_count": 3}]
        hub = SimpleNamespace(get_live_bars=lambda code: live, get_live_bars_1m=lambda code: [])
        result = module.get_resilient_stock_bars("2330", "5m", service=service_with(LowQuotaApi()), hub=hub, now_ms=EVENING_MS)

        closes = {bar["ts"]: bar["close"] for bar in result["bars"]}
        self.assertEqual(closes, {ts(13, 20): 2020.0, ts(13, 25): 2015.0})
        self.assertEqual([len(bars) for _, _, bars in self.saved], [1])

    def test_one_minute_has_no_stored_ohlc_and_stays_empty(self) -> None:
        hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])
        result = module.get_resilient_stock_bars("2330", "1m", service=service_with(LowQuotaApi()), hub=hub, now_ms=EVENING_MS)
        self.assertEqual(result["bar_count"], 0)
        self.assertEqual(result["bootstrap"]["stored_5m"], 0)


class RepairPatrolQuotaTests(unittest.TestCase):
    def setUp(self) -> None:
        module.clear_stock_bar_bootstrap_cache()
        self.gate = patch.object(module, "history_quota", HistoryQuotaGate())
        self.gate.start()

    def tearDown(self) -> None:
        self.gate.stop()
        module.clear_stock_bar_bootstrap_cache()

    def test_patrol_skips_the_whole_round_while_quota_is_reserved(self) -> None:
        api = LowQuotaApi()
        module._register_repair_target("2330", 100.0)
        module._register_repair_target("2317", 100.0)
        result = module.repair_recent_stock_bars_once(service=service_with(api), now_ms=EVENING_MS, monotonic_fn=lambda: 101.0)

        self.assertEqual(api.kbars_calls, 0)
        self.assertEqual(result["checkedCount"], 0)
        self.assertIn(QUOTA_RESERVED, result["skippedQuota"])
        status = module.stock_bar_repair_status()
        self.assertEqual(status["attempt_count"], 0)
        self.assertEqual(status["skipped_quota_count"], 1)
        self.assertIn(QUOTA_RESERVED, status["last_skip_reason"])

    def test_nothing_to_patrol_does_not_even_ask_for_quota(self) -> None:
        class NoUsageApi:
            def usage(self):
                raise AssertionError("沒有要補的就不用查額度")

        result = module.repair_recent_stock_bars_once(service=service_with(NoUsageApi()), now_ms=EVENING_MS, monotonic_fn=lambda: 1.0)
        self.assertEqual(result["checkedCount"], 0)
        self.assertNotIn("skippedQuota", result)

    def test_busy_history_slots_count_as_deferred_not_failed(self) -> None:
        api = LowQuotaApi(remaining=400_000_000)
        module._register_repair_target("2330", 100.0)
        self.assertTrue(module._history_slots.acquire(blocking=False))
        self.assertTrue(module._history_slots.acquire(blocking=False))
        try:
            result = module.repair_recent_stock_bars_once(service=service_with(api), now_ms=EVENING_MS, monotonic_fn=lambda: 101.0)
        finally:
            module._history_slots.release()
            module._history_slots.release()
        self.assertEqual(result["deferredCodes"], ["2330"])
        self.assertEqual(result["errors"], {})
        status = module.stock_bar_repair_status()
        self.assertEqual((status["attempt_count"], status["success_count"], status["deferred_count"]), (1, 0, 1))


class RepairCollectorStatusTests(unittest.TestCase):
    def test_enabled_flag_reports_whether_the_thread_was_started(self) -> None:
        with patch.object(collector, "_started", False):
            self.assertFalse(collector.repair_collector_running())
        with patch.object(collector, "_started", True):
            self.assertTrue(collector.repair_collector_running())


if __name__ == "__main__":
    unittest.main()
