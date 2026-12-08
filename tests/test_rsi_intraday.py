"""RSI 共振・15 分K 盤中名單（rsi_intraday.py）。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import database
import rsi_intraday as ri
from database import initialize_database

TW = ri.TW_TZ


def ts(day: str, hm: str) -> int:
    return int(datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=TW).timestamp() * 1000)


def bar(t: int, c: float, o: float | None = None) -> dict:
    o = c if o is None else o
    return {"ts": t, "open": o, "high": max(o, c) + 0.5, "low": min(o, c) - 0.5, "close": c, "volume": 10}


class AggregateTests(unittest.TestCase):
    def test_fifteen_minute_bars_from_five_minute_bars(self):
        bars = [bar(ts("2026-12-08", hm), c) for hm, c in (("09:00", 10), ("09:05", 12), ("09:10", 11), ("09:15", 13), ("09:20", 9), ("09:25", 14))]
        k15 = ri.aggregate(bars, 15)
        self.assertEqual([(b["open"], b["high"], b["low"], b["close"], b["volume"]) for b in k15], [(10, 12.5, 9.5, 11, 30), (13, 14.5, 8.5, 14, 30)])
        self.assertEqual(k15[1]["ts"], ts("2026-12-08", "09:15"))

    def test_full_resonance_needs_seven_lights_on_the_same_side(self):
        self.assertEqual(ri.full_side({k: 55.0 for k in ri.LIGHT_TFS}), 1)
        self.assertEqual(ri.full_side({**{k: 45.0 for k in ri.LIGHT_TFS}, "month": None}), -1)       # 7 顆也夠
        self.assertEqual(ri.full_side({**{k: 45.0 for k in ri.LIGHT_TFS}, "month": 60.0}), 0)       # 月線那顆不同邊
        self.assertEqual(ri.full_side({**{k: 45.0 for k in ri.LIGHT_TFS}, "month": None, "week": None}), 0)   # 只剩 6 顆

    def test_weekly_light_uses_the_finished_weeks_plus_the_current_price(self):
        days = [f"2026-{m:02d}-{d:02d}" for m in range(1, 13) for d in (5, 6, 7, 8, 9) ][:240]
        daily = [(d, 100.0 + i * 0.3 + (3 if i % 4 == 0 else -2)) for i, d in enumerate(days)]
        bars5 = [bar(ts("2026-12-29", "09:00"), 50.0)]   # 現價大跌
        lt = ri.lights(bars5, daily, "2026-12-29")
        self.assertLess(lt["daily"], 50)
        self.assertIsNone(lt["m10"])                                # 只有一根 5 分K：分K 那幾顆還沒資料


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.tmp.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        ri._table_ready = False

    def tearDown(self):
        self.db_patch.stop()
        self.tmp.cleanup()

    def monitor(self, daily_up: bool = True):
        daily = [(f"2026-{m:02d}-{d:02d}", (10.0 + i * 0.25) if daily_up else (500.0 - i)) for i, (m, d) in enumerate((m, d) for m in range(1, 12) for d in range(1, 29) if d % 7)]
        hist = []   # 前 6 天的 5 分K（一路小漲）：60 分、30 分 RSI 才算得出來
        p = 50.0
        for day in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-07"):
            for k in range(54):
                p += 0.1 if k % 3 else -0.05
                hist.append(bar(ts(day, f"{9 + (k * 5) // 60:02d}:{(k * 5) % 60:02d}"), p))
        return ri.RsiIntradayMonitor(load_5m_before=lambda *a: hist, load_5m_on=lambda *a: [], load_daily=lambda code: daily)

    def feed(self, mon, closes, start="09:00", day="2026-12-08"):
        out = []
        h, m = map(int, start.split(":"))
        for c in closes:
            out += mon.on_bar_completed("2330", bar(ts(day, f"{h:02d}:{m:02d}"), c), persist=True)
            m += 5
            h, m = h + m // 60, m % 60
        return out

    def test_entry_with_full_resonance_is_recorded_once_a_day(self):
        mon = self.monitor(True)
        with patch.object(ri.rs, "axis_events", lambda *a, **k: {len(a[3]) - 1: ("L", 99.0)}), patch.object(ri, "_group_and_name", lambda code: ("半導體", "台積電")):
            got = self.feed(mon, [100 + i for i in range(60)])                     # 一路漲：每顆燈都在 50 上
        self.assertEqual([(r["kind"], r["code"], r["name"], r["stop"]) for r in got], [("AL", "2330", "台積電", 99.0)])   # 只記一次
        self.assertEqual([s["kind"] for s in ri.load_signals("2026-12-08")], ["AL"])
        self.assertEqual(ri.seen_today("2026-12-08"), {("2330", "long")})

    def test_only_on_fifteen_minute_boundaries_and_lights_must_agree(self):
        mon = self.monitor(False)                                                    # 日／週／月一路跌：燈不會全紅
        calls = []

        def fake(*a, **k):
            calls.append(len(a[3]))
            return {len(a[3]) - 1: ("L", 99.0)}
        with patch.object(ri.rs, "axis_events", fake):
            got = self.feed(mon, [100 + i for i in range(6)])
        self.assertEqual(got, [])
        self.assertEqual(len(calls), 2)                                              # 09:10、09:25 那兩根收完才湊滿 15 分K

    def test_watch_signals_and_other_kinds_are_ignored(self):
        mon = self.monitor(True)
        with patch.object(ri.rs, "axis_events", lambda *a, **k: {len(a[3]) - 1: ("FL", 99.0)}):
            self.assertEqual(self.feed(mon, [100 + i for i in range(30)]), [])      # 擺盪加碼多不記（回測做多都賠）


if __name__ == "__main__":
    unittest.main()
