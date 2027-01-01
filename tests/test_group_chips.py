from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import chips_daily
import database
import group_chips as gc
import margin_balance
import sbl_balance
import stair_streak
import stock_models

D = ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]
CODES = ["9101", "9102", "9103"]
CLOSE = {"9101": 100.0, "9102": 50.0, "9103": 10.0}


class GroupChipsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"), patch.object(stair_streak, "_main_now", side_effect=lambda: self.main),
                        patch.object(stair_streak, "main_history", side_effect=lambda: self.main), patch.object(gc, "_counts", side_effect=lambda: self.count)]
        for p in self.patches:
            p.start()
        gc._cache.clear()
        self.main = {"ok": True, "days": D[1:], "rows": {"9101": [10, -20, 30], "9102": [1, 2, 3], "9103": [5, None, 7], "9999": [1000, 1000, 1000]}}
        self.count = {"ok": True, "days": D[2:], "rows": {"9101": [4, -6], "9102": [1, 1]}}
        database.initialize_database()
        with database.get_connection() as c:
            for mod in (stock_models, chips_daily, margin_balance, sbl_balance):
                mod._schema(c)
            c.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, 1, 1, 1, ?, ?)",
                          [(code, f"{d}T00:00:00+00:00", CLOSE[code], 1000) for code in CODES for d in D])

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def inst(self, rows, table="institutional_daily"):
        with database.get_connection() as c:
            if table == "institutional_daily":
                c.executemany("INSERT INTO institutional_daily VALUES (?, ?, 'TSE', '', ?, ?, ?, 0, 't', 't')", rows)
            else:
                c.executemany("INSERT INTO model_inst_daily VALUES (?, ?, ?, ?, ?)", rows)

    def margin(self, rows):
        with database.get_connection() as c:
            c.executemany("INSERT INTO margin_daily VALUES (?, ?, 'TSE', 0, 0, 0, 0, ?, 0, ?, 't', 't')", rows)

    def test_institutions_are_summed_in_lots_and_money(self) -> None:
        self.inst([(D[3], "9101", 2_400, -1_600, 400), (D[3], "9102", 1_400, 1_400, 0), (D[3], "9103", -9_000, 0, 0), (D[3], "9999", 99_000, 99_000, 99_000)])
        got = gc.daily(CODES, D[0])[D[3]]
        self.assertEqual((got["foreignNet"], got["trustNet"], got["dealerNet"]), (2 + 1 - 9, -2 + 1, 0))      # 每檔先變成張再加，跟個股圖對得起來
        self.assertEqual(got["instNet"], 1 + 3 - 9)
        self.assertAlmostEqual(got["foreignAmt"], round((2_400 * 100 + 1_400 * 50 - 9_000 * 10) / 1e8, 3))
        self.assertNotIn("foreignNet", gc.daily(CODES, D[0]).get(D[2], {}))

    def test_official_table_wins_over_backfill(self) -> None:
        self.inst([(D[2], c, 1_000, 0, 0) for c in CODES], "model_inst_daily")
        self.inst([(D[2], "9101", 5_000, 0, 0)])
        self.assertEqual(gc.daily(CODES, D[0])[D[2]]["foreignNet"], 5 + 1 + 1)

    def test_half_published_day_is_left_out(self) -> None:
        self.inst([(D[3], "9102", 1_000, 0, 0), (D[3], "9103", 1_000, 0, 0)])                  # 只有 60／160 的成交值
        self.assertNotIn("foreignNet", gc.daily(CODES, D[0]).get(D[3], {}))
        gc._cache.clear()
        self.inst([(D[3], "9101", 1_000, 0, 0)])
        self.assertEqual(gc.daily(CODES, D[0])[D[3]]["foreignNet"], 3)

    def test_balances_do_not_jump_when_a_member_gets_data_later(self) -> None:
        self.margin([(D[0], "9101", 100, 10), (D[1], "9101", 110, 9), (D[2], "9101", 105, 9), (D[3], "9101", 120, 8),
                     (D[2], "9102", 5000, 50), (D[3], "9102", 5010, 40)])                       # 9102 從第三天才有：前兩天不能少掉 5000
        got = gc.daily(CODES, D[0])
        self.assertEqual([got[d]["marginBal"] for d in D], [5100, 5110, 5105, 5130])
        self.assertEqual([got[d]["shortBal"] for d in D], [60, 59, 59, 48])

    def test_lending_balance_is_in_lots(self) -> None:
        with database.get_connection() as c:
            c.executemany("INSERT INTO sbl_daily VALUES (?, ?, 'TSE', 0, ?, 't', 't')", [(D[2], "9101", 1_500), (D[3], "9101", 4_400), (D[3], "9102", 499)])
        got = gc.daily(CODES, D[0])
        self.assertEqual([got[d]["sblBal"] for d in D[2:]], [2, 4])

    def test_branches_need_most_of_the_group(self) -> None:
        got = gc.daily(CODES, D[0])
        self.assertEqual([got.get(d, {}).get("brokerNet") for d in D], [None, 16, -18, 40])      # 第三天 9103 沒有，可是只占一成不到
        self.assertAlmostEqual(got[D[3]]["brokerAmt"], round((30 * 100 + 3 * 50 + 7 * 10) / 1e5, 3))
        self.assertEqual([got.get(d, {}).get("brokerCnt") for d in D], [None, None, 5, -5])
        gc._cache.clear()
        self.main["rows"].pop("9101")
        self.assertNotIn("brokerNet", gc.daily(CODES, D[0]).get(D[3], {}))

    def test_attach_fills_every_field_and_never_breaks_the_chart(self) -> None:
        self.inst([(D[3], c, 1_000, 2_000, 0) for c in CODES])
        bars = gc.attach([{"ts": f"{d}T00:00:00+08:00", "close": 1} for d in D], CODES)
        self.assertEqual(bars[3]["trustNet"], 6)
        self.assertTrue(all(set(gc.FIELDS) <= set(b) for b in bars))
        self.assertIsNone(bars[0]["foreignNet"])
        gc._cache.clear()
        with patch.object(gc, "_institutions", side_effect=RuntimeError("壞了")):
            plain = [{"ts": f"{D[0]}T00:00:00+08:00", "close": 1}]
            self.assertEqual(gc.attach(plain, CODES), [{"ts": f"{D[0]}T00:00:00+08:00", "close": 1}])
        gc._cache.clear()
        with patch.object(gc, "_branches", side_effect=RuntimeError("讀不到")):                   # 分點主力讀不到：法人照給
            self.assertEqual(gc.attach([{"ts": f"{D[3]}T00:00:00+08:00"}], CODES)[0]["foreignNet"], 3)

    def test_answer_is_kept_for_a_while(self) -> None:
        first = gc.daily(CODES, D[0])
        self.assertIs(gc.daily(list(reversed(CODES)), D[0]), first)
        self.assertEqual(gc.daily([], D[0]), {})


if __name__ == "__main__":
    unittest.main()
