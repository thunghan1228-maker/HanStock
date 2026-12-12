"""最小阻力線・日線盤中提醒（mrl_daily_live.py）：規則跟網頁原本的 mrlDailyEvents 一樣，只是搬到後端算、存起來。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import database
import mrl_daily_live as md
from database import initialize_database
from otc_index import TW_TZ


def _row(**kw):
    """選股模型 mrl.live 那一列（欄位順序照 liveCols）。預設：空手、盤整、昨收 99、上方提醒線 100、下方 95。"""
    base = {"pos": 0, "state": "x", "prevClose": 99.0, "keyUp": 110.0, "keyDn": 90.0, "ema": None, "atr": None, "slope": 0.0, "stop": None,
            "emaBack": None, "above": None, "below": None, "watchUp": 100.0, "watchDn": 95.0, "volAvg20": 1000.0}
    base.update(kw)
    return [base[c] for c in md.COLS]


def _q(price, high=None, low=None, volume=10):
    return {"price": price, "high": high if high is not None else price, "low": low if low is not None else price, "volume": volume}


def kinds(row, quote, seen=()):
    return [k for k, _ref in md.daily_events(row, quote, set(seen))]


class DailyEventRuleTests(unittest.TestCase):
    def test_touching_the_upper_watch_line_without_closing_above_is_a_touch(self):
        self.assertEqual(kinds(_row(), _q(99.5, high=100.2, low=98)), ["HU"])
        self.assertEqual(kinds(_row(), _q(99.5, high=99.8, low=98)), [])

    def test_price_equal_to_the_line_counts_as_crossing(self):
        self.assertEqual(kinds(_row(), _q(100, high=100.2, low=98)), ["KU"])
        self.assertEqual(kinds(_row(), _q(95, high=99, low=95)), ["KD"])

    def test_falling_back_after_crossing_today_is_a_fake_breakout(self):
        self.assertEqual(kinds(_row(), _q(99.5, high=100.2, low=98), seen={"KU"}), ["FU"])
        self.assertEqual(kinds(_row(), _q(96, high=97, low=94.5), seen={"KD"}), ["FD"])

    def test_touching_the_lower_line_and_once_a_day_only(self):
        self.assertEqual(kinds(_row(), _q(96, high=99.8, low=94.9)), ["HD"])
        self.assertEqual(kinds(_row(), _q(96, high=99.8, low=94.9), seen={"HD"}), [])

    def test_long_entry_when_bullish_and_price_breaks_the_key(self):
        row = _row(state="b", prevClose=109.0)
        self.assertEqual(md.daily_events(row, _q(111), set()), [("LE", 110.0)])

    def test_short_entry_needs_twice_the_twenty_day_average_volume(self):
        row = _row(state="d", prevClose=91.0, watchDn=None)
        self.assertEqual(kinds(row, _q(89, volume=1500)), [])          # 量不夠：不是空單進場
        self.assertEqual(kinds(row, _q(89, volume=2000)), ["SE"])      # 量 ≥ 均量 2 倍

    def test_long_position_exits_on_the_stop_or_below_the_average(self):
        row = _row(pos=1, ema=100.0, atr=2.0, stop=97.0)
        self.assertEqual(md.daily_events(row, _q(96.5), set()), [("LX", 97.0)])
        row2 = _row(pos=1, ema=100.0, atr=2.0, stop=None)
        got = md.daily_events(row2, _q(99.0), set())
        self.assertEqual([k for k, _ in got], ["LX"])                  # 均線 100 − 0.25 ATR ≈ 99.5 以下

    def test_trend_flip_to_bullish_is_reported_once(self):
        # 今天收盤的均線拿現價算：斜率夠陡、連續第 3 根收在均線上 → 轉成偏多
        row = _row(state="w", ema=100.0, atr=1.0, emaBack=99.0, above=2, below=0, watchUp=None, watchDn=None)
        self.assertEqual(kinds(row, _q(105)), ["TB"])
        self.assertEqual(kinds(row, _q(105), seen={"TB"}), [])

    def test_no_price_no_events(self):
        self.assertEqual(md.daily_events(_row(), {"price": None}, set()), [])


class DailyRunTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        md._table_ready = False

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_run_saves_once_per_stock_kind_and_day_and_the_api_shape_matches_five_minute_signals(self):
        mrl = {"asOf": "2026-12-07", "params": {}, "live": {"2330": _row(), "2317": _row(prevClose=96.0)}}
        now = datetime(2026, 12, 8, 10, 0, tzinfo=TW_TZ)
        quotes = lambda codes, day: {"2330": _q(99.5, high=100.3, low=98), "2317": _q(94.8, high=96, low=94.5)}
        with patch("mrl_intraday._db_name", lambda code: {"2330": "台積電", "2317": "鴻海"}.get(code, "")):
            first = md.run_once(now, quotes=quotes, mrl=mrl)
            again = md.run_once(now, quotes=quotes, mrl=mrl)
            saved = md.load_signals("2026-12-08")
        self.assertEqual(sorted((r["code"], r["kind"]) for r in first), [("2317", "KD"), ("2330", "HU")])
        self.assertEqual(again, [])                                      # 同一天同一種不再記
        self.assertEqual({(s["code"], s["kind"], s["name"], s["key"]) for s in saved}, {("2330", "HU", "台積電", 100.0), ("2317", "KD", "鴻海", 95.0)})
        self.assertEqual(set(saved[0]), {"code", "kind", "label", "barTs", "price", "ema", "key", "name", "groupName"})

    def test_fake_breakout_uses_what_was_saved_earlier_today(self):
        mrl = {"asOf": "2026-12-07", "params": {}, "live": {"2330": _row()}}
        with patch("mrl_intraday._db_name", lambda code: ""):
            md.run_once(datetime(2026, 12, 8, 9, 30, tzinfo=TW_TZ), quotes=lambda c, d: {"2330": _q(100.5, high=100.5)}, mrl=mrl)
            later = md.run_once(datetime(2026, 12, 8, 10, 30, tzinfo=TW_TZ), quotes=lambda c, d: {"2330": _q(99.0, high=100.5)}, mrl=mrl)
        self.assertEqual([r["kind"] for r in later], ["FU"])

    def test_nothing_runs_once_the_models_were_recomputed_for_today(self):
        mrl = {"asOf": "2026-12-08", "params": {}, "live": {"2330": _row()}}
        self.assertEqual(md.run_once(datetime(2026, 12, 8, 13, 40, tzinfo=TW_TZ), quotes=lambda c, d: {"2330": _q(100)}, mrl=mrl), [])

    def test_streamed_ticks_are_used_first_and_snapshots_only_for_the_rest(self):
        day = "2026-12-08"
        ticks = {"2330": {"close": 1000.0, "high": 1010.0, "low": 990.0, "total_volume": 5000, "quote_age_seconds": 3, "tick_time": day + "T10:00:00"},
                 "2454": {"close": 1200.0, "open": 1190.0, "high": 1210.0, "low": 1180.0, "price_chg": 15.0, "total_volume": 800, "quote_age_seconds": 3,
                          "tick_time": day + "T10:00:00"},   # 有漲跌：參考價＝現價−漲跌（翻轉直線認除權息日用）
                 "2317": {"close": 200.0, "high": 201.0, "low": 199.0, "total_volume": 10, "quote_age_seconds": 3, "tick_time": "2026-12-07T13:30:00"},   # 昨天的：不算
                 "1101": None}

        class FakeService:
            def get_stock_quotes(self, codes):
                return {c: ticks.get(c) for c in codes}

        asked = {}

        def fake_snapshots(codes, d):
            asked["codes"] = list(codes)
            return {c: _q(50.0) for c in codes}

        with patch("quote_service.get_quote_service", lambda: FakeService()), patch.object(md, "_snapshot_quotes", fake_snapshots):
            got = md.live_quotes(["1101", "2317", "2330", "2454"], day)
        self.assertEqual(asked["codes"], ["1101", "2317"])
        self.assertEqual((got["2454"]["open"], got["2454"]["ref"]), (1190.0, 1185.0))
        self.assertEqual(got["2330"], {"price": 1000.0, "high": 1010.0, "low": 990.0, "volume": 5000, "open": 1000.0, "ref": None})
        self.assertEqual(got["2317"]["price"], 50.0)


if __name__ == "__main__":
    unittest.main()
