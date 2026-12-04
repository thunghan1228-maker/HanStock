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


if __name__ == "__main__":
    unittest.main()
