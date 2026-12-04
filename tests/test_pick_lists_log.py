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
import persistent_app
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

    def test_not_ok_inputs_are_returned_untouched(self) -> None:
        self.assertEqual(pl.build({"status": "empty", "reason": "日K不夠"}, evening(LIST_DAY)), {"status": "empty", "reason": "日K不夠"})


class HookTests(LogTestCase):
    def setUp(self) -> None:
        super().setUp()
        sm._state.update({"running": False, "computedKey": None})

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

    def test_run_once_computes_the_lists_and_recomputes_when_the_index_arrives(self) -> None:
        days = weekdays(date(2025, 8, 1), 330)
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('1111', ?, 50, 51, 49, 50, 5000)",
                                   [(d + "T00:00:00",) for d in days])

        def no_finmind(params):
            raise RuntimeError("HTTP 400: nope")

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
        sm._save_cache("pickLists", "k", {"status": "ok", "asOf": LIST_DAY})
        self.assertEqual(client.get("/api/hub/pick-lists").json(), {"status": "ok", "asOf": LIST_DAY})


if __name__ == "__main__":
    unittest.main()
