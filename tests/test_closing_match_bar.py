"""13:30 收盤撮合要進最後一根 K 棒（2026-12-11 使用者：台積電收盤 2010，5 分K 最後一根卻收 2020）。

13:25～13:30 是收盤集合競價，只有試撮（simtrade）沒有成交；13:30:00 那一筆收盤撮合才是當天收盤價。
即時 5 分K 要把它收進 13:25～13:30 那根、1 分K 收進 13:30 那根；歷史 1 分K 合成 5 分K 也一樣。
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from market_data_hub import MarketDataHub
from otc_index import aggregate_1m_to_5m

TW_TZ = timezone(timedelta(hours=8))


def _ms(hour: int, minute: int, second: int = 0) -> int:
    return int(datetime(2026, 8, 7, hour, minute, second, tzinfo=TW_TZ).timestamp() * 1000)


def _hm(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, TW_TZ).strftime("%H:%M")


def tick(code: str, price: float, volume: int, hour: int, minute: int, second: int = 0, *, simtrade: bool = False) -> dict:
    return {
        "code": code,
        "close": price,
        "volume": volume,
        "tick_type": 0,
        "amount": price * volume * 1000,
        "total_amount": 0,
        "tick_time": datetime(2026, 8, 7, hour, minute, second, tzinfo=TW_TZ).isoformat(),
        "simtrade": simtrade,
        "intraday_odd": False,
    }


class LiveClosingMatchTests(unittest.TestCase):
    def _hub_with_close(self, close_minute: int = 30, close_second: int = 0) -> MarketDataHub:
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 2020.0, 5, 13, 20, 10))
        hub.on_stock_tick(tick("2330", 2015.0, 3, 13, 24, 50))
        hub.on_stock_tick(tick("2330", 2018.0, 1, 13, 27, 0, simtrade=True))   # 收盤集合競價的試撮：不是成交
        hub.on_stock_tick(tick("2330", 2010.0, 748, 13, close_minute, close_second))   # 收盤撮合
        return hub

    def test_close_match_becomes_the_last_five_minute_bar(self):
        bars = self._hub_with_close().get_live_bars("2330")
        self.assertEqual([_hm(b["ts"]) for b in bars], ["13:20", "13:25"])
        last = bars[-1]
        self.assertEqual((last["open"], last["high"], last["low"], last["close"], last["volume"]), (2010.0, 2010.0, 2010.0, 2010.0, 748))
        self.assertEqual(bars[0]["close"], 2015.0)   # 13:20～13:25 那根不受影響、試撮沒有混進去

    def test_close_match_becomes_the_thirteen_thirty_one_minute_bar(self):
        bars = self._hub_with_close().get_live_bars_1m("2330")
        self.assertEqual(_hm(bars[-1]["ts"]), "13:30")
        self.assertEqual(bars[-1]["close"], 2010.0)
        self.assertNotIn("13:27", [_hm(b["ts"]) for b in bars])

    def test_delayed_close_match_still_lands_in_the_last_bars(self):
        hub = self._hub_with_close(close_minute=32, close_second=5)   # 瞬間價格穩定措施延後收盤
        self.assertEqual(_hm(hub.get_live_bars("2330")[-1]["ts"]), "13:25")
        self.assertEqual(_hm(hub.get_live_bars_1m("2330")[-1]["ts"]), "13:30")

    def test_closing_bar_is_flushed_once_after_the_close(self):
        hub = self._hub_with_close()
        self.assertEqual(hub.flush_due_stock_bars(_ms(13, 30, 10)), 1)
        self.assertEqual(hub.flush_due_stock_bars(_ms(13, 40, 0)), 0)
        self.assertEqual(hub.get_live_bars("2330")[-1]["close"], 2010.0)

    def test_after_hours_fixed_price_trades_are_still_left_out(self):
        hub = self._hub_with_close()
        hub.on_stock_tick(tick("2330", 2010.0, 50, 14, 0, 0))   # 盤後定價
        self.assertEqual([_hm(b["ts"]) for b in hub.get_live_bars("2330")], ["13:20", "13:25"])
        self.assertEqual(_hm(hub.get_live_bars_1m("2330")[-1]["ts"]), "13:30")

    def test_simtrade_at_thirteen_thirty_is_not_a_trade(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 2010.0, 5, 13, 30, 0, simtrade=True))
        self.assertEqual(hub.get_live_bars("2330"), [])
        self.assertEqual(hub.get_live_bars_1m("2330"), [])


class HistoryClosingMatchTests(unittest.TestCase):
    def _bar(self, hour: int, minute: int, o: float, h: float, l: float, c: float, v: int) -> dict:
        return {"ts": _ms(hour, minute), "open": o, "high": h, "low": l, "close": c, "volume": v, "tick_count": 1}

    def test_thirteen_thirty_one_minute_bar_folds_into_the_last_five_minute_bar(self):
        rows = [
            self._bar(13, 20, 2020, 2020, 2015, 2015, 100),
            self._bar(13, 24, 2015, 2020, 2015, 2020, 50),
            self._bar(13, 30, 2010, 2010, 2010, 2010, 748),
            self._bar(13, 31, 2010, 2010, 2010, 2010, 9),   # 13:31 以後不是正式盤
        ]
        bars = aggregate_1m_to_5m(rows, include_current=True, now_ms=_ms(14, 0))
        self.assertEqual([_hm(b["ts"]) for b in bars], ["13:20", "13:25"])
        self.assertEqual(bars[0]["close"], 2020)
        last = bars[-1]
        self.assertEqual((last["open"], last["close"], last["volume"]), (2010, 2010, 748))

    def test_close_merges_with_trades_inside_the_last_five_minutes(self):
        rows = [self._bar(13, 26, 2020, 2021, 2019, 2021, 10), self._bar(13, 30, 2010, 2010, 2010, 2010, 748)]
        last = aggregate_1m_to_5m(rows, include_current=True, now_ms=_ms(14, 0))[-1]
        self.assertEqual(_hm(last["ts"]), "13:25")
        self.assertEqual((last["open"], last["high"], last["low"], last["close"], last["volume"]), (2020, 2021, 2010, 2010, 758))


if __name__ == "__main__":
    unittest.main()
