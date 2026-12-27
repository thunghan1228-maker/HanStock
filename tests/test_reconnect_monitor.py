"""行情健康監控只在盤中判斷「多久沒成交」（2026-12-20 例行檢查）。

收盤後（13:30 以後）、週末、休市日本來就沒有成交，原本照樣在 2 分鐘後判斷成斷線、觸發重連，
重連又等不到成交，一路登出、登入、重新訂閱到 10 次（約 29 分鐘）。
"""

from __future__ import annotations

import sys
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import reconnect_monitor as module

TW = timezone(timedelta(hours=8))


def tw(*args):
    return datetime(*args, tzinfo=TW)


class FakeState:
    def __init__(self, last, connected=True):
        self._lock = threading.RLock()
        self.last_quote_timestamp = last
        self.quote_connected = connected


class FakeService:
    def __init__(self, last, connected=True, subscriptions=0, logged_in=True):
        self.state = FakeState(last, connected)
        self.reconnects = 0
        self.main = {"logged_in": logged_in, "subscriptions": subscriptions, "never_ticked": last is None, "reconnecting": False}

    def main_connection_status(self):
        return dict(self.main)

    def _trigger_reconnect(self):
        self.reconnects += 1


class TickSessionTests(unittest.TestCase):
    def test_session_window_on_a_trading_day(self):
        # 2026-12-21（一）交易日
        self.assertIsNone(module.tick_session_start(tw(2026, 12, 21, 8, 59, 59)))
        self.assertEqual(module.tick_session_start(tw(2026, 12, 21, 9, 0)), tw(2026, 12, 21, 9, 0).timestamp())
        self.assertEqual(module.tick_session_start(tw(2026, 12, 21, 13, 24, 59)), tw(2026, 12, 21, 9, 0).timestamp())
        self.assertIsNone(module.tick_session_start(tw(2026, 12, 21, 13, 25)))   # 收盤集合競價開始
        self.assertIsNone(module.tick_session_start(tw(2026, 12, 21, 13, 40)))
        self.assertIsNone(module.tick_session_start(tw(2026, 12, 21, 23, 0)))

    def test_weekend_and_holiday_are_off_hours(self):
        self.assertIsNone(module.tick_session_start(tw(2026, 12, 19, 10, 0)))   # 週六
        self.assertIsNone(module.tick_session_start(tw(2026, 12, 20, 10, 0)))   # 週日
        self.assertIsNone(module.tick_session_start(tw(2026, 9, 25, 10, 0)))    # 中秋節（平日休市）
        self.assertFalse(module.ticks_expected_now(tw(2026, 9, 25, 10, 0)))
        self.assertTrue(module.ticks_expected_now(tw(2026, 12, 21, 10, 0)))

    def test_other_timezones_are_converted_to_taipei(self):
        utc_10am_taipei = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
        self.assertTrue(module.ticks_expected_now(utc_10am_taipei))
        utc_1340_taipei = datetime(2026, 12, 21, 5, 40, tzinfo=timezone.utc)
        self.assertFalse(module.ticks_expected_now(utc_1340_taipei))


class CheckOnceTests(unittest.TestCase):
    def run_check(self, now, last, connected=True):
        svc = FakeService(last, connected)
        fake_qs = types.ModuleType("quote_service")
        fake_qs.get_quote_service = lambda: svc
        monitor = module.ReconnectMonitor()
        with patch.dict(sys.modules, {"quote_service": fake_qs}):
            fired = monitor.check_once(now)
        return fired, svc, monitor

    def test_intraday_gap_triggers_reconnect(self):
        now = tw(2026, 12, 21, 10, 0)
        fired, svc, monitor = self.run_check(now, now.timestamp() - 200)
        self.assertTrue(fired)
        self.assertEqual(svc.reconnects, 1)
        self.assertFalse(svc.state.quote_connected)
        self.assertEqual(list(monitor._events)[-1].event, "stale_detected")

    def test_recent_tick_does_not_trigger(self):
        now = tw(2026, 12, 21, 10, 0)
        fired, svc, _ = self.run_check(now, now.timestamp() - 60)
        self.assertFalse(fired)
        self.assertEqual(svc.reconnects, 0)
        self.assertTrue(svc.state.quote_connected)

    def test_after_close_is_not_a_disconnect(self):
        last = tw(2026, 12, 21, 13, 30).timestamp()
        for now in (tw(2026, 12, 21, 13, 32, 30), tw(2026, 12, 21, 14, 0), tw(2026, 12, 21, 20, 0)):
            fired, svc, _ = self.run_check(now, last)
            self.assertFalse(fired, now)
            self.assertEqual(svc.reconnects, 0)
            self.assertTrue(svc.state.quote_connected)   # 不能被改成 False（隔天開盤要靠它判斷）

    def test_closing_auction_window_is_not_judged(self):
        last = tw(2026, 12, 21, 13, 24, 50).timestamp()
        fired, svc, _ = self.run_check(tw(2026, 12, 21, 13, 27, 30), last)
        self.assertFalse(fired)
        self.assertEqual(svc.reconnects, 0)

    def test_gap_just_before_closing_auction_still_triggers(self):
        last = tw(2026, 12, 21, 13, 21).timestamp()
        fired, svc, _ = self.run_check(tw(2026, 12, 21, 13, 24, 30), last)
        self.assertTrue(fired)
        self.assertEqual(svc.reconnects, 1)

    def test_weekend_and_holiday_do_not_trigger(self):
        last = tw(2026, 12, 18, 13, 30).timestamp()   # 週五收盤
        for now in (tw(2026, 12, 19, 10, 0), tw(2026, 12, 20, 11, 0), tw(2026, 9, 25, 10, 0)):
            fired, svc, _ = self.run_check(now, last)
            self.assertFalse(fired, now)
            self.assertEqual(svc.reconnects, 0)

    def test_morning_counts_from_the_open_not_from_yesterday(self):
        last = tw(2026, 12, 18, 13, 30).timestamp()   # 上一個交易日收盤（週五），週一開盤
        fired, svc, _ = self.run_check(tw(2026, 12, 21, 9, 0, 30), last)
        self.assertFalse(fired)
        fired, svc, _ = self.run_check(tw(2026, 12, 21, 9, 1, 59), last)
        self.assertFalse(fired)
        fired, svc, _ = self.run_check(tw(2026, 12, 21, 9, 2, 1), last)   # 開盤 2 分鐘還收不到任何成交＝真的斷了
        self.assertTrue(fired)
        self.assertEqual(svc.reconnects, 1)

    def test_not_connected_or_never_ticked_does_not_trigger(self):
        now = tw(2026, 12, 21, 10, 0)
        fired, svc, _ = self.run_check(now, now.timestamp() - 600, connected=False)
        self.assertFalse(fired)
        self.assertEqual(svc.reconnects, 0)
        fired, svc, _ = self.run_check(now, None)
        self.assertFalse(fired)
        self.assertEqual(svc.reconnects, 0)

    def test_loop_survives_errors(self):
        monitor = module.ReconnectMonitor()
        calls = []

        def boom(now=None):
            calls.append(1)
            if len(calls) >= 2:
                monitor._shutdown.set()
            raise RuntimeError("x")

        with patch.object(monitor, "check_once", side_effect=boom), patch.object(module, "HEALTH_CHECK_INTERVAL", 0.001):
            monitor._health_check_loop()
        self.assertEqual(len(calls), 2)


class NeverTickedTests(unittest.TestCase):
    """2026-12-27：啟動後主連線一筆都沒收過（週末部署後 Session 斷掉），共享連線還活著 → 原本整天沒有人重連主連線。"""

    def setUp(self):
        self.monitor = module.ReconnectMonitor()
        self.svc = FakeService(None, connected=False, subscriptions=190)

    def check(self, *times):
        """照順序檢查這幾個時間，回每一次有沒有觸發。"""
        fake_qs = types.ModuleType("quote_service")
        fake_qs.get_quote_service = lambda: self.svc
        with patch.dict(sys.modules, {"quote_service": fake_qs}):
            return [self.monitor.check_once(t) for t in times]

    def test_reconnects_two_minutes_after_the_open(self):
        fired = self.check(tw(2026, 12, 20, 22, 0), tw(2026, 12, 21, 8, 50), tw(2026, 12, 21, 9, 0, 10), tw(2026, 12, 21, 9, 2, 10), tw(2026, 12, 21, 9, 2, 40))
        self.assertEqual(fired, [False, False, False, False, True])
        self.assertEqual(self.svc.reconnects, 1)
        event = list(self.monitor._events)[-1]
        self.assertEqual(event.event, "stale_detected")
        self.assertIn("190 檔", event.detail)

    def test_after_an_off_hours_relogin_too(self):
        self.svc.state.quote_connected = True                       # 盤外重連完會先標成已連上，一樣沒收過成交
        self.assertEqual(self.check(tw(2026, 12, 21, 9, 0, 10), tw(2026, 12, 21, 9, 2, 40)), [False, True])
        self.assertFalse(self.svc.state.quote_connected)            # 重連流程看到 True 會直接收工

    def test_once_a_day(self):
        """一次重連本身就會退避重試到上限；做完還是沒有成交，今天不從頭再來，隔天再看。"""
        self.assertEqual(self.check(tw(2026, 12, 21, 9, 0, 10), tw(2026, 12, 21, 9, 3), tw(2026, 12, 21, 9, 40), tw(2026, 12, 21, 13, 0)), [False, True, False, False])
        self.assertEqual(self.check(tw(2026, 12, 21, 14, 0), tw(2026, 12, 22, 9, 0, 10), tw(2026, 12, 22, 9, 3)), [False, False, True])

    def test_started_during_the_session_gets_time_to_settle(self):
        self.assertEqual(self.check(tw(2026, 12, 21, 10, 0), tw(2026, 12, 21, 10, 1, 30), tw(2026, 12, 21, 10, 2)), [False] * 3)
        self.svc.state.last_quote_timestamp = tw(2026, 12, 21, 10, 2, 5).timestamp()
        self.assertEqual(self.check(tw(2026, 12, 21, 10, 2, 30)), [False])
        self.assertEqual(self.svc.reconnects, 0)

    def test_holiday_weekend_and_off_hours_are_left_alone(self):
        for day in ((2026, 12, 19), (2026, 12, 20), (2026, 9, 25)):
            self.assertEqual(self.check(tw(*day, 9, 30), tw(*day, 11, 0)), [False, False])
        self.assertEqual(self.check(tw(2026, 12, 21, 8, 30), tw(2026, 12, 21, 8, 59), tw(2026, 12, 21, 13, 26), tw(2026, 12, 21, 15, 0)), [False] * 4)
        self.assertEqual(self.svc.reconnects, 0)

    def test_needs_login_and_subscriptions_and_no_running_reconnect(self):
        for change in ({"subscriptions": 0}, {"logged_in": False}, {"reconnecting": True}):
            self.svc = FakeService(None, connected=False, subscriptions=190)
            self.svc.main.update(change)
            self.assertEqual(self.check(tw(2026, 12, 21, 9, 0, 10), tw(2026, 12, 21, 9, 30)), [False, False], change)
        self.svc.main["reconnecting"] = False                       # 重連剛做完：再給它兩分鐘
        self.assertEqual(self.check(tw(2026, 12, 21, 9, 31), tw(2026, 12, 21, 9, 32, 30), tw(2026, 12, 21, 9, 33, 30)), [False, False, True])


if __name__ == "__main__":
    unittest.main()
