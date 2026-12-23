from __future__ import annotations

import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

from market_data_hub import MarketDataHub


TW_TZ = timezone(timedelta(hours=8))


def tick(
    code: str,
    price: float,
    volume: int,
    hour: int,
    minute: int,
    second: int = 0,
    *,
    tick_type: int = 0,
    amount: float = 0,
    total_amount: float = 0,
    simtrade: bool = False,
    intraday_odd: bool = False,
):
    dt = datetime(2026, 8, 7, hour, minute, second, tzinfo=TW_TZ)
    return {
        "code": code,
        "close": price,
        "volume": volume,
        "tick_type": tick_type,
        "amount": amount,
        "total_amount": total_amount,
        "tick_time": dt.isoformat(),
        "simtrade": simtrade,
        "intraday_odd": intraday_odd,
    }


class MarketDataHubBarTests(unittest.TestCase):
    def test_one_minute_ohlcv_and_rollover(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 2, 9, 0, 5))
        hub.on_stock_tick(tick("2330", 102.0, 3, 9, 0, 40))
        hub.on_stock_tick(tick("2330", 99.0, 4, 9, 1, 1))

        bars = hub.get_live_bars_1m("2330")
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["open"], 100.0)
        self.assertEqual(bars[0]["high"], 102.0)
        self.assertEqual(bars[0]["low"], 100.0)
        self.assertEqual(bars[0]["close"], 102.0)
        self.assertEqual(bars[0]["volume"], 5)
        self.assertEqual(bars[0]["tick_count"], 2)
        self.assertEqual(bars[1]["open"], 99.0)
        self.assertEqual(bars[1]["volume"], 4)

    def test_five_minute_aggregator_remains_compatible(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2344", 10.0, 1, 9, 0, 1))
        hub.on_stock_tick(tick("2344", 12.0, 2, 9, 1, 1))
        hub.on_stock_tick(tick("2344", 9.0, 3, 9, 4, 59))
        hub.on_stock_tick(tick("2344", 11.0, 4, 9, 5, 0))

        bars_1m = hub.get_live_bars_1m("2344")
        bars_5m = hub.get_live_bars("2344")
        self.assertEqual(len(bars_1m), 4)
        self.assertEqual(len(bars_5m), 2)
        self.assertEqual(bars_5m[0]["open"], 10.0)
        self.assertEqual(bars_5m[0]["high"], 12.0)
        self.assertEqual(bars_5m[0]["low"], 9.0)
        self.assertEqual(bars_5m[0]["close"], 9.0)
        self.assertEqual(bars_5m[0]["volume"], 6)

    def test_delayed_tick_does_not_move_bar_time_backwards(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 101.0, 1, 9, 1, 1))
        hub.on_stock_tick(tick("2330", 99.0, 1, 9, 0, 59))
        bars = hub.get_live_bars_1m("2330")
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["open"], 101.0)
        self.assertEqual(bars[0]["close"], 101.0)

    def test_batch_returns_independent_symbols(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 1, 9, 0, 1))
        hub.on_stock_tick(tick("2344", 20.0, 2, 9, 0, 2))

        result = hub.get_live_bars_1m_batch(["2330", "2344", "2408"])
        self.assertEqual(len(result["2330"]), 1)
        self.assertEqual(len(result["2344"]), 1)
        self.assertEqual(result["2408"], [])

    def test_hub_status_includes_one_minute_stats(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 1, 9, 0, 1))
        hub.on_stock_tick(tick("2330", 101.0, 1, 9, 1, 1))
        status = hub.get_hub_status()
        self.assertEqual(status["total_bars_1m_completed"], 1)
        self.assertEqual(status["bar_aggregator_1m_codes"], 1)

    def test_main_force_buy_sell_volume_is_aggregated_per_bar(self):
        # 主力大單預設只看單筆張數（≥20 張）：跟另一台工具的主力累計逐筆對照後確認它沒有金額
        # 門檻；2 張、120 萬那筆不算主力。
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 25, 9, 0, 1, tick_type=1))
        hub.on_stock_tick(tick("2330", 99.5, 30, 9, 0, 2, tick_type=2))
        hub.on_stock_tick(tick("2330", 100.5, 2, 9, 0, 3, tick_type=1, amount=1_200_000))
        hub.on_stock_tick(tick("2330", 100.0, 3, 9, 0, 4, tick_type=0))

        bar = hub.get_live_bars_1m("2330")[0]
        self.assertEqual(bar["buy_volume"], 27)
        self.assertEqual(bar["sell_volume"], 30)
        self.assertEqual(bar["neutral_volume"], 3)
        self.assertEqual(bar["main_buy_volume"], 25)
        self.assertEqual(bar["main_sell_volume"], 30)
        self.assertEqual(bar["main_net_volume"], -5)
        self.assertEqual(bar["main_buy_amount"], 2_500_000)
        self.assertEqual(bar["main_sell_amount"], 2_985_000)
        self.assertEqual(bar["main_net_amount"], -485_000)
        self.assertEqual(bar["main_tick_count"], 2)
        self.assertTrue(bar["main_force_available"])

        five_minute_bar = hub.get_live_bars("2330")[0]
        self.assertEqual(five_minute_bar["main_net_volume"], -5)
        self.assertTrue(five_minute_bar["main_force_available"])

    def test_amount_threshold_counts_small_lots_only_when_enabled(self):
        import market_data_hub as hub_module

        with patch.object(hub_module, "MAIN_FORCE_MIN_AMOUNT", 1_000_000.0):
            hub = MarketDataHub()
            hub.on_stock_tick(tick("2330", 100.0, 25, 9, 0, 1, tick_type=1))
            hub.on_stock_tick(tick("2330", 100.5, 2, 9, 0, 3, tick_type=1, amount=1_200_000))
            bar = hub.get_live_bars_1m("2330")[0]
        self.assertEqual(bar["main_buy_volume"], 27)
        self.assertEqual(bar["main_buy_amount"], 3_700_000)
        self.assertEqual(bar["main_tick_count"], 2)

    def test_total_amount_takes_the_latest_cumulative_value_per_bar(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 1, 9, 0, 1, total_amount=1_000_000))
        hub.on_stock_tick(tick("2330", 100.5, 1, 9, 0, 2, total_amount=1_500_000))
        hub.on_stock_tick(tick("2330", 100.0, 1, 9, 1, 1, total_amount=1_800_000))

        bars_1m = hub.get_live_bars_1m("2330")
        self.assertEqual(bars_1m[0]["total_amount"], 1_500_000)
        self.assertEqual(bars_1m[1]["total_amount"], 1_800_000)

        bars_5m = hub.get_live_bars("2330")
        self.assertEqual(bars_5m[0]["total_amount"], 1_800_000)

    def test_total_amount_ignores_out_of_order_smaller_values(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 1, 9, 0, 1, total_amount=2_000_000))
        hub.on_stock_tick(tick("2330", 100.5, 1, 9, 0, 2, total_amount=500_000))

        bar = hub.get_live_bars_1m("2330")[0]
        self.assertEqual(bar["total_amount"], 2_000_000)

    def test_total_amount_defaults_to_zero_when_absent(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 1, 9, 0, 1))

        bar = hub.get_live_bars_1m("2330")[0]
        self.assertEqual(bar["total_amount"], 0)

    def test_pre_market_simtrade_ticks_do_not_create_bars(self):
        # 08:30-09:00盤前試撮：即使沒收盤時間限制，simtrade旗標本身就該擋掉。
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 105.0, 1, 8, 45, simtrade=True))
        hub.on_stock_tick(tick("2330", 106.0, 1, 8, 59, simtrade=True))
        self.assertEqual(hub.get_live_bars_1m("2330"), [])
        self.assertEqual(hub.get_live_bars("2330"), [])

    def test_pre_market_ticks_without_simtrade_flag_are_still_filtered_by_time(self):
        # 保守起見同時用時間邊界擋，即使simtrade旗標沒設對也不該漏網。
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 105.0, 1, 8, 50))
        self.assertEqual(hub.get_live_bars_1m("2330"), [])

    def test_after_hours_ticks_are_filtered_from_bars(self):
        # 13:30後(例如14:00-14:30盤後定價)不該被聚合成假的盤中5分K。
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 1, 14, 0))
        self.assertEqual(hub.get_live_bars_1m("2330"), [])

    def test_intraday_odd_lot_ticks_are_filtered_from_bars(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 100.0, 1, 10, 0, intraday_odd=True))
        self.assertEqual(hub.get_live_bars_1m("2330"), [])

    def test_pre_market_tick_does_not_contaminate_the_first_real_bar(self):
        # 這是實際回報的bug場景：盤前試撮tick若沒被擋掉，會被誤當成
        # 09:00-09:05這根「905基準」bar，讓intraday_kline_signals後續
        # 所有訊號都建立在錯誤的基準上。確認盤前試撮不會混進第一根
        # 真正的09:00分K。
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2330", 999.0, 100, 8, 50, simtrade=True))
        hub.on_stock_tick(tick("2330", 100.0, 1, 9, 0, 1))
        hub.on_stock_tick(tick("2330", 101.0, 1, 9, 0, 30))

        bars_1m = hub.get_live_bars_1m("2330")
        self.assertEqual(len(bars_1m), 1)
        self.assertEqual(bars_1m[0]["open"], 100.0)  # 不是盤前試撮的999.0
        self.assertEqual(bars_1m[0]["high"], 101.0)


def _ms(hour: int, minute: int, second: int = 0) -> int:
    return int(datetime(2026, 8, 7, hour, minute, second, tzinfo=TW_TZ).timestamp() * 1000)


class MarketDataHubBarFlushTests(unittest.TestCase):
    """冷門股整根 5 分 K 沒成交就等不到下一筆 tick：時間到了要由背景收尾（2026-10-20，老師 09:05 的 123 有燁興）。"""

    def test_thin_stock_bar_is_closed_by_time_and_not_duplicated(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2007", 7.28, 3, 9, 0, 1))
        hub.on_stock_tick(tick("2007", 7.02, 12, 9, 0, 40))
        self.assertEqual(hub.flush_due_stock_bars(_ms(9, 5, 2)), 0)   # 寬限時間內不收（晚到 tick 還來得及）
        self.assertEqual(hub.flush_due_stock_bars(_ms(9, 5, 10)), 1)
        bars = hub.get_live_bars("2007")
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["high"], 7.28)
        self.assertEqual(bars[0]["close"], 7.02)
        self.assertEqual(hub.get_hub_status()["total_bars_flushed"], 1)
        self.assertEqual(hub.flush_due_stock_bars(_ms(9, 6, 0)), 0)   # 同一根不會收第二次

    def test_late_tick_after_flush_is_ignored_and_next_bar_starts_clean(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2007", 7.10, 3, 9, 0, 1))
        hub.flush_due_stock_bars(_ms(9, 5, 10))
        hub.on_stock_tick(tick("2007", 6.90, 5, 9, 4, 59))             # 屬於已收尾那根的晚到 tick
        bars = hub.get_live_bars("2007")
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["close"], 7.10)
        hub.on_stock_tick(tick("2007", 7.00, 2, 9, 10, 3))             # 下一根：不能把 09:00 那根再收一次
        bars = hub.get_live_bars("2007")
        self.assertEqual([b["ts"] for b in bars], sorted({b["ts"] for b in bars}))
        self.assertEqual(len(bars), 2)
        self.assertEqual(hub.get_hub_status()["total_bars_completed"], 1)

    def test_flush_hands_bar_to_kline_signal_monitor_once(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("2007", 7.28, 3, 9, 0, 1))
        calls = []

        class FakeMonitor:
            def on_bar_completed(self, code, bar):
                calls.append((code, bar["ts"]))
                return []

        with patch("intraday_kline_signals.get_intraday_kline_signal_monitor", lambda: FakeMonitor()), \
                patch("stock_groups.industry_group_codes", lambda: {"2007"}):
            hub.flush_due_stock_bars(_ms(9, 5, 10))
            hub.flush_due_stock_bars(_ms(9, 5, 20))
            hub.on_stock_tick(tick("2007", 7.0, 1, 9, 5, 30))      # 下一根開始，不會把 09:00 那根再送一次
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "2007")

    def test_bar_ending_after_regular_session_is_not_flushed(self):
        hub = MarketDataHub()
        hub.bars.on_tick("2007", 7.0, 1, _ms(13, 30, 5))               # 收盤試算那根（13:30 起）不在正式盤
        self.assertEqual(hub.flush_due_stock_bars(_ms(13, 40, 0)), 0)
        hub.bars.on_tick("2330", 100.0, 1, _ms(13, 25, 1))             # 最後一根正式盤（13:25～13:30）要收
        self.assertEqual(hub.flush_due_stock_bars(_ms(13, 40, 0)), 1)

    def test_start_bar_flusher_only_starts_once(self):
        hub = MarketDataHub()
        with patch("market_data_hub.threading.Thread") as thread_cls:
            self.assertTrue(hub.start_bar_flusher())
            self.assertFalse(hub.start_bar_flusher())
        thread_cls.assert_called_once()


class IoPartialFirstBarTests(unittest.TestCase):
    """2026-12-21 使用者（後端存內外盤）：重新部署後、盤中才訂閱的第一根 K 棒只收到後半段逐筆，內外盤會少算；
    Hub 要記下那根起點，落盤時標成不完整。開盤前就在收（有試撮）、或那筆就是當天第一筆成交的，第一根是完整的。"""

    def test_first_bar_after_mid_session_start_is_partial(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("9101", 50.0, 3, 10, 2, 35, tick_type=1))
        hub.on_stock_tick(tick("9101", 50.5, 2, 10, 3, 5, tick_type=2))
        self.assertEqual(hub.io_partial_bar_ts("9101", "1m"), _ms(10, 2))
        self.assertEqual(hub.io_partial_bar_ts("9101", "5m"), _ms(10, 0))
        self.assertIsNone(hub.io_partial_bar_ts("9101", "1d"))
        self.assertIsNone(hub.io_partial_bar_ts("9202", "5m"))            # 沒收過的股票
        # 給圖表的即時 K 棒照舊，沒有多出標記
        self.assertNotIn("io_partial", hub.get_live_bars("9101")[0])

    def test_ticks_seen_before_the_bar_make_the_first_bar_complete(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("9101", 50.0, 10, 8, 59, 50, simtrade=True))   # 開盤前試撮：那時就已經在收了
        hub.on_stock_tick(tick("9101", 50.0, 40, 9, 0, 0, tick_type=1))
        self.assertIsNone(hub.io_partial_bar_ts("9101", "1m"))
        self.assertIsNone(hub.io_partial_bar_ts("9101", "5m"))

    def test_first_trade_of_the_day_is_complete_even_without_earlier_ticks(self):
        hub = MarketDataHub()
        first = tick("9101", 50.0, 40, 9, 0, 0, tick_type=1)
        first["total_volume"] = 40                                        # 累計量＝這筆量：當天第一筆成交
        hub.on_stock_tick(first)
        self.assertIsNone(hub.io_partial_bar_ts("9101", "5m"))
        later = tick("9202", 30.0, 5, 9, 3, 0, tick_type=2)
        later["total_volume"] = 900                                       # 前面已經成交 895 張，沒收到
        hub.on_stock_tick(later)
        self.assertEqual(hub.io_partial_bar_ts("9202", "1m"), _ms(9, 3))
        self.assertEqual(hub.io_partial_bar_ts("9202", "5m"), _ms(9, 0))

    def test_only_the_first_bar_is_marked_and_minute_boundary_follows_first_seen(self):
        hub = MarketDataHub()
        hub.on_stock_tick(tick("9101", 50.0, 1, 10, 1, 30, simtrade=False, intraday_odd=True))   # 零股：不進 K 棒，但代表已經在收
        hub.on_stock_tick(tick("9101", 50.0, 3, 10, 2, 10, tick_type=1))
        hub.on_stock_tick(tick("9101", 50.2, 3, 10, 6, 0, tick_type=1))
        self.assertIsNone(hub.io_partial_bar_ts("9101", "1m"))            # 10:02 那根開始前就收到 10:01:30 的 tick
        self.assertEqual(hub.io_partial_bar_ts("9101", "5m"), _ms(10, 0))  # 10:00 那根開始後才收到第一筆


class DayRolloverRaceTests(unittest.TestCase):
    """換日清空只能清一次：兩條報價線同時收到當天第一筆時，後拿到鎖的那條不能把先收到的開盤那筆洗掉（2026-12-23）。"""

    def test_second_feed_does_not_wipe_first_opening_tick(self) -> None:
        import market_data_hub as module

        aggregator = module.BarAggregator()
        aggregator._trade_date = "2000-01-01"          # 還停在前一天
        real_lock, now_ms = aggregator._lock, int(module._now_tw().timestamp() * 1000)

        class OtherFeedFirst:
            """這條線已經判斷「要換日」、正在等鎖的時候，另一條線先換完日、也收進了開盤那筆。"""

            def __enter__(self):
                aggregator._lock = real_lock
                aggregator.on_tick("9101", 50.0, 7, now_ms)
                return real_lock.__enter__()

            def __exit__(self, *args):
                return real_lock.__exit__(*args)

        aggregator._lock = OtherFeedFirst()
        aggregator.on_tick("9102", 60.0, 3, now_ms)

        self.assertEqual({c: aggregator._current[c].volume for c in aggregator._current}, {"9101": 7, "9102": 3})
        self.assertEqual(aggregator._trade_date, module._now_tw().strftime("%Y-%m-%d"))


if __name__ == "__main__":
    unittest.main()
