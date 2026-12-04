from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import database
import pick_lists as pl
import stock_models as sm
from test_pick_lists import FLAT, after_signal, mk

DAY = "2026-01-05"                              # 週一；after_signal() 的訊號日
EVENING = datetime(2026, 1, 5, 20, 0)
NEXT_MORNING = datetime(2026, 1, 6, 9, 0)


def pick(s: sm.StockSeries, rank: int, *, side: str = "long", why: dict | None = None) -> dict:
    """run_backtest() 給的一檔名單（最後一天的：還在等隔天開盤）。"""
    trade = pl.simulate_long(s, 0) if side == "long" else pl.simulate_short(s, 0)
    return {"code": s.code, "rank": rank, "i": 0, "why": why or {"note": s.code}, "trade": trade}


class FrozenTests(unittest.TestCase):
    # 2026-12-04 是週五
    def test_same_evening_is_not_frozen(self) -> None:
        self.assertFalse(pl.frozen("2026-12-04", datetime(2026, 12, 4, 20, 0)))

    def test_weekend_is_not_frozen(self) -> None:
        self.assertFalse(pl.frozen("2026-12-04", datetime(2026, 12, 6, 23, 0)))

    def test_next_weekday_before_0830_is_not_frozen(self) -> None:
        self.assertFalse(pl.frozen("2026-12-04", datetime(2026, 12, 7, 8, 29)))

    def test_next_weekday_0830_is_frozen(self) -> None:
        self.assertTrue(pl.frozen("2026-12-04", datetime(2026, 12, 7, 8, 30)))

    def test_later_days_are_frozen(self) -> None:
        self.assertTrue(pl.frozen("2026-12-04", datetime(2026, 12, 9, 7, 0)))

    def test_midweek_list_freezes_the_next_morning(self) -> None:
        self.assertFalse(pl.frozen("2026-12-02", datetime(2026, 12, 2, 23, 59)))
        self.assertTrue(pl.frozen("2026-12-03", datetime(2026, 12, 4, 8, 30)))

    def test_aware_datetime_is_read_as_taipei_time(self) -> None:
        self.assertFalse(pl.frozen("2026-12-04", datetime(2026, 12, 7, 0, 29, tzinfo=timezone.utc)))    # 台北 08:29
        self.assertTrue(pl.frozen("2026-12-04", datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)))     # 台北 08:30


class LogTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def only_row(self, side: str = "long") -> dict:
        rows = pl.logged_picks(DAY, side)
        self.assertEqual(len(rows), 1)
        return rows[0]


class RecordTests(LogTestCase):
    def test_record_replaces_the_list_until_it_is_frozen(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        self.assertTrue(pl.record(DAY, "long", [pick(a, 1)], {"1001": "甲"}, EVENING))
        self.assertTrue(pl.record(DAY, "long", [pick(b, 1)], {"1002": "乙"}, EVENING))
        self.assertEqual([(r["code"], r["name"], r["rank"], r["status"]) for r in pl.logged_picks(DAY, "long")], [("1002", "乙", 1, "pending")])
        self.assertFalse(pl.record(DAY, "long", [pick(a, 1)], {"1001": "甲"}, NEXT_MORNING))
        self.assertEqual([r["code"] for r in pl.logged_picks(DAY, "long")], ["1002"])

    def test_recording_an_empty_list_clears_that_side_only(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        pl.record(DAY, "long", [pick(a, 1)], {}, EVENING)
        pl.record(DAY, "short", [pick(b, 1, side="short")], {}, EVENING)
        self.assertTrue(pl.record(DAY, "long", [], {}, EVENING))
        self.assertEqual(pl.logged_picks(DAY, "long"), [])
        self.assertEqual([(r["code"], r["name"]) for r in pl.logged_picks(DAY, "short")], [("1002", "1002")])   # 沒有名稱就用代號

    def test_other_days_are_left_alone(self) -> None:
        a = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(a, 1)], {}, EVENING)
        pl.record("2026-01-06", "long", [pick(a, 1)], {}, datetime(2026, 1, 6, 20, 0))
        pl.record("2026-01-06", "long", [], {}, datetime(2026, 1, 6, 21, 0))
        self.assertEqual([r["code"] for r in pl.logged_picks(DAY, "long")], ["1001"])

    def test_rows_come_back_in_rank_order_with_their_reasons(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        pl.record(DAY, "long", [pick(b, 2), pick(a, 1, why={"group": "AI 伺服器", "gain20": 30.0})], {}, EVENING)
        rows = pl.logged_picks(DAY, "long")
        self.assertEqual([(r["code"], r["rank"]) for r in rows], [("1001", 1), ("1002", 2)])
        self.assertEqual(rows[0], {"signal": DAY, "side": "long", "code": "1001", "name": "1001", "rank": 1,
                                   "why": {"group": "AI 伺服器", "gain20": 30.0}, "status": "pending", "reason": None,
                                   "entryDate": None, "entry": None, "exitDate": None, "exit": None, "ret": None, "days": None,
                                   "loggedAt": "2026-01-05T20:00:00"})

    def test_logged_time_is_taipei_wall_clock(self) -> None:
        a = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(a, 1)], {}, datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(self.only_row()["loggedAt"], "2026-01-05T20:00:00")

    def test_log_rows_are_newest_first_and_can_be_limited(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        pl.record(DAY, "long", [pick(a, 1), pick(b, 2)], {}, EVENING)
        pl.record("2026-01-06", "short", [pick(a, 1, side="short")], {}, datetime(2026, 1, 6, 20, 0))
        self.assertEqual([(r["signal"], r["side"], r["code"]) for r in pl.log_rows()],
                         [("2026-01-06", "short", "1001"), (DAY, "long", "1001"), (DAY, "long", "1002")])
        self.assertEqual(len(pl.log_rows(limit=1)), 1)
        self.assertEqual(len(pl.log_rows(limit=None)), 3)


class SettleTests(LogTestCase):
    def test_long_row_goes_from_pending_to_open_to_closed(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(s0, 1)], {}, EVENING)
        self.assertEqual(pl.settle({"1001": s0}), 0)                           # 隔天的 K 還沒有
        self.assertEqual(self.only_row()["status"], "pending")
        self.assertEqual(pl.settle({"1001": after_signal(FLAT, FLAT, code="1001")[0]}), 1)
        r = self.only_row()
        self.assertEqual((r["status"], r["reason"], r["entryDate"], r["entry"], r["exitDate"], r["exit"], r["ret"], r["days"]),
                         ("open", None, "2026-01-06", 100.0, "2026-01-07", 100.0, -0.38, 2))
        self.assertEqual(pl.settle({"1001": after_signal(FLAT, FLAT, (100.0, 111.0, 99.0, 105.0), code="1001")[0]}), 1)
        r = self.only_row()
        self.assertEqual((r["status"], r["reason"], r["exitDate"], r["exit"], r["ret"], r["days"]), ("closed", "target", "2026-01-08", 110.0, 9.62, 3))

    def test_short_row_is_settled_with_the_day_trade_rule(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, "short", [pick(s0, 1, side="short")], {}, EVENING)
        self.assertEqual(pl.settle({"1001": after_signal((100.0, 101.0, 96.0, 97.0), code="1001")[0]}), 1)
        r = self.only_row("short")
        self.assertEqual((r["status"], r["reason"], r["entry"], r["exit"], r["ret"], r["days"]), ("closed", "close", 100.0, 97.0, 2.77, 1))

    def test_limit_up_open_is_marked_as_not_bought(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(s0, 1)], {}, EVENING)
        pl.settle({"1001": after_signal((109.5, 110.0, 109.5, 110.0), code="1001")[0]})
        r = self.only_row()
        self.assertEqual((r["status"], r["reason"], r["entryDate"], r["entry"], r["ret"]), ("skipped", "limitUp", "2026-01-06", None, None))

    def test_finished_rows_never_change(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(s0, 1)], {}, EVENING)
        pl.settle({"1001": after_signal((100.0, 111.0, 99.0, 105.0), code="1001")[0]})
        before = self.only_row()
        self.assertEqual(before["status"], "closed")
        # 日K 後來被改成會停損的樣子（例如資料修正）：已經結束的那一筆不跟著改
        self.assertEqual(pl.settle({"1001": after_signal((100.0, 101.0, 80.0, 85.0), code="1001")[0]}), 0)
        self.assertEqual(self.only_row(), before)

    def test_not_bought_rows_never_change(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(s0, 1)], {}, EVENING)
        pl.settle({"1001": after_signal((109.5, 110.0, 109.5, 110.0), code="1001")[0]})
        self.assertEqual(pl.settle({"1001": after_signal(FLAT, code="1001")[0]}), 0)
        self.assertEqual(self.only_row()["status"], "skipped")

    def test_rows_without_a_matching_series_or_bar_are_left_waiting(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(s0, 1)], {}, EVENING)
        self.assertEqual(pl.settle({}), 0)
        later = mk([100.0] * 5, code="1001", start=date(2026, 1, 6))          # 這檔的日K 裡沒有名單那天
        self.assertEqual(pl.settle({"1001": later}), 0)
        self.assertEqual(self.only_row()["status"], "pending")

    def test_a_pick_with_no_bars_for_5_market_days_is_given_up(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, "long", [pick(s0, 1)], {}, EVENING)
        market_days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12"]
        self.assertEqual(pl.settle({"1001": s0}, market_days[:5]), 0)          # 名單後只過了 4 個交易日：再等
        self.assertEqual(pl.settle({"1001": s0}, market_days), 1)
        r = self.only_row()
        self.assertEqual((r["status"], r["reason"], r["ret"]), ("skipped", "noBar", None))


if __name__ == "__main__":
    unittest.main()
