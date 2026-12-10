"""布林沿上軌走（stock_models 的 bbWalk，2026-12-10 使用者）：連 3 天收盤在 20 日布林上軌上（第 3 天）＋收盤在 50 日線上、50 日線往上。"""

from __future__ import annotations

import unittest
from datetime import date, timedelta

import stock_models as sm


def weekdays(start: date, n: int) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def series(c: list[float]) -> sm.StockSeries:
    days = weekdays(date(2026, 1, 5), len(c))
    bars = [(d, x, x * 1.01, x * 0.99, x, 5000.0) for d, x in zip(days, c)]
    return sm.StockSeries("1234", bars, {}, set(days), [], {})


def upper(c: list[float], i: int) -> float:
    w = c[i - 19:i + 1]
    m = sum(w) / 20
    return m + 2 * (sum((x - m) ** 2 for x in w) / 20) ** 0.5


class BbWalkTests(unittest.TestCase):
    def _trend_then_burst(self, burst: list[float]) -> list[float]:
        base = [100.0 + i * 0.5 + (1 if i % 2 else -1) for i in range(80)]   # 慢慢往上、有點上下抖（標準差不是 0）
        return base + burst

    def test_third_day_above_upper_band_is_signal(self):
        c = self._trend_then_burst([150.0, 160.0, 170.0, 180.0])
        s = series(c)
        n = len(c)
        self.assertTrue(all(c[k] > upper(c, k) for k in (n - 4, n - 3, n - 2)))
        self.assertIsNone(sm.cond_bb_walk(s, n - 3))           # 第 2 天：還沒連 3 天
        why = sm.cond_bb_walk(s, n - 2)                       # 第 3 天：算
        self.assertIsNotNone(why)
        self.assertEqual(why["bbWalk"], 3)
        self.assertAlmostEqual(why["upper"], round(upper(c, n - 2), 2))
        self.assertEqual(why["stopAt"], round(min(x * 0.99 for x in c[n - 11:n - 1]), 2))
        self.assertIsNone(sm.cond_bb_walk(s, n - 1))           # 第 4 天：已經連 4 天，不重複算
        sig = sm.signals_for(s, sm.CONDITIONS["bbWalk"], 60)
        self.assertEqual([i for i, _ in sig], [n - 2])

    def test_downtrend_is_not_signal(self):
        base = [200.0 - i * 0.8 + (1 if i % 2 else -1) for i in range(80)]   # 50 日線往下
        c = base + [base[-1] * 1.15, base[-1] * 1.4, base[-1] * 1.75]
        s = series(c)
        n = len(c)
        self.assertTrue(all(c[k] > upper(c, k) for k in (n - 3, n - 2, n - 1)))
        self.assertIsNone(sm.cond_bb_walk(s, n - 1))

    def test_short_third_day_below_lower_band_in_downtrend(self):
        base = [200.0 - i * 0.5 + (1 if i % 2 else -1) for i in range(80)]   # 慢慢往下、50 日線往下
        c = base + [base[-1] * 0.85, base[-1] * 0.75, base[-1] * 0.66, base[-1] * 0.58]
        s = series(c)
        n = len(c)
        lower = lambda k: 2 * (sum(c[k - 19:k + 1]) / 20) - upper(c, k)
        self.assertTrue(all(c[k] < lower(k) for k in (n - 4, n - 3, n - 2)))
        self.assertIsNone(sm.cond_bb_walk_short(s, n - 3))
        why = sm.cond_bb_walk_short(s, n - 2)
        self.assertIsNotNone(why)
        self.assertEqual(why["bbWalk"], -3)
        self.assertAlmostEqual(why["lower"], round(lower(n - 2), 2))
        self.assertEqual(why["stopAt"], round(max(x * 1.01 for x in c[n - 11:n - 1]), 2))
        self.assertIsNone(sm.cond_bb_walk_short(s, n - 1))     # 連 4 天：不重複算
        self.assertIsNone(sm.cond_bb_walk(s, n - 2))           # 多方不會算到

    def test_registered_exits(self):
        self.assertIn("bbWalk", [m["key"] for m in sm.MODELS])
        self.assertIn("boll", [c["key"] for c in sm.CATEGORIES])
        self.assertIs(sm.SIMULATORS["bbWalk"], sm.simulate_bb_mid)              # 2026-12-10：改成破中軌連 3 天才賣
        self.assertIs(sm.SIMULATORS["bbWalkShort"], sm.SIMULATORS["rsiShort"])
        self.assertIn("bbWalkShort", [m["key"] for m in sm.MODELS])


def bars_series(rows: list[tuple[float, float, float, float]]) -> sm.StockSeries:
    """rows＝(開, 高, 低, 收)。"""
    days = weekdays(date(2026, 1, 5), len(rows))
    return sm.StockSeries("1234", [(d, o, h, lo, c, 5000.0) for d, (o, h, lo, c) in zip(days, rows)], {}, set(days), [], {})


class BbMidExitTests(unittest.TestCase):
    """布林沿上軌走出場：收盤跌破中軌（20 日線）連 3 天站不回，第 3 天收盤賣；停損固定（不跟著移）；最多 60 天。"""

    def _base(self) -> list[tuple[float, float, float, float]]:
        return [(100.0, 101.0, 99.0, 100.0)] * 30   # 20 日線＝100

    def test_three_closes_below_mid_band(self):
        rows = self._base() + [(100.0, 101.0, 99.5, 99.0), (99.0, 100.0, 98.5, 100.5), (100.0, 100.5, 98.5, 99.0), (99.0, 99.5, 98.0, 98.8), (98.8, 99.0, 98.0, 98.5)]
        s = bars_series(rows)
        t = sm.simulate_bb_mid(s, [(29, {"stopAt": 90.0})])
        self.assertEqual(len(t), 1)
        # 第 30 根收 99 跌破、第 31 根站回 → 重算；第 32、33、34 根連 3 天在中軌下 → 第 34 根收盤賣
        self.assertEqual(t[0]["reason"], "mid3")
        self.assertEqual(t[0]["exitIdx"], 34)
        self.assertEqual(t[0]["exit"], 98.5)
        self.assertFalse(t[0]["open"])

    def test_fixed_stop_does_not_trail(self):
        up = [(100.0 + k, 101.0 + k, 99.5 + k, 100.5 + k) for k in range(15)]   # 一路漲：10 天低點移動停損會跟上來，這裡不跟
        rows = self._base() + up + [(110.0, 110.0, 95.0, 96.0)]
        s = bars_series(rows)
        t = sm.simulate_bb_mid(s, [(29, {"stopAt": 94.0})])
        self.assertEqual(t[0]["reason"], "hold")        # 還沒碰 94、也還沒連 3 天在中軌下
        self.assertTrue(t[0]["open"])
        t2 = sm.simulate_bb_mid(bars_series(rows + [(96.0, 96.0, 93.0, 93.5)]), [(29, {"stopAt": 94.0})])
        self.assertEqual(t2[0]["reason"], "stop")
        self.assertEqual(t2[0]["exit"], 94.0)

    def test_skips_gap_up_limit_and_open_below_stop(self):
        rows = self._base() + [(109.9, 110.0, 109.0, 110.0)]
        self.assertEqual(sm.simulate_bb_mid(bars_series(rows), [(29, {"stopAt": 90.0})]), [])   # 開盤就漲停買不到
        rows = self._base() + [(89.0, 90.0, 88.0, 89.5)]
        self.assertEqual(sm.simulate_bb_mid(bars_series(rows), [(29, {"stopAt": 90.0})]), [])   # 開盤就破停損不買


if __name__ == "__main__":
    unittest.main()
