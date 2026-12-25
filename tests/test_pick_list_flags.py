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
NEXT = "2026-12-08"    # 週二：名單要用的那一天的下一個交易日
A_TEXT = "到 12/04 已經連續 2 個交易日被列注意（第一款）；12/07 再被列一次第一款注意，12/08 起就會被處置"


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

    def test_fallback_with_one_ending_and_one_starting_keeps_the_one_that_starts(self) -> None:
        # 2026-12-05 複查：處置到 12/04 結束、12/07 又開始新的一次（再次處置）——不能因為「目前處置中」那一筆已經到期就當作沒事
        ending, starting = {"start": "2026-11-23", "end": D}, {"start": E, "end": "2026-12-18"}
        want = {"start": E, "end": "2026-12-18", "release": "2026-12-21", "minutes": None, "active": True}
        self.assertEqual(pf.disposition_of([], E, [ending, starting]), want)
        self.assertEqual(pf.disposition_of([], E, [starting, ending]), want)
        self.assertEqual(pf.disposition_of([], E, [None, starting]), want)
        self.assertIsNone(pf.disposition_of([], E, [ending, None]))
        self.assertIsNone(pf.disposition_of([], E, []))

    def test_fallback_periods_that_follow_each_other_are_joined(self) -> None:
        rows = [{"start": D, "end": E}, {"start": NEXT, "end": "2026-12-18"}]
        self.assertEqual(pf.disposition_of([], E, rows), {"start": D, "end": "2026-12-18", "release": "2026-12-21", "minutes": None, "active": True})
        self.assertEqual(pf.disposition_of([], PREV, rows), {"start": D, "end": E, "release": NEXT, "minutes": None, "active": False})     # 兩筆都還沒開始：先講最早的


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
        self.assertEqual(got, {"text": "到 12/04 已經連續 4 個交易日被列注意；12/07 再被列一次注意（第一～八款），12/08 起就會被處置"})

    def test_five_notices_in_the_last_nine_days_warn(self) -> None:
        days = self.days(_2026_12_04=[2], _2026_12_02=[2], _2026_11_30=[2], _2026_11_26=[2], _2026_11_24=[2])
        self.assertEqual(pf.attention_of(days, [], D)[1], {"text": "到 12/04 最近 9 個交易日被列注意 5 次；12/07 再被列一次注意（第一～八款），12/08 起就會被處置"})

    def test_eleven_notices_in_the_last_twenty_nine_days_warn(self) -> None:
        back = jail.trading_days_back(D, 29)                              # 新到舊；每隔一天一次、共 11 次，最近 9 天裡只有 4 次（另外兩條路都不成立）
        picked = {d: {"clauses": [3], "info": "x"} for d in (back[1:9:2] + back[10:24:2])}
        self.assertEqual(len(picked), 11)
        self.assertEqual(pf.attention_of(picked, [], D), (None, {"text": "到 12/04 最近 29 個交易日被列注意 11 次；12/07 再被列一次注意（第一～八款），12/08 起就會被處置"}))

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
        self.assertEqual(got, {"text": "到 12/04 已經連續 2 個交易日被列注意（第一款）；12/07 再被列一次第一款注意，處置就會延長"})

    # ---- 2026-12-05 複查：說明要寫出是哪一天（收盤後、公告進來之前看，「下一個交易日」會被讀成隔天）----
    def test_before_the_evening_announcement_the_deciding_day_is_named_as_still_pending(self) -> None:
        # 注意公告只到 12/03（12/04 的還沒進來）：決定會不會被處置的就是 12/04 那一份，處置的話 12/07 就開始
        got = pf.attention_of(self.days(_2026_12_02=[1], _2026_12_03=[1]), [], PREV, as_of=D)[1]
        self.assertEqual(got, {"text": "到 12/03 已經連續 2 個交易日被列注意（第一款）；12/04 的公告還沒進來，如果那天又被列第一款注意，12/07 起就會被處置"})
        four = pf.attention_of(self.days(_2026_11_30=[2], _2026_12_01=[2], _2026_12_02=[2], _2026_12_03=[2]), [], PREV, as_of=D)[1]
        self.assertEqual(four, {"text": "到 12/03 已經連續 4 個交易日被列注意；12/04 的公告還沒進來，如果那天又被列注意（第一～八款），12/07 起就會被處置"})
        rows = [{"start": "2026-11-27", "end": "2026-12-10", "announce": "2026-11-26", "minutes": 5}]
        jailed = pf.attention_of(self.days(_2026_12_02=[1], _2026_12_03=[1]), rows, PREV, as_of=D)[1]
        self.assertEqual(jailed, {"text": "到 12/03 已經連續 2 個交易日被列注意（第一款）；12/04 的公告還沒進來，如果那天又被列第一款注意，處置就會延長"})

    def test_once_that_day_is_announced_the_wording_is_the_plain_one(self) -> None:
        self.assertEqual(pf.attention_of(self.days(_2026_12_03=[1], _2026_12_04=[1]), [], D, as_of=D)[1], {"text": A_TEXT})

    # ---- 2026-12-05 複查（最要緊的一條）：今天這一次已經湊滿了，可是處置公告還沒存進來 ----
    def test_third_first_clause_day_without_a_disposition_row_has_met_the_rule(self) -> None:
        attention, warn = pf.attention_of(self.days(_2026_12_02=[1], _2026_12_03=[1], _2026_12_04=[1]), [], D)
        self.assertEqual(attention["date"], D)
        self.assertEqual(warn, {"text": "到 12/04 已經連續 3 個交易日被列注意（第一款），達到處置標準；處置公告還沒進來，12/07 起很可能開始處置", "met": True, "from": E})

    def test_meeting_the_rule_today_wins_over_another_count_that_is_one_short(self) -> None:
        # 連 3 天第一款（今天湊滿）同時也是連 4 天任款：不能寫成「再被列一次才會被處置」
        warn = pf.attention_of(self.days(_2026_12_01=[2], _2026_12_02=[1], _2026_12_03=[1], _2026_12_04=[1]), [], D)[1]
        self.assertEqual((warn["met"], warn["from"]), (True, E))
        self.assertIn("已經連續 3 個交易日被列注意（第一款），達到處置標準", warn["text"])

    def test_fifth_day_in_a_row_has_met_the_rule(self) -> None:
        warn = pf.attention_of(self.days(_2026_11_30=[2], _2026_12_01=[3], _2026_12_02=[2], _2026_12_03=[4], _2026_12_04=[2]), [], D)[1]
        self.assertEqual(warn, {"text": "到 12/04 已經連續 5 個交易日被列注意，達到處置標準；處置公告還沒進來，12/07 起很可能開始處置", "met": True, "from": E})

    def test_sixth_notice_in_ten_days_has_met_the_rule(self) -> None:
        days = self.days(_2026_12_04=[2], _2026_12_02=[2], _2026_11_30=[2], _2026_11_26=[2], _2026_11_24=[2], _2026_11_23=[2])
        self.assertEqual(pf.attention_of(days, [], D)[1],
                         {"text": "到 12/04 最近 10 個交易日被列注意 6 次，達到處置標準；處置公告還沒進來，12/07 起很可能開始處置", "met": True, "from": E})

    def test_twelfth_notice_in_thirty_days_has_met_the_rule(self) -> None:
        back = jail.trading_days_back(D, 30)                              # 新到舊；今天＋前面 29 天裡每隔一天一次共 11 次（最近 10 天只有 5 次）
        picked = {d: {"clauses": [3], "info": "x"} for d in ([back[0]] + back[2:10:2] + back[11:25:2])}
        self.assertEqual(len(picked), 12)
        warn = pf.attention_of(picked, [], D)[1]
        self.assertEqual(warn, {"text": "到 12/04 最近 30 個交易日被列注意 12 次，達到處置標準；處置公告還沒進來，12/07 起很可能開始處置", "met": True, "from": E})

    def test_third_day_under_a_clause_that_does_not_count_has_not_met_the_rule(self) -> None:
        self.assertIsNone(pf.attention_of(self.days(_2026_12_02=[1], _2026_12_03=[1], _2026_12_04=[2]), [], D)[1])     # 第一款斷了
        self.assertIsNone(pf.attention_of(self.days(_2026_12_02=[1], _2026_12_03=[1], _2026_12_04=[13]), [], D)[1])    # 不算累積的款

    def test_rule_met_is_not_repeated_once_the_disposition_is_on_file(self) -> None:
        days = self.days(_2026_12_02=[1], _2026_12_03=[1], _2026_12_04=[1])
        self.assertIsNone(pf.attention_of(days, [{"start": E, "end": "2026-12-18", "announce": D, "minutes": 5}], D)[1])       # 今天公告的已經進表
        self.assertIsNone(pf.attention_of(days, [{"start": E, "end": "2026-12-18", "announce": None, "minutes": 5}], D)[1])    # 沒有公告日，但明天才開始＝就是這一次

    def test_rule_met_on_an_earlier_day_is_not_claimed_again(self) -> None:
        # 12/03 就湊滿了卻一直沒有處置紀錄（免予處置，或資料斷了）：12/04 不再說「達到處置標準」
        warn = pf.attention_of(self.days(_2026_12_01=[1], _2026_12_02=[1], _2026_12_03=[1], _2026_12_04=[1]), [], D)[1]
        self.assertNotIn("met", warn or {})

    def test_meeting_the_rule_while_disposed_says_it_will_likely_be_extended(self) -> None:
        rows = [{"start": "2026-11-27", "end": "2026-12-10", "announce": "2026-11-26", "minutes": 5}]
        warn = pf.attention_of(self.days(_2026_12_02=[1], _2026_12_03=[1], _2026_12_04=[1]), rows, D)[1]
        self.assertEqual(warn, {"text": "到 12/04 已經連續 3 個交易日被列注意（第一款），又達到處置標準；處置公告還沒進來，處置很可能延長", "met": True, "from": E})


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
        self.assertEqual(pf.day_trade_of({"dayTrade": "no", "infoDate": None}, None, over)["value"], None)              # 不知道是哪天的資料：不能當成確定的答案
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D}, None, over)["value"], "yes")

    # ---- 2026-12-05 複查：「可當沖」要有把握才能寫 ----
    def test_broker_answer_without_a_data_date_is_not_trusted(self) -> None:
        for value in ("yes", "onlybuy", "no"):
            self.assertEqual(pf.day_trade_of({"dayTrade": value, "infoDate": None}, None, []), {"value": None, "why": "undated", "infoDate": None}, value)
            self.assertEqual(pf.day_trade_of({"dayTrade": value, "infoDate": "昨天"}, None, [], as_of=D)["why"], "undated", value)

    def test_broker_answer_older_than_the_list_is_not_trusted(self) -> None:
        for value in ("yes", "onlybuy", "no"):
            self.assertEqual(pf.day_trade_of({"dayTrade": value, "infoDate": PREV}, None, [], as_of=D),
                             {"value": None, "why": "stale", "infoDate": PREV, "broker": value}, value)
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D}, None, [], as_of=D), {"value": "yes", "why": None, "infoDate": D})      # 名單那天的
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": E}, None, [], as_of=D)["value"], "yes")                                   # 隔天開盤前更新過的
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": PREV}, None, [], as_of=None)["value"], "yes")                             # 不知道名單是哪天的：沒得比

    def test_suspended_trading_means_no(self) -> None:
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D, "tradingSuspended": True}, None, [], as_of=D), {"value": "no", "why": "suspended", "infoDate": D})
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D, "tradingSuspended": False}, None, [], as_of=D)["value"], "yes")

    def test_suspended_short_selling_means_it_cannot_be_sold_first(self) -> None:
        info = {"dayTrade": "yes", "infoDate": D, "shortSellingSuspended": True}
        self.assertEqual(pf.day_trade_of(info, None, [], as_of=D), {"value": "onlybuy", "why": "shortSuspended", "infoDate": D})
        self.assertEqual(pf.day_trade_of({**info, "dayTrade": "onlybuy"}, None, [], as_of=D), {"value": "onlybuy", "why": None, "infoDate": D})
        self.assertEqual(pf.day_trade_of({**info, "dayTrade": "no"}, None, [], as_of=D), {"value": "no", "why": None, "infoDate": D})
        self.assertEqual(pf.day_trade_of({**info, "shortSellingSuspended": False}, None, [], as_of=D)["value"], "yes")
        self.assertEqual(pf.day_trade_of({**info, "shortSellingSuspended": None}, None, [], as_of=D)["value"], "yes")

    def test_broker_says_disposed_but_the_announcements_do_not(self) -> None:
        for value in ("yes", "onlybuy", "no"):
            self.assertEqual(pf.day_trade_of({"dayTrade": value, "infoDate": D, "dispositionLevel": 1}, None, [], as_of=D),
                             {"value": None, "why": "brokerDisposition", "infoDate": D}, value)
        for level in (0, None, "", "x"):
            self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D, "dispositionLevel": level}, None, [], as_of=D)["value"], "yes", level)

    def test_broker_still_showing_a_disposition_that_is_over_by_the_trade_day_is_released(self) -> None:
        over = [{"start": "2026-11-23", "end": D, "announce": "2026-11-20", "minutes": 5}]              # 券商的處置等級會慢一天
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D, "dispositionLevel": 1}, None, over, as_of=D), {"value": None, "why": "released", "infoDate": D})

    def test_rule_met_but_not_yet_announced_is_pending(self) -> None:
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D}, None, [], as_of=D, pending=True), {"value": None, "why": "pending", "infoDate": D})
        self.assertEqual(pf.day_trade_of(None, None, [], as_of=D, pending=True), {"value": None, "why": "pending", "infoDate": None})
        self.assertEqual(pf.day_trade_of({"dayTrade": "yes", "infoDate": D}, self.ACTIVE, [], as_of=D, pending=True)["why"], "disposition")       # 已經確定在處置：照處置的講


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

    # ---- 2026-12-05 複查 ----
    def test_rule_met_without_a_disposition_row_is_flagged_and_day_trade_is_held_back(self) -> None:
        # 12/04 第三天第一款＝湊滿了；處置公告還沒存進來：不能只標「注意」又寫「可當沖」
        jail.save_notices([notice("2317", "2026-12-02"), notice("2317", PREV), notice("2317", D), notice("1101", D)])
        flags = self.build(lists(long=["1101"], short=["2317"]), peek=lambda _c: {"dayTrade": "yes", "infoDate": D})
        self.assertEqual((flags["stocks"]["2317"]["warn"]["met"], flags["stocks"]["2317"]["warn"]["from"]), (True, E))
        self.assertEqual(flags["stocks"]["2317"]["dayTrade"], {"value": None, "why": "pending", "infoDate": D})
        self.assertNotIn("disposition", flags["stocks"]["2317"])
        jail.save_punishes([punish("2317", E, "2026-12-18", D)])                               # 處置公告進來了：照處置的標
        flags = self.build(lists(short=["2317"]), peek=lambda _c: {"dayTrade": "yes", "infoDate": D})
        self.assertNotIn("warn", flags["stocks"]["2317"])
        self.assertEqual(flags["stocks"]["2317"]["dayTrade"]["why"], "disposition")

    def test_warning_names_the_pending_day_when_that_market_is_not_announced_yet(self) -> None:
        # 上櫃的公告只到 12/03：6148 到 12/03 連 2 天第一款，12/04 那一份還沒進來
        jail.save_notices([notice("6148", "2026-12-02", market="OTC"), notice("6148", PREV, market="OTC"), notice("1101", D),
                           notice("2317", PREV), notice("2317", D)])
        flags = self.build(lists(long=["6148", "2317"]))
        self.assertEqual(flags["stocks"]["6148"]["warn"],
                         {"text": "到 12/03 已經連續 2 個交易日被列注意（第一款）；12/04 的公告還沒進來，如果那天又被列第一款注意，12/07 起就會被處置"})
        self.assertEqual(flags["stocks"]["2317"]["warn"], {"text": A_TEXT})

    def test_the_other_source_with_one_ending_and_one_starting(self) -> None:
        flags = self.build(lists(short=["7777"]), peek=lambda _c: {"dayTrade": "yes", "infoDate": D},
                           active={"7777": {"start": "2026-11-23", "end": D}}, upcoming={"7777": {"start": E, "end": "2026-12-18"}})
        self.assertEqual(flags["stocks"]["7777"]["disposition"], {"start": E, "end": "2026-12-18", "release": "2026-12-21", "minutes": None, "active": True})
        self.assertEqual(flags["stocks"]["7777"]["dayTrade"]["value"], "no")

    def test_broker_data_older_than_the_list_is_not_shown_as_an_answer(self) -> None:
        flags = self.build(lists(short=["2317"]), peek=lambda _c: {"dayTrade": "yes", "infoDate": PREV})
        self.assertEqual(flags["stocks"]["2317"]["dayTrade"], {"value": None, "why": "stale", "infoDate": PREV, "broker": "yes"})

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
        before["short"]["removed"] = []                                                    # 2026-12-05：沒有要拿掉的也講一聲（空的）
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


def ranked(short: list[str], as_of: str = D) -> dict:
    """做空名單（有名次的）。"""
    return {"status": "ok", "asOf": as_of, "long": {"picks": [{"code": "1101", "name": "股1101", "rank": 1}]},
            "short": {"picks": [{"code": c, "name": "股" + c, "rank": k} for k, c in enumerate(short, 1)]}}


def day_trade(code: str, value, why=None) -> tuple[str, dict]:
    return code, {"dayTrade": {"value": value, "why": why, "infoDate": D}}


class BlockedTests(unittest.TestCase):
    """2026-12-05 使用者：做空名單裡「不能當沖／處置中」的直接拿掉。只拿掉確定不能先賣當沖的；還不確定的（網站上的「當沖？」）照列。"""

    @staticmethod
    def flags(*stocks: tuple[str, dict]) -> dict:
        return {"status": "ok", "tradeDay": E, "notice": {}, "stocks": dict(stocks)}

    def test_only_a_definite_no_counts(self) -> None:
        flags = self.flags(day_trade("1001", "no", "disposition"), day_trade("1002", "no", "suspended"), day_trade("1003", "no"),
                           day_trade("1004", "onlybuy", "shortSuspended"), day_trade("1005", "onlybuy"), day_trade("1006", "yes"),
                           *[day_trade(str(2000 + k), None, why) for k, why in enumerate(("pending", "undated", "stale", "released", "brokerDisposition", None))],
                           ("3001", {"attention": {"date": D, "clauses": [1], "info": ""}}))
        got = {code: pf.blocked(flags, code) for code in [*flags["stocks"], "9999"]}
        self.assertEqual(got, {"1001": "disposition", "1002": "suspended", "1003": "no", "1004": "shortSuspended", "1005": "onlybuy", "1006": None,
                               "2000": None, "2001": None, "2002": None, "2003": None, "2004": None, "2005": None, "3001": None, "9999": None})

    def test_labels_that_are_not_ok_block_nothing(self) -> None:
        for flags in ({"status": "error"}, None, {"status": "ok"}, {"status": "ok", "stocks": None}, {"status": "ok", "stocks": {"1001": "no"}}):
            self.assertIsNone(pf.blocked(flags, "1001"), flags)

    def test_drop_blocked_takes_them_out_and_renumbers_the_rest(self) -> None:
        rows = [{"code": "1001", "name": "甲", "rank": 1, "close": 50.0}, {"code": "1002", "name": "乙", "rank": 2}, {"code": "1003", "name": "丙", "rank": 3}]
        kept, removed = pf.drop_blocked(rows, self.flags(day_trade("1002", "no", "disposition")))
        self.assertEqual(kept, [{"code": "1001", "name": "甲", "rank": 1, "close": 50.0}, {"code": "1003", "name": "丙", "rank": 2}])
        self.assertEqual(removed, [{"code": "1002", "name": "乙", "rank": 2, "reason": "disposition"}])
        self.assertEqual(rows[2]["rank"], 3)                                                  # 原本那一份不動
        self.assertEqual(pf.drop_blocked(rows, self.flags()), (rows, []))
        self.assertEqual(pf.drop_blocked([{"code": "1002"}], self.flags(day_trade("1002", "no"))), ([], [{"code": "1002", "name": "1002", "rank": None, "reason": "no"}]))


class AttachRemovesTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.patches = [patch.object(pf, "peek_trading_eligibility", nobody), patch.object(pf, "get_disposition_map", dict), patch.object(pf, "get_upcoming_map", dict)]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        super().tearDown()

    def test_attach_takes_the_blocked_short_picks_off_the_list(self) -> None:
        jail.save_punishes([punish("2317", E, "2026-12-18", D)])                              # 12/07 起處置
        payload = ranked(["2330", "2317", "3008", "2454"])
        long_before = copy.deepcopy(payload["long"])
        broker = {"2330": {"dayTrade": "yes", "infoDate": D}, "3008": {"dayTrade": "yes", "infoDate": D, "shortSellingSuspended": True},
                  "2454": {"dayTrade": "yes", "infoDate": PREV}}                               # 2454：券商資料比名單舊＝還不確定，照列
        with patch.object(pf, "peek_trading_eligibility", broker.get):
            got = pf.attach(payload)
        self.assertEqual([(r["code"], r["rank"]) for r in got["short"]["picks"]], [("2330", 1), ("2454", 2)])
        self.assertEqual(got["short"]["removed"], [{"code": "2317", "name": "股2317", "rank": 2, "reason": "disposition"},
                                                   {"code": "3008", "name": "股3008", "rank": 3, "reason": "shortSuspended"}])
        self.assertEqual(got["flags"]["stocks"]["2317"]["dayTrade"]["value"], "no")           # 標示照樣給：網站要寫為什麼拿掉
        self.assertEqual(got["long"], long_before)                                             # 做多名單不動

    def test_nothing_is_removed_when_the_labels_cannot_be_worked_out(self) -> None:
        payload = ranked(["2330"])
        with patch.object(pf, "build", side_effect=RuntimeError("boom")), self.assertLogs(pf.logger, level="ERROR"):
            got = pf.attach(payload)
        self.assertEqual([r["code"] for r in got["short"]["picks"]], ["2330"])
        self.assertNotIn("removed", got["short"])

    def test_a_list_without_short_picks_is_left_as_it_is(self) -> None:
        for payload in ({"status": "pending", "asOf": D, "long": {"holding": []}}, {"status": "ok", "asOf": D, "short": {"enabled": False}}):
            got = pf.attach(copy.deepcopy(payload))
            self.assertEqual({k: v for k, v in got.items() if k != "flags"}, payload)

    def test_the_live_record_row_of_a_removed_pick_reads_not_done(self) -> None:
        jail.save_punishes([punish("2317", E, "2026-12-18", D)])
        payload = ranked(["2330", "2317"])
        row = lambda signal, side, code, status, reason=None: {"signal": signal, "side": side, "code": code, "name": "股" + code, "rank": 1,
                                                               "status": status, "reason": reason, "entryDate": None, "entry": None,
                                                               "exitDate": None, "exit": None, "ret": None, "days": None}
        payload["live"] = {"waiting": 3, "rows": [row(D, "long", "1101", "pending"), row(D, "short", "2330", "pending"), row(D, "short", "2317", "pending"),
                                                  row(PREV, "long", "2317", "open"), row(PREV, "short", "2317", "closed", "close")]}
        got = pf.attach(payload)
        self.assertEqual([(r["side"], r["code"], r["status"], r["reason"]) for r in got["live"]["rows"]],
                         [("long", "1101", "pending", None), ("short", "2330", "pending", None), ("short", "2317", "skipped", "noDayTrade"),
                          ("long", "2317", "open", None), ("short", "2317", "closed", "close")])
        self.assertEqual(got["live"]["waiting"], 2)


class BlockedOnTests(DbTestCase):
    """實盤結算的時候：名單要用的那一天，這一檔是不是確定不能現股當沖先賣（2026-12-05 使用者：做空名單拿掉的不算成績）。"""

    def blocked_on(self, code: str, peek=nobody, active=None, upcoming=None, list_date: str = D):
        return pf.blocked_on(list_date, code, peek=peek, active=active or {}, upcoming=upcoming or {})

    def test_disposition_on_the_trade_day_blocks(self) -> None:
        jail.save_punishes([punish("2317", E, "2026-12-18", D), punish("2330", NEXT, "2026-12-18", D)])
        self.assertEqual(self.blocked_on("2317"), "disposition")
        self.assertIsNone(self.blocked_on("2330"))                                             # 隔一天才開始
        self.assertEqual(self.blocked_on("7777", upcoming={"7777": {"start": E, "end": "2026-12-18"}}), "disposition")

    def test_broker_data_only_counts_from_the_list_day_to_the_trade_day(self) -> None:
        for info_date, want in ((PREV, None), (D, "no"), (E, "no"), (NEXT, None), (None, None)):
            self.assertEqual(self.blocked_on("2330", peek=lambda _c, d=info_date: {"dayTrade": "no", "infoDate": d}), want, info_date)
        self.assertEqual(self.blocked_on("2330", peek=lambda _c: {"dayTrade": "yes", "infoDate": E, "shortSellingSuspended": True}), "shortSuspended")
        self.assertEqual(self.blocked_on("2330", peek=lambda _c: {"dayTrade": "yes", "infoDate": E, "tradingSuspended": True}), "suspended")
        self.assertIsNone(self.blocked_on("2330", peek=lambda _c: {"dayTrade": "yes", "infoDate": E}))

    def test_unreadable_list_date_blocks_nothing(self) -> None:
        self.assertIsNone(self.blocked_on("2330", list_date="x"))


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
        # 2026-12-26：開機那一個多帶全市場的代號清單（選股頁的 K 線圖要標每一檔的可交易條件；那一份只讀合約資訊、不查信用額度）
        self.assertIn("start_trading_eligibility_warmer(_eligibility_codes, _market_stock_codes)", inspect.getsource(persistent_app._persistent_lifespan))


if __name__ == "__main__":
    unittest.main()
