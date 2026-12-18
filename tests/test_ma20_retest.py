"""月線攻防（自選條件）的算式：多方＝20MA 往上、回測月線後一根長紅站回；空方＝正好相反。純算式，沒有資料庫。"""
from __future__ import annotations

import math
import unittest

import ma20_retest as module


def trend_then_turn(direction: int, n_trend: int = 150, start: float = 50.0, step: float = 0.008, volume: int = 3000):
    """前面一路漲（direction=1）或一路跌（-1）→ 連 3 天反向走 3%（回檔／反彈）→ 最後一根長紅（長黑）4.5%。回傳 (o, h, l, c, v) 五欄。
    價格 50 元起跳、量 3000 張：成交值遠大於 3,000 萬門檻。"""
    o, h, l, c, v = [], [], [], [], []

    def add(prev: float, close: float, open_: float, vol: int) -> None:
        o.append(open_)
        c.append(close)
        h.append(max(open_, close) * 1.004)
        l.append(min(open_, close) * 0.996)
        v.append(vol)

    p = start
    for _ in range(n_trend):
        prev, p = p, p * (1 + direction * step)
        add(prev, p, prev * 1.001 if direction > 0 else prev * 0.999, volume)
    for _ in range(3):
        prev, p = p, p * (1 - direction * 0.03)
        add(prev, p, prev * (1 - direction * 0.005), int(volume * 5 / 6))
    prev, p = p, p * (1 + direction * 0.045)
    add(prev, p, prev * (1 - direction * 0.002), int(volume * 5 / 3))
    return o, h, l, c, v


def features(cols):
    o, h, l, c, v = cols
    return module.features_at(o, h, l, c, v, module.ma_series(c, 20), len(c) - 1)


class MaSeriesTests(unittest.TestCase):
    def test_simple_moving_average_with_nan_warmup(self) -> None:
        out = module.ma_series([1, 2, 3, 4, 5, 6], 3)
        self.assertTrue(all(math.isnan(x) for x in out[:2]))
        self.assertEqual(out[2:], [2.0, 3.0, 4.0, 5.0])
        self.assertTrue(all(math.isnan(x) for x in module.ma_series([1, 2], 3)))


class PatternTests(unittest.TestCase):
    def test_long_pattern_hits_and_short_does_not(self) -> None:
        f = features(trend_then_turn(+1))
        self.assertTrue(module.long_hit(f))
        self.assertFalse(module.short_hit(f))
        self.assertGreaterEqual(f["ma20_slope5"], 0.3)
        self.assertEqual(f["consec_red"], 1.0)
        self.assertGreater(f["body"], 2.0)
        self.assertLess(f["pc_ma20"], 0)   # 昨天收在月線下面（回檔進月線）

    def test_short_pattern_is_the_mirror(self) -> None:
        f = features(trend_then_turn(-1))
        self.assertTrue(module.short_hit(f))
        self.assertFalse(module.long_hit(f))
        self.assertLessEqual(f["ma20_slope5"], -0.3)
        self.assertEqual(f["consec_black"], 1.0)
        self.assertLess(f["body"], -2.0)
        self.assertGreater(f["pc_ma20"], 0)   # 昨天收在月線上面（反彈進月線）

    def test_each_long_condition_is_needed(self) -> None:
        """每一條單獨改成剛好不夠，就不算（防止哪一條被悄悄拿掉）。"""
        base = features(trend_then_turn(+1))
        self.assertTrue(module.long_hit(base))
        for key, bad in {
            "ma20_slope5": 0.29,       # 20MA 沒在往上
            "ma20_slope1": 0.0,        # 今天沒比昨天高
            "max_c_ma20_10": 2.9,      # 之前沒先站在月線上 3% 以上
            "min_l_ma20_3": 1.6,       # 近 3 天最低價沒碰到月線
            "pc_ma20": 2.1,            # 昨天已經在月線上面好一段（不是回檔）
            "body": 1.9,               # 不夠長
            "c_ma20": 0.2,             # 收盤沒站穩月線
            "consec_red": 2.0,         # 不是回檔後第一根紅K
        }.items():
            self.assertFalse(module.long_hit({**base, key: bad}), key)
        # 邊界剛好等於門檻算（≥／≤）
        self.assertTrue(module.long_hit({**base, "ma20_slope5": 0.3, "max_c_ma20_10": 3.0, "min_l_ma20_3": 1.5, "pc_ma20": 2.0,
                                         "body": 2.0, "c_ma20": 0.3}))

    def test_each_short_condition_is_needed(self) -> None:
        base = features(trend_then_turn(-1))
        self.assertTrue(module.short_hit(base))
        for key, bad in {
            "ma20_slope5": -0.29,
            "ma20_slope1": 0.0,
            "min_c_ma20_10": -2.9,
            "max_h_ma20_3": -1.6,
            "pc_ma20": -2.1,
            "body": -1.9,
            "c_ma20": -0.2,
            "consec_black": 2.0,
        }.items():
            self.assertFalse(module.short_hit({**base, key: bad}), key)
        self.assertTrue(module.short_hit({**base, "ma20_slope5": -0.3, "min_c_ma20_10": -3.0, "max_h_ma20_3": -1.5, "pc_ma20": -2.0,
                                          "body": -2.0, "c_ma20": -0.3}))

    def test_close_matters_not_the_intraday_pierce(self) -> None:
        """使用者：不管盤中有沒有跌破 20MA，只要收盤站上、收紅就算——最低價跌破月線很多一樣算；但收盤沒站上就不算。"""
        o, h, l, c, v = trend_then_turn(+1)
        deep = list(l)
        deep[-1] = min(l[-1], module.ma_series(c, 20)[-1] * 0.93)    # 今天盤中一度跌破月線 7%
        f = features((o, h, deep, c, v))
        self.assertLess(f["min_l_ma20_3"], 0)
        self.assertTrue(module.long_hit(f))
        c2 = list(c)
        c2[-1] = module.ma_series(c, 20)[-1] * 0.995                 # 收盤在月線下面（就算收紅）
        o2 = list(o)
        o2[-1] = c2[-1] * 0.96
        self.assertFalse(module.long_hit(features((o2, h, l, c2, v))))

    def test_not_a_retest_when_it_just_runs_up(self) -> None:
        """一路噴在月線上面（昨天離月線很遠）的長紅不是回測。"""
        o, h, l, c, v = trend_then_turn(+1)
        # 把最後 4 天換成連續 3% 的紅K，月線上面一路噴
        p = c[-5]
        for k in range(-4, 0):
            prev, p = p, p * 1.03
            o[k], c[k], h[k], l[k] = prev * 1.001, p, p * 1.004, prev * 0.999
        self.assertFalse(module.long_hit(features((o, h, l, c, v))))


class GuardTests(unittest.TestCase):
    def test_not_enough_bars_or_bad_values(self) -> None:
        o, h, l, c, v = trend_then_turn(+1)
        self.assertIsNone(module.features_at(o[:20], h[:20], l[:20], c[:20], v[:20], module.ma_series(c[:20], 20), 19))
        bad = list(c)
        bad[-1] = 0.0
        self.assertIsNone(features((o, h, l, bad, v)))
        nan_ma = module.ma_series(c, 20)
        nan_ma[-3] = math.nan
        self.assertIsNone(module.features_at(o, h, l, c, v, nan_ma, len(c) - 1))

    def test_liquidity_filter(self) -> None:
        o, h, l, c, v = trend_then_turn(+1)
        i = len(c) - 1
        self.assertTrue(module.liquid(c, v, i))
        thin = [1.0] * len(v)    # 每天 1 張：成交值遠低於 3,000 萬
        self.assertFalse(module.liquid(c, thin, i))
        penny = [5.0] * len(c)   # 股價 5 元
        self.assertFalse(module.liquid(penny, v, i))
        # 今天的量不算（盤中量還沒走完）：近 20 天（不含今天）才看
        spike = list(thin)
        spike[-1] = 10 ** 7
        self.assertFalse(module.liquid(c, spike, i))

    def test_hits_helper(self) -> None:
        o, h, l, c, v = trend_then_turn(+1)
        out = module.hits(o, h, l, c, v)
        self.assertTrue(out["long"] and not out["short"])
        self.assertEqual(out["features"], features((o, h, l, c, v)))
        o, h, l, c, v = trend_then_turn(-1)
        out = module.hits(o, h, l, c, v)
        self.assertTrue(out["short"] and not out["long"])
        # 太少根
        self.assertEqual(module.hits(o[:30], h[:30], l[:30], c[:30], v[:30]), {"long": False, "short": False, "features": None})
        # 成交值太小的不算
        o, h, l, c, v = trend_then_turn(+1, volume=1)
        v[-1] = 5000
        self.assertFalse(module.hits(o, h, l, c, v)["long"])


if __name__ == "__main__":
    unittest.main()
