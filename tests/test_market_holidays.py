"""平日的休市日（2026-12-25 週五）：不能當成交易日去補資料、清名單。"""

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
import daytrade_flow
import fund_umbrella
import futures_bar_bootstrap as fut
import futures_chips
import gap_vwap_backfill_collector as gap
import history_sources
import homework_snapshots
import intraday_kline_signals as kline
import kline_signal_backfill_collector as correction
import main_force_backfill_jobs as jobs
import main_force_flip_backfill_collector as flip
import stock_bar_bootstrap as boot
import stock_futures_service
import stock_futures_snapshot_policy as policy
import stock_history_service
import trend_high

TW = timezone(timedelta(hours=8))


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TW)


def ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


class HolidayTests(unittest.TestCase):
    def test_after_close_correction_does_not_run(self):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.when

        for when, want in ((at(25, 14), "not_trading_day"), (at(26, 14), "not_trading_day"), (at(24, 13), "before_settlement")):
            Clock.when = when
            with patch.object(correction, "datetime", Clock), patch.object(correction, "start_kline_signal_backfill_today") as start:
                self.assertEqual(correction.collect_once()["skipped"], want)
                start.assert_not_called()

    def test_kill12_list_of_the_last_trading_day_survives(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(database, "DATABASE_PATH", Path(folder) / "t.db"):
            database.initialize_database()
            kline._k12_last_save.update({"sig": None, "at": 0.0})
            thursday = {"tradeDate": "2026-12-24", "tracked": 500, "lastBarTs": 1, "items": [{"code": "9101"}]}
            self.assertTrue(kline.save_k12_snapshot(thursday))
            kline._k12_last_save.update({"sig": None, "at": 0.0})
            self.assertFalse(kline.save_k12_snapshot({"tradeDate": "2026-12-25", "tracked": 246, "lastBarTs": None, "items": []}))
            with database.get_connection() as connection:                                 # 以前已經存進去的那份空的也不算
                connection.execute("INSERT INTO kill12_snapshot VALUES ('2026-12-25', '{\"tradeDate\": \"2026-12-25\", \"items\": []}', 'x')")
            self.assertEqual(kline.load_k12_snapshot(), thursday)

            class Empty:
                def k12_snapshot(self):
                    return {"status": "ok", "tradeDate": None, "lastBarTs": None, "tracked": 0, "items": []}
            self.assertEqual(kline.k12_snapshot_with_backup(Empty()), {**thursday, "restored": True})

            class Holiday:                                                                 # 休市日手動重算過：引擎停在休市日、名單是空的
                def k12_snapshot(self):
                    return {"status": "ok", "tradeDate": "2026-12-25", "lastBarTs": None, "tracked": 246, "items": []}
            self.assertEqual(kline.k12_snapshot_with_backup(Holiday()), {**thursday, "restored": True})
        self.assertEqual(kline.start_kline_signal_backfill_today("2026-12-25"), {"started": False, "reason": "not_trading_day"})

    def test_backfills_go_to_the_real_trading_day(self):
        for module in (flip, gap):
            with patch.object(module, "backfill_done", return_value=False):
                self.assertEqual(module.pending_trade_dates(at(25, 14)), [])
                self.assertEqual(module.pending_trade_dates(at(25, 8)), ["2026-12-24"])
                self.assertEqual(module.pending_trade_dates(at(28, 8)), ["2026-12-24"])      # 週一早上補的是週四，不是休市的週五
                self.assertEqual(module.pending_trade_dates(at(24, 14)), ["2026-12-24"])
        self.assertEqual(jobs._recent_trading_days(3, at(28, 15).timestamp()), ["2026-12-24", "2026-12-23", "2026-12-22"])
        self.assertEqual(history_sources.finmind_request_days("2026-12-23", "2026-12-28", 9), ["2026-12-23", "2026-12-24", "2026-12-28"])
        self.assertEqual((history_sources._is_market_day("2026-12-25"), history_sources._is_market_day("2026-12-24")), (False, True))

    def test_history_cache_and_homework_records(self):
        self.assertTrue(stock_history_service._is_settled(ms(at(25, 10))))                      # 休市日早上抓的整天都能用，13:35 不用再抓一次
        self.assertFalse(stock_history_service._is_settled(ms(at(24, 10))))
        with self.assertRaisesRegex(ValueError, "休市"):
            homework_snapshots.save_snapshot({"date": "2026-12-25", "slot": "10:00"}, now=at(25, 10))

    def test_charts_show_the_last_session(self):
        self.assertEqual(boot._latest_weekday_trade_date(ms(at(25, 10))), "2026-12-24")
        self.assertFalse(boot._in_live_stock_session(ms(at(25, 10))))
        self.assertTrue(boot._in_live_stock_session(ms(at(24, 10))))
        window = fut._day_only_session_window(ms(at(25, 10)))
        self.assertEqual((window.start_ms, window.end_ms), (ms(at(24, 8, 45)), ms(at(24, 13, 45))))
        for when in (at(25, 3), at(25, 10), at(25, 20), at(27, 12), at(28, 7)):             # 週四晚上那一盤開到週五 05:00
            window = fut._stock_night_session_window(ms(when))
            self.assertEqual((window.start_ms, window.end_ms), (ms(at(24, 17, 25)), ms(at(25, 5))), when)
        self.assertEqual(fut._stock_night_session_window(ms(at(28, 10))).start_ms, ms(at(28, 8, 45)))
        self.assertFalse(stock_futures_service.is_stock_futures_day_session(at(25, 10)))
        self.assertEqual(policy._recent_session_fallback(at(25, 10)).date(), date(2026, 12, 24))
        self.assertEqual(daytrade_flow.latest_completed_trade_date(at(25, 15)), "2026-12-24")
        self.assertEqual(daytrade_flow.latest_completed_trade_date(at(28, 10)), "2026-12-24")

    def test_free_sources_are_not_asked_again_and_again(self):
        self.assertFalse(fund_umbrella.due(at(25, 16), "2026-12-24T22:00:00", "2026-12-24"))
        self.assertTrue(fund_umbrella.due(at(28, 16), "2026-12-24T22:00:00", "2026-12-24"))
        self.assertFalse(futures_chips.due(at(25, 18), "2026-12-24T20:41:00"))
        self.assertTrue(futures_chips.due(at(28, 18), "2026-12-24T20:41:00"))

    def test_tomorrow_means_the_next_trading_day(self):
        self.assertEqual(trend_high.next_trading_day("2026-12-24").isoformat(), "2026-12-28")


if __name__ == "__main__":
    unittest.main()
