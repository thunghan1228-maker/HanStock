"""共享即時連線：同一檔股票只能佔一個名額（2026-12-29 盤中：784 個名額只剩 506 檔不同的股票，兩百多檔沒有逐筆）。"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

import stock_futures_service as sfs
import stock_universe_subscriber as sub
from test_stock_futures_service import FakeApiFactory

CODES = [str(9400 + i) for i in range(30)]


@pytest.fixture
def pools(monkeypatch):
    monkeypatch.setenv("SHIOAJI_API_KEY", "k")
    monkeypatch.setenv("SHIOAJI_SECRET_KEY", "s")
    factory = FakeApiFactory()
    service = sfs.StockFuturesQuoteService(api_factory=factory)
    service._pool_size, service._per_connection_cap, service._pool_login_spacing = 3, 12, 0
    ensure = lambda codes=CODES: service.ensure_stock_subscriptions(codes, lambda *_a: None)
    first = ensure()
    assert not first["failed"] and len(first["newly_subscribed"]) == 30
    return service, factory, ensure


def fire(service, index, code):
    service._pools[index].api.quote.callback(0, code, "", "")


def wait_until(check):
    end = time.monotonic() + 3
    while not check() and time.monotonic() < end:
        time.sleep(0.01)
    assert check()


def distinct(service):
    active = service.active_stock_codes()
    assert len(active) == len(set(active)), "同一檔不能佔兩個名額"
    return set(active)


def test_short_drops_do_not_eat_slots(pools):
    service, _factory, ensure = pools
    for index in (0, 1, 2, 0, 1, 2):
        fire(service, index, 12)
        assert not ensure()["failed"]
        fire(service, index, 13)
        assert not ensure()["failed"]
        assert distinct(service) == set(CODES)


def test_reconnect_subscribes_everything_on_that_connection_again(pools):
    service, _factory, _ensure = pools
    pool = service._pools[1]
    pool.api.subscribed.clear()
    fire(service, 1, 2)
    fire(service, 1, 0)      # 只收到 SESSION_UP、沒有「已重連」事件也要補訂
    wait_until(lambda: len(pool.api.subscribed) == len(pool.stock_subscriptions))
    assert {c.code for c, _ in pool.api.subscribed} == set(pool.stock_subscriptions)


def test_long_drop_moves_what_fits_and_gives_the_old_slot_back(pools):
    service, _factory, ensure = pools
    fire(service, 0, 12)
    down = service._pools[0]
    before = set(down.stock_subscriptions)
    down.down_since -= sfs.STOCK_POOL_DOWN_GRACE + 1
    assert not ensure()["failed"]
    assert distinct(service) == set(CODES), "別條滿了的留在原來那條，不能弄丟"
    moved = before - set(down.stock_subscriptions)
    assert len(moved) == 4 and set(down.moved_stocks) == moved     # 另外兩條各剩 2 個空位
    fire(service, 0, 13)
    wait_until(lambda: {c.code for c, _ in down.api.unsubscribed} == moved)   # 搬走的退掉，才不會同一筆算兩次
    assert not down.moved_stocks and not ensure()["failed"] and distinct(service) == set(CODES)


def test_existing_duplicates_are_cleaned_up(pools):
    service, _factory, ensure = pools
    code = next(iter(service._pools[0].stock_subscriptions))
    service._pools[1].stock_subscriptions[code] = time.time()
    ensure()
    assert distinct(service) == set(CODES)


def test_busy_codes_from_last_trading_day(tmp_path, monkeypatch):
    import sqlite3
    db = sqlite3.connect(tmp_path / "x.db")
    db.execute("CREATE TABLE bars_1d (stock_code TEXT, bar_time TEXT, close REAL, volume INTEGER)")
    day, old = "2026-12-28T00:00:00+00:00", "2026-12-24T00:00:00+00:00"
    db.executemany("INSERT INTO bars_1d VALUES (?,?,?,?)", [
        ("2330", day, 2000, 9), ("9401", day, 10, 50), ("9402", day, 100, 50), ("9403", old, 900, 900),
        ("0050", day, 90, 9000), ("9110", day, 90, 9000), ("94031", day, 90, 9000), ("9404", day, 20, 40)])
    with patch("database.get_connection", return_value=db):
        assert sub.busy_codes("2026-12-29") == ["9402", "9404", "9401"]
        assert sub.busy_codes("2026-12-29", 1) == ["9402"]


def test_subscribe_busy_once_a_day_and_releases_yesterdays(monkeypatch):
    from datetime import datetime
    service = MagicMock()
    service.state.logged_in = True
    service.ensure_stock_subscriptions.return_value = {"failed": {}}
    picks = {"2026-12-29": ["9401", "9402"], "2026-12-30": ["9402", "9403"]}
    asked = []
    monkeypatch.setattr(sub, "_busy", {"day": "", "codes": []})
    monkeypatch.setattr(sub, "busy_codes", lambda today: asked.append(today) or picks[today])
    at = lambda d: datetime(2026, 12, d, 9, 0, tzinfo=sub.TW_TZ)
    sub.subscribe_busy(service, at(29)); sub.subscribe_busy(service, at(29))
    assert asked == ["2026-12-29"] and not service.release_stocks.called
    assert service.ensure_stock_subscriptions.call_args == ((["9401", "9402"],),), "不能用 priority：不可以擠掉別人"
    sub.subscribe_busy(service, at(30))
    service.release_stocks.assert_called_once_with(["9401"])


def test_release_never_drops_group_stocks():
    import quote_service
    service = quote_service.QuoteService()
    group = next(iter(__import__("stock_groups").tick_scan_codes()))
    with patch.object(service, "_release_stocks", return_value=[]) as release:
        service.release_stocks([group, "9401"])
    assert release.call_args[0][0] == ["9401"]
