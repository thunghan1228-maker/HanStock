"""RSI 共振進多／進空（rsi_strategy.py＋stock_models 的 rsiLong／rsiShort）：跟 K 線圖「RSI版」同一套規則。"""
from __future__ import annotations

import math
import unittest
from datetime import date, timedelta

import rsi_strategy as rs
import stock_models as sm


def weekdays(start: date, n: int) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


class WilderTests(unittest.TestCase):
    def test_straight_up_is_100_and_straight_down_is_0(self):
        up = rs.rsi([float(i) for i in range(1, 30)])
        self.assertEqual(up[:14], [None] * 14)
        self.assertEqual(up[14:], [100.0] * 15)
        down = rs.rsi([float(i) for i in range(30, 1, -1)])
        self.assertEqual(down[-1], 0.0)

    def test_peek_equals_what_the_bar_would_be_if_it_closed_there(self):
        closes = [100 + 5 * math.sin(i / 3) + i * 0.2 for i in range(40)]
        w = rs.Wilder()
        for c in closes[:-1]:
            w.push(c)
        got, _ = w.peek(closes[-1])
        self.assertAlmostEqual(got, rs.rsi(closes)[-1], places=9)

    def test_weekly_rsi_uses_only_finished_weeks_plus_today(self):
        days = weekdays(date(2026, 1, 5), 150)   # 週一開始，30 週
        closes = [100 + 8 * math.sin(i / 7) + i * 0.05 for i in range(150)]
        wr, wd = rs.htf_rsi(days, closes, rs.week_key)
        i = 147   # 第 30 週的週三
        done = [closes[k] for k in range(150) if k % 5 == 4 and k < 145]   # 前 29 週每週五收盤
        expect = rs.rsi(done + [closes[i]])
        self.assertAlmostEqual(wr[i], expect[-1], places=9)
        self.assertAlmostEqual(wd[i], expect[-1] - expect[-4], places=9)


def trend_then_pullback(up: bool) -> tuple[list[float], list[float], list[float], list[float]]:
    """260 根：220 根穩穩上漲（空頭則下跌）＋一段急漲＋拉回＋轉頭（給第二套「50中軸」用）。"""
    c = []
    p = 100.0
    for i in range(225):
        p *= 1.004 if i % 3 else 0.997            # 慢慢漲、偶爾小跌
        c.append(p)
    for _ in range(6):                             # 急漲：RSI 衝到 62 以上
        p *= 1.03
        c.append(p)
    for _ in range(9):                             # 拉回：RSI 掉到 40～55
        p *= 0.985
        c.append(p)
    for _ in range(3):                             # 轉頭往上
        p *= 1.02
        c.append(p)
    if not up:
        c = [20000.0 / x for x in c]               # 倒過來＝空頭
    o = [c[0]] + c[:-1]
    h = [max(a, b) * 1.002 for a, b in zip(o, c)]
    lo = [min(a, b) * 0.998 for a, b in zip(o, c)]
    return o, h, lo, c


class AxisEventTests(unittest.TestCase):
    def test_pullback_to_fifty_then_turning_up_in_an_uptrend_is_a_long_entry(self):
        o, h, lo, c = trend_then_pullback(True)
        ev = rs.axis_events(o, h, lo, c)
        longs = [i for i, (k, _) in ev.items() if k == "L" and i >= 238]
        self.assertEqual(longs, [len(c) - 3])                 # 拉回後第一根往上的那天
        i = longs[0]
        self.assertEqual(ev[i][1], min(lo[i - 10:i + 1]))     # 停損＝最近 10 根（含當根）最低
        self.assertGreater(c[i], c[i - 1])

    def test_the_mirror_image_in_a_downtrend_is_a_short_entry(self):
        o, h, lo, c = trend_then_pullback(False)
        ev = rs.axis_events(o, h, lo, c)
        shorts = [i for i, (k, _) in ev.items() if k == "S" and i >= 238]
        self.assertEqual(shorts, [len(c) - 3])
        self.assertEqual(ev[shorts[0]][1], max(h[shorts[0] - 10:shorts[0] + 1]))
        self.assertFalse([i for i, (k, _) in ev.items() if k == "L" and i >= 238])

    def test_failed_swing_below_fifty_and_back_is_an_add_on_and_the_mirror_is_a_short_add_on(self):
        c, p = [], 100.0
        for i in range(230):                       # 溫和上漲：RSI 在 50～62 之間（不夠強，不算 50中軸進多）
            p *= 1.003 if i % 2 else 0.998
            c.append(p)
        p *= 0.99                                  # 一根跌破 50
        c.append(p)
        for _ in range(2):                         # 又站回 50
            p *= 1.008
            c.append(p)
        o = [c[0]] + c[:-1]
        h = [max(a, b) * 1.002 for a, b in zip(o, c)]
        lo = [min(a, b) * 0.998 for a, b in zip(o, c)]
        ev = rs.axis_events(o, h, lo, c, [1000.0] * len(c), swing=True)
        self.assertEqual({i: k for i, (k, _) in ev.items() if i >= 226}, {231: "FL"})
        self.assertEqual(ev[231][1], min(lo[228:232]))                           # 停損＝前一個波段低點（前 3 根＋這根的最低）
        self.assertEqual({i for i, (k, _) in rs.axis_events(o, h, lo, c).items() if i >= 226}, set())   # 不要 swing 就不列
        m = [20000.0 / x for x in c]                                              # 倒過來＝空頭裡的擺盪加碼空
        mo = [m[0]] + m[:-1]
        ev2 = rs.axis_events(mo, [max(a, b) * 1.002 for a, b in zip(mo, m)], [min(a, b) * 0.998 for a, b in zip(mo, m)], m, [1000.0] * len(m), swing=True)
        self.assertEqual({i: k for i, (k, _) in ev2.items() if i >= 226}, {231: "FS"})

    def test_needs_200_days_for_the_trend_filter(self):
        o, h, lo, c = trend_then_pullback(True)
        self.assertEqual(rs.axis_events(o[-150:], h[-150:], lo[-150:], c[-150:]), {})


class VerdictTests(unittest.TestCase):
    def test_big_timeframe_sets_the_side_and_small_one_must_turn(self):
        self.assertEqual(rs.verdict((60, 2), (55, 1), (55, 3)), {"side": 1, "go": True, "why": ""})
        self.assertFalse(rs.verdict((60, 2), (55, 1), (55, -1))["go"])            # 小週期還沒轉強
        self.assertEqual(rs.verdict((60, 2), (45, 1), (45, 1))["side"], 0)        # 大小週期矛盾 → 觀望
        self.assertEqual(rs.verdict((60, -3), (55, 1), (55, 1))["side"], 0)       # 大週期在 50 上卻往下掉 → 觀望
        self.assertEqual(rs.verdict((40, -2), (45, -1), (45, -2)), {"side": -1, "go": True, "why": ""})
        self.assertEqual(rs.verdict((None, 0), (55, 1), (55, 1))["side"], 0)

    def test_signal_needs_the_entry_and_all_three_timeframes(self):
        a = {"events": {30: ("L", 95.0)}, "rsi": [None] * 26 + [48.0, 49.0, 50.0, 47.0, 53.0], "weekRsi": [58.0] * 31, "weekDir": [1.0] * 31}
        c = [100.0] * 31
        got = rs.signal_at(a, c, 30, 1)
        self.assertEqual(got, {"rsi": 53.0, "weekRsi": 58.0, "stopAt": 95.0, "stopDist": 5.0})
        self.assertIsNone(rs.signal_at(a, c, 30, -1))                            # 方向不對
        a["weekRsi"] = [45.0] * 31
        self.assertIsNone(rs.signal_at(a, c, 30, 1))                             # 週線在 50 下：不做多
        a["weekRsi"], a["rsi"][27] = [58.0] * 31, 55.0
        self.assertIsNone(rs.signal_at(a, c, 30, 1))                             # 日線沒有比 3 天前高：小週期沒轉強


def series(o: list[float], h: list[float], lo: list[float], c: list[float]) -> sm.StockSeries:
    days = weekdays(date(2026, 1, 5), len(c))
    bars = [(d, a, b, x, y, 5000.0) for d, a, b, x, y in zip(days, o, h, lo, c)]
    return sm.StockSeries("1234", bars, {}, set(days), [], {})


class SimulateTests(unittest.TestCase):
    def test_long_trailing_stop_follows_the_ten_day_low(self):
        # 第 0 天訊號（停損 95），隔天開盤 100 買；一路墊高，第 12 天跌破移動後的停損
        c = [100.0, 101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111, 95]
        o = [100.0] + c[:-1]
        lo = [x - 1 for x in c]
        h = [x + 1 for x in c]
        s = series(o, h, lo, c)
        tr = sm.simulate_rsi(s, [(0, {"stopAt": 95.0})], side="long")
        self.assertEqual(len(tr), 1)
        t = tr[0]
        trail = min(lo[2:12])                                                      # 第 11 天收完時的最近 10 天最低
        self.assertEqual((t["entry"], t["exit"], t["reason"], t["open"]), (100.0, trail, "stop", False))
        self.assertAlmostEqual(t["ret"], round((trail / 100 - 1) * 100 - sm.COST_PCT, 2))

    def test_open_below_the_stop_is_skipped_and_short_side_mirrors(self):
        c = [100.0, 90, 89, 88]
        s = series([100.0, 94, 90, 89], [101.0, 95, 91, 90], [99.0, 89, 88, 87], c)
        self.assertEqual(sm.simulate_rsi(s, [(0, {"stopAt": 95.0})], side="long"), [])   # 開盤 94 已經在停損 95 下面：不買
        tr = sm.simulate_rsi(s, [(0, {"stopAt": 105.0})], side="short")
        self.assertEqual((tr[0]["entry"], tr[0]["open"], tr[0]["side"]), (94.0, True, "short"))
        self.assertAlmostEqual(tr[0]["ret"], round((1 - 88 / 94) * 100 - sm.COST_PCT, 2))

    def test_max_hold(self):
        n = sm.RSI_MAX_HOLD + 5
        c = [100.0 + i for i in range(n)]
        s = series([100.0] + c[:-1], [x + 1 for x in c], [x - 1 for x in c], c)
        t = sm.simulate_rsi(s, [(0, {"stopAt": 90.0})], side="long")[0]
        self.assertEqual((t["reason"], t["exitIdx"]), ("maxHold", sm.RSI_MAX_HOLD))

    def test_models_are_registered(self):
        keys = [m["key"] for m in sm.MODELS]
        self.assertIn("rsiLong", keys)
        self.assertIn("rsiShort", keys)
        self.assertIn("rsi", [c["key"] for c in sm.CATEGORIES])
        self.assertEqual(sm.load_days(), sm.BACKTEST_DAYS + sm.WARMUP_DAYS + sm.MRL_EXTRA_DAYS + sm.RSI_EXTRA_DAYS)
        self.assertGreaterEqual(sm.WARMUP_DAYS + sm.MRL_EXTRA_DAYS + sm.RSI_EXTRA_DAYS, 200)   # 200 日均線要暖身 200 天


if __name__ == "__main__":
    unittest.main()
