from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import database
import dividend_adjust
import fundamentals_daily
import industry_index as ii

CHAIN = {"industries": [{"id": "A000", "name": "半導體", "nodes": [
    {"id": "A100", "name": "IC設計", "pos": "上游", "codes": ["1111", "2222"],
     "subs": [{"id": "A110", "name": "電源管理IC", "codes": ["1111"]}, {"id": "A120", "name": "記憶體IC", "codes": ["2222"]}]},
    {"id": "A200", "name": "晶圓代工", "pos": "中游", "codes": ["3333"]}]}]}
DAYS = ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"]
TODAY = date(2026, 12, 3)


def bar(code, d, o, h, l, c, v):
    return (code, f"{d}T00:00:00+00:00", o, h, l, c, v)


class IndustryIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        ii.ensure_schema()
        ii._state.update({"chain": None, "chainAt": 0.0, "sig": None, "sigAt": 0.0, "built": None, "building": False, "builtAt": None, "error": None, "summary": None})
        # 1111：100 → 110（+10%）→ 110 → 121；2222：100 → 100 → 90 → 90；3333：50 → 50 → 除息 2 元變 48 → 48
        bars = [bar("1111", DAYS[0], 100, 100, 100, 100, 1000), bar("1111", DAYS[1], 101, 111, 100, 110, 2000),
                bar("1111", DAYS[2], 110, 112, 108, 110, 1000), bar("1111", DAYS[3], 112, 121, 111, 121, 3000),
                bar("2222", DAYS[0], 100, 100, 100, 100, 500), bar("2222", DAYS[1], 100, 100, 100, 100, 500),
                bar("2222", DAYS[2], 99, 100, 90, 90, 800), bar("2222", DAYS[3], 90, 91, 89, 90, 600),
                bar("3333", DAYS[0], 50, 50, 50, 50, 100), bar("3333", DAYS[1], 50, 50, 50, 50, 100),
                bar("3333", DAYS[2], 48, 48, 48, 48, 100), bar("3333", DAYS[3], 48, 48, 48, 48, 100)]
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", bars)
        fundamentals_daily.save_shares("TSE", {"1111": 1_000_000, "2222": 1_000_000, "3333": 2_000_000})
        dividend_adjust.save_events([{"code": "3333", "date": DAYS[2], "prevClose": 50, "refPrice": 48, "source": "twse"}])

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def closes(self, key):
        with database.get_connection() as connection:
            return {r["trade_date"]: round(r["close"], 4) for r in connection.execute("SELECT trade_date, close FROM industry_index_daily WHERE group_key = ?", (key,))}

    def test_cap_weighted_chain_and_dividend_not_a_drop(self) -> None:
        info = ii.compute(CHAIN, today=TODAY)
        self.assertEqual((info["days"], info["from"], info["to"]), (4, DAYS[0], DAYS[3]))
        node = self.closes("node:A100")
        # 第 2 天：兩檔前一天市值一樣，+10% 與 0% → +5%；第 3 天：權重 110：100，0% 與 −10% → −10/210；第 4 天：權重 110：90，+10% 與 0% → +11/200
        self.assertEqual(node[DAYS[1]], 1050.0)
        self.assertAlmostEqual(node[DAYS[2]], 1050 * (1 - 10 / 210), places=3)
        self.assertAlmostEqual(node[DAYS[3]], 1050 * (1 - 10 / 210) * (1 + 11 / 200), places=3)
        self.assertNotIn(DAYS[0], node)                                         # 第一天沒有前一天可比
        foundry = self.closes("node:A200")
        self.assertEqual(foundry[DAYS[2]], 1000.0)                              # 除息 50 → 48 用還原價算，不是跌 4%
        self.assertEqual(self.closes("sub:A100:A110")[DAYS[1]], 1100.0)
        ind = self.closes("ind:A000")
        self.assertAlmostEqual(ind[DAYS[1]], 1000 * (100e6 * 1.1 + 100e6 + 100e6) / 300e6, places=3)

    def test_ohlc_and_volume(self) -> None:
        ii.compute(CHAIN, today=TODAY)
        out = ii.bars_payload("node:A100", start=False)
        b = out["bars"][0]
        self.assertEqual(b["ts"][:10], DAYS[1])
        self.assertEqual((b["open"], b["high"], b["low"], b["close"]), (1005.0, 1055.0, 1000.0, 1050.0))
        self.assertEqual(b["volume"], 2500)                                     # 張數合計
        self.assertEqual(b["members"], 2)

    def test_recompute_keeps_levels_when_oldest_day_drops_out(self) -> None:
        ii.compute(CHAIN, today=TODAY)
        before = self.closes("node:A100")
        with database.get_connection() as connection:                          # 日K只留一年：最舊那天被刪掉
            connection.execute("DELETE FROM bars_1d WHERE bar_time < ?", (DAYS[1],))
        ii.compute(CHAIN, today=TODAY)
        after = self.closes("node:A100")
        self.assertEqual(after[DAYS[2]], before[DAYS[2]])
        self.assertEqual(after[DAYS[3]], before[DAYS[3]])

    def test_summary_and_bars_payload(self) -> None:
        ii.compute(CHAIN, today=TODAY)
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)):
            out = ii.bars_payload("node:A100", limit=2, start=False)
            summary = ii.summary_payload(start=False)
        self.assertEqual(out["name"], "IC設計")
        self.assertEqual([b["ts"][:10] for b in out["bars"]], DAYS[2:])
        self.assertEqual(out["members"], [["1111", 1000], ["2222", 1000]])     # 股本（張）
        self.assertEqual(summary["date"], DAYS[3])
        last = summary["levels"]["node:A100"]
        self.assertEqual(last[0], DAYS[3])
        self.assertAlmostEqual(last[2], 1050 * (1 - 10 / 210), places=2)        # 前一天收盤點數

    def test_chain_falls_back_to_saved_copy(self) -> None:
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)):
            self.assertEqual(ii.load_chain(force=True)["industries"][0]["id"], "A000")

        def boom():
            raise OSError("down")
        with patch.object(ii, "_fetch_chain_body", boom):
            self.assertEqual(ii.load_chain(force=True)["industries"][0]["name"], "半導體")

    def test_ensure_fresh_builds_once_per_signature(self) -> None:
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)), patch.object(ii, "compute", wraps=ii.compute) as spy:
            ii.ensure_fresh(background=False)
            ii._state["sigAt"] = 0.0
            ii.ensure_fresh(background=False)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(ii.status()["built"], (DAYS[3], 3))

    def test_api_routes(self) -> None:
        from fastapi.testclient import TestClient

        import persistent_app

        ii.compute(CHAIN, today=TODAY)
        client = TestClient(persistent_app.app)
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)), patch.object(ii, "ensure_fresh", lambda **k: None):
            body = client.get("/api/hub/industry-index/bars?key=node:A100&limit=3").json()
            summary = client.get("/api/hub/industry-index").json()
        self.assertEqual(body["bar_count"], 3)
        self.assertIn("node:A100", summary["levels"])
        self.assertEqual(client.get("/api/hub/industry-index/bars?key=../x").status_code, 422)


if __name__ == "__main__":
    unittest.main()
