"""營收獵股 /api/hub/revenue-hunt：全市場一檔一列（4 碼一般股＋KY；ETF、特別股、下市的不列）、營收序列（觀測站優先、
FinMind 回補／個股營收圖抓過的補缺月）、三率、收盤／成交值、離月線年線、均線分數、籌碼分數、營收分數、同族群年增中位數、
排序、快取；個股營收卡（card）跟名單同一套、數字一樣。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import brew_launch_history
import database
import financials
import persistent_app
import revenue_hunt as module
import revenue_metrics as rm
from heilong_backtest import _schema as heilong_schema
from revenue_chart import _schema as chart_schema
from revenue_rank import _schema as revenue_schema
from stock_checkup import _schema as checkup_schema

# 正式站 /api/revenue-chart 2026-12-17 的月營收（億，2024-02 起）：4916 事欣科、7717 萊德光電-KY（跟 test_revenue_metrics 同一份）
REV_4916 = [2.98, 3.75, 3.47, 2.98, 2.67, 2.87, 3.29, 2.65, 2.84, 2.34, 2.93, 2.76, 2.5, 3.32, 2.83, 2.2, 2.78, 2.27, 3.02, 3.5, 3.3,
            3.54, 4.03, 3.03, 3.52, 4.03, 4.25, 4.5, 5.02, 5.21, 5.53, 5.97, 7.02, 6.0]
REV_7717 = [0.34, 0.74, 0.64, 0.63, 0.41, 0.63, 0.65, 0.67, 0.52, 0.59, 0.57, 0.65, 0.57, 0.82, 1.2, 0.91, 0.59, 0.8, 0.66, 0.59, 0.5,
            0.6, 0.75, 0.99, 0.77, 0.8, 0.95, 1.0, 1.39, 1.09, 1.23, 1.07, 1.34, 1.22]
START = "2024-02"

GROUPS = {"電腦": [("4916", "事欣科"), ("2357", "華碩")], "低軌衛星": [("7717", "萊德光電-KY")]}
HEILONG_DATES = [(date(2026, 4, 10) + timedelta(days=i)).isoformat() for i in range(250)]   # 最後一天 2026-12-15
CLOSES_4916 = [100.0] * 230 + [120.0] * 19 + [126.0]


def yi_months(values: list[float]) -> dict[str, float]:
    return {rm.ym_add(START, i): v for i, v in enumerate(values)}


class RevenueHuntTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        self.groups_patch = patch.object(brew_launch_history, "STOCK_GROUPS", GROUPS)
        self.groups_patch.start()
        brew_launch_history._group_by_code.clear()
        module._cache.update({"at": 0.0, "key": None, "data": None})
        financials._cache.update({"key": None, "singles": None})
        y4916, y7717 = yi_months(REV_4916), yi_months(REV_7717)
        recent = [rm.ym_add("2026-07", i) for i in range(5)]
        mops = []   # (代號, 月份, 市場, 名稱, 產業別, 營收, 上月, 去年同月, 累計, 去年累計, 備註)；千元
        for ym in recent:
            last = ym == "2026-11"
            mops.append(("4916", ym, "TSE", "事欣科", "電腦及週邊設備業", y4916[ym] * 1e5, y4916[rm.ym_add(ym, -1)] * 1e5,
                         y4916[rm.ym_add(ym, -12)] * 1e5, 5_400_000 if last else None, 3_000_000 if last else None, "出貨增加" if last else None))
            mops.append(("7717", ym, "OTC", "萊德光電-KY", "通信網路業", y7717[ym] * 1e5, y7717[rm.ym_add(ym, -1)] * 1e5,
                         y7717[rm.ym_add(ym, -12)] * 1e5, None, None, None))
        mops += [
            ("2357", "2026-10", "TSE", "華碩", "電腦及週邊設備業", 1_500_000, 1_400_000, 1_000_000, None, None, None),   # 11 月還沒公布
            ("2881", "2026-11", "TSE", "富邦金", "金融保險業", 1_100, 1_000, 1_000, None, None, None),
            ("2882", "2026-11", "TSE", "國泰金", "金融保險業", 1_300, 1_000, 1_000, None, None, None),
            ("2881A", "2026-11", "TSE", "富邦特", "金融保險業", 1_000, 1_000, 500, None, None, None),       # 特別股不列
            ("0050", "2026-11", "TSE", "元大台灣50", "其他", 1_000, 1_000, 500, None, None, None),          # ETF 不列
            ("9999", "2026-08", "OTC", "下市了", "其他", 1_000, 1_000, 500, None, None, None),              # 太舊（下市／停止公布）
            ("6999", "2026-09", "OTC", "新上市", "其他", 100, None, None, None, None, None),
            ("6999", "2026-10", "OTC", "新上市", "其他", 120, 100, None, None, None, None),
            ("6999", "2026-11", "OTC", "新上市", "其他", 90, 120, None, None, None, None),
        ]
        model = [("4916", ym, int(v * 1e8)) for ym, v in y4916.items() if ym < "2026-07"]     # FinMind 回補（元）
        chart = {ym: v * 1e8 for ym, v in y7717.items() if ym < "2026-07"}                    # 個股營收圖抓過的 FinMind（元）
        cum = [   # 季報累計（千元）：營收、營業利益、毛利
            ("4916", "2025Q2", 200, 16, None), ("4916", "2025Q3", 300, 24.4, None),
            ("4916", "2026Q2", 400, 40, 80), ("4916", "2026Q3", 600, 66.2, 124),
            ("2881", "2025Q3", None, None, None), ("2881", "2026Q3", None, None, None),          # 金融業：沒有營收／營業利益
        ]
        heilong = [(d, "4916", c, 9) for d, c in zip(HEILONG_DATES, CLOSES_4916)]
        heilong += [(d, "7717", 50.0 + i, 5) for i, d in enumerate(HEILONG_DATES[-30:])]      # 才 30 根：年線算不出來
        bars = [("4916", f"2026-12-{d:02d}", c, v) for d, c, v in ((8, 90.0, 9000), (9, 100.0, 1000), (10, 101.0, 2000), (11, 102.0, 3000),
                                                                    (12, 104.0, 4000), (15, 108.0, 5000), (16, 109.5, 6000))]
        bars += [("7717", "2026-12-16", 250.0, 800)]
        checkup = [("4916", {"scores": {"chip": 100, "tech": 60}}), ("7717", {"scores": {"chip": None}}), ("2881", {"scores": {"chip": 55}}),
                   ("__top__", {"groups": []})]
        with database.get_connection() as c:
            revenue_schema(c)
            chart_schema(c)
            financials._schema(c)
            heilong_schema(c)
            checkup_schema(c)
            c.execute("CREATE TABLE IF NOT EXISTS model_revenue (stock_code TEXT NOT NULL, ym TEXT NOT NULL, revenue INTEGER NOT NULL, announced TEXT, PRIMARY KEY (stock_code, ym))")
            c.executemany("""INSERT INTO revenue_month (code, ym, market, name, industry, rev, prev_rev, last_year_rev, cum_rev, cum_last, note)
                             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", mops)
            c.executemany("INSERT INTO model_revenue (stock_code, ym, revenue) VALUES (?, ?, ?)", model)
            c.execute("INSERT INTO revenue_chart_cache (code, fetched_at, revenue, closes) VALUES ('7717', '2026-12-17T10:00:00+08:00', ?, '{}')", (json.dumps(chart),))
            c.executemany("INSERT INTO fin_season_cum (code, season, market, name, revenue, op_income, eps, gross, updated_at) VALUES (?, ?, 'TSE', 'x', ?, ?, 1, ?, 'x')", cum)
            c.executemany("INSERT INTO heilong_daily (trade_date, stock_code, open, high, low, close, volume, score2) VALUES (?, ?, 1, 1, 1, ?, 1000, ?)", heilong)
            c.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                          [(code, d, cl, cl, cl, cl, v) for code, d, cl, v in bars])
            c.executemany("INSERT INTO checkup_daily (trade_date, stock_code, payload) VALUES ('2026-12-16', ?, ?)", [(k, json.dumps(v)) for k, v in checkup])

    def tearDown(self) -> None:
        brew_launch_history._group_by_code.clear()
        financials._cache.update({"key": None, "singles": None})
        module._cache.update({"at": 0.0, "key": None, "data": None})
        self.groups_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def rows(self, data: dict) -> dict[str, dict]:
        return {r["code"]: r for r in module.rows_as_dicts(data)}

    def test_endpoint_rows_and_fields(self) -> None:
        response = TestClient(persistent_app.app).get("/api/hub/revenue-hunt")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual((data["status"], data["latestYm"], data["fields"]), ("ok", "2026-11", module.FIELDS))
        self.assertEqual(data["months"], ["2026-11", "2026-10", "2026-09", "2026-08", "2026-07"])
        self.assertRegex(data["asOf"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d\+08:00$")
        self.assertEqual((data["priceDate"], data["techDate"], data["chipDate"]), ("2026-12-16", "2026-12-15", "2026-12-16"))
        rows = self.rows(data)
        self.assertEqual(set(rows), {"4916", "7717", "2357", "2881", "2882", "6999"})   # 特別股、ETF、下市的不列
        self.assertTrue(all(len(r) == len(module.FIELDS) for r in data["rows"]))

        a = rows["4916"]   # 2025-08 年增為負、2025-09 起轉正：連續 15 個月（前面的月份是 FinMind 回補的）
        self.assertEqual((a["name"], a["market"], a["industry"], a["group"], a["ym"]), ("事欣科", "上市", "電腦及週邊設備業", "電腦", "2026-11"))
        self.assertEqual((a["revYi"], a["yoy"], a["y1"], a["y2"], a["y3"], a["mom"]), (6.0, 69.5, 70.6, 112.7, 69.5, -14.5))
        self.assertEqual((a["streak"], a["turnYm"], a["nextLowYi"], a["cumYoy"]), (15, "2025-09", 4.03, 80.0))   # 累計用觀測站那列
        self.assertEqual((a["gm"], a["gmLY"], a["om"], a["omLY"]), (22.0, None, 13.1, 8.4))
        self.assertEqual((a["close"], a["score2"], a["chip"]), (109.5, 9, 100))
        self.assertEqual(a["val5"], round((101 * 2000 + 102 * 3000 + 104 * 4000 + 108 * 5000 + 109.5 * 6000) * 1000 / 5 / 1e8, 2))   # 最近 5 根、張 × 1000
        self.assertEqual(a["ma20Pct"], round((126 / ((120 * 19 + 126) / 20) - 1) * 100, 1))
        self.assertEqual(a["ma240Pct"], round((126 / ((100 * 220 + 120 * 19 + 126) / 240) - 1) * 100, 1))
        self.assertEqual(a["groupMedYoy"], 69.5)                              # 同族群的華碩還停在 10 月，不算
        # 年增 84.27% → 1、連續 15 → 1、累計 80% → 1、加速 0.5 + (84.27 − 97.73) ÷ 40 → 0.16、營益率 13.1 vs 8.4 → 1
        self.assertEqual(a["revScore"], 4.2)

        ky = rows["7717"]  # KY；前面的月份來自個股營收圖抓過的 FinMind
        self.assertEqual((ky["market"], ky["group"], ky["streak"], ky["turnYm"], ky["nextLowYi"]), ("上櫃", "低軌衛星", 7, "2026-05", 0.75))
        self.assertEqual((ky["ma240Pct"], ky["score2"], ky["chip"], ky["close"], ky["val5"]), (None, 5, None, 250.0, 2.0))
        self.assertEqual(ky["ma20Pct"], round((79 / (sum(range(60, 80)) / 20) - 1) * 100, 1))

        fin = rows["2881"]  # 金融業：三率 null；沒有族群 → 同產業別年增中位數
        self.assertEqual((fin["gm"], fin["om"], fin["omLY"], fin["group"], fin["chip"]), (None, None, None, "", 55))
        self.assertEqual((fin["yoy"], fin["groupMedYoy"], rows["2882"]["groupMedYoy"]), (10.0, 20.0, 20.0))
        self.assertEqual((rows["2357"]["ym"], rows["2357"]["yoy"], rows["2357"]["groupMedYoy"]), ("2026-10", 50.0, 50.0))

        new = rows["6999"]  # 新上市：沒有去年同月 → 年增、營收分數 null
        self.assertEqual((new["yoy"], new["streak"], new["turnYm"], new["revScore"], new["nextLowYi"], new["close"]), (None, 0, None, None, None, None))

    def test_sort_score_then_yoy_nulls_last(self) -> None:
        data = module.payload()
        idx = {f: i for i, f in enumerate(data["fields"])}
        self.assertEqual([(r[idx["code"]], r[idx["revScore"]]) for r in data["rows"]],
                         [("7717", 4.5), ("4916", 4.2), ("2357", 2.3), ("2882", 1.4), ("2881", 0.6), ("6999", None)])
        recs = [{"code": "A", "revScore": 3.0, "yoy": 10.0}, {"code": "B", "revScore": None, "yoy": 99.0}, {"code": "C", "revScore": 3.0, "yoy": 50.0},
                {"code": "D", "revScore": 3.0, "yoy": None}, {"code": "E", "revScore": 4.0, "yoy": -5.0}, {"code": "F", "revScore": None, "yoy": None}]
        self.assertEqual([r["code"] for r in sorted(recs, key=module._sort_key)], ["E", "C", "A", "D", "B", "F"])   # 同分照年增，null 放最後

    def test_cache_until_data_changes(self) -> None:
        first = module.payload()
        self.assertIs(module.payload(), first)                              # 資料沒變：10 分鐘內直接回快取
        with database.get_connection() as c:
            c.execute("""INSERT INTO revenue_month (code, ym, market, name, industry, rev, prev_rev, last_year_rev)
                         VALUES ('2357', '2026-11', 'TSE', '華碩', '電腦及週邊設備業', 1_200_000, 1_500_000, 1_000_000)""")
        second = module.payload()
        self.assertIsNot(second, first)
        rows = self.rows(second)
        self.assertEqual((rows["2357"]["ym"], rows["4916"]["groupMedYoy"]), ("2026-11", round((69.5 + 20.0) / 2, 1)))

    def test_cache_refreshes_when_card_fetched_finmind(self) -> None:
        """2026-12-17：有人點開營收卡新抓了 FinMind（revenue_chart_cache 變了）→ 名單也重算，跟卡片的連續成長一樣。"""
        first = module.payload()
        self.assertEqual((self.rows(first)["7717"]["streak"], self.rows(first)["7717"]["turnYm"]), (7, "2026-05"))
        chart = {ym: v * 1e8 for ym, v in yi_months(REV_7717).items() if ym < "2026-07"}
        chart["2025-04"] = 0.9e8                                             # 去年 4 月更正成 0.9 億：2026-04 的 0.95 億也算成長
        with database.get_connection() as c:
            c.execute("INSERT OR REPLACE INTO revenue_chart_cache (code, fetched_at, revenue, closes) VALUES ('7717', '2026-12-17T11:00:00+08:00', ?, '{}')",
                      (json.dumps(chart),))
        second = module.payload()
        self.assertIsNot(second, first)
        row = self.rows(second)["7717"]
        self.assertEqual((row["streak"], row["turnYm"]), (8, "2026-04"))
        self.assertEqual((module.card("7717")["streak"], module.card("7717")["turnYm"]), (8, "2026-04"))

    def test_card_matches_hunt_row(self) -> None:
        rows = self.rows(module.payload())
        shared = [f for f in module.FIELDS if f in module.CARD_FIELDS and f != "y3"]
        for code in ("4916", "7717", "2881", "6999"):
            card = module.card(code)
            self.assertEqual(list(card), module.CARD_FIELDS)
            self.assertEqual({f: card[f] for f in shared}, {f: rows[code][f] for f in shared}, code)
            self.assertEqual(card["y3"][-1]["yoy"] if card["y3"] else None, rows[code]["y3"])
        card = module.card("4916")
        self.assertEqual(card["y3"], [{"ym": "2026-09", "yoy": 70.6}, {"ym": "2026-10", "yoy": 112.7}, {"ym": "2026-11", "yoy": 69.5}])
        self.assertEqual((card["nextLow"], card["closeDate"], card["season"], card["seasonLY"], card["note"], card["groupN"]),
                         ({"ym": "2026-12", "yi": 4.03}, "2026-12-16", "2026Q3", "2025Q3", "出貨增加", 1))
        self.assertEqual(card["revParts"], {"yoy": 1.0, "streak": 1.0, "cum": 1.0, "accel": 0.16, "margin": 1.0})
        self.assertEqual(module.card("2881")["groupN"], 2)
        self.assertIsNone(module.card("1234"))                               # 沒有任何營收資料

    def test_empty(self) -> None:
        with database.get_connection() as c:
            c.execute("DELETE FROM revenue_month")
        data = module.payload()
        self.assertEqual((data["status"], data["rows"], data["fields"]), ("empty", [], module.FIELDS))


if __name__ == "__main__":
    unittest.main()
