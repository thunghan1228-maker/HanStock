"""量價規則（2026-12-12 使用者：影片量價）：上漲段溫和放量、天量、頂背離，和回測比較裡的新比較。"""

from __future__ import annotations

import random
import unittest
from datetime import date, timedelta
from unittest.mock import patch

import stock_models as sm
import stock_models_tuning as tuning


def weekdays(start: date, n: int) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def from_arrays(closes, *, opens=None, highs=None, lows=None, vols=None, start: date = date(2025, 1, 6), **kw) -> sm.StockSeries:
    n = len(closes)
    days = weekdays(start, n)
    opens = opens or list(closes)
    highs = highs or [c + 1 for c in closes]
    lows = lows or [c - 1 for c in closes]
    vols = vols or [1000.0] * n
    bars = [(d, o, h, l, c, v) for d, o, h, l, c, v in zip(days, opens, highs, lows, closes, vols)]
    inst = kw.pop("inst", {})
    return sm.StockSeries(kw.pop("code", "1111"), bars, inst, set(days), [], kw.pop("revenue", {}), **kw)


def random_bars(seed: int, n: int = 320) -> list[tuple]:
    """隨機走勢：價格跳 0.5 元一檔（會有同價）、量的水準慢慢飄、偶爾 4～6 倍爆量、上影線有長有短。"""
    rng = random.Random(seed)
    days = weekdays(date(2025, 1, 6), n)
    c, level = 50.0, 1000.0
    bars = []
    for k in range(n):
        o = round(c * (1 + rng.uniform(-0.01, 0.01)) * 2) / 2
        c = max(5.0, round(c * (1 + rng.gauss(0.002, 0.02)) * 2) / 2)
        h = max(o, c) + rng.choice([0, 0, 0.5, 1.0, 2.0, 4.0])
        lo = min(o, c) - rng.choice([0, 0.5, 1.0])
        level = max(200.0, level * (1 + rng.gauss(0, 0.08)))
        v = round(level * rng.uniform(0.7, 1.3) * rng.choice([1] * 15 + [4, 6]))
        bars.append((days[k], o, h, lo, c, float(v)))
    return bars


def series_of(bars: list[tuple], code: str = "1111") -> sm.StockSeries:
    return sm.StockSeries(code, bars, {}, set(), [], {})


# ------------------------------------------------------------------ 照文字定義直接寫的參考版（慢、好讀），拿來對照正式版

def ref_runup(s: sm.StockSeries, i: int) -> tuple[int, int] | None:
    if i - 5 < 0:
        return None
    p = None
    for k in range(i - 5, i):
        if p is None or s.high[k] >= s.high[p]:
            p = k
    lo = max(0, p - 20)
    if p - 1 < lo:
        return None
    t = None
    for k in range(lo, p):
        if t is None or s.low[k] <= s.low[t]:
            t = k
    return (t, p) if p - t >= 3 else None


def ref_warm(s: sm.StockSeries, i: int) -> dict[str, bool]:
    out = {"w1": False, "w2": False, "w3": False, "warm": False, "shrink": False}
    leg = ref_runup(s, i)
    if not leg:
        return out
    t, p = leg
    run = list(range(t + 1, p + 1))
    if s.v20[t] is None or any(s.v20[k - 1] is None for k in run):
        return out

    def mean(xs):
        return sum(xs) / len(xs)

    run_vol = mean([s.vol[k] for k in run])
    up = [s.vol[k] for k in run if s.close[k] > s.close[k - 1]]
    down = [s.vol[k] for k in run if s.close[k] < s.close[k - 1]]
    w1 = run_vol >= 1.2 * s.v20[t]
    w2 = all(not (s.vol[k] >= 3 * s.v20[k - 1]) for k in run)
    w3 = False if not up else (True if not down else mean(up) > mean(down))
    shrink = mean([s.vol[k] for k in range(p + 1, i + 1)]) <= 0.7 * run_vol
    return {"w1": w1, "w2": w2, "w3": w3, "warm": w1 and w2 and w3, "shrink": shrink}


def ref_climax_bar(s: sm.StockSeries, k: int) -> bool:
    if k - 119 < 0 or k - 1 < 0 or s.v20[k - 1] is None:
        return False
    return (s.vol[k] >= 3 * s.v20[k - 1] and s.vol[k] == max(s.vol[k - 119:k + 1])
            and s.close[k] >= 0.97 * max(s.close[k - 59:k + 1]))


def ref_bad(s: sm.StockSeries, k: int) -> bool:
    rng = s.high[k] - s.low[k]
    return s.close[k] < s.open[k] or (rng > 0 and s.high[k] - max(s.open[k], s.close[k]) >= 0.5 * rng)


def ref_climax(s: sm.StockSeries, i: int) -> bool:
    return any(ref_climax_bar(s, k) for k in range(i - 2, i + 1) if k >= 0)


def ref_climax_bad(s: sm.StockSeries, i: int) -> bool:
    return any(ref_climax_bar(s, k) and ref_bad(s, k) for k in range(i - 2, i + 1) if k >= 0)


def ref_divergence(s: sm.StockSeries, i: int) -> bool:
    if i - 60 < 0:
        return False
    q = None
    for k in range(i - 60, i - 9):
        if q is None or s.close[k] >= s.close[q]:
            q = k
    v5 = [s.v5[k] for k in range(i - 2, i + 1)]
    if s.v5[q] is None or any(v is None for v in v5):
        return False
    return max(s.close[i - 2:i + 1]) > s.close[q] and max(v5) < 0.8 * s.v5[q]


# ------------------------------------------------------------------ 上漲段

RUN_CLOSES = (98.0, 101.0, 104.0, 103.0, 107.0)


def leg_series(*, run_closes=RUN_CLOSES, run_vols=(1500, 1500, 1500, 1000, 1500), pull_vols=(800, 800, 800),
               run_highs=None, run_lows=None, patch_lows: dict[int, float] | None = None,
               patch_highs: dict[int, float] | None = None) -> sm.StockSeries:
    """0～29 平盤（收 100、量 1000）、30 是起漲點（最低 95）、31～35 上漲段（35 最高 108）、36～38 拉回；看第 38 天。"""
    closes = [100.0] * 30 + [96.0] + list(run_closes) + [105.0, 104.0, 103.0]
    highs = [101.0] * 30 + [97.0] + list(run_highs or [c + 1 for c in run_closes]) + [106.0, 105.0, 104.0]
    lows = [99.0] * 30 + [95.0] + list(run_lows or [c - 1 for c in run_closes]) + [104.0, 103.0, 102.0]
    for k, v in (patch_lows or {}).items():
        lows[k] = v
    for k, v in (patch_highs or {}).items():
        highs[k] = v
    vols = [1000.0] * 31 + [float(v) for v in run_vols] + [float(v) for v in pull_vols]
    return from_arrays(closes, highs=highs, lows=lows, vols=vols)


class RunupLegTests(unittest.TestCase):
    def test_indices(self) -> None:
        s = leg_series()
        self.assertEqual(sm.runup_leg(s, 38), (30, 35))
        self.assertIsNone(sm.runup_leg(s, 4))                      # 前面不到 5 根
        self.assertIsNone(sm.runup_leg(s, 99))

    def test_ties_take_the_latest(self) -> None:
        s = leg_series(patch_highs={37: 108.0}, patch_lows={25: 95.0})   # 35、37 一樣高；25、30 一樣低
        self.assertEqual(sm.runup_leg(s, 38), (30, 37))

    def test_too_short_leg(self) -> None:
        s = leg_series(patch_lows={34: 90.0})                      # 最低點在高點前一根：上漲段只有 1 根
        self.assertIsNone(sm.runup_leg(s, 38))
        self.assertEqual(sm.warm_volume(s, 38), {"w1": False, "w2": False, "w3": False, "warm": False, "shrink": False})


class WarmVolumeTests(unittest.TestCase):
    def test_warm_and_shrink(self) -> None:
        w = sm.warm_volume(leg_series(), 38)
        self.assertEqual({k: w[k] for k in ("w1", "w2", "w3", "warm", "shrink")},
                         {"w1": True, "w2": True, "w3": True, "warm": True, "shrink": True})
        self.assertEqual((w["runFrom"], w["peak"], w["runBars"], w["baseVol"]), (leg_series().dates[30], leg_series().dates[35], 5, 1000))
        self.assertEqual(w["runVolX"], 1.4)                         # (1500×4＋1000)÷5＝1400
        self.assertEqual((w["upVol"], w["downVol"]), (1500, 1000))
        self.assertEqual(w["pullVolX"], round(800 / 1400, 2))

    def test_w1_not_enough_volume(self) -> None:
        w = sm.warm_volume(leg_series(run_vols=(1150, 1150, 1150, 900, 1150)), 38)   # 平均 1100 < 1200
        self.assertEqual((w["w1"], w["w2"], w["w3"], w["warm"]), (False, True, True, False))

    def test_w2_spike(self) -> None:
        w = sm.warm_volume(leg_series(run_vols=(1500, 1500, 3500, 1000, 1500)), 38)  # 第 33 根 3500 ≥ 前一天 20 日均量 1050 × 3
        self.assertEqual((w["w1"], w["w2"], w["w3"], w["warm"]), (True, False, True, False))
        self.assertEqual(w["maxSpikeX"], round(3500 / 1050, 2))
        ok = sm.warm_volume(leg_series(run_vols=(1500, 1500, 3100, 1000, 1500)), 38)  # 3100 < 3150
        self.assertTrue(ok["w2"])

    def test_w3_down_days_heavier(self) -> None:
        w = sm.warm_volume(leg_series(run_vols=(1200, 1200, 1200, 2400, 1200)), 38)  # 下跌那天量最大
        self.assertEqual((w["w1"], w["w2"], w["w3"], w["warm"]), (True, True, False, False))

    def test_w3_no_down_days_and_no_up_days(self) -> None:
        w = sm.warm_volume(leg_series(run_closes=(98.0, 101.0, 104.0, 105.0, 107.0)), 38)
        self.assertTrue(w["w3"])                                    # 沒有下跌日：成立
        self.assertIsNone(w["downVol"])
        flat = leg_series(run_closes=(96.0,) * 5, run_highs=(98.0, 100.0, 102.0, 104.0, 108.0), run_lows=(95.5,) * 5)
        self.assertEqual(sm.runup_leg(flat, 38), (30, 35))
        self.assertFalse(sm.warm_volume(flat, 38)["w3"])             # 收盤都沒漲（沒有上漲日）：不成立

    def test_shrink_false(self) -> None:
        w = sm.warm_volume(leg_series(pull_vols=(1200, 1200, 1200)), 38)   # 拉回平均 1200 > 1400 × 0.7
        self.assertTrue(w["warm"])
        self.assertFalse(w["shrink"])
        edge = sm.warm_volume(leg_series(pull_vols=(970, 970, 970)), 38)   # 7 成（980）以內：算
        self.assertTrue(edge["shrink"])

    def test_not_enough_history(self) -> None:
        s = leg_series()
        s.v20[30] = None                                            # 起漲那天沒有 20 日均量
        self.assertFalse(sm.warm_volume(s, 38)["w1"])
        self.assertFalse(sm.warm_volume(s, 38)["shrink"])


# ------------------------------------------------------------------ 天量

def climax_series(n: int = 150, k: int = 140, spike: float = 5000.0, **over) -> sm.StockSeries:
    """緩漲（收盤每天 +0.05、每天收盤比開盤高、上影線很短），第 k 天爆量。"""
    closes = [100 + 0.05 * j for j in range(n)]
    opens = [c - 0.2 for c in closes]
    highs = [c + 0.3 for c in closes]
    lows = [o - 0.3 for o in opens]
    vols = [1000.0] * n
    vols[k] = spike
    for name, arr in (("opens", opens), ("highs", highs), ("lows", lows), ("closes", closes), ("vols", vols)):
        for j, v in over.get(name, {}).items():
            arr[j] = v
    return from_arrays(closes, opens=opens, highs=highs, lows=lows, vols=vols)


class ClimaxTests(unittest.TestCase):
    def test_climax_window(self) -> None:
        s = climax_series()
        self.assertEqual([sm.climax_flag(s, i) for i in range(138, 145)], [False, False, True, True, True, False, False])
        self.assertFalse(sm.climax_bad_flag(s, 140))                # 收盤比開盤高、上影線短
        self.assertFalse(sm.climax_flag(s, -1))
        self.assertFalse(sm.climax_flag(s, 150))

    def test_threshold_3x(self) -> None:
        self.assertTrue(sm.climax_flag(climax_series(spike=3000.0), 140))    # 剛好 3 倍：算
        self.assertFalse(sm.climax_flag(climax_series(spike=2999.0), 140))

    def test_must_be_120_bar_max(self) -> None:
        self.assertFalse(sm.climax_flag(climax_series(vols={30: 6000.0}), 140))   # 第 30 根在近 120 根（21～140）裡、量更大
        self.assertTrue(sm.climax_flag(climax_series(vols={20: 6000.0}), 140))    # 第 20 根已經在 120 根外面
        self.assertTrue(sm.climax_flag(climax_series(vols={30: 5000.0}), 140))    # 一樣大也算最大
        self.assertFalse(sm.climax_flag(climax_series(k=100), 100))               # 前面不到 120 根

    def test_must_be_high_zone(self) -> None:
        self.assertFalse(sm.climax_flag(climax_series(closes={120: 115.0}), 140))   # 近 60 根最高收 115，107 < 97%
        self.assertTrue(sm.climax_flag(climax_series(closes={60: 115.0}), 140))     # 第 60 根在 60 根（81～140）外面

    def test_climax_bad(self) -> None:
        black = climax_series(opens={140: 108.0}, highs={140: 108.3})       # 收盤 107 比開盤 108 低
        self.assertTrue(sm.climax_flag(black, 141))
        self.assertTrue(sm.climax_bad_flag(black, 141))
        shadow = climax_series(highs={140: 112.0})                          # 上影 5 ≥ 整根 5.5 的一半
        self.assertTrue(sm.climax_bad_flag(shadow, 140))
        short = climax_series(highs={140: 107.4})                           # 上影 0.4 < 整根 0.9 的一半
        self.assertFalse(sm.climax_bad_flag(short, 140))
        no_climax = climax_series(spike=2000.0, opens={140: 108.0}, highs={140: 108.3})
        self.assertFalse(sm.climax_bad_flag(no_climax, 140))                # 收低但不是天量


# ------------------------------------------------------------------ 頂背離

def div_series(n: int = 100, *, peak_close: float = 120.0, recent_close: float = 121.0, recent_vol: float = 1000.0,
               extra_close: dict[int, float] | None = None, extra_vol: dict[int, float] | None = None) -> sm.StockSeries:
    """收盤 100、量 1000；第 70 天收 peak_close、前 5 天量 5000（5 日均量 5000）；最後 3 天收 recent_close、最後 10 天量 recent_vol。"""
    closes = [100.0] * n
    vols = [1000.0] * n
    closes[70] = peak_close
    for k in range(66, 71):
        vols[k] = 5000.0
    for k in range(n - 10, n):
        vols[k] = recent_vol
    for k in range(n - 3, n):
        closes[k] = recent_close
    for k, v in (extra_close or {}).items():
        closes[k] = v
    for k, v in (extra_vol or {}).items():
        vols[k] = v
    return from_arrays(closes, vols=vols)


class DivergenceTests(unittest.TestCase):
    def test_price_high_volume_low(self) -> None:
        s = div_series()
        self.assertTrue(sm.divergence_flag(s, 99))
        self.assertFalse(sm.divergence_flag(s, 59))                 # 前面不到 60 根

    def test_volume_kept_up(self) -> None:
        self.assertFalse(sm.divergence_flag(div_series(recent_vol=4500.0), 99))   # 5 日均量 4500 ≥ 5000 × 0.8
        self.assertTrue(sm.divergence_flag(div_series(recent_vol=3900.0), 99))

    def test_no_new_high(self) -> None:
        self.assertFalse(sm.divergence_flag(div_series(recent_close=120.0), 99))  # 跟高點一樣：沒創新高
        self.assertFalse(sm.divergence_flag(div_series(recent_close=119.5), 99))

    def test_tie_uses_latest_peak(self) -> None:
        # 第 50 天也收 120、那時 5 日均量 5000；第 70 天收 120、5 日均量只有 1000：要跟後面那個（70）比
        s = div_series(recent_vol=2000.0, extra_close={50: 120.0}, extra_vol={46: 5000.0, 47: 5000.0, 48: 5000.0, 49: 5000.0, 50: 5000.0,
                                                                            66: 1000.0, 67: 1000.0, 68: 1000.0, 69: 1000.0, 70: 1000.0})
        self.assertFalse(sm.divergence_flag(s, 99))
        s2 = div_series(recent_vol=2000.0, extra_close={50: 120.0, 70: 119.0},
                        extra_vol={46: 5000.0, 47: 5000.0, 48: 5000.0, 49: 5000.0, 50: 5000.0})
        self.assertTrue(sm.divergence_flag(s2, 99))                 # 高點只有第 50 天那個

    def test_peak_window_bounds(self) -> None:
        s = div_series(extra_close={92: 130.0})                     # 第 92 天（i−7）不在 i−60～i−10 裡，不算高點
        self.assertTrue(sm.divergence_flag(s, 99))
        late = div_series(recent_close=125.0, extra_close={92: 130.0})
        self.assertEqual(sm.divergence_flag(late, 99), sm.divergence_flag(div_series(recent_close=125.0), 99))


# ------------------------------------------------------------------ 對照參考版、不偷看後面

class ReferenceAndLookaheadTests(unittest.TestCase):
    def test_matches_reference_on_random_series(self) -> None:
        totals = {"climax": 0, "climaxBad": 0, "divergence": 0, "warm": 0, "shrink": 0, "noWarm": 0}
        for seed in range(10):
            s = series_of(random_bars(seed))
            for i in range(-2, len(s.dates) + 2):
                inside = 0 <= i < len(s.dates)
                self.assertEqual(sm.climax_flag(s, i), inside and ref_climax(s, i), (seed, i))
                self.assertEqual(sm.climax_bad_flag(s, i), inside and ref_climax_bad(s, i), (seed, i))
                self.assertEqual(sm.divergence_flag(s, i), inside and ref_divergence(s, i), (seed, i))
                if not inside:
                    continue
                self.assertEqual(sm.runup_leg(s, i), ref_runup(s, i), (seed, i))
                got = sm.warm_volume(s, i)
                want = ref_warm(s, i)
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                totals["climax"] += ref_climax(s, i)
                totals["climaxBad"] += ref_climax_bad(s, i)
                totals["divergence"] += ref_divergence(s, i)
                totals["warm"] += want["warm"]
                totals["shrink"] += want["shrink"]
                totals["noWarm"] += sm.runup_leg(s, i) is not None and not want["warm"]
        for k, v in totals.items():
            self.assertGreater(v, 0, k)                             # 每一種成立、不成立都有測到

    def test_no_lookahead(self) -> None:
        for seed in (1, 2):
            bars = random_bars(seed, 260)
            full = series_of(bars)
            ff = sm.volume_risk_flags(full)
            for i in range(0, len(bars), 3):
                cut = series_of(bars[:i + 1])                       # 只有到第 i 天的資料
                cf = sm.volume_risk_flags(cut)
                for kind in ("climax", "climaxBad", "divergence"):
                    self.assertEqual(cf[kind][i], ff[kind][i], (seed, i, kind))
                self.assertEqual(sm.warm_volume(cut, i), sm.warm_volume(full, i), (seed, i))
                self.assertEqual(sm.runup_leg(cut, i), sm.runup_leg(full, i))

    def test_flags_computed_once_per_stock(self) -> None:
        s = series_of(random_bars(3))
        self.assertIs(sm.volume_risk_flags(s), sm.volume_risk_flags(s))


# ------------------------------------------------------------------ 強勢族群拉回：預設不變、vol_rule、pure

REVENUE = {**{f"2025-{m:02d}": (100, f"2025-{m + 1:02d}-10" if m < 12 else "2026-01-10") for m in range(1, 13)},
           "2026-01": (100, "2026-02-10"), "2026-02": (150, "2026-03-10")}   # 2 月年增 50%
ORIGINAL_KEYS = {"group", "yoy", "revMonth", "inst10", "instDays", "capital", "buyAbove", "stopAt", "setup"}


def pullback_series(run_vol: float = 3000.0, base_vol: float = 3000.0, n: int = 70) -> sm.StockSeries:
    """n 天一路漲（預設 70 天：50 → 84.5），第 n 天拉回 3 元、量縮（設定日）。run_vol＝上漲段（拉回前 20 天）的量，base_vol＝之前的量。"""
    closes = [50 + 0.5 * k for k in range(n)]
    closes.append(closes[-1] - 3)
    vols = [base_vol] * (n - 20) + [run_vol] * 20 + [base_vol / 2]
    s = from_arrays(closes, opens=[c * 0.995 for c in closes], highs=[c * 1.01 for c in closes], lows=[c * 0.99 for c in closes],
                    vols=vols, start=date(2026, 1, 5), revenue=dict(REVENUE),
                    inst={d: (100_000, 0) for d in weekdays(date(2026, 1, 5), len(closes))})
    s.shares = 100_000_000
    s.hot_group = {d: "記憶體" for d in s.dates}
    s.hot_rank = {d: 0 for d in s.dates}
    return s


class GroupPullbackOptionTests(unittest.TestCase):
    def test_default_unchanged(self) -> None:
        s = pullback_series()
        why = sm.group_pullback_signal(s, 70)
        self.assertEqual(set(why), ORIGINAL_KEYS)                   # 沒有多出 vol／pure
        self.assertEqual((why["group"], why["buyAbove"], why["stopAt"], why["yoy"]), ("記憶體", round(81.5 * 1.01, 2), round(81.5 * 0.99, 2), 50.0))
        self.assertEqual(sm.cond_group_pullback(s, 70), why)
        for i in range(len(s.dates)):
            self.assertEqual(sm.group_pullback_signal(s, i), sm.group_pullback_signal(s, i, vol_rule=None, pure=False))
        self.assertEqual(sm.pullback_base(s, 70), sm.pullback_base(s, 70, pure=False))
        with self.assertRaises(ValueError):
            sm.group_pullback_signal(s, 70, vol_rule="bogus")

    def test_vol_rules(self) -> None:
        flat = pullback_series()                                    # 上漲段量跟之前一樣（沒放量）
        self.assertEqual(sm.runup_leg(flat, 70), (49, 69))
        self.assertIsNone(sm.group_pullback_signal(flat, 70, vol_rule="warm"))
        self.assertIsNone(sm.group_pullback_signal(flat, 70, vol_rule="warmShrink"))
        no_spike = sm.group_pullback_signal(flat, 70, vol_rule="noSpike")
        self.assertIsNotNone(no_spike)
        self.assertTrue(no_spike["vol"]["w2"])
        self.assertFalse(no_spike["vol"]["w1"])
        warm = pullback_series(run_vol=4000.0)                      # 上漲段放量 1.33 倍、一路收漲、拉回量 1500
        for rule in ("warm", "warmShrink", "noSpike"):
            why = sm.group_pullback_signal(warm, 70, vol_rule=rule)
            self.assertIsNotNone(why, rule)
            self.assertTrue(why["vol"]["warm"])
            self.assertEqual({k: why[k] for k in ORIGINAL_KEYS}, sm.group_pullback_signal(warm, 70))

    def test_pure(self) -> None:
        s = pullback_series()
        s.hot_group, s.hot_rank, s.revenue, s.inst, s.shares = {}, {}, {}, {}, None   # 不在族群、沒營收、沒法人、沒股本
        self.assertIsNone(sm.group_pullback_signal(s, 70))
        self.assertIsNone(sm.group_pullback_signal(s, 70, need_group=False))
        why = sm.group_pullback_signal(s, 70, pure=True)
        self.assertEqual(why["pure"], 1)
        self.assertEqual(why["group"], "")
        self.assertEqual(why["buyAbove"], round(81.5 * 1.01, 2))
        self.assertIsNone(sm.group_pullback_signal(s, 69, pure=True))    # 還沒拉回
        s.market_up = {d: False for d in s.dates}
        self.assertIsNotNone(sm.group_pullback_signal(s, 70, pure=True))   # 跟正式版一樣不看大盤
        self.assertIsNone(sm.group_pullback_signal(s, 70, pure=True, market=True))
        s.market_up = None
        down = pullback_series()
        down.ma20[70] = down.ma5[70] + 1                                # 5 日線沒在 20 日線上
        self.assertIsNone(sm.group_pullback_signal(down, 70, pure=True))
        thin = pullback_series(run_vol=500.0, base_vol=500.0)       # 20 日均成交值約 4000 萬：過一般門檻（3000 萬）、沒過 5000 萬
        self.assertTrue(thin.basic_ok(70))
        self.assertLess(thin.value20[70], sm.PULLBACK_MIN_VALUE)
        self.assertIsNone(sm.group_pullback_signal(thin, 70, pure=True))

    def test_pure_from_bar_59(self) -> None:
        """影片版第 59 根就能算（60 日最高收盤用 close[0..59]、60 日線第 59 根就有），跟本機回測同一個定義；正式版照舊第 60 根起。"""
        s = pullback_series(n=59)
        s.hot_group, s.hot_rank, s.revenue, s.inst, s.shares = {}, {}, {}, {}, None
        self.assertTrue(sm.pullback_setup(s, 59))
        self.assertIsNotNone(s.ma60[59])
        self.assertEqual(sm.pullback_base(s, 59, pure=True), {"group": "", "pure": 1})
        self.assertEqual(sm.group_pullback_signal(s, 59, pure=True)["buyAbove"], round(76.0 * 1.01, 2))
        self.assertIsNone(sm.pullback_base(s, 58, pure=True))
        self.assertIsNone(sm.pullback_base(s, -1, pure=True))
        full = pullback_series(n=59)                                # 族群、營收、法人、股本都有
        self.assertIsNone(sm.pullback_base(full, 59))               # 正式版第 59 根還是不算
        self.assertIsNone(sm.group_pullback_signal(full, 59))
        self.assertIsNone(sm.group_pullback_signal(full, 59, need_group=False))


# ------------------------------------------------------------------ 回測比較：新的拉回比較、量價風險

ORIGINAL_PULLBACK = ["base", "wide", "groups8", "cap100", "market", "breakout", "hold3", "noGroup"]
NEW_PULLBACK = ["warm", "warmShrink", "noSpike", "pure", "pureWarm", "pureWarmShrink"]
RISK_KEYS = ["base", "noClimax", "noClimaxBad", "noDivergence", "noEither"]


TUNING_REVENUE = {f"{y}-{m:02d}": (int(100 * 1.5 ** (y - 2023)), f"{y + (m == 12)}-{m % 12 + 1:02d}-10")
                  for y in (2023, 2024, 2025) for m in range(1, 13)}   # 每個月年增 50%


def tuning_ctx() -> dict:
    series = {}
    for seed, code in ((11, "1111"), (12, "2222"), (13, "3333")):
        bars = random_bars(seed, 260)
        bars = [(d, o * 4, h * 4, lo * 4, c * 4, v * 30) for d, o, h, lo, c, v in bars]   # 拉高價格、量，成交值夠大
        days = [b[0] for b in bars]
        s = sm.StockSeries(code, bars, {d: (100_000, 0) for d in days}, set(days), [], dict(TUNING_REVENUE))
        s.shares = 100_000_000
        s.hot_group = {d: "測試" for d in days}
        s.hot_rank = {d: 0 for d in days}
        series[code] = s
    days = series["1111"].dates
    return {"status": "ok", "series": series, "bt_days": days[-150:], "tdcc": {}, "until": days[-1]}


class TuningTests(unittest.TestCase):
    def test_variant_lists(self) -> None:
        self.assertEqual([v["key"] for v in tuning.PULLBACK_VARIANTS], ORIGINAL_PULLBACK + NEW_PULLBACK)
        base = tuning.PULLBACK_VARIANTS[0]
        for v in tuning.PULLBACK_VARIANTS[len(ORIGINAL_PULLBACK):]:
            self.assertEqual((v["setup"], v["entry"], v["stop"], v["hold"], v.get("market", True)), ("pullback", base["entry"], base["stop"], base["hold"], True))
            self.assertTrue(v["label"] and v["desc"])
        self.assertEqual({v["key"]: v.get("vol") for v in tuning.PULLBACK_VARIANTS[len(ORIGINAL_PULLBACK):]},
                         {"warm": "warm", "warmShrink": "warmShrink", "noSpike": "noSpike", "pure": None, "pureWarm": "warm", "pureWarmShrink": "warmShrink"})
        self.assertEqual([v["key"] for v in tuning.PULLBACK_VARIANTS if v.get("pure")], ["pure", "pureWarm", "pureWarmShrink"])
        self.assertEqual([r["key"] for r in tuning.VOLUME_RISK_RULES], RISK_KEYS)
        self.assertEqual(tuning.volume_risk_keys(), ["bigInst", "kiloBull", "mainVsRetail", "whaleHot", "trustGrowth", "bigInstFire",
                                                     "instThenRetail", "instFirst", "revBoom", "multiCombo", "groupPullback"])

    def test_compute_tuning_new_sections(self) -> None:
        ctx = tuning_ctx()

        def fake(s, i):                                             # 隔天發一次訊號（剛成立那天才算，所以每兩天一個）
            return {"x": 1} if i % 2 == 0 else None

        with patch.dict(sm.CONDITIONS, {"instFirst": fake}):
            out = tuning.compute_tuning(ctx)
        self.assertEqual(out["status"], "ok")
        self.assertEqual([v["key"] for v in out["pullback"]["variants"]], ORIGINAL_PULLBACK + NEW_PULLBACK)
        self.assertEqual([r["key"] for r in out["pullbackRules"]], ORIGINAL_PULLBACK + NEW_PULLBACK)
        for v in out["pullback"]["variants"]:
            self.assertEqual(set(v), {"key", "label", "all", "a", "b"})
            self.assertEqual(v["a"]["trades"] + v["b"]["trades"], v["all"]["trades"])
        self.assertEqual(out["volumeRiskRules"], [{k: r[k] for k in ("key", "label", "desc")} for r in tuning.VOLUME_RISK_RULES])
        # 沒有集保：用到集保的五個不比
        self.assertEqual([m["key"] for m in out["volumeRisk"]], [k for k in tuning.volume_risk_keys() if k not in tuning.TDCC_KEYS])
        window = ctx["bt_days"]
        mid = window[len(window) // 2]
        for m in out["volumeRisk"]:
            self.assertEqual(m["window"]["from"], window[0])
            self.assertEqual([v["key"] for v in m["variants"]], RISK_KEYS)
            by = {v["key"]: v for v in m["variants"]}
            self.assertEqual(by["base"]["removed"], 0)
            for v in m["variants"]:
                self.assertEqual(set(v), {"key", "label", "removed", "removedHalves", "all", "a", "b"})
                self.assertEqual(v["removedHalves"]["a"] + v["removedHalves"]["b"], v["removed"])
                self.assertEqual(v["a"]["trades"] + v["b"]["trades"], v["all"]["trades"])
            self.assertLessEqual(by["noClimaxBad"]["removed"], by["noClimax"]["removed"])
            self.assertGreaterEqual(by["noEither"]["removed"], max(by["noClimax"]["removed"], by["noDivergence"]["removed"]))
            self.assertLessEqual(by["noEither"]["removed"], by["noClimax"]["removed"] + by["noDivergence"]["removed"])
        inst_first = next(m for m in out["volumeRisk"] if m["key"] == "instFirst")
        sig_days = [(s, i) for s in ctx["series"].values() for i in range(len(s.dates)) if s.dates[i] >= window[0] and i % 2 == 0]
        self.assertEqual(inst_first["signals"], len(sig_days))
        want = {"noClimax": sum(sm.climax_flag(s, i) for s, i in sig_days),
                "noClimaxBad": sum(sm.climax_bad_flag(s, i) for s, i in sig_days),
                "noDivergence": sum(sm.divergence_flag(s, i) for s, i in sig_days),
                "noEither": sum(sm.climax_flag(s, i) or sm.divergence_flag(s, i) for s, i in sig_days)}
        got = {v["key"]: v["removed"] for v in inst_first["variants"] if v["key"] != "base"}
        self.assertEqual(got, want)
        self.assertGreater(want["noClimax"], 0)
        self.assertGreater(want["noDivergence"], 0)
        self.assertEqual(inst_first["variants"][1]["removedHalves"]["a"],
                         sum(sm.climax_flag(s, i) for s, i in sig_days if s.dates[i] < mid))
        base_trades = inst_first["variants"][0]["all"]["trades"] + inst_first["variants"][0]["all"]["open"]
        self.assertGreater(base_trades, 0)
        self.assertTrue(any("2026-12-12" in n and "兩半" in n for n in out["notes"]))

    def test_compute_tuning_applies_options(self) -> None:
        """每個拉回比較的選項（含 vol／pure）真的傳進 group_pullback_signal；量價風險的「原規則」要跟拉回比較的正式版、
        出場比較的原規則一模一樣（強勢族群拉回用自己的出場 simulate_pullback，其他用 sm.simulate）。"""
        ctx = tuning_ctx()
        real = sm.group_pullback_signal
        seen = set()

        def spy(s, i, *, setup="pullback", need_group=True, market=False, group_top=sm.HOT_GROUP_TOP,
                max_shares=sm.SMALL_MID_MAX_SHARES, vol_rule=None, pure=False):
            seen.add((setup, need_group, market, group_top, max_shares, vol_rule, pure))
            return real(s, i, setup=setup, need_group=need_group, market=market, group_top=group_top, max_shares=max_shares,
                        vol_rule=vol_rule, pure=pure)

        def fake(s, i):
            return {"x": 1} if i % 2 == 0 else None

        with patch.object(sm, "group_pullback_signal", spy), patch.dict(sm.CONDITIONS, {"instFirst": fake}):
            out = tuning.compute_tuning(ctx)
        combos = [(v["setup"], v["group"], v.get("market", False), v.get("top", sm.HOT_GROUP_TOP), v.get("shares", sm.SMALL_MID_MAX_SHARES),
                   v.get("vol"), v.get("pure", False)) for v in tuning.PULLBACK_VARIANTS]
        for combo in combos[len(ORIGINAL_PULLBACK):]:
            self.assertEqual(combos.count(combo), 1, combo)              # 新的六種跟其他寫法的選股條件都不一樣（hold3 只差出場）
        self.assertEqual(seen, set(combos))                              # 每一種都真的跑到，沒有多的
        pb = {v["key"]: v for v in out["pullback"]["variants"]}
        self.assertGreater(pb["base"]["all"]["trades"], 0)
        self.assertNotEqual(pb["warm"]["all"], pb["base"]["all"])        # 這組資料溫和放量會擋掉訊號
        self.assertNotEqual(pb["noSpike"]["all"], pb["base"]["all"])
        parts = ("all", "a", "b")
        risk = {m["key"]: m for m in out["volumeRisk"]}
        gp_base = risk["groupPullback"]["variants"][0]
        self.assertGreater(gp_base["all"]["trades"], 0)
        self.assertEqual({p: gp_base[p] for p in parts}, {p: pb["base"][p] for p in parts})
        exits = {m["key"]: m for m in out["exits"]}
        self.assertGreater(risk["instFirst"]["variants"][0]["all"]["trades"], 0)
        for key, m in risk.items():
            if key != "groupPullback":
                self.assertEqual(tuning.EXIT_RULES[0]["key"], "base")
                self.assertEqual({p: m["variants"][0][p] for p in parts}, {p: exits[key]["variants"][0][p] for p in parts}, key)


if __name__ == "__main__":
    unittest.main()
