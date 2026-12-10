"""布林擠壓突破（bb_squeeze.py 純計算、stock_models 的 bbSqueeze／bbSqueezeShort、bb_intraday.py 盤中名單；2026-12-10 使用者的核心操作）。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import bb_intraday as bi
import bb_squeeze as bq
import database
import stock_models as sm
from database import initialize_database

TW = bi.TW_TZ


def calm_then(tail: list[tuple[float, float, float]], n: int = 170) -> tuple[list[float], list[float], list[float]]:
    """前面波動大、後面越走越窄（最後幾根帶寬是近 125 根最窄），再接 tail（每根 high, low, close）。"""
    high, low, close = [], [], []
    for i in range(n):
        amp = 3.0 + i * 0.03 if i < n - 40 else 0.4   # 前面每根上下 3～7 元（越來越大），最後 40 根只剩 0.4 元
        c = 100.0 + (amp if i % 2 else -amp)
        close.append(c)
        high.append(c + 0.2)
        low.append(c - 0.2)
    for h, lo, c in tail:
        high.append(h)
        low.append(lo)
        close.append(c)
    return high, low, close


def touch(high, low, close, i, side):
    mid, up, lo = bq.bands(close)
    return bq.squeeze_touch(high, low, close, up, lo, bq.bandwidth(mid, up, lo), i, side)


class PureTests(unittest.TestCase):
    def test_narrow_band_is_detected_after_volatility_dries_up(self):
        _high, _low, close = calm_then([])
        mid, up, lo = bq.bands(close)
        bw = bq.bandwidth(mid, up, lo)
        self.assertTrue(bq.narrow_at(bw, len(close) - 1))        # 最後一根：帶寬是近 125 根最窄的那一批
        self.assertFalse(bq.narrow_at(bw, len(close) - 60))      # 還在大波動那段：不是

    def test_first_touch_with_both_bands_opening_is_real(self):
        high, low, close = calm_then([(106.0, 100.2, 105.5)])    # 一根長紅：收盤衝出上軌，標準差變大 → 上軌往上、下軌往下
        i = len(close) - 1
        ev = touch(high, low, close, i, 1)
        self.assertIsNotNone(ev)
        self.assertTrue(ev["real"])
        self.assertTrue(ev["out"])
        _mid, up, lo = bq.bands(close)
        self.assertTrue(up[i] > up[i - 1] and lo[i] < lo[i - 1])
        self.assertAlmostEqual(ev["band"], up[i])
        self.assertIsNone(touch(high, low, close, i, -1))        # 沒碰下軌

    def test_touch_without_both_bands_opening_is_fake(self):
        high, low, close = calm_then([(101.5, 99.5, 99.6)])      # 只有盤中碰到上軌，收盤沒動：兩軌不會一起張開
        i = len(close) - 1
        ev = touch(high, low, close, i, 1)
        self.assertIsNotNone(ev)
        self.assertFalse(ev["real"])
        self.assertFalse(ev["out"])

    def test_second_touch_within_five_bars_is_not_first(self):
        high, low, close = calm_then([(106.0, 100.2, 105.5), (108.0, 105.0, 107.5)])
        self.assertIsNotNone(touch(high, low, close, len(close) - 2, 1))
        self.assertIsNone(touch(high, low, close, len(close) - 1, 1))   # 隔一根又碰：不是第一根

    def test_no_squeeze_no_signal(self):
        high, low, close = [], [], []
        for i in range(170):                                      # 波動越來越大、沒有收縮
            c = 100.0 + (1 if i % 2 else -1) * (3.0 + i * 0.05)
            close.append(c)
            high.append(c + 0.2)
            low.append(c - 0.2)
        high.append(140.0)
        low.append(100.0)
        close.append(139.0)
        _mid, up, _lo = bq.bands(close)
        self.assertGreaterEqual(high[-1], up[-1])                 # 有碰到上軌
        self.assertIsNone(touch(high, low, close, len(close) - 1, 1))

    def test_breakdown_mirror(self):
        high, low, close = calm_then([(99.8, 94.0, 94.5)])
        ev = touch(high, low, close, len(close) - 1, -1)
        self.assertIsNotNone(ev)
        self.assertTrue(ev["real"])
        self.assertTrue(ev["out"])

    def test_regime(self):
        self.assertEqual(bq.regime(12, 11, 10, 9, 0.5), "bull")
        self.assertEqual(bq.regime(9, 10, 11, 12, -0.5), "bear")
        self.assertEqual(bq.regime(12, 11, 10, 9, -0.1), "range")     # 均線排好但 DIF 在零軸下
        self.assertEqual(bq.regime(11, 12, 10, 9, 0.5), "range")
        self.assertEqual(bq.regime(12, 11, 10, None, 0.5), "")


def weekdays(start: date, n: int) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def series(high, low, close, vol=5000.0) -> sm.StockSeries:
    days = weekdays(date(2026, 1, 5), len(close))
    bars = [(d, c, h, lo, c, vol) for d, h, lo, c in zip(days, high, low, close)]
    return sm.StockSeries("1234", bars, {}, set(days), [], {})


class ModelTests(unittest.TestCase):
    def test_models_are_registered(self):
        keys = [m["key"] for m in sm.MODELS]
        self.assertIn("bbSqueeze", keys)
        self.assertIn("bbSqueezeShort", keys)
        self.assertIs(sm.SIMULATORS["bbSqueeze"], sm.simulate_bb_mid)
        self.assertEqual(next(m for m in sm.MODELS if m["key"] == "bbSqueezeShort")["side"], "short")

    def test_long_signal_needs_close_above_upper_band(self):
        high, low, close = calm_then([(106.0, 100.2, 105.5)])
        s = series(high, low, close)
        i = len(close) - 1
        why = sm.CONDITIONS["bbSqueeze"](s, i)
        self.assertIsNotNone(why)
        self.assertEqual(why["bbSq"], 1)
        self.assertEqual(why["stopAt"], round(min(low[i - 9:i + 1]), 2))
        self.assertIn(why["regime"], ("bull", "range", "bear"))
        self.assertIsNone(sm.CONDITIONS["bbSqueezeShort"](s, i))
        high2, low2, close2 = calm_then([(101.5, 99.5, 99.6)])         # 假突破：不選
        self.assertIsNone(sm.CONDITIONS["bbSqueeze"](series(high2, low2, close2), len(close2) - 1))

    def test_short_signal(self):
        high, low, close = calm_then([(99.8, 94.0, 94.5)])
        s = series(high, low, close)
        i = len(close) - 1
        why = sm.CONDITIONS["bbSqueezeShort"](s, i)
        self.assertIsNotNone(why)
        self.assertEqual(why["bbSq"], -1)
        self.assertEqual(why["stopAt"], round(max(high[i - 9:i + 1]), 2))

    def test_illiquid_stock_is_skipped(self):
        high, low, close = calm_then([(106.0, 100.2, 105.5)])
        self.assertIsNone(sm.CONDITIONS["bbSqueeze"](series(high, low, close, vol=10.0), len(close) - 1))   # 20 日均成交值不到 3000 萬


def ts(day: str, hm: str) -> int:
    return int(datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=TW).timestamp() * 1000)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.tmp.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        bi._table_ready = False

    def tearDown(self):
        self.db_patch.stop()
        self.tmp.cleanup()

    def history(self) -> list[dict]:
        """前幾天的 5 分K：先大波動、後面收縮（跟 calm_then 一樣的形狀）。"""
        high, low, close = calm_then([])
        days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
        out = []
        for k, (h, lo, c) in enumerate(zip(high, low, close)):
            day, slot = days[k // 54], k % 54
            out.append({"ts": ts(day, f"{9 + (slot * 5) // 60:02d}:{(slot * 5) % 60:02d}"), "open": c, "high": h, "low": lo, "close": c, "volume": 10})
        return out

    def monitor(self, daily: list[dict] | None = None) -> bi.BbIntradayMonitor:
        hist = self.history()
        return bi.BbIntradayMonitor(load_5m_before=lambda *a: hist, load_5m_on=lambda *a: [], load_daily=lambda code: daily or [])

    def bar(self, hm: str, h: float, lo: float, c: float, day: str = "2026-12-08") -> dict:
        return {"ts": ts(day, hm), "open": c, "high": h, "low": lo, "close": c, "volume": 50}

    def test_five_minute_squeeze_breakout_is_recorded_once(self):
        mon = self.monitor()
        rows = mon.on_bar_completed("2330", self.bar("09:00", 106.0, 100.2, 105.5))
        self.assertEqual([r["kind"] for r in rows], ["U5"])
        self.assertTrue(rows[0]["out"])
        self.assertEqual(rows[0]["barTs"], ts("2026-12-08", "09:05"))
        self.assertEqual(mon.on_bar_completed("2330", self.bar("09:00", 106.0, 100.2, 105.5)), [])     # 同一根重送：不重記
        saved = bi.load_signals("2026-12-08")
        self.assertEqual([(r["code"], r["kind"]) for r in saved], [("2330", "U5")])
        self.assertEqual(saved[0]["label"], bi.KIND_NAMES["U5"])
        again = bi.BbIntradayMonitor(load_5m_before=lambda *a: self.history(), load_5m_on=lambda *a: [], load_daily=lambda code: [])
        self.assertEqual(again.on_bar_completed("2330", self.bar("09:00", 106.0, 100.2, 105.5)), [])   # 重開機：資料庫已經有，不重記

    def test_following_three_bars_are_tracked_as_open_or_shrink(self):
        """第一根之後繼續追蹤第 2、3、4 根：那一根收完兩軌還在往外張開＝O（開），沒有＝S（縮）；第 5 根不再追蹤。"""
        mon = self.monitor()
        fed = [self.bar("09:00", 106.0, 100.2, 105.5)]
        self.assertEqual([r["kind"] for r in mon.on_bar_completed("2330", fed[0])], ["U5"])
        hist = self.history()

        def expect(nth: int) -> str:
            close = [b["close"] for b in hist + fed]
            _mid, up, lo = bq.bands(close)
            return f"U5F{nth}" + ("O" if bq.opening(up, lo, len(close) - 1) else "S")

        steps = [("09:05", 108.5, 105.0, 108.0), ("09:10", 111.0, 107.5, 110.5), ("09:15", 101.0, 99.0, 100.0)]   # 兩根續漲、一根殺回來
        kinds = []
        for nth, (hm, h, lo, c) in enumerate(steps, start=2):
            fed.append(self.bar(hm, h, lo, c))
            rows = mon.on_bar_completed("2330", fed[-1])
            self.assertEqual([r["kind"] for r in rows], [expect(nth)])
            kinds.append(rows[0]["kind"])
        self.assertEqual(kinds[:2], ["U5F2O", "U5F3O"])                                                  # 續漲的兩根：兩軌繼續張開
        self.assertEqual(mon.on_bar_completed("2330", self.bar("09:20", 100.5, 99.5, 100.0)), [])        # 第 5 根：不追蹤了
        saved = {r["kind"]: r for r in bi.load_signals("2026-12-08")}
        self.assertEqual(saved["U5F2O"]["label"], "5分K 擠壓突破↑ 第 2 根：開（兩軌繼續張開）")
        self.assertEqual(saved["U5F2O"]["stop"], saved["U5"]["stop"])                                    # 停損還是第一根那時候的

    def test_follow_up_open_and_shrink_count_as_one_kind_per_day(self):
        self.assertEqual(bi.kind_base("U5F2O"), bi.kind_base("U5F2S"))
        self.assertEqual(bi.kind_base("U5"), "U5")
        self.assertEqual(bi.kind_label("DDF4S"), "日線 擠壓跌破↓ 第 4 根：縮（縮回）")
        bi.save_signals([{"tradeDate": "2026-12-08", "code": "2330", "kind": "U5F2O", "barTs": 1, "price": 1.0}])
        self.assertIn(("2330", "U5F2"), bi.seen_today("2026-12-08"))

    def test_fake_breakout_is_not_recorded(self):
        mon = self.monitor()
        self.assertEqual(mon.on_bar_completed("2330", self.bar("09:00", 101.5, 99.5, 99.6)), [])
        self.assertEqual(bi.load_signals("2026-12-08"), [])

    def test_daily_breakout_fires_intraday_from_todays_partial_bar(self):
        high, low, close = calm_then([])
        days = weekdays(date(2026, 4, 1), len(close))
        daily = [{"ts": d, "open": c, "high": h, "low": lo, "close": c, "volume": 1000} for d, h, lo, c in zip(days, high, low, close)]
        self.assertLess(days[-1], "2026-12-08")
        mon = bi.BbIntradayMonitor(load_5m_before=lambda *a: [], load_5m_on=lambda *a: [], load_daily=lambda code: daily)
        self.assertEqual(mon.on_bar_completed("2330", self.bar("09:00", 100.3, 99.9, 100.1)), [])       # 今天還沒動
        rows = mon.on_bar_completed("2330", self.bar("09:05", 106.0, 100.2, 105.5))                      # 盤中衝出日線上軌
        self.assertEqual([r["kind"] for r in rows], ["UD"])
        self.assertIsNone(rows[0]["volX"])
        self.assertEqual(mon.on_bar_completed("2330", self.bar("09:10", 107.0, 105.0, 106.5)), [])       # 今天已經記過

    def test_daily_follow_up_is_recorded_only_near_the_close(self):
        """昨天是第一根（日線擠壓突破）→ 今天是第 2 根：13:15 以前不記，13:15 以後記一次開或縮。"""
        high, low, close = calm_then([(106.0, 100.2, 105.5)])                                            # 最後一天（昨天）＝第一根
        days = weekdays(date(2026, 4, 1), len(close))
        daily = [{"ts": d, "open": c, "high": h, "low": lo, "close": c, "volume": 1000} for d, h, lo, c in zip(days, high, low, close)]
        self.assertLess(days[-1], "2026-12-08")
        mon = bi.BbIntradayMonitor(load_5m_before=lambda *a: [], load_5m_on=lambda *a: [], load_daily=lambda code: daily)
        self.assertEqual(mon.on_bar_completed("2330", self.bar("09:00", 108.5, 105.0, 108.0)), [])      # 早上：還不記
        rows = mon.on_bar_completed("2330", self.bar("13:15", 109.0, 105.0, 108.5))
        _mid, up, lo = bq.bands(close + [108.5])
        self.assertEqual([r["kind"] for r in rows], ["UDF2" + ("O" if bq.opening(up, lo, len(close)) else "S")])
        self.assertEqual(mon.on_bar_completed("2330", self.bar("13:25", 109.0, 99.0, 99.5)), [])        # 收盤前變了也不再記第二次


if __name__ == "__main__":
    unittest.main()
