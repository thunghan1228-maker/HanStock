"""盤中行情看門狗：候選名單還沒好（要靠 Tick 算族群排名）但開盤後一筆 Tick 都沒有，也要重連（2026-11-19 整個早上沒重連的死結）。"""

from __future__ import annotations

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
    def __init__(self, age, subs=445) -> None:
        self.age, self.subs = age, subs

    def get_stock_health(self) -> dict:
        return {"stock_quote_age_seconds": self.age, "active_subscription_count": self.subs, "cached_quote_count": 0}


@pytest.fixture(autouse=True)
def reset_state():
    module._prepared_at = None
    module._last_recovery_at = float("-inf")
    yield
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
