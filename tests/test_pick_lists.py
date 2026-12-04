from __future__ import annotations

import unittest
from datetime import date, timedelta

import pick_lists as pl
import stock_models as sm


def weekdays(start: date, n: int) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def mk(closes: list[float], *, highs: list[float] | None = None, lows: list[float] | None = None, opens: list[float] | None = None,
       vols: list[float] | None = None, code: str = "1234", start: date = date(2026, 1, 5)) -> sm.StockSeries:
    """合成日K：沒給開盤＝收盤；沒給高低＝開收的大小；沒給量＝每天 1000 張。"""
    days = weekdays(start, len(closes))
    opens = opens or list(closes)
    highs = highs or [max(o, c) for o, c in zip(opens, closes)]
    lows = lows or [min(o, c) for o, c in zip(opens, closes)]
    vols = vols or [1000.0] * len(closes)
    return sm.StockSeries(code, list(zip(days, opens, highs, lows, closes, vols)), {}, set(days), [], {})


def idx_rows(closes: list[float], start: date = date(2026, 1, 5)) -> list[tuple[str, float]]:
    return list(zip(weekdays(start, len(closes)), closes))


class FeatureTests(unittest.TestCase):
    def test_tenkan_kijun_are_midpoints_of_highest_high_and_lowest_low(self) -> None:
        s = mk([100.0] * 30, highs=[110.0] * 29 + [130.0], lows=[90.0] * 30)
        f = pl.features(s)
        self.assertIsNone(f["tenkan"][7])
        self.assertEqual(f["tenkan"][8], 100.0)
        self.assertIsNone(f["kijun"][24])
        self.assertEqual(f["kijun"][25], 100.0)
        self.assertEqual(f["tenkan"][29], 110.0)      # (130 + 90) / 2
        self.assertEqual(f["kijun"][29], 110.0)

    def test_tenkan_window_is_9_bars_and_kijun_26(self) -> None:
        # 第 10 根有一根特別高的：轉換線到第 18 根還看得到它（10..18 共 9 根），第 19 根就看不到；樞紐線到第 35 根
        hi = pl.features(mk([100.0] * 40, highs=[110.0] * 10 + [150.0] + [110.0] * 29, lows=[90.0] * 40))
        self.assertEqual((hi["tenkan"][18], hi["tenkan"][19]), (120.0, 100.0))
        self.assertEqual((hi["kijun"][35], hi["kijun"][36]), (120.0, 100.0))
        lo = pl.features(mk([100.0] * 40, highs=[110.0] * 40, lows=[90.0] * 10 + [50.0] + [90.0] * 29))
        self.assertEqual((lo["tenkan"][18], lo["tenkan"][19]), (80.0, 100.0))
        self.assertEqual((lo["kijun"][35], lo["kijun"][36]), (80.0, 100.0))

    def test_dif_is_ema12_minus_ema26_seeded_with_first_close(self) -> None:
        f = pl.features(mk([100.0, 110.0, 110.0]))
        self.assertEqual(f["dif"][0], 0.0)
        self.assertAlmostEqual(f["dif"][1], 10 * (2 / 13 - 2 / 27), places=9)
        # 從 100 跳到 110 之後維持：n 天後 EMA = 100 + 10 × (1 − (1 − a)^n)
        self.assertAlmostEqual(f["dif"][2], 10 * ((1 - (11 / 13) ** 2) - (1 - (25 / 27) ** 2)), places=9)

    def test_vol_ratio_is_volume_over_own_20_day_average_including_today(self) -> None:
        f = pl.features(mk([100.0] * 21, vols=[1000.0] * 20 + [500.0]))
        self.assertIsNone(f["vol_ratio"][18])
        self.assertEqual(f["vol_ratio"][19], 1.0)
        self.assertAlmostEqual(f["vol_ratio"][20], 500 / 975, places=9)

    def test_vol_ratio_is_none_when_average_volume_is_zero(self) -> None:
        f = pl.features(mk([100.0] * 21, vols=[0.0] * 21))
        self.assertIsNone(f["vol_ratio"][20])

    def test_features_are_computed_once_per_series(self) -> None:
        s = mk([100.0] * 30)
        self.assertIs(pl.features(s), pl.features(s))

    def test_all_feature_lists_align_with_dates(self) -> None:
        s = mk([100.0] * 30)
        f = pl.features(s)
        self.assertEqual({k: len(v) for k, v in f.items()}, {"tenkan": 30, "kijun": 30, "dif": 30, "vol_ratio": 30})


class MarketTests(unittest.TestCase):
    def test_map_skips_first_19_days_and_needs_close_strictly_above_ma20(self) -> None:
        rows = idx_rows([100.0] * 20 + [101.0])
        got = pl.market_map(rows)
        self.assertEqual(sorted(got), [rows[19][0], rows[20][0]])
        self.assertIs(got[rows[19][0]], False)        # 收盤剛好等於月線：不算站上
        self.assertIs(got[rows[20][0]], True)

    def test_light_reports_close_ma20_gap_and_streak_above(self) -> None:
        rows = idx_rows([100.0] * 20 + [101.0, 102.0, 103.0])
        self.assertEqual(pl.market_light(rows, rows[-1][0]),
                         {"status": "ok", "date": rows[-1][0], "close": 103.0, "ma20": 100.3, "above": True, "gapPct": 2.69, "streak": 3})

    def test_light_below_ma20_counts_days_on_that_side(self) -> None:
        rows = idx_rows([100.0] * 20 + [105.0, 90.0, 90.0])
        got = pl.market_light(rows, rows[-1][0])
        self.assertEqual((got["above"], got["ma20"], got["gapPct"], got["streak"]), (False, 99.25, -9.32, 2))

    def test_light_describes_until_even_when_later_rows_exist(self) -> None:
        rows = idx_rows([100.0] * 20 + [105.0, 90.0, 90.0])
        got = pl.market_light(rows, rows[21][0])
        self.assertEqual((got["date"], got["close"], got["ma20"], got["streak"]), (rows[21][0], 90.0, 99.75, 1))

    def test_light_is_pending_when_until_has_no_index_row(self) -> None:
        rows = idx_rows([100.0] * 25)
        self.assertEqual(pl.market_light(rows, "2026-03-02"), {"status": "pending", "date": rows[-1][0]})

    def test_light_is_pending_before_20_index_days(self) -> None:
        rows = idx_rows([100.0] * 19)
        self.assertEqual(pl.market_light(rows, rows[-1][0])["status"], "pending")

    def test_light_is_pending_without_rows(self) -> None:
        self.assertEqual(pl.market_light([], "2026-03-02"), {"status": "pending", "date": None})

    def test_map_ignores_row_order(self) -> None:
        rows = idx_rows([100.0] * 20 + [101.0])
        self.assertEqual(pl.market_map(list(reversed(rows))), pl.market_map(rows))

    def test_rows_without_a_positive_close_are_ignored(self) -> None:
        rows = idx_rows([100.0] * 20 + [101.0])
        dirty = rows[:5] + [("2026-01-03", 0.0), ("2026-01-04", None)] + rows[5:]
        self.assertEqual(pl.market_map(dirty), pl.market_map(rows))


def long_base(*, gain: float = 30.0, quiet: tuple[float, float] = (400.0, 400.0), n: int = 80, scale: float = 1.0,
              highs_at: dict[int, float] | None = None, decline_first: bool = False) -> tuple[sm.StockSeries, int]:
    """做多條件全部符合的一檔：前面平盤 100，最後 20 根一路漲 gain%，最後兩天的量是 quiet（其他天 1000 張），屬於當天第 1 強的族群。
    highs_at＝把某幾根的最高價改掉（從最後一根往回數：0＝最後一根）；decline_first＝前面改成從 400 一路跌到 100（DIF 會是負的）。"""
    i = n - 1
    closes = [100.0] * (n - 20) + [100 + gain * k / 20 for k in range(1, 21)]
    if decline_first:
        closes = [400 - 300 * k / (n - 27) for k in range(n - 26)] + closes[n - 26:]
    closes = [c * scale for c in closes]
    highs = list(closes)
    for back, value in (highs_at or {}).items():
        highs[i - back] = value
    s = mk(closes, highs=highs, vols=[1000.0] * (n - 2) + list(quiet))
    s.hot_rank, s.hot_group = {s.dates[i]: 0}, {s.dates[i]: "測試族群"}
    return s, i


def short_base(*, n: int = 80, last: float = 95.0, lows_at: dict[int, float] | None = None) -> tuple[sm.StockSeries, int]:
    """做空條件全部符合的一檔：一路平盤 100（DIF 剛好 0），最後一天收 last：同一天跌破轉換線、樞紐線，DIF 翻負。"""
    i = n - 1
    closes = [100.0] * (n - 1) + [last]
    lows = list(closes)
    for back, value in (lows_at or {}).items():
        lows[i - back] = value
    return mk(closes, lows=lows), i


def short_dif_fixture(neg_days: int) -> tuple[sm.StockSeries, int]:
    """收盤平盤 100 之後連 neg_days 天收 99.9（DIF 連續 neg_days 天是負的）。
    每天的最低價都是 50，兩條線被壓在 75，收盤一直在線上；最後一天最高價 200 把兩條線拉到 125，才第一次跌破。"""
    n = 80
    closes = [100.0] * (n - neg_days) + [99.9] * neg_days
    return mk(closes, highs=[100.0] * (n - 1) + [200.0], lows=[50.0] * n), n - 1


class LongSignalTests(unittest.TestCase):
    def test_base_series_passes_and_explains_why(self) -> None:
        s, i = long_base()
        why = pl.long_signal(s, i, {s.dates[i]: True})
        self.assertAlmostEqual(why.pop("_sort"), 400 / 940, places=9)        # 今天的量比（排序用，越小越前面）
        self.assertEqual(why, {"group": "測試族群", "groupRank": 1, "gain20": 30.0, "volRatio": 0.43, "quietDays": 2,
                               "aboveTenkan": True, "tenkan": 124.0, "kijun": 115.0})

    def test_market_below_ma20_blocks_unless_told_not_to_look(self) -> None:
        s, i = long_base()
        self.assertIsNone(pl.long_signal(s, i, {s.dates[i]: False}))
        self.assertIsNotNone(pl.long_signal(s, i, {s.dates[i]: False}, need_market=False))

    def test_market_date_missing_blocks(self) -> None:
        s, i = long_base()
        self.assertIsNone(pl.long_signal(s, i, {}))

    def test_market_none_means_not_judged(self) -> None:
        s, i = long_base()
        self.assertIsNotNone(pl.long_signal(s, i, None))

    def test_needs_one_of_the_five_strongest_groups(self) -> None:
        s, i = long_base()
        s.hot_rank = {s.dates[i]: 4}
        self.assertEqual(pl.long_signal(s, i, None)["groupRank"], 5)
        s.hot_rank = {s.dates[i]: 5}
        self.assertIsNone(pl.long_signal(s, i, None))
        s.hot_rank = {}
        self.assertIsNone(pl.long_signal(s, i, None))

    def test_needs_20_day_gain_of_15_percent(self) -> None:
        self.assertIsNone(pl.long_signal(*long_base(gain=14.9), None))
        self.assertEqual(pl.long_signal(*long_base(gain=15.0), None)["gain20"], 15.0)

    def test_needs_quiet_volume_today_and_yesterday(self) -> None:
        # 昨天：700 ÷ ((19000 + 700) ÷ 20) = 0.711 → 不算量縮；680 → 0.691 算
        self.assertIsNone(pl.long_signal(*long_base(quiet=(700.0, 400.0)), None))
        self.assertIsNotNone(pl.long_signal(*long_base(quiet=(680.0, 400.0)), None))
        # 今天：昨天 400，今天 690 ÷ ((18000 + 400 + 690) ÷ 20) = 0.723 → 不算
        self.assertIsNone(pl.long_signal(*long_base(quiet=(400.0, 690.0)), None))

    def test_quiet_days_counts_the_whole_streak(self) -> None:
        s, i = long_base()
        s2 = mk(s.close, vols=[1000.0] * 77 + [400.0] * 3)
        s2.hot_rank, s2.hot_group = s.hot_rank, s.hot_group
        self.assertEqual(pl.long_signal(s2, i, None)["quietDays"], 3)

    def test_needs_close_above_kijun(self) -> None:
        # 9 根以前、26 根以內有一根最高價 200：樞紐線 (200 + 100) ÷ 2 = 150 > 收盤 130；轉換線不受影響
        self.assertIsNone(pl.long_signal(*long_base(highs_at={9: 200.0}), None))

    def test_below_tenkan_is_reported_but_not_required(self) -> None:
        # 最近 9 根裡有一根最高價 150：轉換線 (150 + 118) ÷ 2 = 134 > 收盤 130；樞紐線 125 還在收盤下面
        why = pl.long_signal(*long_base(highs_at={4: 150.0}), None)
        self.assertEqual((why["aboveTenkan"], why["tenkan"], why["kijun"]), (False, 134.0, 125.0))

    def test_needs_dif_above_zero(self) -> None:
        s, i = long_base(gain=15.0, decline_first=True)
        self.assertLess(pl.features(s)["dif"][i], 0)                          # 這個假資料的 DIF 真的是負的
        self.assertGreater(s.close[i], pl.features(s)["kijun"][i])            # 其他條件都還符合
        self.assertIsNone(pl.long_signal(s, i, None))

    def test_needs_price_of_at_least_10(self) -> None:
        s, i = long_base(scale=0.076)                                          # 收盤 9.88
        s.value20[i] = 60_000_000
        self.assertIsNone(pl.long_signal(s, i, None))
        s, i = long_base(scale=0.077)                                          # 收盤 10.01
        s.value20[i] = 60_000_000
        self.assertIsNotNone(pl.long_signal(s, i, None))

    def test_needs_20_day_average_value_of_50_million(self) -> None:
        s, i = long_base()
        s.value20[i] = 49_999_999
        self.assertIsNone(pl.long_signal(s, i, None))
        s.value20[i] = 50_000_000
        self.assertIsNotNone(pl.long_signal(s, i, None))

    def test_needs_60_bars(self) -> None:
        self.assertIsNone(pl.long_signal(*long_base(n=59), None))
        self.assertIsNotNone(pl.long_signal(*long_base(n=60), None))

    def test_no_trading_today_is_not_a_signal(self) -> None:
        s, i = long_base(quiet=(400.0, 0.0))                                   # 今天成交量 0（停牌）：量比是 0，但不能當成量縮
        self.assertIsNone(pl.long_signal(s, i, None))


class ShortSignalTests(unittest.TestCase):
    def test_base_series_passes_and_explains_why(self) -> None:
        s, i = short_base()
        why = pl.short_signal(s, i, {s.dates[i]: False})
        self.assertEqual(why, {"tenkan": 97.5, "kijun": 97.5, "dayPct": -5.0, "difDays": 1, "shortRatio": None, "group": None,
                               "_sort": -99_750_000.0})                       # 20 日均成交值越大越前面

    def test_market_above_ma20_blocks(self) -> None:
        s, i = short_base()
        self.assertIsNone(pl.short_signal(s, i, {s.dates[i]: True}))

    def test_market_date_missing_blocks(self) -> None:
        s, i = short_base()
        self.assertIsNone(pl.short_signal(s, i, {}))

    def test_market_none_means_not_judged(self) -> None:
        s, i = short_base()
        self.assertIsNotNone(pl.short_signal(s, i, None))

    def test_yesterday_already_below_both_lines_is_not_fresh(self) -> None:
        s = mk([100.0] * 78 + [97.0, 95.0])
        self.assertIsNone(pl.short_signal(s, 79, None))
        self.assertIsNotNone(pl.short_signal(s, 78, None))                    # 前一天才是剛跌破的那天

    def test_below_only_the_tenkan_is_not_enough(self) -> None:
        # 15 根前有一根最低價 80：樞紐線 (100 + 80) ÷ 2 = 90 < 收盤 95；轉換線 97.5 > 95
        self.assertIsNone(pl.short_signal(*short_base(lows_at={15: 80.0}), None))

    def test_dif_must_have_turned_negative_within_5_days(self) -> None:
        self.assertEqual(pl.short_signal(*short_dif_fixture(5), None)["difDays"], 5)
        self.assertIsNone(pl.short_signal(*short_dif_fixture(6), None))

    def test_dif_still_positive_blocks(self) -> None:
        # 先漲一大段（DIF 很大）再跌一天：跌破兩條線，但 DIF 還在零軸上
        s = mk([100.0] * 60 + [100 + 2.0 * k for k in range(1, 20)] + [120.0], highs=[100.0] * 60 + [100 + 2.0 * k for k in range(1, 20)] + [190.0],
               lows=[100.0] * 60 + [100 + 2.0 * k for k in range(1, 20)] + [120.0])
        f = pl.features(s)
        self.assertGreater(f["dif"][79], 0)
        self.assertLess(s.close[79], min(f["tenkan"][79], f["kijun"][79]))
        self.assertIsNone(pl.short_signal(s, 79, None))

    def test_short_ratio_above_30_blocks_and_missing_data_is_not_judged(self) -> None:
        s, i = short_base()
        d = s.dates[i]
        s.margin, s.margin_days, s.short_days = {d: 1000}, {d}, {d}
        s.short = {d: 301}
        self.assertIsNone(pl.short_signal(s, i, None))
        s.short = {d: 300}
        self.assertEqual(pl.short_signal(s, i, None)["shortRatio"], 30.0)
        s.short_days = set()
        self.assertIsNone(pl.short_signal(s, i, None)["shortRatio"])

    def test_reports_weak_group_when_the_stock_is_in_one(self) -> None:
        s, i = short_base()
        s.cold_group = {s.dates[i]: "弱族群"}
        self.assertEqual(pl.short_signal(s, i, None)["group"], "弱族群")

    def test_needs_price_of_at_least_10(self) -> None:
        s = mk([10.5] * 79 + [9.9], vols=[10000.0] * 80)
        self.assertIsNone(pl.short_signal(s, 79, None))
        s = mk([10.5] * 79 + [10.0], vols=[10000.0] * 80)
        self.assertIsNotNone(pl.short_signal(s, 79, None))

    def test_needs_20_day_average_value_of_50_million(self) -> None:
        s, i = short_base()
        s.value20[i] = 49_999_999
        self.assertIsNone(pl.short_signal(s, i, None))
        s.value20[i] = 50_000_000
        self.assertIsNotNone(pl.short_signal(s, i, None))

    def test_needs_60_bars(self) -> None:
        self.assertIsNone(pl.short_signal(*short_base(n=59), None))
        self.assertIsNotNone(pl.short_signal(*short_base(n=60), None))

    def test_no_trading_today_is_not_a_signal(self) -> None:
        s = mk([100.0] * 79 + [95.0], vols=[1000.0] * 79 + [0.0])
        self.assertIsNone(pl.short_signal(s, 79, None))


if __name__ == "__main__":
    unittest.main()
