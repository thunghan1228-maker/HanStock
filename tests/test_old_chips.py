from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import chips_daily
import database
import group_chips as gc
import margin_balance
import old_chips as oc
import sbl_balance
import stair_streak
import stock_models

EMPTY = {"ok": True, "days": [], "rows": {}}


def day_file(**over):
    """一天 1,300 檔：9101 外資 +3,000 股、融資 50 張；9102 表上沒有法人；9103 不能融資。"""
    inst = {str(1000 + i): [0, 0, 0] for i in range(1300)} | {"9101": [3_000, -1_000, 500], "9103": [-2_000, 0, 0], "0091": [9, 9, 9]}
    margin = {str(1000 + i): [1, 0] for i in range(1300)} | {"9101": [50, 5], "9102": [20, 2]}
    return {"inst": inst, "margin": margin, "n": [650, 650, 650, 650]} | over


class OldChipsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"), patch.object(stair_streak, "_main_now", return_value=EMPTY),
                        patch.object(stair_streak, "main_history", return_value=EMPTY), patch.object(gc, "_counts", return_value=EMPTY)]
        for p in self.patches:
            p.start()
        gc._cache.clear()
        gc._full.clear()
        self.files = {"index.json": {"days": ["2026-08-31", "2026-09-07", "2026-09-08"], "off": [], "done": False},
                      "2026-08.json.gz": {"days": {"2026-08-31": day_file()}}, "2026-09.json.gz": {"days": {"2026-09-07": day_file(), "2026-09-08": day_file()}}}
        self.asked: list[str] = []
        database.initialize_database()
        with database.get_connection() as c:
            for mod in (stock_models, chips_daily, margin_balance, sbl_balance):
                mod._schema(c)
            oc.schema(c)

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()
        gc._cache.clear()
        gc._full.clear()

    def call(self, url):
        name = url.split("/chips-old/")[1].split("?")[0]
        self.asked.append(name)
        if name not in self.files:
            raise OSError("404")
        return self.files[name]

    def collect(self):
        self.asked.clear()
        return oc.collect(self.call, sleep=lambda s: None)

    def bars(self, days, codes=("9101", "9102", "9103")):
        with database.get_connection() as c:
            c.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, 1, 1, 1, 100, 1000)", [(code, f"{d}T00:00:00+00:00") for code in codes for d in days])

    def test_moves_every_day_once_and_stops_when_done(self) -> None:
        got = self.collect()
        self.assertEqual((got["days"], got["left"], got["done"]), (3, 0, False))
        self.assertEqual(self.asked, ["index.json", "2026-09.json.gz", "2026-08.json.gz"])
        self.files["index.json"]["done"] = True
        self.assertEqual((self.collect()["done"], self.asked), (True, ["index.json"]))      # 搬過的不再抓
        self.assertEqual((oc.status()["days"], oc.status()["first"]), (3, "2026-08-31"))

    def test_bad_file_or_day_is_left_for_next_time(self) -> None:
        del self.files["2026-08.json.gz"]
        self.files["2026-09.json.gz"]["days"]["2026-09-07"] = {"inst": {"9101": [1, 1, 1]}, "margin": {}}
        self.files["index.json"]["done"] = True
        got = self.collect()
        self.assertEqual((got["days"], got["left"], got["done"], len(got["errors"])), (1, 2, False, 2))
        self.assertEqual(oc.stored_days(), {"2026-09-08"})

    def test_rows_only_plain_stocks_and_missing_margin_is_not_zero(self) -> None:
        rows = {r[0]: r for r in oc.rows_of("2026-09-08", day_file())}
        self.assertNotIn("0091", rows)
        self.assertEqual(rows["9102"][2:], (0, 0, 0, 20, 2))
        self.assertEqual(rows["9103"][2:], (-2_000, 0, 0, None, None))

    def test_download_reads_gzip_and_plain(self) -> None:
        class Reply:
            def __init__(self, body): self.body = body
            def read(self): return self.body
            def __enter__(self): return self
            def __exit__(self, *a): return False
        for body in (b'{"a": 1}', gzip.compress(json.dumps({"a": 1}).encode())):
            with patch.object(oc.urllib.request, "urlopen", return_value=Reply(body)) as opened:
                self.assertEqual(oc._fetch("https://example.com/x"), {"a": 1})
                self.assertEqual(opened.call_args[0][0].get_header("User-agent"), "Mozilla/5.0")

    def test_stock_chart_reads_old_days_and_daily_table_still_wins(self) -> None:
        self.collect()
        with database.get_connection() as c:
            c.execute("INSERT INTO model_inst_daily VALUES ('2026-09-07', '9101', 77000, 0, 0)")
            c.execute("INSERT INTO institutional_daily VALUES ('2026-09-08', '9101', 'TSE', '', 9000, 0, 0, 9000, 't', 't')")
            c.execute("INSERT INTO margin_daily VALUES ('2026-09-08', '9101', 'TSE', 0, 0, 0, 0, 66, 0, 6, 't', 't')")
        got = stock_models.daily_extras("9101")
        self.assertEqual([got[d]["foreignNet"] for d in ("2026-08-31", "2026-09-07", "2026-09-08")], [3, 3, 9])
        self.assertEqual([(got[d]["marginBal"], got[d]["shortBal"]) for d in ("2026-08-31", "2026-09-08")], [(50, 5), (66, 6)])
        self.assertNotIn("marginBal", stock_models.daily_extras("9103")["2026-09-07"])

    def test_small_group_gets_every_old_day(self) -> None:
        days = ["2026-08-31", "2026-09-07", "2026-09-08", "2026-09-09"]
        self.bars(days)
        with database.get_connection() as c:                                     # 原本只補過 9101（占三分之一）：整天不給
            c.executemany("INSERT INTO model_inst_daily VALUES (?, '9101', 3000, -1000, 500)", [(d,) for d in days[:3]])
            c.executemany("INSERT INTO model_margin_daily VALUES (?, '9101', 50)", [(d,) for d in days[:3]])
        codes = ["9101", "9102", "9103"]
        self.assertNotIn("foreignNet", gc.daily(codes, days[0]).get(days[0], {}))
        self.collect()
        gc._cache.clear()
        got = gc.daily(codes, days[0])
        self.assertEqual([got[d]["foreignNet"] for d in days[:3]], [1, 1, 1])
        self.assertEqual(got[days[0]]["trustNet"], -1)
        self.assertEqual([got[d]["marginBal"] for d in days[:3]], [70, 70, 70])
        self.assertEqual(got[days[1]]["shortBal"], 7)
        self.assertNotIn("foreignNet", got.get(days[3], {}))

    def test_day_with_both_markets_counts_absent_members_as_zero(self) -> None:
        days = ["2026-12-30", "2026-12-31"]
        self.bars(days)
        with database.get_connection() as c:
            c.executemany("INSERT INTO institutional_daily VALUES (?, ?, ?, '', 1000, 0, 0, 1000, 't', 't')", [(days[0], "9999", "TSE"), (days[0], "9998", "OTC"), (days[1], "9999", "TSE")])
        got = gc.daily(["9101", "9102"], days[0])
        self.assertEqual((got[days[0]]["foreignNet"], got[days[0]]["foreignAmt"]), (0, 0))
        self.assertNotIn(days[1], got)                                            # 上櫃還沒到：先不給


if __name__ == "__main__":
    unittest.main()
