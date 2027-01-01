"""選股頁條件分頁的技術規則（pick_cond_rules.py）：每一條都用編造的 K 棒測多方、空方、剛好等於門檻、差一點點；
K 棒不夠＝None；天燈跟 lamp4.py 一樣；九尾狐、大龍門、萬紫千紅、KD、MACD 跟網頁 JS 一樣（fixtures/pick_conds_js.json 是 JS 算好的答案）；
黃布林那一組、大龍門、一目、四項另外用最直接的寫法（by_hand）每一根重算一次來對。"""
from __future__ import annotations

import gc
import json
import math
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
        for n in (2, 3, 4, 5):
            self.up(f"up{n}", path([100 + i for i in range(n + 1)]))
            self.no(f"up{n}", path([100, 100] + [100 + i for i in range(1, n)]))


class CandleTabTests(Base):
    """K線分頁「傳統K線」「平均K線」「我們加的」那三排。"""

    def test_big_day(self):
        self.up("k_big5", flat(1) + [(100, 106, 100, 105, 1)])                            # 剛好 5%
        self.no("k_big5", flat(1) + [(100, 106, 100, 104.9, 1)])
        self.no("k_big5", flat(1) + [(107, 108, 105, 106, 1)])                            # 漲了 6% 但開高走低
        self.up("k_big5", flat(1) + [(110, 110, 110, 110, 1)])                            # 一開盤就鎖住：開收一樣也算
        self.no("k_long", flat(1) + [(102, 105, 101.9, 105, 1)])                          # 跟「長紅」是兩套：這根實體只有 3%
        self.up("k_big5", flat(1) + [(102, 105, 101.9, 105, 1)])

    def test_close_at_the_top(self):
        self.up("k_top", flat(1) + [(100, 103, 99, 103, 1)])
        self.no("k_top", flat(1) + [(100, 103.1, 99, 103, 1)])
        self.up("k_top", flat(1) + [(110, 110, 110, 110, 1)])                             # 鎖漲停：只算收最高，不會同時算收最低
        self.no("k_top", flat(1) + [(100, 100, 100, 100, 1)])

    def test_red_eats_black(self):
        before, black = path([100.0] * 4), (102, 103, 98, 99, 1)
        self.up("k_eat", before + [black, (100, 103, 99, 102, 1)])                        # 收盤剛好＝昨天開盤
        self.no("k_eat", before + [black, (99, 103, 98, 101.9, 1)])                       # 沒有吃回昨天的開盤
        self.no("k_eat", before + [(101, 102, 99.4, 99.5, 1), (99, 103, 98, 101.3, 1)])   # 只漲 1.8%
        self.no("k_eat", before + [(99, 102, 98, 101, 1), (99, 104, 98, 103.5, 1)])       # 昨天不是黑K
        busy = [(100, 111, 99, 110, 1), (110, 111, 99, 100, 1)] * 2                       # 前 4 根實體都是 10
        self.no("k_eat", busy + [(101, 102, 98, 99, 1), (99, 104, 98, 103, 1)], flip=False)      # 昨天的實體 2，不到平均 8.4 的一半
        self.up("k_eat", busy + [(105, 106, 99, 100, 1), (100, 107, 99, 106, 1)], flip=False)

    def test_two_reds_after_a_black(self):
        black, red = (101, 102, 98, 99, 1), (99, 101, 98.5, 100, 1)
        self.up("k_eat2", flat(1) + [black, red, (100, 102, 99, 101, 1)])
        self.no("k_eat2", flat(1) + [black, red, (99.5, 102, 99, 100, 1)])                # 收盤跟昨天一樣
        self.no("k_eat2", flat(2) + [red, (100, 102, 99, 101, 1)])                        # 前天開收一樣，不是黑K
        self.no("k_eat2", flat(1) + [black, red, red, (100, 102, 99, 101, 1)])            # 第三根了

    def test_three_of_a_colour(self):
        a, b = (100, 102, 99, 101, 1), (99, 102, 98, 100.5, 1)
        self.up("k_run3", flat(1) + [a, b, (100, 102, 99, 100.6, 1)])                     # 中間那根收得比前一根低也算（「紅三兵」就不算）
        self.no("k_three", flat(1) + [a, b, (100, 102, 99, 100.6, 1)])
        self.no("k_run3", flat(1) + [a, b, (100, 102, 99, 100.5, 1)])                     # 今天沒有收得比昨天高
        self.up("k_run3", flat(1) + [a, (102, 102, 102, 102, 1), (102, 104, 101, 103, 1)], flip=False)      # 開收一樣但比昨天高＝紅K
        self.no("k_run3", flat(1) + [(200 - o, 200 - x, 200 - h, 200 - c, v) for o, h, x, c, v in (a, (102, 102, 102, 102, 1), (102, 104, 101, 103, 1))], flip=False)

    def test_gap_three_days_later(self):
        gap, stay = [(103, 104, 101.1, 103, 1)], [(103, 104, 102, 103, 1)] * 3
        self.up("k_gap3", flat(2) + gap + stay)
        self.no("k_gap3", flat(2) + gap + stay[:2])                                       # 才兩天
        self.no("k_gap3", flat(2) + gap + stay[:2] + [(103, 104, 101, 103, 1)])           # 最低剛好碰到缺口下緣
        self.no("k_gap3", flat(2) + gap + stay * 2)                                       # 已經過了

    def test_under_the_low_and_back(self):
        self.up("k_trap", flat(20) + [(99.5, 101, 98, 100, 1)])
        self.no("k_trap", flat(20) + [(99.5, 101, 99, 100, 1)])                           # 最低一樣低，沒有跌破
        self.no("k_trap", flat(20) + [(98.5, 100, 98, 99, 1)])                            # 收盤剛好在前低，沒有站上
        self.no("k_trap", flat(20) + [(100, 101, 98, 99.5, 1)])                           # 收回來了但是黑K
        broke = [(98.5, 99, 97, 98, 1)]
        self.up("k_spring", flat(25) + broke + [(98, 100, 97, 99.1, 1)])
        self.up("k_spring", flat(25) + broke * 5 + [(98, 100, 97, 99.1, 1)])
        self.no("k_spring", flat(25) + broke * 6 + [(98, 100, 97, 99.1, 1)])              # 跌破超過 5 根
        self.no("k_spring", flat(25) + broke + [(98, 100, 97, 99, 1)])
        self.no("k_spring", flat(25) + broke + [(98, 100, 97, 99.5, 1), (99, 101, 98, 100, 1)])      # 昨天就站回來了

    def test_wrap_two(self):
        two = [(100, 102, 98, 101, 1), (101, 102, 98, 99, 1)]
        self.up("k_wrap2", two + [(99, 103, 98, 101, 1)])
        self.no("k_wrap2", two + [(99.1, 103, 98, 101, 1)])
        self.no("k_wrap2", two + [(99, 103, 98, 100.9, 1)])

    def test_shadow_on_the_monthly_line(self):
        self.up("k_tail20", flat(19) + [(101, 102, 98, 102, 1)])
        self.no("k_tail20", flat(19) + [(101, 104, 98, 102, 1)])                          # 上影太長
        self.no("k_tail20", flat(19) + [(105, 106, 102.5, 106, 1)])                       # 離月線太遠

    def test_dry_doji(self):
        self.up("k_doji_dry", flat(19) + [(100.2, 101, 99.4, 100.3, 700)])                # 量剛好 7 成
        self.no("k_doji_dry", flat(19) + [(100.2, 101, 99.4, 100.3, 701)])
        self.no("k_doji_dry", flat(19) + [(100, 101, 99, 101, 700)])                      # 不是十字

    def test_after_a_big_day(self):
        big = [(100, 110, 100, 110, 1)]
        self.up("k_big5_hold", flat(1) + big + [(108, 109, 105, 106, 1)])                 # 最低剛好在一半
        self.no("k_big5_hold", flat(1) + big + [(108, 109, 104.9, 106, 1)])
        self.no("k_big5_hold", flat(1) + [(100, 105, 100, 104, 1), (104, 105, 103, 104, 1)])
        self.up("k_big5_hi20", flat(19) + [(100, 106, 100, 105, 1)])
        self.no("k_big5_hi20", [(105, 106, 104, 105, 1)] + flat(18) + [(100, 106, 100, 105, 1)])      # 前面收過一樣高的

    def test_average_bars_by_hand(self):
        """平均K線那一排：另外照定義從頭算一次，每一根都要一樣。"""
        def bars(rows):
            out, po, pc = [], None, None
            for o, h, lo, c, _v in rows:
                close = (o + h + lo + c) / 4
                start = (o + c) / 2 if po is None else (po + pc) / 2
                out.append((start, max(h, start, close), min(lo, start, close), close))
                po, pc = start, close
            return out
        sign = lambda x: (x > 0) - (x < 0)  # noqa: E731
        for seed in range(4):
            rows = noise(seed, 200)
            t, hand = series(rows), bars(rows)
            tone = [sign(c - o) for o, _h, _l, c in hand]
            for i in range(60, 200):
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(t, i)))
                run = next(k for k in range(1, 300) if tone[i - k] != tone[i])
                turned = run == 1
                before = next(k for k in range(1, 300) if tone[i - 1 - k] != tone[i - 1]) if turned else 0
                name = {1: 1, -1: 2}[tone[i]]
                body = [abs(c - o) for o, _h, _l, c in hand[i - 4:i + 1]]
                waves = [max(rows[j][1], rows[j - 1][3]) - min(rows[j][2], rows[j - 1][3]) for j in range(i - 19, i + 1)]
                pivot = body[-1] * 7.5 <= sum(body) or (hand[i][1] - hand[i][2]) * 20 <= sum(waves) * 0.55      # 實體 ≤ 平均的 2/3，或整根 ≤ 近 20 根平均波動的 0.55 倍
                (o1, _h1, _l1, c1, _v1), (o, _h0, _l0, c, _v0) = rows[i - 1:i + 1]
                wrap = tone[i] == sign(c - o) == sign(c1 - o1) and (o - o1) * tone[i] <= 0 <= (c - c1) * tone[i]
                three = run >= 3 and sign(hand[i][3] - hand[i - 1][3]) == tone[i]
                month = sum(r[3] for r in rows[i - 19:i + 1]) / 20
                want = {"k_ha_on": name, "k_ha_turn": name * turned, "k_ha_run3": name * three, "k_ha_pivot": name * pivot,
                        "k_ha_ma20": name * (turned and sign(rows[i][3] - month) == tone[i]), "k_ha_stair": name * turned & rules.side(t.stair(i)),
                        "k_ha_eat2": name * (turned and wrap)}
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                for k in want:
                    SEEN.setdefault(k, set()).add(got[k])
                closes = [sign(rows[j][3] - rows[j - 1][3]) for j in range(1, i + 1)][::-1]
                climb = closes[0] * next((k for k, x in enumerate(closes) if x != closes[0]), len(closes)) if closes[0] else 0
                self.assertEqual(rules.runs(t, i), [tone[i] * run, before, climb], (seed, i))
        self.assertEqual(rules.runs(series(flat(5)), 4), [0, 0, 0])                       # 開收一樣：不紅不綠

    def test_tower_examples(self):
        """寶塔線：跟前 20 根收盤比，剛好一樣高不翻；翻色那天不算走平。"""
        base = [101.0] + [100.0] * 20                                                     # 一開始就跌破＝綠的
        self.up("tw_turn", path(base + [101]))
        self.assertIsNone(mark("tw_on", path(base)))                                      # 不夠 22 根不算
        self.no("tw_turn", path([101.0] + [100.0, 98.0] * 10 + [100.0]))                   # 只碰到一樣高
        self.up("tw_on", path(base + [101, 100.5]))                                       # 拉回沒破低，照舊紅
        self.up("tw_eat2", path(base + [101, 102]))
        self.no("tw_eat2", path(base + [101, 100.5]))
        self.up("tw_run3", path(base + [101, 102, 103]))
        self.no("tw_run3", path(base + [101, 102, 101.5]))
        self.up("tw_low", path(base + [103, 102, 104]))                                   # 昨天跌、今天漲：低點一樣
        self.up("tw_top", path(base + [103, 104, 102]))                                   # 昨天漲、今天跌：高點一樣
        self.no("tw_low", path(base + [100.0, 103]))                                             # 低點一樣，可是今天才翻紅
        self.up("k3_on", path(base + [103]))
        self.up("k3_run", path(base + [103, 105]))
        self.no("k3_run", path(base + [100.0, 103]))

    def test_tower_and_three_kinds_by_hand(self):
        """寶塔線、三種K線：換一種寫法（往回找最近一次突破）從頭算，每一根都要一樣。"""
        sign = lambda x: (x > 0) - (x < 0)  # noqa: E731
        for seed in range(6):
            rows = noise(seed, 260)
            t = series(rows)
            C = [r[3] for r in rows]

            def last_break(k, n, highs, lows):
                for j in range(k, 0, -1):
                    a = max(0, j - n)
                    if j < n and highs is not C:
                        break
                    if C[j] > max(highs[a:j]):
                        return 1
                    if C[j] < min(lows[a:j]):
                        return -1
                return 0 if highs is not C else sign(C[0] - rows[0][0]) or 1

            tops, bottoms = [r[1] for r in rows], [r[2] for r in rows]
            red = [last_break(k, 20, C, C) for k in range(len(rows))]
            three = [red[k] if red[k] == t.tone(k) == sign(C[k] - rows[k][0]) else 0 for k in range(len(rows))]
            name = {1: 1, -1: 2, 0: 0}
            for i in range(60, 260):
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(t, i)))
                run = next((k for k in range(1, i + 1) if red[i - k] != red[i]), i + 1)
                go = name[sign(C[i] - C[i - 1])]
                low, low1, top, top1 = min(C[i - 1:i + 1]), min(C[i - 2:i]), max(C[i - 1:i + 1]), max(C[i - 2:i])
                sides = [last_break(i, w, tops, bottoms) for w in (13, 21, 34, 55)]
                before = [last_break(i - 1, w, tops, bottoms) for w in (13, 21, 34, 55)]
                lit = sum((C[i] > max(tops[i - w:i])) - (C[i] < min(bottoms[i - w:i])) for w in (13, 21, 34, 55))
                lean = sides[0] if sides[0] and sides.count(sides[0]) > 1 and -sides[0] in sides and lit * sides[0] >= 0 \
                    and not any(a == -sides[0] and a != b and b for a, b in zip(sides, before)) else 0
                want = {"tw_on": name[red[i]], "tw_turn": name[red[i]] * (run == 1), "tw_high": go, "tw_eat2": name[red[i]] & go if run == 2 else 0,
                        "tw_run3": name[red[i]] & go if run >= 3 else 0,
                        "tw_low": 0 if run < 2 else 1 if red[i] > 0 and low == low1 else 2 if red[i] < 0 and top == top1 else 0,
                        "tw_top": 0 if run < 2 else 1 if red[i] > 0 and top == top1 else 2 if red[i] < 0 and low == low1 else 0,
                        "k3_on": name[three[i]], "k3_run": name[three[i]] * (three[i] == three[i - 1]),
                        "k3_lean": name[lean] * (lean == three[i]), "k3_against": name[lean] * (lean == -three[i])}
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                for k in want:
                    SEEN.setdefault(k, set()).add(got[k])

    def test_dual_rise_and_single_stairs_against_slow_version(self):
        """雙助漲、壓力轉支撐、5 財神、走平＋三種K線：換一種寫法從頭算，每一根都要一樣。"""
        name = {1: 1, -1: 2, 0: 0}
        for seed in (3, 11, 29, 47, 58):
            rng, rows, p = random.Random(seed), [], 100.0
            for k in range(260):
                o = p
                p = max(5.0, p * (1 + rng.gauss(0.002 if k // 40 % 2 else -0.002, 0.02)))
                rows.append((o, max(o, p) * (1 + rng.random() * 0.01), min(o, p) * (1 - rng.random() * 0.01), p, 1000))
            t, C = series(rows), [r[3] for r in rows]

            def gap(n: int) -> list:
                e, out = C[0], []
                for k, c in enumerate(C):
                    e = c * 2 / (n + 1) + e * (1 - 2 / (n + 1)) if k else c
                    out.append(e - sum(C[k - n + 1:k + 1]) / n if k >= n - 1 else None)
                return out

            def step(k: int, w: int) -> int:
                for j in range(k, w - 1, -1):
                    if C[j] > max(r[1] for r in rows[j - w:j]):
                        return 1
                    if C[j] < min(r[2] for r in rows[j - w:j]):
                        return -1
                return 0

            gaps, lens = [gap(20), gap(50)], (13, 21, 34, 55)
            st = [[step(k, w) for w in lens] for k in range(len(C))]
            five = [step(k, 5) for k in range(len(C))]

            def dual(k: int) -> int:
                for s in (1, -1):
                    if all((g[k] - g[k - 1]) * s > 0 for g in gaps) and st[k][0] == s and s in st[k][1:]:
                        return s
                return 0

            def far(k: int) -> int:
                s = dual(k)
                return s if s and all(g[k] * s > 0 for g in gaps) else 0

            for i in range(70, 260):
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(t, i)))
                d, touch = name[dual(i)], got["cloud2_touch"]
                lit = any(C[i] > max(r[1] for r in rows[i - w:i]) or C[i] < min(r[2] for r in rows[i - w:i]) for w in lens)
                turned = [five[k] != five[k - 1] for k in range(i, i - 5, -1)]
                short = next((s for s in (1, -1) if (gaps[0][i] - gaps[0][i - 1]) * s > 0 and st[i][0] == s and s in st[i][1:]), 0)      # 只看 20 根那一條
                want = {"dual20": name[short], "dual_on": d, "dual_new": d * (dual(i) != dual(i - 1)), "dual_pos": name[far(i)], "dual_pos_new": name[far(i)] * (far(i) != far(i - 1)),
                        "sup_turn": name[st[i][1]] * (st[i][1] != st[i - 1][1]), "cloud2_dual": touch & d, "cloud2_or_dual": touch | d,
                        "k3_flat": got["k3_on"] & got["lamp_stair"] if not lit else 0}
                want.update({f"god5_{n}": name[five[i]] * any(turned[:n]) for n in (1, 2, 3, 5)})
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                for k in want:
                    SEEN.setdefault(k, set()).add(got[k])

    def test_average_bars_first_two_reds(self):
        self.no("k_ha_on", flat(5))                                                       # 開收一樣：不紅不綠
        down = path([110, 108, 106, 104, 102, 100])
        self.up("k_ha_eat2", down + [(100, 101, 99.5, 100.5, 1), (100, 110, 99.5, 109.5, 1)])        # 昨天小紅K（平均K 還是綠的），今天一根大紅K 整個包住、平均K 翻紅；開盤剛好一樣也算包住
        self.no("k_ha_eat2", down + [(100, 101, 99.5, 100.5, 1), (100.1, 110, 99.5, 109.5, 1)])      # 開盤比昨天高：沒有包住
        self.no("k_ha_eat2", down + [(101, 101.5, 99.5, 100.5, 1), (100, 110, 99.5, 109.5, 1)])      # 昨天是黑K：那是紅吃黑，不是紅吃紅
        self.no("k_ha_eat2", down + [(100, 101, 99.5, 100.5, 1), (100, 110, 99.5, 109.5, 1), (109, 116, 108, 115, 1)])      # 翻紅的下一天就不算了

    def test_pivot_needs_a_small_bar(self):
        """變盤：實體縮到近 5 根平均的三分之二以下，或整根波動很小；一直同樣大小的不算。"""
        up = path([100 + 2 * i for i in range(30)])
        self.no("k_ha_pivot", up)
        wide = [(100, 106, 94, 100.2, 1)] * 25                                            # 每天上下 12 塊、平均K 的實體幾乎是 0
        self.up("k_ha_pivot", wide + [(100.5, 101.5, 100.1, 101.3, 1)])                   # 實體比前幾天大，但整根只有平常的一成多
        self.no("k_ha_pivot", wide + [(100.5, 108, 100.1, 101.3, 1)])                     # 一樣的實體，整根有平常的六成多
        self.up("k_ha_pivot", up + [(158, 163, 150, 153, 1)])                             # 整根很長，但是平均K 的實體縮得很小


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

    def test_fox(self):
        """每一根亮不亮跟 JS 比（ParityTests）；這裡是最小的例子。"""
        jump = (100, 102, 99.5, 101.5, 1)
        self.up("fox", flat(101) + [jump])                                                # 三組 +DI 都在 −DI 上面，ADX 從 0 往上
        self.no("fox", flat(102))
        self.no("fox", [(100 + i, 101 + i, 99 + i, 100 + i, 1) for i in range(110)])      # ADX 一直是 100，沒有比前一根高
        self.up("fox_new", flat(102) + [jump])
        self.no("fox_new", flat(102) + [jump, (101, 104, 100.5, 103, 1)])

    def test_fox_with_the_yellow_band(self):
        """九尾狐＋黃布林、九尾狐或黃布林。"""
        self.up("fox_bl", path([100.0] * 101 + [103]))
        self.no("fox_bl", path([130.0] + [100.0] * 101))                                  # 都沒有
        self.up("fox_or_bl", path([100.0] * 101 + [103]))
        self.no("fox_or_bl", path([100.0] * 102))
        young = path([100.0] * 50 + [103])                                                # 不到 102 根沒有九尾狐：只看黃布林
        self.assertEqual((mark("fox", young), mark("fox_bl", young)), (None, None))
        self.up("fox_or_bl", young)
        only = {"fox": 0, "yellow": 0}
        for seed in range(4, 8):
            s = series(noise(seed, 200))
            for i in range(102, s.n):
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(s, i)))
                self.assertEqual((got["fox_new"], got["fox_bl"], got["fox_or_bl"]),
                                 (got["fox"] if got["fox"] != rules.side(s.fox(i - 1)) else 0, got["fox"] & got["yb_on"], got["fox"] | got["yb_on"]), i)
                only["fox"] += bool(got["fox"] and not got["yb_on"])
                only["yellow"] += bool(got["yb_on"] and not got["fox"])
        self.assertTrue(all(only.values()), only)                                         # 只有一邊成立的都有

    def test_fox_reads_the_whole_history(self):
        """日線的天燈那些只看最近 365 根，九尾狐的 ADX 還是從更前面開始累加：短的那段答案跟整段一樣。"""
        differ = 0
        for seed in range(6):
            full = series(noise(seed, 420))
            short = full.tail(150)
            self.assertEqual((short.n, short.C, full.tail(500)), (150, full.C[-150:], full))
            for i in range(102, 150):
                self.assertEqual(short.fox(i), full.fox(i + 270))
            alone = Series(short.O, short.H, short.L, short.C, short.V)
            differ += sum(alone.fox(i) != full.fox(i + 270) for i in range(102, 150))
        self.assertGreater(differ, 0)                                                     # 只拿短的那段自己算，真的會不一樣


    def test_a_finished_stock_is_freed_right_away(self):
        """一檔算完就放掉，不用等 GC：全市場九千多段全靠 GC 收，會多佔記憶體，GC 也會一直跑、擋到別的請求。"""
        def alive():
            return sum(isinstance(x, Series) for x in gc.get_objects())
        gc.collect()
        before = alive()
        gc.disable()
        try:
            full = series(noise(1, 420))
            for t in (full, full.tail(365)):
                rules.evaluate(t, t.n - 1)
                rules.quad(t, t.n - 1)
                rules.ma_row(t, t.n - 1)
            del full, t
            self.assertEqual(alive(), before)
        finally:
            gc.enable()


class BandTests(Base):
    """黃布林、三布林、黃妖、魚魚。"""
    def test_yellow(self):
        self.up("yb_on", path([100.0] * 50 + [103]))
        self.no("yb_on", path([100.0] * 51))                                              # 上下軌黏在一起：碰到也不算
        self.no("yb_on", path([130.0] + [100.0] * 49 + [103]))                            # 在外面，但通道變窄（前面那根大的剛離開）
        self.no("yb_on", path([90.0, 110.0] * 25 + [112]))                                # 通道張開，但還在 2 倍裡面
        self.up("yb_new", path([100.0] * 51 + [103]))
        self.no("yb_new", path([100.0] * 51 + [103, 107]))                                # 昨天就有了

    def test_three_needs_the_long_channels_too(self):
        short_only = path([100.0] * 120 + [130.0] + [100.0] * 119 + [103])                # 120 根的通道變窄
        self.up("yb_on", short_only)
        self.no("bl3_open", short_only)
        self.no("bl3_new", short_only[:1] + short_only)
        self.no("bl3_new3", short_only[:1] * 3 + short_only)

    def test_beyond_three_sigma(self):
        self.up("yy_on", path([100.0] * 49 + [103]))
        self.no("yy_on", path([100.0] * 50))
        inside = path([99.0, 101.0] * 25 + [102.5, 104])
        self.up("yb_on", inside)
        self.no("yy_on", inside)                                                          # 2 倍的外面、3 倍的裡面
        self.up("fish_on", path([100.0] * 119 + [103]))
        self.no("fish_on", path([100.0] * 120))
        old = [90.0, 110.0] * 35 + [100.0] * 50
        self.no("fish_on", path(old + [103]))                                             # 50 根的外面、120 根的裡面
        self.up("fish_on", path(old + [130]))


class GateTests(Base):
    """大龍門。"""
    FLAT, UP = [100.0] * 240, [103, 104, 105, 106]

    def test_on(self):
        self.up("gate_on", path([100.0] * 239 + [103]))
        self.no("gate_on", path(self.FLAT))                                               # 上下軌黏在一起
        self.no("gate_on", path([90.0, 110.0] * 95 + [100.0] * 56 + [103]))               # 50 根的外面、240 根的裡面

    def test_just_started(self):
        self.up("gate_new", path(self.FLAT + [103]))
        self.no("gate_new", path(self.FLAT + [103, 104]))
        self.up("gate_new3", path(self.FLAT + self.UP[:3]))                               # 開始那根算第 1 根
        self.up("gate_new3", path([100.0] * 242 + [103]))
        self.no("gate_new3", path(self.FLAT + self.UP))                                   # 第 4 根

    def test_just_gone(self):
        """多方條件＝空方大龍門剛剛消失；空方條件＝多方大龍門剛剛消失。"""
        self.down("gate_gone", path(self.FLAT[1:] + [103, 100]))
        self.up("gate_gone", mirror(path(self.FLAT[1:] + [103, 100])))
        self.no("gate_gone", path(self.FLAT[1:] + [103, 100, 100]))                       # 昨天就不見了
        self.no("gate_gone", path(self.FLAT + [103, 104]))                                # 還在
        self.down("gate_gone3", path(self.FLAT[1:] + [103, 100, 100, 100]))
        self.up("gate_gone3", mirror(path(self.FLAT[1:] + [103, 100, 100, 100])))
        self.no("gate_gone3", path(self.FLAT[1:] + [103, 100, 100, 100, 100]))
        back = path(self.FLAT + [103, 100, 106])
        self.up("gate_on", back)
        self.no("gate_gone3", back)                                                       # 消失以後又出現了

    def test_meets_the_first_four_lamps(self):
        """兩個同一天＝差 0 根；晚的那一個就是今天。"""
        same = path(self.FLAT + self.UP)
        self.up("gate_lamp", same[:241])
        self.no("gate_lamp", same[:242])                                                  # 昨天就湊齊了
        self.up("gate_lamp3", path([100.0] * 243 + [103]))
        self.no("gate_lamp3", path([100.0] * 243 + [103, 104]))
        old = [90.0, 110.0] * 95 + [100.0] * 56                                           # 240 根的布林還很寬：先亮 4 天燈，漲到 117 才有大龍門
        self.up("lamp_first", path(old + [101]))
        self.no("gate_on", path(old + [101, 102, 103]))
        self.up("gate_lamp3", path(old + [101, 102, 103, 117]))                           # 天燈早 3 根
        self.no("gate_lamp", path(old + [101, 102, 103, 117]))
        self.no("gate_lamp3", path(old + [101, 102, 102.5, 103, 117]))                    # 早 4 根

    def test_the_lamps_may_come_later(self):
        for later, want in ((1, 1), (2, 1), (3, 1), (4, 0)):                              # 大龍門先開始；55 根前的一個高點離開以後才湊滿 4 盞
            bars = path([100.0] * 243 + [103, 105, 107, 109][:later] + [111])
            at = len(bars) - 57
            bars[at] = (100, 130, 99.5, 100, 1000)
            for side, day in ((1, bars), (2, mirror(bars))):
                self.assertEqual((mark("lamp_first", day), mark("gate_on", day), mark("gate_new", day), mark("gate_lamp", day), mark("gate_lamp3", day)),
                                 (side, side, 0, 0, side * want), later)


class CloudTests(Base):
    """一目均衡表。"""
    def test_two_clouds(self):
        self.up("cloud2_on", path([100.0] * 52 + [103]))
        self.no("cloud2_on", path([100.0] * 53))
        self.no("cloud2_on", path([110.0] * 2 + [100.0] * 51 + [103]))                    # 第二條（52 根）沒動
        self.up("cloud2_new", path([100.0] * 53 + [103]))
        self.no("cloud2_new", path([100.0] * 53 + [103, 105]))

    def test_touch(self):
        self.up("cloud2_touch", path([100.0] * 52 + [103]))                               # 樞紐線＝52 根中間值
        self.up("cloud2_touch", path([90.0] * 10 + [100.0] * 42 + [103]))                 # 轉換線＝樞紐線，52 根的不一樣高
        climb = path([100.0 + i for i in range(53)])
        self.up("cloud2_on", climb)
        self.no("cloud2_touch", climb)                                                    # 一起往上彎，但三條都分開

    def test_glue_on_the_chart_title(self):
        """K 線圖標題列的「二線貼合」：一條動、另一條沒動也算；兩條反方向、都沒動不算。"""
        half = path([110.0] * 2 + [100.0] * 51 + [103])                                   # 52 根裡的最高還是 110：第二條沒動，轉換線、樞紐線一起往上
        self.up("cloud2_glue", half)
        self.no("cloud2_touch", half)
        self.up("cloud2_glue", path([100.0] * 52 + [103]))                                # 兩條都動：兩邊都算
        self.no("cloud2_glue", path([100.0 + i for i in range(53)]))                      # 三條都分開
        self.no("cloud2_glue", path([100.0] * 53))                                        # 都沒動

    def test_conversion_line(self):
        self.up("conv_on", path([90.0] * 10 + [100.0] * 16))
        self.no("conv_on", path([100.0] * 26))                                            # 一樣高：兩邊都不算
        self.up("conv_new", path([90.0] * 17 + [100.0] * 10))
        self.no("conv_new", path([90.0] * 17 + [100.0] * 11))


class QuadTests(Base):
    """乖離／均線四項：至少幾項同方向。"""
    def test_at_least(self):
        self.up("quad2", path([100.0] * 50 + [103]))                                      # 黃布林、均線雙助漲
        self.up("quad3", path([100.0] * 52 + [103]))                                      # 再加二線貼合
        self.up("quad4", path([100.0] * 101 + [103]))                                     # 再加九尾狐
        for key in ("quad2", "quad3", "quad4"):
            self.no(key, path([100.0] * 102))
        self.assertEqual(rules.quad(series(path([100.0] * 101 + [103])), 101), (15, 0))
        self.assertEqual(rules.quad(series(mirror(path([100.0] * 50 + [103]))), 50), (0, 9))
        self.assertEqual(rules.quad(series(path([100.0] * 5)), 4), (0, 0))                # K 棒不夠的當沒亮

    def test_dual_needs_both_lines_opening(self):
        """均線雙助漲：月線、季線的「指數均線減簡單均線」要一起往上（往下）張開，只有一條不算。"""
        def at(closes):
            t = series(path(closes))
            return t.rising(t.n - 1)
        up = [100.0] * 60 + [103, 105]
        self.assertEqual((at(up), at([200 - c for c in up])), (1, -1))
        self.assertEqual(at([100.0] * 62), 0)                                             # 沒動＝兩邊都不算
        # 月線的差值已經縮回來、季線的還在張開：只剩一條，不算
        t = series(path([100.0] * 60 + [100 + k for k in range(1, 26)]))
        gap = lambda n, i: t.ema(n)[i] - t.ma(n, i)                                      # noqa: E731
        i = t.n - 1
        self.assertLess(gap(20, i), gap(20, i - 1))
        self.assertGreater(gap(50, i), gap(50, i - 1))
        self.assertEqual(t.rising(i), 0)

    def test_counts(self):
        """兩邊各數各的：每一種組合都看有沒有數對。"""
        s = series(path([100.0] * 102))
        for up in range(16):
            for down in range(16):
                if not up & down:
                    s._memo[("quad", 101)] = (up, down)
                    n, m = bin(up).count("1"), bin(down).count("1")
                    for least in (2, 3, 4):
                        self.assertEqual(FN[f"quad{least}"](s, 101), (n >= least) + 2 * (m >= least), (up, down, least))


def by_hand(bars, fox):
    """用最直接的寫法算最後一根的每一條（規則照規格寫，不用 Series 裡的任何東西）；fox＝那一根的九尾狐。"""
    C, H, L = [b[3] for b in bars], [b[1] for b in bars], [b[2] for b in bars]
    last = len(bars) - 1

    def band(n, times, i):
        w = C[i - n + 1:i + 1]
        m = sum(w) / n
        s = times * math.sqrt(sum((x - m) ** 2 for x in w) / n)
        return m + s, m - s

    def ema(n, i):
        e = C[0]
        for x in C[1:i + 1]:
            e += (x - e) * 2 / (n + 1)
        return e

    def out(x, n, times, i):
        top, bottom = band(n, times, i)
        return 1 if x >= top else -1 if x <= bottom else 0

    def opened(n, i):
        (top, bottom), (t, b) = band(n, 3, i), band(n, 3, i - 1)
        return top > t and bottom < b

    def mid(n, i):
        return round((max(H[i - n + 1:i + 1]) + min(L[i - n + 1:i + 1])) / 2, 9)

    def yellow(i):
        return out(ema(3, i), 50, 2, i) if opened(50, i) else 0

    def three(i):
        return yellow(i) if opened(120, i) and opened(240, i) else 0

    def gate(i):
        sides = {out(ema(5, i), 50, 1.5, i), *(out(C[i], n, 1.5, i) for n in (50, 120, 240))}
        return sides.pop() if len(sides) == 1 else 0

    def cloud(i):
        a, b = round((mid(9, i) + mid(26, i)) - (mid(9, i - 1) + mid(26, i - 1)), 7), round(mid(52, i) - mid(52, i - 1), 7)
        return 1 if a > 0 and b > 0 else -1 if a < 0 and b < 0 else 0

    def lamp(i):
        if i < 55:
            return 0
        got = 0
        for n in (13, 21, 34, 55):
            got += (C[i] > max(H[i - n:i])) - (C[i] < min(L[i - n:i]))
        return got

    def first4(i):
        n = lamp(i)
        if abs(n) != 4:
            return 0
        lit = [x for x in map(lamp, range(max(55, i - 60), i)) if x]                      # 上一次亮燈那根
        return 0 if lit and lit[-1] == n else n // 4

    def mark(x):
        return {1: 1, -1: 2, 0: 0}[x]

    def fresh(state, span=1):
        now = [state(last - k) for k in range(span + 1)]
        return mark(now[0]) if any(x != now[0] for x in now) else 0

    def gone(span):
        now = [gate(last - k) for k in range(span + 1)]
        return sum(bit for bit, s in ((1, -1), (2, 1)) if now[0] != s and s in now[1:])

    def meet(apart):
        s = gate(last)
        if not s:
            return 0
        start = next(k for k in range(200) if gate(last - k - 1) != s)
        lamps = [k for k in range(apart + 1) if first4(last - k) == s]
        return mark(s) if start <= apart and any(min(start, k) == 0 for k in lamps) else 0

    stuck = mid(26, last) == mid(52, last) or mid(9, last) == mid(26, last)
    touch = cloud(last) if stuck else 0
    moves = {(x > 1e-9) - (x < -1e-9) for x in (mid(9, last) + mid(26, last) - mid(9, last - 1) - mid(26, last - 1), mid(52, last) - mid(52, last - 1))} - {0}
    glue = moves.pop() if stuck and len(moves) == 1 else 0
    def gap(n, i):
        return ema(n, i) - sum(C[i - n + 1:i + 1]) / n

    opens = {(round(gap(n, last) - gap(n, last - 1), 9) > 0) - (round(gap(n, last) - gap(n, last - 1), 9) < 0) for n in (20, 50)}
    rising = opens.pop() if len(opens) == 1 else 0
    four = (yellow(last), fox, touch, rising)
    fish = {out(C[last], 50, 3, last), out(C[last], 120, 3, last)}
    conv = [(mid(9, i) > mid(26, i)) - (mid(9, i) < mid(26, i)) for i in (last, last - 1)]
    want = {"yb_on": mark(yellow(last)), "yb_new": fresh(yellow), "bl3_open": mark(three(last)), "bl3_new": fresh(three), "bl3_new3": fresh(three, 3),
            "yy_on": mark(out(ema(3, last), 50, 3, last)), "fish_on": mark(fish.pop() if len(fish) == 1 else 0),
            "gate_on": mark(gate(last)), "gate_new": fresh(gate), "gate_new3": fresh(gate, 3), "gate_gone": gone(1), "gate_gone3": gone(3), "gate_lamp": meet(0), "gate_lamp3": meet(3),
            "cloud2_on": mark(cloud(last)), "cloud2_new": fresh(cloud), "cloud2_touch": mark(touch), "cloud2_glue": mark(glue), "conv_on": mark(conv[0]), "conv_new": mark(conv[0]) if conv[0] != conv[1] else 0,
            "lamp_first": mark(first4(last)), "fox_bl": mark(fox) & mark(four[0]), "fox_or_bl": mark(fox) | mark(four[0])}
    want.update({f"quad{n}": (four.count(1) >= n) + 2 * (four.count(-1) >= n) for n in (2, 3, 4)})
    return want


class ByHandTests(unittest.TestCase):
    def test_same_as_the_plain_way(self):
        seen: dict[str, set[int]] = {}
        for seed in range(30):
            bars = noise(seed, 300)
            if seed % 3 == 0:                                                             # 走平一段再動：剛剛那幾條才常出現
                calm = noise(seed, 250)
                bars = [(100 + (o - 100) * .02, 100 + (h - 100) * .02, 100 + (lo - 100) * .02, 100 + (c - 100) * .02, v) for o, h, lo, c, v in calm]
                step = calm[-1][3] - bars[-1][3]
                bars += [(o - step, h - step, lo - step, c - step, v) for o, h, lo, c, v in noise(seed, 300)[250:]]
            s = series(bars)
            for i in range(246, 300, 1 if seed % 3 == 0 else 3):
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(s, i)))
                want = by_hand(bars[:i + 1], s.fox(i))
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                for k, x in want.items():
                    seen.setdefault(k, set()).add(x)
        for key, got in seen.items():
            self.assertTrue(got >= {0, 1, 2}, (key, got))                                 # 多方、空方、不成立都有對到


class LampTests(Base):
    def test_same_as_lamp4(self):
        """跟 lamp4.summarize（/api/hub/lamp4 那份）每一根都一樣，三個交易日往回看也一樣。"""
        for seed in range(8):
            bars = noise(seed, 200)
            dicts = [{"ts": f"d{i}", "open": o, "high": h, "low": lo, "close": c, "volume": v} for i, (o, h, lo, c, v) in enumerate(bars)]
            s = Series.of(dicts)
            for i in range(59, 200):
                r = lamp4.summarize(dicts[:i + 1])
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(s, i)))
                want = {}
                for bit, sign in ((1, 1), (2, -1)):
                    four = r["n"] == 4 * sign
                    n, st = r["n"] * sign, [x * sign for x in r["st"]]
                    mix = st[0] > 0 and max(st[1:]) > 0 > min(st) and n >= 0
                    for key, ok in (("lamp4", four), ("lamp_first", four and r["prev"] != 4 * sign),
                                    ("lamp4_dense", four and sum(x == 4 * sign for x in r["c5"]) >= 3), ("lamp_stair", min(st) > 0),
                                    *((f"lamp4_run{'' if k == 4 else k}", four and r["run"] >= k) for k in (2, 3, 4, 5)),
                                    *((f"lamp_up{k}", st.count(1) >= k) for k in (1, 2, 3, 4)), *((f"lamp_{k}", n == k) for k in (1, 2, 3)),
                                    ("lamp_13", 1 <= n <= 3), ("lamp_flat", min(st) > 0 and not n), ("lamp_mix", mix), ("lamp_lean", st[0] > 0 and max(st[1:]) > 0)):
                        want[key] = want.get(key, 0) | (bit if ok else 0)
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                for k, x in want.items():
                    SEEN.setdefault(k, set()).add(x)

    def test_first_four(self):
        """首4：4 盞，而且上一次亮燈的那根不是同方向 4 盞（中間沒亮的跳過）。"""
        start = [100.0] * 55 + [101]
        self.up("lamp_first", path(start))
        self.no("lamp_first", path(start + [102]))                                        # 昨天就是 4 盞
        self.no("lamp_first", path(start + [101, 101, 102]))                              # 隔兩根沒亮，上一次亮的還是 4 盞
        self.no("lamp_first", path([100.0] * 55 + [100]))

    def test_stairs_all_the_same_way(self):
        """4 樓梯呈多：13、21、34、55 四組最後一次突破都往上；剛剛＝昨天還沒有。"""
        jump = [100.0] * 56 + [105]
        self.up("lamp_stair", path(jump))
        self.up("stair4_new", path(jump))
        self.up("lamp_stair", path(jump + [104]))                                         # 沒有再突破也還在
        self.no("stair4_new", path(jump + [104]))
        self.no("lamp_stair", path([100.0] * 57))
        self.no("stair4_new", path([100.0] * 57))

    def test_lit_for_days(self):
        """淡紫：連續 4 根以上亮燈，翻過來的那一根不算。"""
        up = [101, 102, 103, 104, 105]
        self.up("purple", path([100.0] * 13 + up))                                        # 第一根是翻過來的，後面 4 根
        self.no("purple", path([100.0] * 14 + up[:4]))                                    # 後面只有 3 根
        self.no("purple", path([100.0] * 13 + up + [105]))                                # 今天沒亮
        self.no("purple", path([100.0] * 13 + [101, 102, 103, 103, 104, 105, 106]))       # 中間斷過，重新數
        self.up("purple", path([100.0] * 13 + [101, 102, 101, 103, 104, 105, 106]))       # 斷掉以後再亮的不是翻過來的：第一根也算
        self.up("purple", path([100.0] * 13 + [95] + up))                                 # 從地燈翻過來

    def test_lit_two_or_three_days(self):
        """標題列的「連2天燈」「連3天燈」：跟淡紫同一個數法，2 根以上、3 根以上。"""
        flat = [100.0] * 16
        for n in (1, 2, 3, 4):                                                            # 翻過來那一根之後又連 n 根
            bars = path(flat + [101.0 + i for i in range(n + 1)])
            for least in (2, 3):
                (self.up if n >= least else self.no)(f"lamp_run{least}", bars)
        self.no("lamp_run2", path(flat + [101, 102, 103, 103]))                           # 今天沒亮

    def test_four_lamps_in_a_row(self):
        for n in (2, 3, 4, 5):
            key = "lamp4_run" + ("" if n == 4 else str(n))
            self.up(key, path([100.0] * 55 + [101 + k for k in range(n)]))
            self.no(key, path([100.0] * 56 + [101 + k for k in range(n - 1)]))

    def test_stairs_with_the_rising_channel(self):
        """四組都在多方，而且月線的布林通道正在張開、3 根指數均線在上緣外面。"""
        calm = [100.0 + 0.1 * (k % 2) for k in range(56)]
        self.up("lamp_rise", path(calm + [105, 107]))
        self.no("lamp_rise", path(calm + [105, 107] + [107 + 0.1 * (k % 2) for k in range(25)]))      # 樓梯還在多方，通道已經收起來了

    def test_dense_needs_today(self):
        """密集：最近 5 根有 3 根 4 盞，而且今天也是。"""
        start = [100.0] * 56 + [101, 102]
        self.up("lamp4_dense", path(start + [101.5, 103]))                                # 4、4、沒亮、4
        self.no("lamp4_dense", path(start + [103, 102]))                                  # 三根 4 盞，今天沒亮
        self.no("lamp4_dense", path(start))                                               # 只有兩根
        self.no("lamp4_dense", path(start + [101, 101, 101, 103]))                        # 5 根裡只剩今天

    def test_buy_point_before_four_lamps(self):
        """前 4 天燈起買點：上一次的 4 盞是地燈，之後 5 根或 21 根那一組今天剛由空翻多。"""
        fall = [100.0] * 55 + [96, 92, 88, 84] + [80] * 6
        self.up("lamp4_buy", path(fall + [82]))                                          # 站上前 5 根的最高，前 13 根的還沒
        self.no("lamp4_buy", path(fall + [82, 83]))                                      # 昨天就翻過來了
        self.no("lamp4_buy", path(fall + [80.4]))                                        # 還沒站上前 5 根的最高
        self.no("lamp4_buy", path([100.0] * 60 + [100 - 0.6 * k for k in range(1, 3)] + [104]))      # 前面沒有出現過 4 盞地燈
        self.no("lamp4_buy", path(fall + [102]))                                         # 今天就是 4 盞天燈：已經起來了
        wide = fall + [90] + [84 + k % 2 for k in range(12)] + [86, 87, 88, 89, 90]      # 5 根、13 根那兩組早就翻多，21 根的還沒
        self.no("lamp4_buy", path(wide))
        self.up("lamp4_buy", path(wide + [92]))                                          # 21 根那一組今天才翻過來

    def test_how_many_went_up_today(self):
        """剛剛上樓梯：先跌破再一次站上幾組的前高。"""
        for top, groups in ((103, 1), (105, 2), (107, 3), (109, 4)):
            closes = [108.0] * 25 + [106.0] * 13 + [104.0] * 8 + [102.0] * 11 + [95.0] + [100.0] * 2      # 13、21、34、55 根的前高：102.5、104.5、106.5、108.5
            bars = path(closes) + [(100, top + 0.2, 99.5, top, 1000)]
            for k in (1, 2, 3, 4):
                (self.up if k <= groups else self.no)(f"lamp_up{k}", bars)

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


def volume_by_hand(bars):
    """量價那幾條照規格用最直接的寫法算最後一根（不用 Series 裡的任何東西）。"""
    O, H, L, C, V = zip(*bars)

    def ema(n, i):
        e = C[0]
        for x in C[1:i + 1]:
            e += (x - e) * 2 / (n + 1)
        return e

    def avg(n, i):
        return sum(V[i - n + 1:i + 1]) / n

    def boom(i):
        if i < 20:
            return 0
        a, b, c = ema(5, i), ema(10, i), ema(20, i)
        s = 1 if C[i] > O[i] and a > b > c else -1 if C[i] < O[i] and a < b < c else 0
        big = V[i] >= 2 * V[i - 1] or all(V[i] > avg(n, i) for n in (5, 10, 20)) or any(V[i - 1] <= avg(n, i - 1) and V[i] > avg(n, i) for n in (5, 10, 20))
        return s if big else 0

    i = len(bars) - 1
    booms = [boom(j) for j in range(i + 1)]
    past = [x for x in booms[:-1] if x]
    older = [x for x in booms[:-2] if x]
    month, ratio = sum(C[i - 19:i + 1]) / 20, round(V[i] / (sum(V[i - 20:i]) / 20), 2)
    want = {}
    for bit, s in ((1, 1), (2, -1)):
        far = (C[i] / month - 1) * 100 * s
        end = H[i] - C[i] if s > 0 else C[i] - L[i]
        rows = {"v_boom": booms[-1] == s, "v_boom2": booms[-1] == booms[-2] == s, "v_flip": booms[-1] == s and past[-1:] == [-s],
                "v_flip2": booms[-1] == booms[-2] == s and older[-1:] == [-s], "v_dry": ratio < 0.5, "v_rise": (C[i] - C[i - 1]) * s > 0 and V[i] > V[i - 1],
                "near_top": (C[i] - O[i]) * s > 0 and (C[i] - C[i - 1]) * s > 0 and end <= (H[i] - L[i]) * 0.1, **{f"near20_{n}": 0 <= far <= n for n in (1, 3, 5)},
                **{f"v_x{str(n).replace('.', '')}": ratio > n for n in (1, 1.5, 2, 3, 5)}, **{f"up{n}": all((C[j] - C[j - 1]) * s > 0 for j in range(i - n + 1, i + 1)) for n in (2, 4)}}
        for key, ok in rows.items():
            want[key] = want.get(key, 0) | (bit if ok else 0)
    return want


class VolumeTests(Base):
    RED, BLACK = (100, 103, 99.5, 102, 2000), (100, 100.5, 97, 98, 2000)

    def test_same_as_the_plain_way(self):
        for seed in range(30):
            bars = noise(seed, 140)
            s = series(bars)
            for i in range(60, 140, 3):
                got = dict(zip([k for k, _n, _f in RULES], rules.evaluate(s, i)))
                want = volume_by_hand(bars[:i + 1])
                self.assertEqual({k: got[k] for k in want}, want, (seed, i))
                for k, x in want.items():
                    SEEN.setdefault(k, set()).add(x)

    def test_boom(self):
        def bars(*volumes, last=self.RED):
            return [(100, 101, 99, 100, v) for v in volumes[:-1]] + [(*last[:4], volumes[-1])]
        big = [10000] * 19
        self.up("v_boom", bars(*big, 1000, 2000))                                         # 只有「前一天的 2 倍」這一項：剛好 2 倍
        self.no("v_boom", bars(*big, 1000, 1999))
        dry = [10000] * 15 + [1000] * 5
        self.up("v_boom", bars(*dry, 1500))                                               # 只有穿過 5 日均量：昨天剛好等於均量也算在下面
        self.no("v_boom", bars(*dry[:-2], 900, 1100, 1500))                               # 昨天就在 5 日均量上面了，10、20 日的還沒過
        self.up("v_boom", bars(*[1000] * 19, 1100, 1200))                                 # 只有「同時大於 5、10、20 日均量」
        self.no("v_boom", bars(*[1000] * 19, 1100, 1019))
        self.no("v_boom", bars(*[1000] * 20, 5000, last=(100, 103, 99.5, 100)))           # 開收一樣：不是紅K
        self.no("v_boom", flat(20, c=120.0) + [(100, 103, 99.5, 102, 5000)])              # 紅K，但均線往下排
        self.no("v_boom", flat(20, v=0) + [(*self.RED[:4], 0)])

    def test_boom_again(self):
        self.up("v_boom2", flat(20) + [self.RED, (102, 105, 101, 104, 2100)])
        self.no("v_boom2", flat(21) + [self.RED])
        self.no("v_boom2", flat(20) + [self.RED, (102, 105, 101, 104, 900)])

    def test_flip(self):
        for apart in (0, 3, 90):                                                          # 不限隔幾天
            self.up("v_flip", flat(20) + [self.BLACK] + flat(apart) + [(100, 103, 99.5, 102, 5000)])
        self.no("v_flip", flat(20) + [self.RED] + flat(3) + [(100, 103, 99.5, 102, 5000)])      # 上一次爆量就是多方的
        self.no("v_flip", flat(25) + [self.RED])                                          # 以前沒有爆量過

    def test_flip_and_again(self):
        turn = flat(21) + [self.BLACK, (98, 103, 97, 102, 5000)]
        again = turn + [(102, 106, 101, 105, 6000)]
        self.no("v_flip2", turn)                                                          # 只有一次
        self.up("v_flip2", again)
        self.no("v_flip2", again + [(105, 109, 104, 108, 7000)])                          # 第三天：再往前一次已經是多方的
        self.no("v_flip2", turn + flat(1, c=102.0) + [(102, 106, 101, 105, 6000)])        # 要連著兩天

    def test_above_average(self):
        for n in (5, 10, 20, 60):
            self.both(f"v_ma{n}", flat(n - 1) + [(100, 101, 99, 100, 1001)])
            self.no(f"v_ma{n}", flat(n), flip=False)

    def test_volume_ratio(self):
        """量比是四捨五入到兩位的那個數字：名單上寫 2.00 的不算大於 2。"""
        for name, times in rules.VOL_TIMES:
            self.both(f"v_x{name}", flat(20) + [(100, 101, 99, 100, times * 1000 + 10)])
            self.no(f"v_x{name}", flat(20) + [(100, 101, 99, 100, times * 1000 + 4)], flip=False)
        self.both("v_dry", flat(20) + [(100, 101, 99, 100, 490)])
        self.no("v_dry", flat(20) + [(100, 101, 99, 100, 496)], flip=False)
        self.no("v_dry", flat(21, v=0), flip=False)                                       # 一直沒有量：不是量縮

    def test_volume_with_price(self):
        self.up("v_rise", [(100, 101, 99, 100, 1000), (100, 102, 99, 101, 1001)])
        self.no("v_rise", [(100, 101, 99, 100, 1000), (100, 102, 99, 101, 1000)])
        self.no("v_rise", [(100, 101, 99, 100, 1000), (100, 102, 99, 100, 2000)])

    def test_near_the_monthly_line(self):
        for n in (1, 3, 5):
            edge = 100 * (1 + n / 100) * 19 / (20 - (1 + n / 100))                        # 收在這裡剛好離月線 n%
            self.up(f"near20_{n}", path([100.0] * 19 + [edge]), flip=False)
            self.no(f"near20_{n}", path([100.0] * 19 + [edge + 0.01]))
            edge = 100 * (1 - n / 100) * 19 / (20 - (1 - n / 100))
            self.down(f"near20_{n}", path([100.0] * 19 + [edge]))
        self.both("near20_1", path([100.0] * 20))

    def test_close_near_the_top(self):
        self.up("near_top", [(100, 101, 99, 100, 1), (100, 110, 100, 109, 1)])            # 離最高剛好一成
        self.no("near_top", [(100, 101, 99, 100, 1), (100, 110, 100, 108.9, 1)])
        self.no("near_top", [(100, 113, 99, 112, 1), (100, 110, 100, 110, 1)])            # 收在最高，但比昨天低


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


    def test_gate_is_the_same_as_the_web_page(self):
        for case in JS["gate"]:
            s = Series(*[case["closes"]] * 4, [0] * len(case["closes"]))
            self.assertEqual("".join(".+-"[x] for x in s.gate()), case["gate"])
            self.assertTrue("+" in case["gate"][239:] and "-" in case["gate"][239:])
        self.assertEqual(Series(*[[100.0] * 239] * 4, [0] * 239).gate(), [0] * 239)


class RowTests(unittest.TestCase):
    """均線分頁換參數用的原料。"""
    def test_numbers(self):
        bars = noise(5, 260)
        row = dict(zip(rules.ROW_FIELDS, rules.ma_row(series(bars), 259)))
        self.assertEqual(len(row), len(rules.ROW_FIELDS))
        C, H, L = [b[3] for b in bars], [b[1] for b in bars], [b[2] for b in bars]
        for back, tail in ((0, ""), (1, "_1")):
            c, h, lo = C[:260 - back], H[:260 - back], L[:260 - back]
            self.assertEqual(row["c1" if back else "c"], c[-1])
            for n in (5, 10, 20, 50, 60, 120, 240):
                e = c[0]
                for x in c[1:]:
                    e += (x - e) * 2 / (n + 1)
                self.assertAlmostEqual(row[f"e{n}{tail}"], e, places=9)
            for n in (20, 50, 60, 120, 240):
                m = sum(c[-n:]) / n
                self.assertAlmostEqual(row[f"m{n}{tail}"], m, places=9)
                self.assertAlmostEqual(row[f"s{n}{tail}"], math.sqrt(sum((x - m) ** 2 for x in c[-n:]) / n), places=6)
            for name, n in (("t9", 9), ("k26", 26)):
                self.assertAlmostEqual(row[name + tail], (max(h[-n:]) + min(lo[-n:])) / 2, places=9)

    def test_too_few_bars_is_null(self):
        bars = noise(2, 260)
        for name, n in [(f"{k}{n}", n) for k, lens in (("e", rules.ROW_EMAS), ("m", rules.ROW_BANDS), ("s", rules.ROW_BANDS)) for n in lens] + [("t9", 9), ("k26", 26), ("c", 1)]:
            before = "c1" if name == "c" else name + "_1"
            for size, want in ((n - 1, (True, True)), (n, (False, True)), (n + 1, (False, False))):
                if size:
                    row = dict(zip(rules.ROW_FIELDS, rules.ma_row(series(bars[:size]), size - 1)))
                    self.assertEqual((row[name] is None, row[before] is None), want, (name, size))


class NeedTests(unittest.TestCase):
    def test_too_few_bars_is_not_a_no(self):
        bars = noise(1, 260)
        for key, need, _fn in RULES:
            self.assertIsNone(mark(key, bars[:need - 1]) if need > 1 else None, key)
            self.assertIsNotNone(mark(key, bars[:need]), key)

    def test_only_support_turn_is_daily_only(self):
        """週線、月線也要有的規則靠名稱開頭認。2026-12-31 出過事：dual20 沒有底線，被當成只有日線有，月線的雙助漲共振一直沒有資料。"""
        self.assertEqual([key for key, _, _ in RULES if not rules.on_long_tf(key)], ["sup_turn"])

    def test_every_key_was_seen_on_both_sides(self):
        """上面每一條都要有多方、空方、都不成立的例子（跑整個檔案才查）。"""
        if len(SEEN) < len(RULES) * 0.9:
            self.skipTest("只跑了一部分")
        for key in NEED:
            seen = SEEN.get(key, set())
            self.assertTrue(any(x & 1 for x in seen) and any(x & 2 for x in seen) and (0 in seen or key == "tw_on"), (key, seen))      # 寶塔線不是紅就是綠


if __name__ == "__main__":
    unittest.main()
