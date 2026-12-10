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

    def test_registered_with_trailing_exit(self):
        self.assertIn("bbWalk", [m["key"] for m in sm.MODELS])
        self.assertIn("boll", [c["key"] for c in sm.CATEGORIES])
        self.assertIs(sm.SIMULATORS["bbWalk"], sm.SIMULATORS["rsiLong"])
        self.assertIs(sm.SIMULATORS["bbWalkShort"], sm.SIMULATORS["rsiShort"])
        self.assertIn("bbWalkShort", [m["key"] for m in sm.MODELS])


if __name__ == "__main__":
    unittest.main()
