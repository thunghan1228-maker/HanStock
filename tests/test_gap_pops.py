"""隔日沖盤中追蹤（gap_pops.py）：三種規則、名單、訂逐筆、大單累計、第一次的時間、late、重新啟動、換日、收盤後、端點、不多花永豐歷史流量。"""
from __future__ import annotations

import inspect
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import band_board
import database
import gap_pops as gp
import stock_universe_subscriber as universe
from database import get_connection, initialize_database
from main_force_store import save_main_force_bars
from otc_index import TW_TZ

SOURCE, DAY, NEXT = "2026-12-31", "2027-01-04", "2027-01-05"      # 週四（1/1 休市）、週一、週二
GAP_FIELDS = ["code", "name", "mkt", "close", "chg", "vol", "net", "pct", "lock", "brokers"]


def _at(hh, mm, ss=0, day=4):
    return datetime(2027, 1, day, hh, mm, ss, tzinfo=TW_TZ)


def _ts(hh, mm, day=4):
    return int(_at(hh, mm, day=day).timestamp() * 1000)


def _item(code, pct=20.0, net=1000, vol0=5000, lock=0):
    return {"code": code, "name": f"測試{code}", "pct": pct, "net": net, "vol0": vol0, "lock": lock}


def _file(*rows, day=SOURCE, miss=()):
    """鏡像那一份；rows＝(代號, 隔佔比, 手上張數, 成交量, 鎖漲停)。"""
    return {"date": day, "rows": [], "gap": {"v": 1, "min": 7.0, "names": ["甲分點"], "fields": GAP_FIELDS, "miss": list(miss),
                                             "rows": [[c, f"測試{c}", "TWSE", 100.0, 9.9, vol, net, pct, lock, [[0, net]]] for c, pct, net, vol, lock in rows]}}


def _quote(price, opening=103.0, ref=100.0, volume=1000, **kw):
    return {"price": price, "ref": ref, "open": opening, "volume": float(volume), "src": "t", **kw}


def _bar(hh, mm, sell, buy=0, day=4):
    return {"ts": _ts(hh, mm, day), "main_sell_volume": sell, "main_buy_volume": buy, "main_force_available": True}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"),
                        patch.dict(gp._loop_state, {"pruned": None, "checked": None}), patch.dict(gp._prep, {"tried": None, "asked": None}),
                        patch.dict(gp._subs, {"day": "", "codes": set()}), patch.dict(gp._status), patch.dict(universe._busy, {"day": "", "codes": []}),
                        patch.object(universe, "busy_codes", lambda day: [])]
        for p in self.patches:
            p.start()
        initialize_database()
        self.quotes, self.bars, self.active, self.board = {}, {}, set(), {}
        self.calls = {"saved": [], "live": 0}
        self.engine_patch = None
        self.restart()

    def tearDown(self):
        self.engine_patch.stop()
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def restart(self):
        """重新啟動：記憶體的都沒了，資料庫還在。"""
        if self.engine_patch:
            self.engine_patch.stop()
        self.e = gp.GapEngine(lambda day, now: self.quotes, self._live, self._saved, lambda: set(self.active), lambda now: self.board)
        self.engine_patch = patch.object(gp, "engine", self.e)
        self.engine_patch.start()

    def _live(self, code, tail):
        self.calls["live"] += 1
        return self.bars.get(code, [])

    def _saved(self, codes, since):
        self.calls["saved"].append((sorted(codes), since))
        return gp._saved_force(codes, since)

    def watch_list(self, *items, day=DAY, source=SOURCE, at=None):
        self.e.set_list(day, source, list(items), at or _at(8, 30))

    def out(self, now=None, day=None):
        return gp.payload(day, now=now or _at(10, 0))

    def rows(self, **kw):
        out = self.out(**kw)
        return {(r[0], r[2]): dict(zip(out["fields"], r)) for r in out["rows"]}

    def watch(self, **kw):
        out = self.out(**kw)
        return {w[0]: dict(zip(out["wfields"], w)) for w in out["watch"]}


class RuleTests(unittest.TestCase):
    def _judge(self, price, opening=102.0, ref=100.0, sold=None, net=1000):
        r = gp.judge({"price": price, "open": opening, "ref": ref, "sold": sold, "net": net})
        return r["a"], r["c"], r["b"]

    def test_gap_up_boundary_is_exactly_2_percent(self):
        self.assertEqual(self._judge(99.0, 102.0), (True, True, None))
        self.assertEqual(self._judge(99.0, 101.95), (False, False, None))               # 1.95%：不算開高
        self.assertEqual(self._judge(17.0, 17.85, 17.5)[0], True)                       # 17.85／17.5 剛好 2.00%，浮點數會差一點點也要算

    def test_fall_boundary_is_exactly_1_percent_from_the_open(self):
        self.assertEqual(self._judge(148.5, 150.0, 140.0), (True, False, None))
        self.assertEqual(self._judge(149.0, 150.0, 140.0), (False, False, None))
        self.assertEqual(self._judge(29.7, 30.0, 29.0)[0], True)

    def test_turning_black_needs_a_price_below_the_reference(self):
        self.assertEqual(self._judge(100.0)[1], False)                                  # 剛好昨收：還沒翻黑
        self.assertEqual(self._judge(99.9)[1], True)

    def test_dump_boundary_is_half_of_what_they_hold(self):
        self.assertEqual(self._judge(99.0, 100.0, sold=500), (False, False, True))      # 沒開高也算
        self.assertEqual(self._judge(99.0, 100.0, sold=499)[2], False)
        self.assertEqual(self._judge(100.0, 100.0, sold=900)[2], False)                 # 剛好開盤價：還沒跌
        self.assertEqual(self._judge(99.0, 100.0, sold=1, net=3)[2], False)
        self.assertEqual(self._judge(99.0, 100.0, sold=2, net=3)[2], True)

    def test_unknown_is_not_false(self):
        self.assertEqual(self._judge(99.0, sold=None), (True, True, None))              # 沒有逐筆：a、c 照判斷
        self.assertEqual(self._judge(99.0, ref=None, sold=600), (None, None, True))     # 沒有參考價：b 照判斷
        for price, opening in ((None, 102.0), (0, 102.0), (99.0, None), (99.0, 0)):
            self.assertEqual(self._judge(price, opening, sold=900), (None, None, None))
        self.assertEqual(self._judge(99.0, sold=900, net=0)[2], None)


class QuoteTests(unittest.TestCase):
    BOARD = {"price": 100.0, "open": 103.0, "ref": 98.0, "volume": 1000.0, "src": "m", "mid": [99.9, 100.1]}

    def _newer(self, q, **kw):
        return gp.newer(q, {"price": 101.0, "open": 103.0, "ref": 98.0, "volume": 1200, **kw} if kw is not None else None)

    def test_the_quote_with_more_volume_wins(self):
        r = self._newer(self.BOARD)
        self.assertEqual((r["price"], r["volume"], r["mid"], r["open"], r["ref"]), (101.0, 1200, None, 103.0, 98.0))
        r = self._newer(self.BOARD, volume=1000)
        self.assertEqual((r["price"], r["volume"], r["mid"]), (100.0, 1000.0, [99.9, 100.1]))
        self.assertIs(gp.newer(self.BOARD, None), self.BOARD)

    def test_an_estimated_shared_price_keeps_its_bid_and_ask(self):
        self.assertEqual(self._newer(None, mid=[100.9, 101.1])["mid"], [100.9, 101.1])
        self.assertEqual(self._newer(self.BOARD, mid=[100.9, 101.1])["mid"], [100.9, 101.1])
        self.assertEqual(self._newer(self.BOARD, volume=900, mid=[100.9, 101.1])["mid"], [99.9, 100.1])

    def test_an_open_filled_with_the_price_is_unknown(self):
        self.assertIsNone(self._newer(None, open=101.0)["open"])
        self.assertEqual(self._newer(self.BOARD, open=101.0)["open"], 103.0)            # 位階那份有就用它的
        self.assertEqual(self._newer({**self.BOARD, "open": None})["open"], 103.0)
        self.assertIsNone(self._newer({**self.BOARD, "open": None}, volume=5, open=0)["open"])

    def test_nothing_traded_yet(self):
        self.assertIsNone(gp.newer({**self.BOARD, "volume": 0}, None))
        self.assertIsNone(gp.newer({**self.BOARD, "price": 0}, {"price": 101.0, "volume": 0}))
        self.assertIsNone(gp.newer(None, {"price": None, "volume": 10}))


class ListTests(Base):
    def _refresh(self, now, payload=None, error=None):
        fetch = MagicMock(return_value=payload, side_effect=error)
        did = gp.refresh_list(now, fetch)
        return did, [c.args[0] for c in fetch.call_args_list]

    def test_only_the_ones_worth_tracking(self):
        got = gp.parse_list(_file(("9101", 5.0, 100, 300, 0), ("9102", 12.3, 900, 8000, 1), ("9103", 4.9, 900, 8000, 0), ("9104", 30.0, 90, 299, 0),
                                  ("0000", 30.0, 900, 8000, 0), ("91011", 30.0, 900, 8000, 0), ("910A", 30.0, 900, 8000, 0)), SOURCE)
        self.assertEqual(got, [_item("9102", 12.3, 900, 8000, 1), _item("9101", 5.0, 100, 300, 0)])

    def test_files_that_are_not_a_list(self):
        good = _file(("9101", 20.0, 100, 1000, 0))
        self.assertIsNone(gp.parse_list(good, "2026-12-30"))                            # 日期不是要的那一天
        self.assertIsNone(gp.parse_list({"date": SOURCE, "rows": []}, SOURCE))          # 舊檔沒有 gap
        self.assertIsNone(gp.parse_list(_file(miss=["9101"]), SOURCE))                  # 分點一檔都沒讀到
        self.assertEqual(gp.parse_list(_file(), SOURCE), [])                            # 真的一檔都沒有
        for bad in (None, [], "x", {"date": SOURCE, "gap": None}, {"date": SOURCE, "gap": {"rows": None}}):
            self.assertIsNone(gp.parse_list(bad, SOURCE))
        broken = _file(("9101", 20.0, 100, 1000, 0))
        broken["gap"]["rows"] += [["9102"], ["9103", "測試9103", "TWSE", 100.0, 9.9, None, 100, 20.0, 0, []], None]
        self.assertEqual([r["code"] for r in gp.parse_list(broken, SOURCE)], ["9101"])  # 壞掉的列跳過

    def test_columns_are_found_by_name(self):
        """鏡像的欄位換了順序、多了新的，照 gap.fields 找。"""
        moved = _file(("9101", 20.0, 100, 1000, 1))
        order = ["new", *reversed(GAP_FIELDS)]
        moved["gap"].update(fields=order, rows=[[dict(zip(GAP_FIELDS, r)).get(f) for f in order] for r in moved["gap"]["rows"]])
        self.assertEqual(gp.parse_list(moved, SOURCE), [_item("9101", 20.0, 100, 1000, 1)])

    def test_asks_for_the_previous_trading_day(self):
        did, asked = self._refresh(_at(8, 30), _file(("9101", 20.0, 1000, 5000, 1)))
        self.assertEqual((did, asked), ("ok", [SOURCE]))                                # 1/4 要的是 12/31 那份
        out = self.out(now=_at(8, 31))
        self.assertEqual((out["status"], out["date"], out["from"], out["live"], out["rows"]), ("ok", DAY, SOURCE, False, []))
        self.assertEqual(out["watch"], [["9101", "測試9101", 20.0, 1000, 5000, 1, None, None, None, None, None, None, None, 0]])

    def test_an_older_list_is_not_used(self):
        did, _ = self._refresh(_at(8, 30), _file(("9101", 20.0, 1000, 5000, 0), day="2026-12-30"))
        out = self.out(now=_at(8, 31))
        self.assertEqual((did, out["status"], out["date"], out["from"], out["watch"]), ("none", "none", DAY, SOURCE, []))
        self.assertIn(f"{SOURCE} 的隔日沖名單還沒有", out["note"])
        self.quotes["9101"] = _quote(99.0)
        self.assertEqual((gp.tick(_at(9, 5)), self.rows()), ("wait", {}))

    def test_yesterdays_list_in_the_database_is_not_todays(self):
        self.watch_list(_item("9101"))
        self.quotes["9101"] = _quote(99.0)
        self.assertEqual(gp.tick(_at(9, 5, day=5)), "wait")
        self.assertEqual(self.out(now=_at(9, 5, day=5))["status"], "warming")

    def test_a_missing_list_is_tried_again_every_5_minutes(self):
        self.assertEqual(self.out(now=_at(8, 30))["status"], "warming")                 # 還沒去抓過
        self.assertEqual(self._refresh(_at(8, 30), error=OSError("404")), ("error", [SOURCE]))
        self.assertEqual(self.out(now=_at(8, 30, 1))["status"], "none")
        self.assertEqual(self._refresh(_at(8, 34, 59)), ("", []))
        self.assertEqual(self._refresh(_at(8, 35), {"date": SOURCE, "rows": []}), ("none", [SOURCE]))
        self.assertEqual(self._refresh(_at(8, 40), _file(("9101", 20.0, 1000, 5000, 0)))[0], "ok")
        self.assertEqual(self._refresh(_at(8, 45)), ("", []))                           # 有了：30 分鐘後再看

    def test_updates_every_30_minutes_until_0930(self):
        self._refresh(_at(8, 30), _file(("9101", 20.0, 1000, 5000, 0), ("9102", 15.0, 500, 5000, 0)))
        self.restart()                                                                  # 重新啟動：名單在資料庫裡，不用再抓
        gp._prep["tried"] = None
        self.assertEqual(self._refresh(_at(8, 59, 59)), ("", []))
        self.assertEqual(list(self.watch(now=_at(8, 59))), ["9101", "9102"])
        self.assertEqual(self._refresh(_at(9, 0), error=OSError("timeout"))[0], "error")
        self.assertEqual(list(self.watch(now=_at(9, 0))), ["9101", "9102"])             # 抓不到：原來那份照用
        self.quotes.update({"9101": _quote(101.0), "9102": _quote(101.0)})
        self.e.step(_at(9, 0, 5))
        self.assertEqual(self._refresh(_at(9, 1)), ("", []))
        gp._prep["tried"] = None
        self.assertEqual(self._refresh(_at(9, 10), _file(("9101", 25.0, 1200, 5000, 0), ("9103", 11.0, 300, 900, 0)))[0], "ok")
        w = self.watch(now=_at(9, 10))
        self.assertEqual(list(w), ["9101", "9102", "9103"])                             # 9102 已經跳過警示，被拿掉也留著
        self.assertEqual((w["9101"]["pct"], w["9101"]["net"], w["9101"]["price"]), (25.0, 1200, 101.0))
        self.assertEqual(self.rows()[("9102", "a")]["time"], "09:00:05")
        self.restart()
        self.assertEqual(list(self.watch(now=_at(9, 10))), ["9101", "9102", "9103"])
        gp._prep["tried"] = None
        self.assertEqual(self._refresh(_at(9, 45)), ("", []))                           # 09:30 以後不再看

    def test_the_last_look_is_before_0930(self):
        self.watch_list(_item("9101"), at=_at(8, 59))
        self.assertEqual(self._refresh(_at(9, 30))[1], [])
        self.assertEqual(self._refresh(_at(9, 29, 59), error=OSError("timeout"))[1], [SOURCE])

    def test_an_update_with_unread_stocks_keeps_the_missing_ones(self):
        """鏡像重算時有幾檔的分點沒讀到（miss）：少掉的那檔是不知道，不是沒有隔日沖。"""
        self._refresh(_at(8, 30), _file(("9101", 20.0, 1000, 5000, 0), ("9102", 15.0, 500, 5000, 0)))
        self.assertEqual(self._refresh(_at(9, 0), _file(("9101", 25.0, 1200, 5000, 0), miss=["9102"]))[0], "ok")
        self.assertEqual({c: (w["pct"], w["net"]) for c, w in self.watch().items()}, {"9101": (25.0, 1200), "9102": (15.0, 500)})
        self.assertEqual(self.e.wanted(DAY), ["9101", "9102"])
        self.restart()
        self.assertEqual(list(self.watch()), ["9101", "9102"])

    def test_a_dropped_stock_without_alerts_disappears(self):
        self.watch_list(_item("9101"), _item("9102"))
        self.watch_list(_item("9101"))
        self.assertEqual(list(self.watch()), ["9101"])
        self.restart()
        self.assertEqual(list(self.watch()), ["9101"])

    def test_prepare_only_works_before_the_close_on_trading_days(self):
        with patch.object(gp, "refresh_list", return_value="ok") as refresh:
            self.assertEqual([gp.prepare(_at(*t)) for t in ((8, 29, 59), (13, 30), (8, 30, 0, 3))], ["", "", ""])
            refresh.assert_not_called()
            self.assertEqual([gp.prepare(_at(*t)) for t in ((8, 30), (13, 29, 59))], ["ok", "ok"])

    def test_the_file_comes_from_the_mirror(self):
        with patch("chips_daily._default_fetcher", return_value={"date": SOURCE}) as fetcher:
            self.assertEqual(gp._fetch(SOURCE), {"date": SOURCE})
        self.assertIn(f"/daytrade/{SOURCE}.json", fetcher.call_args.args[0])
        self.assertEqual(fetcher.call_args.kwargs["timeout"], gp.FETCH_TIMEOUT)


class SubscribeTests(Base):
    def setUp(self):
        super().setUp()
        scan = patch("stock_groups.tick_scan_codes", return_value={"9104"})              # 真的族群股名單裡也有 91xx 的存託憑證
        scan.start()
        self.addCleanup(scan.stop)
        self.service = MagicMock()
        self.service.state.logged_in = True
        self.service.get_active_stock_codes.side_effect = lambda: sorted(self.active)
        self.service.ensure_stock_subscriptions.side_effect = lambda codes, **kw: self.active.update(codes) or {"failed": {}, "newly_subscribed": codes}
        self.service.release_stocks.side_effect = lambda codes: self.active.difference_update(codes)

    def _asked(self):
        return [c.args[0] for c in self.service.ensure_stock_subscriptions.call_args_list]

    def test_the_first_60_from_10_percent_without_priority(self):
        self.watch_list(*(_item(str(9200 + i), pct=80.0 - i) for i in range(65)), _item("9301", 10.0), _item("9302", 9.9))
        gp.subscribe(_at(8, 45), self.service)
        self.assertEqual(self._asked(), [[str(9200 + i) for i in range(60)]])
        self.assertEqual(self.service.ensure_stock_subscriptions.call_args.kwargs, {}, "不能用 priority：不可以擠掉族群股")
        self.watch_list(_item("9301", 10.0), _item("9302", 9.9))
        self.assertEqual(self.e.wanted(DAY), ["9301"])

    def test_every_5_minutes_from_0845_to_1330(self):
        self.watch_list(_item("9101"))
        with patch.object(gp, "refresh_list", return_value=""):
            did = [gp.prepare(_at(*t), self.service) for t in ((8, 44, 59), (8, 45), (8, 49, 59), (8, 50), (13, 29), (13, 30))]
        self.assertEqual(did, ["", "sub", "", "sub", "sub", ""])

    def test_not_logged_in_is_tried_again_at_once(self):
        self.watch_list(_item("9101"))
        self.service.state.logged_in = False
        with patch.object(gp, "refresh_list", return_value=""):
            self.assertEqual(gp.prepare(_at(8, 45), self.service), "")
            self.service.state.logged_in = True
            self.assertEqual(gp.prepare(_at(8, 45, 30), self.service), "sub")
        self.assertEqual(self._asked(), [["9101"]])

    def test_marks_only_the_ones_nobody_else_wanted(self):
        """extra＝只因為這裡才訂的：族群股、今天的熱門股、別人先訂的都不是。先記再訂。"""
        self.watch_list(*(_item(c) for c in ("9101", "9102", "9103", "9104")))
        universe._busy.update(day=DAY, codes=["9102"])
        self.active = {"9103"}
        self.service.ensure_stock_subscriptions.side_effect = lambda codes: self.assertEqual(gp.without_extra(codes, DAY), ["9102", "9103", "9104"]) or {}
        gp.subscribe(_at(8, 45), self.service)
        self.active.add("9101")                                                         # 之後看起來也是「有逐筆」了，還是只因為這裡
        gp.subscribe(_at(8, 50), self.service)
        self.assertEqual(len(self._asked()), 2)
        self.restart()
        self.watch_list(_item("9101"), _item("9102"))                                   # 名單更新、重新啟動都還記得
        self.assertEqual(gp.without_extra(["9101", "9102"], DAY), ["9102"])
        self.assertEqual(gp.without_extra(["9101", "9102"], NEXT), ["9101", "9102"])

    def test_dropped_from_the_list_is_still_only_ours(self):
        """名單更新少了一檔：逐筆還訂著，四項精選還是不能去掃它。"""
        import four_gate_signals as four

        for i, items in enumerate(([_item("9101"), _item("9102")], [_item("9101")])):
            self.watch_list(*items)
            gp.subscribe(_at(8, 45 + 5 * i), self.service)
        self.assertEqual((list(self.watch()), self.active), (["9101"], {"9101", "9102"}))
        with patch.object(four, "list_tracked_stock_codes", return_value=["9101", "9102", "9105"]), patch.object(four, "evaluate_ticker", return_value=None) as evaluate:
            four.collect_four_gate_signals(None, None, _at(10, 0))
        self.assertEqual([c.args[2] for c in evaluate.call_args_list], ["9105"])

    def test_opened_by_someone_after_we_subscribed_is_still_ours(self):
        """分不出是誰要的：一樣算只因為這裡（寧可四項精選少看一檔，也不多花歷史流量）。先打開的才不算。"""
        self.watch_list(_item("9101"), _item("9102"))
        self.service.ensure_stock_subscriptions(["9102"])
        gp.subscribe(_at(8, 45), self.service)
        self.service.ensure_stock_subscriptions(["9101"])
        gp.subscribe(_at(8, 50), self.service)
        self.assertEqual(gp.without_extra(["9101", "9102"], DAY), ["9102"])

    def test_yesterdays_are_released_unless_someone_else_wants_them(self):
        self.watch_list(*(_item(c) for c in ("9101", "9102", "9103")))
        gp.subscribe(_at(8, 45), self.service)
        gp.subscribe(_at(8, 50), self.service)
        self.service.release_stocks.assert_not_called()
        self.watch_list(_item("9103"), _item("9105"), day=NEXT, source=DAY, at=_at(8, 30, day=5))
        universe._busy.update(day=NEXT, codes=["9102"])
        gp.subscribe(_at(8, 45, day=5), self.service)
        self.service.release_stocks.assert_called_once_with(["9101"])                   # 9102 今天變熱門股、9103 今天還在名單上
        self.assertEqual(self._asked()[-1], ["9103", "9105"])
        self.assertEqual(gp.without_extra(["9103", "9105"], NEXT), [])                  # 昨天就是只因為這裡才訂的，今天也是

    def test_yesterdays_are_released_even_when_today_has_no_list(self):
        self.watch_list(_item("9101"))
        with patch.object(gp, "refresh_list", return_value=""):
            gp.prepare(_at(8, 45), self.service)
            self.e.load(NEXT)
            self.assertEqual(gp.prepare(_at(8, 45, day=5), self.service), "sub")
        self.service.release_stocks.assert_called_once_with(["9101"])
        self.assertEqual(self._asked(), [["9101"]])

    def test_does_not_fight_with_the_busy_stocks(self):
        """昨天的熱門股今天也在隔日沖名單上：熱門股那邊不退、改由這裡接手，隔天由這裡退。"""
        universe._busy.update(day=DAY, codes=["9101", "9102"])
        self.active = {"9101", "9102"}
        self.watch_list(_item("9101"), day=NEXT, source=DAY, at=_at(8, 30, day=5))
        with patch.object(universe, "busy_codes", lambda day: ["9103"]):
            universe.subscribe_busy(self.service, _at(8, 36, day=5))
        self.service.release_stocks.assert_called_once_with(["9102"])
        gp.subscribe(_at(8, 45, day=5), self.service)
        self.assertEqual(self.active, {"9101", "9103"})
        self.assertEqual(gp.without_extra(["9101"], NEXT), [])
        self.e.load("2027-01-06")
        gp.subscribe(_at(8, 45, day=6), self.service)
        self.assertEqual(self.active, {"9103"})

    def test_busy_stocks_not_released_yet_are_not_someone_elses(self):
        """登入晚了、這裡先跑：昨天的熱門股還訂著，今天已經不是熱門股了。"""
        universe._busy.update(day=DAY, codes=["9101"])
        self.active = {"9101"}
        self.watch_list(_item("9101"), day=NEXT, source=DAY, at=_at(8, 30, day=5))
        gp.subscribe(_at(8, 45, day=5), self.service)
        self.assertEqual(gp.without_extra(["9101"], NEXT), [])


class HistoryQuotaTests(Base):
    """多訂逐筆不能多抓永豐歷史：會照「今天有逐筆的股票」去抓的那幾支都要跳過 extra。"""

    def setUp(self):
        super().setUp()
        self.watch_list(_item("9101"), _item("9102"))
        gp.mark_extra(DAY, {"9101"})

    def test_no_table_yet(self):
        with patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "empty.db"):
            self.assertEqual(gp.without_extra(["9101"], DAY), ["9101"])
        with patch.object(gp, "get_connection", side_effect=sqlite3.OperationalError("database is locked")), self.assertRaises(sqlite3.OperationalError):
            gp.without_extra(["9101"], DAY)                                             # 別的錯：這一輪不做，不要當成沒有

    def test_four_gate_skips_them(self):
        import four_gate_signals as four

        with patch.object(four, "list_tracked_stock_codes", return_value=["9101", "9102", "9103"]), patch.object(four, "evaluate_ticker", return_value=None) as evaluate:
            four.collect_four_gate_signals(None, None, _at(10, 0))
        self.assertEqual([c.args[2] for c in evaluate.call_args_list], ["9102", "9103"])

    def test_the_replays_after_the_close_skip_them(self):
        import gap_vwap_signals
        import main_force_flip_signals

        groups = {"測試族群": [("9101", "測試9101"), ("9102", "測試9102")]}
        with (patch.object(main_force_flip_signals, "STOCK_GROUPS", groups), patch.object(gap_vwap_signals, "industry_group_codes", return_value={"9101", "9102"})):
            for module, run in ((main_force_flip_signals, main_force_flip_signals.backfill_flip_signals), (gap_vwap_signals, gap_vwap_signals.backfill_gap_vwap_signals)):
                with patch.object(module, "list_main_force_codes_for_date", return_value=["9101", "9102"]), patch.object(module, "get_stock_history_bars_1m", return_value={"bars": []}) as history:
                    run(DAY)
                    self.assertEqual([c.args[0] for c in history.call_args_list], ["9102"], module.__name__)


class EngineTests(Base):
    def setUp(self):
        super().setUp()
        self.watch_list(_item("9101"))

    def step(self, *at, **kw):
        if kw:
            self.quotes["9101"] = _quote(**kw)
        return self.e.step(_at(*at))

    def test_first_time_never_changes_and_leaving_turns_off(self):
        self.step(9, 4, 5, price=103.0)
        self.assertEqual(self.rows(), {})
        self.step(9, 4, 10, price=101.9, volume=1100)
        a = self.rows()[("9101", "a")]
        self.assertEqual(a, {"code": "9101", "name": "測試9101", "kind": "a", "time": "09:04:10", "late": 0, "price": 101.9, "on": 1})
        self.step(9, 6, 0, price=99.5, volume=1200)                                     # 翻黑另外記自己的時間
        self.assertEqual([(r[2], r[3], r[4], r[5], r[6]) for r in self.out()["rows"]], [("c", "09:06:00", 0, 99.5, 1), ("a", "09:04:10", 0, 101.9, 1)])
        self.step(9, 7, 0, price=100.0, volume=1300)
        self.assertEqual({k: r["on"] for (_, k), r in self.rows().items()}, {"a": 1, "c": 0})
        self.step(9, 8, 0, price=103.5, volume=1400)
        self.assertEqual({k: (r["time"], r["price"], r["on"]) for (_, k), r in self.rows().items()}, {"a": ("09:04:10", 101.9, 0), "c": ("09:06:00", 99.5, 0)})
        self.step(9, 20, 0, price=99.0, volume=1500)
        self.assertEqual({k: (r["time"], r["late"], r["on"]) for (_, k), r in self.rows().items()}, {"a": ("09:04:10", 0, 1), "c": ("09:06:00", 0, 1)})

    def test_watch_values(self):
        self.active = {"9101"}
        self.bars["9101"] = [_bar(9, 0, 300, 120), _bar(9, 1, 50, 10)]
        self.step(9, 1, 30, price=101.0)
        self.assertEqual(self.watch()["9101"], {"code": "9101", "name": "測試9101", "pct": 20.0, "net": 1000, "vol0": 5000, "lock": 0, "price": 101.0, "chg": 1.0,
                                                "open": 103.0, "ochg": 3.0, "oc": -1.94, "sold": 350, "bought": 130, "live": 1})
        out = self.out()
        self.assertEqual((out["since"], out["asOf"], out["live"], out["rules"]), ("09:01:30", "09:01:30", True, {"up": 2.0, "fall": 1.0, "dump": 50}))

    def test_ex_dividend_uses_the_reference_price(self):
        """名單檔裡的收盤是 100，今天除息、參考價 95：開 97 就是開高 2.1%，95 才算翻黑。"""
        self.step(9, 1, 0, price=95.0, opening=97.0, ref=95.0)
        self.assertEqual([k for _, k in self.rows()], ["a"])
        self.step(9, 2, 0, price=94.9, opening=97.0, ref=95.0, volume=1100)
        self.assertEqual(sorted(k for _, k in self.rows()), ["a", "c"])
        self.assertEqual(self.watch()["9101"]["chg"], -0.11)

    def test_no_open_no_alert(self):
        self.step(9, 0, 5, price=99.0, opening=None)
        self.assertEqual((self.rows(), self.watch()["9101"]["price"], self.watch()["9101"]["open"], self.watch()["9101"]["oc"]), ({}, 99.0, None, None))
        self.quotes.clear()
        self.e.on_shared_quotes(DAY, _at(9, 0, 30), {"9101": {"price": 98.0, "open": 98.0, "ref": 100.0, "volume": 1200}})
        self.step(9, 0, 35)
        self.assertEqual((self.rows(), self.watch()["9101"]["price"], self.watch()["9101"]["open"]), ({}, 98.0, None))   # 開盤價是拿現價頂替的
        self.e.on_shared_quotes(DAY, _at(9, 1, 0), {"9101": {"price": 97.5, "open": 103.0, "ref": 100.0, "volume": 1300}})
        self.step(9, 1, 5)
        self.assertEqual(sorted(k for _, k in self.rows()), ["a", "c"])
        self.e.on_shared_quotes(DAY, _at(9, 1, 30), {"9101": {"price": 97.0, "open": 97.0, "ref": 100.0, "volume": 1400}})
        self.step(9, 1, 35)
        self.assertEqual((self.watch()["9101"]["open"], self.rows()[("9101", "a")]["on"]), (103.0, 1))                   # 看過一次真的就記住

    def test_shared_quotes_that_are_old_or_from_another_day_are_ignored(self):
        q = {"9101": {"price": 97.5, "open": 103.0, "ref": 100.0, "volume": 1300}}
        for day, at in ((DAY, _at(9, 58, 29)), (SOURCE, _at(9, 59, 50))):
            self.e.on_shared_quotes(day, at, q)
            self.step(10, 0)
        self.assertEqual((self.rows(), self.watch()["9101"]["price"]), ({}, None))

    def test_trial_prices_before_the_open_do_nothing(self):
        self.quotes["9101"] = _quote(99.0)
        self.assertEqual([gp.tick(_at(*t)) for t in ((8, 45), (8, 59, 59))], ["", ""])
        self.assertEqual((self.rows(), self.watch()["9101"]["price"], self.out()["since"]), ({}, None, None))

    def test_an_estimated_price_needs_the_ask_to_fall_too(self):
        self.step(9, 1, 0, price=99.95, mid=[99.8, 100.1])
        self.assertEqual([k for _, k in self.rows()], ["a"])
        self.step(9, 2, 0, price=99.8, mid=[99.7, 99.9])
        self.assertEqual(self.rows()[("9101", "c")]["price"], 99.8)

    def test_an_estimated_shared_price_needs_the_ask_to_fall_too(self):
        """共用報價那份問的是證交所、這一盤沒成交：價格是委買委賣取中間的，跟位階那份一樣要賣的那一邊也跌過才算。"""
        import mrl_daily_live

        bar = {"date": DAY, "open": 103.0, "high": 103.5, "low": 101.5, "close": 101.9, "volume": 900.0, "prevClose": 100.0}
        for at, mid, kinds in ((_at(9, 1), [101.4, 102.4], []), (_at(9, 2), [101.8, 101.9], ["a"])):
            with patch("grail_radar._universe", return_value={}), patch("pick_list_preview.live_quotes", return_value={"9101": {**bar, "mid": mid}, "9102": bar}):
                shared = mrl_daily_live._snapshot_quotes(["9101", "9102"], DAY)
            self.assertEqual((shared["9101"]["mid"], "mid" in shared["9102"]), (mid, False))
            self.e.on_shared_quotes(DAY, at, shared)
            self.e.step(at)
            self.assertEqual(([k for _, k in self.rows()], self.watch()["9101"]["price"]), (kinds, 101.9))

    def test_an_estimated_price_turns_it_off_only_when_the_bid_is_back_too(self):
        def on():
            return {k: r["on"] for (_, k), r in self.rows().items()}

        self.step(9, 1, 0, price=99.0)
        self.step(9, 2, 0, price=99.5, mid=[99.0, 100.0])                               # 現價還在昨收下面，要賣的那一邊在昨收：不動
        self.assertEqual(on(), {"a": 1, "c": 1})
        self.step(9, 3, 0, price=100.2, mid=[100.0, 100.4])
        self.assertEqual(on(), {"a": 1, "c": 0})
        self.step(9, 4, 0, price=99.95, mid=[99.8, 100.1])                              # 關掉以後要再打開，也要要賣的那一邊跌過
        self.assertEqual(on(), {"a": 1, "c": 0})
        self.step(9, 5, 0, price=99.8, mid=[99.7, 99.9])
        self.assertEqual(on(), {"a": 1, "c": 1})

    def test_an_older_quote_never_goes_back(self):
        self.step(9, 5, 0, price=99.0, volume=2000)
        self.step(9, 5, 5, price=103.0, volume=1999)
        self.assertEqual((self.watch()["9101"]["price"], self.rows()[("9101", "a")]["on"]), (99.0, 1))

    def test_a_quote_without_open_or_volume_does_not_turn_it_off(self):
        self.step(9, 5, 0, price=99.0)
        for quotes in ({}, {"9101": _quote(105.0, volume=0)}):
            self.quotes = quotes
            self.step(9, 5, 5)
            self.assertEqual({r["on"] for r in self.rows().values()}, {1})

    def test_late(self):
        self.watch_list(*(_item(c) for c in ("9101", "9102", "9103", "9104")))
        self.quotes.update({"9101": _quote(99.0), "9102": _quote(103.0)})
        self.e.step(_at(9, 1, 59))                                                      # 9:02 以前就開始看：時間是真的
        self.quotes["9103"] = _quote(99.0)                                              # 報價晚到，一看到就已經符合
        self.quotes["9102"] = _quote(99.0, volume=1100)
        self.e.step(_at(9, 3, 0))
        self.assertEqual({k: r["late"] for k, r in self.rows().items()},
                         {("9101", "a"): 0, ("9101", "c"): 0, ("9102", "a"): 0, ("9102", "c"): 0, ("9103", "a"): 1, ("9103", "c"): 1})
        self.quotes["9104"] = _quote(103.0)
        self.e.step(_at(9, 4, 0))
        self.quotes["9104"] = _quote(101.0, volume=1100)
        self.e.step(_at(9, 6, 1))                                                       # 中間斷了 2 分鐘以上
        self.assertEqual(self.rows()[("9104", "a")]["late"], 1)

    def test_not_late_when_the_open_was_only_hidden(self):
        """只有共用報價的，第一次看到時現價剛好等於開盤價（分不出是不是頂替的）：之後開盤價有了，回頭看那時還不符合＝時間是真的。"""
        self.watch_list(*(_item(c) for c in ("9101", "9102", "9103")))
        for at, prices in ((_at(9, 3), (103.0, 103.0, 103.0)), (_at(9, 3, 30), (101.9, 102.9, 102.9)), (_at(9, 4), (99.0, 99.0, 102.9))):
            opens = [103.0, 103.0 if prices[1] == 103.0 else 110.0, 103.0]                # 9102 真的開盤價是 110：第一次看到時早就跌過了
            self.e.on_shared_quotes(DAY, at, {c: {"price": p, "open": o, "ref": 100.0, "volume": at.minute * 60 + at.second} for c, p, o in zip(("9101", "9102", "9103"), prices, opens)})
            self.e.step(at)
        self.assertEqual({k: (r["time"], r["late"]) for k, r in self.rows().items()},
                         {("9101", "a"): ("09:03:30", 0), ("9101", "c"): ("09:04:00", 0), ("9102", "a"): ("09:03:30", 1), ("9102", "c"): ("09:04:00", 0)})

    def test_a_reference_price_seen_once_is_remembered(self):
        self.step(9, 5, 0, price=101.0)
        self.step(9, 5, 5, price=99.0, ref=None, volume=1100)
        self.assertEqual((self.watch()["9101"]["chg"], self.rows()[("9101", "c")]["time"]), (-1.0, "09:05:05"))

    def test_restart_reads_the_day_back(self):
        self.active = {"9101"}
        save_main_force_bars("9101", "1m", [_bar(9, 0, 300, 100), _bar(9, 1, 100)])
        self.bars["9101"] = [_bar(9, 1, 120)]
        self.step(9, 1, 30, price=101.5)
        self.assertEqual((self.rows()[("9101", "a")]["time"], self.watch()["9101"]["sold"]), ("09:01:30", 420))
        self.restart()
        self.assertEqual(self.rows()[("9101", "a")]["time"], "09:01:30")                # 還沒跑第一輪：先讀資料庫
        self.bars["9101"] = [_bar(10, 0, 90)]
        self.step(10, 0, 5, price=99.0, volume=2000)
        r = self.rows()
        self.assertEqual({k: (r[("9101", k)]["time"], r[("9101", k)]["late"], r[("9101", k)]["price"]) for k in "ac"}, {"a": ("09:01:30", 0, 101.5), "c": ("10:00:05", 1, 99.0)})
        self.assertEqual((self.watch()["9101"]["sold"], self.out()["since"]), (490, "09:01:30"))

    def test_a_failed_write_is_retried(self):
        with patch.object(gp, "_save", side_effect=RuntimeError("locked")), self.assertRaises(RuntimeError):
            self.step(9, 5, 0, price=99.0)
        self.step(9, 5, 5)
        self.restart()
        self.assertEqual(self.rows()[("9101", "c")]["time"], "09:05:00")

    def test_last_values_are_saved_every_3_minutes(self):
        self.step(9, 5, 0, price=103.0)
        with patch.object(gp, "_save", wraps=gp._save) as save:
            self.step(9, 5, 5, price=103.5, volume=1100)
            save.assert_not_called()
            self.step(9, 8, 0, price=104.0, volume=1200)
            save.assert_called_once()
        self.restart()
        self.assertEqual(self.watch()["9101"]["price"], 104.0)

    def test_next_day_starts_empty(self):
        self.step(9, 5, 0, price=99.0)
        early = self.out(now=_at(8, 0, day=5))
        self.assertEqual((early["date"], early["live"], len(early["rows"])), (DAY, False, 2))
        self.assertEqual(self.out(now=_at(8, 30, day=5))["status"], "warming")
        self.watch_list(_item("9102"), day=NEXT, source=DAY, at=_at(8, 31, day=5))
        self.quotes = {"9101": _quote(99.0), "9102": _quote(103.0, volume=10)}
        gp.tick(_at(9, 0, 5, day=5))
        out = self.out(now=_at(9, 0, 6, day=5))
        self.assertEqual((out["status"], out["date"], out["from"], out["rows"], [w[0] for w in out["watch"]], out["since"]), ("ok", NEXT, DAY, [], ["9102"], "09:00:05"))
        self.assertEqual(sorted(self.rows(day=DAY, now=_at(9, 0, 6, day=5))), [("9101", "a"), ("9101", "c")])            # 昨天的還查得到

    def test_a_weekend_shows_the_last_day(self):
        self.step(9, 5, 0, price=99.0)
        out = self.out(now=_at(10, 0, day=9))
        self.assertEqual((out["status"], out["date"], out["live"]), ("ok", DAY, False))


class ForceTests(Base):
    """大單累計：即時的加落盤的（同一分鐘取比較多的）、09:00 起、沒有逐筆是 null。"""

    def setUp(self):
        super().setUp()
        self.watch_list(_item("9101"))
        self.active = {"9101"}
        self.quotes["9101"] = _quote(99.0, opening=100.0)                               # 沒開高：只看得到 b

    def sold(self):
        w = self.watch()["9101"]
        return w["sold"], w["bought"]

    def _save(self, *bars):
        save_main_force_bars("9101", "1m", bars)

    def test_dump_alert(self):
        self.bars["9101"] = [_bar(9, 0, 499)]
        self.e.step(_at(9, 0, 30))
        self.assertEqual(self.rows(), {})
        self.bars["9101"] = [_bar(9, 0, 500)]
        self.e.step(_at(9, 0, 35))
        self.assertEqual({k: (r["time"], r["late"]) for k, r in self.rows().items()}, {("9101", "b"): ("09:00:35", 0)})
        self.quotes["9101"] = _quote(100.0, opening=100.0, volume=1100)
        self.e.step(_at(9, 0, 40))
        self.assertEqual(self.rows()[("9101", "b")]["on"], 0)

    def test_without_ticks_only_a_and_c(self):
        self.active = set()
        self.quotes["9101"] = _quote(99.0)
        self.e.step(_at(9, 0, 30))
        self.assertEqual((sorted(k for _, k in self.rows()), self.sold(), self.watch()["9101"]["live"]), (["a", "c"], (None, None), 0))

    def test_subscribed_but_no_big_orders_yet_is_zero(self):
        self.e.step(_at(9, 0, 30))
        self.assertEqual(self.sold(), (0, 0))

    def test_the_same_minute_counts_once_and_takes_the_bigger_one(self):
        self._save(_bar(9, 0, 100, 10), _bar(9, 1, 50, 5))
        self.bars["9101"] = [_bar(9, 1, 80, 8)]
        self.e.step(_at(9, 1, 30))
        self.assertEqual(self.sold(), (180, 18))
        self._save(_bar(9, 1, 70, 9), _bar(9, 2, 7))
        self.bars["9101"] = [_bar(9, 3, 9)]
        self.e.step(_at(9, 3, 35))                                                      # 之後每分鐘再看一次落盤的
        self.assertEqual(self.sold(), (196, 19))

    def test_restart_in_the_middle_of_a_minute(self):
        """重新啟動那一分鐘：即時的只收到後半段，落盤的（舊的那台存的）比較多。"""
        self._save(_bar(9, 19, 100), _bar(9, 20, 400))
        self.bars["9101"] = [_bar(9, 20, 20)]
        self.e.step(_at(9, 20, 50))
        self.assertEqual((self.sold(), list(self.rows())), ((500, 0), [("9101", "b")]))

    def test_the_total_never_goes_down(self):
        """重新啟動後落盤的讀回來比較少（重新啟動那一分鐘被新的那台蓋掉了）：用記下的。"""
        self.bars["9101"] = [_bar(9, 0, 300, 40)]
        self.e.step(_at(9, 0, 30))
        self.restart()
        self.bars["9101"] = [_bar(9, 0, 20, 50)]
        self.e.step(_at(9, 0, 50))
        self.assertEqual(self.sold(), (300, 50))

    def test_saved_bars_count_before_we_subscribe_again(self):
        """重新啟動後還沒訂回來的那一小段：落盤的先算。"""
        self._save(_bar(9, 0, 500, 60))
        self.active = set()
        self.e.step(_at(9, 5))
        self.assertEqual((self.sold(), self.watch()["9101"]["live"], list(self.rows())), ((500, 60), 0, [("9101", "b")]))

    def test_yesterdays_bars_and_the_closing_match_do_not_count(self):
        self.bars["9101"] = [_bar(13, 29, 900, day=3), _bar(9, 0, 5), _bar(13, 30, 700)]
        self._save(_bar(8, 59, 300))
        self.e.step(_at(9, 0, 30))
        self.assertEqual(self.sold(), (5, 0))

    def test_the_database_is_read_once_then_only_the_last_minutes(self):
        self.watch_list(_item("9101"), _item("9102"))
        for s in range(0, 65, 5):
            self.e.step(_at(9, 30) + timedelta(seconds=s))
        self.assertEqual(self.calls["saved"], [(["9101", "9102"], _ts(9, 0)), (["9101", "9102"], _ts(9, 26))])
        self.watch_list(_item("9101"), _item("9102"), _item("9103"))
        self.e.step(_at(9, 31, 5))
        self.assertEqual(self.calls["saved"][-1], (["9103"], _ts(9, 0)))                # 新加的才從頭讀

    def test_database_error_means_unknown_not_zero(self):
        self.bars["9101"] = [_bar(9, 5, 900)]
        with patch.object(self, "_saved", side_effect=RuntimeError("locked")) as saved:
            self.e._saved_force = saved
            self.e.step(_at(9, 5, 0))
        self.assertEqual((self.sold(), self.rows(), self.watch()["9101"]["price"]), ((None, None), {}, 99.0))
        self.e._saved_force = self._saved
        self.e.step(_at(9, 5, 5))
        self.assertEqual((self.sold(), self.rows()[("9101", "b")]["late"]), ((900, 0), 1))

    def test_the_hub_is_asked_for_the_whole_day_only_when_the_minute_changes(self):
        from market_data_hub import BarAggregator

        agg = BarAggregator(60_000, "1m")
        with patch("market_data_hub.get_market_data_hub", return_value=SimpleNamespace(bars_1m=agg)):
            self.assertEqual(gp._live_force("9101", None), [])
            for i, second in enumerate((0, 30, 70)):
                agg.on_tick("9101", 100.0, 30, _ts(9, 0) + second * 1000, "sell", True, 1.0)
                bars = gp._live_force("9101", _ts(9, 0) if i else None)
                self.assertEqual([(b["ts"], b["main_sell_volume"]) for b in bars], [[(_ts(9, 0), 30)], [(_ts(9, 0), 60)], [(_ts(9, 0), 60), (_ts(9, 1), 30)]][i])


class CloseTests(Base):
    def setUp(self):
        super().setUp()
        self.watch_list(_item("9101"), _item("9102"))
        self.quotes.update({"9101": _quote(99.0), "9102": _quote(103.0)})
        self.e.step(_at(9, 5))

    def _board(self, day=DAY, src="k", **rows):
        ix = band_board.FIELDS
        self.board = {"status": "ok", "date": day, "fields": ix, "rows": [[{"code": c, "src": src, "vol": 5000, **r}.get(f) for f in ix] for c, r in rows.items()]}

    def test_official_close_updates_on_but_adds_nothing(self):
        self._board(**{"9101": {"close": 101.0, "chg": 1.0, "oc": -1.94}, "9102": {"close": 98.0, "chg": -2.0, "oc": -4.85}})
        self.assertEqual(gp.tick(_at(13, 35)), "close")
        self.assertEqual({k: r["on"] for k, r in self.rows(now=_at(14, 0)).items()}, {("9101", "a"): 1, ("9101", "c"): 0})
        w = self.watch(now=_at(14, 0))
        self.assertEqual((w["9101"]["price"], w["9102"]["price"], w["9102"]["chg"]), (101.0, 98.0, -2.0))
        self.assertEqual((self.out(now=_at(14, 0))["live"], self.out(now=_at(14, 0))["asOf"]), (False, "13:35:00"))
        self.restart()
        self.assertEqual(self.rows(now=_at(14, 0))[("9101", "c")]["on"], 0)

    def test_not_official_yet_or_the_wrong_day_changes_nothing(self):
        self._board(src="m", **{"9101": {"close": 105.0, "chg": 5.0, "oc": 1.9}})
        self.assertEqual(gp.tick(_at(13, 35)), "close")
        self.assertEqual(self.rows(now=_at(14, 0))[("9101", "c")]["on"], 1)
        self._board(day=SOURCE, **{"9101": {"close": 105.0, "chg": 5.0, "oc": 1.9}})
        gp._loop_state["checked"] = None
        self.assertEqual(gp.tick(_at(13, 40)), "wait")

    def test_every_5_minutes_until_1730(self):
        self._board()
        self.assertEqual([gp.tick(_at(*t)) for t in ((13, 35), (13, 39, 59), (13, 40), (17, 30), (17, 30, 1), (20, 0))], ["close", "", "close", "close", "", ""])

    def test_never_seen_a_reference_price(self):
        self.watch_list(_item("9103"))
        self._board(**{"9103": {"close": 99.0, "chg": -1.0, "oc": -4.81}})
        self.e.close(_at(14, 0))
        w = self.watch(now=_at(14, 0))["9103"]
        self.assertEqual((w["price"], w["chg"], w["open"], w["ochg"]), (99.0, -1.0, 104.0, 4.0))


class LoopTests(Base):
    def test_only_works_in_session(self):
        self.watch_list(_item("9101"))
        self.quotes["9101"] = _quote(99.0)
        self.assertEqual([gp.tick(_at(*t)) for t in ((8, 59, 59), (9, 0), (13, 34, 59), (9, 0, 0, 3))], ["", "live", "live", ""])

    def test_wakes_up_right_at_the_open(self):
        self.assertEqual([gp._nap(_at(*t)) for t in ((8, 0), (8, 59, 48), (14, 0))], [30, 12.0, 30])

    def test_prune_keeps_45_days(self):
        self.watch_list(_item("9101"))
        self.quotes["9101"] = _quote(99.0)
        self.e.step(_at(9, 5))
        gp.mark_extra(DAY, ["9101"])
        self.assertEqual(gp.prune(date(2027, 1, 4) + timedelta(days=45)), 0)
        self.assertEqual(gp.prune(date(2027, 1, 4) + timedelta(days=46)), 2)
        with get_connection() as connection:
            self.assertEqual([connection.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("gap_pops", "gap_pop_watch", "gap_pop_days", "gap_pop_extra")], [0, 0, 0, 0])

    def test_switch_off(self):
        self.watch_list(_item("9101"))
        with patch.dict(os.environ, {"HANSTOCK_GAP_POPS_ENABLED": "0"}), patch.object(gp.threading, "Thread") as thread:
            self.assertEqual((gp.start_gap_pops_collector(), self.out()["status"], self.out()["watch"]), (False, "off", []))
            thread.assert_not_called()

    def test_start_runs_two_threads_once(self):
        import mrl_daily_live

        with patch.object(gp.threading, "Thread") as thread, patch.dict(gp._status, {"running": False}):
            self.assertEqual((gp.start_gap_pops_collector(), gp.start_gap_pops_collector()), (True, False))
            self.assertEqual(sorted(c.kwargs["name"] for c in thread.call_args_list), ["gap-pops", "gap-pops-list"])
        self.assertIn(self.e.on_shared_quotes, mrl_daily_live._quote_listeners)
        mrl_daily_live.remove_quote_listener(self.e.on_shared_quotes)

    def test_started_with_the_other_collectors(self):
        import persistent_app

        self.assertRegex(inspect.getsource(persistent_app._persistent_lifespan), r"(?m)^ +start_gap_pops_collector\(\)")

    def test_default_quotes_are_formal_trades_or_the_exchange(self):
        with (patch.object(band_board, "_refresh_market") as refresh, patch("turnover_rank._live_memo", {"date": DAY, "quotes": {"9101": {"close": 99.0, "volume": 10, "prevClose": 100.0, "open": 103.0}}}),
              patch("tick_runs.quotes", return_value={"9102": _quote(50.0, opening=None)})):
            got = gp._quotes(DAY, _at(9, 5))
        refresh.assert_called_once()
        self.assertEqual({c: (q["price"], q["open"], q["ref"]) for c, q in got.items()}, {"9101": (99.0, 103.0, 100.0), "9102": (50.0, None, 100.0)})

    def test_endpoint(self):
        import persistent_app

        self.watch_list(_item("9101"), _item("9102", 5.0))
        self.quotes["9101"] = _quote(101.9)
        self.e.step(_at(9, 0, 5))
        client = TestClient(persistent_app.app)
        body = client.get(f"/api/hub/gap-pops?date={DAY}").json()
        self.assertEqual((body["status"], body["date"], body["from"], body["fields"], body["wfields"]), ("ok", DAY, SOURCE, gp.FIELDS, gp.WFIELDS))
        self.assertEqual(body["rows"], [["9101", "測試9101", "a", "09:00:05", 0, 101.9, 1]])
        self.assertEqual(body["watch"], [["9101", "測試9101", 20.0, 1000, 5000, 0, 101.9, 1.9, 103.0, 3.0, -1.07, None, None, 0], ["9102", "測試9102", 5.0, 1000, 5000, 0, *[None] * 7, 0]])
        self.assertEqual(client.get("/api/hub/gap-pops?date=2027-01-03").json()["status"], "none")
        self.assertEqual(client.get("/api/hub/gap-pops?date=0104").status_code, 422)


if __name__ == "__main__":
    unittest.main()
