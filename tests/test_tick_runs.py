"""連次連量、買賣盤竭盡（tick_runs.py）。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import database
import tick_runs as tr
from database import get_connection, initialize_database
from otc_index import TW_TZ

DAY = "2026-12-14"


def _ms(hh, mm, ss=0, day=14):
    return int(datetime(2026, 12, day, hh, mm, ss, tzinfo=TW_TZ).timestamp() * 1000)


class TickRunTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        tr._table_ready = False
        tr._past_cache.clear()
        self.m = tr.RunMonitor()
        self.mon = patch.object(tr, "monitor", self.m)
        self.mon.start()
        self.total = {}

    def tearDown(self):
        self.mon.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()
        tr._table_ready = False

    def _t(self, side, price=100.0, lots=20, ts=None, code="9101", ref=100.0, closing=False):
        self.total[code] = self.total.get(code, 0) + lots
        self.m.on_trade(code, side, price, lots, self.total[code], ts or _ms(9, 30), {"price_chg": price - ref, "open": 101.5}, closing)

    def _row(self, code="9101"):
        _day, rows = self.m.rows()
        return dict(zip(tr.FIELDS, next(r for r in rows if r[0] == code)))

    def test_counts_same_side_trades(self):
        for side in ("buy", "sell", "sell", "sell"):
            self._t(side, lots=5)
        r = self._row()
        self.assertEqual((r["side"], r["n"], r["lots"], r["amt"], r["lit"]), (-1, 3, 15, 150, 0))

    def test_an_undecided_trade_clears_the_run_without_an_exhaustion(self):
        for _ in range(12):
            self._t("buy")
        self._t("neutral")
        r = self._row()
        self.assertEqual((r["side"], r["n"], r["lots"], r["lit"], r["xSide"]), (0, 0, 0, 0, 0))
        self._t("sell")
        self.assertEqual((self._row()["n"], self._row()["xSide"]), (1, 0))

    def test_lit_needs_ten_trades_and_ten_million(self):
        self.assertEqual([tr.lit(9, 1e7), tr.lit(10, 1e7), tr.lit(10, 9_999_999), tr.lit(1, 2e7)], [1, 2, 0, 1])

    def test_exhaustion_when_a_lit_run_is_broken(self):
        for _ in range(10):
            self._t("buy")                                  # 10 筆 × 20 張 × 100 元＝2,000 萬
        self.assertEqual(self._row()["lit"], 2)
        self.assertEqual(self._row()["xSide"], 0)
        self._t("sell", price=99.5, lots=1, ts=_ms(9, 31, 5))
        r = self._row()
        self.assertEqual((r["side"], r["n"], r["lit"]), (-1, 1, 0))
        self.assertEqual((r["xSide"], r["xTime"], r["xPrice"], r["xn"], r["xLots"], r["xAmt"], r["xBuy"], r["xSell"]), (1, "09:31:05", 99.5, 10, 200, 2000, 1, 0))

    def test_a_run_that_was_not_lit_is_not_an_exhaustion(self):
        for _ in range(9):
            self._t("sell")
        self._t("buy")
        self.assertEqual(self._row()["xSide"], 0)

    def test_sell_side_mirrors(self):
        for _ in range(12):
            self._t("sell")
        self._t("buy")
        r = self._row()
        self.assertEqual((r["xSide"], r["xBuy"], r["xSell"]), (-1, 0, 1))

    def test_limit_lock_is_ignored(self):
        for price in (110.0, 90.0):                         # 鎖漲停、鎖跌停
            code = str(int(price))
            for _ in range(12):
                self._t("sell", price=price, code=code)
            self._t("buy", price=price, code=code)
            self.assertEqual(self._row(code)["xSide"], 0, price)
        for _ in range(12):
            self._t("buy", price=109.5, code="up")
        self._t("sell", price=110.0, code="up")             # 熄燈那一筆在漲停價
        self.assertEqual(self._row("up")["xSide"], 0)

    def test_trades_at_the_limit_never_build_a_run(self):
        """鎖住時的成交不算連次：打開那一刻（離開漲跌停價一筆、再來一筆反方向）不能變成一次很大的竭盡。"""
        for code, limit, side, other, off in (("up", 110.0, "sell", "buy", 109.5), ("down", 90.0, "buy", "sell", 90.1)):
            for _ in range(40):
                self._t(side, price=limit, lots=50, code=code)
            r = self._row(code)
            self.assertEqual((r["side"], r["n"], r["lit"], r["price"]), (0, 0, 0, limit))
            self._t(side, price=off, lots=50, code=code)
            self._t(other, price=off, lots=50, code=code)
            self.assertEqual((self._row(code)["n"], self._row(code)["xSide"]), (1, 0))

    def test_missing_trades_start_the_run_over(self):
        for _ in range(9):
            self._t("buy")
        self.total["9101"] += 8000                          # 斷線漏掉的
        self._t("buy")
        self.assertEqual((self._row()["n"], self.m.gaps), (1, 1))
        self._t("sell")
        self.assertEqual(self._row()["xSide"], 0)
        for _ in range(12):
            self._t("buy")
        self.total["9101"] += 8000
        self._t("sell", closing=True)                       # 收盤撮合只更新價位，連次留著
        self.assertEqual((self._row()["n"], self.m.gaps), (12, 1))

    def test_closing_match_only_updates_price_and_volume(self):
        for _ in range(12):
            self._t("buy")
        self._t("sell", price=98.0, lots=500, ts=_ms(13, 30), closing=True)
        r = self._row()
        self.assertEqual((r["side"], r["n"], r["xSide"], r["price"]), (1, 12, 0, 98.0))
        self.assertEqual(self.m.quotes(DAY)["9101"], {"price": 98.0, "ref": 100.0, "open": 101.5, "volume": 740.0, "src": "t"})
        self.assertEqual(self.m.quotes("2026-12-15"), {})

    def test_replayed_trades_are_not_counted_twice(self):
        for _ in range(3):
            self._t("buy")
        self.m.on_trade("9101", "buy", 100.0, 20, 40, _ms(9, 30), {"price_chg": 0})
        self.assertEqual(self._row()["n"], 3)

    def test_saved_with_later_prices_and_the_closing_run(self):
        for _ in range(10):
            self._t("buy", ts=_ms(9, 30))
        self._t("sell", price=99.0, ts=_ms(9, 31))
        self.assertEqual(self.m.flush(_ms(9, 31, 5)), {"new": 1, "after": 0, "last": 1})
        self._t("sell", price=98.0, ts=_ms(9, 35))
        self.m.flush(_ms(9, 36, 2))
        self._t("sell", price=97.0, ts=_ms(9, 45))
        self.m.flush(_ms(9, 46, 2))
        self._t("sell", price=96.0, ts=_ms(10, 0))
        self.m.flush(_ms(10, 1, 2))
        self.assertEqual(self.m.flush(_ms(10, 2))["last"], 0)                             # 3 分鐘存一次
        self._t("neutral", price=95.5, ts=_ms(10, 3), code="9102")                        # 連次是 0 的也要存（價位）
        self.assertEqual(self.m.flush(_ms(10, 5))["last"], 1)                             # 只寫有變的
        self.assertEqual(self.m.flush(_ms(10, 9))["last"], 0)
        with get_connection() as connection:
            r = dict(connection.execute("SELECT * FROM tick_exhausts").fetchone())
        self.assertEqual((r["side"], r["price"], r["p5"], r["p15"], r["p30"]), (1, 99.0, 98.0, 97.0, 96.0))
        live = tr.payload()["rows"]
        self.assertEqual(tr._saved_rows(DAY), live)                                      # 切前一天看到的＝那天收盤時的樣子
        self.assertEqual(tr.events_payload(DAY)["rows"][0][:4], ["9101", _ms(9, 31), 1, 99.0])

    def test_overnight_the_last_day_is_not_live(self):
        """半夜到隔天第一筆成交以前手上還是昨天的：不是即時、不能拿現在幾點當它的時間（不然「10 分鐘內」會整天都算）。"""
        self._t("buy", ts=_ms(13, 20))
        out = tr.payload(now=datetime(2026, 12, 14, 13, 21, 5, tzinfo=TW_TZ))
        self.assertEqual((out["date"], out["live"], out["asOf"]), (DAY, True, "13:21:05"))
        out = tr.payload(now=datetime(2026, 12, 15, 8, 30, tzinfo=TW_TZ))
        self.assertEqual((out["status"], out["date"], out["live"], out["asOf"], out["count"]), ("ok", DAY, False, None, 1))

    def test_late_exhaustion_uses_the_closing_price(self):
        for _ in range(10):
            self._t("buy", ts=_ms(13, 20))
        self._t("sell", price=99.0, ts=_ms(13, 21))
        self.m.flush(_ms(13, 31, 10))
        self._t("sell", price=95.0, ts=_ms(13, 32, 10), closing=True)                      # 收盤撮合有時晚一兩分鐘
        self.m.flush(_ms(13, 35, 10))
        with get_connection() as connection:
            r = connection.execute("SELECT p5, p15, p30 FROM tick_exhausts").fetchone()
        self.assertEqual(tuple(r), (99.0, 95.0, 95.0))

    def test_restart_reads_todays_events_back(self):
        for _ in range(10):
            self._t("buy")
        self._t("sell", price=99.0)
        self.m.flush(_ms(9, 31))
        fresh = tr.RunMonitor()
        with patch.object(tr.time, "time", lambda: _ms(9, 32) / 1000):
            self.assertEqual(fresh.restore(DAY), 1)
        with patch.object(tr, "monitor", fresh):
            r = dict(zip(tr.FIELDS, fresh.rows()[1][0]))
            self.assertEqual((r["side"], r["n"], r["price"], r["xSide"], r["xBuy"]), (-1, 1, 99.0, 1, 1))   # 還沒有新成交：先列關機前存的
            self.assertEqual(tr.payload()["date"], DAY)
            self.assertEqual(fresh.quotes(DAY), {})                                       # 那個價是舊的，不當報價
        for _ in range(10):
            fresh.on_trade("9101", "sell", 99.0, 20, 0, _ms(9, 33), {"price_chg": -1.0})
        fresh.on_trade("9101", "buy", 99.0, 20, 0, _ms(9, 33), {"price_chg": -1.0})
        r = dict(zip(tr.FIELDS, fresh.rows()[1][0]))
        self.assertEqual((r["xSide"], r["xBuy"], r["xSell"]), (-1, 1, 1))
        fresh.flush(_ms(9, 36))
        with get_connection() as connection:
            self.assertEqual(connection.execute("SELECT p5 FROM tick_exhausts WHERE side = 1").fetchone()[0], 99.0)

    def test_a_new_day_starts_over_and_old_ticks_are_ignored(self):
        for _ in range(10):
            self._t("buy")
        self._t("sell")
        self.total.clear()
        self._t("buy", ts=_ms(9, 0, day=15))
        r = self._row()
        self.assertEqual((r["n"], r["xSide"]), (1, 0))
        self._t("buy", ts=_ms(9, 0, day=14))
        self.assertEqual(self._row()["n"], 1)
        self.assertEqual(self.m.flush(_ms(9, 1, day=15))["new"], 1)                      # 前一天還沒寫的照樣記在前一天
        with get_connection() as connection:
            self.assertEqual(connection.execute("SELECT trade_date FROM tick_exhausts").fetchone()[0], DAY)

    def test_write_failure_keeps_the_events(self):
        for _ in range(10):
            self._t("buy")
        self._t("sell")
        broken = lambda: patch.object(tr, "get_connection", side_effect=RuntimeError("locked"))
        tr._schema()
        with broken():
            self.assertRaises(RuntimeError, self.m.flush, _ms(9, 31))
        self.assertEqual(self.m.flush(_ms(9, 31))["new"], 1)
        self._t("sell", price=98.0, ts=_ms(9, 34))
        with broken():
            self.assertRaises(RuntimeError, self.m.flush, _ms(9, 35, 2))
        self._t("sell", price=95.0, ts=_ms(9, 40))
        self.assertEqual(self.m.flush(_ms(9, 40))["after"], 1)
        with get_connection() as connection:
            self.assertEqual(connection.execute("SELECT p5 FROM tick_exhausts").fetchone()[0], 98.0)   # 到時間那一刻的價，不是重寫時的

    def _restart(self, hh, mm, ss=0):
        fresh = tr.RunMonitor()
        with patch.object(tr.time, "time", lambda: _ms(hh, mm, ss) / 1000):
            fresh.restore(DAY)
        return fresh

    def test_restart_keeps_the_last_run_until_the_next_trade(self):
        for _ in range(12):
            self._t("buy")
        self._t("buy", code="9102")
        with patch.object(tr, "_started", True), patch.object(tr.time, "time", lambda: _ms(9, 31) / 1000):
            tr.flush_on_exit()
        self.m = self._restart(9, 32)
        self.assertEqual((self._row()["n"], self._row()["lit"]), (12, 2))
        self._t("sell")                                     # 重開機後第一筆：重新數，不算竭盡
        self.assertEqual((self._row()["side"], self._row()["n"], self._row()["xSide"], self.m.gaps), (-1, 1, 0, 0))
        self._t("sell", price=97.0, ts=_ms(13, 30), code="9102", closing=True)
        self.assertEqual((self._row("9102")["n"], self._row("9102")["price"]), (1, 97.0))
        self.assertEqual(self.m.flush(_ms(13, 31))["last"], 2)
        self.assertEqual([r[2] for r in tr._saved_rows(DAY)], [1, 1])

    def test_a_price_due_right_after_a_restart_waits_for_the_first_trade(self):
        for _ in range(10):
            self._t("buy")
        self._t("sell", ts=_ms(9, 31))
        self.m.flush(_ms(9, 31, 5))
        self.m = self._restart(9, 35, 30)
        self.assertEqual(self.m.flush(_ms(9, 36, 5))["after"], 0)
        self._t("sell", price=98.0, ts=_ms(9, 36, 9))
        self.assertEqual(self.m.flush(_ms(9, 36, 15))["after"], 1)
        self.m = self._restart(9, 45, 30)
        self.assertEqual(self.m.flush(_ms(9, 47, 5))["after"], 0)                         # 超過一分鐘：不補
        self._t("sell", price=97.0, ts=_ms(9, 47, 6))
        self.assertEqual(self.m.flush(_ms(9, 47, 15))["after"], 0)

    def test_nothing_is_written_before_todays_records_are_read_back(self):
        for _ in range(10):
            self._t("buy")
        self._t("sell")
        with patch.object(self.m, "restore", side_effect=RuntimeError("locked")), patch.object(self.m, "flush") as flush:
            self.assertRaises(RuntimeError, tr._round)
            flush.assert_not_called()
        tr._round()
        self.assertTrue(self.m.restored)
        with patch.object(self.m, "restore") as restore:
            tr._round()
            restore.assert_not_called()
        with get_connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tick_exhausts").fetchone()[0], 1)
        self.assertEqual(self._row()["xBuy"], 1)

    def test_nothing_piles_up_when_the_collector_is_off(self):
        self.m.recording = False
        for _ in range(10):
            self._t("buy")
        self._t("sell")
        self.assertEqual((self.m._new, self.m._due, self._row()["xSide"]), ([], [], 1))
        self.assertIn("9101", self.m.quotes(DAY))           # 位階那邊還是要用的報價照樣有

    def test_days_without_records(self):
        self.assertEqual(tr.payload("2026-12-01")["status"], "none")
        self.assertEqual(tr.payload()["status"], "none")

    def test_prune(self):
        for _ in range(10):
            self._t("buy")
        self._t("sell")
        self.m.flush(_ms(9, 31))
        self.assertEqual(tr.prune(45, today="2027-01-20"), 0)
        self.assertEqual(tr.prune(45, today="2027-02-20"), 1)


class HubHookTests(unittest.TestCase):
    def test_only_formal_trades_reach_the_monitor(self):
        from market_data_hub import MarketDataHub

        seen = []
        hub = MarketDataHub()

        class Spy:
            def on_trade(self, code, side, price, lots, total, ts, tick, closing=False):
                seen.append((side, price, lots, total, closing))

        def tick(hh, mm, price, **kw):
            t = datetime(2026, 12, 14, hh, mm, 1, tzinfo=TW_TZ)
            return {"code": "9101", "close": price, "volume": 2, "total_volume": 10, "tick_type": 1, "tick_time": t.isoformat(), **kw}

        with patch.object(tr, "monitor", Spy()):
            hub.on_stock_tick(tick(8, 50, 1.0, simtrade=True))
            hub.on_stock_tick(tick(9, 5, 2.0))
            hub.on_stock_tick(tick(9, 6, 3.0, intraday_odd=True))
            hub.on_stock_tick(tick(13, 27, 4.0, simtrade=True))
            hub.on_stock_tick(tick(13, 30, 5.0, tick_type=2))
            hub.on_stock_tick(tick(14, 0, 6.0))
        self.assertEqual(seen, [("buy", 2.0, 2, 10, False), ("sell", 5.0, 2, 10, True)])


if __name__ == "__main__":
    unittest.main()
