"""選股頁條件分頁的技術規則（pick_cond_rules.py）：每一條都用編造的 K 棒測多方、空方、剛好等於門檻、差一點點；
K 棒不夠＝None；天燈跟 lamp4.py 一樣；九尾狐、萬紫千紅、KD、MACD 跟網頁 JS 一樣（fixtures/pick_conds_js.json 是 JS 算好的答案）。"""
from __future__ import annotations

import json
import random
import unittest
from pathlib import Path

import lamp4
import pick_cond_rules as rules
from pick_cond_rules import NEED, RULES, Series

FN = {key: fn for key, _need, fn in RULES}
JS = json.loads((Path(__file__).parent / "fixtures" / "pick_conds_js.json").read_text(encoding="utf-8"))


def flat(n, c=100.0, v=1000):
    return [(c, c + 1, c - 1, c, v)] * n


def path(closes, v=1000):
    """只給收盤：開盤＝前一根收盤，最高、最低各多 0.5。"""
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        out.append((o, max(o, c) + 0.5, min(o, c) - 0.5, c, v))
    return out


def mirror(bars):
    """以 100 為中心上下翻過來：多方的例子變成空方的。"""
    return [(200 - o, 200 - lo, 200 - h, 200 - c, v) for o, h, lo, c, v in bars]


def series(bars):
    return Series(*zip(*bars))


def mark(key, bars):
    s = series(bars)
    return rules.evaluate(s, s.n - 1)[[k for k, _n, _f in RULES].index(key)]


def noise(seed, n):
    g, p, out = random.Random(seed), 100.0, []
    for _ in range(n):
        o = p * (1 + g.gauss(0, 0.006))
        c = o * (1 + g.gauss(0.0005 if seed % 2 else -0.0005, 0.02))
        out.append((round(o, 2), round(max(o, c) * (1 + abs(g.gauss(0, 0.006))), 2), round(min(o, c) * (1 - abs(g.gauss(0, 0.006))), 2), round(c, 2),
                    int(1000 * g.lognormvariate(0, 0.7))))
        p = c
    return out


SEEN: dict[str, set[int]] = {}


class Base(unittest.TestCase):
    def up(self, key, bars, *, flip=True):
        """多方成立；flip＝上下翻過來就是空方成立。"""
        self.assertEqual(mark(key, bars), 1, key)
        SEEN.setdefault(key, set()).add(1)
        if flip:
            self.down(key, mirror(bars))

    def down(self, key, bars):
        self.assertEqual(mark(key, bars), 2, key)
        SEEN.setdefault(key, set()).add(2)

    def both(self, key, bars):
        self.assertEqual(mark(key, bars), 3, key)
        SEEN.setdefault(key, set()).update((1, 2))

    def no(self, key, bars, *, flip=True):
        self.assertEqual(mark(key, bars), 0, key)
        SEEN.setdefault(key, set()).add(0)
        if flip:
            self.assertEqual(mark(key, mirror(bars)), 0, key)


class AverageTests(Base):
    def test_order(self):
        ramp = [100 + 0.1 * i for i in range(61)]
        self.up("ma_order", path(ramp))
        self.no("ma_order", path(ramp[:-1] + [ramp[-6]]))                  # 今天收盤＝5 天前的收盤：5 日線走平，不是「比昨天高」
        self.no("ma_order", path([100.0] * 61))                            # 四條一樣高
        self.up("ma_order3", path(ramp[:21]))
        self.no("ma_order3", path(ramp[:20] + [ramp[15]]))
        self.up("ma_order6", path([100 + 0.05 * i for i in range(240)]))
        self.no("ma_order6", path([100.0] * 240))

    def test_order_new(self):
        self.up("ma_order_new", path([100.0] * 61 + [105]))
        self.no("ma_order_new", path([100.0] * 60 + [105, 106]))           # 昨天就排好了

    def test_above_and_cross(self):
        for n in rules.MA_ALL:
            self.up(f"ma_on{n}", path([100.0] * (n - 1) + [101]))
            self.no(f"ma_on{n}", path([100.0] * n))                        # 剛好等於均線：兩邊都不算
            self.up(f"ma_up{n}", path([100.0] * n + [101]))                # 昨天等於均線也算「在下方」
            self.no(f"ma_up{n}", path([100.0] * (n - 1) + [101, 102]))     # 昨天就站上了
        self.up("ma_onall", path([100.0] * 239 + [101]))
        self.no("ma_onall", path([150.0] * 180 + [100.0] * 59 + [105]))    # 站上短的，年線還在上面

    def test_slope_and_turn(self):
        for n in (20, 60):
            self.up(f"ma_slope{n}", path([100.0] * n + [101]))
            self.no(f"ma_slope{n}", path([100.0] * (n + 1)))
            self.up(f"ma_turn{n}", path([100.0] * (n + 1) + [101]))        # 昨天走平、今天翻上
            self.up(f"ma_turn{n}", path([101.0] + [100.0] * n + [101]))    # 昨天往下、今天翻上
            self.no(f"ma_turn{n}", path([100.0] * n + [101, 102]))

    def test_golden_cross(self):
        for a, b in ((5, 10), (5, 20), (10, 20), (20, 60)):
            self.up(f"ma_x{a}_{b}", path([100.0] * b + [101]))             # 昨天兩條一樣高也算還沒穿
            self.no(f"ma_x{a}_{b}", path([100.0] * (b - 1) + [101, 102]))

    def test_tight(self):
        self.both("ma_tight", path([98.5] * 40 + [103.0] * 20))            # 60 日線 100、其他 103：剛好 3%
        self.no("ma_tight", path([98.4] * 40 + [103.0] * 20), flip=False)
        self.up("ma_tight_go", path([100.0] * 60 + [102]))                 # 剛好漲 2%
        self.no("ma_tight_go", path([100.0] * 60 + [101.9]))
        self.no("ma_tight_go", path([110.0] * 30 + [98.0] * 30 + [101]), flip=False)      # 昨天沒有糾結

    def test_pull_back_to_the_monthly_line(self):
        bars = flat(20)
        self.up("ma_back20", bars + [(101.5, 102.5, 100.1 * 1.01, 102, 1000)], flip=False)      # 月線 100.1，最低剛好 ×1.01
        self.down("ma_back20", bars + [(98.5, 99.9 * 0.99, 97.5, 98, 1000)])              # 月線 99.9，最高剛好 ×0.99
        self.no("ma_back20", bars + [(101.5, 102.5, 101.2, 102, 1000)])
        self.no("ma_back20", bars + [(100, 101, 99, 100, 1000)])                          # 收盤沒在月線上、月線走平

    def test_bias(self):
        self.up("bias20_10", path([100.0] * 19 + [104.5 / 0.945]), flip=False)            # 收盤剛好＝月線 ×1.1
        self.down("bias20_10", path([100.0] * 19 + [85.5 / 0.955]))
        self.no("bias20_10", path([100.0] * 19 + [104.5 / 0.945 - 0.01]), flip=False)
        self.no("bias20_10", path([100.0] * 19 + [85.5 / 0.955 + 0.01]), flip=False)
        self.both("bias20_5", path([100.0] * 19 + [99.75 / 0.9475]))
        self.both("bias20_5", path([100.0] * 19 + [90.25 / 0.9525]))
        self.no("bias20_5", path([100.0] * 19 + [99.75 / 0.9475 + 0.01]), flip=False)
        self.up("bias60_20", path([100.0] * 59 + [118 / 0.98]), flip=False)
        self.down("bias60_20", path([100.0] * 59 + [0.8 * 5900 / 60 / (1 - 0.8 / 60)]))
        self.no("bias60_20", path([100.0] * 59 + [118 / 0.98 - 0.01]), flip=False)


class CandleTests(Base):
    def test_long(self):
        self.up("k_long", flat(1) + [(100, 100 + 16 / 3, 100, 104, 1)])                   # 實體剛好 4%、收盤離最高剛好 25%
        self.no("k_long", flat(1) + [(100, 105.6, 100, 104, 1)])
        self.no("k_long", flat(1) + [(100, 104, 100, 103.9, 1)])

    def test_engulf(self):
        black = [(101, 102, 98, 99, 1)]
        self.up("k_engulf", flat(1) + black + [(99, 103, 98, 101.5, 1)])
        self.no("k_engulf", flat(1) + black + [(99, 103, 98, 101, 1)])                    # 實體一模一樣大，沒有包住
        self.no("k_engulf", flat(1) + black + [(99.2, 104, 98, 103, 1)])

    def test_gap(self):
        self.up("k_gap", flat(1) + [(102, 103, 101.1, 102, 1)])
        self.no("k_gap", flat(1) + [(102, 103, 101, 102, 1)])                             # 最低＝昨天最高：沒有缺口
        gap, stay = [(103, 104, 102, 103, 1)], [(103, 104, 102, 103, 1)] * 4
        self.up("k_gap_hold", flat(6) + gap + stay)                                       # 第 5 根前跳的，還沒補
        self.no("k_gap_hold", flat(6) + gap + stay + stay[:1])                            # 第 6 根前跳的
        self.no("k_gap_hold", flat(6) + gap + stay[:2] + [(103, 104, 101, 103, 1)])       # 最低剛好碰到缺口下緣＝補了

    def test_shadow(self):
        self.up("k_shadow", flat(1) + [(100, 102, 98, 101, 1)])                           # 下影＝實體 2 倍＝前收 2%，上影＝下影一半
        self.no("k_shadow", flat(1) + [(100, 102.1, 98, 101, 1)])
        self.no("k_shadow", flat(1) + [(100, 101, 98.1, 101, 1)])
        self.no("k_shadow", flat(1) + [(100, 100.5, 98.4, 100.5, 1)])                     # 有實體 3 倍長，但不到前收 2%

    def test_doji_and_inside(self):
        self.both("k_doji", flat(1) + [(100, 101, 99.5, 100.5, 1)])                       # 實體剛好 0.5%、全長剛好 1.5%
        self.no("k_doji", flat(1) + [(100, 101, 99.5, 100.6, 1)], flip=False)
        self.no("k_doji", flat(1) + [(100, 100.9, 99.5, 100.5, 1)], flip=False)
        self.both("k_inside", flat(1) + [(100, 100.9, 99.1, 100, 1)])
        self.no("k_inside", flat(1) + [(100, 101, 99.1, 100, 1)])                         # 最高一樣高，不算在裡面

    def test_three(self):
        a, b = (100, 102, 99, 101, 1), (101, 103, 100, 102, 1)
        self.up("k_three", [a, b, (102, 104, 101, 103, 1)])
        self.no("k_three", [a, b, (101, 104, 100, 102, 1)])                               # 收盤沒有比昨天高

    def test_star(self):
        long_black, star = (100, 100, 94.5, 95, 1), (94.5, 95.5, 94, 95, 1)
        self.up("k_star", flat(1) + [long_black, star, (95, 98, 94.8, 97.6, 1)])
        self.no("k_star", flat(1) + [long_black, star, (95, 98, 94.8, 97.5, 1)])          # 剛好在前天實體一半
        self.no("k_star", flat(1) + [long_black, (94, 96.5, 93.5, 96, 1), (95, 98, 94.8, 97.6, 1)])      # 昨天實體 2，超過前天的三分之一
        self.no("k_star", flat(1) + [long_black, (96, 97, 95.5, 96.5, 1), (95, 98, 94.8, 97.6, 1)])      # 昨天不在低檔

    def test_pierce(self):
        black = (100, 100.5, 96.5, 97, 1)
        self.up("k_pierce", flat(1) + [black, (96.5, 99, 96, 98.6, 1)])
        self.no("k_pierce", flat(1) + [black, (96.5, 99, 96, 98.5, 1)])                   # 剛好一半
        self.no("k_pierce", flat(1) + [black, (96.5, 101, 96, 100, 1)])                   # 收到昨天開盤：那是吞噬
        self.no("k_pierce", flat(1) + [(100, 100.5, 98, 98.1, 1), (98, 100, 97, 99.5, 1)])      # 昨天黑K 不到 2%

    def test_open_low_close_high(self):
        self.up("k_rev", flat(1) + [(99.5, 101, 99, 100.5, 1)])
        self.no("k_rev", flat(1) + [(99.5, 101, 99, 100, 1)])                             # 收平
        self.no("k_rev", flat(1) + [(100, 101, 99, 100.5, 1)])                            # 開平

    def test_new_highs(self):
        for n in (20, 60, 120, 240):
            closes = [100.0] * n
            self.up(f"hi{n}", path(closes[:-1] + [100.1]))
            self.no(f"hi{n}", path(closes))                                               # 平手不算
            self.up(f"hi{n}", path([105.0] + closes[:-1] + [101]))                        # 第 N+1 根前比較高，不影響
            self.no(f"hi{n}", path([105.0] + closes[2:] + [101]))

    def test_near_the_yearly_high(self):
        base = [(150, 151, 149, 150, 1)] * 238 + [(150, 200, 149, 150, 1)]
        self.up("near240", base + [(189, 191, 188, 190, 1)], flip=False)                  # 最高 200：190 剛好 5%
        self.no("near240", base + [(189, 190, 188, 189.9, 1)], flip=False)
        base = [(150, 151, 149, 150, 1)] * 238 + [(150, 151, 100, 150, 1)]
        self.down("near240", base + [(106, 107, 104, 105, 1)])
        self.no("near240", base + [(106, 107, 104, 105.1, 1)], flip=False)

    def test_up_days(self):
        for n in (3, 5):
            self.up(f"up{n}", path([100 + i for i in range(n + 1)]))
            self.no(f"up{n}", path([100, 100] + [100 + i for i in range(1, n)]))


class IndicatorTests(Base):
    def test_kd(self):
        high = (100, 101, 99, 101, 1)                                                     # 收在 9 天最高：RSV 100
        self.up("kd_x", flat(9) + [high])                                                 # 昨天 K＝D＝50
        self.no("kd_x", flat(9) + [high, high])
        self.no("kd_lowx", flat(9) + [high])                                              # 穿上來了，但 K 是 67
        self.up("kd_lowx", path([100 - i for i in range(20)] + [83.5]))
        self.assertLess(series(path([100 - i for i in range(20)] + [83.5])).kd()[0][-1], 30)
        self.up("kd_hot", flat(9) + [high] * 5)                                           # K：66.7、77.8、85.2、90.1、93.4
        self.no("kd_hot", flat(9) + [high] * 4)

    def test_rsi(self):
        zigzag = [100 + i % 2 for i in range(15)]                                         # 7 漲 7 跌：RSI14 剛好 50
        self.up("rsi_50", path(zigzag + [101]))
        self.no("rsi_50", path(zigzag[:14] + [101, 102, 103]))                            # 昨天已經在 50 上面
        self.up("rsi_x", path(zigzag + [104]))
        self.no("rsi_x", path(zigzag + [104, 105]))
        steps = [0] + [1] * 7 + [-1] * 3 + [0] * 4
        self.up("rsi_hot", path([100 + sum(steps[:i + 1]) for i in range(15)]))           # 漲 7 跌 3：剛好 70（翻過來剛好 30）
        steps = [0] + [1] * 7 + [-1] * 4 + [0] * 3
        self.no("rsi_hot", path([100 + sum(steps[:i + 1]) for i in range(15)]))
        self.no("rsi_hot", path([100.0] * 15))                                            # 都沒動：當 50，不是 100

    def test_macd(self):
        for key in ("macd_bar", "macd_x", "macd_zero"):
            self.up(key, path([100.0] * 34 + [101]))                                      # 昨天剛好是 0
            self.no(key, path([100.0] * 33 + [101, 103]))
            self.no(key, path([100.0] * 35))
        bars = path([140 - i for i in range(40)] + [101] * 10)                            # 跌完走平：柱先翻正，DIF 還在 0 下面
        turned = [n for n in range(36, 51) if mark("macd_bar", bars[:n]) == 1]
        self.assertEqual(len(turned), 1)
        self.no("macd_x", bars[:turned[0]])

    def test_dmi(self):
        up = [(100 + i, 101 + i, 99 + i, 100 + i, 1) for i in range(1, 6)]
        self.up("dmi_x", flat(15) + up[:1])
        self.no("dmi_x", flat(15) + up[:2])
        self.up("dmi_trend", flat(29) + up[:4])                                           # ADX 7.1、13.8、19.9、25.6
        self.no("dmi_trend", flat(29) + up[:3])
        self.no("dmi_trend", [(100 + i, 101 + i, 99 + i, 100 + i, 1) for i in range(40)])      # ADX 一直是 100，沒有比昨天高

    def test_bands(self):
        self.up("bb_out", path([100.0] * 19 + [101]))
        self.up("bb_out", path([100.0] * 16 + [105.0] * 4))                               # 剛好在上軌上
        self.no("bb_out", path([100.0] * 20))                                             # 上下軌黏在一起
        self.no("bb_out", path([98.0, 102.0] * 10 + [101]))
        self.up("bl_open", path([100.0] * 20 + [103]))
        self.no("bl_open", path([100.0 + i for i in range(21)]))                          # 上下軌一起往上，沒有張開
        self.no("bl_open", path([100.0] * 21))

    def test_squeeze(self):
        def width(smaller):
            s = series(path([100.0] * 139))
            for j in range(19, 139):
                s._memo[("sd", 20, j)] = 1.0 if j == 138 else 0.5 if j - 19 < smaller else 2.0
            return FN["bb_squeeze"](s, 138)
        self.assertEqual((width(23), width(24)), (3, 0))                                  # 120 根的 20%＝24 根：排第 24 窄還算，第 25 不算
        calm = [97.0, 103.0] * 60 + [99.9, 100.1] * 20
        self.both("bb_squeeze", path(calm))
        self.no("bb_squeeze", path([99.9, 100.1] * 60 + [97.0, 103.0] * 20), flip=False)
        self.up("bb_go", path(calm + [101]))
        self.no("bb_go", path(calm + [100.1]))                                            # 沒有收過上軌
        self.no("bb_go", path([99.9, 100.1] * 60 + [97.0, 103.0] * 20 + [115]))           # 昨天沒有收縮

    def test_three_bands(self):
        closes = [100.0] * 243 + [103, 107, 113, 122, 135]
        self.up("bl3_open", path(closes[:244]))
        self.up("bl3_new", path(closes[:244]))
        for n, new, new3 in ((244, 1, 1), (245, 0, 1), (246, 0, 1), (247, 0, 0)):         # 開花第 1、2、3、4 根
            self.assertEqual(mark("bl3_open", path(closes[:n])), 1, n)
            self.assertEqual((mark("bl3_new", path(closes[:n])), mark("bl3_new3", path(closes[:n]))), (new, new3), n)
        self.up("bl3_new3", path(closes[:246]))
        self.no("bl3_new3", path(closes[:247]))
        self.no("bl3_new", path(closes[:245]))
        self.no("bl3_open", path([100.0] * 244))

    def test_fox_family_follows_the_fox_marks(self):
        """fox 本身跟 JS 比（ParityTests）；另外三條是它跟布林張開組起來的。"""
        for case in JS["series"]:
            s = series(case["bars"])
            for i in range(103, s.n):
                fox, before, opened = (rules.side(x) for x in (s.fox(i), s.fox(i - 1), s.bands_open((20,), i)))
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(s, i)))
                self.assertEqual((got["fox"], got["fox_new"], got["fox_bl"], got["fox_or_bl"]),
                                 (fox, fox if fox != before else 0, fox & opened, fox | opened), i)
                for key in ("fox", "fox_new", "fox_bl", "fox_or_bl"):
                    SEEN.setdefault(key, set()).add(got[key])
        young = path([100.0] * 20 + [103])                                                # 不到 102 根沒有九尾狐：只看開花
        self.assertEqual((mark("fox", young), mark("fox_or_bl", young)), (None, 1))


class LampTests(Base):
    def test_same_as_lamp4(self):
        """跟 lamp4.summarize（/api/hub/lamp4 那份）每一根都一樣，三個交易日往回看也一樣。"""
        for seed in range(8):
            bars = noise(seed, 200)
            dicts = [{"ts": f"d{i}", "open": o, "high": h, "low": lo, "close": c, "volume": v} for i, (o, h, lo, c, v) in enumerate(bars)]
            s = Series.of(dicts)
            for i in range(58, 200):
                r = lamp4.summarize(dicts[:i + 1])
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(s, i)))
                want = {}
                for bit, sign in ((1, 1), (2, -1)):
                    four = r["n"] == 4 * sign
                    for key, ok in (("lamp4", four), ("lamp_first", four and r["prev"] != 4 * sign), ("lamp4_run", four and r["run"] >= 4),
                                    ("lamp4_dense", sum(x == 4 * sign for x in r["c5"]) >= 3), ("lamp_stair", all(x * sign > 0 for x in r["st"]))):
                        want[key] = want.get(key, 0) | (bit if ok else 0)
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                for k, x in want.items():
                    SEEN.setdefault(k, set()).add(x)

    def test_pressure_turns_into_support(self):
        fell = path([100.0] * 60 + [95])
        self.up("sup_turn", fell + [(96, 108, 95, 107, 1)])                               # 昨天四組都在空方，今天一次全部翻過來
        self.no("sup_turn", fell + [(96, 108, 95, 107, 1), (107, 111, 106, 110, 1)])      # 昨天就全在多方了
        self.no("sup_turn", fell + [(96, 101, 95, 100.5, 1)])                             # 剛好碰到前高：沒有站上


class PowerTests(Base):
    def test_columns(self):
        self.up("pw_on", path([100, 101]))
        self.no("pw_on", path([100, 100]))
        self.up("pw_turn", path([100, 99, 100]))
        self.no("pw_turn", path([99, 99, 100]))                                           # 昨天平盤，不是綠的
        self.up("pw_run3", path([100, 101, 102, 103]))
        self.no("pw_run3", path([100, 101, 101, 103]))

    def test_burst(self):
        def bars(times):
            closes = [100 + i % 2 for i in range(21)] + [101.0]
            out = path(closes)
            return [(o, h, lo, c, (times if i == 21 else 1) * 10 / abs(c / closes[i - 1] - 1) if i else 1) for i, (o, h, lo, c, _v) in enumerate(out)]
        self.up("pw_burst", bars(2.501), flip=False)
        self.no("pw_burst", bars(2.499), flip=False)
        self.down("pw_burst", path([100 + i % 2 for i in range(21)] + [95]))

    def test_rings(self):
        climb = path([100.0] * 36 + [100.5, 101, 101.5, 102, 104])
        self.up("pw_hi40", climb)
        self.no("pw_hi40", climb[:-1] + [(102, 102.5, 101.5, 102.4, 1000)])               # 最高跟前 40 根的最高一樣高
        self.no("pw_hi40", climb[:-1] + [(*climb[-1][:4], 799)])                          # 量不到前 5 根均量 0.8 倍
        self.up("pw_rsi24", path([100 + 0.5 * i for i in range(25)]))
        steps = [0] + [1] * 13 + [-1] * 7 + [0] * 4
        bars = path([100 + sum(steps[:i + 1]) for i in range(25)])
        self.up("pw_rsi24", bars, flip=False)                                             # 剛好 65
        self.no("pw_rsi24", mirror(bars), flip=False)                                     # 35：個股還不算過冷
        steps = [0] + [1] * 5 + [-1] * 19                                                 # 20.8
        self.down("pw_rsi24", path([100 + sum(steps[:i + 1]) for i in range(25)]))


class VolumeTests(Base):
    RED, BLACK = (100, 103, 99.5, 102, 2000), (100, 100.5, 97, 98, 2000)

    def test_boom(self):
        self.up("v_boom", flat(20) + [self.RED])                                          # 剛好 2 倍
        self.no("v_boom", flat(20) + [(*self.RED[:4], 1999)])
        self.no("v_boom", flat(20) + [(97, 100, 96, 99, 5000)])                           # 收紅但比昨天低
        self.up("v_boom2", flat(20) + [self.RED, (102, 105, 101, 104, 2100)])             # 第二天的均量要 1050
        self.no("v_boom2", flat(20) + [self.RED, (102, 105, 101, 104, 2099)])

    def test_flip(self):
        for apart, hit in ((60, 1), (61, 0)):
            bars = flat(20) + [self.BLACK] + flat(apart - 1) + [(100, 103, 99.5, 102, 3000)]
            self.assertEqual((mark("v_flip", bars), mark("v_flip", mirror(bars))), (hit, hit * 2), apart)
        self.up("v_flip", flat(20) + [self.BLACK, (98, 103, 97, 102, 3000)])
        self.no("v_flip", flat(20) + [self.RED] + flat(3) + [(100, 103, 99.5, 102, 3000)])      # 上一次爆量就是多方的

    def test_flip_and_again(self):
        turn = flat(21) + [self.BLACK, (98, 103, 97, 102, 3000)]
        again = turn + [(102, 106, 101, 105, 4000)]
        self.no("v_flip2", turn)                                                          # 只有一次
        self.up("v_flip2", again)
        self.up("v_flip2", again + flat(8))                                               # 翻過來那天算第 1 天，今天第 10 天
        self.no("v_flip2", again + flat(9))
        self.no("v_flip2", again + [(105, 105.5, 97, 98, 9000)])                          # 中間又一次空方爆量

    def test_above_average(self):
        for n in (5, 10, 20, 60):
            self.both(f"v_ma{n}", flat(n - 1) + [(100, 101, 99, 100, 1001)])
            self.no(f"v_ma{n}", flat(n), flip=False)


class ParityTests(unittest.TestCase):
    def test_same_as_the_web_page(self):
        sign = {".": 0, "+": 1, "-": -1}
        for case in JS["series"]:
            s = series(case["bars"])
            r24 = s.rsi(24)
            mine = {"fox": [s.fox(i) if i else 0 for i in range(s.n)], "sign": [(x > 0) - (x < 0) for x in s.power()],
                    "burst": [s.burst(i) if i >= 10 else 0 for i in range(s.n)], "ring": [s.ring(i) if i >= 40 else 0 for i in range(s.n)],
                    "top": [(1 if r24[i] >= 65 else -1 if r24[i] <= 25 else 0) if i >= 24 else 0 for i in range(s.n)]}
            for key, got in mine.items():
                self.assertEqual(got, [sign[x] for x in case[key]], key)
            for key, got in zip(("k", "d", "dif", "hist"), (*s.kd(), *s.macd())):
                for a, b in zip(got[-4:], case[key]):
                    self.assertAlmostEqual(a, b, places=6, msg=key)
        joined = {key: "".join(c[key] for c in JS["series"]) for key in ("fox", "sign", "burst", "ring", "top")}
        self.assertTrue(all("+" in x and "-" in x for x in joined.values()))              # 兩邊的例子都有


class NeedTests(unittest.TestCase):
    def test_too_few_bars_is_not_a_no(self):
        bars = noise(1, 260)
        for key, need, _fn in RULES:
            self.assertIsNone(mark(key, bars[:need - 1]) if need > 1 else None, key)
            self.assertIsNotNone(mark(key, bars[:need]), key)

    def test_every_key_was_seen_on_both_sides(self):
        """上面每一條都要有多方、空方、都不成立的例子（跑整個檔案才查）。"""
        if len(SEEN) < len(RULES) * 0.9:
            self.skipTest("只跑了一部分")
        for key in NEED:
            seen = SEEN.get(key, set())
            self.assertTrue(any(x & 1 for x in seen) and any(x & 2 for x in seen) and 0 in seen, (key, seen))


if __name__ == "__main__":
    unittest.main()
