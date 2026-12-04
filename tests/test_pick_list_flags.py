"""每日名單的標示：注意股、快被處置、處置中、（做空名單）能不能現股當沖。2026-12-04 使用者要求。"""

from __future__ import annotations

import copy
import inspect
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import disposition_jail as jail
import persistent_app
import pick_list_flags as pf
import stock_models as sm

D = "2026-12-04"       # 週五：名單那一天（asOf）
E = "2026-12-07"       # 週一：名單要用的那一天
PREV = "2026-12-03"
A_TEXT = "已經連續 2 個交易日被列注意（第一款），下一個交易日再被列一次就會被處置"


def notice(code: str, day: str, clauses=(1,), market: str = "TSE", info: str = "累積漲幅過大") -> dict:
    return {"code": code, "date": day, "market": market, "name": "股" + code, "clauses": list(clauses), "info": info, "close": 50.0}


def punish(code: str, start: str, end: str, announce: str | None = None, market: str = "TSE", minutes: int | None = 5) -> dict:
    return {"code": code, "start": start, "end": end, "market": market, "name": "股" + code, "announce": announce, "condition": "連續三次",
            "measure": "第一次處置", "days": 5, "minutes": minutes, "content": ""}


def lists(long=(), watch=(), holding=(), short=(), as_of: str | None = D) -> dict:
    def rows(codes):
        return [{"code": c, "name": "股" + c} for c in codes]
    return {"status": "ok", "asOf": as_of, "long": {"picks": rows(long), "watch": rows(watch), "holding": rows(holding)}, "short": {"picks": rows(short)}}


def nobody(_code: str):
    return None


class TradeDayTests(unittest.TestCase):
    def test_friday_list_is_for_monday(self) -> None:
        self.assertEqual(pf.trade_day(D), E)

    def test_market_holidays_are_skipped(self) -> None:
        self.assertEqual(pf.trade_day("2026-12-24"), "2026-12-28")       # 12/25 行憲紀念日休市，接著週末

    def test_unreadable_date_is_none(self) -> None:
        for bad in (None, "", "x", 20261204, "2026-13-40", {}):
            self.assertIsNone(pf.trade_day(bad), bad)


class ListedCodesTests(unittest.TestCase):
    def test_collects_picks_watch_holding_and_short_picks_only(self) -> None:
        payload = lists(long=["1111"], watch=["2222"], holding=["3333"], short=["4444"])
        payload["long"]["lastTrades"] = [{"code": "8888"}]              # 歷史交易不標
        payload["live"] = {"rows": [{"code": "9999"}]}
        self.assertEqual(pf.listed_codes(payload), ({"1111", "2222", "3333", "4444"}, {"4444"}))

    def test_broken_shapes_are_skipped(self) -> None:
        payload = {"long": "x", "short": {"picks": [None, 5, {"code": 7}, {"code": " "}, {"name": "沒代號"}, {"code": "2317"}]}}
        self.assertEqual(pf.listed_codes(payload), ({"2317"}, {"2317"}))
        for junk in (None, [], "x", {"long": [], "short": None}):
            self.assertEqual(pf.listed_codes(junk), (set(), set()), junk)


class DispositionTests(unittest.TestCase):
    def test_period_covering_the_trade_day_is_active(self) -> None:
        got = pf.disposition_of([{"start": D, "end": "2026-12-10", "announce": PREV, "minutes": 5}], E)
        self.assertEqual(got, {"start": D, "end": "2026-12-10", "release": "2026-12-11", "minutes": 5, "active": True})

    def test_period_starting_on_the_trade_day_is_active(self) -> None:          # 名單那天晚上才公告、隔天生效
        got = pf.disposition_of([{"start": E, "end": "2026-12-18", "announce": D, "minutes": 20}], E)
        self.assertEqual(got, {"start": E, "end": "2026-12-18", "release": "2026-12-21", "minutes": 20, "active": True})

    def test_period_that_ended_before_the_trade_day_is_none(self) -> None:
        self.assertIsNone(pf.disposition_of([{"start": "2026-11-23", "end": D, "announce": "2026-11-20", "minutes": 5}], E))

    def test_back_to_back_periods_are_joined(self) -> None:                      # 再次處置：出關日算到最後一次；幾分鐘撮合看那一天生效的那一次
        rows = [{"start": "2026-12-01", "end": E, "announce": "2026-11-30", "minutes": 5},
                {"start": "2026-12-08", "end": "2026-12-18", "announce": D, "minutes": 20}]
        self.assertEqual(pf.disposition_of(rows, PREV), {"start": "2026-12-01", "end": "2026-12-18", "release": "2026-12-21", "minutes": 5, "active": True})
        self.assertEqual(pf.disposition_of(rows, "2026-12-09"), {"start": "2026-12-08", "end": "2026-12-18", "release": "2026-12-21", "minutes": 20, "active": True})

    def test_two_periods_covering_the_same_day_use_the_later_one(self) -> None:
        rows = [{"start": "2026-12-01", "end": E, "announce": "2026-11-30", "minutes": 5}, {"start": D, "end": "2026-12-17", "announce": PREV, "minutes": 20}]
        self.assertEqual(pf.disposition_of(rows, E), {"start": "2026-12-01", "end": "2026-12-17", "release": "2026-12-18", "minutes": 20, "active": True})

    def test_a_gap_between_periods_is_not_joined(self) -> None:
        rows = [{"start": "2026-12-01", "end": E, "announce": "2026-11-30", "minutes": 5}, {"start": "2026-12-10", "end": "2026-12-23", "announce": "2026-12-09", "minutes": 20}]
        self.assertEqual(pf.disposition_of(rows, D)["end"], E)

    def test_announced_but_starting_later_is_upcoming(self) -> None:
        got = pf.disposition_of([{"start": "2026-12-09", "end": "2026-12-22", "announce": "2026-12-08", "minutes": 5}], E)
        self.assertEqual(got, {"start": "2026-12-09", "end": "2026-12-22", "release": "2026-12-23", "minutes": 5, "active": False})

    def test_rows_without_dates_are_ignored(self) -> None:
        self.assertIsNone(pf.disposition_of([{"start": None, "end": "2026-12-10"}, {"start": D, "end": None}, {}], E))

    def test_fallback_map_is_used_only_when_the_tables_have_nothing(self) -> None:
        self.assertEqual(pf.disposition_of([], E, {"start": D, "end": "2026-12-10"}),
                         {"start": D, "end": "2026-12-10", "release": "2026-12-11", "minutes": None, "active": True})
        self.assertEqual(pf.disposition_of([], E, {"start": None, "end": "2026-12-10"})["active"], True)
        self.assertEqual(pf.disposition_of([], E, {"start": "2026-12-09", "end": "2026-12-22"})["active"], False)
        self.assertIsNone(pf.disposition_of([], E, {"start": "2026-11-23", "end": D}))                 # 那邊的已經結束
        self.assertIsNone(pf.disposition_of([], E, {"start": D, "end": None}))                         # 沒有迄日，沒辦法判斷
        self.assertIsNone(pf.disposition_of([], E, None))
        table = [{"start": D, "end": "2026-12-10", "announce": PREV, "minutes": 5}]
        self.assertEqual(pf.disposition_of(table, E, {"start": D, "end": "2026-12-31"})["end"], "2026-12-10")     # 表裡有就以表為準


class AttentionTests(unittest.TestCase):
    @staticmethod
    def days(**by_day) -> dict:
        return {d.replace("_", "-")[1:]: {"clauses": list(c), "info": "說明"} for d, c in by_day.items()}

    def test_notice_on_the_latest_announcement_day_is_attention(self) -> None:
        attention, warn = pf.attention_of({D: {"clauses": [1, 4], "info": "累積漲幅 35%"}}, [], D)
        self.assertEqual(attention, {"date": D, "clauses": [1, 4], "info": "累積漲幅 35%"})
        self.assertIsNone(warn)

    def test_notice_only_on_an_earlier_day_is_not_attention(self) -> None:
        self.assertEqual(pf.attention_of({PREV: {"clauses": [1], "info": "x"}}, [], D), (None, None))

    def test_no_announcement_date_or_no_notices_means_nothing(self) -> None:
        self.assertEqual(pf.attention_of({D: {"clauses": [1], "info": "x"}}, [], None), (None, None))
        self.assertEqual(pf.attention_of({}, [], D), (None, None))

    def test_two_first_clause_days_in_a_row_warn(self) -> None:
        _attention, warn = pf.attention_of(self.days(_2026_12_03=[1], _2026_12_04=[1, 4]), [], D)
        self.assertEqual(warn, {"text": A_TEXT})

    def test_four_days_in_a_row_of_any_counted_clause_warn(self) -> None:
        got = pf.attention_of(self.days(_2026_12_01=[2], _2026_12_02=[3], _2026_12_03=[4], _2026_12_04=[2]), [], D)[1]
        self.assertEqual(got, {"text": "已經連續 4 個交易日被列注意，下一個交易日再被列一次就會被處置"})

    def test_five_notices_in_the_last_nine_days_warn(self) -> None:
        days = self.days(_2026_12_04=[2], _2026_12_02=[2], _2026_11_30=[2], _2026_11_26=[2], _2026_11_24=[2])
        self.assertEqual(pf.attention_of(days, [], D)[1], {"text": "最近 9 個交易日被列注意 5 次，下一個交易日再被列一次就會被處置"})

    def test_eleven_notices_in_the_last_twenty_nine_days_warn(self) -> None:
        back = jail.trading_days_back(D, 29)                              # 新到舊；每隔一天一次、共 11 次，最近 9 天裡只有 4 次（另外兩條路都不成立）
        picked = {d: {"clauses": [3], "info": "x"} for d in (back[1:9:2] + back[10:24:2])}
        self.assertEqual(len(picked), 11)
        self.assertEqual(pf.attention_of(picked, [], D), (None, {"text": "最近 29 個交易日被列注意 11 次，下一個交易日再被列一次就會被處置"}))

    def test_one_notice_is_not_a_warning(self) -> None:
        self.assertIsNone(pf.attention_of(self.days(_2026_12_04=[1]), [], D)[1])

    def test_clauses_nine_and_up_do_not_count_toward_disposition(self) -> None:
        attention, warn = pf.attention_of(self.days(_2026_12_03=[10], _2026_12_04=[13]), [], D)
        self.assertEqual((attention["clauses"], warn), ([13], None))

    def test_notices_up_to_the_last_disposition_announcement_are_used_up(self) -> None:
        days = self.days(_2026_12_03=[1], _2026_12_04=[1])
        self.assertIsNone(pf.attention_of(days, [{"start": E, "end": "2026-12-18", "announce": D, "minutes": 5}], D)[1])           # 今天剛公告處置
        self.assertIsNone(pf.attention_of(days, [{"start": D, "end": "2026-12-17", "announce": PREV, "minutes": 5}], D)[1])       # 昨天公告：只剩今天這一次
        self.assertIsNotNone(pf.attention_of(days, [{"start": "2026-11-20", "end": "2026-11-26", "announce": "2026-11-19", "minutes": 5}], D)[1])

    def test_warning_while_disposed_says_it_will_be_extended(self) -> None:
        rows = [{"start": "2026-11-27", "end": "2026-12-10", "announce": "2026-11-26", "minutes": 5}]
        got = pf.attention_of(self.days(_2026_12_03=[1], _2026_12_04=[1]), rows, D)[1]
        self.assertEqual(got, {"text": "已經連續 2 個交易日被列注意（第一款），下一個交易日再被列一次處置就會延長"})


class DayTradeTests(unittest.TestCase):
    ACTIVE = {"start": D, "end": "2026-12-10", "release": "2026-12-11", "minutes": 5, "active": True}

    def test_broker_value_is_passed_through_with_its_data_date(self) -> None:
        for value in ("yes", "onlybuy", "no"):
            self.assertEqual(pf.day_trade_of({"dayTrade": value, "infoDate": D}, None, []), {"value": value, "why": None, "infoDate": D})

    def test_unknown_stock_is_unknown(self) -> None:
        self.assertEqual(pf.day_trade_of(None, None, []), {"value": None, "why": None, "infoDate": None})
        self.assertEqual(pf.day_trade_of({"dayTrade": None, "infoDate": None, "dayTradeEligible": True}, None, []), {"value": None, "why": None, "infoDate": None})
        self.assertEqual(pf.day_trade_of({"dayTrade": "maybe", "infoDate": D}, None, [])["value"], None)

    def test_disposition_on_the_trade_day_means_no_whatever_the_broker_says(self) -> None:
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D}, self.ACTIVE, []), {"value": "no", "why": "disposition", "infoDate": D})
        self.assertEqual(pf.day_trade_of(None, self.ACTIVE, []), {"value": "no", "why": "disposition", "infoDate": None})

    def test_disposition_that_starts_later_does_not_block_the_trade_day(self) -> None:
        later = {**self.ACTIVE, "start": "2026-12-09", "active": False}
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D}, later, [])["value"], "yes")

    def test_broker_no_from_inside_a_disposition_that_is_over_by_the_trade_day_is_unknown(self) -> None:
        over = [{"start": "2026-11-23", "end": D, "announce": "2026-11-20", "minutes": 5}]              # 12/4 還在處置、12/7 出關；券商那份是 12/4 的
        self.assertEqual(pf.day_trade_of({"dayTrade": "no", "infoDate": D}, None, over), {"value": None, "why": "released", "infoDate": D})
        self.assertEqual(pf.day_trade_of({"dayTrade": "no", "infoDate": E}, None, over)["value"], "no")                 # 券商資料已經是出關那天的
        self.assertEqual(pf.day_trade_of({"dayTrade": "no", "infoDate": None}, None, over)["value"], "no")              # 不知道是哪天的資料：照券商說的
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D}, None, over)["value"], "yes")


class DbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        jail._cache["key"] = None

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def build(self, payload: dict, peek=nobody, active=None, upcoming=None) -> dict:
        return pf.build(payload, peek=peek, active=active or {}, upcoming=upcoming or {})


class BuildTests(DbTestCase):
    def test_flags_each_listed_stock_from_the_announcement_tables(self) -> None:
        jail.save_notices([notice("6148", D, [1, 4], "OTC", "漲幅 30%"), notice("2317", PREV), notice("2317", D), notice("7777", D), notice("1101", D)])
        jail.save_punishes([punish("2330", D, "2026-12-10", PREV, minutes=5), punish("7777", E, "2026-12-18", D)])
        flags = self.build(lists(long=["6148"], watch=["2222"], holding=["2330"], short=["2317", "3008"]),
                           peek=lambda code: {"dayTrade": "yes", "infoDate": D} if code == "2317" else None)
        self.assertEqual((flags["status"], flags["tradeDay"], flags["notice"]), ("ok", E, {"TSE": D, "OTC": D}))
        self.assertEqual(set(flags["stocks"]), {"6148", "2330", "2317", "3008"})           # 2222 沒事不列；7777、1101 不在名單上不列
        self.assertEqual(flags["stocks"]["6148"], {"attention": {"date": D, "clauses": [1, 4], "info": "漲幅 30%"}})
        self.assertEqual(flags["stocks"]["2330"], {"disposition": {"start": D, "end": "2026-12-10", "release": "2026-12-11", "minutes": 5, "active": True}})
        self.assertEqual(flags["stocks"]["2317"], {"attention": {"date": D, "clauses": [1], "info": "累積漲幅過大"}, "warn": {"text": A_TEXT},
                                                   "dayTrade": {"value": "yes", "why": None, "infoDate": D}})
        self.assertEqual(flags["stocks"]["3008"], {"dayTrade": {"value": None, "why": None, "infoDate": None}})

    def test_each_market_is_judged_by_its_own_latest_announcement_day(self) -> None:
        # 上市 12/4 的公告進來了、上櫃的還沒（只到 12/3）
        jail.save_notices([notice("6148", PREV, market="OTC"), notice("1101", D), notice("2317", PREV)])
        flags = self.build(lists(long=["6148", "2317"]))
        self.assertEqual(flags["notice"], {"TSE": D, "OTC": PREV})
        self.assertEqual(flags["stocks"]["6148"]["attention"]["date"], PREV)                # 上櫃：照 12/3 那份，並寫出日期
        self.assertNotIn("2317", flags["stocks"])                                            # 上市：12/4 沒有被列，就不算注意股

    def test_announcement_dates_older_than_a_month_are_not_reported(self) -> None:
        jail.save_notices([notice("1101", "2026-10-30")])
        self.assertEqual(self.build(lists(long=["1101"]))["notice"], {})

    def test_disposed_short_pick_cannot_be_day_traded(self) -> None:
        jail.save_punishes([punish("2317", E, "2026-12-18", D, minutes=20)])
        flags = self.build(lists(short=["2317"]), peek=lambda _c: {"dayTrade": "yes", "infoDate": D})
        self.assertEqual(flags["stocks"]["2317"]["dayTrade"], {"value": "no", "why": "disposition", "infoDate": D})
        self.assertEqual(flags["stocks"]["2317"]["disposition"]["minutes"], 20)

    def test_day_trade_is_only_reported_for_the_short_list(self) -> None:
        flags = self.build(lists(long=["1111"], watch=["2222"], holding=["3333"], short=["4444"]), peek=lambda _c: {"dayTrade": "yes", "infoDate": D})
        self.assertEqual(flags["stocks"], {"4444": {"dayTrade": {"value": "yes", "why": None, "infoDate": D}}})

    def test_the_other_disposition_source_fills_in_when_the_tables_have_nothing(self) -> None:
        flags = self.build(lists(long=["5555", "6666"], short=["7777"]), active={"5555": {"start": D, "end": "2026-12-10"}},
                           upcoming={"6666": {"start": "2026-12-09", "end": "2026-12-22"}, "7777": {"start": E, "end": "2026-12-18"}})
        self.assertEqual(flags["stocks"]["5555"]["disposition"], {"start": D, "end": "2026-12-10", "release": "2026-12-11", "minutes": None, "active": True})
        self.assertEqual(flags["stocks"]["6666"]["disposition"]["active"], False)
        self.assertEqual(flags["stocks"]["7777"]["dayTrade"]["value"], "no")

    def test_nothing_listed_or_unreadable_date_reads_no_tables(self) -> None:
        jail.save_notices([notice("1101", D)])
        with patch.object(pf, "load_rows", side_effect=AssertionError("不該查表")):
            self.assertEqual(self.build(lists()), {"status": "ok", "tradeDay": E, "notice": {}, "stocks": {}})
            self.assertEqual(self.build(lists(long=["1101"], as_of=None)), {"status": "ok", "tradeDay": None, "notice": {}, "stocks": {}})
            self.assertEqual(self.build({"status": "pending", "reason": "x"}), {"status": "ok", "tradeDay": None, "notice": {}, "stocks": {}})

    def test_pending_payload_still_flags_what_is_held(self) -> None:
        jail.save_punishes([punish("2330", D, "2026-12-10", PREV)])
        flags = self.build({"status": "pending", "asOf": D, "long": {"holding": [{"code": "2330"}]}, "live": {}})
        self.assertEqual(flags["stocks"]["2330"]["disposition"]["active"], True)

    def test_warning_agrees_with_the_disposition_page(self) -> None:
        # 同一份資料，「快被處置」要跟處置監獄那一頁的嫌疑名單是同一批
        days4 = jail.trading_days_back(D, 4)
        jail.save_notices([notice("1111", PREV), notice("1111", D),                                     # 連 2 天第一款
                           notice("2222", D),                                                           # 只有今天
                           *[notice("3333", d, [2], "OTC") for d in days4],                            # 連 4 天任款（上櫃）
                           notice("4444", PREV), notice("4444", D),                                     # 連 2 天，但今天剛公告處置
                           notice("5555", PREV, [10]), notice("5555", D, [13])])                        # 不算累積的款
        jail.save_punishes([punish("4444", E, "2026-12-18", D)])
        codes = ["1111", "2222", "3333", "4444", "5555"]
        page = jail.build_payload(datetime(2026, 12, 4, 21, 0, tzinfo=jail.TW_TZ))
        suspects = {s["code"] for s in page["suspects"]}
        flags = self.build(lists(long=codes))
        self.assertEqual(suspects, {"1111", "3333"})
        self.assertEqual({c for c, f in flags["stocks"].items() if "warn" in f}, suspects)


class AttachTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.patches = [patch.object(pf, "peek_trading_eligibility", nobody), patch.object(pf, "get_disposition_map", dict), patch.object(pf, "get_upcoming_map", dict)]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        super().tearDown()

    def test_attach_adds_flags_and_leaves_the_rest_alone(self) -> None:
        jail.save_notices([notice("2317", D)])
        payload = lists(short=["2317"])
        before = copy.deepcopy(payload)
        got = pf.attach(payload)
        self.assertIs(got, payload)
        self.assertEqual({k: v for k, v in got.items() if k != "flags"}, before)
        self.assertEqual(got["flags"]["stocks"]["2317"]["attention"]["date"], D)
        self.assertEqual(got["flags"]["stocks"]["2317"]["dayTrade"], {"value": None, "why": None, "infoDate": None})

    def test_attach_never_breaks_the_lists(self) -> None:
        payload = lists(long=["2317"])
        with patch.object(pf, "build", side_effect=RuntimeError("boom")), self.assertLogs(pf.logger, level="ERROR"):
            got = pf.attach(payload)
        self.assertEqual(got["flags"], {"status": "error"})
        self.assertEqual(got["long"]["picks"], [{"code": "2317", "name": "股2317"}])

    def test_attach_leaves_non_dict_alone(self) -> None:
        self.assertIsNone(pf.attach(None))


class ShortListCodesTests(DbTestCase):
    def test_reads_the_short_list_from_the_cached_lists(self) -> None:
        self.assertEqual(pf.short_list_codes(), set())                                       # 還沒算過
        sm._save_cache("pickLists", "k", lists(long=["1111"], short=["9999", "8888"]))
        self.assertEqual(pf.short_list_codes(), {"9999", "8888"})


class WarmerCodesTests(DbTestCase):
    """能不能融資券／當沖是背景每分鐘查好放快取的，原本只查 67 個族群的股票；做空名單是全市場選的，名單上的也要查。"""

    def test_background_check_covers_group_stocks_plus_the_short_list(self) -> None:
        groups = persistent_app._group_stock_codes()
        self.assertNotIn("9999", groups)
        self.assertEqual(persistent_app._eligibility_codes(), groups)                          # 還沒有名單
        sm._save_cache("pickLists", "k", lists(long=["1111"], short=["9999", groups[0]]))
        self.assertEqual(persistent_app._eligibility_codes(), sorted({*groups, "9999"}))        # 做多的不用加（做多只選族群裡的）

    def test_unreadable_lists_do_not_stop_the_background_check(self) -> None:
        with patch.object(pf, "short_list_codes", side_effect=RuntimeError("database is locked")):
            self.assertEqual(persistent_app._eligibility_codes(), persistent_app._group_stock_codes())

    def test_both_places_that_start_the_background_check_use_the_wider_list(self) -> None:
        with patch.object(persistent_app, "start_trading_eligibility_warmer") as start:
            TestClient(persistent_app.app).get("/api/hub/stock-flags?summary=true")
        start.assert_called_once_with(persistent_app._eligibility_codes)
        self.assertIn("start_trading_eligibility_warmer(_eligibility_codes)", inspect.getsource(persistent_app._persistent_lifespan))


if __name__ == "__main__":
    unittest.main()
