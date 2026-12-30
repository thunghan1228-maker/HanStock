from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import database
import dividend_adjust
import fundamentals_daily
import industry_index as ii
import stock_groups

CHAIN = {"industries": [{"id": "A000", "name": "半導體", "nodes": [
    {"id": "A100", "name": "IC設計", "pos": "上游", "codes": ["1111", "2222"],
     "subs": [{"id": "A110", "name": "電源管理IC", "codes": ["1111"]}, {"id": "A120", "name": "記憶體IC", "codes": ["2222"]}]},
    {"id": "A200", "name": "晶圓代工", "pos": "中游", "codes": ["3333"]}]}]}
# XQ 名單：第一組有代號、有對點；第二組沒代號（名稱算代號）、有對點的日期不在範圍內；9999 沒有日K
XQ = {"indices": [
    {"name": "測試指標", "code": "I099010", "members": [{"code": "1111", "name": "甲"}, {"code": "2222", "name": "乙"}, {"code": "3333", "name": "丙"}],
     "ref": {"date": "2026-12-01", "close": 2000.0, "prev": 1990.0}},
    {"name": "虛構散熱指標", "code": None, "members": [{"code": "1111", "name": "甲"}, {"code": "9999", "name": "丁"}, {"code": "1111", "name": "甲"}],
     "ref": {"date": "2020-01-02", "close": 5.0, "prev": 5.0}},
    {"name": "成分股不夠", "code": "I099030", "members": [{"code": "1111", "name": "甲"}, {"code": "9998", "name": "戊"}, {"code": "9999", "name": "丁"}], "ref": None}]}
SITE = {"虛構族群": [("1111", "甲"), ("2222", "乙")]}
SITE_KEY = "grp:BD2020D7"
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
        ii._state.update({"chain": None, "chainAt": 0.0, "sig": None, "sigAt": 0.0, "built": None, "building": False, "builtAt": None, "error": None, "summary": None,
                          "info": None, "xq": None, "xqAt": 0.0, "listSig": None})
        self.net_patch = patch.object(ii, "_fetch_xq_body", return_value=json.dumps(XQ))      # 測試不上網
        self.net_patch.start()
        self.site_patch = patch.dict(stock_groups.STOCK_GROUPS, SITE, clear=True)
        self.site_patch.start()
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
        self.site_patch.stop()
        self.net_patch.stop()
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

        ii.compute(CHAIN, XQ, today=TODAY)
        client = TestClient(persistent_app.app)
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)), patch.object(ii, "ensure_fresh", lambda **k: None):
            body = client.get("/api/hub/industry-index/bars?key=node:A100&limit=3").json()
            summary = client.get("/api/hub/industry-index").json()
            day = client.get(f"/api/hub/industry-index?date={DAYS[2]}").json()
            xq = client.get("/api/hub/industry-index/bars?key=xq:I099010&limit=800")
            grp = client.get(f"/api/hub/industry-index/bars?key={SITE_KEY}&limit=800")
            cap = client.get("/api/hub/industry-index/bars?key=cap:I099010&limit=800")
        self.assertEqual(body["bar_count"], 3)
        self.assertIn("node:A100", summary["levels"])
        self.assertEqual((day["date"], day["levels"]["node:A100"][0]), (DAYS[2], DAYS[2]))
        self.assertEqual((xq.status_code, grp.status_code, grp.json()["bar_count"]), (200, 200, 3))
        self.assertEqual((cap.status_code, cap.json()["bar_count"], cap.json()["name"]), (200, 3, "測試指標"))
        self.assertIn("cap:I099010", summary["levels"])
        self.assertEqual(client.get("/api/hub/industry-index?date=2026-13-40").status_code, 422)
        for bad in ("../x", "abc:A100", "xq:", "xq:a100", "grp:" + "A" * 31):
            self.assertEqual(client.get("/api/hub/industry-index/bars", params={"key": bad}).status_code, 422, bad)

    # ---- 2026-12-27：XQ 細產業、網站族群、20 日均成交值、指定日期

    def test_key_ids(self) -> None:
        # 預期值是用網頁的 xqIcId() 在 node 裡算出來的
        for name, want in {"測試指標": "NB67A37CB", "記憶體模組指標": "N8BA7E12C", "𠮷A１": "N91817DCC", "a": "NE40C292C", "虛構散熱指標": "ND8A980EF"}.items():
            self.assertEqual(ii.xq_id({"name": name, "code": None}), want)
        self.assertEqual(ii.xq_id({"name": "測試指標", "code": "I099010"}), "I099010")
        self.assertEqual(list(ii.site_groups()), [SITE_KEY])
        self.assertEqual(list(ii.parse_xq(XQ)), ["xq:I099010", "xq:ND8A980EF", "xq:I099030"])
        self.assertEqual(list(ii.parse_cap(XQ)), ["cap:I099010", "cap:ND8A980EF", "cap:I099030"])
        for key in [*ii.parse_xq(XQ), *ii.parse_cap(XQ), *ii.site_groups(), *ii.parse_groups(CHAIN)]:
            self.assertRegex(key, ii.KEY_PATTERN)

    def test_real_site_groups_have_unique_ids(self) -> None:
        self.site_patch.stop()
        try:
            self.assertEqual(len(ii.site_groups()), len(stock_groups.STOCK_GROUPS))
        finally:
            self.site_patch.start()

    def test_equal_weight_and_ref_level(self) -> None:
        ii.compute(CHAIN, XQ, today=TODAY)
        x = self.closes("xq:I099010")
        # 等權：第 2 天 +10%、0、0；第 3 天 0、−10%、除息還原 0；第 4 天 +10%、0、0；第 3 天的收盤對到 2000 點
        self.assertEqual(x[DAYS[2]], 2000.0)
        self.assertAlmostEqual(x[DAYS[1]], 2000 / (1 - 0.1 / 3), places=3)
        self.assertAlmostEqual(x[DAYS[3]], 2000 * (1 + 0.1 / 3), places=3)
        b = ii.bars_payload("xq:I099010", start=False)["bars"][2]
        self.assertAlmostEqual(b["open"], 2000 * (112 / 110 + 1 + 1) / 3, places=3)
        self.assertAlmostEqual(b["high"], 2000 * (121 / 110 + 91 / 90 + 1) / 3, places=3)
        self.assertAlmostEqual(b["low"], 2000 * (111 / 110 + 89 / 90 + 1) / 3, places=3)
        self.assertEqual((b["volume"], b["members"]), (3700, 3))
        self.assertAlmostEqual(b["value"], (121 * 3000 + 90 * 600 + 48 * 100) / 1e5, places=3)
        # 對點日期不在範圍：1000 點起算；兩檔有一檔有資料＝剛好一半，算；三檔只有一檔，不算
        self.assertEqual(self.closes("xq:ND8A980EF"), {DAYS[1]: 1100.0, DAYS[2]: 1100.0, DAYS[3]: 1210.0})
        self.assertEqual(self.closes("xq:I099030"), {})

    def test_equal_weight_does_not_need_share_counts(self) -> None:
        with database.get_connection() as connection:
            connection.execute("DELETE FROM stock_shares WHERE stock_code = '1111'")
        ii.compute(CHAIN, XQ, today=TODAY)
        self.assertEqual(self.closes("xq:ND8A980EF")[DAYS[1]], 1100.0)
        self.assertEqual(self.closes("sub:A100:A110"), {})

    def test_new_ref_moves_older_stored_days_too(self) -> None:
        ii.compute(CHAIN, XQ, today=TODAY)
        with database.get_connection() as connection:                          # 日K只留一年：第 2 天之後算不到了，存著的還在
            connection.execute("DELETE FROM bars_1d WHERE bar_time < ?", (DAYS[1],))
        moved = json.loads(json.dumps(XQ))
        moved["indices"][0]["ref"] = {"date": DAYS[3], "close": 4133.3333}
        ii.compute(CHAIN, moved, today=TODAY)
        x = self.closes("xq:I099010")
        self.assertAlmostEqual(x[DAYS[3]], 4133.3333, places=3)
        self.assertAlmostEqual(x[DAYS[2]], 4000.0, places=2)
        self.assertAlmostEqual(x[DAYS[1]], 4000 / (1 - 0.1 / 3), places=2)

    def test_site_group_is_cap_weighted(self) -> None:
        ii.compute(CHAIN, XQ, today=TODAY)
        self.assertEqual(self.closes(SITE_KEY), self.closes("node:A100"))
        out = ii.bars_payload(SITE_KEY, start=False)
        self.assertEqual((out["name"], out["members"]), ("虛構族群", [["1111", 1000], ["2222", 1000]]))
        self.assertNotIn("equal", out)

    def test_xq_bars_members_are_equal(self) -> None:
        ii.compute(CHAIN, XQ, today=TODAY)
        out = ii.bars_payload("xq:I099010", start=False)
        self.assertEqual((out["status"], out["name"], out["equal"]), ("ok", "測試指標", True))
        self.assertEqual(out["members"], [["1111", 1], ["2222", 1], ["3333", 1]])

    def test_cap_weighted_xq_list_with_own_members(self) -> None:
        """cap:：同一份名單的市值加權版，100 點起算；有 own 用 own，只有 own 的項目 XQ 那邊沒有。"""
        own = json.loads(json.dumps(XQ))
        own["indices"][0]["own"] = [{"code": "1111", "name": "甲"}, {"code": "2222", "name": "乙"}]
        own["indices"].append({"name": "只有自己的", "code": "I099040", "own": [{"code": "3333", "name": "丙"}]})
        ii.compute(CHAIN, own, today=TODAY)
        self.assertEqual({d: round(v / 10, 3) for d, v in self.closes("node:A100").items()},       # 成分股一樣：漲跌跟市值加權的那一組一樣，只差從 100 點起算
                         {d: round(v, 3) for d, v in self.closes("cap:I099010").items()})
        self.assertEqual(self.closes("cap:I099010")[DAYS[1]], 105.0)
        self.assertEqual(self.closes("xq:I099010")[DAYS[2]], 2000.0)                                 # 等權那一組照舊用 XQ 的三檔、照舊對點
        self.assertEqual(self.closes("cap:I099040"), {DAYS[1]: 100.0, DAYS[2]: 100.0, DAYS[3]: 100.0})   # 除息那天不會掉
        self.assertNotIn("xq:I099040", ii.parse_xq(own))
        with patch.object(ii, "_fetch_xq_body", return_value=json.dumps(own)):
            out = ii.bars_payload("cap:I099010", start=False)
            self.assertEqual((out["name"], out["members"], out["bars"][-1]["volume"]), ("測試指標", [["1111", 1000], ["2222", 1000]], 3600))
            self.assertNotIn("equal", out)
            self.assertEqual(ii.bars_payload("xq:I099040", start=False)["members"], [])

    def test_list_change_rebuilds_without_new_bars(self) -> None:
        """名單改了：每小時看一次，內容不一樣才重算，不必等隔天的日K。"""
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)), patch.object(ii, "compute", wraps=ii.compute) as spy:
            ii.ensure_fresh(background=False)
            def later():
                ii._state.update({"sigAt": 0.0, "xqAt": ii._state["xqAt"] - ii.XQ_CHECK_SECONDS})
                ii.ensure_fresh(background=False)
            later()
            self.assertEqual((spy.call_count, ii._state["building"]), (1, False))                    # 一樣：不重算
            new = json.loads(json.dumps(XQ))
            new["indices"][0]["own"] = [{"code": "2222", "name": "乙"}]
            with patch.object(ii, "_fetch_xq_body", return_value=json.dumps(new)):
                ii._state["sigAt"] = 0.0
                ii.ensure_fresh(background=False)
                self.assertEqual(spy.call_count, 1)                                                  # 還沒到一小時
                ii.load_xq(force=True)                                                               # 別的地方先抓到新的也一樣要重算
                later()
                self.assertEqual(spy.call_count, 2)
                self.assertEqual(ii.summary_payload(start=False)["levels"]["cap:I099010"][3], round(90 * 600 / 1e5, 2))
                later()
                self.assertEqual(spy.call_count, 2)
            with patch.object(ii, "_fetch_xq_body", side_effect=OSError("down")):
                later()
            self.assertEqual((spy.call_count, ii._state["building"]), (2, False))                    # 抓不到用存著的，也不重算

    def test_missing_xq_file(self) -> None:
        chain = patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN))
        with chain, patch.object(ii, "_fetch_xq_body", side_effect=OSError("down")) as fetch:
            ii.ensure_fresh(background=False)
            levels = ii.summary_payload(start=False)["levels"]
            self.assertEqual(ii.bars_payload("xq:I099010", start=False)["members"], [])
            self.assertEqual(fetch.call_count, 1)                               # 剛抓過、抓不到：不會每次都再抓
        self.assertIsNone(ii._state["error"])
        self.assertIn("node:A100", levels)
        self.assertFalse([k for k in levels if k.startswith("xq:")])
        with chain:
            ii.load_xq(force=True)                                              # 名單回來了：日K沒變也補算一次
            ii._state["sigAt"] = 0.0
            ii.ensure_fresh(background=False)
            self.assertIn("xq:I099010", ii.summary_payload(start=False)["levels"])
        with patch.object(ii, "_fetch_xq_body", side_effect=OSError("down")):
            self.assertEqual(ii.load_xq(force=True), XQ)                        # 之後抓不到用存著的
            ii.compute(CHAIN, None, today=TODAY)                                # 沒有名單：存著的點數留著
        self.assertEqual(len(self.closes("xq:I099010")), 3)

    def test_missing_xq_file_heals_by_itself(self) -> None:
        """第一次抓不到、日K也沒再變：隔 10 分鐘自己重抓，抓到就補算；抓不到不重算。"""
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)), patch.object(ii, "compute", wraps=ii.compute) as spy:
            with patch.object(ii, "_fetch_xq_body", side_effect=OSError("down")) as fetch:
                ii.ensure_fresh(background=False)
                ii._state["sigAt"] = 0.0
                ii.ensure_fresh(background=False)
                self.assertEqual((fetch.call_count, spy.call_count), (1, 1))    # 還沒到 10 分鐘
                ii._state.update({"sigAt": 0.0, "xqAt": ii._state["xqAt"] - ii.XQ_RETRY_SECONDS})
                ii.ensure_fresh(background=False)
                self.assertEqual((fetch.call_count, spy.call_count, ii._state["building"]), (2, 1, False))
            ii._state.update({"sigAt": 0.0, "xqAt": ii._state["xqAt"] - ii.XQ_RETRY_SECONDS})
            ii.ensure_fresh(background=False)
            self.assertIn("xq:I099010", ii.summary_payload(start=False)["levels"])
            ii._state["sigAt"] = 0.0
            ii.ensure_fresh(background=False)
            self.assertEqual(spy.call_count, 2)                                 # 補好就停

    def test_two_requests_add_the_new_column_at_once(self) -> None:
        """別的請求剛好先加了 stairs 欄位：不能出錯。"""
        with database.get_connection() as connection:
            connection.execute("ALTER TABLE industry_index_daily DROP COLUMN stairs")
        failures: list[BaseException] = []

        def run() -> None:
            try:
                ii.ensure_schema()
            except BaseException as exc:  # noqa: BLE001
                failures.append(exc)

        threads = [threading.Thread(target=run) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(failures, [])

    def test_restart_rebuilds_once_with_same_bars(self) -> None:
        with patch.object(ii, "_fetch_chain_body", return_value=json.dumps(CHAIN)), patch.object(ii, "compute", wraps=ii.compute) as spy:
            ii.ensure_fresh(background=False)
            ii._state.update({"built": None, "sigAt": 0.0})                     # 重新啟動＝記憶體裡的狀態沒了
            ii.ensure_fresh(background=False)
        self.assertEqual(spy.call_count, 2)

    def fill_days(self, key: str, n: int) -> list[str]:
        """直接寫 n 個交易日，成交值 1、2、3…（億），收盤 101、102…"""
        days = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(n)]
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO industry_index_daily VALUES (?, ?, 1, 1, 1, ?, 1, ?, 1, ?)", [(key, d, 101.0 + i, i + 1.0, i % 9 - 4) for i, d in enumerate(days)])
        return days

    def test_value20_and_date(self) -> None:
        days = self.fill_days("node:A100", 70)
        self.fill_days("node:A200", 4)
        out = ii.summary_payload(start=False)
        self.assertEqual(out["fields"], ["date", "close", "prevClose", "value", "value20", "stairs", "close4", "close5", "value4", "value5"])
        self.assertEqual(out["levels"], {"node:A100": [days[69], 170.0, 169.0, 70.0, 60.5, 2, 166.0, 165.0, 274.0, 340.0]})       # 51～70 的平均；4、5 天前的收盤；最近 4、5 天合計
        self.assertEqual(out["dates"], days[:9:-1])                                               # 最近 60 個交易日，新到舊
        self.assertEqual(out["extra"], [{"key": SITE_KEY, "name": "虛構族群", "codes": ["1111", "2222"]}])
        self.assertEqual(ii.summary_payload(days[29], start=False)["levels"]["node:A100"], [days[29], 130.0, 129.0, 30.0, 20.5, -2, 126.0, 125.0, 114.0, 140.0])
        early = ii.summary_payload(days[3], start=False)["levels"]
        self.assertEqual(early["node:A200"], [days[3], 104.0, 103.0, 4.0, None, -1, None, None, 10.0, None])   # 不到 5 天不給
        fifth = ii.summary_payload(days[4], start=False)["levels"]
        self.assertEqual(fifth, {"node:A100": [days[4], 105.0, 104.0, 5.0, 3.0, 0, 101.0, None, 14.0, 15.0]})   # 指定日期只給那一天有資料的
        self.assertIsNone(ii.summary_payload(days[0], start=False)["levels"]["node:A100"][2])

    def test_stairs_column_added_to_old_table_and_filled(self) -> None:
        with database.get_connection() as connection:                                             # 線上那張舊表沒有這一欄
            connection.execute("ALTER TABLE industry_index_daily DROP COLUMN stairs")
        ii.ensure_schema()
        self.assertIsNone(ii.summary_payload(start=False)["date"])
        start = date(2026, 6, 1)
        up = [bar("1111", (start + timedelta(days=i)).isoformat(), 100 + i, 100 + i, 100 + i, 100 + i, 100) for i in range(60)]
        down = [bar("3333", (start + timedelta(days=i)).isoformat(), 200 - i, 200 - i, 200 - i, 200 - i, 100) for i in range(60)]
        with database.get_connection() as connection:
            connection.execute("DELETE FROM bars_1d")
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", up + down)
        ii.compute(CHAIN, None, today=start + timedelta(days=61))
        day = lambda n: (start + timedelta(days=n)).isoformat()
        stairs = lambda n, key: ii.summary_payload(day(n), start=False)["levels"][key][5]
        self.assertEqual([stairs(n, "sub:A100:A110") for n in (13, 14, 22, 35, 56, 59)], [0, 1, 2, 3, 4, 4])   # 第一根是 6/2；13、21、34、55 組一組一組亮
        self.assertEqual(stairs(59, "node:A200"), -4)

    def test_unknown_date_is_empty(self) -> None:
        days = self.fill_days("node:A100", 6)
        out = ii.summary_payload("2026-06-30", start=False)
        self.assertEqual((out["status"], out["levels"], out["date"], out["dates"]), ("empty", {}, "2026-06-30", days[::-1]))

    def test_summary_cache_per_date(self) -> None:
        days = self.fill_days("node:A100", 20)
        with patch.object(ii, "_read_levels", wraps=ii._read_levels) as spy:
            for _ in range(2):
                ii.summary_payload(start=False)
                ii.summary_payload(days[10], start=False)
            self.assertEqual(spy.call_count, 2)
            for d in days:
                ii.summary_payload(d, start=False)
            self.assertEqual(len(ii._state["summary"]), ii.SUMMARY_CACHE_DAYS)
            ii._state["building"] = True
            self.assertTrue(ii.summary_payload(days[-1], start=False)["building"])               # 拿快取的時候，重算中也要說實話


if __name__ == "__main__":
    unittest.main()
