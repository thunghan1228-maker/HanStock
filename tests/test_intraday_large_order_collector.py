"""盤中行情看門狗：候選名單還沒好（要靠 Tick 算族群排名）但開盤後一筆 Tick 都沒有，也要重連（2026-11-19 整個早上沒重連的死結）。"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import intraday_large_order_collector as module
import stock_futures_service


class FakeMonitor:
    def __init__(self) -> None:
        self.status: dict = {}

    def update_status(self, **kw) -> None:
        self.status.update(kw)


class FakeService:
    def __init__(self, age, subs=445, main_silent=False, recovered=True) -> None:
        self.age, self.subs, self.main_silent, self.recovered = age, subs, main_silent, recovered
        self.main_recoveries: list[str] = []

    def get_stock_health(self) -> dict:
        return {"stock_quote_age_seconds": self.age, "active_subscription_count": self.subs, "cached_quote_count": 0, "main_connection_never_ticked": self.main_silent}

    def recover_transient_p2p_session(self, reason: str) -> bool:
        self.main_recoveries.append(reason)
        return self.recovered


@pytest.fixture(autouse=True)
def reset_state():
    module._prepared_at = None
    module._last_recovery_at = float("-inf")
    module._preopen_done = ""
    module._subscribed_at = None
    yield
    module._preopen_done = ""
    module._subscribed_at = None
    module._prepared_at = None
    module._last_recovery_at = float("-inf")


def run(service, status, *, expected=True, session=True, elapsed=True):
    """跑一次看門狗；elapsed＝假裝已經等過 STALE_SECONDS（第一次進來先記時間，第二次才判斷）。"""
    monitor = FakeMonitor()
    calls = []
    quote = SimpleNamespace(trigger_stale_stock_recovery=lambda svc, reason: calls.append(reason) or True)
    with patch.object(module, "get_intraday_large_order_monitor", return_value=monitor), \
            patch.object(module, "_ticks_expected", return_value=expected), \
            patch.object(module, "_market_session_open", return_value=session), \
            patch.object(stock_futures_service, "get_stock_futures_quote_service", return_value=quote):
        module._recover_if_stock_ticks_stale(service, status)
        if elapsed and module._prepared_at is not None:
            module._prepared_at -= module.STALE_SECONDS + 1
            module._recover_if_stock_ticks_stale(service, status)
    return monitor.status, calls


def test_no_ticks_while_candidates_wait_triggers_recovery():
    status, calls = run(FakeService(age=None), {"prepared": False, "reason": "waiting_group_snapshot"})
    assert len(calls) == 1 and "無資料" in calls[0]
    assert status["watchdogState"] == "recovering"


def test_ticks_flowing_while_candidates_wait_does_not_recover():
    status, calls = run(FakeService(age=3.0), {"prepared": False})
    assert calls == []
    assert status["watchdogState"] == "waiting_candidates"


def test_before_ticks_expected_or_no_subscription_keeps_waiting():
    status, calls = run(FakeService(age=None), {"prepared": False}, expected=False)      # 09:02 以前
    assert calls == [] and status["watchdogState"] == "waiting_candidates"
    status, calls = run(FakeService(age=None, subs=0), {"prepared": False})              # 還沒訂閱任何股票
    assert calls == [] and status["watchdogState"] == "waiting_candidates"


def test_prepared_path_unchanged():
    status, calls = run(FakeService(age=200.0), {"prepared": True})
    assert len(calls) == 1
    status, calls = run(FakeService(age=10.0), {"prepared": True})
    assert calls == [] and status["watchdogState"] == "healthy"


def test_grace_period_before_first_recovery():
    status, calls = run(FakeService(age=None), {"prepared": False}, elapsed=False)       # 剛開始等，還沒滿 90 秒
    assert calls == [] and status["watchdogState"] == "stale_waiting_candidates"


# 2026-12-20 例行檢查：看門狗的時段跟 reconnect_monitor 一樣＝交易日 09:00～13:25；沒成交秒數從今天 09:00 起算。
# 原本平日 08:55～13:35、只看星期幾：收盤後 13:31～13:35 一定判成斷流重登，平日休市日也一直重登。
TW = module.TW_TZ


def tw(*args):
    return module.datetime(*args, tzinfo=TW)


def test_after_close_and_closing_auction_are_not_watched():
    for now in (tw(2026, 12, 21, 13, 25), tw(2026, 12, 21, 13, 31, 40), tw(2026, 12, 21, 13, 34, 40), tw(2026, 12, 21, 13, 35), tw(2026, 12, 21, 20, 0)):
        assert not module._market_session_open(now), now
        assert not module._ticks_expected(now), now
    assert module._market_session_open(tw(2026, 12, 21, 13, 24, 59))


def test_holiday_and_weekend_are_not_watched():
    for now in (tw(2026, 12, 25, 10, 0), tw(2026, 12, 19, 10, 0), tw(2026, 12, 20, 10, 0), tw(2026, 9, 25, 10, 0)):
        assert not module._market_session_open(now), now
        assert not module._ticks_expected(now), now


def test_open_grace_counts_from_nine():
    assert not module._market_session_open(tw(2026, 12, 21, 8, 56))
    assert not module._market_session_open(tw(2026, 12, 21, 9, 0, 30))
    assert not module._market_session_open(tw(2026, 12, 21, 9, 0) + module.timedelta(seconds=module.STALE_SECONDS))
    assert module._market_session_open(tw(2026, 12, 21, 9, 0) + module.timedelta(seconds=module.STALE_SECONDS + 1))
    assert module._ticks_expected(tw(2026, 12, 21, 10, 0))


def test_after_close_stale_ticks_do_not_trigger_recovery():
    # 真的時段判斷（不 patch）：把「現在」固定在交易日 13:34:40、最後一筆成交是 13:30（4 分多鐘前）
    fixed = tw(2026, 12, 21, 13, 34, 40)

    class FixedDatetime(module.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    import reconnect_monitor
    monitor = FakeMonitor()
    calls = []
    quote = SimpleNamespace(trigger_stale_stock_recovery=lambda svc, reason: calls.append(reason) or True)
    with patch.object(module, "datetime", FixedDatetime), patch.object(reconnect_monitor, "datetime", FixedDatetime), \
            patch.object(module, "get_intraday_large_order_monitor", return_value=monitor), \
            patch.object(stock_futures_service, "get_stock_futures_quote_service", return_value=quote):
        module._recover_if_stock_ticks_stale(FakeService(age=280.0), {"prepared": True})
        module._prepared_at -= module.STALE_SECONDS + 1
        module._recover_if_stock_ticks_stale(FakeService(age=280.0), {"prepared": True})
    assert calls == []


# 2026-12-26 例行檢查：週末部署後 Session 斷掉，開盤 90 秒後才發現；08:45 先看一次試撮有沒有進來
def preopen(now, age, subs=402, triggered=True, settled=True, service=None):
    calls = []
    if settled:                                                            # 登入、訂閱已經兩分鐘以上
        module._subscribed_at = time.monotonic() - module.PREOPEN_SETTLE_SECONDS - 1
    quote = SimpleNamespace(trigger_stale_stock_recovery=lambda svc, reason: calls.append(reason) or triggered)
    with patch.object(module, "get_intraday_large_order_monitor", return_value=FakeMonitor()), \
            patch.object(stock_futures_service, "get_stock_futures_quote_service", return_value=quote):
        done = module._check_preopen_session(service or FakeService(age=age, subs=subs), now)
    return done, len(calls)


def test_preopen_without_any_trial_tick_reconnects_once():
    assert preopen(tw(2026, 12, 21, 8, 45, 5), None) == (True, 1)
    assert preopen(tw(2026, 12, 21, 8, 46), None) == (False, 0)            # 一天最多一次
    assert preopen(tw(2026, 12, 22, 8, 45), None) == (True, 1)             # 隔天再看一次


def test_preopen_leaves_a_session_that_has_worked_before_alone():
    """昨天收過報價、今天試撮還沒有：永豐的試撮有時候只有一兩檔，不為了這個重連整套，照舊交給開盤後的檢查。"""
    assert preopen(tw(2026, 12, 22, 8, 45), 60000.0) == (False, 0)


def test_preopen_waits_for_a_fresh_start_to_settle():
    """08:45 剛好重新啟動：訂閱還不到兩分鐘，不能把剛連好的又拆掉。"""
    assert preopen(tw(2026, 12, 21, 8, 46, 15), None, settled=False) == (False, 0)
    assert module._subscribed_at is not None                                # 從第一次看到訂閱開始算
    module._subscribed_at -= module.PREOPEN_SETTLE_SECONDS
    assert preopen(tw(2026, 12, 21, 8, 48, 20), None, settled=False) == (True, 1)


def test_preopen_with_trial_ticks_is_left_alone():
    assert preopen(tw(2026, 12, 21, 8, 45), 600.0) == (False, 0)           # 08:35 有試撮
    assert preopen(tw(2026, 12, 21, 8, 49), None) == (False, 0)            # 看過正常了，今天不再看


def test_preopen_check_only_runs_in_its_window_and_with_subscriptions():
    for now in (tw(2026, 12, 21, 8, 44, 59), tw(2026, 12, 21, 8, 50), tw(2026, 12, 21, 9, 0), tw(2026, 12, 20, 8, 46), tw(2026, 12, 25, 8, 46)):
        assert preopen(now, None) == (False, 0), now
    assert preopen(tw(2026, 12, 21, 8, 46), None, subs=0) == (False, 0)
    assert preopen(tw(2026, 12, 21, 8, 46), None, triggered=False) == (False, 1)   # 剛好在重連／冷卻中：下一輪再試
    assert preopen(tw(2026, 12, 21, 8, 46, 15), None) == (True, 1)


# 2026-12-27：共享連線有試撮、主連線啟動後一筆都沒有（兩條合起來看不出來）
def test_preopen_silent_main_connection_reconnects_only_the_main_one():
    for age in (600.0, 60000.0):                                            # 共享連線今天有試撮、或上一個交易日收過
        service = FakeService(age=age, main_silent=True)
        assert preopen(tw(2026, 12, 21, 8, 45, 5), None, service=service) == (True, 0)   # 共享連線不重建
        assert preopen(tw(2026, 12, 21, 8, 46), None, service=service) == (False, 0)     # 一天最多一次
        assert len(service.main_recoveries) == 1
        module._preopen_done = ""


def test_preopen_silent_main_connection_keeps_the_same_limits():
    fresh = FakeService(age=600.0, main_silent=True)
    assert preopen(tw(2026, 12, 21, 8, 46), None, settled=False, service=fresh) == (False, 0)
    for now in (tw(2026, 12, 21, 8, 44), tw(2026, 12, 21, 8, 51), tw(2026, 12, 20, 8, 46), tw(2026, 12, 25, 8, 46)):
        assert preopen(now, None, service=fresh) == (False, 0), now
    assert fresh.main_recoveries == []
    cooling = FakeService(age=600.0, main_silent=True, recovered=False)     # 剛重連過（冷卻中）：下一輪再試
    assert preopen(tw(2026, 12, 21, 8, 46), None, service=cooling) == (False, 0)
    cooling.recovered = True
    assert preopen(tw(2026, 12, 21, 8, 46, 15), None, service=cooling) == (True, 0)


def test_silent_main_connection_is_left_to_the_connection_monitor_during_the_session():
    """盤中共享連線有成交：這裡的恢復會連共享連線一起重建，不能用；只記狀態，重連交給 reconnect_monitor（只動主連線）。"""
    status, calls = run(FakeService(age=2.0, main_silent=True), {"prepared": True})
    assert calls == [] and status["watchdogState"] == "healthy" and status["mainConnectionNeverTicked"] is True
