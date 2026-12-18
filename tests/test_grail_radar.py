"""飆股雷達：條件特徵、時間點排程、盤中（MIS 報價組今天的K棒）與收盤計算、頁面資料。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import database
import grail_radar as module
import heilong_backtest
from test_ma20_retest import trend_then_turn

TW = module.TW_TZ


def uptrend(n: int = 150, start: float = 50.0, growth: float = 0.006, volume: int = 2000) -> list[tuple[float, float, float, float, int]]:
    """每天漲 0.6% 的紅K（開、高、低、收、量），舊到新。"""
    bars = []
    for k in range(n):
        close = start * (1 + growth) ** k
        bars.append((close * 0.998, close * 1.01, close * 0.99, close, volume))
    return bars


def columns(bars):
    return [list(col) for col in zip(*bars)]


def r_sword_today(prev_close: float, *, change: float = 0.04) -> tuple[float, float, float, float, int]:
    """創 20 日新高、上影 4%、收紅的 R劍。"""
    return (prev_close, prev_close * 1.08, prev_close * 0.995, prev_close * (1 + change), 3000)


class FeatureTests(unittest.TestCase):
    def test_r_sword_matches_and_respects_change_limit(self) -> None:
        history = uptrend()
        o, h, l, c, v = columns(history + [r_sword_today(history[-1][3])])
        features = module.compute_features(o, h, l, c, v)
        self.assertIsNotNone(features)
        self.assertEqual(features["hiago20"], 0)
        self.assertGreaterEqual(features["ushadow"], 2.2)
        self.assertIn("rsword", module.evaluate(features))
        # 漲超過 5% 就不是 R劍（上影一樣長）
        o, h, l, c, v = columns(history + [(history[-1][3], history[-1][3] * 1.10, history[-1][3] * 0.995, history[-1][3] * 1.06, 3000)])
        self.assertNotIn("rsword", module.evaluate(module.compute_features(o, h, l, c, v)))

    def test_cross_converge_second_type_for_strong_stocks(self) -> None:
        """第四版：即將穿惡(收斂)多一型——漲過一段的強勢股回到月線下量縮（老師 10/12 的創威，60 天高低差 72%）。"""
        chuangwei = {"c_ma20": -1.94, "h_ma20": -1.73, "v_v5": 0.3, "vma5": 1336.6, "ret3": 0.52, "ma20_ma60": 12.9, "c_ma60": 10.72,
                     "m5_m10": -2.26, "ma10_slope": -0.28, "v_pv": 0.54, "v_v20": 0.22, "dd120": -31.01, "run60": 72.13, "ma20_slope5": 0.12}
        self.assertTrue(module._crossconv(chuangwei))
        # 月線只比季線高 3%：不算強勢股，第一型又卡 60 天高低差 31%
        self.assertFalse(module._crossconv({**chuangwei, "ma20_ma60": 3.0}))
        # 第一型照舊：整理很久（高低差 31% 以內）的股，月線比季線高 1.8% 就可以
        self.assertTrue(module._crossconv({**chuangwei, "ma20_ma60": 3.0, "run60": 25.0, "dd120": -10.0, "v_pv": 0.7, "v_v20": 0.3}))

    def test_version_9_rules_from_zhuang_1020(self) -> None:
        """第九版（老師 10/20 名單）：極限黑龍 5 日線往上放寬、飛龍紅爆月線比季線、超黑豹長黑、神下影 3 天漲幅（用 10/20 收盤的真實特徵）。"""
        self.assertGreaterEqual(module.RULES_VERSION, 9)
        # 新鉅科：收黑 -4.29% 收在最低、5 日線只比昨天高 0.595% → 老師 13:45 有列
        xd = {"black": True, "c_m5_prev": 6.055, "c_ma60": 8.9, "chg": -4.29, "close_pos": 0.0, "hiago20": 0, "l_ma5": 0.905, "lshadow": 0.0,
              "ma20_ma60": 3.708, "ma20_slope5": 2.629, "ma5_slope": 0.595, "range": 7.591, "vol": 4421.0}
        self.assertTrue(module._xdragon(xd))
        self.assertFalse(module._xdragon({**xd, "chg": -2.0}))          # 跌不到 4%：5 日線要往上 0.95% 以上
        self.assertFalse(module._xdragon({**xd, "lshadow": 0.5}))       # 有下影線：一樣要 0.95%（10/13 擎邦、澤米不是老師的）
        self.assertTrue(module._xdragon({**xd, "chg": -2.0, "ma5_slope": 1.2}))
        self.assertFalse(module._xdragon({**xd, "ma5_slope": 0.5}))
        # 宏正：月線比季線高 1.097%（原本 1.2%）
        fb = {"bw_min10": 4.548, "c_m5_prev": 5.413, "c_ma120": 25.475, "chg": 8.221, "hiago120": 0, "hup_max20": 9.3, "ma20_ma60": 1.097, "v_v5": 5.067, "vol": 4543.0}
        self.assertTrue(module._flyburst(fb))
        self.assertFalse(module._flyburst({**fb, "ma20_ma60": 1.0}))
        # 富喬：創 120 日新高、收黑 1.28%（原本要 1.8% 的長黑）
        pa = {"body": -1.282, "c_m5_prev": 12.327, "c_ma20": 20.172, "chg": 0.0, "h_ph": 4.87, "hiago120": 0, "ma5_ma20": 10.73, "vol": 188839.0, "newhi_cnt3": 3}
        self.assertTrue(module._panther(pa))
        self.assertFalse(module._panther({**pa, "body": -0.4}))          # 收黑不到 0.5%
        # 第十二版（11/05 老師的超黑豹）：力新跌 6.98%、昨天離 5 日線 16.1%；佳大昨天離 5 日線只有 9.05%
        li = {"body": -10.24, "c_m5_prev": 16.08, "c_ma20": 12.08, "chg": -6.98, "h_ph": 8.94, "hiago120": 0, "ma5_ma20": 7.57, "vol": 18350.0, "newhi_cnt3": 3}
        self.assertTrue(module._panther(li))
        self.assertTrue(module._panther({**li, "chg": -3.11, "c_m5_prev": 9.05, "h_ph": 4.15, "body": -5.44}))
        self.assertFalse(module._panther({**li, "chg": -10.5}))           # 跌超過 10%
        self.assertFalse(module._panther({**li, "newhi_cnt3": 1}))        # 近 3 天要有 2 天創 20 日新高
        self.assertFalse(module._panther({**li, "vol": 6000.0}))
        # 聯光通：神下影；近 3 天漲幅超過 5.5% 的不算（10/12～10/19 多出來的幾檔）
        sh = {"body": 0.931, "c_ma5": -0.587, "c_ma60": 35.712, "chg": 0.931, "chg_3": -2.041, "chg_max4": 9.848, "l_ge_pl": False, "lshadow": 3.911,
              "ma20_ma60": 17.045, "ma5_slope": 1.075, "v_v20": 1.714, "vol": 19172.0, "z_min5": 1.374}
        self.assertTrue(module._shadow(sh))
        self.assertFalse(module._shadow({**sh, "chg_3": 6.0}))

    def test_version_11_rules_from_zhuang_1104(self) -> None:
        """第十一版（老師 11/04 名單）：穿惡量 1462 張、突破惡紅下影線 4.98%、極限黑龍量 2421 張、三日飛龍今天量 203 張＋三天前跌 0.78%（用 11/04 收盤的真實特徵）。"""
        self.assertGreaterEqual(module.RULES_VERSION, 11)
        # 穿惡：量 1000～1462 張的（11/04 上品 1114 張不是老師的）不再算
        cross = {"bw": 16.6697, "c_ma120": 13.3855, "c_ma20": 8.5534, "c_ma240": 34.611, "c_ma5": 10.5239, "c_ma60": 7.771, "dd60": -10.5116, "h_ma20": 8.5534,
                 "hiago60": 32, "ma60_slope": 0.3222, "ma60_slope5": 0.62, "pc_ma20": -1.0293, "range": 8.2286, "run60": 59.4955, "v_v5": 4.0, "vol": 10337.0}
        self.assertTrue(module._cross2022(cross))
        self.assertTrue(module._cross2022({**cross, "vol": 1500}))
        self.assertFalse(module._cross2022({**cross, "vol": 1114}))
        # 玉山金：老師 11/04 15:00 有列；下影線超過 4.98% 的不算
        br = {"below_cnt20": 5, "body": 0.2105, "c_m5_prev": -2.268, "c_ma20": -0.3089, "c_ma240": 33.1771, "chg": 0.4219, "chg_3": 0.102, "close_pos": 0.875, "dd60": -4.99,
              "h_ma20": 0.0052, "l_ma20": -2.508, "l_ma5": -3.7229, "l_pl": -0.9574, "lshadow": 2.0042, "ma20_ma60": 9.0478, "ma5_slope": -0.3093, "vma5": 31675.0}
        self.assertTrue(module._breakred(br))
        self.assertTrue(module._breakred({**br, "lshadow": 4.97}))
        self.assertFalse(module._breakred({**br, "lshadow": 5.5}))
        # 極限黑龍：量 2421 張以上（緯創 35943 張照舊算）
        xd2 = {"black": True, "c_m5_prev": 5.6911, "c_ma60": 2.786, "chg": -2.5641, "close_pos": 0.0526, "hiago20": 1, "l_ma5": 1.1746, "lshadow": 0.2564,
               "ma20_ma60": 0.6357, "ma20_slope5": 0.3101, "ma5_slope": 1.5176, "range": 4.8718, "vol": 35943.0}
        self.assertTrue(module._xdragon(xd2))
        self.assertTrue(module._xdragon({**xd2, "vol": 2500}))
        self.assertFalse(module._xdragon({**xd2, "vol": 2000}))
        # 旭品：三日飛龍；今天量不到 203 張、三天前跌超過 0.78% 的不算
        fly = {"above5_cnt3": 3, "chg_3": 9.6774, "chg_prev": -8.6207, "h_ph": -2.0979, "l_ma20": 9.136, "launch_chg": 9.6774, "ma60_slope5": 1.2128, "nh60_2": True,
               "ret3": 2.9412, "vma5": 842.4, "vol": 551.0}
        self.assertTrue(module._fly3(fly))
        self.assertFalse(module._fly3({**fly, "vol": 150}))
        self.assertTrue(module._fly3({**fly, "chg_3": -0.77}))
        self.assertFalse(module._fly3({**fly, "chg_3": -0.9}))

    def test_version_13_rules_from_zhuang_1111(self) -> None:
        """第十三版（老師 11/11 名單）：穿惡最高過月線 1.0%、帶寬 40.2%、量 1380 張、量比 9.2 倍；突破惡紅最高不低於月線 -1.8%；三紅劍糾結 6.1%；黑飛舞 905 量 8810 張（用 11/11 收盤的特徵）。"""
        self.assertGreaterEqual(module.RULES_VERSION, 13)
        # 台化：最高只過月線 1.02%（原本門檻 1.6%）
        c1326 = {"bw": 26.6628, "c_ma120": 16.7145, "c_ma20": 0.1977, "c_ma240": 42.0307, "c_ma5": 7.582, "c_ma60": 6.3573, "dd60": -14.6341, "h_ma20": 1.0156,
                 "hiago60": 17, "ma60_slope": 0.3364, "ma60_slope5": 1.1712, "pc_ma20": -2.7476, "range": 5.035, "run60": 53.4759, "v_v5": 1.0338, "vol": 28474.0}
        self.assertTrue(module._cross2022(c1326))
        self.assertFalse(module._cross2022({**c1326, "h_ma20": 0.9}))
        # 營邦：布林帶寬 40.17%（原本門檻 29.3%）；超過 40.2% 的不算
        c3693 = {"bw": 40.1718, "c_ma120": 17.875, "c_ma20": 4.8747, "c_ma240": 35.9, "c_ma5": 16.7009, "c_ma60": 5.8595, "dd60": -13.5615, "h_ma20": 4.8747,
                 "hiago60": 21, "ma60_slope": 0.4678, "ma60_slope5": 0.9506, "pc_ma20": -4.9881, "range": 10.0, "run60": 61.3497, "v_v5": 2.931, "vol": 3060.0}
        self.assertTrue(module._cross2022(c3693))
        self.assertFalse(module._cross2022({**c3693, "bw": 41.0}))
        # 天鈺：量 1384 張（原本門檻 1462）；11/04 上品 1114 張照舊不算
        c4961 = {"bw": 18.1281, "c_ma120": 8.6883, "c_ma20": 2.6417, "c_ma240": 16.5853, "c_ma5": 8.1787, "c_ma60": 5.9509, "dd60": -10.3365, "h_ma20": 2.6417,
                 "hiago60": 9, "ma60_slope": 0.128, "ma60_slope5": 0.0189, "pc_ma20": -3.9205, "range": 7.1839, "run60": 38.206, "v_v5": 1.3609, "vol": 1384.0}
        self.assertTrue(module._cross2022(c4961))
        self.assertFalse(module._cross2022({**c4961, "vol": 1114}))
        # 精材：量是 5 日均量 9.13 倍（原本門檻 9.1）
        c3374 = {"bw": 29.0887, "c_ma120": 29.1752, "c_ma20": 3.5459, "c_ma240": 76.0806, "c_ma5": 12.5452, "c_ma60": 9.3295, "dd60": -11.9811, "h_ma20": 3.5459,
                 "hiago60": 23, "ma60_slope": 0.536, "ma60_slope5": 1.7851, "pc_ma20": -5.9332, "range": 11.7786, "run60": 84.0278, "v_v5": 9.1318, "vol": 23980.0}
        self.assertTrue(module._cross2022(c3374))
        self.assertFalse(module._cross2022({**c3374, "v_v5": 9.3}))
        # 台灣大：即將突破惡(紅) 最高比月線低 1.79%（原本門檻 -1.6%）
        b3045 = {"below_cnt20": 2, "body": 1.1765, "c_m5_prev": -2.9568, "c_ma20": -1.7891, "c_ma240": 13.7211, "chg": 0.7812, "chg_3": 0.3774, "close_pos": 1.0, "dd60": -5.4945,
                 "h_ma20": -1.7891, "l_ma20": -4.4537, "l_ma5": -3.9786, "l_pl": -1.1811, "lshadow": 1.5625, "ma20_ma60": 6.8755, "ma5_slope": -0.9098, "vma5": 10650.0}
        self.assertTrue(module._breakred(b3045))
        self.assertFalse(module._breakred({**b3045, "h_ma20": -1.9}))
        # 晉泰：三紅劍 5/10/20 日線糾結 6.02%（原本門檻 5.8%）
        r6221 = {"c_ma20": 15.4048, "c_ma240": 59.0184, "c_ma5": 8.852, "chg_max4": 6.5246, "chg_prev": 3.375, "close_pos": 0.777, "consec_red": 4, "dd60": -3.4103,
                 "ma60_ma120": 14.0113, "run20": 42.0313, "spread3": 6.02, "ushadow": 3.7485, "vol": 16303.0, "z_min5": 0.328}
        self.assertTrue(module._red3(r6221))
        self.assertFalse(module._red3({**r6221, "spread3": 6.5}))
        # 廣寰科：黑飛舞 905 今天量 8805 張（原本門檻 8420）
        w3287 = {"below_cnt20": 0, "body": -5.0505, "bw_min10": 45.6837, "hiago120": 1, "hup_max20": 13.0197, "l_ma5": -2.0, "ma60_ma120": 19.2655, "prev_black": True,
                 "vol": 8805.0, "vol_prev": 7147.0}
        self.assertTrue(module._bfw905(w3287))
        self.assertFalse(module._bfw905({**w3287, "vol": 9000.0}))

    def test_version_14_rules_from_zhuang_1113(self) -> None:
        """第十四版（老師 11/13 名單）：穿惡最高過月線 0.96%、量 1340 張；黑飛舞 2021 昨收在 5 日線上 0.4%、長黑 9.5%、最窄帶寬 4.3%；
        黑飛舞 905 近 20 天最多 1 天在月線下；黑飛舞(股期) 60 天高低差 18.8%；極限黑龍月線 5 天內最多下彎 0.45%（用 11/13 收盤的真實特徵）。"""
        self.assertGreaterEqual(module.RULES_VERSION, 14)
        # 上海商銀：最高只過月線 0.968%（原本門檻 1.0%）
        c5876 = {"bw": 9.8443, "c_ma120": 16.1985, "c_ma20": 0.4042, "c_ma240": 24.682, "c_ma5": 2.6134, "c_ma60": 8.4704, "dd60": -5.4867, "h_ma20": 0.9683,
                 "hiago60": 13, "ma60_slope": 0.3755, "ma60_slope5": 1.5924, "pc_ma20": -0.9416, "range": 3.4221, "run60": 34.8449, "v_v5": 0.6994, "vol": 4560.0}
        self.assertTrue(module._cross2022(c5876))
        self.assertFalse(module._cross2022({**c5876, "h_ma20": 0.9}))
        # 達發：老師 13:00 那時量 1346 張（原本門檻 1380）；11/04 上品 1114 張照舊不算
        c6526 = {"bw": 28.1429, "c_ma120": 12.1884, "c_ma20": 2.0449, "c_ma240": 29.2437, "c_ma5": 7.3254, "c_ma60": 6.9156, "dd60": -14.5763, "h_ma20": 2.0449,
                 "hiago60": 26, "ma60_slope": 0.3453, "ma60_slope5": 1.0047, "pc_ma20": -7.4211, "range": 5.0872, "run60": 57.754, "v_v5": 1.2642, "vol": 1346.0}
        self.assertTrue(module._cross2022(c6526))
        self.assertFalse(module._cross2022({**c6526, "vol": 1114.0}))
        # 濱川：黑飛舞 2021 今天長黑 9.49%（原本只收 5.5% 以內）；跌更多的不算
        w1569 = {"above5_cnt3": 3, "body": -9.4884, "bw": 35.5966, "bw_min10": 31.013, "c_m5_prev": 9.743, "dd120": -10.7339, "h_gt_ph": False, "h_ma20": 20.6713,
                 "hiago60": 1, "hup_max20": 5.7063, "l_ma10": 6.6418, "newhi_cnt3": 2, "prev_black": True, "ret3": 2.4211, "run20": 50.3448, "v_pv": 0.594, "vol_prev": 23855.0}
        self.assertTrue(module._bfw2021(w1569))
        self.assertFalse(module._bfw2021({**w1569, "body": -9.8}))
        # 華航：昨收只在 5 日線上 1.74%（原本 2.2%）、近 10 天最窄帶寬 4.35%（原本 6.3%）
        w2610 = {"above5_cnt3": 3, "body": 0.8696, "bw": 19.8776, "bw_min10": 4.3451, "c_m5_prev": 1.7403, "dd120": -6.2626, "h_gt_ph": False, "h_ma20": 9.8641,
                 "hiago60": 1, "hup_max20": 4.6939, "l_ma10": 3.0857, "newhi_cnt3": 2, "prev_black": True, "ret3": 1.7544, "run20": 17.7057, "v_pv": 0.7026, "vol_prev": 56890.0}
        self.assertTrue(module._bfw2021(w2610))
        self.assertFalse(module._bfw2021({**w2610, "bw_min10": 4.0}))
        # 邁達特：昨收只在 5 日線上 0.44%
        w6112 = {"above5_cnt3": 3, "body": 3.5461, "bw": 28.7832, "bw_min10": 14.4698, "c_m5_prev": 0.4383, "dd120": -8.0315, "h_gt_ph": False, "h_ma20": 17.1291,
                 "hiago60": 1, "hup_max20": 14.0947, "l_ma10": 5.1131, "newhi_cnt3": 2, "prev_black": True, "ret3": 2.4561, "run20": 47.8463, "v_pv": 0.6965, "vol_prev": 24578.0}
        self.assertTrue(module._bfw2021(w6112))
        self.assertFalse(module._bfw2021({**w6112, "c_m5_prev": 0.2}))
        # 達航科技：黑飛舞 905 近 20 天有 1 天收在月線下（原本一天都不行）；2 天的不算
        w4577 = {"below_cnt20": 1, "body": 1.4706, "bw_min10": 46.9928, "hiago120": 1, "hup_max20": 12.8436, "l_ma5": 2.8727, "ma60_ma120": 3.8484, "prev_black": True,
                 "vol": 4774.0, "vol_prev": 7713.0}
        self.assertTrue(module._bfw905(w4577))
        self.assertFalse(module._bfw905({**w4577, "below_cnt20": 2}))
        # 華航：黑飛舞(股期) 60 天高低差 18.89%（原本門檻 40.5%）
        f2610 = {"below_cnt10": 0, "bigred_cnt3": 1, "c_ma60": 12.5849, "chg_prev": -2.9787, "futures": True, "h_ph": -1.4831, "hup_max20": 4.6939, "newhi_cnt3": 2,
                 "ret3_min": -2.9787, "run60": 18.8917, "v_v20": 1.099, "v_v5": 0.5449, "vma5": 71196.8}
        self.assertTrue(module._bfwfut(f2610))
        self.assertFalse(module._bfwfut({**f2610, "run60": 15.0}))
        # 泰鼎-KY：極限黑龍月線 5 天內小彎 0.43%（原本要往上 0.1%）；彎更多的不算
        x4927 = {"black": True, "c_m5_prev": 9.5659, "c_ma60": 23.2046, "chg": -1.5437, "close_pos": 0.1389, "hiago20": 1, "l_ma5": 1.2204, "lshadow": 1.7153,
                 "ma20_ma60": 14.5814, "ma20_slope5": -0.429, "ma5_slope": 4.7172, "range": 12.3499, "vol": 25488.0}
        self.assertTrue(module._xdragon(x4927))
        self.assertFalse(module._xdragon({**x4927, "ma20_slope5": -0.6}))

    def test_version_10_rules_from_zhuang_1022(self) -> None:
        """第十版（老師 10/22 名單）：穿惡量比 9.1 倍、極限黑龍跌停鎖死放寬＋季線 2.7%、黑飛舞 2021 離 120 日高點 18.7%、突破惡紅年線 8%（用 10/22 收盤的真實特徵）。"""
        self.assertGreaterEqual(module.RULES_VERSION, 10)
        # 麗臺：量是 5 日均量的 9.009 倍（原本 9 倍）→ 老師 15:00 有列
        cross = {"bw": 16.6697, "c_ma120": 13.3855, "c_ma20": 8.5534, "c_ma240": 34.611, "c_ma5": 10.5239, "c_ma60": 7.771, "dd60": -10.5116, "h_ma20": 8.5534,
                 "hiago60": 32, "ma60_slope": 0.3222, "ma60_slope5": 0.62, "pc_ma20": -1.0293, "range": 8.2286, "run60": 59.4955, "v_v5": 9.0091, "vol": 10337.0}
        self.assertTrue(module._cross2022(cross))
        self.assertFalse(module._cross2022({**cross, "v_v5": 9.5}))
        # 詠昇：跌 9.81%、收在最低 0.5%（沒鎖死）→ 老師 13:45 有列；沒收在最低的大跌不算
        xd = {"black": True, "c_m5_prev": 19.8613, "c_ma60": 27.4391, "chg": -9.814, "close_pos": 0.0052, "hiago20": 0, "l_ma5": 2.6124, "lshadow": 0.1033,
              "ma20_ma60": 6.0386, "ma20_slope5": 5.6275, "ma5_slope": 5.2254, "range": 19.8347, "vol": 4481.0}
        self.assertTrue(module._xdragon(xd))
        self.assertFalse(module._xdragon({**xd, "close_pos": 0.2}))
        # 緯創：收盤只比季線高 2.786%（原本 4.2%）→ 老師有列
        xd2 = {"black": True, "c_m5_prev": 5.6911, "c_ma60": 2.786, "chg": -2.5641, "close_pos": 0.0526, "hiago20": 1, "l_ma5": 1.1746, "lshadow": 0.2564,
               "ma20_ma60": 0.6357, "ma20_slope5": 0.3101, "ma5_slope": 1.5176, "range": 4.8718, "vol": 35943.0}
        self.assertTrue(module._xdragon(xd2))
        self.assertFalse(module._xdragon({**xd2, "c_ma60": 2.0}))
        # 力致：離 120 日高點 18.59%（原本 15.9%）→ 老師 13:45 有列
        bf = {"above5_cnt3": 3, "body": -2.8391, "bw": 28.8839, "bw_min10": 12.4332, "c_m5_prev": 4.6076, "dd120": -18.5903, "h_gt_ph": False, "h_ma20": 19.2978,
              "hiago60": 1, "hup_max20": 9.5161, "l_ma10": 3.0392, "newhi_cnt3": 2, "prev_black": True, "ret3": 6.3291, "run20": 34.8465, "v_pv": 0.5563, "vol_prev": 5961.0}
        self.assertTrue(module._bfw2021(bf))
        self.assertFalse(module._bfw2021({**bf, "dd120": -25.0}))
        # 突破惡紅：收盤比年線高 5.28%（10/22 的 2607 老師沒列）→ 擋掉
        br = {"below_cnt20": 2, "body": 0.7233, "c_m5_prev": -2.4904, "c_ma20": 0.3784, "c_ma240": 5.2814, "chg": 0.1799, "chg_3": -2.5641, "close_pos": 0.8571, "dd60": -6.8562,
              "h_ma20": 0.5587, "l_ma20": -0.7028, "l_ma5": -2.5813, "l_pl": -0.7207, "ma20_ma60": 5.6902, "ma5_slope": -0.8067, "vma5": 899.2, "lshadow": 0.5}
        self.assertFalse(module._breakred(br))
        self.assertTrue(module._breakred({**br, "c_ma240": 12.0}))

    def test_short_history_is_skipped(self) -> None:
        o, h, l, c, v = columns(uptrend(100))
        self.assertIsNone(module.compute_features(o, h, l, c, v))

    def test_three_day_dragon_needs_launch_two_days_ago(self) -> None:
        """三日飛龍（第三版）：兩天前漲 4.5% 以上創 60 日新高，之後兩天整理。"""
        history = uptrend()
        last = history[-1][3]

        def days_after(launch: float) -> list[tuple[float, float, float, float, int]]:
            a = last * (1 + launch)
            b = a * 0.99
            c = b * 1.005
            return [(last, a * 1.005, last * 0.998, a, 6000), (a, a * 1.0, b * 0.995, b, 3000), (b, c * 1.004, b * 0.997, c, 2500)]

        o, h, l, c, v = columns(history + days_after(0.06))
        features = module.compute_features(o, h, l, c, v)
        self.assertTrue(features["nh60_2"])
        self.assertGreaterEqual(features["launch_chg"], 4.5)
        self.assertIn("fly3", module.evaluate(features))
        o, h, l, c, v = columns(history + days_after(0.05))   # 漲 5% 也算
        self.assertIn("fly3", module.evaluate(module.compute_features(o, h, l, c, v)))
        o, h, l, c, v = columns(history + days_after(0.04))   # 兩天前只漲 4%：第三版不算發動
        self.assertNotIn("fly3", module.evaluate(module.compute_features(o, h, l, c, v)))


class SlotTests(unittest.TestCase):
    def at(self, hhmmss: str) -> datetime:
        hour, minute, second = (int(x) for x in hhmmss.split(":"))
        return datetime(2026, 10, 7, hour, minute, second, tzinfo=TW)

    def test_due_slots_window(self) -> None:
        self.assertEqual(module.ALL_SLOTS, ["12:00", "13:00", "13:20", "13:45", "15:00"])
        self.assertEqual(module.due_slots(self.at("11:59:50"), set()), [])
        self.assertEqual(module.due_slots(self.at("12:00:10"), set()), ["12:00"])
        self.assertEqual(module.due_slots(self.at("12:00:20"), {"12:00"}), [])
        # 盤中時間點過了 8 分鐘不補（報價已經是後來的）
        self.assertEqual(module.due_slots(self.at("12:09:00"), set()), [])
        self.assertEqual(module.due_slots(self.at("13:00:05"), {"12:00"}), ["13:00"])
        self.assertEqual(module.due_slots(self.at("13:20:30"), {"12:00", "13:00"}), ["13:20"])
        # 收盤後的時間點用最後報價，晚一點也補
        self.assertEqual(module.due_slots(self.at("16:00:00"), set()), ["13:45", "15:00"])

    def test_every_logic_runs_at_zhuang_time_points(self) -> None:
        """2026-10-13 使用者：時間點跟老師一樣——波段（穿山鱷龍、飛龍戰法）13:00／15:00，
        隔日沖（黑龍短沖含 R劍、黑飛舞家族）12:00／13:20／13:45（10/08～10/13 曾經各提早 10 分鐘）。"""
        teacher = [logic for logic in module.LOGICS if not logic.get("own")]
        self.assertEqual(len(teacher), 15)
        self.assertEqual(len(module.LOGICS), 17)   # ＋ 2026-12-18 自選條件（月線攻防 多／空）
        swing = {logic["key"] for logic in teacher if logic["kind"] == "波段"}
        self.assertEqual(swing, {"cross2022", "breakred", "crossconv", "fly3", "flyburst", "flybreak", "red3"})
        for logic in teacher:
            self.assertTrue(logic["desc"] and logic["calibration"])
            self.assertEqual(logic["times"], ["13:00", "15:00"] if logic["kind"] == "波段" else ["12:00", "13:20", "13:45"])
        # 自選條件：不是老師的，沒有「對答案」數字、改用回測說明；時間點跟波段一樣；聖杯是自己的那一組
        own = [logic for logic in module.LOGICS if logic.get("own")]
        self.assertEqual({logic["key"]: logic["side"] for logic in own}, {"ma20pbred": "long", "ma20bkblack": "short"})
        self.assertEqual(module.OWN_KEYS, ["ma20pbred", "ma20bkblack"])
        for logic in own:
            self.assertIsNone(logic["calibration"])
            self.assertTrue(logic["desc"] and logic["bt"])
            self.assertEqual(logic["times"], ["13:00", "15:00"])
            self.assertEqual(logic["saintId"], 901)
            self.assertNotIn(logic["saintId"], {s["id"] for s in module.SAINTS if s["id"] != 901})
        self.assertIn(901, {s["id"] for s in module.SAINTS})


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._history_cache.update({"key": None, "bars": None, "universe": None, "shares": None, "scores": None})
        self.history = uptrend()
        days = []
        cursor = datetime(2026, 4, 1)
        while len(days) < len(self.history):
            if module.is_trading_day(cursor.date()):
                days.append(cursor.date().isoformat())
            cursor += timedelta(days=1)
        self.days = days
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, ?, ?)",
                                   [("2368", "金像電", "TSE", "x"), ("0050", "元大台灣50", "TSE", "x")])
            rows = [("2368", f"{d}T00:00:00+00:00", *bar) for d, bar in zip(days, self.history)]
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_intraday_slot_uses_live_quote_as_today_bar(self) -> None:
        today = datetime.fromisoformat(self.days[-1]) + timedelta(days=1)
        while not module.is_trading_day(today.date()):
            today += timedelta(days=1)
        o, h, l, c, v = r_sword_today(self.history[-1][3])
        requested = []

        def fetcher(url: str):
            requested.append(url)
            return {"msgArray": [{"c": "2368", "o": f"{o:.2f}", "h": f"{h:.2f}", "l": f"{l:.2f}", "z": f"{c:.2f}", "v": str(v),
                                  "y": f"{self.history[-1][3]:.2f}", "d": today.strftime("%Y%m%d"), "t": "11:30:05"}]}

        # 均線分數用前一交易日收盤那一版（黑龍表 score2）：昨天 13 分、前天 7 分 → 名單上是 13
        with database.get_connection() as connection:
            heilong_backtest._schema(connection)
            insert = "INSERT INTO heilong_daily (trade_date, stock_code, open, high, low, close, volume, score2) VALUES (?, ?, 1, 1, 1, 1, 1, ?)"
            connection.executemany(insert, [(self.days[-1], "2368", 13), (self.days[-2], "2368", 7)])
        now = today.replace(hour=12, minute=0, second=10, tzinfo=TW)
        result = module.run_slot("12:00", now=now, fetcher=fetcher)
        self.assertEqual(result["counts"]["rsword"], 1)
        self.assertIn("tse_2368.tw", requested[0])
        self.assertNotIn("0050", requested[0])   # ETF 不算
        payload = module.day_payload(today.date().isoformat())
        run = payload["runs"]["rsword"]["12:00"]
        self.assertEqual(run["n"], 1)
        self.assertEqual(run["stocks"][0]["c"], "2368")
        self.assertEqual(run["stocks"][0]["n"], "金像電")
        self.assertEqual(run["stocks"][0]["m"], 13)
        self.assertEqual(run["source"], "mis")
        self.assertEqual(payload["closeSlot"], "收盤")
        self.assertEqual(len(payload["logics"]), 17)
        by_key = {logic["key"]: logic for logic in payload["logics"]}
        self.assertTrue(by_key["ma20pbred"]["own"] and by_key["ma20pbred"]["bt"])   # 自選條件的標記、回測說明有給頁面
        self.assertNotIn("own", by_key["rsword"])

    def test_trading_day_morning_opens_on_today_with_next_slot(self) -> None:
        """2026-10-08 使用者：早上打開停在昨天。交易日預設看今天（還沒有名單），告訴頁面下一輪幾點。"""
        module._save(self.days[-1], module.CLOSE_SLOT, {"rsword": []}, "official")
        morning = datetime(2026, 10, 8, 9, 30, tzinfo=TW)
        with patch.object(module, "_now", return_value=morning):
            payload = module.day_payload()
            self.assertEqual(payload["date"], "2026-10-08")
            self.assertEqual(payload["dates"][0], "2026-10-08")
            self.assertIn(self.days[-1], payload["dates"])
            self.assertEqual(payload["runs"], {})
            self.assertEqual(payload["nextSlot"], "12:00")
            self.assertIsNone(module.day_payload(self.days[-1])["nextSlot"])   # 看往日不給下一輪
        with patch.object(module, "_now", return_value=datetime(2026, 10, 11, 10, 0, tzinfo=TW)):   # 星期日：照舊看最近有資料那天
            self.assertEqual(module.day_payload()["date"], self.days[-1])
        self.assertEqual(module._next_slot(datetime(2026, 10, 8, 13, 20, tzinfo=TW)), "13:45")
        self.assertEqual(module._next_slot(datetime(2026, 10, 8, 14, 0, tzinfo=TW)), "15:00")
        self.assertEqual(module._next_slot(datetime(2026, 10, 8, 15, 0, tzinfo=TW)), "收盤")

    def test_payload_hides_runs_from_old_time_points(self) -> None:
        day = self.days[-1]
        module._save(day, "13:10", {"rsword": [{"c": "2368"}]}, "mis")    # 改時間點以前的盤中輪次（10/08～10/13 提早 10 分鐘那時候）
        module._save(day, "13:20", {"rsword": []}, "mis")
        self.assertEqual(set(module.day_payload(day)["runs"]["rsword"]), {"13:20"})

    def test_recompute_also_redoes_older_saved_close_lists(self) -> None:
        """條件改版：存著的「收盤」名單（就算超過回推天數）全部用新條件重算。"""
        old = self.days[-30]
        module._save(old, module.CLOSE_SLOT, {"rsword": [{"c": "9999"}]}, "official")
        with patch.object(module, "_day_complete", return_value=True):
            module.backfill_close(1, today=datetime.fromisoformat(self.days[-1]).date())
            self.assertEqual(module.day_payload(old)["runs"]["rsword"]["收盤"]["n"], 1)      # 沒要重算就不動
            result = module.backfill_close(1, today=datetime.fromisoformat(self.days[-1]).date(), recompute=True)
        self.assertIn(old, result["filled"])
        self.assertEqual(module.day_payload(old)["runs"]["rsword"]["收盤"]["n"], 0)

    def test_close_waits_for_complete_official_bars(self) -> None:
        self.assertIn("skipped", module.run_close(self.days[-1]))
        result = module.run_close(self.days[-1], force=True)
        self.assertEqual(result["stocks"], 1)
        payload = module.day_payload(self.days[-1])
        self.assertEqual(set(payload["runs"]), {logic["key"] for logic in module.LOGICS})
        self.assertIn(self.days[-1], payload["dates"])


class OwnLogicTests(unittest.TestCase):
    """2026-12-18 自選條件（月線攻防，多／空）：跟老師的 15 個邏輯並排跑，名單另外存、改版只重算自己的。股票代號都是假的（91xx）。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._history_cache.update({"key": None, "bars": None, "universe": None, "shares": None, "scores": None})
        self.long = trend_then_turn(+1)     # 9101：回測月線後長紅站回（多）
        self.short = trend_then_turn(-1)    # 9102：反彈月線後長黑跌回（空）
        n = len(self.long[3])
        days, cursor = [], datetime(2026, 4, 1)
        while len(days) < n:
            if module.is_trading_day(cursor.date()):
                days.append(cursor.date().isoformat())
            cursor += timedelta(days=1)
        self.days = days
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, ?, ?)",
                                   [("9101", "假多方", "TSE", "x"), ("9102", "假空方", "OTC", "x")])
            for code, cols in (("9101", self.long), ("9102", self.short)):
                o, h, l, c, v = cols
                connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                       [(code, f"{d}T00:00:00+00:00", o[k], h[k], l[k], c[k], v[k]) for k, d in enumerate(days)])

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_close_run_lists_each_side_once(self) -> None:
        result = module.run_close(self.days[-1], force=True)
        self.assertEqual(result["counts"]["ma20pbred"], 1)
        self.assertEqual(result["counts"]["ma20bkblack"], 1)
        runs = module.day_payload(self.days[-1])["runs"]
        self.assertEqual([x["c"] for x in runs["ma20pbred"]["收盤"]["stocks"]], ["9101"])
        self.assertEqual([x["c"] for x in runs["ma20bkblack"]["收盤"]["stocks"]], ["9102"])
        self.assertEqual(runs["ma20pbred"]["收盤"]["source"], "official")
        # 前一天（還在回檔、沒有長紅）兩邊都沒有
        module.run_close(self.days[-2], force=True)
        runs = module.day_payload(self.days[-2])["runs"]
        self.assertEqual(runs["ma20pbred"]["收盤"]["n"], 0)
        self.assertEqual(runs["ma20bkblack"]["收盤"]["n"], 0)

    def test_intraday_slot_uses_live_price_as_provisional_close(self) -> None:
        """盤中：用現價當暫定收盤。最後一根拿掉（只留到前一天），改用 MIS 的即時報價組出同樣的長紅／長黑 → 13:00 就有名單；
        現價只漲 1%（還不是長紅）就沒有。"""
        today = datetime.fromisoformat(self.days[-1])
        o_l, h_l, l_l, c_l, v_l = (col[-1] for col in self.long)
        o_s, h_s, l_s, c_s, v_s = (col[-1] for col in self.short)
        with database.get_connection() as connection:
            connection.execute("DELETE FROM bars_1d WHERE substr(bar_time, 1, 10) = ?", (self.days[-1],))
        module._history_cache.update({"key": None, "bars": None, "universe": None, "shares": None, "scores": None})

        def fetcher_for(price_long: float, price_short: float):
            def fetcher(url: str):
                rows = []
                if "9101" in url:
                    rows.append({"c": "9101", "o": f"{o_l:.2f}", "h": f"{max(h_l, price_long):.2f}", "l": f"{min(l_l, price_long):.2f}", "z": f"{price_long:.2f}",
                                 "v": str(int(v_l[-1] if isinstance(v_l, list) else v_l)), "y": f"{self.long[3][-2]:.2f}", "d": today.strftime("%Y%m%d"), "t": "13:00:05"})
                if "9102" in url:
                    rows.append({"c": "9102", "o": f"{o_s:.2f}", "h": f"{max(h_s, price_short):.2f}", "l": f"{min(l_s, price_short):.2f}", "z": f"{price_short:.2f}",
                                 "v": str(int(v_s)), "y": f"{self.short[3][-2]:.2f}", "d": today.strftime("%Y%m%d"), "t": "13:00:05"})
                return {"msgArray": rows}
            return fetcher

        now = today.replace(hour=13, minute=0, second=10, tzinfo=TW)
        with patch.object(module, "fetch_live_bars", wraps=module.fetch_live_bars):
            result = module.run_slot("13:00", now=now, fetcher=fetcher_for(c_l, c_s))
        self.assertEqual((result["counts"]["ma20pbred"], result["counts"]["ma20bkblack"]), (1, 1))
        payload = module.day_payload(self.days[-1])
        self.assertEqual(payload["runs"]["ma20pbred"]["13:00"]["source"], "mis")
        self.assertEqual(payload["runs"]["ma20pbred"]["13:00"]["stocks"][0]["c"], "9101")
        self.assertEqual(payload["runs"]["ma20bkblack"]["13:00"]["stocks"][0]["c"], "9102")
        # 現價不夠（多只比昨收高 1%、空只比昨收低 1%）：還不是長紅／長黑
        module._history_cache.update({"key": None, "bars": None, "universe": None, "shares": None, "scores": None})
        weak = module.run_slot("13:00", now=now, fetcher=fetcher_for(self.long[3][-2] * 1.01, self.short[3][-2] * 0.99))
        self.assertEqual((weak["counts"]["ma20pbred"], weak["counts"]["ma20bkblack"]), (0, 0))

    def test_backfill_own_leaves_teacher_lists_alone(self) -> None:
        """自選條件第一次上線：只補自己的名單；老師那 15 個存著的名單（就算裡面是別的東西）一個字都不動。"""
        day = self.days[-1]
        module._save(day, module.CLOSE_SLOT, {"rsword": [{"c": "9999"}]}, "official")
        with patch.object(module, "_day_complete", return_value=True):
            result = module.backfill_own(2, today=datetime.fromisoformat(day).date() + timedelta(days=1))
        self.assertEqual(result["logics"], ["ma20pbred", "ma20bkblack"])
        self.assertTrue(result["filled"])
        runs = module.day_payload(day)["runs"]
        self.assertEqual(runs["rsword"]["收盤"]["stocks"], [{"c": "9999"}])
        self.assertEqual(runs["ma20pbred"]["收盤"]["n"], 1)
        self.assertEqual(runs["ma20bkblack"]["收盤"]["n"], 1)
        self.assertNotIn("cross2022", runs)    # 沒有順便算別的邏輯

    def test_run_close_only_given_logics(self) -> None:
        module.run_close(self.days[-1], force=True, logic_keys=["ma20pbred"])
        runs = module.day_payload(self.days[-1])["runs"]
        self.assertEqual(set(runs), {"ma20pbred"})
        self.assertEqual(module.run_close(self.days[-1], force=True, logic_keys=["不存在"])["counts"], {})

    def test_teacher_features_unchanged_by_own_features(self) -> None:
        """自選條件的特徵放在 rt 底下，老師邏輯用的特徵（含同名的 c_ma20、body、consec_red）照舊。"""
        o, h, l, c, v = self.long
        f = module.compute_features(o, h, l, c, v)
        self.assertIsNotNone(f["rt"])
        for key in ("c_ma20", "pc_ma20", "body", "consec_red", "ma20_slope5"):
            self.assertAlmostEqual(f[key], f["rt"][key], places=9, msg=key)   # 兩邊算法一樣、數字也一樣
        self.assertNotIn("rt", {k for k in f if k != "rt"})
        # 成交值太小：rt 是 None，兩個自選邏輯都不中
        thin = [1.0] * len(v)
        thin[-1] = v[-1]
        f2 = module.compute_features(o, h, l, c, thin)
        self.assertIsNone(f2["rt"])
        self.assertEqual(module.evaluate(f2, ["ma20pbred", "ma20bkblack"]), [])
        self.assertEqual(module.evaluate(f, ["ma20pbred", "ma20bkblack"]), ["ma20pbred"])


if __name__ == "__main__":
    unittest.main()
