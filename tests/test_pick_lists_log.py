from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import fund_umbrella
import margin_balance
import disposition_jail
import persistent_app
import pick_list_flags
import pick_lists as pl
import stock_models as sm
from test_pick_lists import FLAT, after_signal, long_base, mk, short_base, weekdays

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

    def test_market_holiday_is_not_frozen(self) -> None:
        # 2026-12-25（五）休市：12/24 的名單到 12/28（一）開盤前才定案；元旦、農曆年連假也一樣
        self.assertFalse(pl.frozen("2026-12-24", datetime(2026, 12, 25, 9, 0)))
        self.assertFalse(pl.frozen("2026-12-24", datetime(2026, 12, 28, 8, 29)))
        self.assertTrue(pl.frozen("2026-12-24", datetime(2026, 12, 28, 8, 30)))
        self.assertEqual(pl.freeze_time("2026-12-31"), datetime(2027, 1, 4, 8, 30))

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
        self.assertTrue(pl.record(DAY, {"long": [pick(a, 1)]}, {"1001": "甲"}, EVENING))
        self.assertTrue(pl.record(DAY, {"long": [pick(b, 1)]}, {"1002": "乙"}, EVENING))
        self.assertEqual([(r["code"], r["name"], r["rank"], r["status"]) for r in pl.logged_picks(DAY, "long")], [("1002", "乙", 1, "pending")])
        self.assertFalse(pl.record(DAY, {"long": [pick(a, 1)]}, {"1001": "甲"}, NEXT_MORNING))
        self.assertEqual([r["code"] for r in pl.logged_picks(DAY, "long")], ["1002"])

    def test_recording_an_empty_list_clears_that_side_only(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        pl.record(DAY, {"long": [pick(a, 1)]}, {}, EVENING)
        pl.record(DAY, {"short": [pick(b, 1, side="short")]}, {}, EVENING)
        self.assertTrue(pl.record(DAY, {"long": []}, {}, EVENING))
        self.assertEqual(pl.logged_picks(DAY, "long"), [])
        self.assertEqual([(r["code"], r["name"]) for r in pl.logged_picks(DAY, "short")], [("1002", "1002")])   # 沒有名稱就用代號

    def test_other_days_are_left_alone(self) -> None:
        a = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(a, 1)]}, {}, EVENING)
        pl.record("2026-01-06", {"long": [pick(a, 1)]}, {}, datetime(2026, 1, 6, 20, 0))
        pl.record("2026-01-06", {"long": []}, {}, datetime(2026, 1, 6, 21, 0))
        self.assertEqual([r["code"] for r in pl.logged_picks(DAY, "long")], ["1001"])

    def test_rows_come_back_in_rank_order_with_their_reasons(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        pl.record(DAY, {"long": [pick(b, 2), pick(a, 1, why={"group": "AI 伺服器", "gain20": 30.0})]}, {}, EVENING)
        rows = pl.logged_picks(DAY, "long")
        self.assertEqual([(r["code"], r["rank"]) for r in rows], [("1001", 1), ("1002", 2)])
        self.assertEqual(rows[0], {"signal": DAY, "side": "long", "code": "1001", "name": "1001", "rank": 1,
                                   "why": {"group": "AI 伺服器", "gain20": 30.0}, "status": "pending", "reason": None,
                                   "entryDate": None, "entry": None, "exitDate": None, "exit": None, "ret": None, "days": None,
                                   "loggedAt": "2026-01-05T20:00:00"})

    def test_logged_time_is_taipei_wall_clock(self) -> None:
        a = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(a, 1)]}, {}, datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(self.only_row()["loggedAt"], "2026-01-05T20:00:00")

    def test_log_rows_are_newest_first_and_can_be_limited(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        pl.record(DAY, {"long": [pick(a, 1), pick(b, 2)]}, {}, EVENING)
        pl.record("2026-01-06", {"short": [pick(a, 1, side="short")]}, {}, datetime(2026, 1, 6, 20, 0))
        self.assertEqual([(r["signal"], r["side"], r["code"]) for r in pl.log_rows()],
                         [("2026-01-06", "short", "1001"), (DAY, "long", "1001"), (DAY, "long", "1002")])
        self.assertEqual(len(pl.log_rows(limit=1)), 1)
        self.assertEqual(len(pl.log_rows(limit=None)), 3)

    def test_both_sides_are_written_together_or_not_at_all(self) -> None:
        a, b = after_signal(code="1001")[0], after_signal(code="1002")[0]
        pl.record(DAY, {"long": [pick(a, 1)], "short": []}, {}, EVENING)
        broken = pick(b, 1, side="short")
        del broken["trade"]                                                    # 做空那一邊寫到一半出錯
        with self.assertRaises(KeyError):
            pl.record(DAY, {"long": [pick(b, 1)], "short": [broken]}, {}, EVENING)
        self.assertEqual([r["code"] for r in pl.logged_picks(DAY, "long")], ["1001"])   # 做多那一邊也不能先換掉


class SettleTests(LogTestCase):
    def test_long_row_goes_from_pending_to_open_to_closed(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(s0, 1)]}, {}, EVENING)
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
        pl.record(DAY, {"short": [pick(s0, 1, side="short")]}, {}, EVENING)
        self.assertEqual(pl.settle({"1001": after_signal((100.0, 101.0, 96.0, 97.0), code="1001")[0]}), 1)
        r = self.only_row("short")
        self.assertEqual((r["status"], r["reason"], r["entry"], r["exit"], r["ret"], r["days"]), ("closed", "close", 100.0, 97.0, 2.77, 1))

    # ---- 2026-12-05 使用者：做空名單裡「不能當沖／處置中」的直接拿掉；實盤成績也不算它 ----
    SHORT_DAY = (100.0, 101.0, 96.0, 97.0)                                     # 隔天：開 100、收 97，當沖會賺

    def record_short(self) -> None:
        s0 = after_signal(code="1001")[0]
        l0 = after_signal(code="2002")[0]
        pl.record(DAY, {"long": [pick(l0, 1)], "short": [pick(s0, 1, side="short")]}, {}, EVENING)

    def test_short_row_that_could_not_be_day_traded_is_marked_not_done(self) -> None:
        self.record_short()
        asked = []

        def blocked(list_date: str, code: str) -> str | None:
            asked.append((list_date, code))
            return "disposition"

        bars = {"1001": after_signal(self.SHORT_DAY, code="1001")[0], "2002": after_signal(FLAT, code="2002")[0]}
        self.assertEqual(pl.settle(bars, blocked=blocked), 2)
        r = self.only_row("short")
        self.assertEqual((r["status"], r["reason"], r["entryDate"], r["entry"], r["exitDate"], r["exit"], r["ret"], r["days"]),
                         ("skipped", "noDayTrade", "2026-01-06", None, None, None, None, None))
        self.assertEqual(asked, [(DAY, "1001")])                                 # 做多的不用問
        self.assertEqual(self.only_row("long")["status"], "open")
        self.assertEqual(pl.summarize(pl.log_rows())["trades"], 0)               # 不算成績

    def test_short_row_is_only_judged_once_its_day_is_in(self) -> None:
        self.record_short()
        asked = []
        self.assertEqual(pl.settle({"1001": after_signal(code="1001")[0]}, blocked=lambda d, c: asked.append(c)), 0)
        self.assertEqual((asked, self.only_row("short")["status"]), ([], "pending"))

    def test_tradable_short_is_settled_as_before(self) -> None:
        self.record_short()
        pl.settle({"1001": after_signal(self.SHORT_DAY, code="1001")[0]}, blocked=lambda d, c: None)
        r = self.only_row("short")
        self.assertEqual((r["status"], r["reason"], r["ret"]), ("closed", "close", 2.77))

    def test_a_failing_check_does_not_stop_the_settlement(self) -> None:
        self.record_short()

        def boom(_d: str, _c: str) -> str | None:
            raise RuntimeError("database is locked")

        with self.assertLogs(pl.logger, level="ERROR"):
            self.assertEqual(pl.settle({"1001": after_signal(self.SHORT_DAY, code="1001")[0]}, blocked=boom), 1)
        self.assertEqual(self.only_row("short")["status"], "closed")             # 查不到就照原本的算（跟改版前一樣）

    def test_by_default_the_check_reads_the_announcements(self) -> None:
        self.record_short()
        disposition_jail.save_punishes([{"code": "1001", "start": "2026-01-06", "end": "2026-01-16", "market": "TSE", "name": "甲", "announce": DAY,
                                         "condition": "", "measure": "", "days": 9, "minutes": 5, "content": ""}])
        with patch.object(pick_list_flags, "peek_trading_eligibility", lambda _c: None), patch.object(pick_list_flags, "get_disposition_map", dict), \
                patch.object(pick_list_flags, "get_upcoming_map", dict):
            pl.settle({"1001": after_signal(self.SHORT_DAY, code="1001")[0]})
        self.assertEqual(self.only_row("short")["reason"], "noDayTrade")

    def test_limit_up_open_is_marked_as_not_bought(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(s0, 1)]}, {}, EVENING)
        pl.settle({"1001": after_signal((109.5, 110.0, 109.5, 110.0), code="1001")[0]})
        r = self.only_row()
        self.assertEqual((r["status"], r["reason"], r["entryDate"], r["entry"], r["ret"]), ("skipped", "limitUp", "2026-01-06", None, None))

    def test_finished_rows_never_change(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(s0, 1)]}, {}, EVENING)
        pl.settle({"1001": after_signal((100.0, 111.0, 99.0, 105.0), code="1001")[0]})
        before = self.only_row()
        self.assertEqual(before["status"], "closed")
        # 日K 後來被改成會停損的樣子（例如資料修正）：已經結束的那一筆不跟著改
        self.assertEqual(pl.settle({"1001": after_signal((100.0, 101.0, 80.0, 85.0), code="1001")[0]}), 0)
        self.assertEqual(self.only_row(), before)

    def test_not_bought_rows_never_change(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(s0, 1)]}, {}, EVENING)
        pl.settle({"1001": after_signal((109.5, 110.0, 109.5, 110.0), code="1001")[0]})
        self.assertEqual(pl.settle({"1001": after_signal(FLAT, code="1001")[0]}), 0)
        self.assertEqual(self.only_row()["status"], "skipped")

    def test_rows_without_a_matching_series_or_bar_are_left_waiting(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(s0, 1)]}, {}, EVENING)
        self.assertEqual(pl.settle({}), 0)
        later = mk([100.0] * 5, code="1001", start=date(2026, 1, 6))          # 這檔的日K 裡沒有名單那天
        self.assertEqual(pl.settle({"1001": later}), 0)
        self.assertEqual(self.only_row()["status"], "pending")

    def test_a_pick_with_no_bars_for_5_market_days_is_given_up(self) -> None:
        s0 = after_signal(code="1001")[0]
        pl.record(DAY, {"long": [pick(s0, 1)]}, {}, EVENING)
        market_days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12"]
        self.assertEqual(pl.settle({"1001": s0}, market_days[:5]), 0)          # 名單後只過了 4 個交易日：再等
        self.assertEqual(pl.settle({"1001": s0}, market_days), 1)
        r = self.only_row()
        self.assertEqual((r["status"], r["reason"], r["ret"]), ("skipped", "noBar", None))


def extend(s: sm.StockSeries, *days: tuple) -> sm.StockSeries:
    """在原本的日K 後面多接幾天（開、高、低、收，第 5 個是量，沒給就 1000 張）；族群名次原樣帶過去。"""
    n = len(s.dates)
    all_days = weekdays(date.fromisoformat(s.dates[0]), n + len(days))
    bars = list(zip(s.dates, s.open, s.high, s.low, s.close, s.vol))
    bars += [(all_days[n + k], *d[:4], d[4] if len(d) > 4 else 1000.0) for k, d in enumerate(days)]
    out = sm.StockSeries(s.code, bars, {}, set(all_days), [], {})
    out.hot_rank, out.hot_group = dict(s.hot_rank), dict(s.hot_group)
    return out


def make_ctx(*series: sm.StockSeries, above: bool = True, index_days: int | None = None) -> dict:
    """prepare_inputs() 給的那包資料（只放每日名單用得到的）。大盤 above＝一路漲（收盤在月線上）、False＝一路跌；
    index_days＝加權指數只有前幾天的資料。前 60 天當暖身，之後是回測期間。"""
    dates = max((s.dates for s in series), key=len)
    closes = [1000.0 + k for k in range(len(dates))] if above else [2000.0 - k for k in range(len(dates))]
    return {"status": "ok", "since": dates[0], "until": dates[-1], "bt_days": dates[60:], "series": {s.code: s for s in series},
            "index": {"TAIEX": list(zip(dates, closes))[:index_days]}, "names": {s.code: f"名稱{s.code}" for s in series}}


def evening(day: str) -> datetime:
    return datetime.fromisoformat(day + "T20:00:00")


def long_stock(code: str = "1234", *, ranked: bool = True) -> sm.StockSeries:
    s = long_base()[0]
    s.code = code
    if not ranked:
        s.hot_rank = {}
    return s


def short_stock(code: str = "2222") -> sm.StockSeries:
    s = short_base()[0]
    s.code = code
    return s


LIST_DAY = "2026-04-24"                          # long_base()／short_base() 的最後一天（週五）
FROZEN = datetime(2026, 4, 27, 10, 0)            # 下週一 10:00：已經定案


class BuildTests(LogTestCase):
    def test_market_above_ma20_publishes_the_long_list_and_no_short_list(self) -> None:
        got = pl.build(make_ctx(long_stock(), short_stock()), evening(LIST_DAY))
        self.assertEqual((got["status"], got["asOf"], got["final"], got["freezeAt"]), ("ok", LIST_DAY, False, "2026-04-27T08:30"))
        self.assertEqual((got["market"]["status"], got["market"]["above"], got["market"]["date"]), ("ok", True, LIST_DAY))
        self.assertEqual((got["long"]["enabled"], got["long"]["logged"], got["long"]["watch"]), (True, True, []))
        self.assertEqual(got["long"]["picks"], [{
            "code": "1234", "name": "名稱1234", "close": 130.0, "pct": 1.17, "rank": 1,
            "why": {"group": "測試族群", "groupRank": 1, "gain20": 30.0, "volRatio": 0.43, "quietDays": 2,
                    "aboveTenkan": True, "tenkan": 124.0, "kijun": 115.0}}])
        self.assertEqual((got["short"]["enabled"], got["short"]["picks"], got["short"]["logged"]), (False, [], True))
        self.assertEqual([(r["side"], r["code"], r["name"], r["status"]) for r in pl.log_rows()], [("long", "1234", "名稱1234", "pending")])

    def test_market_below_ma20_publishes_the_short_list_and_only_watches_longs(self) -> None:
        got = pl.build(make_ctx(long_stock(), short_stock(), above=False), evening(LIST_DAY))
        self.assertEqual((got["long"]["enabled"], got["long"]["picks"], got["long"]["logged"]), (False, [], True))
        self.assertEqual([p["code"] for p in got["long"]["watch"]], ["1234"])
        self.assertEqual(got["short"]["enabled"], True)
        self.assertEqual([(p["code"], p["name"], p["close"], p["pct"], p["rank"]) for p in got["short"]["picks"]], [("2222", "名稱2222", 95.0, -5.0, 1)])
        self.assertEqual([(r["side"], r["code"]) for r in pl.log_rows()], [("short", "2222")])     # 觀察名單不進實盤紀錄

    def test_waits_when_todays_index_close_has_not_arrived(self) -> None:
        got = pl.build(make_ctx(long_stock(), short_stock(), index_days=79), evening(LIST_DAY))
        self.assertEqual((got["status"], got["asOf"], got["indexDate"]), ("pending", LIST_DAY, "2026-04-23"))
        self.assertIn("加權指數", got["reason"])
        self.assertEqual(pl.log_rows(), [])                                    # 不能拿昨天的燈號出名單

    def test_todays_index_from_the_fund_umbrella_table_is_enough(self) -> None:
        ctx = make_ctx(long_stock(), index_days=79)
        with database.get_connection() as connection:
            fund_umbrella._schema(connection)
            connection.execute("INSERT INTO fund_umbrella_series (series, trade_date, value) VALUES ('taiex', ?, 1079.0)", (LIST_DAY,))
        got = pl.build(ctx, evening(LIST_DAY))
        self.assertEqual((got["status"], got["market"]["close"], got["market"]["above"]), ("ok", 1079.0, True))

    def test_recomputing_after_the_freeze_shows_the_published_list(self) -> None:
        pl.build(make_ctx(long_stock()), evening(LIST_DAY))
        # 定案後重算，這次的資料會選到另一檔（5678），原本那檔（1234）反而不符合了
        got = pl.build(make_ctx(long_stock("5678"), long_stock(ranked=False)), FROZEN)
        self.assertEqual(([p["code"] for p in got["long"]["picks"]], got["long"]["logged"], got["final"]), (["1234"], True, True))
        self.assertEqual(got["long"]["picks"][0]["name"], "名稱1234")
        self.assertEqual([r["code"] for r in pl.logged_picks(LIST_DAY, "long")], ["1234"])

    def test_published_stock_that_left_the_data_is_still_listed(self) -> None:
        pl.build(make_ctx(long_stock()), evening(LIST_DAY))
        got = pl.build(make_ctx(long_stock("5678")), FROZEN)
        self.assertEqual([(p["code"], p["close"], p["pct"]) for p in got["long"]["picks"]], [("1234", None, None)])

    def test_an_empty_published_list_stays_empty_after_the_freeze(self) -> None:
        pl.build(make_ctx(long_stock(ranked=False)), evening(LIST_DAY))
        got = pl.build(make_ctx(long_stock()), FROZEN)
        self.assertEqual((got["long"]["picks"], got["long"]["logged"]), ([], True))

    def test_a_first_run_after_the_freeze_is_shown_but_not_logged(self) -> None:
        got = pl.build(make_ctx(long_stock()), FROZEN)
        self.assertEqual(([p["code"] for p in got["long"]["picks"]], got["long"]["logged"]), (["1234"], False))
        self.assertEqual(pl.log_rows(), [])

    def test_recomputing_before_the_freeze_replaces_the_list(self) -> None:
        pl.build(make_ctx(long_stock()), evening(LIST_DAY))
        got = pl.build(make_ctx(long_stock("5678"), long_stock(ranked=False)), datetime(2026, 4, 24, 22, 0))
        self.assertEqual([p["code"] for p in got["long"]["picks"]], ["5678"])
        self.assertEqual([r["code"] for r in pl.logged_picks(LIST_DAY, "long")], ["5678"])

    def test_holdings_and_live_results_follow_the_log(self) -> None:
        day_a = long_stock()
        pl.build(make_ctx(day_a), evening(LIST_DAY))
        # 隔天（週一）：開 130 買進。族群表後來改了，重算的回測不認為 4/24 選過它；它今天又符合（連兩天量縮、還在最強族群）
        day_b = extend(day_a, (130.0, 131.0, 129.0, 130.0, 400.0))
        day_b.hot_rank, day_b.hot_group = {"2026-04-27": 0}, {"2026-04-27": "測試族群"}
        ctx_b = make_ctx(day_b)
        market = pl.market_map(ctx_b["index"]["TAIEX"])
        self.assertEqual([p["code"] for p in pl.run_backtest(ctx_b["series"], ctx_b["bt_days"], market, side="long")["picks"]["2026-04-27"]], ["1234"])
        got = pl.build(ctx_b, evening("2026-04-27"))
        self.assertEqual(got["long"]["picks"], [])                             # 實盤紀錄裡還抱著：不重複選
        self.assertEqual(got["long"]["holding"], [{
            "code": "1234", "name": "名稱1234", "signal": LIST_DAY, "entryDate": "2026-04-27", "entry": 130.0, "last": 130.0, "ret": -0.38,
            "days": 1, "daysLeft": 4, "target": 143.0, "stop": 117.0, "stillOk": True}])
        self.assertEqual((got["live"]["since"], got["live"]["long"]["trades"], got["live"]["waiting"]), (LIST_DAY, 0, 1))
        # 再隔天：碰到 +10%
        day_c = extend(day_b, (130.0, 144.0, 129.0, 143.0))
        got = pl.build(make_ctx(day_c), evening("2026-04-28"))
        self.assertEqual(got["long"]["holding"], [])
        self.assertEqual(got["live"]["long"], {"trades": 1, "wins": 1, "winRate": 100.0, "targetRate": 100.0, "stopRate": 0.0,
                                               "avgRet": 9.62, "avgWin": 9.62, "avgLoss": None, "total": 9.62})
        self.assertEqual(got["live"]["short"]["trades"], 0)
        self.assertEqual(got["live"]["rows"], [{
            "signal": LIST_DAY, "side": "long", "code": "1234", "name": "名稱1234", "rank": 1, "status": "closed", "reason": "target",
            "entryDate": "2026-04-27", "entry": 130.0, "exitDate": "2026-04-28", "exit": 143.0, "ret": 9.62, "days": 2}])
        self.assertEqual(got["live"]["waiting"], 0)

    def test_waiting_for_the_index_still_settles_and_reports_holdings(self) -> None:
        day_a = long_stock()
        pl.build(make_ctx(day_a), evening(LIST_DAY))
        got = pl.build(make_ctx(extend(day_a, (130.0, 131.0, 129.0, 130.0)), index_days=80), evening("2026-04-27"))
        self.assertEqual(got["status"], "pending")
        self.assertEqual([(h["code"], h["entry"]) for h in got["long"]["holding"]], [("1234", 130.0)])
        self.assertEqual(got["live"]["rows"][0]["status"], "open")

    def test_backtest_section_covers_the_backtest_days(self) -> None:
        s = extend(long_stock(), (130.0, 131.0, 129.0, 130.0), (130.0, 144.0, 129.0, 143.0))
        ctx = make_ctx(s)
        got = pl.build(ctx, evening("2026-04-28"))
        self.assertEqual(got["backtest"], {"from": ctx["bt_days"][0], "to": "2026-04-28", "days": 22, "aboveDays": 22, "belowDays": 0})
        self.assertEqual(got["long"]["stats"]["trades"], 1)
        self.assertEqual(got["long"]["months"], [{"ym": "2026-04", "trades": 1, "winRate": 100.0, "avgRet": 9.62}])
        self.assertEqual(got["long"]["lastTrades"], [{
            "code": "1234", "name": "名稱1234", "signal": LIST_DAY, "status": "closed", "reason": "target",
            "entryDate": "2026-04-27", "entry": 130.0, "exitDate": "2026-04-28", "exit": 143.0, "ret": 9.62, "days": 2}])
        self.assertEqual((got["short"]["stats"]["trades"], got["short"]["lastTrades"], got["long"]["skipped"]), (0, [], 0))

    def test_payload_is_plain_json_without_internal_fields(self) -> None:
        text = json.dumps(pl.build(make_ctx(long_stock(), short_stock()), evening(LIST_DAY)), ensure_ascii=False)
        for private in ('"_sort"', '"entryIdx"', '"exitIdx"', '"i"'):
            self.assertNotIn(private, text)
        got = json.loads(text)
        for side in ("long", "short"):
            self.assertTrue(got[side]["rules"] and got[side]["backtestRules"] and got[side]["entryTip"], side)
        self.assertTrue(got["caveats"])

    def test_short_list_says_whether_the_short_ratio_rule_could_be_applied(self) -> None:
        # 傍晚：今天的融資融券還沒公布（昨天的有）。名單照出，但要講明「券資比這一條還沒套用」
        s = short_stock()
        d, prev = s.dates[-1], s.dates[-2]
        s.margin, s.short, s.margin_days, s.short_days = {prev: 1000}, {prev: 100}, {prev}, {prev}
        got = pl.build(make_ctx(s, above=False), evening(LIST_DAY))
        self.assertEqual(([p["code"] for p in got["short"]["picks"]], got["short"]["ratioChecked"]), (["2222"], False))
        # 晚上資料到了，這檔的券資比是 50%：重算後要拿掉，而且標成「已經套用」
        s.margin[d], s.short[d] = 1000, 500
        s.margin_days.add(d)
        s.short_days.add(d)
        got = pl.build(make_ctx(s, above=False), datetime(2026, 4, 24, 22, 30))
        self.assertEqual((got["short"]["picks"], got["short"]["ratioChecked"]), ([], True))
        self.assertEqual(pl.logged_picks(LIST_DAY, "short"), [])

    def test_margin_data_for_only_half_the_market_does_not_count_as_applied(self) -> None:
        # 上市的表先到、上櫃的晚一個多小時：10 檔裡只有 5 檔今天有資料（名單取代號小的前 5 檔，剛好是還沒到的那 5 檔）
        stocks = [short_stock(str(2001 + k)) for k in range(10)]
        d, prev = stocks[0].dates[-1], stocks[0].dates[-2]
        for k, s in enumerate(stocks):
            s.margin, s.short, s.margin_days, s.short_days = {prev: 1000}, {prev: 100}, {prev, d}, {prev, d}
            if k >= 5:
                s.margin[d], s.short[d] = 1000, 100
        got = pl.build(make_ctx(*stocks, above=False), evening(LIST_DAY))
        self.assertIs(got["short"]["ratioChecked"], False)
        self.assertEqual([p["why"]["shortRatio"] for p in got["short"]["picks"]], [None] * 5)   # 還沒到的不能寫成 0%
        for s in stocks[:5]:
            s.margin[d], s.short[d] = 1000, 100
        got = pl.build(make_ctx(*stocks, above=False), datetime(2026, 4, 24, 22, 30))
        self.assertIs(got["short"]["ratioChecked"], True)
        self.assertEqual([p["why"]["shortRatio"] for p in got["short"]["picks"]], [10.0] * 5)

    def test_a_short_list_frozen_before_margin_data_arrived_keeps_saying_so(self) -> None:
        s = short_stock()
        d, prev = s.dates[-1], s.dates[-2]
        s.margin, s.short, s.margin_days, s.short_days = {prev: 1000}, {prev: 100}, {prev}, {prev}
        pl.build(make_ctx(s, above=False), evening(LIST_DAY))                  # 定案前最後一次算：今天的融資融券一直沒到
        s.margin[d], s.short[d] = 1000, 100
        s.margin_days.add(d)
        s.short_days.add(d)
        got = pl.build(make_ctx(s, above=False), FROZEN)                       # 定案後才到：定案的那份名單並沒有用它篩過
        self.assertEqual((got["short"]["logged"], got["short"]["ratioChecked"]), (True, False))

    def test_not_ok_inputs_are_returned_untouched(self) -> None:
        self.assertEqual(pl.build({"status": "empty", "reason": "日K不夠"}, evening(LIST_DAY)), {"status": "empty", "reason": "日K不夠"})


def no_finmind(params):
    raise RuntimeError("HTTP 400: nope")


def margin_row(code: str, *, balance: int = 1000, short: int = 100) -> dict:
    """官方融資融券表的一列（margin_balance.save_margin 吃的格式；單位：張）。"""
    return {"code": code, "buy": 0, "sell": 0, "repay": 0, "prev": balance, "balance": balance, "limit": 100000, "short": short}


class HookTests(LogTestCase):
    def setUp(self) -> None:
        super().setUp()
        sm._state.update({"running": False, "computedKey": None, "pickListsKey": None, "pickListsFailedKey": None, "pickListsTries": 0})

    def seed_flat_stock(self) -> list[str]:
        """日K 表裡放一檔 330 天都平盤的股票（選股模型算得出來、但什麼都不會選到），回那些日期。"""
        days = weekdays(date(2025, 8, 1), 330)
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('1111', ?, 50, 51, 49, 50, 5000)",
                                   [(d + "T00:00:00",) for d in days])
        return days

    def run_lists_at(self, now: datetime, ctx: dict, key: str) -> None:
        """_run_pick_lists()，但時間照給的算（不然 4 月的名單在今天看來早就定案了）。"""
        real = pl.build
        with patch.object(pl, "build", lambda c, _now=None, **kw: real(c, now, **kw)):
            sm._run_pick_lists(ctx, key)

    def test_run_pick_lists_saves_the_payload_for_the_api(self) -> None:
        with patch.object(pl, "build", return_value={"status": "ok", "asOf": LIST_DAY}):
            sm._run_pick_lists({"status": "ok"}, "key")
        self.assertEqual(sm.cached("pickLists"), {"status": "ok", "asOf": LIST_DAY})
        self.assertIsNone(sm._state["pickListsError"])

    def test_a_waiting_payload_replaces_yesterdays_list(self) -> None:
        sm._save_cache("pickLists", "k", {"status": "ok", "asOf": "2026-04-23"})
        with patch.object(pl, "build", return_value={"status": "pending", "asOf": LIST_DAY}):
            sm._run_pick_lists({"status": "ok"}, "key")
        self.assertEqual(sm.cached("pickLists")["asOf"], LIST_DAY)

    def test_an_unusable_result_keeps_the_previous_payload(self) -> None:
        sm._save_cache("pickLists", "k", {"status": "ok", "asOf": "2026-04-23"})
        with patch.object(pl, "build", return_value={"status": "empty", "reason": "日K不夠"}):
            sm._run_pick_lists({"status": "ok"}, "key")
        self.assertEqual(sm.cached("pickLists")["asOf"], "2026-04-23")

    def test_errors_do_not_escape_and_are_reported(self) -> None:
        with patch.object(pl, "build", side_effect=RuntimeError("boom")):
            sm._run_pick_lists({"status": "ok"}, "key")                        # 選股模型的結果已經存好了，這裡出錯不能拖累它
        self.assertIn("boom", sm._state["pickListsError"])

    def test_a_failure_after_recording_leaves_the_log_matching_the_page(self) -> None:
        self.run_lists_at(evening(LIST_DAY), make_ctx(long_stock("1234")), "k1")
        # 晚一點重算會換成 5678，但名單寫進紀錄之後、整包資料還沒組好就出錯
        with patch.object(pl, "_live_section", side_effect=RuntimeError("database is locked")):
            self.run_lists_at(datetime(2026, 4, 24, 22, 0), make_ctx(long_stock("5678"), long_stock("1234", ranked=False)), "k2")
        self.assertIn("database is locked", sm._state["pickListsError"])
        self.assertEqual([p["code"] for p in sm.cached("pickLists")["long"]["picks"]], ["1234"])
        self.assertEqual([r["code"] for r in pl.logged_picks(LIST_DAY, "long")], ["1234"])   # 紀錄不能偷偷換成網站沒顯示過的那一份

    def test_a_failed_save_rolls_the_log_back_too(self) -> None:
        self.run_lists_at(evening(LIST_DAY), make_ctx(long_stock("1234")), "k1")
        real_save = sm._save_cache

        def broken_save(key, *args, **kwargs):
            if key == "pickLists":
                raise RuntimeError("disk full")
            return real_save(key, *args, **kwargs)

        with patch.object(sm, "_save_cache", broken_save):
            self.run_lists_at(datetime(2026, 4, 24, 22, 0), make_ctx(long_stock("5678"), long_stock("1234", ranked=False)), "k2")
        self.assertIn("disk full", sm._state["pickListsError"])
        self.assertEqual([p["code"] for p in sm.cached("pickLists")["long"]["picks"]], ["1234"])
        self.assertEqual([r["code"] for r in pl.logged_picks(LIST_DAY, "long")], ["1234"])

    def test_a_failed_list_build_is_retried_on_the_next_poll(self) -> None:
        self.seed_flat_stock()
        real, calls = pl.build, []

        def flaky(ctx, now=None, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database is locked")
            return real(ctx, now, **kwargs)

        with patch.object(sm, "_finmind", no_finmind), patch.object(pl, "build", flaky), patch.object(sm, "compute", wraps=sm.compute) as compute:
            self.assertEqual(sm.run_once()["status"], "ok")                     # 選股模型算好了，名單那一步失敗
            self.assertIsNone(sm.cached("pickLists"))
            self.assertIn("database is locked", sm._state["pickListsError"])
            sm.run_once()                                                       # 30 分鐘後的下一輪，資料沒變
            self.assertEqual((len(calls), compute.call_count), (2, 1))          # 名單要再試一次；選股模型不用重算
        self.assertEqual(sm.cached("pickLists")["status"], "pending")
        self.assertIsNone(sm._state["pickListsError"])

    def test_a_build_that_keeps_failing_stops_after_3_tries_until_new_data_arrives(self) -> None:
        days = self.seed_flat_stock()
        calls = []

        def broken(ctx, now=None, **kwargs):
            calls.append(1)
            raise RuntimeError("boom")

        with patch.object(sm, "_finmind", no_finmind), patch.object(pl, "build", broken):
            for _ in range(5):
                sm.run_once()
            self.assertEqual(len(calls), 3)                                     # 同一份資料最多試 3 次，不會壞掉時每 30 分鐘白讀一次全部日K
            self.assertEqual(sm.run_once()["status"], "unchanged")
            margin_balance.save_margin(days[-1], "TSE", [margin_row("1111")], "twse")   # 資料有變（融資融券進來了）：再試
            sm.run_once()
            self.assertEqual(len(calls), 4)

    def test_lists_key_follows_margin_rows_and_late_bars_as_well_as_the_model_key(self) -> None:
        days = self.seed_flat_stock()
        k0 = sm._pick_lists_key("m")
        self.assertEqual(sm._pick_lists_key("m"), k0)
        self.assertNotEqual(sm._pick_lists_key("m2"), k0)
        margin_balance.save_margin(days[-1], "TSE", [margin_row("1111")], "twse")           # 上市的融資融券先到（晚上 9 點多）
        k1 = sm._pick_lists_key("m")
        margin_balance.save_margin(days[-1], "OTC", [margin_row("6488")], "mirror")         # 上櫃的晚一點到
        k2 = sm._pick_lists_key("m")
        with database.get_connection() as connection:                                      # 今天的日K 有一檔晚到
            connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('6488', ?, 50, 51, 49, 50, 5000)",
                               (days[-1] + "T00:00:00",))
        k3 = sm._pick_lists_key("m")
        self.assertEqual(len({k0, k1, k2, k3}), 4)

    def test_run_once_rechecks_the_short_list_when_margin_data_arrives(self) -> None:
        s = short_base(n=120)[0]                                               # 代號 1234；最後一天同時跌破兩條線
        day, prev = s.dates[-1], s.dates[-2]
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('1234', ?, ?, ?, ?, ?, ?)",
                                   [(d + "T00:00:00", o, h, lo, c, v) for d, o, h, lo, c, v in zip(s.dates, s.open, s.high, s.low, s.close, s.vol)])
            fund_umbrella._schema(connection)
            connection.executemany("INSERT INTO fund_umbrella_series (series, trade_date, value) VALUES ('taiex', ?, ?)",
                                   [(d, 20000.0 - k) for k, d in enumerate(s.dates)])                  # 大盤一路跌：在月線下
        margin_balance.save_margin(prev, "TSE", [margin_row("1234", short=100)], "twse")               # 昨天的融資融券（券資比 10%）
        real = pl.build
        with patch.object(sm, "_finmind", no_finmind), patch.object(pl, "build", lambda c, _now=None, **kw: real(c, evening(day), **kw)), \
                patch.object(sm, "compute", wraps=sm.compute) as compute:
            sm.run_once()                                                       # 傍晚：今天的融資融券還沒公布
            got = sm.cached("pickLists")
            self.assertEqual(([p["code"] for p in got["short"]["picks"]], got["short"]["ratioChecked"]), (["1234"], False))
            self.assertEqual([r["code"] for r in pl.logged_picks(day, "short")], ["1234"])
            margin_balance.save_margin(day, "TSE", [margin_row("1234", short=500)], "twse")            # 晚上 9 點多公布：券資比 50%
            self.assertNotEqual(sm.run_once()["status"], "unchanged")           # 選股模型那把鑰匙沒變，名單還是要重算
            self.assertEqual(compute.call_count, 1)                             # 選股模型本身不用重算
        got = sm.cached("pickLists")
        self.assertEqual((got["short"]["picks"], got["short"]["ratioChecked"]), ([], True))
        self.assertEqual(pl.logged_picks(day, "short"), [])

    def test_run_once_computes_the_lists_and_recomputes_when_the_index_arrives(self) -> None:
        days = weekdays(date(2025, 8, 1), 330)
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('1111', ?, 50, 51, 49, 50, 5000)",
                                   [(d + "T00:00:00",) for d in days])

        with patch.object(sm, "_finmind", no_finmind):
            self.assertEqual(sm.run_once()["status"], "ok")
            self.assertEqual((sm.cached("pickLists")["status"], sm.cached("pickLists")["asOf"]), ("pending", days[-1]))
            with database.get_connection() as connection:
                fund_umbrella._schema(connection)
                connection.executemany("INSERT INTO fund_umbrella_series (series, trade_date, value) VALUES ('taiex', ?, ?)",
                                       [(d, 20000.0 + k) for k, d in enumerate(days)])
            self.assertEqual(sm.run_once()["status"], "ok")                     # 指數進來了：要重算，不是「沒變」
        got = sm.cached("pickLists")
        self.assertEqual((got["status"], got["asOf"], got["market"]["above"]), ("ok", days[-1], True))
        self.assertIsNone(sm._state["pickListsError"])


class RouteTests(LogTestCase):
    def test_route_serves_the_cached_payload_or_says_to_wait(self) -> None:
        client = TestClient(persistent_app.app)
        first = client.get("/api/hub/pick-lists")
        self.assertEqual((first.status_code, first.json()["status"]), (200, "pending"))
        self.assertNotIn("flags", first.json())                                 # 還沒算過：沒有名單可以標
        sm._save_cache("pickLists", "k", {"status": "ok", "asOf": LIST_DAY})
        got = client.get("/api/hub/pick-lists").json()
        self.assertEqual({k: v for k, v in got.items() if k != "flags"}, {"status": "ok", "asOf": LIST_DAY})
        self.assertEqual(got["flags"], {"status": "ok", "tradeDay": pick_list_flags.trade_day(LIST_DAY), "notice": {}, "stocks": {}})

    def test_route_takes_the_blocked_short_picks_off_the_list(self) -> None:
        # 2026-12-05 使用者：做空名單裡「不能當沖／處置中」的直接拿掉。快取裡那份不動（標示是回應的時候才查的）
        day = pick_list_flags.trade_day(LIST_DAY)
        sm._save_cache("pickLists", "k", {"status": "ok", "asOf": LIST_DAY, "short": {"picks": [{"code": "2317", "name": "鴻海", "rank": 1},
                                                                                                 {"code": "2330", "name": "台積電", "rank": 2}]}})
        disposition_jail.save_punishes([{"code": "2317", "start": day, "end": day, "market": "TSE", "name": "鴻海", "announce": LIST_DAY, "condition": "",
                                         "measure": "", "days": 1, "minutes": 5, "content": ""}])
        got = TestClient(persistent_app.app).get("/api/hub/pick-lists").json()
        self.assertEqual(got["short"]["picks"], [{"code": "2330", "name": "台積電", "rank": 1}])
        self.assertEqual(got["short"]["removed"], [{"code": "2317", "name": "鴻海", "rank": 1, "reason": "disposition"}])
        self.assertEqual(len(sm.cached("pickLists")["short"]["picks"]), 2)

    def test_short_rules_say_what_is_left_out_and_what_the_backtest_does_not_know(self) -> None:
        self.assertTrue(any("不能現股當沖" in r and "不列" in r for r in pl.SHORT_RULES))
        self.assertTrue(any("沒有排除" in r and "沒做" in r for r in pl.SHORT_BACKTEST_RULES))

    def test_route_marks_the_listed_stocks_when_it_answers(self) -> None:
        # 2026-12-04 使用者：注意股、處置股要在名單上標出來，做空名單要標能不能現股當沖。標示是回應的時候才查的，不存進名單的快取
        day = pick_list_flags.trade_day(LIST_DAY)
        sm._save_cache("pickLists", "k", {"status": "ok", "asOf": LIST_DAY, "short": {"picks": [{"code": "2317", "name": "鴻海"}]}})
        disposition_jail.save_punishes([{"code": "2317", "start": day, "end": day, "market": "TSE", "name": "鴻海", "announce": LIST_DAY, "condition": "",
                                         "measure": "", "days": 1, "minutes": 5, "content": ""}])
        got = TestClient(persistent_app.app).get("/api/hub/pick-lists").json()
        self.assertEqual(got["flags"]["stocks"]["2317"]["disposition"]["active"], True)
        self.assertEqual(got["flags"]["stocks"]["2317"]["dayTrade"]["value"], "no")
        self.assertNotIn("flags", sm.cached("pickLists"))


if __name__ == "__main__":
    unittest.main()
