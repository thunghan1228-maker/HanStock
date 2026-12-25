import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
import futures_daily as fd

TW = timezone(timedelta(hours=8))


def row(day, month, session, o, c, *, settle=0.0, spread=0.0, volume=100):
    return {"date": day, "futures_id": "TX", "contract_date": month, "open": o, "max": max(o, c) + 5, "min": min(o, c) - 5, "close": c,
            "spread": spread, "volume": volume, "settlement_price": settle, "trading_session": session}


def day_rows(day, base):
    return [row(day, "202701", "after_market", base, base + 10), row(day, "202701", "position", base + 10, base + 20, settle=base + 19, spread=7.0),
            row(day, "202702", "position", base + 30, base + 40, settle=base + 39), row(day, "202703", "position", base + 50, base + 60, settle=base + 59),
            row(day, "202612W4", "position", base, base), row(day, "202701/202702", "position", 20, 21), row(day, "202704", "position", 0, 0)]


class FuturesDailyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = patch.object(database, "DATABASE_PATH", Path(self.folder.name) / "t.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        fd._tried.clear()
        fd._calls.clear()
        self.calls = []

    def fetcher(self, *days, fail=False):
        def call(params):
            self.calls.append(params)
            if fail:
                raise OSError("403")
            return {"data": [r for i, d in enumerate(days) for r in day_rows(d, 100 + i * 100)]}
        return call

    def test_first_time_whole_range_then_only_the_new_days(self):
        thursday = datetime(2026, 12, 24, 14, 0, tzinfo=TW)
        body = fd.payload("tx", now=thursday, fetcher=self.fetcher("2026-12-22", "2026-12-23"))
        self.assertEqual(self.calls, [{"dataset": "TaiwanFuturesDaily", "data_id": "TX", "start_date": "2026-06-01"}])
        self.assertEqual((body["status"], body["lastDate"], body["expected"]), ("ok", "2026-12-23", "2026-12-23"))
        self.assertEqual([(r["day"], r["month"]) for r in body["rows"]], [(d, m) for d in ("2026-12-22", "2026-12-23") for m in ("202701", "202702")])
        self.assertEqual(body["rows"][0], {"day": "2026-12-22", "month": "202701", "open": 110, "high": 125, "low": 105, "close": 120, "volume": 100, "change": 7.0,
                                           "settle": 119, "nOpen": 100, "nHigh": 115, "nLow": 95, "nVolume": 100})
        self.assertNotIn("nOpen", body["rows"][1])
        fd.payload("TX", now=thursday, fetcher=self.fetcher())                                     # 該有的都有了：不問
        self.assertEqual(len(self.calls), 1)
        after = thursday.replace(hour=15, minute=5)
        fd._tried.clear()
        body = fd.payload("TX", now=after, fetcher=self.fetcher("2026-12-23", "2026-12-24"))        # 15:00 以後少今天：從最後一天接著抓
        self.assertEqual(self.calls[1]["start_date"], "2026-12-23")
        self.assertEqual((len(body["rows"]), body["lastDate"]), (6, "2026-12-24"))
        fd.payload("TX", now=datetime(2026, 12, 25, 18, 0, tzinfo=TW), fetcher=self.fetcher())      # 休市日不會去要當天的
        self.assertEqual(len(self.calls), 2)

    def test_failure_keeps_what_is_stored_and_backs_off(self):
        now = datetime(2026, 12, 24, 14, 0, tzinfo=TW)
        fd.payload("CDF", now=now, fetcher=self.fetcher("2026-12-23"))
        fd._tried.clear()
        for _ in range(3):
            body = fd.payload("CDF", now=now.replace(hour=16), fetcher=self.fetcher(fail=True))
            self.assertEqual((body["status"], body["lastDate"], body["expected"]), ("ok", "2026-12-23", "2026-12-24"))
        self.assertEqual(len(self.calls), 2)                                                      # 失敗一次以後半小時內不再問

    def test_bad_symbol_and_hourly_cap(self):
        self.assertEqual(fd.payload("tx' or 1", fetcher=self.fetcher())["status"], "error")
        self.assertEqual(self.calls, [])
        now = datetime(2026, 12, 24, 14, 0, tzinfo=TW)
        with patch.object(fd, "MAX_CALLS_PER_HOUR", 3):
            for a in "ABCDE":
                self.assertEqual(fd.payload("Q" + a + "F", now=now, fetcher=self.fetcher())["status"], "empty")
        self.assertEqual(len(self.calls), 3)

    def test_range_start_crosses_the_year(self):
        self.assertEqual(fd.first_day(datetime(2027, 1, 4, tzinfo=TW)), "2026-07-01")
        self.assertEqual(fd.first_day(datetime(2026, 12, 25, tzinfo=TW)), "2026-06-01")


if __name__ == "__main__":
    unittest.main()
