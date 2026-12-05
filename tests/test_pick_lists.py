from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import patch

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

    def test_a_margin_table_that_has_not_arrived_for_this_stock_is_not_read_as_zero(self) -> None:
        # 官方的表上市晚上 9 點、上櫃約 10 點才公布：別的股票今天已經有了（short_days 有今天），這檔昨天有、今天還沒有
        s, i = short_base()
        d, prev = s.dates[i], s.dates[i - 1]
        s.margin, s.short = {prev: 1000}, {prev: 900}
        s.margin_days, s.short_days = {prev, d}, {prev, d}
        self.assertIsNone(pl.short_signal(s, i, None)["shortRatio"])           # 還不能判斷，不是券資比 0%
        s.margin[d], s.short[d] = 1000, 900                                    # 這檔的也到了：券資比 90%，不選
        self.assertIsNone(pl.short_signal(s, i, None))

    def test_a_stock_that_never_has_margin_rows_counts_as_zero(self) -> None:
        s, i = short_base()
        s.margin_days = s.short_days = {s.dates[i - 1], s.dates[i]}             # 市場這兩天都有資料，這檔都沒有：本來就不能融資融券
        self.assertEqual(pl.short_signal(s, i, None)["shortRatio"], 0.0)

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


FLAT = (100.0, 101.0, 99.0, 100.0)


def after_signal(*days: tuple[float, float, float, float], code: str = "1234") -> tuple[sm.StockSeries, int]:
    """訊號日（2026-01-05，週一）收盤 100，後面接 days（每天：開、高、低、收）。"""
    opens, highs, lows, closes = ([100.0] + [d[k] for d in days] for k in range(4))
    return mk(closes, highs=highs, lows=lows, opens=opens, code=code), 0


class SimulateLongTests(unittest.TestCase):
    def test_target_hit_intraday(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, (100.0, 111.0, 99.0, 105.0)))
        self.assertEqual(got, {"code": "1234", "signal": "2026-01-05", "status": "closed", "reason": "target",
                               "entryDate": "2026-01-06", "entry": 100.0, "exitDate": "2026-01-07", "exit": 110.0,
                               "ret": 9.62, "days": 2, "entryIdx": 1, "exitIdx": 2})        # 10 − 成本 0.3798

    def test_stop_hit_intraday(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, (100.0, 101.0, 89.0, 95.0)))
        self.assertEqual((got["reason"], got["exit"], got["ret"], got["days"]), ("stop", 90.0, -10.38, 2))

    def test_same_day_target_and_stop_counts_as_stop(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, (100.0, 111.0, 89.0, 100.0)))
        self.assertEqual((got["reason"], got["exit"]), ("stop", 90.0))

    def test_gap_open_below_stop_sells_at_the_open(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, (85.0, 86.0, 84.0, 85.0)))
        self.assertEqual((got["reason"], got["exit"], got["ret"]), ("stop", 85.0, -15.38))

    def test_gap_open_above_target_sells_at_the_open(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, (115.0, 116.0, 114.0, 115.0)))
        self.assertEqual((got["reason"], got["exit"], got["ret"]), ("target", 115.0, 14.62))

    def test_entry_price_is_the_next_open(self) -> None:
        got = pl.simulate_long(*after_signal((105.0, 106.0, 104.0, 105.0), (105.0, 116.0, 104.0, 110.0)))
        self.assertEqual((got["entry"], got["reason"], got["exit"], got["ret"]), (105.0, "target", 115.5, 9.62))

    def test_target_can_be_hit_on_the_entry_day(self) -> None:
        got = pl.simulate_long(*after_signal((100.0, 111.0, 99.0, 105.0)))
        self.assertEqual((got["status"], got["reason"], got["exitDate"], got["days"]), ("closed", "target", "2026-01-06", 1))

    def test_stop_can_be_hit_on_the_entry_day(self) -> None:
        got = pl.simulate_long(*after_signal((100.0, 101.0, 89.0, 95.0)))
        self.assertEqual((got["status"], got["reason"], got["exit"], got["days"]), ("closed", "stop", 90.0, 1))

    def test_fifth_day_close_is_the_time_exit(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, FLAT, FLAT, FLAT, (100.0, 104.0, 99.0, 103.0)))
        self.assertEqual((got["status"], got["reason"], got["exitDate"], got["exit"], got["ret"], got["days"]),
                         ("closed", "time", "2026-01-12", 103.0, 2.62, 5))

    def test_sixth_day_is_never_looked_at(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, FLAT, FLAT, FLAT, FLAT, (100.0, 150.0, 50.0, 100.0)))
        self.assertEqual((got["reason"], got["exitDate"], got["ret"]), ("time", "2026-01-12", -0.38))

    def test_still_open_before_the_fifth_day_uses_latest_close(self) -> None:
        got = pl.simulate_long(*after_signal(FLAT, FLAT, (100.0, 104.0, 99.0, 103.0)))
        self.assertEqual(got, {"code": "1234", "signal": "2026-01-05", "status": "open", "reason": None,
                               "entryDate": "2026-01-06", "entry": 100.0, "exitDate": "2026-01-08", "exit": 103.0,
                               "ret": 2.62, "days": 3, "entryIdx": 1, "exitIdx": 3})

    def test_pending_until_the_next_bar_exists(self) -> None:
        self.assertEqual(pl.simulate_long(*after_signal()),
                         {"code": "1234", "signal": "2026-01-05", "status": "pending", "reason": None, "entryDate": None, "entry": None,
                          "exitDate": None, "exit": None, "ret": None, "days": None, "entryIdx": None, "exitIdx": None})

    def test_limit_up_open_cannot_be_bought(self) -> None:
        got = pl.simulate_long(*after_signal((109.5, 110.0, 109.5, 110.0), FLAT))
        self.assertEqual((got["status"], got["reason"], got["entryDate"], got["entry"], got["ret"], got["exitIdx"]),
                         ("skipped", "limitUp", "2026-01-06", None, None, None))
        self.assertEqual(pl.simulate_long(*after_signal((109.4, 110.0, 109.0, 110.0)))["entry"], 109.4)

    def test_missing_open_price_is_skipped(self) -> None:
        got = pl.simulate_long(*after_signal((0.0, 0.0, 0.0, 0.0)))
        self.assertEqual((got["status"], got["reason"]), ("skipped", "noPrice"))


class SimulateShortTests(unittest.TestCase):
    def test_covers_at_the_close(self) -> None:
        got = pl.simulate_short(*after_signal((100.0, 101.0, 96.0, 97.0)))
        self.assertEqual(got, {"code": "1234", "signal": "2026-01-05", "status": "closed", "reason": "close",
                               "entryDate": "2026-01-06", "entry": 100.0, "exitDate": "2026-01-06", "exit": 97.0,
                               "ret": 2.77, "days": 1, "entryIdx": 1, "exitIdx": 1})        # 3 − 當沖成本 0.2298

    def test_stops_out_when_the_high_reaches_plus_5_percent(self) -> None:
        got = pl.simulate_short(*after_signal((100.0, 105.0, 96.0, 97.0)))
        self.assertEqual((got["reason"], got["exit"], got["ret"]), ("stop", 105.0, -5.23))
        self.assertEqual(pl.simulate_short(*after_signal((100.0, 104.9, 96.0, 97.0)))["reason"], "close")

    def test_later_days_do_not_matter(self) -> None:
        got = pl.simulate_short(*after_signal((100.0, 101.0, 96.0, 97.0), (97.0, 120.0, 97.0, 120.0)))
        self.assertEqual((got["exitDate"], got["ret"]), ("2026-01-06", 2.77))

    def test_limit_down_open_cannot_be_shorted(self) -> None:
        got = pl.simulate_short(*after_signal((90.5, 91.0, 90.5, 90.5)))
        self.assertEqual((got["status"], got["reason"], got["entry"], got["ret"]), ("skipped", "limitDown", None, None))
        self.assertEqual(pl.simulate_short(*after_signal((90.6, 91.0, 90.5, 90.6)))["status"], "closed")

    def test_pending_until_the_next_bar_exists(self) -> None:
        got = pl.simulate_short(*after_signal())
        self.assertEqual((got["status"], got["entryDate"], got["ret"]), ("pending", None, None))


def trade(ret: float | None, reason: str | None = "time", status: str = "closed", signal: str = "2026-01-05") -> dict:
    return {"status": status, "ret": ret, "reason": reason, "signal": signal}


class SummaryTests(unittest.TestCase):
    def test_only_closed_trades_count(self) -> None:
        got = pl.summarize([trade(5.0), trade(-3.0), trade(9.0, None, "open"), trade(None, "limitUp", "skipped"), trade(None, None, "pending")])
        self.assertEqual((got["trades"], got["wins"], got["avgRet"]), (2, 1, 1.0))

    def test_rates_and_averages(self) -> None:
        got = pl.summarize([trade(9.62, "target"), trade(-10.38, "stop"), trade(2.0), trade(0.0)])
        self.assertEqual(got, {"trades": 4, "wins": 2, "winRate": 50.0, "targetRate": 25.0, "stopRate": 25.0,
                               "avgRet": 0.31, "avgWin": 5.81, "avgLoss": -5.19, "total": 1.24})   # 剛好 0 算賠（沒賺到）

    def test_no_trades_gives_none_instead_of_zero_rates(self) -> None:
        self.assertEqual(pl.summarize([trade(1.0, None, "open")]),
                         {"trades": 0, "wins": 0, "winRate": None, "targetRate": None, "stopRate": None,
                          "avgRet": None, "avgWin": None, "avgLoss": None, "total": None})

    def test_all_wins_has_no_average_loss(self) -> None:
        got = pl.summarize([trade(1.0), trade(3.0)])
        self.assertEqual((got["avgWin"], got["avgLoss"], got["winRate"]), (2.0, None, 100.0))

    def test_months_group_closed_trades_by_signal_month_oldest_first(self) -> None:
        got = pl.months([trade(4.0, signal="2026-02-02"), trade(2.0, signal="2026-01-30"), trade(-1.0, signal="2026-01-05"),
                         trade(9.0, None, "open", signal="2026-02-03")])
        self.assertEqual(got, [{"ym": "2026-01", "trades": 2, "winRate": 50.0, "avgRet": 0.5},
                               {"ym": "2026-02", "trades": 1, "winRate": 100.0, "avgRet": 4.0}])


DAYS = weekdays(date(2026, 1, 5), 14)


def flat(code: str, *, opens: dict[int, float] | None = None, skip: set[int] | None = None) -> sm.StockSeries:
    """14 根都收 100 的平盤股（永遠碰不到停利停損）。opens＝改某幾天的開盤價；skip＝那幾天沒有日K（停牌）。"""
    o = [100.0] * 14
    for k, v in (opens or {}).items():
        o[k] = v
    bars = [(d, o[k], max(o[k], 100.0), min(o[k], 100.0), 100.0, 1000.0) for k, d in enumerate(DAYS) if k not in (skip or set())]
    return sm.StockSeries(code, bars, {}, set(DAYS), [], {})


def table_signal(table: dict[tuple[str, str], float]):
    """假的選股條件：照表回答（代號、日期）→ 排序值，其他都不符合。只用來測「每天怎麼從符合的裡面挑」。"""
    def signal(s, i, market, **_kw):
        key = table.get((s.code, s.dates[i]))
        return None if key is None else {"_sort": key, "note": f"{s.code}@{s.dates[i]}"}
    return signal


def run_long(series: list[sm.StockSeries], table: dict, **kw) -> dict:
    with patch.object(pl, "long_signal", side_effect=table_signal(table)):
        return pl.run_backtest({s.code: s for s in series}, kw.pop("days", DAYS), None, side="long", **kw)


def codes(picks: list[dict]) -> list[str]:
    return [p["code"] for p in picks]


class BacktestTests(unittest.TestCase):
    def test_takes_the_five_best_by_sort_key_without_peeking_at_tomorrow(self) -> None:
        # 7 檔同一天符合；排第 2 的那檔隔天開盤漲停買不到——名單還是照今天的排序取 5 檔，不會偷看明天把它換掉
        series = [flat(f"100{k}", opens={3: 109.5} if k == 2 else None) for k in range(1, 8)]
        got = run_long(series, {(f"100{k}", DAYS[2]): k / 10 for k in range(1, 8)})
        day = got["picks"][DAYS[2]]
        self.assertEqual(codes(day), ["1001", "1002", "1003", "1004", "1005"])
        self.assertEqual([p["rank"] for p in day], [1, 2, 3, 4, 5])
        self.assertEqual([p["trade"]["status"] for p in day], ["closed", "skipped", "closed", "closed", "closed"])
        self.assertEqual(codes(got["trades"]), ["1001", "1003", "1004", "1005"])
        self.assertEqual(day[0]["why"], {"note": f"1001@{DAYS[2]}"})          # 排序值不外流
        self.assertEqual(day[0]["i"], 2)

    def test_equal_sort_keys_fall_back_to_code_order(self) -> None:
        got = run_long([flat("2002"), flat("2001")], {("2002", DAYS[2]): 0.5, ("2001", DAYS[2]): 0.5})
        self.assertEqual(codes(got["picks"][DAYS[2]]), ["2001", "2002"])

    def test_a_held_stock_is_not_picked_again_until_the_day_after_it_is_sold(self) -> None:
        # 第 2 天選到 → 第 3 天買 → 抱滿 5 天，第 7 天收盤賣。第 3、4、7 天的訊號都不選，第 8 天的才選
        got = run_long([flat("1001")], {("1001", DAYS[k]): 0.1 for k in (2, 3, 4, 7, 8)})
        self.assertEqual(sorted(got["picks"]), [DAYS[2], DAYS[8]])
        self.assertEqual([(t["signal"], t["exitDate"], t["reason"]) for t in got["trades"]],
                         [(DAYS[2], DAYS[7], "time"), (DAYS[8], DAYS[13], "time")])

    def test_a_pick_that_could_not_be_bought_does_not_block_the_next_day(self) -> None:
        got = run_long([flat("1001", opens={3: 109.5})], {("1001", DAYS[2]): 0.1, ("1001", DAYS[3]): 0.1})
        self.assertEqual([got["picks"][d][0]["trade"]["status"] for d in (DAYS[2], DAYS[3])], ["skipped", "closed"])

    def test_a_held_stock_does_not_take_a_slot(self) -> None:
        # 持有中的那檔第 4 天排第 1 名：不選它，名額往下補滿 5 檔
        table = {("9999", DAYS[2]): 0.1, ("9999", DAYS[4]): 0.01}
        table.update({(f"100{k}", DAYS[4]): k / 10 for k in range(1, 7)})
        got = run_long([flat("9999")] + [flat(f"100{k}") for k in range(1, 7)], table)
        self.assertEqual(codes(got["picks"][DAYS[4]]), ["1001", "1002", "1003", "1004", "1005"])

    def test_hold_out_removes_codes_from_the_last_day_only(self) -> None:
        table = {("1001", DAYS[2]): 0.1, ("1001", DAYS[13]): 0.1, ("1002", DAYS[13]): 0.2}
        got = run_long([flat("1001"), flat("1002")], table, hold_out={"1001"})
        self.assertEqual(codes(got["picks"][DAYS[2]]), ["1001"])
        self.assertEqual(codes(got["picks"][DAYS[13]]), ["1002"])
        self.assertEqual(codes(run_long([flat("1001"), flat("1002")], table)["picks"][DAYS[13]]), ["1001", "1002"])

    def test_last_day_picks_wait_for_tomorrow(self) -> None:
        got = run_long([flat("1001")], {("1001", DAYS[13]): 0.1})
        self.assertEqual(got["picks"][DAYS[13]][0]["trade"]["status"], "pending")
        self.assertEqual(got["trades"], [])

    def test_only_the_given_days_are_considered(self) -> None:
        got = run_long([flat("1001")], {("1001", DAYS[2]): 0.1, ("1001", DAYS[9]): 0.1}, days=DAYS[5:12])
        self.assertEqual(sorted(got["picks"]), [DAYS[9]])

    def test_a_stock_with_no_bar_that_day_is_not_picked_and_indexes_stay_per_stock(self) -> None:
        # 2002 第 1、2 天停牌沒有日K：第 2 天不會選到它；第 5 天選到時 i 是它自己那串日K 的位置
        table = {("2001", DAYS[2]): 0.2, ("2002", DAYS[2]): 0.1, ("2002", DAYS[5]): 0.1}
        got = run_long([flat("2001"), flat("2002", skip={1, 2})], table)
        self.assertEqual(codes(got["picks"][DAYS[2]]), ["2001"])
        self.assertEqual((got["picks"][DAYS[5]][0]["i"], got["picks"][DAYS[5]][0]["trade"]["entryDate"]), (3, DAYS[6]))

    def test_trades_are_ordered_by_signal_day_then_rank(self) -> None:
        table = {("1002", DAYS[2]): 0.2, ("1001", DAYS[2]): 0.1, ("1003", DAYS[1]): 0.9}
        got = run_long([flat("1001"), flat("1002"), flat("1003")], table)
        self.assertEqual(codes(got["trades"]), ["1003", "1001", "1002"])

    def test_short_side_puts_biggest_value_first_and_can_repeat_next_day(self) -> None:
        table = {("1001", DAYS[2]): -100.0, ("1002", DAYS[2]): -200.0, ("1002", DAYS[3]): -200.0}
        with patch.object(pl, "short_signal", side_effect=table_signal(table)):
            got = pl.run_backtest({"1001": flat("1001"), "1002": flat("1002")}, DAYS, None, side="short", hold_out={"1002"})
        self.assertEqual(codes(got["picks"][DAYS[2]]), ["1002", "1001"])
        self.assertEqual(codes(got["picks"][DAYS[3]]), ["1002"])               # 當沖不留倉：隔天可以再選，hold_out 也不管做空
        self.assertEqual([(t["code"], t["reason"], t["ret"]) for t in got["trades"]],
                         [("1002", "close", -0.23), ("1001", "close", -0.23), ("1002", "close", -0.23)])

    def test_real_long_rule_runs_end_to_end_and_respects_need_market(self) -> None:
        s, i = long_base()
        below = {s.dates[i]: False}
        self.assertEqual(pl.run_backtest({s.code: s}, s.dates, below, side="long")["picks"], {})
        got = pl.run_backtest({s.code: s}, s.dates, below, side="long", need_market=False)
        self.assertEqual(list(got["picks"]), [s.dates[i]])
        self.assertEqual(got["picks"][s.dates[i]][0]["why"]["groupRank"], 1)

    def test_real_short_rule_runs_end_to_end(self) -> None:
        s, i = short_base()
        got = pl.run_backtest({s.code: s}, s.dates, {s.dates[i]: False}, side="short")
        self.assertEqual([(d, codes(p)) for d, p in got["picks"].items()], [(s.dates[i], ["1234"])])

    def test_no_days_gives_nothing(self) -> None:
        self.assertEqual(pl.run_backtest({"1001": flat("1001")}, [], None, side="long"), {"trades": [], "picks": {}})


class MarginCountTests(unittest.TestCase):
    """融資融券表到齊了沒，拆成「數」跟「判斷」兩步：尾盤預告是一批一批看的，要把每一批數到的加起來再判斷（2026-12-05）。"""

    def one(self, code: str, margin_days: tuple[str, ...]) -> sm.StockSeries:
        s = short_base()[0]
        s.code = code
        s.margin = {d: 100 for d in margin_days}
        s.short = {d: 10 for d in margin_days}
        return s

    def test_counts_the_stocks_with_a_row_the_day_before_and_how_many_of_them_have_one_that_day(self) -> None:
        until, before = short_base()[0].dates[-1], short_base()[0].dates[-2]
        series = {"A": self.one("A", (before, until)), "B": self.one("B", (before,)), "C": self.one("C", ()), "D": self.one("D", (until,))}
        self.assertEqual(pl.margin_counts(series, until), (2, 1))          # 前一天有的：A、B；其中那天也有的：A
        self.assertIs(pl.margin_arrived(series, until), False)

    def test_the_day_can_be_followed_by_a_later_bar(self) -> None:
        # 尾盤預告的日K 後面多接了今天那一根：要看的還是 until（前一個交易日）那天
        dates = short_base()[0].dates
        series = {"A": self.one("A", (dates[-3], dates[-2])), "B": self.one("B", (dates[-3],))}
        self.assertEqual(pl.margin_counts(series, dates[-2]), (2, 1))
        self.assertEqual(pl.margin_counts(series, "2000-01-01"), (0, 0))   # 沒有那一天的日K：不算

    def test_enough_means_at_least_the_set_share_and_never_with_nothing_to_compare(self) -> None:
        self.assertEqual([pl.margin_enough(10, 9), pl.margin_enough(10, 8), pl.margin_enough(0, 0)], [True, False, False])


if __name__ == "__main__":
    unittest.main()
