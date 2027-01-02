"""休市日／交易日 08:45 前，全站改顯示上一個交易日收盤（tw-groups worker 用的快照端點）。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import persistent_app
import session_close as module
from database import initialize_database, save_bars

TW = timezone(timedelta(hours=8))
UTC = timezone.utc
FAKE_GROUPS = {"面板": [("A", "甲"), ("B", "乙"), ("C", "丙")], "股期標的": [("A", "甲"), ("D", "丁"), ("E", "戊")]}
SUNDAY = datetime(2026, 10, 4, 12, 0, tzinfo=TW)


def _bars():
    return {
        "A": {"2026-10-02": (40.45, 169), "2026-10-01": (38.3, 200)},   # 一般：+5.61%
        "B": {"2026-10-02": (104.5, 50), "2026-10-01": (95.0, 60)},    # 漲停（95 → 104.5）
        "C": {"2026-10-01": (10.0, 5)},                                # 10/02 的日K沒跟上 → 不列
        "D": {"2026-10-02": (20.0, 7)},                                # 沒有 10/01 → 有收盤但沒 pct
        "E": {"2026-10-02": (85.5, 30), "2026-10-01": (95.0, 40)},     # 跌停（95 → 85.5）
    }


class LimitPriceTests(unittest.TestCase):
    def test_limit_prices_follow_tick_rules(self) -> None:
        self.assertEqual(module.limit_prices(95.0), (104.5, 85.5))
        self.assertEqual(module.limit_prices(38.3), (42.1, 34.5))     # 友達：42.13 → 42.10、34.47 → 34.50
        self.assertEqual(module.limit_prices(251.0), (276.0, 226.0))  # 鴻海：跟 TWSE 的 u／w 一致
        self.assertEqual(module.limit_prices(1000.0), (1100.0, 900.0))
        self.assertEqual(module.limit_prices(9.5), (10.45, 8.55))


class HoldRuleTests(unittest.TestCase):
    def test_weekend_and_holiday_hold_all_day(self) -> None:
        self.assertTrue(module.should_hold_previous_close(SUNDAY))
        self.assertTrue(module.should_hold_previous_close(datetime(2026, 10, 3, 23, 59, tzinfo=TW)))  # 週六
        self.assertTrue(module.should_hold_previous_close(datetime(2026, 10, 9, 10, 0, tzinfo=TW)))   # 國慶日補假

    def test_trading_day_holds_only_before_0845(self) -> None:
        self.assertTrue(module.should_hold_previous_close(datetime(2026, 10, 5, 8, 44, tzinfo=TW)))
        self.assertFalse(module.should_hold_previous_close(datetime(2026, 10, 5, 8, 45, tzinfo=TW)))
        self.assertFalse(module.should_hold_previous_close(datetime(2026, 10, 5, 13, 0, tzinfo=TW)))


class ComputeSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        base = patch.object(module.day_base, "load", return_value={})   # 這裡的日K是假的，不讀真的除權息表
        base.start()
        self.addCleanup(base.stop)

    def test_codes_include_the_web_other_group(self) -> None:
        asked: list[list[str]] = []

        def load(codes, today):
            asked.append(codes)
            return {**_bars(), "9101": {"2026-10-02": (21.0, 9), "2026-10-01": (20.0, 8)}}

        with patch.object(module, "STOCK_GROUPS", FAKE_GROUPS), patch.object(module, "WEB_OTHER_CODES", frozenset({"9101", "A"})), \
             patch.object(module, "_load_recent_bars", load):
            result = module.compute_session_close(SUNDAY)
        self.assertEqual(asked, [["9101", "A", "B", "C", "D", "E"]])                          # 不重複、有排序
        self.assertEqual((result["stocks"]["9101"]["pct"], result["stocks"]["9101"]["volume"]), (5.0, 9))

    def test_sunday_snapshot_uses_last_two_market_dates(self) -> None:
        with patch.object(module, "STOCK_GROUPS", FAKE_GROUPS), patch.object(module, "_load_recent_bars", lambda codes, today: _bars()):
            result = module.compute_session_close(SUNDAY)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["today"], "2026-10-04")
        self.assertFalse(result["tradingDay"])
        self.assertTrue(result["held"])
        self.assertEqual(result["session"], "2026-10-02")
        self.assertEqual(result["prevSession"], "2026-10-01")
        self.assertEqual(sorted(result["stocks"]), ["A", "B", "D", "E"])
        self.assertEqual(result["count"], 4)
        a = result["stocks"]["A"]
        self.assertEqual((a["close"], a["prevClose"], a["change"], a["pct"], a["volume"]), (40.45, 38.3, 2.15, 5.61, 169))
        self.assertFalse(a["limitUp"]); self.assertFalse(a["limitDown"])
        self.assertTrue(result["stocks"]["B"]["limitUp"]); self.assertFalse(result["stocks"]["B"]["limitDown"])
        self.assertTrue(result["stocks"]["E"]["limitDown"]); self.assertFalse(result["stocks"]["E"]["limitUp"])
        d = result["stocks"]["D"]
        self.assertEqual((d["close"], d["prevClose"], d["change"], d["pct"]), (20.0, None, None, None))
        self.assertEqual((a["open"], a["high"], a["low"]), (None, None, None))   # 舊格式只有收盤、量：開高低是 None，不是 0

    def test_trading_day_afternoon_is_not_held(self) -> None:
        with patch.object(module, "STOCK_GROUPS", FAKE_GROUPS), patch.object(module, "_load_recent_bars", lambda codes, today: _bars()):
            result = module.compute_session_close(datetime(2026, 10, 5, 14, 0, tzinfo=TW))
        self.assertTrue(result["tradingDay"])
        self.assertFalse(result["held"])
        self.assertEqual(result["session"], "2026-10-02")  # 日K還沒有 10/05，session 仍是上一個交易日；worker 不會用

    def test_no_bars_at_all(self) -> None:
        with patch.object(module, "STOCK_GROUPS", FAKE_GROUPS), patch.object(module, "_load_recent_bars", lambda codes, today: {}):
            result = module.compute_session_close(SUNDAY)
        self.assertIsNone(result["session"]); self.assertEqual(result["stocks"], {}); self.assertTrue(result["held"])


class DatabaseBackedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _seed(self, code: str, year: int, month: int, day: int, close: float, volume: int) -> None:
        save_bars("bars_1d", code, [{
            "time": datetime(year, month, day, tzinfo=UTC),
            "open": close, "high": close + 1, "low": close - 1, "close": close, "volume": volume,
        }])

    def test_loads_only_bars_before_today_within_lookback(self) -> None:
        self._seed("2330", 2026, 10, 1, 100.0, 1000)
        self._seed("2330", 2026, 10, 2, 110.0, 2000)
        self._seed("2330", 2026, 10, 4, 999.0, 1)      # 今天的（不該存在）要排除
        self._seed("2330", 2026, 9, 1, 50.0, 10)       # 超過回看天數
        self._seed("2317", 2026, 10, 2, 251.0, 86)     # 沒有 10/01 → 沒 pct
        with patch.object(module, "STOCK_GROUPS", {"半導體": [("2330", "台積電"), ("2317", "鴻海")]}):
            result = module.compute_session_close(SUNDAY)
        self.assertEqual(result["session"], "2026-10-02")
        self.assertEqual(result["prevSession"], "2026-10-01")
        t = result["stocks"]["2330"]
        self.assertEqual((t["close"], t["prevClose"], t["change"], t["pct"], t["volume"]), (110.0, 100.0, 10.0, 10.0, 2000))
        self.assertTrue(t["limitUp"])
        self.assertEqual((t["open"], t["high"], t["low"]), (110.0, 111.0, 109.0))   # 2026-12-26：休市日也要有當天的開高低
        h = result["stocks"]["2317"]
        self.assertEqual((h["close"], h["pct"], h["volume"]), (251.0, None, 86))

    def test_missing_open_high_low_stay_empty(self) -> None:
        save_bars("bars_1d", "9104", [{"time": datetime(2026, 10, 2, tzinfo=UTC), "open": 0, "high": 0, "low": 0, "close": 12.5, "volume": 3}])
        with patch.object(module, "STOCK_GROUPS", {"測試": [("9104", "測試股")]}):
            row = module.compute_session_close(SUNDAY)["stocks"]["9104"]
        self.assertEqual((row["close"], row["open"], row["high"], row["low"]), (12.5, None, None, None))

    def test_official_closes_give_the_latest_day_for_every_stock(self) -> None:
        # 2026-12-22 使用者：收盤後沒有成交價的冷門股網站拿委買委賣中間價，要改用官方收盤價；族群表沒有的股票（自選股、細產業）也要有
        self._seed("9101", 2026, 10, 1, 15.25, 90)
        self._seed("9101", 2026, 10, 2, 15.2, 114)
        self._seed("9102", 2026, 10, 2, 9.94, 39)
        self._seed("9103", 2026, 10, 1, 20.0, 5)       # 10/02 還沒進來 → 不列，不拿前一天的充數
        got = module.compute_official_close(datetime(2026, 10, 2, 14, 50, tzinfo=TW))
        self.assertEqual((got["status"], got["date"], got["count"]), ("ok", "2026-10-02", 2))
        self.assertEqual(got["closes"], {"9101": 15.2, "9102": 9.94})
        self.assertEqual(got["volumes"], {"9101": 114, "9102": 39})     # 2027-01-02：總量一起給（收盤後報價、清單、K 線圖同一個數字）
        # 週末、隔天開盤前：還是最後一個交易日那份
        self.assertEqual(module.compute_official_close(SUNDAY)["date"], "2026-10-02")
        self.assertEqual(module.compute_official_close(datetime(2026, 10, 5, 8, 0, tzinfo=TW))["date"], "2026-10-02")

    def test_official_closes_ignore_todays_bar_before_the_close(self) -> None:
        # 13:35 以前不可能有今天的官方收盤：有也當成錯的，給前一個交易日
        self._seed("9101", 2026, 10, 1, 15.25, 90)
        self._seed("9101", 2026, 10, 2, 99.0, 1)
        self.assertEqual(module.compute_official_close(datetime(2026, 10, 2, 13, 34, tzinfo=TW))["closes"], {"9101": 15.25})
        self.assertEqual(module.compute_official_close(datetime(2026, 10, 2, 13, 35, tzinfo=TW))["closes"], {"9101": 99.0})

    def test_day_closes_line_up_with_the_days_that_have_bars(self) -> None:
        # 2027-01-02 選股頁「排行圖表」：集保公布日、前一次公布日、最新一天的收盤和總量一次拿
        self._seed("9101", 2026, 9, 25, 10.0, 700)
        self._seed("9101", 2026, 10, 2, 12.5, 900)
        self._seed("9102", 2026, 10, 2, 9.94, 39)       # 新上市：前一次還沒有
        got = module.compute_day_closes(["2026-09-25", "2026-10-02", "2026-09-27", "2026-10-02"], datetime(2026, 10, 2, 14, 50, tzinfo=TW))
        self.assertEqual((got["status"], got["dates"], got["count"]), ("ok", ["2026-10-02", "2026-09-25"], 2))   # 9/27 週日沒有日K＝不列
        self.assertEqual(got["rows"], {"9101": [[12.5, 10.0], [900, 700]], "9102": [[9.94, None], [39, None]]})
        # 收盤前不拿今天的；明天以後的日期不算
        early = module.compute_day_closes(["2026-10-02", "2026-09-25", "2026-10-05"], datetime(2026, 10, 2, 13, 0, tzinfo=TW))
        self.assertEqual(early["dates"], ["2026-09-25"])
        self.assertEqual(module.compute_day_closes([], SUNDAY)["status"], "empty")
        self.assertEqual(module.compute_day_closes(["last", "2026-09-25"], SUNDAY)["dates"], ["2026-10-02", "2026-09-25"])   # last＝最新一個收盤日

    def test_day_closes_restore_ex_dividend_prices(self) -> None:
        import price_adjust

        self._seed("9101", 2026, 9, 25, 100.0, 700)
        self._seed("9101", 2026, 10, 2, 95.0, 900)
        price_adjust.save_events([{"code": "9101", "date": "2026-09-30", "prevClose": 100.0, "refPrice": 95.0, "factor": 0.95, "kind": "ex", "source": "twse"},
                                  {"code": "9101", "date": "2026-09-21", "prevClose": 100.0, "refPrice": 50.0, "factor": 0.5, "kind": "ex", "source": "twse"}])
        got = module.compute_day_closes(["2026-10-02", "2026-09-25"], SUNDAY)
        self.assertEqual(got["rows"]["9101"], [[95.0, 95.0], [900, 700]])     # 除息 5 元：還原以後這一週是平盤；更早的減資不影響這幾天

    def test_day_closes_endpoint_checks_the_dates(self) -> None:
        module._day_closes_cache.clear()
        self._seed("9101", 2026, 10, 2, 15.2, 114)
        client = TestClient(persistent_app.app)
        with patch.object(module, "_now", lambda: SUNDAY):
            self.assertEqual(client.get("/api/hub/day-closes?dates=abc").status_code, 422)
            self.assertEqual(client.get("/api/hub/day-closes").status_code, 422)
            first = client.get("/api/hub/day-closes?dates=2026-10-02,2026-10-01").json()
            self._seed("9102", 2026, 10, 2, 9.94, 39)
            again = client.get("/api/hub/day-closes?dates=2026-10-01,2026-10-02").json()
        self.assertEqual((first["dates"], first["rows"]), (["2026-10-02"], {"9101": [[15.2], [114]]}))
        self.assertEqual(again["rows"], first["rows"])     # 10 分鐘內同一組日期共用
        module._day_closes_cache.clear()

    def test_official_closes_without_any_bars(self) -> None:
        got = module.compute_official_close(SUNDAY)
        self.assertEqual((got["status"], got["date"], got["closes"]), ("empty", None, {}))

    def test_official_close_endpoint_caches_for_a_minute(self) -> None:
        module._official_cache.update({"key": None, "at": 0.0, "value": None})
        self._seed("9101", 2026, 10, 2, 15.2, 114)
        client = TestClient(persistent_app.app)
        at = datetime(2026, 10, 2, 14, 50, tzinfo=TW)
        with patch.object(module, "_now", lambda: at):
            first = client.get("/api/hub/official-close")
            self._seed("9102", 2026, 10, 2, 9.94, 39)
            cached = client.get("/api/hub/official-close").json()
            module._official_cache["at"] -= module.OFFICIAL_CACHE_SECONDS + 1
            fresh = client.get("/api/hub/official-close").json()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["closes"], {"9101": 15.2})
        self.assertEqual(cached["closes"], {"9101": 15.2})
        self.assertEqual(fresh["closes"], {"9101": 15.2, "9102": 9.94})     # 上櫃比上市晚進來，一分鐘後就補上
        # 過了 13:35、換日：馬上重讀，不等快取過期
        module._official_cache.update({"key": None, "at": 0.0, "value": None})
        with patch.object(module, "_now", lambda: datetime(2026, 10, 2, 13, 34, tzinfo=TW)):
            self.assertEqual(client.get("/api/hub/official-close").json()["status"], "empty")
        with patch.object(module, "_now", lambda: datetime(2026, 10, 2, 13, 35, tzinfo=TW)):
            self.assertEqual(client.get("/api/hub/official-close").json()["date"], "2026-10-02")


class EndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        module._cache.update({"key": None, "at": 0.0, "value": None})

    def test_endpoint_returns_snapshot_and_caches(self) -> None:
        client = TestClient(persistent_app.app)
        with patch.object(module, "STOCK_GROUPS", FAKE_GROUPS), patch.object(module, "_now", lambda: SUNDAY), \
             patch.object(module, "_load_recent_bars", lambda codes, today: _bars()):
            response = client.get("/api/hub/session-close")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["held"])
        self.assertEqual(payload["session"], "2026-10-02")
        self.assertEqual(payload["stocks"]["A"]["pct"], 5.61)
        # 5 分鐘內同一天同一個 held 狀態直接用快取，不再查日K
        with patch.object(module, "_now", lambda: SUNDAY), patch.object(module, "_load_recent_bars", lambda codes, today: {}):
            cached = client.get("/api/hub/session-close").json()
        self.assertEqual(cached["stocks"]["A"]["pct"], 5.61)
        # held 翻面（交易日 08:45）就是新的快取鍵，會重算
        monday = datetime(2026, 10, 5, 8, 45, tzinfo=TW)
        with patch.object(module, "_now", lambda: monday), patch.object(module, "_load_recent_bars", lambda codes, today: {}):
            fresh = client.get("/api/hub/session-close").json()
        self.assertFalse(fresh["held"]); self.assertEqual(fresh["stocks"], {})


if __name__ == "__main__":
    unittest.main()
