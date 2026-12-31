"""盤中選股跳窗（pick_pops.py）：規則、第一次的時間、掉出去又回來、重新啟動、紅線、共用報價、換日、收盤後、端點。"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import band_board
import database
import pick_pops as pp
from database import get_connection, initialize_database
from otc_index import TW_TZ

DAY, NEXT = "2026-12-14", "2026-12-15"                      # 週一、週二
SHARES = {c: 10_000_000 for c in ("9101", "9102", "9103", "9104", "9105")}      # 1 萬張：量 1,000 張＝週轉率 10%


def _at(hh, mm, ss=0, day=14):
    return datetime(2026, 12, day, hh, mm, ss, tzinfo=TW_TZ)


def _q(**kw):
    """剛好踩在「資金關注焦點」每一條門檻上的一檔。"""
    return {"close": 102.0, "chg": 3.0, "vol": 1000, "av": 300, "oc": 2.0, "vol1": 500, "chg1": 4.99, **kw}


HOT = {"chg1": 8.5, "oc": 1.49, "vol1": 5000}               # 剛好符合「大量換手高危」①


def _flip(code="9103", kind="firstUp", first=None, status="live", price=50.0):
    return {"code": code, "kind": kind, "firstTs": int(first.timestamp() * 1000) if first else None, "status": status, "price": price}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        pp._table_ready = False
        pp._loop_state.update({"pruned": None, "checked": None})
        self.stocks, self.flips, self.shares, self.board = {}, [], dict(SHARES), {}
        self.calls = {"board": 0, "shares": 0}
        self.restart()

    def tearDown(self):
        self.engine_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()
        pp._table_ready = False

    def restart(self):
        """重新啟動：記憶體的都沒了，資料庫還在。"""
        if getattr(self, "engine_patch", None):
            self.engine_patch.stop()
        self.e = pp.PopEngine(self._board, lambda day, now: self.flips, self._shares)
        self.engine_patch = patch.object(pp, "engine", self.e)
        self.engine_patch.start()

    def _shares(self, codes):
        self.calls["shares"] += 1
        return {c: self.shares[c] for c in codes if c in self.shares}

    def _board(self, now):
        self.calls["board"] += 1
        rows = [[code, f"測試{code}", *(q.get(f) for f in band_board.FIELDS[2:])] for code, q in self.stocks.items()]
        m = now.hour * 60 + now.minute
        return {"status": "ok", "date": now.date().isoformat(), "live": m < 14 * 60, "session": m < 13 * 60 + 30, "fields": band_board.FIELDS, "rows": rows, **self.board}

    def rows(self, now=None, day=None):
        out = pp.payload(day, now=now or _at(10, 0))
        return [dict(zip(out["fields"], r)) for r in out["rows"]]

    def one(self, code, kind, **kw):
        return next((r for r in self.rows(**kw) if (r["code"], r["kind"]) == (code, kind)), None)


class RuleTests(unittest.TestCase):
    def _judge(self, lots=10_000, session=True, **kw):
        return pp.judge(_q(**kw), lots, session)

    def test_focus_on_every_threshold_and_just_below(self):
        self.assertEqual(self._judge(), "f")
        for kw in ({"vol": 999}, {"vol1": 501}, {"vol1": 0}, {"vol1": None}, {"oc": 1.99}, {"oc": None}, {"chg1": 5.0}, {"chg1": None}):
            self.assertEqual(self._judge(**kw), "", kw)
        self.assertEqual(self._judge(lots=0), "")                                       # 沒有發行股數

    def test_risky_after_a_near_limit_up(self):
        self.assertEqual(self._judge(**HOT), "h")
        self.assertEqual(self._judge(**{**HOT, "oc": -6.0}), "h")
        for kw in ({"chg1": 8.49}, {"oc": 1.5}, {"oc": None}, {"vol": 999}):
            self.assertEqual(self._judge(**{**HOT, **kw}), "", kw)

    def test_risky_when_near_limit_down(self):
        down = {"chg1": 5.0, "chg": -9.5, "oc": 3.0}
        self.assertEqual(self._judge(**down), "h")
        for kw in ({"chg1": 4.99, "vol1": 5000}, {"chg": -9.49}, {"chg": None}):
            self.assertEqual(self._judge(**{**down, **kw}), "", kw)

    def test_volume_gate_uses_the_average_only_in_session(self):
        small = {"vol": 499, "vol1": 100}
        self.assertEqual(self._judge(lots=1000, **small, av=500), "f")
        self.assertEqual(self._judge(lots=1000, **small, av=499), "")
        self.assertEqual(self._judge(lots=1000, **small, av=None), "")
        self.assertEqual(self._judge(lots=1000, session=False, **small, av=500), "")
        self.assertEqual(self._judge(lots=1000, session=False, vol=500, vol1=100), "f")

    def test_shares_round_to_lots_like_the_page(self):
        self.assertEqual([pp.lots_of(x) for x in (1499, 1500, 2500, 0, None)], [1, 2, 3, 0, 0])


class SharedQuoteTests(Base):
    def _shared(self, at, day=DAY, **kw):
        self.e.on_shared_quotes(day, at, {"9101": {"price": 105.0, "high": 106.0, "low": 99.0, "volume": 1200, "open": 100.0, "ref": 98.0, **kw}})

    def test_newer_shared_quote_wins(self):
        self.stocks["9101"] = _q(vol=900, oc=1.0)
        self._shared(_at(9, 59, 30))
        self.e.step(_at(10, 0))
        r = self.one("9101", "f")
        self.assertEqual((r["now"], r["vol"], r["chg"], r["turn"], r["vol1"], r["chg1"]), (105.0, 1200, 7.14, 12.0, 500, 4.99))

    def test_smaller_old_or_wrong_day_is_ignored(self):
        self.stocks["9101"] = _q(vol=900)
        for at, day, kw in ((_at(10, 0), DAY, {"volume": 900}), (_at(9, 58, 29), DAY, {}), (_at(9, 59, 30), "2026-12-11", {}), (_at(10, 0), DAY, {"price": 0}), (_at(10, 0), DAY, {"volume": None})):
            self._shared(at, day, **kw)
            self.e.step(_at(10, 0))
            self.assertEqual(self.rows(), [], (at, day, kw))
        self._shared(_at(9, 58, 30))                                                    # 剛好 90 秒還算
        self.e.step(_at(10, 0))
        self.assertEqual(len(self.rows()), 1)

    def test_older_board_quote_does_not_take_the_values_back(self):
        """最小阻力線 13:31 停：之後退回位階那份，證交所的還停在比較早的時候 → 記下的不動，等官方日K。"""
        self.stocks["9101"] = _q(vol=900, oc=1.0, close=101.0, chg=2.0, src="m")
        self._shared(_at(13, 30, 50))
        for t in (_at(13, 30, 55), _at(13, 32, 25), _at(13, 35, 5)):
            pp.tick(t)
            r = self.one("9101", "f")
            self.assertEqual((r["on"], r["now"], r["vol"], r["turn"]), (1, 105.0, 1200, 12.0), t)
        self.restart()
        pp._loop_state["checked"] = None
        pp.tick(_at(13, 40, 5))                                                         # 重新啟動讀回來的也一樣
        self.assertEqual((self.one("9101", "f")["on"], self.one("9101", "f")["vol"]), (1, 1200))
        self.stocks["9101"] = _q(vol=1190, oc=1.0, close=101.0, chg=2.0, src="k")       # 官方日K的量少一點：照官方的
        pp.tick(_at(14, 30))
        r = self.one("9101", "f")
        self.assertEqual((r["on"], r["now"], r["vol"]), (0, 101.0, 1190))

    def test_no_reference_price_keeps_the_change(self):
        r = pp.fresher(_q(vol=900), {"price": 105.0, "volume": 1200, "open": 100.0, "ref": None})
        self.assertEqual((r["chg"], r["oc"]), (3.0, 5.0))

    def test_open_filled_with_the_price_is_not_trusted(self):
        q = {"price": 105.0, "volume": 1200, "open": 105.0, "ref": 98.0}
        self.assertAlmostEqual(pp.fresher(_q(vol=900), q)["oc"], 5.0, places=2)         # 位階那份：102 比開盤高 2%＝開盤 100
        self.assertIsNone(pp.fresher(_q(vol=900, oc=None), q)["oc"])


class RoundTests(Base):
    def test_first_time_and_price_stay_when_it_drops_out_and_comes_back(self):
        self.stocks["9101"] = _q(vol=900)
        self.e.step(_at(9, 0, 5))
        self.assertEqual(self.rows(), [])
        self.stocks["9101"] = _q(close=103.0)
        self.e.step(_at(9, 0, 15))
        self.stocks["9101"] = _q(oc=1.0, close=101.0, chg=2.0)
        self.e.step(_at(9, 0, 25))
        r = self.one("9101", "f")
        self.assertEqual((r["name"], r["time"], r["late"], r["price"], r["on"], r["now"], r["chg"], r["turn"]), ("測試9101", "09:00:15", 0, 103.0, 0, 101.0, 2.0, 10.0))
        self.stocks["9101"] = _q(close=110.0)
        self.e.step(_at(9, 0, 35))
        r = self.one("9101", "f")
        self.assertEqual((r["time"], r["price"], r["on"], r["now"]), ("09:00:15", 103.0, 1, 110.0))
        out = pp.payload(now=_at(9, 0, 36))
        self.assertEqual((out["status"], out["date"], out["live"], out["asOf"], out["since"]), ("ok", DAY, True, "09:00:35", "09:00:05"))

    def test_newest_first(self):
        self.stocks["9101"] = _q()
        self.e.step(_at(9, 0, 5))
        self.stocks["9102"] = _q(**HOT)
        self.e.step(_at(9, 0, 15))
        self.assertEqual([(r["code"], r["kind"]) for r in self.rows()], [("9102", "h"), ("9101", "f")])

    def test_late_only_when_nobody_was_looking(self):
        self.stocks.update({"9101": _q(), "9102": _q(vol=900), "9103": _q(vol=900)})
        self.e.step(_at(9, 1, 59))
        self.assertEqual(self.one("9101", "f")["late"], 0)
        self.stocks["9102"] = _q()
        self.e.step(_at(9, 2, 9))
        self.assertEqual(self.one("9102", "f")["late"], 0)
        self.stocks["9103"] = _q()
        self.e.step(_at(9, 4, 10))                                                      # 中間斷了 121 秒
        self.assertEqual(self.one("9103", "f")["late"], 1)

    def test_starting_late_marks_the_first_round(self):
        self.stocks.update({"9101": _q(), "9102": _q(vol=900)})
        self.e.step(_at(9, 45))
        self.stocks["9102"] = _q()
        self.e.step(_at(9, 45, 10))
        self.assertEqual((self.one("9101", "f")["late"], self.one("9102", "f")["late"]), (1, 0))

    def test_a_stock_whose_quote_comes_a_round_later_is_still_late(self):
        """重新啟動：第一輪只有訂逐筆的有報價，證交所那份晚一兩輪才到——一看到就已經符合的，真正的時間更早。"""
        self.stocks["9101"] = _q(vol=900)
        self.e.step(_at(10, 0, 40))
        self.stocks["9102"] = _q()
        self.e.step(_at(10, 1, 0))
        self.assertEqual((self.one("9102", "f")["time"], self.one("9102", "f")["late"]), ("10:01:00", 1))
        self.stocks["9101"] = _q()                                                      # 一直看著的那一檔不算
        self.e.step(_at(10, 1, 10))
        self.assertEqual(self.one("9101", "f")["late"], 0)

    def test_not_knowing_is_not_the_same_as_dropping_out(self):
        self.stocks["9101"] = _q()
        self.e.step(_at(9, 0, 5))
        self.stocks["9101"] = _q(oc=None)                                               # 這一輪沒有開盤價
        self.e.step(_at(9, 0, 15))
        self.assertEqual(self.one("9101", "f")["on"], 1)
        self.restart()
        self.stocks = {"9102": _q(vol=900)}
        self.e.step(_at(10, 0))
        self.stocks.update({"9101": _q(close=105.0), "9103": _q()})
        with patch.object(self.e, "_shares", side_effect=RuntimeError("locked")), self.assertLogs(pp.logger, "WARNING"):
            self.e.step(_at(10, 0, 10))                                                 # 第二批的發行股數讀不到
        self.assertEqual((self.one("9101", "f")["on"], self.one("9101", "f")["now"], self.one("9103", "f")), (1, 105.0, None))
        for m in range(1, 6):
            self.e.step(_at(10, m, 10))
        self.assertEqual((self.one("9103", "f")["time"], self.one("9103", "f")["late"]), ("10:05:10", 1))
        self.stocks["9101"] = _q(oc=1.0)
        self.e.step(_at(10, 5, 20))
        self.assertEqual(self.one("9101", "f")["on"], 0)

    def test_restart_reads_the_day_back(self):
        self.stocks["9101"] = _q(close=103.0)
        self.e.step(_at(9, 0, 5))
        self.restart()
        self.assertEqual(self.one("9101", "f")["time"], "09:00:05")                     # 還沒跑第一輪：先讀資料庫
        self.stocks["9102"] = _q()
        self.e.step(_at(10, 0))
        a, b = self.one("9101", "f"), self.one("9102", "f")
        self.assertEqual((a["time"], a["late"], a["price"], a["now"]), ("09:00:05", 0, 103.0, 103.0))
        self.assertEqual((b["time"], b["late"]), ("10:00:00", 1))
        self.assertEqual(pp.payload(now=_at(10, 0))["since"], "09:00:05")

    def test_a_failed_write_is_retried(self):
        self.stocks["9101"] = _q()
        with patch.object(pp, "_save", side_effect=RuntimeError("locked")), self.assertRaises(RuntimeError):
            self.e.step(_at(9, 0, 5))
        self.e.step(_at(9, 0, 15))
        self.restart()
        self.assertEqual(self.one("9101", "f")["time"], "09:00:05")

    def test_writes_only_what_changed_until_three_minutes(self):
        self.stocks["9101"] = _q()
        saved = []
        with patch.object(pp, "_save", side_effect=lambda info, rows: saved.append((info[2], [r["code"] for r in rows]))):
            self.e.step(_at(9, 0, 5))
            self.stocks["9101"] = _q(close=104.0)
            self.e.step(_at(9, 0, 15))
            self.stocks["9102"] = _q()
            self.e.step(_at(9, 0, 25))
            self.e.step(_at(9, 3, 5))
        self.assertEqual([(a, sorted(c)) for a, c in saved], [("09:00:05", ["9101"]), ("09:00:25", ["9102"]), ("09:03:05", ["9101", "9102"])])

    def test_zero_or_missing_price_and_volume_are_skipped(self):
        self.stocks.update({"9101": _q(close=0), "9102": _q(vol=0), "9103": _q(vol=None), "9104": _q(close=None)})
        self.assertEqual(self.e.step(_at(9, 0, 5)), {"rows": 0, "new": 0})

    def test_missing_from_one_round_changes_nothing(self):
        self.stocks["9101"] = _q()
        self.e.step(_at(9, 0, 5))
        self.stocks.clear()
        self.e.step(_at(9, 0, 15))
        self.assertEqual(self.one("9101", "f")["on"], 1)

    def test_yesterdays_board_does_not_count(self):
        self.stocks["9101"] = _q()
        for board in ({"live": False}, {"date": "2026-12-11", "live": False}, {"status": "warming"}):
            self.board = board
            self.assertIsNone(self.e.step(_at(9, 0, 5)))
        self.assertEqual(pp.payload(now=_at(9, 0, 6))["status"], "none")

    def test_a_stock_that_trades_later_gets_its_shares_then(self):
        self.stocks["9101"] = _q(vol=900)
        self.e.step(_at(9, 0, 5))
        self.stocks["9102"] = _q()                                                      # 開盤後才有第一筆成交
        for s in (15, 25, 35):
            self.e.step(_at(9, 0, s))
        self.assertEqual((self.one("9102", "f")["time"], self.calls["shares"]), ("09:00:15", 2))

    def test_shares_once_a_day_and_retry_after_five_minutes(self):
        self.stocks["9101"], self.shares = _q(), {}
        self.e.step(_at(9, 0, 5))
        self.e.step(_at(9, 5, 4))
        self.assertEqual((self.calls["shares"], self.rows()), (1, []))
        self.shares = dict(SHARES)
        self.e.step(_at(9, 5, 5))
        self.e.step(_at(9, 5, 15))
        self.assertEqual((self.calls["shares"], self.one("9101", "f")["late"]), (2, 1))    # 讀到以前沒辦法比：真正的時間更早


class FlipTests(Base):
    def setUp(self):
        super().setUp()
        self.stocks["9103"] = _q(vol=600, oc=0.0, close=52.0)

    def test_uses_the_first_time_flip_live_saw_it(self):
        self.flips = [_flip(first=_at(9, 13, 23)), _flip(kind="flipUp", first=_at(9, 20))]
        self.e.step(_at(9, 45))                                                         # 晚啟動：不用猜
        u, v = self.one("9103", "u"), self.one("9103", "v")
        self.assertEqual((u["time"], u["late"], u["price"], u["on"], u["now"]), ("09:13:23", 0, 50.0, 1, 52.0))
        self.assertEqual(v["time"], "09:20:00")

    def test_gone_and_back(self):
        self.flips = [_flip(first=_at(9, 13), status="gone")]
        self.e.step(_at(9, 45))
        self.assertEqual(self.one("9103", "u")["on"], 0)
        self.flips = [_flip(first=_at(9, 13))]
        self.e.step(_at(9, 45, 10))
        self.assertEqual((self.one("9103", "u")["on"], self.one("9103", "u")["time"]), (1, "09:13:00"))

    def test_green_lines_close_only_and_unlisted_codes_are_left_out(self):
        self.flips = [_flip(kind="flipDn", first=_at(9, 13)), _flip(kind="firstDn", first=_at(9, 13)), _flip(status="close"),
                      _flip(code="0091", first=_at(9, 13))]                             # ETF 不在位階那份裡
        self.e.step(_at(9, 45))
        self.assertEqual(self.rows(), [])

    def test_waits_for_the_volume_then_uses_that_moment(self):
        self.stocks["9103"]["vol"] = 499
        self.flips = [_flip(first=_at(9, 13))]
        self.e.step(_at(9, 13, 30))
        self.assertEqual(self.rows(), [])
        self.stocks["9103"]["vol"] = 500
        self.e.step(_at(9, 13, 40))
        r = self.one("9103", "u")
        self.assertEqual((r["time"], r["late"], r["price"]), ("09:13:40", 0, 52.0))

    def test_unreadable_flips_do_not_stop_the_other_two(self):
        def boom(day, now):
            raise RuntimeError("locked")
        self.stocks["9101"] = _q()
        self.e._flips = boom
        with self.assertLogs(pp.logger, "WARNING"):
            self.e.step(_at(9, 0, 5))
        self.assertEqual(self.one("9101", "f")["on"], 1)

    def test_official_close_confirms_or_drops(self):
        self.stocks["9104"] = _q(vol=600, oc=0.0)
        self.flips = [_flip(first=_at(9, 13)), _flip(code="9104", first=_at(9, 14), status="gone")]
        pp.tick(_at(9, 45))
        self.flips = [_flip(first=_at(9, 13), status="vanished"), _flip(code="9104", first=_at(9, 14), status="confirmed"),
                      _flip(code="9104", kind="flipUp", first=_at(9, 15), status="confirmed")]
        self.assertEqual(pp.tick(_at(14, 30)), "close")
        self.assertEqual((self.one("9103", "u")["on"], self.one("9104", "u")["on"], self.one("9104", "v")), (0, 1, None))   # 收盤後不新增


class ClockTests(Base):
    def test_only_works_in_the_session_and_after_the_close(self):
        self.stocks["9101"] = _q()
        for t in (_at(0, 5), _at(8, 59, 59), _at(17, 30, 1), _at(23, 0), _at(10, 0, day=12), datetime(2026, 12, 25, 10, 0, tzinfo=TW_TZ)):   # 週六、休市日
            self.assertEqual(pp.tick(t), "")
        self.assertEqual(self.calls["board"], 0)
        self.assertEqual(pp.tick(_at(9, 0)), "live")
        self.assertEqual(pp.tick(_at(13, 34, 59)), "live")

    def test_after_the_close_every_five_minutes_without_new_ones(self):
        self.stocks.update({"9101": _q(), "9102": _q(vol=900)})
        pp.tick(_at(10, 0))
        self.stocks.update({"9101": _q(oc=1.9, close=101.0, vol=1100), "9102": _q()})
        self.assertEqual([pp.tick(_at(13, 35)), pp.tick(_at(13, 39, 59)), pp.tick(_at(13, 40))], ["close", "", "close"])
        self.restart()
        r = self.one("9101", "f", now=_at(20, 0))
        self.assertEqual((r["on"], r["now"], r["vol"], r["turn"]), (0, 101.0, 1100, 11.0))
        self.assertIsNone(self.one("9102", "f"))
        self.assertFalse(pp.payload(now=_at(13, 35))["live"])

    def test_nothing_recorded_means_no_question_after_the_close(self):
        self.assertEqual(pp.tick(_at(13, 35)), "close")
        self.assertEqual(self.calls["board"], 0)
        self.assertEqual(pp.payload(now=_at(13, 36))["status"], "none")

    def test_the_next_day_starts_empty(self):
        self.stocks["9101"] = _q()
        pp.tick(_at(10, 0))
        out = pp.payload(now=_at(0, 30, day=15))
        self.assertEqual((out["date"], out["live"], len(out["rows"])), (DAY, False, 1))
        self.assertEqual(pp.payload(NEXT, now=_at(0, 30, day=15))["status"], "none")
        self.stocks["9101"] = _q(vol=900)
        pp.tick(_at(9, 0, 5, day=15))
        out = pp.payload(now=_at(9, 0, 6, day=15))
        self.assertEqual((out["status"], out["date"], out["live"], out["rows"], out["since"]), ("ok", NEXT, True, [], "09:00:05"))
        self.assertEqual(len(self.rows(day=DAY, now=_at(9, 0, 6, day=15))), 1)          # 昨天的還查得到

    def test_prune_keeps_45_days(self):
        self.stocks["9101"] = _q()
        self.e.step(_at(10, 0))
        base = date.fromisoformat(DAY)
        self.assertEqual((pp.prune(base + timedelta(days=45)), pp.prune(base + timedelta(days=46))), (0, 1))
        with get_connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM pick_pop_days").fetchone()[0], 0)


class SwitchAndEndpointTests(Base):
    def test_switched_off(self):
        with patch.dict(os.environ, {"HANSTOCK_PICK_POPS_ENABLED": "0"}), patch.object(pp.threading, "Thread") as thread:
            self.assertFalse(pp.start_pick_pops_collector())
            thread.assert_not_called()
            self.assertEqual((pp.payload(now=_at(10, 0))["status"], pp.payload(now=_at(10, 0))["rows"]), ("off", []))

    def test_start_listens_to_the_shared_quotes_once(self):
        import mrl_daily_live

        with patch.object(pp.threading, "Thread") as thread, patch.dict(pp._status, {"running": False}):
            self.assertEqual((pp.start_pick_pops_collector(), pp.start_pick_pops_collector()), (True, False))
            thread.return_value.start.assert_called_once()
        self.assertIn(self.e.on_shared_quotes, mrl_daily_live._quote_listeners)
        mrl_daily_live.remove_quote_listener(self.e.on_shared_quotes)

    def test_endpoint(self):
        import persistent_app

        self.stocks["9101"] = _q()
        self.e.step(_at(9, 0, 5))
        client = TestClient(persistent_app.app)
        body = client.get(f"/api/hub/pick-pops?date={DAY}").json()
        self.assertEqual((body["status"], body["date"], body["fields"]), ("ok", DAY, pp.FIELDS))
        self.assertEqual(body["rows"], [["9101", "測試9101", "f", "09:00:05", 0, 102.0, 1, 102.0, 3.0, 1000, 10.0, 500, 4.99]])
        self.assertEqual(client.get("/api/hub/pick-pops?date=2026-12-13").json()["status"], "none")
        self.assertEqual(client.get("/api/hub/pick-pops?date=1214").status_code, 422)


if __name__ == "__main__":
    unittest.main()
