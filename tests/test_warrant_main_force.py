from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import database
import warrant_main_force as wmf

TWSE_CALL = {"tables": [{}, {"title": "每日收盤行情(認購權證(不含牛證))",
    "fields": ["暫停交易", "證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "標的代號", "標的名稱"],
    "data": [["", "030001", "聯發科元大5A購01", "15,000", "1", "1,234,000", "1.0", "2454", "聯發科"],
             ["", "030002", "聯發科凱基5A購02", "0", "0", "0", "--", "2454", "聯發科"],
             ["", "030003", "台積電元大5A購01", "1,000", "1", "50,000", "1.0", "2330", "台積電"]]}]}
TWSE_PUT = {"tables": [{"title": "每日收盤行情(認售權證(不含熊證))",
    "fields": ["暫停交易", "證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "標的代號", "標的名稱"],
    "data": [["", "03004P", "聯發科群益5C售01", "2,000", "2", "300,000", "2454", "聯發科"]]}]}
TPEX = {"tables": [{"title": "上櫃股票行情", "fields": ["代號", "名稱", "收盤", "成交股數", "成交金額(元)"],
    "data": [["700019", "宏捷科統一5C購01", "0.5", "1,000", "500,000"],
             ["700020", "宏捷科統一5C購02", "0.5", "0", "0"],
             ["8086", "宏捷科", "100", "1,000", "100,000"]]}]}


class WarrantMainForceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        wmf.ensure_schema()
        self.sleep = patch.object(wmf.time, "sleep", lambda s: None)
        self.sleep.start()

    def tearDown(self) -> None:
        self.sleep.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_parse_twse_keeps_traded_and_marks_puts(self) -> None:
        rows = wmf.parse_twse_warrants(TWSE_CALL) + wmf.parse_twse_warrants(TWSE_PUT)
        self.assertEqual([r["warrant_code"] for r in rows], ["030001", "030003", "03004P"])
        self.assertEqual(rows[0]["underlying"], "2454")
        self.assertEqual(rows[0]["value"], 1234000.0)
        self.assertFalse(rows[0]["is_put"])
        self.assertTrue(rows[2]["is_put"])

    def test_parse_tpex_maps_underlying_by_longest_name_prefix(self) -> None:
        rows = wmf.parse_tpex_warrants(TPEX, {"宏捷科": "8086", "宏捷": "9999"})
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["warrant_code"], rows[0]["underlying"], rows[0]["is_put"]), ("700019", "8086", False))

    def test_aggregate_calls_long_puts_short_top_brokers(self) -> None:
        warrants = [{"warrant_code": "C1", "is_put": False}, {"warrant_code": "P1", "is_put": True}]
        data = {
            "C1": [{"securities_trader_id": "A", "buy": 10000, "sell": 0, "price": 2.0},    # A +20000
                   {"securities_trader_id": "B", "buy": 0, "sell": 5000, "price": 2.0}],    # B -10000
            "P1": [{"securities_trader_id": "B", "buy": 0, "sell": 3000, "price": 1.0},     # 賣認售＝偏多：B +3000
                   {"securities_trader_id": "C", "buy": 4000, "sell": 0, "price": 1.0}],    # 買認售＝偏空：C -4000
        }
        out = wmf.aggregate_main_force(warrants, lambda code: data[code], top_brokers=15)
        self.assertEqual(out["top_buy"], 20000.0)
        self.assertEqual(out["top_sell"], -11000.0)
        self.assertEqual(out["net"], 9000.0)
        self.assertEqual((out["warrants"], out["brokers"]), (2, 3))
        one = wmf.aggregate_main_force(warrants, lambda code: data[code], top_brokers=1)
        self.assertEqual((one["top_buy"], one["top_sell"]), (20000.0, -7000.0))

    def test_compute_day_uses_top_warrants_and_caches_quotes(self) -> None:
        calls = []

        def fetcher(url, params):
            calls.append(params.get("type") or "tpex")
            if params.get("type") == "0999":
                return TWSE_CALL
            if params.get("type") == "0999P":
                return TWSE_PUT
            return TPEX

        asked = []

        def broker_rows(code, day):
            asked.append(code)
            return [{"securities_trader_id": "A", "buy": 1000, "sell": 0, "price": 1.0}]

        wmf.ensure_quotes("2026-12-02", fetcher=fetcher, names={"宏捷科": "8086"})
        out = wmf.compute_day("2454", "2026-12-02", broker_rows=broker_rows)   # 行情抓過了，這裡不會再抓
        self.assertEqual(sorted(asked), ["030001", "03004P"])   # 沒成交的 030002 不查
        self.assertEqual(out["net"], 0.0)   # A 買認購 +1000、買認售 -1000
        self.assertEqual(calls, ["0999", "0999P", "tpex"])
        wmf.ensure_quotes("2026-12-02", fetcher=fetcher)   # 抓過不再抓
        self.assertEqual(len(calls), 3)

    def test_missing_dates_wait_for_finmind_update_time(self) -> None:
        with database.get_connection() as connection:
            for d in ("2026-12-01", "2026-12-02"):
                connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('2330', ?, 1, 1, 1, 1, 1)", (d + "T00:00:00+00:00",))
        tz = ZoneInfo("Asia/Taipei")
        self.assertEqual(wmf.missing_dates("2454", 60, now=datetime(2026, 12, 2, 15, 0, tzinfo=tz)), ["2026-12-01"])
        self.assertEqual(sorted(wmf.missing_dates("2454", 60, now=datetime(2026, 12, 2, 19, 0, tzinfo=tz))), ["2026-12-01", "2026-12-02"])

    def test_payload_registers_watch_and_returns_rows(self) -> None:
        with database.get_connection() as connection:
            connection.execute("INSERT INTO warrant_main_force_daily VALUES ('2454', '2026-12-01', 5, 10, -5, 3, 9, 'x')")
        out = wmf.warrant_main_force_payload("2454", 30, start=False)
        self.assertEqual(out["rows"], [{"date": "2026-12-01", "net": 5.0, "topBuy": 10.0, "topSell": -5.0, "warrants": 3, "brokers": 9}])
        with database.get_connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM warrant_main_force_watch WHERE stock_code='2454'").fetchone()[0], 1)

    def test_finmind_http_error_keeps_message(self) -> None:
        import io
        import urllib.error

        import finmind_broker_branch_collector as fbc

        def boom(url, params):
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO('{"msg":"Your level is register","status":400}'.encode()))

        with patch.object(fbc, "_request_json", boom):
            with self.assertRaises(RuntimeError) as ctx:
                wmf._finmind_warrant_rows("030001", "2026-12-02")
        self.assertIn("Your level is register", str(ctx.exception))
        self.assertIn("HTTP 400", str(ctx.exception))

    def test_plan_error_pauses_and_skips_enqueue(self) -> None:
        with patch.object(wmf, "_paused_until", 0.0):
            wmf.enqueue("2330")
            self.assertIn("2330", wmf._queued)
            wmf._note_error(RuntimeError('FinMind 權證分點 HTTP 400：{"msg":"Your level is register."}'))
            self.assertTrue(wmf.plan_paused())
            self.assertEqual(len(wmf._queued), 0)
            wmf.enqueue("2454")
            self.assertNotIn("2454", wmf._queued)
            out = wmf.warrant_main_force_payload("2454", 30, start=False)
            self.assertTrue(out["runtime"]["paused"])
            self.assertIn("pausedReason", out["runtime"])
        wmf._runtime.pop("pausedReason", None)
        wmf._runtime.pop("pausedUntil", None)

    def test_plan_error_pauses_until_next_taipei_morning(self) -> None:
        # 2026-12-11 例行檢查：晚上 20:03 碰到 register 等級，要停到隔天 08:00，不是只停 6 小時
        now = datetime(2026, 12, 11, 20, 3, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
        with patch.object(wmf, "_paused_until", 0.0):
            wmf._note_error(RuntimeError('FinMind 權證分點 HTTP 400：{"msg":"Your level is register. Please update your user level"}'), now=now)
            until = datetime(2026, 12, 12, 8, 0, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
            self.assertEqual(wmf._paused_until, until)
            self.assertTrue(wmf.plan_paused(until - 1))
            self.assertFalse(wmf.plan_paused(until + 1))
            reason = wmf._runtime["pausedReason"]
            self.assertIn("register", reason)
            self.assertIn("Sponsor", reason)
            self.assertIn("12/12 08:00", reason)
            self.assertNotIn("升級後會自己恢復", reason)   # 2026-12-11 例行檢查（複查）：升級後要等到那時候，不會馬上恢復，不能這樣寫
            self.assertIn("最晚那時候", reason)
            self.assertEqual(wmf._runtime["pausedUntil"], "2026-12-12T08:00+08:00")
        # 凌晨 01:00 出錯：隔天 08:00（至少停 PLAN_PAUSE_SECONDS）
        early = datetime(2026, 12, 12, 1, 0, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
        self.assertEqual(wmf._plan_resume_at(early), datetime(2026, 12, 13, 8, 0, tzinfo=ZoneInfo("Asia/Taipei")).timestamp())
        # 暫停過了：回應不再帶舊的暫停原因
        with patch.object(wmf, "_paused_until", 0.0):
            out = wmf.warrant_main_force_payload("2454", 30, start=False)
            self.assertFalse(out["runtime"]["paused"])
            self.assertNotIn("pausedReason", out["runtime"])
        wmf._runtime.pop("pausedReason", None)
        wmf._runtime.pop("pausedUntil", None)

    def test_other_errors_do_not_pause(self) -> None:
        with patch.object(wmf, "_paused_until", 0.0):
            wmf._note_error(RuntimeError("timeout"))
            self.assertFalse(wmf.plan_paused())


if __name__ == "__main__":
    unittest.main()
