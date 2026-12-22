"""日K「重抓換掉」：收盤前寫進去的不完整日K（2026-11-24 全部股票成交量只有正常的 3～30%）要能被官方完整資料換掉。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
import official_daily_bars as module
from database import get_connection
from official_daily_bars import _save_day, _upsert_day

UTC = timezone.utc


def _bar(code, day, volume, *, open_=100.0, close=101.0, market="TSE"):
    return {"stock_code": code, "stock_name": code, "market": market, "time": datetime.fromisoformat(day).replace(tzinfo=UTC),
            "open": open_, "high": max(open_, close) + 1, "low": min(open_, close) - 1, "close": close, "volume": volume}


def _weekdays(start: str, end: str):
    day, last = date.fromisoformat(start), date.fromisoformat(end)
    while day <= last:
        if day.weekday() < 5:
            yield day.isoformat()
        day += timedelta(days=1)


def _volume(code, day):
    with get_connection() as connection:
        row = connection.execute("SELECT open, close, volume FROM bars_1d WHERE stock_code = ? AND bar_time LIKE ?", (code, day + "%")).fetchone()
    return None if row is None else (row["open"], row["close"], row["volume"])


class RefreshIncompleteDaysTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._refreshed_days.clear()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_upsert_replaces_only_when_official_volume_is_larger(self):
        _save_day([_bar("2330", "2026-11-24", 10, open_=2230.0, close=2230.0)])
        _save_day([_bar("2330", "2026-11-24", 40000, open_=2230.0, close=2250.0)])   # DO NOTHING：不動
        self.assertEqual(_volume("2330", "2026-11-24"), (2230.0, 2230.0, 10))
        _upsert_day([_bar("2330", "2026-11-24", 40000, open_=2230.0, close=2250.0)])
        self.assertEqual(_volume("2330", "2026-11-24"), (2230.0, 2250.0, 40000))
        _upsert_day([_bar("2330", "2026-11-24", 500, open_=1.0, close=2.0)])         # 官方比較小：不換
        self.assertEqual(_volume("2330", "2026-11-24"), (2230.0, 2250.0, 40000))
        _upsert_day([_bar("2317", "2026-11-24", 7)])                                    # 沒有的照樣新增
        self.assertEqual(_volume("2317", "2026-11-24")[2], 7)

    def _seed(self, low_day="2026-11-24", low_frac=0.4, quiet_day=None):
        """520 檔 × 平日：low_day 那天 low_frac 比例的股票量只剩 5%（其餘照常）；quiet_day 全市場量都 ×0.65（安靜的一天，不算異常）。"""
        codes = [f"{1000 + i}" for i in range(520)]
        for day in _weekdays("2026-11-02", "2026-11-30"):
            rows = []
            for n, code in enumerate(codes):
                volume = 1000
                if day == low_day and n < int(len(codes) * low_frac):
                    volume = 50
                if day == quiet_day:
                    volume = 650
                rows.append(_bar(code, day, volume))
            _save_day(rows)
        return codes

    def test_suspect_days_flags_the_partially_bad_day_only(self):
        self._seed()
        self.assertEqual(module._suspect_volume_days(date(2026, 11, 1), date(2026, 12, 10)), {date(2026, 11, 24)})

    def test_quiet_market_day_and_a_few_low_stocks_are_not_suspect(self):
        self._seed(low_day="2026-11-24", low_frac=0.03, quiet_day="2026-11-18")
        self.assertEqual(module._suspect_volume_days(date(2026, 11, 1), date(2026, 12, 10)), set())

    def test_download_refetches_low_volume_day_once(self):
        codes = self._seed()
        full = [_bar(code, "2026-11-24", 1000, close=105.0) for code in codes]
        self.assertEqual(_volume("1000", "2026-11-24")[2], 50)
        calls = []

        def twse(trade_date, **_kw):
            calls.append(trade_date.isoformat())
            return full if trade_date == date(2026, 11, 24) else []

        with patch.object(module, "fetch_twse_day", twse), patch.object(module, "fetch_tpex_day", lambda *_a, **_k: []), \
                patch.object(module, "_finmind_otc_day", lambda *_a, **_k: ([], "test")), \
                patch.object(module, "_yahoo_otc_fill", lambda *_a, **_k: {}):
            module.download_official_daily_bars(days=60, delay=0, end_date=date(2026, 12, 10), run_triangle_scan=False)
            self.assertIn("2026-11-24", calls)
            self.assertEqual(_volume("1000", "2026-11-24"), (100.0, 105.0, 1000))
            self.assertEqual(_volume("1000", "2026-11-23")[2], 1000)   # 別的日子不動
            before = len([c for c in calls if c == "2026-11-24"])
            module.download_official_daily_bars(days=60, delay=0, end_date=date(2026, 12, 10), run_triangle_scan=False)
            self.assertEqual(len([c for c in calls if c == "2026-11-24"]), before)   # 重抓過了：不再打證交所

    def test_today_is_not_refreshed_before_final_publication(self):
        suspects = {date(2026, 12, 3), date(2026, 12, 4)}

        def at(hour, minute):
            return type("_Now", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime(2026, 12, 4, hour, minute, tzinfo=tz or UTC))})

        with patch.object(module, "_suspect_volume_days", lambda *_a: set(suspects)):
            with patch.object(module, "datetime", at(13, 40)):
                self.assertEqual(module._refresh_days([date(2026, 12, 3), date(2026, 12, 4)], date(2026, 12, 4)), {date(2026, 12, 3)})
            with patch.object(module, "datetime", at(16, 45)):
                self.assertEqual(module._refresh_days([date(2026, 12, 3), date(2026, 12, 4)], date(2026, 12, 4)), suspects)

    def test_today_is_not_written_before_the_session_closes(self):
        """盤中抓到的當天日K是半套（2026-11-24）：13:35 前不抓也不寫，收盤後照常。"""
        today = date(2026, 12, 4)

        def at(hour, minute):
            return type("_Now", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime(2026, 12, 4, hour, minute, tzinfo=tz or module.TW_TZ))})

        def run(hour, minute):
            calls = []

            def twse(trade_date, **_kw):
                calls.append(trade_date)
                return [_bar("9101", trade_date.isoformat(), 10)]

            with patch.object(module, "datetime", at(hour, minute)), patch.object(module, "fetch_twse_day", twse), \
                    patch.object(module, "fetch_tpex_day", lambda *_a, **_k: []), \
                    patch.object(module, "_finmind_otc_day", lambda *_a, **_k: ([], "test")), \
                    patch.object(module, "_yahoo_otc_fill", lambda *_a, **_k: {}):
                module.download_official_daily_bars(days=60, delay=0, end_date=today, run_triangle_scan=False)
            return calls

        early = run(9, 20)
        self.assertNotIn(today, early)
        self.assertIn(date(2026, 12, 3), early)
        self.assertNotIn(today, run(13, 34))   # 差一分鐘也不寫
        self.assertIsNone(_volume("9101", "2026-12-04"))
        self.assertIn(today, run(13, 35))
        self.assertIsNotNone(_volume("9101", "2026-12-04"))

    def test_yesterdays_otc_page_is_not_saved_as_today(self):
        """14:05 上市已公布、櫃買還是前一天的報價：今天的上櫃先不寫；15:05 公布後寫正確的（量比前一天小也要對）。"""
        today = date(2026, 12, 4)
        fields = ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數"]

        def at(hour, minute):
            return type("_Now", (datetime,), {"now": classmethod(lambda cls, tz=None: datetime(2026, 12, 4, hour, minute, tzinfo=tz or module.TW_TZ))})

        def run(hour, minute, printed, close, shares):
            def web(url, _params):
                if url == module.TPEX_DAILY_URL:
                    return {"date": "20261204", "tables": [{"date": printed, "fields": fields,
                                                            "data": [["9201", "測試", close, "0", close, close, close, close, shares]]}]}
                return [] if url == module.TPEX_OPENAPI_URL else {"aaData": []}

            tpex = module.fetch_tpex_day
            with patch.object(module, "datetime", at(hour, minute)), \
                    patch.object(module, "fetch_twse_day", lambda d, **_k: [_bar("9101", d.isoformat(), 10)] if d == today else []), \
                    patch.object(module, "fetch_tpex_day", lambda d: tpex(d, fetcher=web)), \
                    patch.object(module, "_finmind_otc_day", lambda *_a, **_k: ([], "test")), \
                    patch.object(module, "_yahoo_otc_fill", lambda *_a, **_k: {}):
                module.download_official_daily_bars(days=3, delay=0, end_date=today, run_triangle_scan=False)

        run(14, 5, "115/12/03", "50.00", "1,000,000")
        self.assertIsNone(_volume("9201", "2026-12-04"))
        run(15, 5, "115/12/04", "52.00", "400,000")
        row = _volume("9201", "2026-12-04")
        self.assertEqual((row[0], row[2]), (52.0, 400))


if __name__ == "__main__":
    unittest.main()
