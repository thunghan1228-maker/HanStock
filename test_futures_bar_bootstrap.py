from __future__ import annotations

import os
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from futures_bar_bootstrap import (
    _lookup_api_contract,
    _session_window,
    clear_futures_bar_bootstrap_cache,
    get_resilient_futures_bars,
)
from market_data_hub import MarketDataHub
from otc_index import TW_TZ


def ts(hour: int, minute: int, second: int = 0) -> int:
    return int(datetime(2026, 8, 10, hour, minute, second, tzinfo=TW_TZ).timestamp() * 1000)


def wall_ns(hour: int, minute: int) -> int:
    return int(datetime(2026, 8, 10, hour, minute, tzinfo=timezone.utc).timestamp() * 1_000_000_000)


def wall_ns_for_day(day: str, hour: int, minute: int) -> int:
    value = datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+00:00")
    return int(value.timestamp() * 1_000_000_000)


class FakeContracts:
    def get(self, code: str):
        if code == "TXFR1":
            return SimpleNamespace(code="TXFR1", target_code="TXFQ6")
        if code == "TXFH6":
            return SimpleNamespace(code="TXFH6")
        if code == "MXFR1":
            return SimpleNamespace(code="MXFR1", target_code="MXFQ6")
        return None


class FakeApi:
    contracts = FakeContracts()

    def kbars(self, *, contract, start: str, end: str):
        closes = [
            (8, 46), (8, 47), (8, 48), (8, 49), (8, 50),
            (8, 51), (8, 52), (8, 53), (8, 54), (8, 55),
            (8, 56), (8, 57), (8, 58), (8, 59), (9, 0), (9, 1),
        ]
        size = len(closes)
        return {
            "ts": [wall_ns(hour, minute) for hour, minute in closes],
            "Open": [44790 + index for index in range(size)],
            "High": [44800 + index for index in range(size)],
            "Low": [44780 + index for index in range(size)],
            "Close": [44795 + index for index in range(size)],
            "Volume": [1] * size,
        }


class TrackingApi(FakeApi):
    def __init__(self):
        self.kbar_calls = 0

    def kbars(self, *, contract, start: str, end: str):
        self.kbar_calls += 1
        return super().kbars(contract=contract, start=start, end=end)


class LocalFuturesGroup:
    def __init__(self, contracts: dict[str, object]):
        self.contracts = contracts

    def __getitem__(self, code: str):
        return self.contracts[code]


class LocalFuturesCatalog:
    def __init__(self, groups: dict[str, LocalFuturesGroup]):
        self.groups = groups

    def __getitem__(self, prefix: str):
        return self.groups[prefix]


class RaisingContracts:
    @staticmethod
    def get(code: str):
        raise RuntimeError("SessionNotEstablished")


class LocalCatalogApi(TrackingApi):
    contracts = RaisingContracts()

    def __init__(self, code: str):
        super().__init__()
        prefix = code[:3]
        contract = SimpleNamespace(code=code)
        self.local_contract = contract
        self.Contracts = SimpleNamespace(
            Futures=LocalFuturesCatalog({prefix: LocalFuturesGroup({code: contract})})
        )


class RangeLimitedApi(FakeApi):
    def __init__(self):
        self.ranges: list[tuple[str, str]] = []

    def kbars(self, *, contract, start: str, end: str):
        start_day = datetime.fromisoformat(start)
        end_day = datetime.fromisoformat(end)
        if (end_day - start_day).days > 29:
            raise AssertionError("Kbars range exceeded 30 calendar days")
        self.ranges.append((start, end))
        days = []
        cursor = start_day
        while cursor <= end_day:
            if cursor.weekday() < 5:
                days.append(cursor.date().isoformat())
            cursor += timedelta(days=1)
        return {
            "ts": [wall_ns_for_day(day, 8, 46) for day in days],
            "Open": [100.0] * len(days),
            "High": [102.0] * len(days),
            "Low": [99.0] * len(days),
            "Close": [101.0] * len(days),
            "Volume": [10] * len(days),
        }


class FailingHistoryApi(FakeApi):
    def kbars(self, *, contract, start: str, end: str):
        raise RuntimeError("SessionNotReady")


class ScriptedApi(TrackingApi):
    """kbars 回 self.closes 裡的 (日期, 時, 分)（收盤時間），可以在測試中途加新的一根。"""

    def __init__(self, closes):
        super().__init__()
        self.closes = list(closes)

    def kbars(self, *, contract, start: str, end: str):
        self.kbar_calls += 1
        size = len(self.closes)
        return {
            "ts": [wall_ns_for_day(day, hour, minute) for day, hour, minute in self.closes],
            "Open": [2280.0 + index for index in range(size)],
            "High": [2285.0 + index for index in range(size)],
            "Low": [2275.0 + index for index in range(size)],
            "Close": [2281.0 + index for index in range(size)],
            "Volume": [3] * size,
        }


class FakeService:
    api = FakeApi()
    state = SimpleNamespace(logged_in=True)
    _target_code = "TXFR1"
    _resolved_futures_code = "TXFQ6"

    def __init__(self):
        self.extra_subscriptions = []

    def ensure_extra_futures_subscription(self, contract):
        self.extra_subscriptions.append(getattr(contract, "target_code", contract.code))
        return True

    @staticmethod
    def get_latest_tick():
        return {"code": "TXFQ6"}


class EmptyHub:
    @staticmethod
    def get_live_futures_bars(code: str):
        return []

    @staticmethod
    def get_live_futures_bars_1m(code: str):
        return []


class FuturesBarTests(unittest.TestCase):
    def setUp(self) -> None:
        # 2026-12-11：永豐期貨總開關（SHIOAJI_FUTURES_ENABLED）預設關、改走期交所 MIS；這裡測的是永豐 Kbars 那條路，要明確打開
        feature = patch.dict(os.environ, {"SHIOAJI_STOCK_FUTURES_ENABLED": "true", "SHIOAJI_FUTURES_ENABLED": "true"})
        feature.start()
        self.addCleanup(feature.stop)
        clear_futures_bar_bootstrap_cache()

    def test_futures_ticks_form_independent_five_minute_bars(self):
        hub = MarketDataHub()
        hub.on_futures_tick({"code": "TXFH6", "close": 44800.0, "volume": 2, "tick_time": "2026-08-10T08:45:01+08:00"})
        hub.on_futures_tick({"code": "TXFH6", "close": 44810.0, "volume": 3, "tick_time": "2026-08-10T08:49:59+08:00"})
        hub.on_futures_tick({"code": "TXFH6", "close": 44820.0, "volume": 1, "tick_time": "2026-08-10T08:50:01+08:00"})

        bars = hub.get_live_futures_bars("TXFH6")
        self.assertEqual(len(bars), 2)
        self.assertEqual((bars[0]["open"], bars[0]["close"], bars[0]["volume"]), (44800.0, 44810.0, 5))
        self.assertEqual(bars[1]["open"], 44820.0)

    def test_contract_lookup_uses_local_catalog_before_remote_session(self):
        api = LocalCatalogApi("OVFH6")

        contract = _lookup_api_contract(api, "OVFH6")

        self.assertIs(contract, api.local_contract)

    def test_day_session_bootstrap_starts_at_0845(self):
        result = get_resilient_futures_bars(
            "TXFH6",
            "5m",
            service=FakeService(),
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
        )

        self.assertEqual(result["session"], "day")
        self.assertTrue(result["bootstrap"]["history_ok"])
        self.assertEqual(
            [datetime.fromtimestamp(bar["ts"] / 1000, TW_TZ).strftime("%H:%M") for bar in result["bars"]],
            ["08:45", "08:50", "08:55"],
        )

    def test_stale_txf_month_uses_active_r1_contract(self):
        result = get_resilient_futures_bars(
            "TXFH6",
            "5m",
            service=FakeService(),
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
        )

        self.assertEqual(result["requested_code"], "TXFH6")
        self.assertEqual(result["code"], "TXFQ6")
        self.assertGreater(result["bar_count"], 0)

    def test_mini_taiwan_futures_uses_night_capable_contract(self):
        service = FakeService()
        result = get_resilient_futures_bars(
            "MXFR1",
            "5m",
            service=service,
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
        )

        self.assertEqual(result["code"], "MXFQ6")
        self.assertEqual(service.extra_subscriptions, ["MXFQ6"])
        self.assertGreater(result["bar_count"], 0)

    def test_daily_kline_aggregates_history_and_current_session(self):
        result = get_resilient_futures_bars(
            "TXFH6",
            "1d",
            service=FakeService(),
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
        )

        self.assertEqual(result["interval"], "1d")
        self.assertEqual(result["history_days"], 180)
        self.assertEqual(result["bar_count"], 1)
        self.assertEqual(result["bars"][0]["open"], 44790.0)
        self.assertEqual(result["bars"][0]["close"], 44810.0)
        self.assertEqual(result["bars"][0]["volume"], 16)

    def test_daily_history_is_split_into_shioaji_30_day_ranges(self):
        api = RangeLimitedApi()
        service = FakeService()
        service.api = api
        result = get_resilient_futures_bars(
            "TXFH6",
            "1d",
            service=service,
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
        )

        self.assertEqual(len(api.ranges), 6)
        self.assertTrue(all((datetime.fromisoformat(end) - datetime.fromisoformat(start)).days <= 29 for start, end in api.ranges))
        self.assertGreater(result["bar_count"], 100)

    def test_stock_futures_show_latest_day_session_at_night(self):
        contract = SimpleNamespace(code="NCFR1", target_code="NCFQ6", name="南亞科期貨近月")
        result = get_resilient_futures_bars(
            "NCFR1",
            "5m",
            service=FakeService(),
            hub=EmptyHub(),
            now_ms=ts(23, 0),
            stock_futures_lookup=lambda code: (contract, "NCFQ6") if code == "NCFR1" else None,
        )

        self.assertEqual(result["session"], "day")
        self.assertEqual(result["code"], "NCFQ6")
        self.assertEqual(result["name"], "南亞科期貨近月")
        self.assertGreater(result["bar_count"], 0)

    def test_stock_futures_history_uses_initialized_subscription_api(self):
        contract = SimpleNamespace(code="NCFR1", target_code="NCFQ6")
        ready_api = TrackingApi()
        result = get_resilient_futures_bars(
            "NCFR1",
            "1m",
            service=FakeService(),
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
            stock_futures_lookup=lambda code: (contract, "NCFQ6", ready_api) if code == "NCFR1" else None,
        )

        self.assertGreater(result["bar_count"], 0)
        self.assertEqual(ready_api.kbar_calls, 1)

    def test_stock_futures_history_falls_back_to_logged_in_primary_api(self):
        contract = SimpleNamespace(code="NCFR1", target_code="NCFQ6")
        primary_api = LocalCatalogApi("NCFQ6")
        service = FakeService()
        service.api = primary_api
        result = get_resilient_futures_bars(
            "NCFR1",
            "1m",
            service=service,
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
            stock_futures_lookup=lambda code: (contract, "NCFQ6", FailingHistoryApi()) if code == "NCFR1" else None,
        )

        self.assertGreater(result["bar_count"], 0)
        self.assertEqual(primary_api.kbar_calls, 1)

    def test_stock_futures_history_tries_other_shared_pool_sessions(self):
        contract = SimpleNamespace(code="OVFR1", target_code="OVFH6")
        # 其他共享連線可能已登入但尚未載入這檔股期的本機 catalog；仍應使用
        # 已解析的 Contract 資料模型發出 Kbars 查詢。
        alternate_api = TrackingApi()
        service = FakeService()
        service.api = FailingHistoryApi()
        result = get_resilient_futures_bars(
            "OVFR1",
            "1m",
            service=service,
            hub=EmptyHub(),
            now_ms=ts(9, 1, 30),
            stock_futures_lookup=lambda code: (contract, "OVFH6", FailingHistoryApi()),
            stock_futures_history_apis=lambda: [alternate_api],
        )

        self.assertGreater(result["bar_count"], 0)
        self.assertEqual(alternate_api.kbar_calls, 1)


    def test_stock_night_futures_session_windows(self):
        def window(day: str, hour: int, minute: int):
            now = int(datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+08:00").timestamp() * 1000)
            result = _session_window(now, "CDFR1")
            fmt = lambda ms: datetime.fromtimestamp(ms / 1000, TW_TZ).strftime("%m-%d %H:%M")
            return result.name, fmt(result.start_ms), fmt(result.end_ms)

        # 2026-08-10 是星期一
        self.assertEqual(window("2026-08-10", 10, 0), ("day", "08-10 08:45", "08-10 13:45"))
        self.assertEqual(window("2026-08-10", 15, 0), ("day", "08-10 08:45", "08-10 13:45"))
        self.assertEqual(window("2026-08-10", 18, 0), ("night", "08-10 17:25", "08-11 05:00"))
        self.assertEqual(window("2026-08-11", 3, 0), ("night", "08-10 17:25", "08-11 05:00"))
        self.assertEqual(window("2026-08-11", 7, 0), ("night", "08-10 17:25", "08-11 05:00"))
        self.assertEqual(window("2026-08-15", 3, 0), ("night", "08-14 17:25", "08-15 05:00"))   # 週六凌晨：週五夜盤
        self.assertEqual(window("2026-08-15", 12, 0), ("night", "08-14 17:25", "08-15 05:00"))
        self.assertEqual(window("2026-08-16", 20, 0), ("night", "08-14 17:25", "08-15 05:00"))  # 週日
        self.assertEqual(window("2026-08-17", 3, 0), ("night", "08-14 17:25", "08-15 05:00"))   # 週一凌晨沒有夜盤
        # 沒有夜盤的股期照舊只看日盤
        other = _session_window(int(datetime(2026, 8, 10, 18, 0, tzinfo=TW_TZ).timestamp() * 1000), "NCFR1")
        self.assertEqual(other.name, "day")

    def _night_call(self, api, now_ms, clock, interval="1m", live=True):
        contract = SimpleNamespace(code="CDFR1", target_code="CDFQ6", name="台積電期貨近月")
        service = FakeService()
        service.api = api
        return get_resilient_futures_bars(
            "CDFR1",
            interval,
            service=service,
            hub=EmptyHub(),
            now_ms=now_ms,
            monotonic_fn=lambda: clock[0],
            stock_futures_lookup=lambda code: (contract, "CDFQ6", api) if code == "CDFR1" else None,
            stock_futures_history_apis=lambda: [],
            history_days=2,
            live_refresh=live,
        )

    def test_stock_night_live_refresh_reuses_session_bars_for_sixty_seconds(self):
        day = "2026-08-10"
        api = ScriptedApi([(day, 8, 46), (day, 8, 47)] + [(day, 17, minute) for minute in range(26, 32)])
        clock = [1000.0]
        hm = lambda result: [datetime.fromtimestamp(bar["ts"] / 1000, TW_TZ).strftime("%H:%M") for bar in result["bars"]]

        first = self._night_call(api, ts(17, 31, 30), clock)
        self.assertEqual(first["session"], "night")
        self.assertEqual(hm(first)[-1], "17:30")
        self.assertIn("08:45", hm(first))   # 前面接今天日盤
        self.assertEqual(first["bootstrap"]["live_refresh"]["session_1m"], 6)
        calls_after_first = api.kbar_calls   # 歷史一次＋當盤一次
        self.assertEqual(calls_after_first, 2)

        api.closes.append((day, 17, 32))
        clock[0] += 10
        again = self._night_call(api, ts(17, 32, 30), clock)
        self.assertEqual(api.kbar_calls, calls_after_first)   # 60 秒內共用
        self.assertEqual(hm(again)[-1], "17:30")

        clock[0] += 61
        later = self._night_call(api, ts(17, 33, 30), clock)
        self.assertEqual(api.kbar_calls, calls_after_first + 1)   # 只重抓當盤，不重抓前幾天
        self.assertEqual(hm(later)[-1], "17:31")

    def test_stock_night_live_five_minute_includes_current_bucket(self):
        day = "2026-08-10"
        api = ScriptedApi([(day, 17, minute) for minute in range(26, 32)])
        clock = [1000.0]
        live = self._night_call(api, ts(17, 31, 30), clock, interval="5m")
        times = [datetime.fromtimestamp(bar["ts"] / 1000, TW_TZ).strftime("%H:%M") for bar in live["bars"]]
        self.assertEqual(times, ["17:25", "17:30"])

        clear_futures_bar_bootstrap_cache()
        plain = self._night_call(ScriptedApi(api.closes), ts(17, 31, 30), clock, interval="5m", live=False)
        self.assertNotIn("live_refresh", plain["bootstrap"])
        self.assertEqual([datetime.fromtimestamp(bar["ts"] / 1000, TW_TZ).strftime("%H:%M") for bar in plain["bars"]], ["17:25"])

    def test_stock_night_live_refresh_keeps_last_bars_when_refresh_fails(self):
        day = "2026-08-10"
        api = ScriptedApi([(day, 17, minute) for minute in range(26, 30)])
        clock = [1000.0]
        self._night_call(api, ts(17, 30, 30), clock)

        def broken(**_kwargs):
            api.kbar_calls += 1
            raise RuntimeError("SessionNotReady")

        api.kbars = broken
        clock[0] += 61
        result = self._night_call(api, ts(17, 31, 30), clock)
        self.assertEqual(result["bootstrap"]["live_refresh"]["session_1m"], 4)
        self.assertTrue(result["bootstrap"]["live_refresh"]["ok"])
        self.assertEqual(result["bar_count"], 4)


if __name__ == "__main__":
    unittest.main()
