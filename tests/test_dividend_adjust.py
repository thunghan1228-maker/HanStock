"""除權息還原：兩邊官方表解析、事件存取（只算新增／有變）、還原只動均線分數不動其他特徵、抓資料的月份切法。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import database
import dividend_adjust as module
import heilong_backtest

TWSE_PAYLOAD = {
    "stat": "OK",
    "fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息", "漲停價格", "跌停價格"],
    "data": [
        ["114年10月21日", "2330", "台積電", "1,500.00", "1,495.00", "5.00", "息", "1,644.50", "1,345.50"],
        ["114年10月22日", "1101", "台泥", "30.00", "30.00", "0.00", "息", "33.00", "27.00"],          # 沒變動：不收
        ["114年10月22日", "1234", "怪怪", "100.00", "20.00", "80.00", "權", "22.00", "18.00"],         # 因子 0.2：資料怪，不收
        ["114年10月23日", "2412", "中華電", "--", "119.00", "1.00", "息", "130", "110"],               # 沒有前收盤價：不收
        ["114年10月24日", "1711", "永光", "44.65", "43.75", "0.90", "權", "48", "39"],                 # 除權（股票股利）：老師不還原，不收
        ["114年10月24日", "6874", "倍力", "83.60", "73.27", "10.33", "權息", "90", "66"],              # 除權息：同上不收
    ],
}
TPEX_PAYLOAD = {
    "tables": [{
        "fields": ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息"],
        "data": [["114/07/09", "6173", "信昌電", "273.00", "271.20", "0.000000", "1.80", "1.80", "除息"]],
    }]
}
MIRROR_PAYLOAD = {"year": 2026, "fields": TPEX_PAYLOAD["tables"][0]["fields"], "data": TPEX_PAYLOAD["tables"][0]["data"]}


class ParseTests(unittest.TestCase):
    def test_twse(self) -> None:
        rows = module.parse_table(TWSE_PAYLOAD, source="twse")
        self.assertEqual([(r["code"], r["date"], r["prevClose"], r["refPrice"]) for r in rows][0], ("2330", "2025-10-21", 1500.0, 1495.0))
        self.assertAlmostEqual(rows[0]["factor"], 1495 / 1500)
        self.assertEqual(rows[0]["note"], "息")
        self.assertEqual([r["code"] for r in rows], ["2330", "1711", "6874"])   # 除權、除權息也存（K 線圖還原日線用）；因子怪、沒變動、沒前收的不收
        self.assertEqual([r["note"] for r in rows], ["息", "權", "權息"])

    def test_tpex_raw_and_mirror(self) -> None:
        for payload in (TPEX_PAYLOAD, MIRROR_PAYLOAD):
            rows = module.parse_table(payload, source="tpex")
            self.assertEqual([(r["code"], r["date"], r["factor"] < 1) for r in rows], [("6173", "2025-07-09", True)])

    def test_bad_payloads(self) -> None:
        for payload in (None, [], {}, {"fields": ["a"], "data": []}, {"stat": "很抱歉，沒有符合條件的資料!"}):
            self.assertEqual(module.parse_table(payload, source="twse"), [])

    def test_date_formats(self) -> None:
        for text in ("114年10月21日", "114/10/21", "1141021", "20251021", "2025-10-21", " 114年 10月 21日 "):
            self.assertEqual(module._date(text), "2025-10-21", text)
        self.assertIsNone(module._date("--"))
        self.assertIsNone(module._date("114年13月01日"))


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_save_and_load(self) -> None:
        events = module.parse_table(TWSE_PAYLOAD, source="twse") + module.parse_table(TPEX_PAYLOAD, source="tpex")
        self.assertEqual(module.save_events(events), 4)                       # 2330 除息、1711 除權、6874 除權息、6173 除息
        self.assertEqual(module.save_events(events), 0)                       # 一樣的資料再寫：沒有「變」
        changed = [{**events[0], "refPrice": 1494.0}]
        self.assertEqual(module.save_events(changed), 1)                      # 參考價變了：算一筆
        loaded = module.load_events()
        self.assertEqual(set(loaded), {"2330", "6173"})
        self.assertAlmostEqual(loaded["2330"][0][1], 1494 / 1500, places=6)
        self.assertEqual(list(module.load_events(["6173"])), ["6173"])
        self.assertEqual(module.last_event_date(), "2025-10-24")                # 最後一筆是除權（永光、倍力 10/24）
        self.assertEqual(module.event_counts()["twse"]["n"], 3)

    def test_exchange_base_price(self) -> None:
        """交易所的開盤基準價：兩邊欄位名稱不同；晚一點才有也會補上，但還原價沒有變所以不算「變」。"""
        twse = {"fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息", "漲停價格", "跌停價格", "開盤競價基準", "減除股利參考價"],
                "data": [["115年07月09日", "9101", "測試", "1,000.00", "940.00", "60.00", "權", "1,100.00", "900.00", "1,000.00", "1,000.00"]]}
        tpex = {"fields": ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息", "漲停價", "跌停價", "開始交易基準價", "減除股利參考價"],
                "data": [["115/07/10", "9102", "測試", "50.00", "47.10", "2.90", "0.00", "2.90", "除權", "55.00", "45.00", "50.00", "50.00"]]}
        events = module.parse_table(twse, source="twse") + module.parse_table(tpex, source="tpex")
        self.assertEqual([(e["code"], e["refPrice"], e["basePrice"]) for e in events], [("9101", 940.0, 1000.0), ("9102", 47.1, 50.0)])
        self.assertEqual({e["basePrice"] for e in module.parse_table(TWSE_PAYLOAD, source="twse")}, {None})                 # 沒有這一欄
        for odd in ("--", "", "0.00", "5.00", "9,999,999.00", "nan"):                                                       # 沒有、打錯、欄位跑掉：當作沒有
            row = [*twse["data"][0][:9], odd, ""]
            self.assertEqual([e["basePrice"] for e in module.parse_table({**twse, "data": [row]}, source="twse")], [None], odd)
        self.assertEqual(module.save_events([{**e, "basePrice": None} for e in events]), 2)
        self.assertEqual(module.recent_events("2026-07-10")["9102"], [("2026-07-10", 50.0, 0.942, None)])
        self.assertEqual(module.save_events(events), 0)
        self.assertEqual(module.recent_events("2026-07-10")["9102"], [("2026-07-10", 50.0, 0.942, 50.0)])
        self.assertEqual(module.save_events([{**e, "basePrice": None} for e in events]), 0)                                  # 這次沒抓到：留著原來的
        self.assertEqual(module.recent_events("2026-07-09"), {"9101": [("2026-07-09", 1000.0, 0.94, 1000.0)]})               # 還沒到的不給
        self.assertEqual(module.recent_events("2026-07-30"), {})                                                             # 太久以前的不給
        self.assertEqual(module.event_counts()["tpex"]["base"], 1)

    def test_very_large_stock_dividend_needs_a_matching_base_price(self) -> None:
        # 2026-12-26：配股配到參考價只剩兩成四是真的有過；只有交易所的開盤基準價也對得上才收
        fields = ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息", "漲停價", "跌停價", "開始交易基準價", "減除股利參考價"]

        def parse(ref: str, base: str) -> list[dict]:
            row = ["115/07/10", "9102", "測試", "400.00", ref, "0", "0.00", "0", "除權", "0", "0", base, base]
            return module.parse_table({"fields": fields, "data": [row]}, source="tpex")

        good = parse("96.00", "96.10")
        self.assertEqual([(e["factor"], e["basePrice"]) for e in good], [(0.24, 96.1)])
        for ref, base in (("96.00", "--"), ("96.00", "120.00"), ("30.00", "30.00")):       # 沒有基準價、對不上、低到不可能
            self.assertEqual(parse(ref, base), [], (ref, base))
        module.save_events(good)
        self.assertEqual(module.load_events(["9102"], include_rights=True), {"9102": [("2026-07-10", 0.24)]})

    def test_share_ratio_from_the_otc_table(self) -> None:
        fields = ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息", "現金股利", "每仟股無償配股"]
        row = ["115/07/10", "9103", "測試", "60.00", "50.00", "9.0", "1.00", "10.0", "除權息", "1.00000000", "180.00000000"]
        event, = module.parse_table({"fields": fields, "data": [row]}, source="tpex")
        self.assertEqual(event["shareRatio"], 1.18)
        self.assertEqual([module._share_ratio(v) for v in ("0.00000000", "2,000.50000000", "--", "", "-5", "99999")], [1.0, 3.0005, None, None, None, None])
        self.assertEqual({e["shareRatio"] for e in module.parse_table(TWSE_PAYLOAD, source="twse")}, {None})                 # 證交所沒有這一欄

        def stored():
            with database.get_connection() as connection:
                return tuple(connection.execute("SELECT base_price, share_ratio FROM dividend_events WHERE stock_code = '9103'").fetchone())

        self.assertEqual(module.save_events([{**event, "shareRatio": None, "basePrice": 50.0}]), 1)
        self.assertEqual(stored(), (50.0, None))
        before = module.events_version()
        with patch.object(module, "_now", return_value="9999-01-01T00:00:00+08:00"):
            self.assertEqual(module.save_events([event]), 0)                                  # 之後才補到配股率：還原價沒變不算「變」，基準價留著
        self.assertEqual(stored(), (50.0, 1.18))
        self.assertNotEqual(module.events_version(), before)
        self.assertEqual(module.save_events([{**event, "shareRatio": None}]), 0)
        self.assertEqual(stored(), (50.0, 1.18))

    def test_a_database_from_before_the_base_price_gets_the_column(self) -> None:
        with database.get_connection() as connection:
            connection.execute("""CREATE TABLE dividend_events (stock_code TEXT NOT NULL, ex_date TEXT NOT NULL, prev_close REAL NOT NULL, ref_price REAL NOT NULL, factor REAL NOT NULL,
                                  source TEXT NOT NULL, note TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (stock_code, ex_date))""")
            connection.execute("INSERT INTO dividend_events VALUES ('9101', '2026-07-09', 100, 94, 0.94, 'twse', '權', 'x')")
        module.prepare()                                                                                                     # 開機先加好；叫兩次也沒事
        module.prepare()
        with database.get_connection() as connection:
            self.assertIn("base_price", [r[1] for r in connection.execute("PRAGMA table_info(dividend_events)")])
        self.assertEqual(module.recent_events("2026-07-09"), {"9101": [("2026-07-09", 100.0, 0.94, None)]})
        self.assertEqual(module.save_events([{"code": "9101", "date": "2026-07-09", "prevClose": 100.0, "refPrice": 94.0, "basePrice": 100.0, "source": "twse", "note": "權"}]), 0)
        self.assertEqual(module.recent_events("2026-07-09"), {"9101": [("2026-07-09", 100.0, 0.94, 100.0)]})

    def test_few_codes_read_only_their_rows(self) -> None:
        """只要幾檔時只讀那幾檔（開一檔日K 不能把全市場的除權息整張讀進來），結果跟整張讀再挑一樣。"""
        module.save_events([{"code": str(1000 + i), "date": f"2025-{1 + i % 12:02d}-10", "prevClose": 100.0, "refPrice": 99.0 - i % 5, "source": "twse"} for i in range(700)])
        whole, real, seen = module.load_events(), module.get_connection, []

        def traced():
            connection = real()
            connection.set_trace_callback(seen.append)
            return connection

        with patch.object(module, "get_connection", traced):
            self.assertEqual(module.load_events([" 1005", "1690", "9999"]), {c: whole[c] for c in ("1005", "1690")})
            self.assertTrue([q for q in seen if "FROM dividend_events" in q and "stock_code IN" in q], seen)
            self.assertEqual(module.load_events([]), {})
            self.assertEqual(module.load_events(whole), whole)      # 檔數多：照舊整張讀
            self.assertEqual(module.load_events(["1005"], skip_sources=["twse"]), {})

    def test_rights_events_only_when_asked(self) -> None:
        """除權、除權息存起來，但預設（均線分數、細產業指數）不用；K 線圖還原日線用 include_rights=True。"""
        self.assertFalse(module.has_rights_events())
        module.save_events(module.parse_table(TWSE_PAYLOAD, source="twse"))
        self.assertTrue(module.has_rights_events())
        self.assertEqual(set(module.load_events()), {"2330"})
        self.assertEqual(set(module.load_events(include_rights=True)), {"2330", "1711", "6874"})
        self.assertEqual(set(module.score_events()), {"2330"})

    def test_adjust_closes(self) -> None:
        module.save_events([{"code": "2330", "date": "2025-10-21", "prevClose": 100.0, "refPrice": 90.0, "source": "twse"}])
        out = module.adjust_closes({"2330": [100.0, 100.0, 90.0], "1101": [10.0, 10.0, 10.0]},
                                   {"2330": ["2025-10-17", "2025-10-20", "2025-10-21"], "1101": ["2025-10-17", "2025-10-20", "2025-10-21"]})
        self.assertEqual(out["2330"], [90.0, 90.0, 90.0])      # 除息日以前乘 0.9，除息日當天不動
        self.assertEqual(out["1101"], [10.0, 10.0, 10.0])

    def test_score_events_undo_cash_reduction_only(self) -> None:
        """均線分數用的事件＝除息因子＋現金減資（含退還股款）的反向因子；彌補虧損等其他減資不動（照常還原）。"""
        import price_adjust

        price_adjust.save_events([
            {"code": "6173", "date": "2026-10-19", "prevClose": 284.0, "refPrice": 301.49, "kind": "reduction", "source": "tpex", "note": "現金減資"},
            {"code": "1516", "date": "2026-10-27", "prevClose": 18.55, "refPrice": 24.73, "kind": "reduction", "source": "twse", "note": "彌補虧損"},
            {"code": "1563", "date": "2026-09-07", "prevClose": 66.0, "refPrice": 84.66, "kind": "reduction", "source": "twse", "note": "退還股款"},   # 證交所的現金減資：老師 11/04 也沒還原
        ])
        module.save_events([{"code": "6173", "date": "2026-07-09", "prevClose": 273.0, "refPrice": 271.2, "source": "twse"}])   # （測試用：當成上市的除息）
        out = module.score_events(["6173", "1516", "1563"])
        self.assertEqual(set(out), {"6173", "1563"})
        self.assertAlmostEqual(out["1563"][0][1], 66.0 / 84.66, places=6)
        self.assertEqual([d for d, _f in out["6173"]], ["2026-07-09", "2026-10-19"])
        self.assertAlmostEqual(out["6173"][1][1], 284.0 / 301.49, places=6)          # 反向：1 ÷ (301.49/284)
        # 已套分割減資還原的價格（10/19 以前乘 1.0616）再乘反向因子 → 回到沒還原的價格
        adjusted = [("2026-10-16", 301.49, 301.49, 301.49, 301.49, 1), ("2026-10-19", 301.49, 301.49, 301.49, 301.49, 1)]
        back = module.adjust(adjusted, [e for e in out["6173"] if e[0] == "2026-10-19"])
        self.assertAlmostEqual(back[0][4], 301.49 * 284.0 / 301.49, places=3)
        self.assertEqual(back[1][4], 301.49)

    def test_score_events_skip_tpex_dividends(self) -> None:
        """均線分數只還原上市（證交所）的除息；上櫃（櫃買）的除息照樣存、但算分數不用（老師 11/06：力新 8/27、東友 6/29 沒還原）。"""
        module.save_events([
            {"code": "5202", "date": "2026-08-27", "prevClose": 12.05, "refPrice": 11.85, "source": "tpex", "note": "除息"},
            {"code": "3029", "date": "2026-03-19", "prevClose": 100.0, "refPrice": 95.34, "source": "twse", "note": "息"},
        ])
        self.assertEqual(set(module.load_events()), {"5202", "3029"})                       # 事件本身都在
        self.assertEqual(set(module.load_events(skip_sources=["tpex"])), {"3029"})
        self.assertEqual(set(module.score_events()), {"3029"})                              # 算分數的只有上市的
        self.assertEqual(set(module.score_events(["5202"])), set())

    def test_refresh_months_and_errors(self) -> None:
        calls = []

        def fetcher(url, params):
            calls.append((params["startDate"], params["endDate"]))
            if params["startDate"] == "20251101":
                raise RuntimeError("被擋")
            return TWSE_PAYLOAD

        out = module.refresh(date(2025, 10, 5), date(2025, 12, 10), fetcher=fetcher, mirror=lambda y: MIRROR_PAYLOAD, sleep=lambda s: None)
        self.assertEqual(calls, [("20251001", "20251031"), ("20251101", "20251130"), ("20251201", "20251210")])
        self.assertEqual((out["twse"], out["tpex"], out["changed"]), (6, 1, 4))   # 同一檔同一天只存一筆：twse 兩個月各 3 筆（息、權、權息）只算新增 3 筆＋tpex 1 筆
        self.assertEqual(len(out["errors"]), 1)
        self.assertIn("2025-11", out["errors"][0])

    def test_refresh_next_year_404_is_not_published_yet(self) -> None:
        # 2026-12-11 例行檢查：12 月問明年（2027）的櫃買檔案 404＝還沒公布，不算錯誤；今年的 404 還是錯誤
        import urllib.error

        def mirror(year):
            if year >= 2026:
                raise urllib.error.HTTPError(f"https://x/exdiv-{year}.json", 404, "Not Found", None, None)
            return MIRROR_PAYLOAD

        out = module.refresh(date(2025, 12, 1), date(2027, 1, 11), fetcher=lambda url, params: {}, mirror=mirror,
                             sleep=lambda s: None, current_year=2026)
        self.assertEqual(out["notPublished"], [2027])
        self.assertEqual(len(out["errors"]), 1)
        self.assertIn("TPEx 除權息 2026", out["errors"][0])
        self.assertEqual(out["tpex"], 1)
        # 不給 current_year：照舊算錯誤
        out = module.refresh(date(2027, 1, 1), date(2027, 1, 11), fetcher=lambda url, params: {}, mirror=mirror, sleep=lambda s: None)
        self.assertNotIn("notPublished", out)
        self.assertEqual(len(out["errors"]), 1)
        # 明年的其他錯誤（不是 404）照樣記
        def broken(year):
            raise urllib.error.HTTPError("https://x", 500, "Server Error", None, None)
        out = module.refresh(date(2027, 1, 1), date(2027, 1, 11), fetcher=lambda url, params: {}, mirror=broken,
                             sleep=lambda s: None, current_year=2026)
        self.assertEqual(len(out["errors"]), 1)

    def test_month_ranges(self) -> None:
        self.assertEqual(module.month_ranges(date(2025, 12, 20), date(2026, 1, 5)), [(date(2025, 12, 1), date(2025, 12, 31)), (date(2026, 1, 1), date(2026, 1, 5))])
        self.assertEqual(module.month_ranges(date(2026, 2, 3), date(2026, 2, 3)), [(date(2026, 2, 1), date(2026, 2, 3))])


class ScoreOnlyTests(unittest.TestCase):
    """還原只影響均線分數（score2／maBits／hiBits／align），漲跌幅、乖離、收盤價都還是原本的。"""

    def setUp(self) -> None:
        self.days = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(300)]
        # 一路小漲，倒數第 3 天除息 20 塊（價格 150 → 130）：沒還原時收盤掉到所有均線之下，還原後還是站在長均線之上
        closes = [100 + i * 0.5 for i in range(300)]
        for i in range(297, 300):
            closes[i] = closes[i] - 20
        self.bars = [(d, c, c, c, c, 1000) for d, c in zip(self.days, closes)]
        self.ex_date = self.days[297]

    def test_dividend_only_changes_score_fields(self) -> None:
        wanted = {self.days[-1]}
        raw = heilong_backtest.compute_features(self.bars, wanted)[self.days[-1]]
        prev_close = self.bars[296][4]
        events = {"AAAA": [(self.ex_date, (prev_close - 20) / prev_close)]}
        out = heilong_backtest.features_for("AAAA", self.bars, wanted, events)[self.days[-1]]
        self.assertGreater(out["score2"], raw["score2"])
        for key in ("close", "changePct", "bias", "hits20", "val5", "prevClose", "score"):
            self.assertEqual(out[key], raw[key], key)
        # 沒有事件的股票：跟原本一模一樣
        same = heilong_backtest.features_for("BBBB", self.bars, wanted, events)[self.days[-1]]
        self.assertEqual(same, raw)


if __name__ == "__main__":
    unittest.main()
