"""台股休市日曆：中秋節（9/25）、教師節（9/28）休市，9/29 才是下一個交易日；大戶力沿用規則在假日整天都留。"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

import persistent_app
import trading_days as module

TW = timezone(timedelta(hours=8))


class TradingDayTests(unittest.TestCase):
    def test_holidays_and_weekends(self) -> None:
        self.assertTrue(module.is_trading_day("2026-09-24"))                       # 週四
        self.assertFalse(module.is_trading_day("2026-09-25"))                      # 中秋節
        self.assertFalse(module.is_trading_day("2026-09-26"))                      # 週六
        self.assertFalse(module.is_trading_day("2026-09-27"))                      # 週日
        self.assertFalse(module.is_trading_day("2026-09-28"))                      # 教師節
        self.assertTrue(module.is_trading_day("2026-09-29"))                       # 週二
        self.assertFalse(module.is_trading_day(datetime(2026, 9, 25, 10, 0, tzinfo=TW)))
        self.assertTrue(module.is_trading_day(date(2026, 9, 29)))
        self.assertFalse(module.is_trading_day("2026-02-12"))                      # 春節前無交易日
        self.assertFalse(module.is_trading_day("2026-10-23"))                      # 颱風假（全日停止交易）
        self.assertEqual(module.next_trading_day("2026-10-22"), date(2026, 10, 27))   # 10/23 颱風假、10/26 光復節補假

    def test_2027_matches_twse_schedule(self) -> None:
        # 證交所 116 年市場開休市日期：平日休市 19 天（週末本來就不開盤，不列）
        official = {
            "2027-01-01", "2027-02-02", "2027-02-03", "2027-02-04", "2027-02-05", "2027-02-08",
            "2027-02-09", "2027-02-10", "2027-03-01", "2027-04-05", "2027-04-06", "2027-04-30",
            "2027-06-09", "2027-09-15", "2027-09-28", "2027-10-11", "2027-10-25", "2027-12-24", "2027-12-31",
        }
        day, closed = date(2027, 1, 1), set()
        while day.year == 2027:
            if day.weekday() < 5 and not module.is_trading_day(day):
                closed.add(day.isoformat())
            day += timedelta(days=1)
        self.assertEqual(closed, official)
        self.assertEqual(module.next_trading_day("2026-12-31"), date(2027, 1, 4))     # 國曆新年開始交易日
        self.assertEqual(module.next_trading_day("2027-02-01"), date(2027, 2, 11))    # 封關 2/1、開紅盤 2/11
        self.assertEqual(module.previous_trading_day("2027-02-11"), date(2027, 2, 1))
        self.assertEqual(module.next_trading_day("2027-04-29"), date(2027, 5, 3))     # 勞動節補假 4/30
        self.assertEqual(module.next_trading_day("2027-12-23"), date(2027, 12, 27))   # 行憲紀念日補假 12/24
        self.assertEqual(module.previous_trading_day("2028-01-03"), date(2027, 12, 30))   # 12/31 補 2028 元旦

    def test_previous_and_next_trading_day(self) -> None:
        self.assertEqual(module.previous_trading_day("2026-09-29"), date(2026, 9, 24))
        self.assertEqual(module.next_trading_day("2026-09-24"), date(2026, 9, 29))
        self.assertEqual(module.next_trading_day(datetime(2026, 9, 25, 0, 30, tzinfo=TW)), date(2026, 9, 29))

    def test_ranking_hold_rule_keeps_previous_day_through_holidays(self) -> None:
        hold = persistent_app._should_hold_previous_ranking
        self.assertTrue(hold(datetime(2026, 9, 25, 10, 0, tzinfo=TW)))    # 中秋節整天沿用
        self.assertTrue(hold(datetime(2026, 9, 28, 12, 0, tzinfo=TW)))    # 教師節整天沿用
        self.assertTrue(hold(datetime(2026, 9, 29, 8, 30, tzinfo=TW)))    # 交易日 08:45 前沿用
        self.assertFalse(hold(datetime(2026, 9, 29, 8, 45, tzinfo=TW)))   # 08:45 起等開盤


if __name__ == "__main__":
    unittest.main()
