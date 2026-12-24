"""形態選股、融資斷頭線算一次就記著（list_cache.py）、哪一天的資料被動過（day_versions.py）。"""
from __future__ import annotations

import re
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import brew_launch_history
import chart_patterns
import daily_bars_store
import database
import day_versions
import list_cache
import margin_balance
import margin_call_lines
import official_daily_bars

ROOT = Path(__file__).resolve().parent.parent


class DayVersionTests(unittest.TestCase):
    def test_only_the_days_in_range_matter(self) -> None:
        v = day_versions.DayVersions()
        before = v.between("2026-01-01", "2026-12-23")
        v.touched(["2026-12-24T00:00:00+00:00"])
        self.assertEqual(v.between("2026-01-01", "2026-12-23"), before)              # 新的一天進來：前一天的名單不用重算
        newest = v.between("2026-01-01", "2026-12-24")
        self.assertNotEqual(newest, v.between("2026-12-25", "2026-12-31"))
        v.touched(["2025-06-01"])                                                     # 用不到那麼早的
        self.assertEqual(v.between("2026-01-01", "2026-12-24"), newest)
        v.touched(["2026-03-02"])                                                     # 舊的那幾天被修正過
        self.assertNotEqual(v.between("2026-01-01", "2026-12-23"), before)
        self.assertNotEqual(v.between("2026-01-01", "2026-12-24"), newest)

    def test_nothing_written_changes_nothing_and_databases_are_separate(self) -> None:
        v = day_versions.DayVersions()
        v.touched([])
        v.touched([None])
        self.assertEqual(v.between("", "~")[1], 0)
        v.touched(["2026-12-24"])
        with patch.object(database, "DATABASE_PATH", Path("/nowhere/other.db")):
            self.assertEqual(v.between("", "~")[1], 0)

    def test_every_place_that_writes_daily_bars_or_margin_reports_it(self) -> None:
        """有新的地方寫 bars_1d／margin_daily 就要叫 touched，不然名單會一直拿舊的：寫完改這裡的數字。"""
        writes = {"bars_1d": {}, "margin_daily": {}}
        for path in sorted(ROOT.glob("*.py")):
            if path.name.startswith("test_"):
                continue
            text = path.read_text(encoding="utf-8")
            for table in writes:
                n = len(re.findall(rf"(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+{table}\b", text, re.IGNORECASE))
                if n:
                    writes[table][path.name] = (n, len(re.findall(rf"day_versions\.{table}\.touched\(", text)))
        self.assertEqual(writes, {
            # database.py：寫入在 save_bars（表名是變數，這裡數不到）、有回報；數到的那個是舊資料庫開機時的一次性換算，不用。bars_history 兩個 UPDATE 在同一個迴圈，寫完一起回報
            "bars_1d": {"bars_history.py": (2, 1), "daily_bars_store.py": (1, 1), "database.py": (1, 1), "official_daily_bars.py": (3, 3)},
            "margin_daily": {"margin_balance.py": (1, 1)},
        })


class CacheTests(unittest.TestCase):
    def setUp(self) -> None:
        list_cache.clear()
        self.addCleanup(list_cache.clear)
        self.calls = 0

    def _build(self) -> dict:
        self.calls += 1
        return {"n": self.calls}

    def test_same_version_is_reused_and_a_new_version_is_recomputed(self) -> None:
        self.assertEqual([list_cache.cached("a", 1, self._build)["n"] for _ in range(3)], [1, 1, 1])
        self.assertEqual(list_cache.cached("a", 2, self._build)["n"], 2)
        self.assertEqual(list_cache.cached("b", 2, self._build)["n"], 3)
        self.assertTrue(list_cache.fresh("a", 2))
        self.assertFalse(list_cache.fresh("a", 1))

    def test_expires_and_keeps_only_the_latest_used(self) -> None:
        list_cache.cached("a", 1, self._build)
        with patch.object(list_cache.time, "monotonic", return_value=list_cache.time.monotonic() + list_cache.MAX_SECONDS + 1):
            self.assertFalse(list_cache.fresh("a", 1))
            self.assertEqual(list_cache.cached("a", 1, self._build)["n"], 2)
        for k in range(list_cache.MAX_ENTRIES - 1):
            list_cache.cached(k, 1, self._build)
        list_cache.cached("a", 1, self._build)                       # 剛用過的留著
        list_cache.cached("new", 1, self._build)
        self.assertTrue(list_cache.fresh("a", 1))
        self.assertFalse(list_cache.fresh(0, 1))
        self.assertEqual(len(list_cache._entries), list_cache.MAX_ENTRIES)

    def test_an_incomplete_result_is_returned_but_not_remembered(self) -> None:
        whole = lambda out: out["n"] > 1  # noqa: E731
        self.assertEqual([list_cache.cached("a", 1, self._build, whole)["n"] for _ in range(3)], [1, 2, 2])

    def test_a_failed_build_is_not_remembered(self) -> None:
        with self.assertRaises(RuntimeError):
            list_cache.cached("a", 1, lambda: (_ for _ in ()).throw(RuntimeError("db locked")))
        self.assertEqual(list_cache.cached("a", 1, self._build)["n"], 1)

    def test_many_people_at_once_compute_it_once(self) -> None:
        gate, out = threading.Event(), []

        def slow() -> dict:
            gate.wait(5)
            return self._build()

        threads = [threading.Thread(target=lambda: out.append(list_cache.cached("a", 1, slow)["n"])) for _ in range(6)]
        for t in threads:
            t.start()
        gate.set()
        for t in threads:
            t.join(5)
        self.assertEqual((out, self.calls), ([1] * 6, 1))


    def test_new_data_while_computing_does_not_start_a_second_one(self) -> None:
        """收盤後上櫃一檔一檔補進來，每一檔版本都變：同時來的人等同一個，不要疊著算；那份記在算之前的版本，下一次就重算。"""
        started, gate, out = threading.Event(), threading.Event(), []

        def slow() -> dict:
            started.set()
            gate.wait(5)
            return self._build()

        threads = [threading.Thread(target=lambda v=v: out.append(list_cache.cached("a", v, slow)["n"])) for v in (1, 2, 3)]
        threads[0].start()
        self.assertTrue(started.wait(5))
        for t in threads[1:]:
            t.start()
        time.sleep(0.2)
        gate.set()
        for t in threads:
            t.join(5)
        self.assertEqual((out, self.calls), ([1, 1, 1], 1))
        self.assertTrue(list_cache.fresh("a", 1))
        self.assertEqual(list_cache.cached("a", 3, self._build)["n"], 2)

    def test_warming_that_joined_an_older_computation_tries_again_next_round(self) -> None:
        """背景要算新版本的時候，剛好有人用舊資料在算：等到的是舊的那份，下一輪就要再算，不是等十分鐘。"""
        started, gate = threading.Event(), threading.Event()

        def slow() -> dict:
            started.set()
            gate.wait(5)
            return self._build()

        visitor = threading.Thread(target=lambda: list_cache.cached("a", 1, slow))
        visitor.start()
        self.assertTrue(started.wait(5))
        seen: dict = {}
        with patch.object(list_cache, "_jobs", return_value=[("a", 2, lambda: list_cache.cached("a", 2, self._build))]):
            self.assertEqual(list_cache.warm_once(seen), 0)
            threading.Timer(0.2, gate.set).start()
            list_cache.warm_once(seen)
            visitor.join(5)
            self.assertFalse(list_cache.fresh("a", 2))
            self.assertEqual(list_cache.warm_once(seen), 1)
            self.assertTrue(list_cache.fresh("a", 2))

    def test_one_list_that_keeps_failing_does_not_block_the_others(self) -> None:
        def broken() -> dict:
            self.calls += 1
            raise RuntimeError("壞資料")

        good = lambda: list_cache.cached("good", 1, lambda: {"n": 0})  # noqa: E731
        seen: dict = {}
        with patch.object(list_cache, "_jobs", return_value=[("bad", 1, broken), ("good", 1, good)]), self.assertLogs("list_cache", level="WARNING") as logs:
            self.assertEqual([list_cache.warm_once(seen) for _ in range(5)], [0, 1, 0, 0, 0])
            self.assertEqual((self.calls, len(logs.output)), (1, 1))                    # 資料沒變：不會每 30 秒再試一次
            with patch.object(list_cache, "WARM_RETRY_SECONDS", 0), patch.object(list_cache.time, "monotonic", return_value=time.monotonic() + 601):
                list_cache.warm_once(seen)
            self.assertEqual(self.calls, 2)                                             # 隔十分鐘再試
        with patch.object(list_cache, "_jobs", return_value=[("bad", 2, self._build)]):
            self.assertEqual([list_cache.warm_once(seen) for _ in range(2)], [0, 1])     # 資料變了：照平常的步調重算


class RealListTests(unittest.TestCase):
    """真的資料庫、真的寫入函式：有新資料一定重算，沒有就拿上次的。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        groups = {"測試一": [("9101", "甲"), ("9102", "乙")]}
        for p in (patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"), patch("stock_groups.STOCK_GROUPS", groups),
                  patch.object(brew_launch_history, "STOCK_GROUPS", groups), patch.dict(brew_launch_history._group_by_code, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        database.initialize_database()
        list_cache.clear()
        self.addCleanup(list_cache.clear)
        self.days: list[str] = []
        d = date(2026, 12, 24)
        while len(self.days) < 120:
            if d.weekday() < 5:
                self.days.insert(0, d.isoformat())
            d -= timedelta(days=1)
        for i, day in enumerate(self.days[:-1]):
            self._save(day, 100 + i % 7)

    def _save(self, day: str, price: float, volume: int = 1000, code: str = "9101", write=None, market: str = "TSE") -> int:
        at = datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=timezone.utc)
        return (write or official_daily_bars._save_day)([{"stock_code": code, "stock_name": "甲", "market": market, "time": at, "open": price, "high": price + 1,
                                                          "low": price - 1, "close": price, "volume": volume}])

    def _both(self, day: str | None = None) -> tuple[dict, dict]:
        return chart_patterns.payload(day), margin_call_lines.payload(day, ["all"], None, 1000)

    def _changed(self, before: tuple[dict, dict], day: str | None = None) -> tuple[bool, bool]:
        now = self._both(day)
        return now[0] is not before[0], now[1] is not before[1]

    def test_new_bars_recompute_the_new_day_and_leave_the_day_before_alone(self) -> None:
        today, yesterday = self.days[-1], self.days[-2]
        old = self._both()
        self.assertEqual((old[0]["date"], old[1]["date"], old[1]["rows"][0]["close"]), (yesterday, yesterday, 100 + 118 % 7))
        self.assertEqual(self._changed(old), (False, False))
        self._save(today, 88.0)
        now = self._both()
        self.assertEqual((now[0]["date"], now[1]["date"], now[1]["rows"][0]["close"]), (today, today, 88.0))
        self.assertEqual(self._changed(old, yesterday), (False, False))                 # 問前一天：就是昨天算好的那份
        self._save(today, 55.0, code="9102")                                            # 晚到的另一檔
        self.assertEqual(self._changed(now), (True, True))

    def test_corrections_to_older_days_recompute_everything_after_them(self) -> None:
        old = self._both()
        self.assertEqual(self._save(self.days[-2], 91.0, 500, write=official_daily_bars._upsert_day), 0)     # 官方量沒有比較大：沒有真的寫進去
        self.assertEqual(self._changed(old), (False, False))
        self.assertEqual(self._save(self.days[-2], 91.0, 5000, write=official_daily_bars._upsert_day), 1)
        now = self._both()
        self.assertEqual(now[1]["rows"][0]["close"], 91.0)
        official_daily_bars.raise_volumes(date.fromisoformat(self.days[-9]), [{"stock_code": "9101", "close": float(100 + 111 % 7), "volume": 9999}])
        self.assertEqual(self._changed(now), (True, True))

    def test_margin_only_touches_the_margin_list(self) -> None:
        old = self._both()
        row = {"code": "9101", "buy": 1, "sell": 1, "repay": 0, "prev": 900, "balance": 1000, "limit": 9000, "short": 5}
        margin_balance.save_margin(self.days[-2], "TSE", [row], "test")
        self.assertEqual(self._changed(old), (False, True))
        self.assertEqual(self._both()[1]["rows"][0]["margin"]["balance"], 1000)

    def test_a_list_built_while_margin_could_not_be_read_is_not_remembered(self) -> None:
        margin_balance.save_margin(self.days[-2], "TSE", [{"code": "9101", "buy": 1, "sell": 1, "repay": 0, "prev": 900, "balance": 1000, "limit": 9000, "short": 5}], "test")
        with patch.object(margin_balance, "history", side_effect=sqlite3.OperationalError("disk I/O error")), self.assertLogs("margin_call_lines", level="ERROR"):
            self.assertIsNone(self._both()[1]["rows"][0]["margin"])                     # 那一次：名單照出，融資欄位空的
        self.assertEqual(self._both()[1]["rows"][0]["margin"]["balance"], 1000)         # 下一次就好了，不會整天都空的
        self.assertEqual(self._changed(self._both()), (False, False))

    def test_moving_to_another_market_changes_the_line_even_when_no_bar_changed(self) -> None:
        old = self._both()
        self.assertEqual(old[1]["rows"][0]["factor"], margin_call_lines.FACTOR_TSE)
        self.assertEqual(self._save(self.days[-2], 91.0, 500, write=official_daily_bars._upsert_day, market="OTC"), 0)     # 日K沒有變，只有上市上櫃別變了
        self.assertEqual(self._changed(old), (False, True))
        self.assertEqual(self._both()[1]["rows"][0]["factor"], margin_call_lines.FACTOR_OTC)

    def test_the_general_bar_writer_reports_daily_bars_too(self) -> None:
        old, at = self._both(), datetime.combine(date.fromisoformat(self.days[-2]), datetime.min.time(), tzinfo=timezone.utc)
        bar = {"time": at, "open": 60.0, "high": 61.0, "low": 59.0, "close": 60.0, "volume": 9}
        database.save_bars("bars_5m", "9101", [bar])
        self.assertEqual(self._changed(old), (False, False))
        database.save_bars("bars_1d", "9101", [bar])
        self.assertEqual(self._changed(old), (True, True))
        self.assertEqual(self._both()[1]["rows"][0]["close"], 60.0)

    def test_pruning_days_nobody_uses_keeps_the_lists(self) -> None:
        self._save("2025-01-02", 70.0)
        old = self._both()
        self.assertEqual(daily_bars_store.prune_old_daily_bars(119), 1)                 # 刪掉一年多以前的：名單用不到
        self.assertEqual(self._changed(old), (False, False))
        self.assertEqual(daily_bars_store.prune_old_daily_bars(100), 19)                # 用得到的被刪掉就要重算
        self.assertEqual(self._changed(old), (True, True))
        early = self._both(self.days[30])                                               # 一次刪好幾天：比最後刪掉那天還早的名單也要重算
        self.assertEqual(daily_bars_store.prune_old_daily_bars(60), 40)
        self.assertEqual(self._changed(early, self.days[30]), (True, True))

    def test_asking_for_single_stocks_is_not_remembered(self) -> None:
        a = margin_call_lines.payload(None, ["none"], ["9101"], 1000)
        self.assertIsNot(margin_call_lines.payload(None, ["測試一"], None, 60), margin_call_lines.payload(None, ["測試一"], None, 60))      # 只挑幾個族群的也不記
        self.assertIsNot(a, margin_call_lines.payload(None, ["none"], ["9101"], 1000))
        self.assertIsNot(chart_patterns.payload(None, ["9101"]), chart_patterns.payload(None, ["9101"]))
        self.assertEqual(len(list_cache._entries), 0)

    def test_empty_database(self) -> None:
        with patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "empty.db"):
            self.assertEqual([x["status"] for x in self._both()], ["empty", "empty"])
        with patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "new.db"):           # 全新的、直接問某一天
            self.assertEqual(margin_call_lines.payload("2026-12-24", ["all"], None, 60)["rows"], [])

    def test_warming_waits_until_the_data_stops_arriving(self) -> None:
        seen: dict = {}
        self.assertEqual(list_cache.warm_once(seen), 0)                                 # 第一次看到：先不算
        self._save(self.days[-1], 88.0)                                                 # 又有新的進來
        self.assertEqual(list_cache.warm_once(seen), 2)                                 # 前一天的沒有再動 → 先算；今天的等下一輪
        self.assertEqual(list_cache.warm_once(seen), 2)
        self.assertEqual(list_cache.warm_once(seen), 0)
        with patch.object(chart_patterns, "_payload", side_effect=AssertionError("應該已經算好")), \
                patch.object(margin_call_lines, "_payload", side_effect=AssertionError("應該已經算好")):
            self._both()
            self._both(self.days[-2])


if __name__ == "__main__":
    unittest.main()
