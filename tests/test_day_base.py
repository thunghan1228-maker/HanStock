"""當天漲跌的基準價：除權息、減資那天從交易所的基準價算；事件對不上、讀不到就照前一天收盤價。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import chips_daily
import database
import day_base as module
import dividend_adjust
import group_daily_changes
import price_adjust
import session_close
from database import save_bars


def dividend(code: str, day: str, prev: float, ref: float, base: float | None = None, source: str = "twse") -> dict:
    return {"code": code, "date": day, "prevClose": prev, "refPrice": ref, "source": source, "note": "息", "basePrice": base}


class DayBaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def bars(self, code: str, closes: dict[str, float]) -> None:
        save_bars("bars_1d", code, [{"time": datetime.fromisoformat(day).replace(tzinfo=timezone.utc), "open": c, "high": c, "low": c, "close": c, "volume": 100}
                                    for day, c in closes.items()])

    def test_events_from_both_tables(self) -> None:
        dividend_adjust.save_events([dividend("9901", "2026-10-02", 100.0, 95.0, 95.1), dividend("9902", "2026-10-02", 50.0, 48.0)])
        price_adjust.save_events([
            {"code": "9903", "date": "2026-10-02", "prevClose": 20.0, "refPrice": 40.0, "source": "twse", "kind": "reduction"},
            {"code": "9904", "date": "2026-10-02", "prevClose": 20.0, "refPrice": 10.0, "source": "inferred", "kind": "split"},
            {"code": "9905", "date": "2026-10-02", "prevClose": 300.0, "refPrice": 30.0, "source": "tpex-quote", "kind": "split"},
        ])
        got = module.load("2026-10-01", "2026-10-02")
        self.assertEqual(got, {"9901": [("2026-10-02", 100.0, 95.1, 95.0)], "9902": [("2026-10-02", 50.0, 48.0, 48.0)], "9903": [("2026-10-02", 20.0, 40.0, 40.0)],
                               "9905": [("2026-10-02", 300.0, 30.0, 30.0)]})   # 猜的（inferred）不拿來算漲跌
        self.assertEqual(module.load("2026-10-03", "2026-10-09"), {})

    def test_base_price_only_when_the_event_matches(self) -> None:
        events = [("2026-10-02", 100.0, 95.0, 95.0)]
        self.assertEqual(module.base_price(events, "2026-10-01", 100.0, "2026-10-02"), 95.0)
        self.assertEqual(module.base_price(events, "2026-10-01", 99.0, "2026-10-02"), 99.0)        # 前一天收盤對不上：不套
        self.assertEqual(module.base_price(events, "2026-10-02", 100.0, "2026-10-05"), 100.0)      # 除息日是前一根那天：已經算過
        self.assertEqual(module.base_price(events, "2026-09-30", 100.0, "2026-10-05"), 95.0)       # 除息那天沒成交，之後第一天才開出來
        self.assertEqual(module.base_price(None, "2026-10-01", 100.0, "2026-10-02"), 100.0)

    def test_limits_come_from_the_unrounded_reference(self) -> None:
        """漲跌停從還沒湊到升降單位的參考價算（前收 132、參考 130.8、基準 131：官方漲停 143.5，拿基準價算會變 144）。"""
        up, down = module.limit_bases([("2026-10-02", 132.0, 131.0, 130.8)], "2026-10-01", 132.0, "2026-10-02")
        self.assertEqual((session_close.limit_prices(up)[0], session_close.limit_prices(down)[1]), (143.5, 118.0))
        self.assertEqual(module.limit_bases([("2026-10-02", 100.0, 98.0, 92.3)], "2026-10-01", 100.0, "2026-10-02"), (98.0, 92.3))   # 現金增資：漲停那邊用基準價
        self.assertEqual(module.limit_bases(None, "2026-10-01", 100.0, "2026-10-02"), (100.0, 100.0))

    def test_resuming_after_a_par_value_change(self) -> None:
        """停止買賣後換價恢復：有記到事件就從參考價算；沒記到的（一天變九成）不能算進族群平均。"""
        days = ["2026-09-30", "2026-10-01", "2026-10-02"]
        for i in range(40):
            self.bars(str(9910 + i), {d: 10.0 for d in days})
        for code in ("9901", "9902"):
            self.bars(code, {"2026-09-30": 325.0, "2026-10-02": 35.75})
        price_adjust.save_events([{"code": "9901", "date": "2026-10-02", "prevClose": 325.0, "refPrice": 32.5, "source": "tpex-quote", "kind": "split"}])
        groups = {"測試": [("9901", "甲"), ("9902", "乙"), ("9910", "丙")], "其他": [(str(9910 + i), "x") for i in range(40)]}
        with patch.object(group_daily_changes, "STOCK_GROUPS", groups):
            out = group_daily_changes.compute_group_daily_changes(3, today="2026-10-05")
        self.assertEqual((out["stocks"]["9901"]["pct"][0], out["stocks"]["9902"]["pct"][0], out["groups"]["測試"]["members"][0]), (10.0, None, 2))

    def test_traded_but_the_daily_bar_is_missing(self) -> None:
        """前一天其實有成交（有 5 分K）、只是日K還沒補到：照舊不算，不能拿兩天的漲跌當一天的。"""
        days = ["2026-09-30", "2026-10-01", "2026-10-02"]
        for i in range(20):
            self.bars(str(9910 + i), {d: 10.0 for d in days})
        self.bars("9901", {"2026-09-30": 10.0, "2026-10-02": 10.5})
        groups = {"測試": [("9901", "甲"), ("9910", "乙")], "其他": [(str(9910 + i), "x") for i in range(20)]}

        def pct():
            with patch.object(group_daily_changes, "STOCK_GROUPS", groups):
                return group_daily_changes.compute_group_daily_changes(3, today="2026-10-05")["stocks"]["9901"]["pct"][0]

        def five(day: str, volume: int) -> None:
            save_bars("bars_5m", "9901", [{"time": datetime.fromisoformat(day + "T09:05:00+08:00"), "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": volume}])

        self.assertEqual(pct(), 5.0)
        five("2026-10-02", 5)
        five("2026-10-01", 0)
        self.assertEqual(pct(), 5.0)                # 那天只有 0 張的（沒成交）
        five("2026-10-01", 3)
        self.assertIsNone(pct())

    def test_unreadable_database_falls_back(self) -> None:
        with patch.object(module, "get_connection", side_effect=RuntimeError("壞了")):
            self.assertEqual(module.load("2026-10-01", "2026-10-02"), {})

    def test_the_three_places_agree(self) -> None:
        """同一天、同一檔：族群昨天的漲跌、休市日的收盤快照、法人買賣超那張表都要從基準價算。"""
        self.bars("9901", {"2026-09-30": 101.0, "2026-10-01": 100.0, "2026-10-02": 104.5})
        self.bars("9902", {"2026-09-30": 50.0, "2026-10-01": 50.0, "2026-10-02": 51.0})
        dividend_adjust.save_events([dividend("9901", "2026-10-02", 100.0, 95.0)])
        groups = {"測試": [("9901", "甲"), ("9902", "乙")]}
        with patch.object(group_daily_changes, "STOCK_GROUPS", groups):
            out = group_daily_changes.compute_group_daily_changes(3, today="2026-10-05")
        self.assertEqual((out["stocks"]["9901"]["pct"], out["stocks"]["9901"]["change"]), ([10.0, -0.99], [9.5, -1.0]))
        self.assertEqual(out["groups"]["測試"]["pct"][0], 6.0)                                      # (10 + 2) / 2，不是 (4.5 + 2) / 2
        with patch.object(session_close, "STOCK_GROUPS", groups):
            snap = session_close.compute_session_close(datetime(2026, 10, 4, 12, 0, tzinfo=session_close.TW_TZ))["stocks"]["9901"]
        self.assertEqual((snap["prevClose"], snap["change"], snap["pct"], snap["limitUp"]), (95.0, 9.5, 10.0, True))       # 漲停也從基準價算
        rows = chips_daily.daily_quotes("2026-10-02", ["9901", "9902"])
        self.assertEqual((rows["9901"]["prevClose"], round(rows["9901"]["changePct"], 2), round(rows["9902"]["changePct"], 2)), (95.0, 10.0, 2.0))

    def test_no_trade_the_day_before_uses_the_last_close(self) -> None:
        """前一天剛好沒成交的冷門股：用它最後一次的收盤算，才不會整檔不算進族群平均。前一天整個還沒收齊就照舊不算。"""
        days = ["2026-09-30", "2026-10-01", "2026-10-02"]
        for i in range(20):
            self.bars(str(9910 + i), {d: 10.0 for d in days})
        self.bars("9901", {"2026-09-30": 10.0, "2026-10-02": 11.0})
        groups = {"測試": [("9901", "甲"), ("9910", "乙")], "其他": [(str(9910 + i), "x") for i in range(20)]}
        with patch.object(group_daily_changes, "STOCK_GROUPS", groups):
            out = group_daily_changes.compute_group_daily_changes(3, today="2026-10-05")
            self.assertEqual((out["stocks"]["9901"]["pct"][0], out["groups"]["測試"]["pct"][0], out["groups"]["測試"]["members"][0]), (10.0, 5.0, 2))
            with patch.object(group_daily_changes, "TRADED_DAY_COVER", 1.01):                        # 當作前一天沒收齊
                out = group_daily_changes.compute_group_daily_changes(3, today="2026-10-05")
        self.assertEqual((out["stocks"]["9901"]["pct"][0], out["groups"]["測試"]["members"][0]), (None, 1))


if __name__ == "__main__":
    unittest.main()
