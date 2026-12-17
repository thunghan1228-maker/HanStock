"""營收卡／營收獵股的算法：序列合併（觀測站優先、FinMind 補缺月、單位千元／元）、年增、連續成長、轉正月份、下月低標、
今年累計、單季利益率、營收分數、同族群年增中位數。"""

from __future__ import annotations

import unittest

import revenue_metrics as rm

# 正式站 /api/revenue-chart 2026-12-17 的月營收（億）：4916 事欣科、7717 萊德光電-KY
REV_4916 = [2.98, 3.75, 3.47, 2.98, 2.67, 2.87, 3.29, 2.65, 2.84, 2.34, 2.93, 2.76, 2.5, 3.32, 2.83, 2.2, 2.78, 2.27, 3.02, 3.5, 3.3,
            3.54, 4.03, 3.03, 3.52, 4.03, 4.25, 4.5, 5.02, 5.21, 5.53, 5.97, 7.02, 6.0]
REV_7717 = [0.34, 0.74, 0.64, 0.63, 0.41, 0.63, 0.65, 0.67, 0.52, 0.59, 0.57, 0.65, 0.57, 0.82, 1.2, 0.91, 0.59, 0.8, 0.66, 0.59, 0.5,
            0.6, 0.75, 0.99, 0.77, 0.8, 0.95, 1.0, 1.39, 1.09, 1.23, 1.07, 1.34, 1.22]
START = "2024-02"


def months_from(start: str, values: list[float]) -> dict[str, float]:
    return {rm.ym_add(start, i): v for i, v in enumerate(values)}


def live_like(values: list[float], mops_months: int = 5) -> dict:
    """最近 mops_months 個月是觀測站（千元，帶去年同月），更早的是 FinMind（元）——跟正式站現在的資料一樣。"""
    yi = months_from(START, values)
    yms = sorted(yi)
    mops = [{"ym": ym, "rev": yi[ym] * 1e5, "last_year_rev": yi[rm.ym_add(ym, -12)] * 1e5, "prev_rev": yi[rm.ym_add(ym, -1)] * 1e5}
            for ym in yms[-mops_months:]]
    finmind = {ym: yi[ym] * 1e8 for ym in yms[:-mops_months]}
    return rm.build_series(mops, finmind)


class SeriesTests(unittest.TestCase):
    def test_ym_add(self) -> None:
        self.assertEqual((rm.ym_add("2026-01", -1), rm.ym_add("2025-12", 1), rm.ym_add("2026-11", -11), rm.ym_add("2026-03", -15)),
                         ("2025-12", "2026-01", "2025-12", "2024-12"))

    def test_mops_first_finmind_fills_units(self) -> None:
        mops = [{"ym": "2026-11", "rev": 600_000, "last_year_rev": 354_000, "prev_rev": 702_000, "note": "出貨增加"},
                {"ym": "2026-10", "rev": 702_000, "last_year_rev": 330_000}]
        finmind = {"2026-10": 999e6, "2026-09": 597e6, "2025-12": 403e6}     # 元
        chart = {"2026-09": 1.0, "2026-08": 553e6}
        s = rm.build_series(mops, finmind, chart)
        self.assertEqual(s["2026-10"]["rev"], 702_000)                       # 觀測站有的月份照觀測站
        self.assertEqual((s["2026-09"]["rev"], s["2026-09"]["src"]), (597_000, "finmind"))   # 元 ÷ 1000＝千元；先給的來源優先
        self.assertEqual(s["2026-08"]["rev"], 553_000)
        self.assertEqual((s["2025-11"]["rev"], s["2025-11"]["src"]), (354_000, "lastYear"))   # 觀測站的「去年同月」補去年的月份
        self.assertEqual(s["2025-12"]["rev"], 403_000)
        self.assertEqual(s["2026-11"]["note"], "出貨增加")
        self.assertEqual(rm.build_series([{"ym": "2026-1", "rev": 1}, {"ym": "2026-11", "rev": None}], {"bad": 1, "2026-02": None}), {})

    def test_mops_last_year_used_for_yoy_and_prev_for_mom(self) -> None:
        # 觀測站那列的去年同月（公司更正過）跟序列 12 個月前那個月不一樣：年增照觀測站那列
        s = rm.build_series([{"ym": "2026-11", "rev": 120, "last_year_rev": 100, "prev_rev": 150}], {"2025-11": 60e3, "2026-10": 100e3})
        self.assertEqual(rm.yoy_of(s, "2026-11"), 20.0)
        self.assertEqual(rm.mom_of(s, "2026-11"), -20.0)                     # 上月用同一列觀測站的 prev_rev（150），不是 FinMind 的 100
        s2 = rm.build_series([{"ym": "2026-11", "rev": 120}], {"2025-11": 60e3, "2026-10": 100e3})
        self.assertEqual((rm.yoy_of(s2, "2026-11"), rm.mom_of(s2, "2026-11")), (100.0, 20.0))   # 沒有就用序列


class MetricsTests(unittest.TestCase):
    def test_4916_streak_turn_next_low(self) -> None:
        """2025-08 年增為負、2025-09 起轉正到 2026-11：連續 15 個月；下月低標＝去年 12 月 4.03 億。"""
        s = live_like(REV_4916)
        m = rm.revenue_metrics(s)
        self.assertEqual((m["ym"], m["revYi"], m["streak"], m["turnYm"]), ("2026-11", 6.0, 15, "2025-09"))
        self.assertEqual(m["nextLow"], {"ym": "2026-12", "yi": 4.03})
        self.assertLess(rm.yoy_of(s, "2025-08"), 0)
        self.assertEqual([x["ym"] for x in m["y3"]], ["2026-09", "2026-10", "2026-11"])
        self.assertEqual([x["yoy"] for x in m["y3"]], [70.6, 112.7, 69.5])   # 用到小數第二位的億算（正式站用原始金額：70.3／112.4／69.4）
        self.assertEqual(m["yoy"], 69.5)
        self.assertEqual(m["mom"], -14.5)
        self.assertEqual([round(v, 1) for v in m["prev3"]], [80.6, 129.5, 83.1])
        # 今年累計：沒有觀測站累計欄位 → 1～11 月加總比去年同期
        this_year = sum(REV_4916[23:34])
        last_year = sum(REV_4916[11:22])
        self.assertEqual(m["cumYoy"], round((this_year / last_year - 1) * 100, 1))

    def test_cum_prefers_mops(self) -> None:
        s = live_like(REV_4916)
        s["2026-11"].update({"cum": 600_000.0, "cumLast": 400_000.0})
        self.assertEqual(rm.revenue_metrics(s)["cumYoy"], 50.0)
        s["2026-11"].update({"cumLast": -10.0})
        self.assertIsNone(rm.revenue_metrics(s)["cumYoy"])                  # 去年累計 ≤ 0 → null
        s2 = live_like(REV_4916)
        del s2["2026-03"]                                                    # 今年缺一個月：算不出累計
        self.assertIsNone(rm.cum_yoy_of(s2, "2026-11"))

    def test_7717_ky(self) -> None:
        """萊德光電-KY：2026-04 年增為負、2026-05 起轉正：連續 7 個月。"""
        m = rm.revenue_metrics(live_like(REV_7717))
        self.assertEqual((m["ym"], m["streak"], m["turnYm"], m["revYi"]), ("2026-11", 7, "2026-05", 1.22))
        self.assertEqual(m["nextLow"], {"ym": "2026-12", "yi": 0.75})

    def test_missing_month_breaks_streak(self) -> None:
        s = live_like(REV_4916)
        del s["2026-02"]
        m = rm.revenue_metrics(s)
        self.assertEqual((m["streak"], m["turnYm"]), (9, "2026-03"))
        self.assertEqual(rm.streak_of(s, "2026-01"), (5, "2025-09"))

    def test_this_month_not_growing(self) -> None:
        s = live_like(REV_4916[:-1] + [3.0])                                 # 11 月 3.0 億 < 去年 3.54 億
        m = rm.revenue_metrics(s)
        self.assertEqual((m["streak"], m["turnYm"]), (0, None))

    def test_negative_and_zero_base(self) -> None:
        mops = [{"ym": "2026-11", "rev": 500, "last_year_rev": -200}, {"ym": "2026-10", "rev": 400, "last_year_rev": 0},
                {"ym": "2026-09", "rev": 300, "last_year_rev": 100}]
        s = rm.build_series(mops)
        self.assertEqual((rm.yoy_of(s, "2026-11"), rm.yoy_of(s, "2026-10"), rm.yoy_of(s, "2026-09")), (None, None, 200.0))
        # 2026-12-17 規格 §1「當月營收 > 去年同月營收」照字面比：500 > −200、400 > 0 都算成長（年增照樣 null），跟前端補算一樣
        self.assertEqual(rm.streak_of(s, "2026-11"), (3, "2026-09"))
        self.assertEqual(rm.streak_of(s, "2026-09"), (1, "2026-09"))
        self.assertEqual(rm.streak_of(rm.build_series([{"ym": "2026-11", "rev": 0, "last_year_rev": 0}]), "2026-11"), (0, None))   # 0 不 > 0
        s["2025-12"] = {"rev": -5000.0, "ly": None, "prev": None, "cum": None, "cumLast": None, "note": None, "src": "finmind"}
        self.assertEqual(rm.next_low(s, "2026-11"), {"ym": "2026-12", "yi": -0.05})   # 去年下個月 ≤ 0 也照給（超過它連續成長就不斷）
        self.assertIsNone(rm.next_low(rm.build_series([{"ym": "2026-11", "rev": 5}]), "2026-11"))   # 沒有資料才 null
        self.assertIsNone(rm.mom_of(rm.build_series([{"ym": "2026-11", "rev": 5, "prev_rev": 0}]), "2026-11"))

    def test_december_january_boundary(self) -> None:
        """跨年：1 月的今年累計只算 1 月；12 月的下月低標＝明年 1 月要贏今年 1 月；連續成長跨年照數。"""
        yi = {rm.ym_add("2024-01", i): round(1.0 + 0.01 * i, 2) for i in range(12)}             # 2024：1.00～1.11 億
        yi.update({rm.ym_add("2025-01", i): round(1.1 + 0.02 * i, 2) for i in range(12)})       # 2025：1.10～1.32 億
        yi["2026-01"] = 1.5
        s = rm.build_series([], {ym: v * 1e8 for ym, v in yi.items()})
        jan = rm.revenue_metrics(s)
        self.assertEqual((jan["ym"], jan["yoy"], jan["cumYoy"]), ("2026-01", 36.4, 36.4))       # 1 月累計＝只有 1 月
        self.assertEqual((jan["streak"], jan["turnYm"]), (13, "2025-01"))                       # 2024-12 沒有去年同月：斷在那裡
        self.assertEqual(jan["nextLow"], {"ym": "2026-02", "yi": 1.12})
        self.assertEqual([x["ym"] for x in jan["y3"]], ["2025-11", "2025-12", "2026-01"])
        dec = rm.revenue_metrics(s, "2025-12")
        self.assertEqual(dec["nextLow"], {"ym": "2026-01", "yi": 1.1})                          # 明年 1 月要贏 2025 年 1 月
        cur, last = sum(yi[rm.ym_add("2025-01", i)] for i in range(12)), sum(yi[rm.ym_add("2024-01", i)] for i in range(12))
        self.assertEqual(dec["cumYoy"], round((cur / last - 1) * 100, 1))                       # 12 月累計＝1～12 月
        mops_jan = rm.build_series([{"ym": "2026-01", "rev": 150_000, "last_year_rev": 100_000, "cum_rev": 150_000, "cum_last": 100_000}])
        self.assertEqual(rm.cum_yoy_of(mops_jan, "2026-01"), 50.0)

    def test_new_listing_short_series(self) -> None:
        s = rm.build_series([{"ym": "2026-09", "rev": 100}, {"ym": "2026-10", "rev": 120}, {"ym": "2026-11", "rev": 90}])
        m = rm.revenue_metrics(s)
        self.assertEqual([x["yoy"] for x in m["y3"]], [None, None, None])
        self.assertEqual((m["yoy"], m["streak"], m["turnYm"], m["nextLow"], m["cumYoy"], m["mom"]), (None, 0, None, None, None, -25.0))
        self.assertEqual(rm.rev_score(m, None), (None, {"yoy": None, "streak": 0.0, "cum": None, "accel": None, "margin": None}))
        # 上市剛滿一年多：只有最新一個月有年增 → 用有的月份平均，前 3 個月沒有年增 → 加速不算
        one = rm.build_series([{"ym": "2026-11", "rev": 150, "last_year_rev": 100}, {"ym": "2026-10", "rev": 120}, {"ym": "2026-09", "rev": 110}])
        m1 = rm.revenue_metrics(one)
        self.assertEqual([x["ym"] for x in m1["y3"]], ["2026-09", "2026-10", "2026-11"])
        self.assertEqual(m1["nextLow"], None)
        score, parts = rm.rev_score(m1, None)
        self.assertEqual(parts, {"yoy": 0.83, "streak": 0.08, "cum": None, "accel": None, "margin": None})
        self.assertEqual(score, round((0.83 + 0.08) / 2 * 5, 1))
        self.assertIsNone(rm.revenue_metrics({}))


class ScoreTests(unittest.TestCase):
    def test_rev_score_all_parts(self) -> None:
        metrics = {"y3": [{"yoy": 30.0}, {"yoy": 36.0}, {"yoy": None}], "prev3": [20.0, 15.0, 10.0], "streak": 3, "cumYoy": 10.0}
        margins = {"om": 10.0, "omLY": 12.0, "gm": 30.0, "gmLY": 20.0}      # 有營益率就用營益率（毛利率變好不算）
        score, parts = rm.rev_score(metrics, margins)
        self.assertEqual(parts, {"yoy": 0.55, "streak": 0.25, "cum": 0.25, "accel": 0.95, "margin": 0.17})
        self.assertEqual(score, 2.2)                                         # (0.55+0.25+0.25+0.95+0.17) ÷ 5 × 5

    def test_accel_needs_all_three_previous_months(self) -> None:
        """規格「前 3 個月缺 → 不算這項」：前 3 個月的年增缺任何一個就不算加速（近 3 月不滿 3 個月照規格用有的平均）。"""
        margins = {"om": 10.0, "omLY": 12.0}
        for prev3 in ([20.0, None, 10.0], [10.0, None, None], [None, None, None], [20.0, 10.0], []):
            metrics = {"y3": [{"yoy": 30.0}, {"yoy": 36.0}, {"yoy": None}], "prev3": prev3, "streak": 3, "cumYoy": 10.0}
            score, parts = rm.rev_score(metrics, margins)
            self.assertEqual(parts, {"yoy": 0.55, "streak": 0.25, "cum": 0.25, "accel": None, "margin": 0.17}, prev3)
            self.assertEqual(score, 1.5)                                     # (0.55+0.25+0.25+0.17) ÷ 4 × 5

    def test_rev_score_clamps_and_gm_fallback(self) -> None:
        hot = {"y3": [{"yoy": 70.3}, {"yoy": 112.4}, {"yoy": 69.4}], "prev3": [128.9, 83.0, 70.3], "streak": 15, "cumYoy": 69.0}
        score, parts = rm.rev_score(hot, {"om": None, "omLY": 8.4, "gm": 22.0, "gmLY": 20.0})
        # 年增 84.03% ÷ 60、連續 15 ÷ 12、累計 69% ÷ 40 都封頂 1；加速 0.5 + (84.03 − 94.07) ÷ 40；沒有營益率改用毛利率 0.5 + 2 ÷ 6
        self.assertEqual(parts, {"yoy": 1.0, "streak": 1.0, "cum": 1.0, "accel": 0.25, "margin": 0.83})
        self.assertEqual(score, 4.1)
        cold = {"y3": [{"yoy": -40.0}], "prev3": [], "streak": 0, "cumYoy": -20.0}
        self.assertEqual(rm.rev_score(cold, {"om": 5.0, "omLY": 15.0}), (0.0, {"yoy": 0.0, "streak": 0.0, "cum": 0.0, "accel": None, "margin": 0.0}))

    def test_financial_no_margins(self) -> None:
        """金融業：季報沒有營收、營業利益 → 三率全 null，營收分數不算獲利這項。"""
        singles = [{"season": "2026Q3", "gm": None, "margin": None}, {"season": "2025Q3", "gm": None, "margin": None}]
        self.assertEqual(rm.quarter_margins(singles), rm.EMPTY_MARGINS)
        self.assertEqual(rm.quarter_margins(None), rm.EMPTY_MARGINS)
        metrics = {"y3": [{"yoy": 12.0}, {"yoy": 6.0}, {"yoy": 18.0}], "prev3": [], "streak": 6, "cumYoy": 20.0}
        score, parts = rm.rev_score(metrics, rm.quarter_margins(singles))
        self.assertEqual(parts, {"yoy": 0.2, "streak": 0.5, "cum": 0.5, "accel": None, "margin": None})
        self.assertEqual(score, round(1.2 / 3 * 5, 1))

    def test_quarter_margins(self) -> None:
        singles = [   # 新到舊；2026Q4 還沒有利益率（只有 EPS）
            {"season": "2026Q4", "gm": None, "margin": None}, {"season": "2026Q3", "gm": 22.0, "margin": 13.1},
            {"season": "2026Q2", "gm": 20.8, "margin": 10.8}, {"season": "2025Q3", "gm": None, "margin": 8.4},
        ]
        self.assertEqual(rm.quarter_margins(singles),
                         {"season": "2026Q3", "seasonLY": "2025Q3", "gm": 22.0, "gmLY": None, "om": 13.1, "omLY": 8.4})
        self.assertEqual(rm.quarter_margins([{"season": "2026Q1", "gm": 30.0, "margin": None}]),
                         {"season": "2026Q1", "seasonLY": "2025Q1", "gm": 30.0, "gmLY": None, "om": None, "omLY": None})

    def test_ma_pct(self) -> None:
        self.assertEqual((rm.ma_pct(113.0, 100.0), rm.ma_pct(90.0, 100.0)), (13.0, -10.0))
        self.assertIsNone(rm.ma_pct(None, 100.0))
        self.assertIsNone(rm.ma_pct(10.0, 0))


class GroupTests(unittest.TestCase):
    def test_group_medians(self) -> None:
        items = [
            ("A", "PCB", "電子零組件業", "2026-11", 10.0), ("B", "PCB", "電子零組件業", "2026-11", 30.0),
            ("C", "PCB", "電子零組件業", "2026-11", 50.0), ("D", "PCB", "電子零組件業", "2026-10", 99.0),   # 月份不一樣不算
            ("E", "PCB", "電子零組件業", "2026-11", None),                                                   # 沒有年增不算
            ("F", "", "電子零組件業", "2026-11", 0.0),                                                       # 沒有族群：同產業別全部
            ("G", "", "", "2026-11", 5.0),
        ]
        out = rm.group_medians(items)
        self.assertEqual(out["A"], (30.0, 3))
        self.assertEqual(out["E"], (30.0, 3))
        self.assertEqual(out["D"], (99.0, 1))
        self.assertEqual(out["F"], (20.0, 4))                                # 0、10、30、50 的中位數
        self.assertEqual(out["G"], (None, 0))


if __name__ == "__main__":
    unittest.main()
