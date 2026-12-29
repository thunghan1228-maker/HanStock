"""同一筆成交從兩三條連線進來只能算一次（2026-12-29 盤中：重複訂閱的股票，大單量、大戶力、分K 成交量多算兩三倍）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from market_data_hub import RECENT_TRADES_KEPT, MarketDataHub

TW_TZ = timezone(timedelta(hours=8))
START = datetime(2026, 12, 28, 9, 1, 0, tzinfo=TW_TZ)


def trades(lots, code="9401"):
    total, out = 0, []
    for i, volume in enumerate(lots):
        total += volume
        out.append({"code": code, "close": 100.0, "volume": volume, "total_volume": total, "tick_type": 1,
                    "amount": volume * 100_000.0, "total_amount": total * 100_000.0,
                    "tick_time": (START + timedelta(milliseconds=5 * i)).isoformat(), "simtrade": False, "intraday_odd": False})
    return out


def run(ticks):
    hub = MarketDataHub()
    with patch("intraday_large_order.get_intraday_large_order_monitor") as monitor:
        for one in ticks:
            hub.on_stock_tick(dict(one))
    bar = hub.bars_1m._current["9401"].to_dict() if hasattr(hub.bars_1m, "_current") else hub.bars_1m.get_bars("9401")[-1]
    keep = {k: bar[k] for k in ("volume", "tick_count", "buy_volume", "main_buy_volume", "main_buy_amount")}
    return keep, monitor.return_value.on_tick.call_count, hub


@pytest.mark.parametrize("copies", [2, 3])
def test_copies_of_the_same_trade_count_once(copies):
    base = trades([5, 5, 30, 1, 40, 5])
    once = run(base)
    assert once[0]["volume"] == 86 and once[1] == 6, "價格、張數一樣但累計量不同的是不同筆，都要算"
    side_by_side = run([t for t in base for _ in range(copies)])
    late = run(base * copies)   # 另一條連線慢了好幾筆才送到
    assert side_by_side[:2] == once[:2] and late[:2] == once[:2]


def test_ticks_without_running_total_are_always_counted():
    base = trades([5, 5])
    for t in base:
        t["total_volume"] = None
        t["tick_time"] = START.isoformat()
    assert run(base + base)[0]["volume"] == 20


def test_memory_stays_bounded():
    _bar, _n, hub = run(trades([1] * (RECENT_TRADES_KEPT * 3)))
    keys, order = hub._recent_trades["9401"]
    assert len(keys) == len(order) == RECENT_TRADES_KEPT
