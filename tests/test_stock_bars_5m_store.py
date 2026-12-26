import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import database
from database import get_connection, initialize_database, save_bars
from otc_index import OTC_INDEX_HUB_CODE, TW_TZ
from otc_index_store import save_index_bars_5m
from stock_bars_5m_store import (
    bars_5m_coverage_complete,
    bars_5m_coverage_report,
    check_day_bars_5m,
    coverage_reports_for_day,
    day_bars_batch,
    merge_fallback_bar,
    prices_match,
    tick_size,
    load_stock_bars_5m_before,
    load_stock_bars_5m_on,
    prune_stock_bars_5m,
    save_stock_bars_5m,
    save_stock_bars_5m_many,
)


def _ts(day: int, hour: int, minute: int, month: int = 9) -> int:
    return int(datetime(2026, month, day, hour, minute, tzinfo=TW_TZ).timestamp() * 1000)


def _bar(day: int, hour: int, minute: int, close: float = 100.0, **extra) -> dict:
    return {"ts": _ts(day, hour, minute), "open": close, "high": close + 1, "low": close - 1,
            "close": close, "volume": 12, **extra}


class StockBars5mStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _count(self, code: str) -> int:
        with get_connection() as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM bars_5m WHERE stock_code = ?", (code,)
            ).fetchone()[0]

    def test_save_then_load_before_trade_date_returns_last_bars_oldest_first(self):
        saved = save_stock_bars_5m("2330", [
            _bar(16, 13, 20, 98.0), _bar(17, 9, 0, 99.0), _bar(17, 9, 5, 100.0), _bar(17, 13, 25, 101.0),
            _bar(18, 9, 0, 200.0),  # 當天的 K 不能當昨天種子
        ])
        self.assertEqual(saved, 5)
        bars = load_stock_bars_5m_before("2330", "2026-09-18", limit=3)
        self.assertEqual([b["close"] for b in bars], [99.0, 100.0, 101.0])
        self.assertEqual(bars[0]["ts"], _ts(17, 9, 0))
        self.assertEqual(bars[-1]["volume"], 12)

    def test_save_upserts_same_bar_time(self):
        save_stock_bars_5m("2330", [_bar(17, 9, 0, 99.0)])
        save_stock_bars_5m("2330", [_bar(17, 9, 0, 99.5)])
        self.assertEqual(self._count("2330"), 1)
        self.assertEqual(load_stock_bars_5m_before("2330", "2026-09-18", 5)[0]["close"], 99.5)

    def test_save_skips_out_of_session_or_invalid_bars_and_normalizes_code(self):
        saved = save_stock_bars_5m(" 2330 ", [
            _bar(17, 8, 55, 99.0),   # 盤前
            _bar(17, 13, 30, 99.0),  # 13:30 之後
            _bar(17, 9, 0, 0.0),     # 價格 0
            {"open": 1},             # 缺欄位
            _bar(17, 9, 5, 99.0),
        ])
        self.assertEqual(saved, 1)
        self.assertEqual(self._count("2330"), 1)

    def test_save_many_writes_multiple_codes_in_one_call_and_skips_otc_index(self):
        saved = save_stock_bars_5m_many({
            "2330": [_bar(17, 9, 0, 99.0), _bar(17, 9, 5, 99.5)],
            "2317": [_bar(17, 9, 0, 50.0)],
            OTC_INDEX_HUB_CODE: [_bar(17, 9, 0, 250.0)],
            "": [_bar(17, 9, 0, 1.0)],
        })
        self.assertEqual(saved, 3)
        self.assertEqual(self._count("2330"), 2)
        self.assertEqual(self._count("2317"), 1)
        self.assertEqual(self._count(OTC_INDEX_HUB_CODE), 0)
        self.assertEqual(save_stock_bars_5m_many({}), 0)

    def test_load_ignores_other_codes_and_respects_limit(self):
        save_stock_bars_5m("2317", [_bar(17, 9, 0, 50.0)])
        save_stock_bars_5m("2330", [_bar(17, 9, 0, 99.0), _bar(17, 9, 5, 99.5), _bar(17, 9, 10, 100.0)])
        bars = load_stock_bars_5m_before("2330", "2026-09-18", limit=2)
        self.assertEqual([b["close"] for b in bars], [99.5, 100.0])
        self.assertEqual(load_stock_bars_5m_before("2330", "2026-09-18", limit=0), [])
        self.assertEqual(load_stock_bars_5m_before("9999", "2026-09-18", limit=5), [])

    def test_prune_removes_old_stock_bars_but_keeps_otc_index(self):
        save_stock_bars_5m("2330", [_bar(1, 9, 0, 99.0), _bar(17, 9, 0, 100.0)])
        save_index_bars_5m([_bar(1, 9, 0, 250.0)])
        removed = prune_stock_bars_5m(keep_calendar_days=15, today="2026-09-18")
        self.assertEqual(removed, 1)
        self.assertEqual(self._count("2330"), 1)
        self.assertEqual(self._count(OTC_INDEX_HUB_CODE), 1)
        self.assertEqual(load_stock_bars_5m_before("2330", "2026-09-18", 5)[0]["close"], 100.0)

    def _full_session_bars(self, day: int, close: float = 100.0):
        """09:00~13:25每5分鐘一根、共54根，模擬即時路徑整天連續追到的一天。"""
        bars = []
        minute = 0
        while minute <= 4 * 60 + 25:  # 09:00 起算的分鐘數，到 13:25 為止
            hour, mins = 9 + minute // 60, minute % 60
            bars.append(_bar(day, hour, mins, close))
            minute += 5
        return bars

    def test_coverage_complete_true_for_a_full_uninterrupted_session(self):
        save_stock_bars_5m("2330", self._full_session_bars(18))
        self.assertTrue(bars_5m_coverage_complete("2330", "2026-09-18"))

    def test_coverage_incomplete_when_no_bars_for_that_day(self):
        self.assertFalse(bars_5m_coverage_complete("2330", "2026-09-18"))

    def test_coverage_incomplete_when_a_middle_bar_is_missing(self):
        bars = self._full_session_bars(18)
        del bars[30]  # 拿掉中間一根，模擬晚訂閱恢復後中途斷過的缺口
        save_stock_bars_5m("2330", bars)
        self.assertFalse(bars_5m_coverage_complete("2330", "2026-09-18"))

    def test_coverage_incomplete_when_first_bar_is_not_the_open(self):
        bars = self._full_session_bars(18)[2:]  # 09:10 才開始追到，不是真正的09:00
        save_stock_bars_5m("2330", bars)
        self.assertFalse(bars_5m_coverage_complete("2330", "2026-09-18"))

    def test_coverage_incomplete_when_tracking_stopped_before_the_close(self):
        bars = self._full_session_bars(18)[:-5]  # 提前停在中途，沒追到收盤前最後一根
        save_stock_bars_5m("2330", bars)
        self.assertFalse(bars_5m_coverage_complete("2330", "2026-09-18"))

    def test_coverage_only_checks_the_requested_trade_date(self):
        save_stock_bars_5m("2330", self._full_session_bars(17))  # 完整的是前一天，不是要問的那天
        self.assertFalse(bars_5m_coverage_complete("2330", "2026-09-18"))

    # ---- 2026-12-11 例行檢查：根數齊了還要跟官方日K（bars_1d）對價格 ----

    def _official(self, code: str, day: int, *, open_=100.0, high=101.0, low=99.0, close=100.0, volume=999_999):
        # 跟 official_daily_bars 一樣：bar_time 是 UTC 午夜；量故意比 5 分K加總大很多（官方含盤後定價、鉅額）
        save_bars("bars_1d", code, [{"time": datetime(2026, 9, day, tzinfo=timezone.utc), "open": open_, "high": high,
                                     "low": low, "close": close, "volume": volume}])

    def test_full_session_matching_official_prices_is_complete_even_if_volume_is_far_lower(self):
        save_stock_bars_5m("2330", self._full_session_bars(18))
        self._official("2330", 18)
        report = bars_5m_coverage_report("2330", "2026-09-18")
        self.assertTrue(report["complete"])
        self.assertTrue(report["pricesOk"])
        self.assertTrue(bars_5m_coverage_complete("2330", "2026-09-18"))

    def test_missing_opening_minutes_are_caught_by_the_official_open_and_high(self):
        # 12/11 2408：09:00 那根開 303、官方開 306；根數 54 根一根不少，原本會被當成完整、收盤後校正整檔跳過
        save_stock_bars_5m("2408", self._full_session_bars(18))
        self._official("2408", 18, open_=103.0, high=104.0)
        report = bars_5m_coverage_report("2408", "2026-09-18")
        self.assertTrue(report["structureOk"])
        self.assertFalse(report["pricesOk"])
        self.assertFalse(report["complete"])
        self.assertTrue(any("09:00 開盤" in p for p in report["problems"]))
        self.assertTrue(any("最高" in p for p in report["problems"]))
        self.assertFalse(bars_5m_coverage_complete("2408", "2026-09-18"))

    def test_last_close_and_low_must_match_the_official_close_and_low(self):
        save_stock_bars_5m("2330", self._full_session_bars(18))
        self._official("2330", 18, close=98.0, low=98.0)
        report = bars_5m_coverage_report("2330", "2026-09-18")
        self.assertFalse(report["complete"])
        self.assertTrue(any("13:25 收盤" in p for p in report["problems"]))

    def test_one_tick_difference_is_tolerated(self):
        save_stock_bars_5m("2330", self._full_session_bars(18))
        # 100 元以上升降單位 0.5、100 元以下 0.1：各差一個單位
        self._official("2330", 18, open_=100.5, high=101.5, low=98.9, close=100.5)
        self.assertTrue(bars_5m_coverage_complete("2330", "2026-09-18"))

    def test_without_an_official_bar_only_the_bar_grid_is_checked(self):
        save_stock_bars_5m("2330", self._full_session_bars(18))
        self._official("2330", 18, open_=0.0, high=0.0, low=0.0, close=0.0)   # 官方當天沒成交（0）＝沒得比
        report = bars_5m_coverage_report("2330", "2026-09-18")
        self.assertTrue(report["complete"])
        self.assertIsNone(report["pricesOk"])
        self.assertFalse(report["officialAvailable"])

    def test_missing_last_bar_is_a_structure_problem_not_a_price_problem(self):
        # 台積電 12/07～12/11：53 根、少 13:25 那根（收盤價對不上），有的那幾根本身沒錯 → 備援只補缺的那根，不整天蓋掉
        bars = self._full_session_bars(18)[:-1]
        save_stock_bars_5m("2330", bars)
        self._official("2330", 18, close=97.0, low=97.0)
        report = bars_5m_coverage_report("2330", "2026-09-18")
        self.assertFalse(report["structureOk"])
        self.assertTrue(report["pricesOk"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["missing"], 1)
        self.assertIn("13:25", report["problems"][0])

    def test_tick_size_table(self):
        self.assertEqual([tick_size(p) for p in (9.9, 10, 49.95, 50, 99.9, 100, 499.5, 500, 999, 1000, 2010)],
                         [0.01, 0.05, 0.05, 0.1, 0.1, 0.5, 0.5, 1.0, 1.0, 5.0, 5.0])
        self.assertTrue(prices_match(85.4000015258789, 85.4))
        self.assertFalse(prices_match(2020, 2010))
        self.assertTrue(prices_match(2015, 2010))

    def test_day_reports_for_many_codes_use_one_query_per_table(self):
        save_stock_bars_5m("2330", self._full_session_bars(18))
        save_stock_bars_5m("2408", self._full_session_bars(18))
        save_stock_bars_5m("2317", self._full_session_bars(18)[:-1])
        self._official("2330", 18)
        self._official("2408", 18, open_=103.0)
        reports = coverage_reports_for_day("2026-09-18", ["2330", "2408", "2317", "9999"])
        self.assertEqual(sorted(reports), ["2317", "2330", "2408", "9999"])
        self.assertTrue(reports["2330"]["complete"])
        self.assertFalse(reports["2408"]["complete"])
        self.assertFalse(reports["2317"]["complete"])
        self.assertEqual(reports["9999"]["barCount"], 0)
        # 跟一檔一檔查的結果一樣
        for code in ("2330", "2408", "2317"):
            self.assertEqual(reports[code]["complete"], bars_5m_coverage_complete(code, "2026-09-18"))

    def test_pure_check_handles_empty_and_unsorted_input(self):
        self.assertFalse(check_day_bars_5m([])["complete"])
        bars = list(reversed(self._full_session_bars(18)))
        self.assertTrue(check_day_bars_5m(bars, {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0})["complete"])

    # ---- 2026-12-11 例行檢查（審查）：Yahoo 補的 13:25 那根量是 0，只標記、不算不完整 ----

    def test_zero_volume_close_bar_is_flagged_but_still_complete(self):
        bars = self._full_session_bars(18)
        bars[-1]["volume"] = 0
        official = {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}
        report = check_day_bars_5m(bars, official)
        self.assertTrue(report["complete"])            # 收盤後校正照舊跳過（Yahoo 也補不了量）
        self.assertTrue(report["closeVolumeZero"])
        self.assertFalse(check_day_bars_5m(self._full_session_bars(18), official)["closeVolumeZero"])
        no_volume = [{k: v for k, v in bar.items() if k != "volume"} for bar in self._full_session_bars(18)]
        self.assertFalse(check_day_bars_5m(no_volume, official)["closeVolumeZero"])   # 沒給量＝不知道，不標

    def test_day_reports_carry_the_close_volume_flag(self):
        bars = self._full_session_bars(18)
        bars[-1]["volume"] = 0
        save_stock_bars_5m("2330", bars)
        save_stock_bars_5m("2408", self._full_session_bars(18))
        reports = coverage_reports_for_day("2026-09-18", ["2330", "2408"])
        self.assertTrue(reports["2330"]["closeVolumeZero"])
        self.assertFalse(reports["2408"]["closeVolumeZero"])
        self.assertTrue(bars_5m_coverage_report("2330", "2026-09-18")["closeVolumeZero"])

    def test_load_on_returns_only_that_days_bars_oldest_first(self):
        save_stock_bars_5m("2330", [_bar(17, 13, 25, 90.0), _bar(18, 9, 0, 100.0), _bar(18, 9, 5, 101.0), _bar(19, 9, 0, 110.0)])
        bars = load_stock_bars_5m_on("2330", "2026-09-18")
        self.assertEqual([b["close"] for b in bars], [100.0, 101.0])
        self.assertEqual(bars[0]["ts"], _ts(18, 9, 0))

    def test_load_on_returns_empty_when_nothing_stored_for_that_day(self):
        save_stock_bars_5m("2330", [_bar(17, 9, 0, 100.0)])
        self.assertEqual(load_stock_bars_5m_on("2330", "2026-09-18"), [])
        self.assertEqual(load_stock_bars_5m_on("9999", "2026-09-18"), [])


class MergeFallbackBarTests(unittest.TestCase):
    """2026-12-11 例行檢查（審查）：資料庫那天價格錯、改用 Yahoo 那天時，一根一根怎麼合。"""

    DB = {"ts": 1, "open": 303.5, "high": 303.5, "low": 303.0, "close": 303.0, "volume": 1965, "tick_count": 0}

    def test_zero_volume_fallback_keeps_the_db_bar_and_its_volume(self):
        # 2408 12/11 13:25：Yahoo 只有 13:30 那分鐘（量 0、收 303）；資料庫有收盤撮合 1965 張
        yahoo = {"ts": 1, "open": 303.0, "high": 303.0, "low": 303.0, "close": 303.0, "volume": 0}
        self.assertEqual(merge_fallback_bar(self.DB, yahoo), self.DB)

    def test_zero_volume_fallback_still_corrects_the_close(self):
        yahoo = {"ts": 1, "open": 302.0, "high": 302.0, "low": 302.0, "close": 302.0, "volume": 0}
        merged = merge_fallback_bar(self.DB, yahoo)
        self.assertEqual((merged["open"], merged["high"], merged["low"], merged["close"], merged["volume"]),
                         (303.5, 303.5, 302.0, 302.0, 1965))

    def test_bar_with_more_volume_wins(self):
        db_open = {"ts": 1, "open": 303.0, "high": 304.0, "low": 301.0, "close": 301.0, "volume": 879}
        yahoo_open = {"ts": 1, "open": 306.0, "high": 307.5, "low": 301.0, "close": 301.0, "volume": 2575}
        self.assertEqual(merge_fallback_bar(db_open, yahoo_open), yahoo_open)     # 資料庫漏了開盤那幾分鐘
        self.assertEqual(merge_fallback_bar(yahoo_open, db_open), yahoo_open)
        tie = dict(yahoo_open, volume=879)
        self.assertEqual(merge_fallback_bar(db_open, tie), tie)                   # 一樣多：用備援（已跟官方對過）

    def test_no_db_bar_takes_the_fallback(self):
        yahoo = {"ts": 1, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0}
        self.assertEqual(merge_fallback_bar(None, yahoo), yahoo)


class DayBarsBatchTests(unittest.TestCase):
    """首頁 905／1+2 那幾欄一次要一百多檔的「一天 5 分K＋前幾根日K」（2026-12-26 例行檢查）。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _day(self, code: str, day: int = 24, skip: int | None = None, close: float = 100.0) -> None:
        start = _ts(day, 9, 0)
        save_stock_bars_5m(code, [
            {"ts": start + i * 300_000, "open": close, "high": close + 1 + (i == 0), "low": close - 1, "close": close + i / 100, "volume": 5}
            for i in range(54) if i != skip])

    def _daily(self, code: str, rows: dict[str, tuple[float, float, float, float]], volume: int = 270) -> None:
        with get_connection() as connection:
            connection.executemany(
                "INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(code, f"{day}T00:00:00+00:00", *prices, volume) for day, prices in rows.items()])

    def test_returns_complete_day_and_last_five_daily_bars_before_it(self) -> None:
        self._day("9101")
        self._day("9101", day=23, close=50.0)      # 別天的不混進來
        self._daily("9101", {f"2026-09-{d:02d}": (d, d + 1, d - 1, d + 0.5) for d in (14, 15, 16, 17, 18, 21, 22, 23)})
        self._daily("9101", {"2026-09-24": (100, 102, 99, 100.53), "2026-09-25": (1, 1, 1, 1)})
        got = day_bars_batch("2026-09-24", ["9101", " 9101 ", "", "9999"])
        self.assertEqual(list(got), ["9101"])
        self.assertEqual(len(got["9101"]["m5"]), 54)
        self.assertEqual(got["9101"]["m5"][0], [100.0, 102.0, 99.0, 100.0])
        self.assertEqual(got["9101"]["m5"][-1], [100.0, 101.0, 99.0, 100.53])
        self.assertEqual([row[0] for row in got["9101"]["d1"]], ["2026-09-17", "2026-09-18", "2026-09-21", "2026-09-22", "2026-09-23"])
        self.assertEqual(got["9101"]["d1"][-1], ["2026-09-23", 23.0, 24.0, 22.0, 23.5])

    def test_incomplete_or_wrong_days_are_left_out(self) -> None:
        prev = {"2026-09-23": (99.0, 101.0, 98.0, 100.0)}
        self._day("9101", skip=0)            # 少 09:00 那根：905 高會算錯
        self._day("9102")                    # 開盤價跟官方對不上（開盤那幾分鐘漏掉）
        self._day("9103")                    # 前一個交易日沒有日K（停牌、還沒收到）：昨高、昨收會拿到更早的
        self._day("9104")                    # 官方日K還沒出來（剛收盤）：之後還會校正，先不給
        self._day("9105")                    # 都齊了
        same = {"2026-09-24": (100.0, 102.0, 99.0, 100.53)}
        for code in ("9101", "9102", "9104", "9105"):
            self._daily(code, prev)
        for code in ("9101", "9103", "9105"):
            self._daily(code, same)
        self._daily("9102", {"2026-09-24": (110.0, 112.0, 99.0, 100.53)})
        self._daily("9103", {"2026-09-22": (1.0, 1.0, 1.0, 1.0)})
        why: dict[str, str] = {}
        got = day_bars_batch("2026-09-24", ["9101", "9102", "9103", "9104", "9105"], why)
        self.assertEqual(why["9102"], "09:00 開盤 100，官方 110、最高 102，官方 112（量 0 的 0 根，09:00 量 5）")
        self.assertEqual(list(got), ["9101", "9102", "9104", "9105"])       # 日K 不會變，照給
        self.assertEqual([code for code, row in got.items() if row["m5"]], ["9105"])
        self.assertEqual(got["9104"]["d1"], [["2026-09-23", 99.0, 101.0, 98.0, 100.0]])

    def test_quiet_five_minutes_are_not_missing_data(self) -> None:
        """冷門股某 5 分鐘沒成交：開高低收對得上、量也沒少 → 給，那一格是 null；量少太多＝漏收，不給。"""
        for code, volume in (("9201", 265), ("9202", 300)):
            self._day(code, skip=20)
            self._daily(code, {"2026-09-23": (99.0, 101.0, 98.0, 100.0), "2026-09-24": (100.0, 102.0, 99.0, 100.53)}, volume)
        why: dict[str, str] = {}
        got = day_bars_batch("2026-09-24", ["9201", "9202", "9203"], why)
        self.assertEqual(why, {"9202": "53 根，量 265／官方 300", "9203": "前一天沒有日K"})
        self.assertEqual({code: bool(row["m5"]) for code, row in got.items()}, {"9201": True, "9202": False})
        self.assertEqual([i for i, bar in enumerate(got["9201"]["m5"]) if bar is None], [20])
        self.assertEqual((len(got["9201"]["m5"]), got["9201"]["m5"][21][3]), (54, 100.21))

    def test_endpoint_only_reads_the_database(self) -> None:
        import persistent_app

        self._day("9101")
        self._daily("9101", {"2026-09-23": (99.0, 101.0, 98.0, 100.0), "2026-09-24": (100.0, 102.0, 99.0, 100.53)})
        with patch.object(persistent_app, "get_stock_history_bars_5m", side_effect=AssertionError("不能走單檔那條")):
            got = persistent_app.get_day_bars(date="2026-09-24", codes="9101,9102")
        self.assertEqual((got["status"], got["date"], list(got["stocks"])), ("ok", "2026-09-24", ["9101"]))
        with self.assertRaises(Exception) as caught:
            persistent_app.get_day_bars(date="2026-13-40", codes="9101")
        self.assertEqual(getattr(caught.exception, "status_code", None), 422)


if __name__ == "__main__":
    unittest.main()
