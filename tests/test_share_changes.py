"""股數變動（分割、減資、股票股利）：事件表 → 一股變成幾股 → 單季 EPS 換成同一個股數。代號、數字都是編的。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
import dividend_adjust
import financials
import fundamentals_daily
import price_adjust
import river
import share_changes as module


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        financials._cache.update({"key": None, "singles": None})

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()
        financials._cache.update({"key": None, "singles": None})

    def reports(self, code: str, cum: dict[str, tuple[float, float]]) -> None:
        """cum＝{季: (累計 EPS, 累計淨利)}。"""
        for season, (eps, net) in cum.items():
            financials.save_season(season, [{"code": code, "name": "x", "market": "sii", "revenue": 1000.0, "opIncome": 100.0, "eps": eps, "net": net}], "t")

    def eps(self, code: str) -> dict[str, float]:
        return {s["season"]: s["eps"] for s in financials.all_singles()[code]}

    @staticmethod
    def split(code: str, day: str, ratio: float, kind: str = "par", note: str | None = None) -> None:
        price_adjust.save_events([{"code": code, "date": day, "prevClose": 100.0, "refPrice": 100.0 / ratio, "source": "twse", "kind": kind, "note": note}])

    @staticmethod
    def rights(code: str, day: str, prev: float, ref: float, note: str = "權", base: float | None = None, shares: float | None = None) -> None:
        dividend_adjust.save_events([{"code": code, "date": day, "prevClose": prev, "refPrice": ref, "basePrice": base, "shareRatio": shares,
                                      "source": "twse" if shares is None else "tpex", "note": note}])


class LoadTests(BaseCase):
    def test_which_part_of_the_event_changes_the_share_count(self) -> None:
        self.rights("9101", "2026-09-02", 900.0, 300.0, base=300.5)                          # 只除權：前收盤 ÷ 參考價
        self.rights("9102", "2026-09-02", 100.0, 96.0, base=100.0)                           # 只有現金增資：基準價沒有往下調
        self.rights("9103", "2026-09-02", 100.0, 88.0, base=90.9)                            # 配股＋現增：用不扣現增的基準價
        self.rights("9104", "2026-09-02", 50.0, 44.0, note="除權息", shares=1.1)             # 櫃買公告了每仟股配幾股
        self.rights("9105", "2026-09-02", 50.0, 44.0, note="權息")                           # 證交所的除權息：只知道上限
        self.rights("9106", "2026-09-02", 50.0, 48.0, note="息")                             # 純除息
        self.rights("9118", "2026-09-02", 100.0, 88.0)                                       # 舊資料庫沒有基準價：配股、現金增資分不出來
        self.split("9107", "2026-08-31", 10)
        self.split("9108", "2026-08-31", 0.5, "reduction", "彌補虧損")
        self.split("9109", "2026-08-31", 0.7, "reduction", "現金減資")
        self.split("9110", "2026-08-31", 0.7, "reduction", "退還股款")
        got = {code: [(e.date, e.ratio and round(e.ratio, 4), round(e.upper, 4), e.loss) for e in events] for code, events in module.load().items()}
        self.assertEqual(got, {
            "9101": [("2026-09-02", 3.0, 3.0, False)],
            "9103": [("2026-09-02", 1.1001, 1.1001, False)],
            "9104": [("2026-09-02", 1.1, 1.1, False)],
            "9105": [("2026-09-02", None, 1.1364, False)],
            "9107": [("2026-08-31", 10.0, 10.0, False)],
            "9108": [("2026-08-31", 0.5, 0.5, True)],
            "9118": [("2026-09-02", None, 1.1364, False)],
        })

    def test_weekly_share_totals_tell_the_stock_part(self) -> None:
        self.rights("9105", "2026-09-02", 50.0, 44.0, note="權息")
        self.rights("9111", "2026-09-02", 50.0, 44.0, note="權息")
        weeks = {"2026-08-28": (1000, 1000), "2026-09-11": (1003, 1000), "2026-10-02": (1103, 1000), "2026-10-09": (1323, 1200)}   # 9105 10/02 新股上市；之後兩檔都現增兩成
        for day, (a, b) in weeks.items():
            fundamentals_daily.save_tdcc(day, [("9105", 17, 10, a * 1000, 100.0), ("9111", 17, 10, b * 1000, 100.0)])
        got = module.load()
        self.assertAlmostEqual(got["9105"][0].ratio, 1103 / 1003)
        self.assertIsNone(got["9111"][0].ratio)                                               # 跳的比上限多＝不是配股


class RestateTests(BaseCase):
    def test_stock_dividend_between_two_reports(self) -> None:
        """一股變三股在 9 月初：半年報還是舊股數、前三季報已經是新股數。"""
        self.reports("9101", {"2025Q3": (90.0, 90e3), "2025Q4": (120.0, 120e3), "2026Q1": (30.0, 30e3), "2026Q2": (66.0, 66e3), "2026Q3": (37.0, 111e3)})
        self.assertEqual(self.eps("9101")["2026Q3"], -29.0)                                   # 事件還沒進來：就是這個錯
        self.rights("9101", "2026-09-02", 900.0, 300.0, base=300.5)
        self.assertEqual(self.eps("9101"), {"2026Q3": 15.0, "2026Q2": 12.0, "2026Q1": 10.0, "2025Q4": 10.0})   # 事件一進來就重算；全部是現在的股數
        singles = financials.all_singles()["9101"]
        self.assertEqual(financials.eps4_of(singles)["eps4"], 47.0)
        self.assertEqual(financials.eps_summary(singles)["eps4"], 47.0)
        self.assertEqual(financials.eps4_steps(singles), [("2026-11-14", 47.0)])
        self.assertEqual(financials.eps_now_factor(singles, "2026-12-27"), 1.0)

    def test_split_ten_for_one_and_last_year(self) -> None:
        self.reports("9107", {"2025Q1": (4.0, 4e3), "2025Q2": (9.0, 9e3), "2025Q3": (14.0, 14e3), "2025Q4": (20.0, 20e3),
                              "2026Q1": (8.0, 8e3), "2026Q2": (17.0, 17e3), "2026Q3": (2.7, 27e3)})
        self.split("9107", "2026-08-10", 10)                                                  # 8 月上旬：半年報還沒改（核准在前）
        eps = self.eps("9107")
        self.assertEqual((eps["2026Q3"], eps["2026Q2"], eps["2026Q1"], eps["2025Q4"], eps["2025Q3"]), (1.0, 0.9, 0.8, 0.6, 0.5))
        self.assertEqual(financials.eps_summary(financials.all_singles()["9107"])["eps4"], 3.3)
        row = dict(zip(financials.EPS_BOARD_FIELDS, financials.eps_board("2026Q3")["rows"][0]))
        self.assertEqual((row["eps"], row["last"], row["yoy"]), (1.0, 0.5, 100.0))

    def test_loss_offsetting_reduction_and_cash_reduction(self) -> None:
        for code, note in (("9108", "彌補虧損"), ("9109", "現金減資")):
            self.reports(code, {"2026Q1": (1.0, 1e3), "2026Q2": (2.0, 2e3), "2026Q3": (6.0, 3e3)})
            self.split(code, "2026-09-21", 0.5, "reduction", note)
        self.assertEqual(self.eps("9108"), {"2026Q3": 2.0, "2026Q2": 2.0, "2026Q1": 2.0})
        self.assertEqual(self.eps("9109"), {"2026Q3": 4.0, "2026Q2": 1.0, "2026Q1": 1.0})     # 現金減資照天數加權，財報本來就不回頭改：不動

    def test_event_after_the_latest_report(self) -> None:
        """12 月才配股：最新財報（第 3 季）還是舊股數，單季數字跟財報一樣；拿現在的股價算本益比時才換。"""
        self.reports("9112", {"2025Q3": (3.0, 3e3), "2025Q4": (4.0, 4e3), "2026Q1": (1.0, 1e3), "2026Q2": (2.0, 2e3), "2026Q3": (3.0, 3e3)})
        self.rights("9112", "2026-12-04", 100.0, 50.0, base=50.0)
        singles = financials.all_singles()["9112"]
        self.assertEqual([s["eps"] for s in singles], [1.0, 1.0, 1.0, 1.0])
        self.assertEqual(financials.eps_now_factor(singles, "2026-12-03"), 1.0)
        self.assertEqual(financials.eps_now_factor(singles, "2026-12-04"), 0.5)
        self.assertEqual(financials.eps4_steps(singles), [("2026-11-14", 4.0), ("2026-12-04", 2.0)])
        with patch.object(financials, "eps_now_factor", return_value=0.5):
            fin, shown = river._fin_eps4()
        self.assertEqual((fin["9112"]["eps4"], [s["eps"] for s in shown["9112"]]), (2.0, [0.5] * 4))
        self.assertEqual(singles[0]["eps"], 1.0)                                              # 共用的那一份不能被改到

    def test_history_steps_use_the_share_count_of_each_day(self) -> None:
        self.reports("9101", {"2025Q2": (60.0, 60e3), "2025Q3": (90.0, 90e3), "2025Q4": (120.0, 120e3), "2026Q1": (30.0, 30e3), "2026Q2": (60.0, 60e3), "2026Q3": (30.0, 90e3)})
        self.rights("9101", "2026-09-02", 900.0, 300.0, base=300.0)
        self.assertEqual(financials.eps4_steps(financials.all_singles()["9101"]),
                         [("2026-08-14", 120.0), ("2026-09-02", 40.0), ("2026-11-14", 40.0)])  # 除權那天股價剩三分之一，EPS 也一起換

    def test_report_that_already_restated_is_not_restated_twice(self) -> None:
        """日期在界線附近、財報的反推股數清楚地在前一份就跳了：以財報為準。"""
        self.reports("9113", {"2026Q1": (3.0, 3e3), "2026Q2": (3.0, 6e3), "2026Q3": (4.5, 9e3)})   # 8/05 一股變兩股，半年報就已經是新股數
        self.rights("9113", "2026-08-05", 100.0, 50.0, base=50.0)
        self.assertEqual(self.eps("9113"), {"2026Q3": 1.5, "2026Q2": 1.5, "2026Q1": 1.5})

    def test_neighbour_report_too_small_to_read(self) -> None:
        """照日期的那一份清楚地沒有換股數，前一份因為第 1 季 EPS 太小看不出來：就是前一份換的。"""
        self.reports("9119", {"2026Q1": (0.4, 0.4e3), "2026Q2": (3.0, 6e3), "2026Q3": (4.5, 9e3)})
        self.rights("9119", "2026-08-05", 100.0, 50.0, base=50.0)
        self.assertEqual(self.eps("9119"), {"2026Q3": 1.5, "2026Q2": 2.8, "2026Q1": 0.2})

    def test_cash_issue_in_an_old_database_changes_nothing(self) -> None:
        """整段重抓之前：純現金增資沒有基準價，季報的股數也沒有跟著跳，單季 EPS 不能動。"""
        self.reports("9120", {"2026Q1": (1.0, 1e3), "2026Q2": (2.0, 2e3), "2026Q3": (3.0, 3e3)})
        self.rights("9120", "2026-09-02", 100.0, 88.0)
        self.assertEqual(self.eps("9120"), {"2026Q3": 1.0, "2026Q2": 1.0, "2026Q1": 1.0})

    def test_noisy_implied_shares_do_not_move_anything(self) -> None:
        """淨利含非控制權益的公司，反推股數每季亂跳：沒有事件就不動；有事件也照日期。"""
        cum = {"2026Q1": (1.0, 1.0e3), "2026Q2": (2.0, 4.0e3), "2026Q3": (3.0, 3.1e3)}
        self.reports("9114", cum)
        self.reports("9115", cum)
        self.rights("9115", "2026-07-10", 110.0, 100.0, base=100.0)
        self.assertEqual(self.eps("9114"), {"2026Q3": 1.0, "2026Q2": 1.0, "2026Q1": 1.0})
        self.assertEqual(self.eps("9115"), {"2026Q3": 1.0, "2026Q2": 1.09, "2026Q1": 0.91})
        self.assertNotIn("shareChanges", financials.all_singles()["9114"][0])

    def test_unknown_stock_part_comes_from_steady_reports_only(self) -> None:
        self.rights("9116", "2025-09-02", 50.0, 44.0, note="權息")                           # 上限 1.136 倍，集保沒有存到那時候
        self.rights("9117", "2025-09-02", 50.0, 44.0, note="權息")
        self.reports("9116", {"2025Q1": (1.1, 1.1e3), "2025Q2": (2.2, 2.2e3), "2025Q3": (3.0, 3.3e3)})
        self.reports("9117", {"2025Q1": (1.1, 1.3e3), "2025Q2": (2.2, 2.2e3), "2025Q3": (3.0, 3.3e3)})   # 變動前就不穩：不猜
        self.assertEqual(self.eps("9116"), {"2025Q3": 1.0, "2025Q2": 1.0, "2025Q1": 1.0})
        self.assertEqual(self.eps("9117"), {"2025Q3": 0.8, "2025Q2": 1.1, "2025Q1": 1.1})

    def test_unreadable_events_keep_the_reports_available(self) -> None:
        self.reports("9101", {"2026Q1": (1.0, 1e3), "2026Q2": (1.25, 2.5e3)})                 # 7/02 一股變兩股：半年報已經是新股數
        with patch.object(module, "load", side_effect=RuntimeError("壞了")):
            self.assertEqual(self.eps("9101"), {"2026Q2": 0.25, "2026Q1": 1.0})
        self.rights("9101", "2026-07-02", 100.0, 50.0, base=50.0)
        self.assertEqual(self.eps("9101"), {"2026Q2": 0.75, "2026Q1": 0.5})                   # 下次讀得到就換算


if __name__ == "__main__":
    unittest.main()
