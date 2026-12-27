"""自營商避險買賣超（chips_daily.py，選股頁條件「權證」）：跟著三大法人同一份表存、不多抓；以前的日子收盤後慢慢補；
沒有分避險的來源不當成 0；欄位對不上、加減對不起來就不存，也不影響三大法人。"""
from __future__ import annotations

import tempfile
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import chips_daily as module
import database
from tests.test_chips_daily import T86_FIELDS, t86, t86_row, tpex_item
from trading_days import previous_trading_day

EVENING = datetime(2026, 12, 23, 22, 0, tzinfo=module.TW_TZ)
DAY = "2026-12-23"


def daily_trade(day, rows):
    """櫃買網站報表：24 欄，rows＝[(代號, 自行買賣, 避險)]。"""
    fields = ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * 7 + [module.DAILY_TRADE_TOTAL_FIELD]
    data = [[code, "甲", *["0"] * 12, "0", "0", f"{own:,}", "0", "0", f"{hedge:,}", "0", "0", f"{own + hedge:,}", f"{own + hedge:,}"] for code, own, hedge in rows]
    return {"stat": "ok", "date": day.replace("-", ""), "tables": [{"fields": fields, "data": data}]}


class HedgeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"), patch.object(module, "_daily_trade_blocked_until", 0.0),
                        patch.object(module, "_hedge_index_blocked_until", 0.0), patch.dict(module._hedge_tries, {}, clear=True)]
        for p in self.patches:
            p.start()
        self.urls: list[str] = []
        self.waits: list[float] = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def _nets(self, day=DAY):
        with database.get_connection() as connection:
            module._schema(connection)
            return {str(r[0]): (str(r[1]), int(r[2])) for r in connection.execute(
                "SELECT stock_code, market, hedge_net FROM dealer_hedge_daily WHERE trade_date = ?", (day,)).fetchall()}

    def _fetch(self, answers):
        """answers＝[(網址裡的字, 回什麼或丟什麼)]"""
        def call(url):
            self.urls.append(url)
            for part, answer in answers:
                if part in url:
                    out = answer(url) if callable(answer) else answer
                    if isinstance(out, Exception):
                        raise out
                    return out
            raise AssertionError(url)
        return call

    def _backfill(self, answers, now=EVENING):
        return module.backfill_hedge(now, self._fetch(answers), pause=1.0, sleep=self.waits.append)

    # ---- 解析

    def test_t86_reads_the_hedge_column_by_name(self):
        _day, rows = module.parse_twse_t86(t86("20261223", [t86_row("9101", "甲", "0", "0", "0", "3,000", "3,000", hedge="-2,000")]))
        self.assertEqual((rows[0]["dealer"], rows[0]["self"], rows[0]["hedge"]), (3000, 5000, -2000))
        old = {**t86("20261223", []), "fields": [f.replace("(避險)", "") if "避險" in f else f for f in T86_FIELDS],
               "data": [t86_row("9101", "甲", "0", "0", "0", "3,000", "3,000")]}
        self.assertIsNone(module.parse_twse_t86(old)[1][0]["hedge"])             # 沒有那一欄＝不知道，不是 0；三大法人照樣解析

    def test_daily_trade_has_it_and_open_data_does_not(self):
        _day, rows = module.parse_tpex_daily_trade(daily_trade(DAY, [("9201", 1000, -4000)]))
        self.assertEqual((rows[0]["dealer"], rows[0]["hedge"]), (-3000, -4000))
        _day, rows = module.parse_tpex_3insti([tpex_item("1151223", "9201", "乙", 0, 0, 5000, 5000)])
        self.assertIsNone(rows[0].get("hedge"))
        self.assertEqual(module.save_hedge(DAY, "OTC", rows, "mirror"), 0)
        self.assertEqual(self._nets(), {})

    # ---- 存

    def test_saved_once_and_replaced_only_when_it_changed(self):
        rows = [{"code": "9101", "dealer": 3000, "self": 1000, "hedge": 2000}, {"code": "9102", "dealer": 0, "self": 0, "hedge": 0}]
        self.assertEqual(module.save_hedge(DAY, "TSE", rows, "twse"), 2)
        self.assertEqual(module.save_hedge(DAY, "TSE", rows, "twse"), 0)
        rows[0].update(dealer=4000, hedge=3000)
        self.assertEqual(module.save_hedge(DAY, "TSE", rows, "twse"), 2)
        self.assertEqual(self._nets(), {"9101": ("TSE", 3000), "9102": ("TSE", 0)})

    def test_numbers_that_do_not_add_up_are_refused(self):
        with self.assertRaises(RuntimeError):
            module.save_hedge(DAY, "TSE", [{"code": f"91{i:02d}", "dealer": 3000, "self": 1000, "hedge": 2000 + (i < 2)} for i in range(20)], "twse")
        self.assertEqual(module.save_hedge(DAY, "TSE", [{"code": f"91{i:02d}", "dealer": 3000, "self": 1000, "hedge": 2000 + (i < 1)} for i in range(20)], "twse"), 20)

    def test_collected_with_the_institutions_without_an_extra_request(self):
        """平常那一輪：上市、上櫃（網站報表抓得到時）一起存好，一天一個市場還是只問一次。"""
        otc = [(f"92{i:02d}", 1000, i * 1000) for i in range(100)] + [(f"93{i:02d}", 0, 0) for i in range(100)] + [(f"94{i:02d}", 0, 0) for i in range(100)]
        with patch.object(module, "BACKFILL_DAYS", 1), patch.object(module, "recheck_recent_otc", return_value={}):
            result = module.collect_once(EVENING, self._fetch([("T86", t86("20261223", [t86_row("9101", "甲", "0", "0", "0", "3,000", "3,000", hedge="1,000")])),
                                                               ("dailyTrade", daily_trade(DAY, otc))]), delay=0)
        self.assertEqual([(x["market"], x["rows"]) for x in result["hedge"]], [("TSE", 1), ("OTC", 300)])
        self.assertEqual((self._nets()["9101"], self._nets()["9207"]), (("TSE", 1000), ("OTC", 7000)))
        self.assertEqual((len(self.urls), result["errors"]), (2, []))

    def test_a_bad_hedge_never_blocks_the_institutions(self):
        row = t86_row("9101", "甲", "0", "0", "0", "3,000", "3,000", hedge="1,000")
        row[14] = "9,999,000"
        with patch.object(module, "BACKFILL_DAYS", 1), patch.object(module, "fetch_tpex_latest", return_value=(None, [], "tpex")):
            result = module.collect_once(EVENING, self._fetch([("T86", t86("20261223", [row])), ("dailyTrade", OSError("擋")), ("index.json", [])]), delay=0)
        self.assertTrue(module.has_market(DAY, "TSE"))
        self.assertIn("對不起來", result["hedgeErrors"][0])
        self.assertEqual(self._nets(), {})

    # ---- 補以前的

    def _institutions(self, markets=("TSE", "OTC"), days=5):
        out, day = [], EVENING.date()
        for _ in range(days):
            for market in markets:
                module.save_institutional(day.isoformat(), market, [{"code": "9101" if market == "TSE" else "9201", "foreign": 0, "trust": 0, "dealer": 3000, "total": 3000}], "x")
            out.append(day.isoformat())
            day = previous_trading_day(day)
        return out

    @staticmethod
    def _t86_of(url):
        return t86(url.split("date=")[1][:8], [t86_row("9101", "甲", "0", "0", "0", "3,000", "3,000", hedge="2,000")])

    def test_backfill_is_slow_and_capped(self):
        days = self._institutions(("TSE",))
        self._backfill([("T86", self._t86_of)])
        self.assertEqual(sorted(module.hedge_days(), reverse=True), days[:module.HEDGE_PER_RUN])
        self.assertEqual(self.waits, [1.0] * (module.HEDGE_PER_RUN - 1))
        self._backfill([("T86", self._t86_of)])
        self.assertEqual(len(self.urls), 5)                                      # 剩兩天；沒有三大法人的日子不問
        self._backfill([("T86", self._t86_of)])
        self.assertEqual(len(self.urls), 5)                                      # 都有了就不再問
        self.assertEqual(self._nets(days[-1]), {"9101": ("TSE", 2000)})

    def test_backfill_never_runs_during_the_session(self):
        self._institutions()
        for hour, minute, runs in ((8, 0, False), (13, 59, False), (14, 0, True)):
            self.urls.clear()
            out = module.backfill_hedge(EVENING.replace(hour=hour, minute=minute), self._fetch([("T86", OSError("x")), ("dailyTrade", OSError("x")), ("index", [])]),
                                        pause=0, sleep=self.waits.append)
            self.assertEqual((bool(self.urls), "note" in out), (runs, not runs), (hour, minute))

    def test_blocked_otc_falls_back_to_the_mirrored_report(self):
        days = self._institutions(("OTC",))
        blocked = [("tpex.org.tw", urllib.error.HTTPError("", 403, "", None, None))]
        self._backfill(blocked)                                                  # 第一輪：直接問被擋
        self.assertEqual(len(self.urls), 1)
        mirror = [("dailytrade-index.json", [days[0], days[2]]), (f"dailytrade-{days[0]}.json", daily_trade(days[0], [("9201", 1000, 2000)])),
                  (f"dailytrade-{days[2]}.json", daily_trade(days[2], [("9201", 0, 3000)]))]
        self._backfill(mirror)                                                   # 第二輪：鏡像有哪天補哪天
        self.assertEqual((self._nets(days[0]), self._nets(days[1]), self._nets(days[2])), ({"9201": ("OTC", 2000)}, {}, {"9201": ("OTC", 3000)}))

    def test_no_mirror_yet_is_asked_only_once_in_a_while(self):
        self._institutions(("OTC",))
        answers = [("tpex.org.tw", OSError("擋")), ("dailytrade-index", urllib.error.HTTPError("", 404, "", None, None))]
        for _ in range(4):
            out = self._backfill(answers)
        self.assertEqual(len(self.urls), 2)                                      # 直接問一次、鏡像清單一次，之後 6 小時都不再問
        self.assertEqual((out["errors"], self._nets()), ([], {}))

    def test_a_table_without_the_column_is_an_error_not_a_zero(self):
        self._institutions(("TSE",), days=1)
        table = {**t86("20261223", [t86_row("9101", "甲", "0", "0", "0", "3,000", "3,000")]), "fields": [f.replace("(避險)", "") for f in T86_FIELDS]}
        out = self._backfill([("T86", table)])
        self.assertIn("避險", out["errors"][0])
        self.assertEqual(self._nets(), {})
        for _ in range(8):
            self._backfill([("T86", table)])
        self.assertEqual(len(self.urls), module.HEDGE_MAX_TRIES)                 # 一直不行就不要一直問
        self._backfill([("T86", self._t86_of)], EVENING.replace(day=24))         # 隔天重新算次數：昨晚一直不行的那天補得回來
        self.assertEqual(self._nets(), {"9101": ("TSE", 2000)})

    def test_status_shows_which_days_are_in(self):
        module.save_hedge(DAY, "TSE", [{"code": "9101", "dealer": 1, "self": 0, "hedge": 1}], "twse")
        self.assertEqual(module.collector_status()["hedge"]["days"], {DAY: {"TSE": 1}})


if __name__ == "__main__":
    unittest.main()
