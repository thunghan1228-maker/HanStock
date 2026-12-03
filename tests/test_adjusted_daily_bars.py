from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
import dividend_adjust
import price_adjust
from daily_bars_store import adjust_daily_bar_dicts


def _bars():
    days = ["2026-07-01", "2026-07-02", "2026-07-03", "2026-07-06"]
    return [{"ts": d + "T00:00:00+00:00", "open": 100.0, "high": 110.0, "low": 90.0, "close": 100.0, "volume": 1000, "instNet": 5} for d in days]


class AdjustedDailyBarsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_no_events_returns_original(self) -> None:
        bars = _bars()
        out, used = adjust_daily_bar_dicts("2330", bars)
        self.assertEqual(out, bars)
        self.assertEqual(used, [])

    def test_dividend_and_split_events_adjust_prior_bars(self) -> None:
        dividend_adjust.save_events([{"code": "2330", "date": "2026-07-03", "prevClose": 100.0, "refPrice": 95.0, "factor": 0.95, "source": "twse", "note": "息"}])
        price_adjust.save_events([{"code": "2330", "date": "2026-07-06", "prevClose": 100.0, "refPrice": 50.0, "factor": 0.5, "source": "twse", "note": "分割"}])
        out, used = adjust_daily_bar_dicts("2330", _bars())
        self.assertAlmostEqual(out[0]["close"], 100.0 * 0.95 * 0.5)   # 兩個事件以前：連乘
        self.assertAlmostEqual(out[2]["close"], 50.0)                 # 除息當天以後只套分割
        self.assertAlmostEqual(out[3]["close"], 100.0)                # 最後一根原價
        self.assertEqual(out[0]["volume"], round(1000 / (0.95 * 0.5)))
        self.assertEqual(out[0]["instNet"], 5)                        # 其他欄位保留
        self.assertEqual([e["date"] for e in used], ["2026-07-03", "2026-07-06"])

    def test_rights_event_also_adjusts(self) -> None:
        """2026-12-03 富喬：配股除權 XQ 還原日線有還原 → 我們也還原（均線分數那邊照舊不用）。"""
        dividend_adjust.save_events([{"code": "1815", "date": "2026-07-03", "prevClose": 134.0, "refPrice": 127.2, "source": "twse", "note": "權"}])
        out, used = adjust_daily_bar_dicts("1815", _bars())
        self.assertAlmostEqual(out[0]["close"], 100.0 * 127.2 / 134.0, places=3)
        self.assertAlmostEqual(out[2]["close"], 100.0)
        self.assertEqual([e["date"] for e in used], ["2026-07-03"])
        self.assertEqual(dividend_adjust.load_events(["1815"]), {})

    def test_other_stock_events_ignored(self) -> None:
        dividend_adjust.save_events([{"code": "2317", "date": "2026-07-03", "prevClose": 100.0, "refPrice": 95.0, "factor": 0.95, "source": "twse", "note": "息"}])
        out, used = adjust_daily_bar_dicts("2330", _bars())
        self.assertEqual(out[0]["close"], 100.0)
        self.assertEqual(used, [])


if __name__ == "__main__":
    unittest.main()
