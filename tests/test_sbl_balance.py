"""借券賣出餘額（sbl_balance.py）：欄位照名稱找、對不上就丟錯；加減、單位都要對得起來才存；一天一次、慢慢補、盤中不抓、失敗不影響別的。
開發時連不到證交所、櫃買，表格是照公開說明編的。"""
from __future__ import annotations

import copy
import tempfile
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import margin_balance
import persistent_app
import sbl_balance as module

NIGHT = datetime(2026, 12, 23, 22, 0, tzinfo=module.TW_TZ)
DAYS = ["2026-12-23", "2026-12-22", "2026-12-21", "2026-12-18", "2026-12-17", "2026-12-16"]
FIELDS = ["代號", "名稱", "前日餘額", "賣出", "買進", "現券", "今日餘額", "次一營業日限額", "前日餘額", "當日賣出", "當日還券", "當日調整", "當日餘額", "次一營業日可限額", "備註"]
GROUPS = [{"start": 2, "span": 6, "title": "融券"}, {"start": 8, "span": 6, "title": "借券賣出"}]


def twse(day="2026-12-23", *, rows=None, unit="單位：股", **more):
    """rows＝[(代號, 融券今日餘額, 前日餘額, 賣出, 還券, 調整, 餘額)]"""
    rows = rows if rows is not None else [("9101", 5000, 100000, 20000, 5000, 0, 115000), ("9102", 3000, 50000, 0, 10000, -1000, 39000)]
    data = [[c, "甲", "0", "0", "0", "0", f"{s:,}", "0", f"{a:,}", f"{b:,}", f"{r:,}", f"{j:,}", f"{e:,}", "9,999", " "] for c, s, a, b, r, j, e in rows]
    data.append(["", "合計", *["1"] * 12, ""])
    return {"stat": "OK", "date": day.replace("-", ""), "title": "信用額度總量管制餘額表", "fields": FIELDS, "groups": GROUPS, "data": data,
            "hints": unit, **more}


def tpex(day="2026-12-23"):
    """櫃買新網站的外殼：tables 裡面一張，單位寫在表上，日期是西元。"""
    t = twse(day, rows=[("9201", 2000, 8000, 1000, 0, 0, 9000)])
    return {"stat": "ok", "date": day.replace("-", "/"), "tables": [{"title": "融券借券賣出餘額", "fields": t["fields"], "data": t["data"], "notes": ["單位：股"]}]}


class ParseTests(unittest.TestCase):
    def test_reads_the_lending_group(self):
        day, rows, unit = module.parse(twse())
        self.assertEqual((day, unit), ("2026-12-23", "股"))
        self.assertEqual(rows, [{"code": "9101", "prev": 100000, "balance": 115000, "short": 5000}, {"code": "9102", "prev": 50000, "balance": 39000, "short": 3000}])
        self.assertEqual(module.parse(tpex())[1:], ([{"code": "9201", "prev": 8000, "balance": 9000, "short": 2000}], "股"))

    def test_holiday_or_not_published(self):
        self.assertEqual(module.parse({"stat": "很抱歉，沒有符合條件的資料!"}), (None, [], None))
        self.assertEqual(module.parse({"stat": "OK", "date": "20261223", "fields": FIELDS, "data": []}), ("2026-12-23", [], None))

    def test_changed_columns_are_an_error(self):
        def broken(change):
            t = copy.deepcopy(twse())
            change(t)
            with self.assertRaises(RuntimeError):
                module.parse(t)
        broken(lambda t: t["fields"].__setitem__(8, "昨日餘額"))                       # 只剩一個「前日餘額」
        broken(lambda t: t["fields"].insert(9, "新欄位"))                               # 借券那組順序變了
        broken(lambda t: t["fields"].__setitem__(0, "項次"))
        broken(lambda t: t.update(groups=[{"start": 2, "span": 6, "title": "借券賣出"}, {"start": 8, "span": 6, "title": "融券"}]))      # 兩組對調

    def test_rows_must_add_up(self):
        good = [(f"91{i:02d}", 0, 1000, 0, 0, 0, 1000) for i in range(19)]
        self.assertEqual(len(module.parse(twse(rows=[*good, ("9199", 0, 1000, 0, 0, 0, 5000)]))[1]), 20)      # 20 檔錯 1 檔：剛好 5%，還收
        with self.assertRaises(RuntimeError):
            module.parse(twse(rows=[*good[:18], ("9198", 0, 1000, 0, 0, 0, 5000), ("9199", 0, 1000, 0, 0, 0, 5000)]))
        with self.assertRaises(RuntimeError):
            module.parse(twse(rows=[("9101", 0, 0, 0, 0, 0, 0)]))                          # 整張 0

    def test_unit(self):
        rows = [{"code": "9101", "prev": 100, "balance": 90, "short": 50}]
        self.assertEqual(module.to_shares(rows, "股", {})[0], {"code": "9101", "prev": 100, "balance": 90})
        self.assertEqual(module.to_shares(rows, "張", {"9101": 50})[0], {"code": "9101", "prev": 100000, "balance": 90000})
        self.assertEqual(module.to_shares(rows, None, {"9101": 50})[0]["balance"], 90000)       # 表上沒寫：跟融資融券表的融券餘額（張）一樣大＝張
        self.assertEqual(module.to_shares([{**rows[0], "short": 50000}], None, {"9101": 50})[0]["balance"], 90)      # 大 1000 倍＝股
        for unit, lots in ((None, {}), ("股", {"9101": 50}), (None, {"9101": 5})):              # 不知道、跟寫的不合、差 10 倍
            with self.assertRaises(RuntimeError):
                module.to_shares(rows, unit, lots)
        self.assertEqual(module.parse(twse(unit=""))[2], None)


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"), patch.dict(module._tries, {}, clear=True),
                        patch.dict(module._blocked, {}, clear=True)]
        for p in self.patches:
            p.start()
        self.urls: list[str] = []
        self.waits: list[float] = []
        self.tse = lambda day: twse(day)
        self.otc = lambda day: urllib.error.HTTPError("", 403, "", None, None)
        self.mirror: dict[str, object] | None = None

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def _fetch(self, url):
        self.urls.append(url)
        if "TWT93U" in url:
            ymd = url.split("date=")[1][:8]
            out = self.tse(f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}")
        elif "tpex.org.tw" in url:
            out = self.otc(url.split("date=")[1][:10].replace("/", "-"))
        elif self.mirror is None:
            out = urllib.error.HTTPError("", 404, "", None, None)
        else:
            out = sorted(self.mirror) if module.MIRROR_INDEX in url else self.mirror[url.split("sbl-stock-")[1][:10]]
        if isinstance(out, Exception):
            raise out
        return out

    def _run(self, now=NIGHT):
        return module.collect_once(now, self._fetch, pause=6.0, sleep=self.waits.append)

    def setDeep(self, days, per_run=20):
        for name, value in (("DEEP_DAYS", days), ("DEEP_PER_RUN", per_run)):
            p = patch.object(module, name, value)
            p.start()
            self.patches.append(p)

    def test_backfills_six_days_once(self):
        self.setDeep(0)
        out = self._run()
        self.assertEqual([d for d, m in module.stored().items() if "TSE" in m], DAYS)      # 最多往回 6 個交易日，新的先
        self.assertEqual([x["date"] for x in out["saved"]], DAYS)
        self.assertEqual((sum("TWT93U" in u for u in self.urls), set(self.waits)), (6, {6.0}))
        before = len(self.urls)
        self._run()
        self.assertEqual(len(self.urls), before)                                           # 上市都有了；上櫃兩條路都不通，12 小時內不再問
        self.assertEqual(sum("tpex.org.tw" in u for u in self.urls), 1)

    def test_older_days_come_after_the_recent_ones_a_few_per_round(self):
        """最近 6 天先補好，再往回補到 DEEP_DAYS（K 線圖副圖「借券」），一輪最多 DEEP_PER_RUN 次；6 天外上櫃只看鏡像有哪些日子。"""
        self.setDeep(20, 8)
        old = margin_balance._recent_trading_days(NIGHT, 20)
        self.otc = lambda day: OSError("擋")
        self.mirror = {d: tpex(d) for d in old[:9]}
        first = self._run()
        self.assertEqual([x["date"] for x in first["saved"] if x["market"] == "TSE"][:6], DAYS)
        have = module.stored(99)
        self.assertEqual(sum(d not in DAYS for x in first["saved"] for d in [x["date"]]), 8)
        self.assertTrue(all(len(have[d]) == 2 for d in DAYS))
        for _ in range(3):                                                                  # 舊的 14 天上市＋3 天上櫃，一輪 8 次：3 輪以內補完
            before = len(self.urls)
            self._run()
            self.assertLessEqual(sum("TWT93U" in u or "sbl-stock-20" in u for u in self.urls[before:]), 8)
        have = module.stored(99)
        self.assertEqual(sorted(have, reverse=True), old)
        self.assertEqual([d for d in old if "OTC" in have[d]], old[:9])
        self.assertEqual(sum("tpex.org.tw" in u for u in self.urls), 1)                     # 舊的日子不直接問櫃買
        before = len(self.urls)
        self._run()
        self.assertFalse([u for u in self.urls[before:] if "TWT93U" in u])                  # 補完就不再問
        self.assertEqual(module.collector_status()["storedDays"], 20)

    def test_older_days_wait_until_the_recent_ones_are_fine(self):
        self.setDeep(20, 8)
        self.tse = lambda day: OSError("連不上") if day == DAYS[2] else twse(day)
        self._run()
        self.assertEqual(sorted(module.stored(99), reverse=True), DAYS[:2])                 # 最近的還沒好（出錯就停），舊的先不補

    def test_older_day_without_data_does_not_block_the_rest(self):
        self.setDeep(10, 4)
        old = margin_balance._recent_trading_days(NIGHT, 10)
        self.tse = lambda day: {"stat": "很抱歉，沒有符合條件的資料!"} if day == old[7] else twse(day)
        for _ in range(12):
            self._run()
        self.assertEqual([d for d in old if d not in module.stored(99)], [old[7]])
        self.assertEqual(sum(old[7].replace("-", "") in u for u in self.urls), module.DEEP_TRIES)

    def test_stored_in_shares(self):
        self._run()
        with database.get_connection() as connection:
            row = connection.execute("SELECT market, prev_balance, balance, source FROM sbl_daily WHERE trade_date = ? AND stock_code = '9101'", (DAYS[0],)).fetchone()
        self.assertEqual(tuple(row), ("TSE", 100000, 115000, "twse"))

    def test_otc_direct_then_mirror(self):
        self.otc = tpex
        self._run()
        self.assertEqual(module.stored()[DAYS[0]], {"TSE": 2, "OTC": 1})
        with database.get_connection() as connection:
            connection.execute("DELETE FROM sbl_daily")
        self.otc = lambda day: OSError("擋")
        self.mirror = {DAYS[0]: tpex(DAYS[0]), DAYS[3]: tpex(DAYS[3])}
        out = self._run()
        self.assertEqual([(x["date"], x["source"]) for x in out["saved"] if x["market"] == "OTC"], [(DAYS[0], "mirror"), (DAYS[3], "mirror")])

    def test_quiet_during_the_session_and_before_publishing(self):
        for hour, runs in ((8, False), (13, False), (14, True)):
            self.urls.clear()
            self._run(NIGHT.replace(hour=hour))
            self.assertEqual(bool(self.urls), runs, hour)
            self.assertFalse(any("20261223" in u for u in self.urls))                      # 21:00 以前不問今天的

    def test_one_market_failing_stops_only_that_market(self):
        self.tse = lambda day: OSError("連不上")
        self.otc = tpex
        out = self._run()
        self.assertEqual((sum("TWT93U" in u for u in self.urls), len(out["errors"])), (1, 1))      # 出錯就停，不連續打
        self.assertEqual(list(module.stored().values()), [{"OTC": 1}] * 6)

    def test_gives_up_after_a_few_tries(self):
        self.tse = lambda day: {"stat": "很抱歉，沒有符合條件的資料!"} if day == DAYS[0] else twse(day)
        for _ in range(12):
            self._run()
        self.assertEqual(sum("20261223" in u for u in self.urls), module.MAX_TRIES)
        self.tse = twse                                                                    # 隔天重新算次數：昨晚一直連不上的那天補得回來
        self._run(datetime(2026, 12, 24, 15, 0, tzinfo=module.TW_TZ))
        self.assertIn("TSE", module.stored()[DAYS[0]])

    def test_wrong_day_or_wrong_unit_is_not_stored(self):
        self.tse = lambda day: twse("2026-12-01")
        self.assertIn("不是 2026-12-23", self._run()["errors"][0])
        margin_balance.save_margin(DAYS[0], "TSE", [{"code": "9101", "buy": 0, "sell": 0, "repay": 0, "prev": 1, "balance": 1, "limit": 1, "short": 5000}], "x")
        self.tse = lambda day: twse(day)                                                   # 融資融券表說融券 5000 張，這張表寫 5000 股
        self.assertIn("對不上", self._run()["errors"][0])
        self.assertEqual(module.stored(), {})

    def test_older_day_unit_checked_with_the_model_table(self):
        """舊的日子官方融資融券表沒收：表上又沒寫單位時，用選股模型那份融券餘額（張）確認單位。"""
        import stock_models

        self.tse = lambda day: twse(day, unit="")
        self.assertIn("沒寫單位", self._run()["errors"][0])
        with database.get_connection() as connection:
            stock_models._schema(connection)
            connection.executemany("INSERT INTO model_short_daily VALUES (?, ?, ?)", [(d, c, n) for d in DAYS for c, n in (("9101", 5), ("9102", 3))])
        self._run()
        with database.get_connection() as connection:
            rows = connection.execute("SELECT DISTINCT balance FROM sbl_daily WHERE stock_code = '9101'").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(115000,)])

    def test_status_survives_errors_and_is_served(self):
        with patch.object(module, "_default_fetcher", side_effect=OSError("連不上")), patch.object(module.time, "sleep"), \
                patch.object(module, "quiet_time", return_value=False), patch.dict(module._state, {}):
            module.run_collect()
            body = TestClient(persistent_app.app).get("/api/hub/pick-conds/status").json()
        self.assertIn("連不上", body["sbl"]["lastError"])
        self.assertEqual((body["status"], body["sbl"]["days"], body["hedge"]["days"]), ("ok", {}, {}))


if __name__ == "__main__":
    unittest.main()
