"""日K補到三年：上市逐日補（休市記下來、失敗會收工）、上櫃從鏡像補＋反推還原事件、官方還原表、推測事件、一輪流程。"""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import bars_history as module
import database
import dividend_adjust
import price_adjust

UTC = timezone.utc


def tse_rows(day: date, prices: dict[str, float]) -> list[dict]:
    return [{"stock_code": code, "stock_name": code, "market": "TSE", "time": datetime.combine(day, datetime.min.time(), tzinfo=UTC),
             "open": p, "high": p, "low": p, "close": p, "volume": 10} for code, p in prices.items()]


def filler(n: int = 500) -> dict[str, float]:
    """湊滿上市 500 檔，讓那天算「上市收齊」。"""
    return {f"{1000 + i}": 10.0 for i in range(n)}


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def bar_count(self, code: str | None = None) -> int:
        with database.get_connection() as c:
            if code:
                return c.execute("SELECT COUNT(*) FROM bars_1d WHERE stock_code = ?", (code,)).fetchone()[0]
            return c.execute("SELECT COUNT(*) FROM bars_1d").fetchone()[0]


class TseTests(BaseCase):
    def test_backfill_marks_holidays_and_skips_done_days(self) -> None:
        calls: list[date] = []

        def fetcher(day: date) -> list[dict]:
            calls.append(day)
            if day == date(2024, 2, 28):   # 和平紀念日：證交所回空
                return []
            return tse_rows(day, {**filler(), "2330": 600.0})

        result = module.backfill_tse(date(2024, 2, 26), date(2024, 2, 29), fetcher=fetcher, delay=0, sleep=lambda s: None)
        self.assertEqual(result["todo"], 4)
        self.assertEqual(result["closed"], 1)
        self.assertEqual(self.bar_count("2330"), 3)
        calls.clear()
        again = module.backfill_tse(date(2024, 2, 26), date(2024, 2, 29), fetcher=fetcher, delay=0, sleep=lambda s: None)
        self.assertEqual(again["todo"], 0)          # 收齊的、記下的休市日都不再問
        self.assertEqual(calls, [])

    def test_backfill_stops_after_too_many_failures(self) -> None:
        def fetcher(day: date) -> list[dict]:
            raise RuntimeError("FOR SECURITY REASONS")

        with patch.object(module, "TWSE_MAX_FAILURES", 3):
            result = module.backfill_tse(date(2024, 3, 4), date(2024, 3, 29), fetcher=fetcher, delay=0, sleep=lambda s: None)
        self.assertEqual(result["failures"], 3)
        self.assertIn("stopped", result)


class OtcMirrorTests(BaseCase):
    def test_backfill_tse_leaves_today_out_until_the_close(self):
        """盤中的當天日K是半套，補歷史時也不能寫進去。"""
        calls = []
        with patch.object(module, "_session_open", lambda day: day == date(2024, 3, 5)):
            module.backfill_tse(date(2024, 3, 4), date(2024, 3, 6), fetcher=lambda day: calls.append(day) or [], delay=0, sleep=lambda s: None)
        self.assertEqual(calls, [date(2024, 3, 4), date(2024, 3, 6)])

    def mirror(self, months: dict[str, dict]) -> callable:
        index = {"months": {ym: {"days": len(m["days"]), "first": min(m["days"]), "last": max(m["days"])} for ym, m in months.items()}}
        files = {"quotes/index.json": json.dumps(index).encode()}
        for ym, m in months.items():
            files[f"quotes/{ym}.json.gz"] = gzip.compress(json.dumps(m).encode())

        def raw(url: str) -> bytes:
            name = url.split("/tpex/", 1)[1].split("?", 1)[0]
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        return raw

    def test_import_and_quote_events(self) -> None:
        days = [date(2024, 1, 22), date(2024, 1, 23), date(2024, 1, 24), date(2024, 1, 25), date(2024, 1, 26), date(2024, 1, 29),
                date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1), date(2024, 2, 2), date(2024, 2, 5)]
        for d in days:   # 上市那幾天都有開盤
            database_rows = tse_rows(d, filler())
            from official_daily_bars import _save_day

            _save_day(database_rows)
        jan = {"month": "2024-01", "days": {}}
        feb = {"month": "2024-02", "days": {}}
        for d in days:
            rows = [["6488", "環球晶", 579.0, 584.0, 574.0, 579.0, 0.0, 679837]]
            if d <= date(2024, 1, 24):
                rows.append(["3064", "泰偉", 10.65, 10.65, 10.65, 10.65, 0.0, 1000])   # 1/25 起停止買賣
            if d == date(2024, 2, 5):
                rows.append(["3064", "泰偉", 5.3, 5.4, 5.3, 5.4, 0.08, 8170000])   # 面額變更一拆二恢復：參考價 5.32
            (jan if d.month == 1 else feb)["days"][d.isoformat()] = rows
        raw = self.mirror({"2024-01": jan, "2024-02": feb})
        result = module.import_otc_from_mirror(date(2024, 1, 1), date(2024, 2, 29), raw=raw)
        self.assertIsNone(result["error"])
        self.assertEqual(result["monthsDone"], 2)
        self.assertEqual(self.bar_count("6488"), 11)
        self.assertEqual(self.bar_count("3064"), 4)
        with database.get_connection() as c:
            vol = c.execute("SELECT volume FROM bars_1d WHERE stock_code = '3064' AND bar_time LIKE '2024-02-05%'").fetchone()[0]
            market = c.execute("SELECT market FROM stocks WHERE stock_code = '3064'").fetchone()[0]
        self.assertEqual((vol, market), (8170, "OTC"))      # 股 → 張
        events = price_adjust.load_events()
        self.assertEqual(list(events), ["3064"])
        self.assertEqual(events["3064"][0], ("2024-02-05", 0.5))
        # 鏡像沒變：下一輪整個月跳過
        again = module.import_otc_from_mirror(date(2024, 1, 1), date(2024, 2, 29), raw=raw)
        self.assertEqual(again["months"], 0)

    def test_index_unreachable(self) -> None:
        def raw(url: str) -> bytes:
            raise OSError("down")

        result = module.import_otc_from_mirror(date(2024, 1, 1), date(2024, 2, 29), raw=raw)
        self.assertIn("鏡像索引抓不到", result["error"])
        self.assertIn("鏡像索引抓不到", module.repair_otc_from_mirror(date(2026, 10, 7), raw=raw)["error"])

    def test_repair_overwrites_bars_that_disagree_with_mirror(self) -> None:
        # 2026-10-07 實際狀況：上櫃 9/07 存成 9/04 的行情（一模一樣），鏡像裡是真的 9/07
        from official_daily_bars import _save_day

        def otc(day: date, o: float, h: float, l: float, c: float, volume: int) -> dict:
            return {"stock_code": "6173", "stock_name": "信昌電", "market": "OTC", "time": datetime.combine(day, datetime.min.time(), tzinfo=UTC),
                    "open": o, "high": h, "low": l, "close": c, "volume": volume}

        _save_day([otc(date(2026, 9, 4), 260.0, 265.0, 254.5, 260.5, 18478), otc(date(2026, 9, 7), 260.0, 265.0, 254.5, 260.5, 18478),
                   otc(date(2026, 10, 7), 280.0, 281.0, 279.0, 280.0, 100)])
        sep = {"month": "2026-09", "days": {
            "2026-09-04": [["6173", "信昌電", 260.0, 265.0, 254.5, 260.5, 19.5, 18478287], ["9999", "沒存過", 10.0, 10.0, 10.0, 10.0, 0.0, 1000]],
            "2026-09-07": [["6173", "信昌電", 273.5, 286.5, 273.0, 286.5, 26.0, 12484573]],
        }}
        octo = {"month": "2026-10", "days": {"2026-10-07": [["6173", "信昌電", 1.0, 1.0, 1.0, 1.0, 0.0, 1000]]}}
        raw = self.mirror({"2026-09": sep, "2026-10": octo})
        result = module.repair_otc_from_mirror(date(2026, 10, 7), raw=raw)
        self.assertIsNone(result["error"])
        self.assertEqual((result["repaired"], result["days"]), (1, {"2026-09-07": 1}))
        with database.get_connection() as c:
            rows = {r[0][:10]: tuple(r[1:]) for r in c.execute(
                "SELECT bar_time, open, high, low, close, volume FROM bars_1d WHERE stock_code = '6173' ORDER BY bar_time").fetchall()}
            unknown = c.execute("SELECT COUNT(*) FROM bars_1d WHERE stock_code = '9999'").fetchone()[0]
        self.assertEqual(rows["2026-09-07"], (273.5, 286.5, 273.0, 286.5, 12485))   # 12,484,573 股 → 四捨五入（2026-12-11 例行檢查）
        self.assertEqual(rows["2026-09-04"], (260.0, 265.0, 254.5, 260.5, 18478))   # 對得上的不動（量也不動）
        self.assertEqual(rows["2026-10-07"], (280.0, 281.0, 279.0, 280.0, 100))     # 今天不核對
        self.assertEqual(unknown, 0)                                                 # 只修已經有的，缺的交給 import
        self.assertEqual(module.repair_otc_from_mirror(date(2026, 10, 7), raw=raw)["repaired"], 0)

    def test_repair_fills_rows_the_mirror_has_but_the_db_lacks(self) -> None:
        # 2026-10-20 信昌電（6173）日K停在 10/06：鏡像 10/19、10/20 有、DB 沒有，上櫃整體算收齊所以 import 不會補
        from official_daily_bars import _save_day

        def otc(day: date, code: str, c: float) -> dict:
            return {"stock_code": code, "stock_name": code, "market": "OTC", "time": datetime.combine(day, datetime.min.time(), tzinfo=UTC),
                    "open": c, "high": c, "low": c, "close": c, "volume": 100}

        _save_day([otc(date(2026, 10, 6), "6173", 284.0), otc(date(2026, 10, 19), "2330", 1.0)])
        month = {"month": "2026-10", "days": {
            "2026-10-06": [["6173", "信昌電", 284.0, 284.0, 284.0, 284.0, 0.0, 1000]],
            "2026-10-19": [["6173", "信昌電", 271.5, 271.5, 271.5, 271.5, -12.5, 5000], ["9999", "沒存過", 10.0, 10.0, 10.0, 10.0, 0.0, 1000]],
            "2026-10-20": [["6173", "信昌電", 281.0, 283.5, 279.5, 282.5, 11.0, 738000]],
            "2026-10-21": [["6173", "信昌電", 282.0, 285.0, 280.0, 281.0, -1.5, 100000]],     # 非交易日（市場沒有開盤）
        }}
        raw = self.mirror({"2026-10": month})
        with patch.object(module, "market_days", return_value=["2026-10-06", "2026-10-19", "2026-10-20"]):
            result = module.repair_otc_from_mirror(date(2026, 10, 20), raw=raw)
        self.assertIsNone(result["error"])
        self.assertEqual(result["filledDays"], {"2026-10-19": 2, "2026-10-20": 1})   # 今天 10/20 跟前一天鏡像（10/19）的價格不同 → 也補
        with database.get_connection() as c:
            rows = {r[0][:10]: tuple(r[1:]) for r in c.execute(
                "SELECT bar_time, open, high, low, close, volume FROM bars_1d WHERE stock_code = '6173' ORDER BY bar_time").fetchall()}
            unknown = c.execute("SELECT COUNT(*) FROM bars_1d WHERE stock_code = '9999'").fetchone()[0]
        self.assertEqual(rows["2026-10-19"], (271.5, 271.5, 271.5, 271.5, 5))
        self.assertEqual(rows["2026-10-20"], (281.0, 283.5, 279.5, 282.5, 738))
        self.assertNotIn("2026-10-21", rows)                              # 市場沒開盤的日子不補
        self.assertEqual(unknown, 1)                                      # 沒存過的普通股也補（2026-12-26：新上櫃的一根日K都沒有）
        self.assertEqual(module.repair_otc_from_mirror(date(2026, 10, 20), raw=raw)["filled"], 0)   # 補過就不再補

    def test_repair_picks_up_new_listings_and_renamed_companies(self) -> None:
        # 2026-12-26 例行檢查：新上櫃的股票一根日K都沒有；改過名的公司還是舊名
        from official_daily_bars import _save_day

        def bar(code: str, name: str, market: str) -> dict:
            return {"stock_code": code, "stock_name": name, "market": market, "time": datetime(2026, 10, 16, tzinfo=UTC),
                    "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1}

        _save_day([bar("9901", "舊名字", "OTC"), bar("9902", "轉上市", "TSE"), bar("9903", "沒改名", "OTC")])
        quote = [10.0, 10.0, 10.0, 10.0, 0.0, 5000]
        month = {"month": "2026-10", "days": {
            "2026-10-16": [["9901", "舊名字", *quote], ["9903", "沒改名", *quote]],
            "2026-10-19": [["9901", "新名字*", *quote], ["9902", "轉上市", *quote], ["9903", "沒改名", *quote], ["9904", "新上櫃", *quote],
                           ["99041", "可轉債", *quote], ["990401", "權證", *quote], ["0099", "ETF", *quote]],
        }}
        with patch.object(module, "market_days", return_value=["2026-10-16", "2026-10-19"]):
            result = module.repair_otc_from_mirror(date(2026, 10, 20), raw=self.mirror({"2026-10": month}))
        self.assertEqual((result["filledDays"], result["renamed"]), ({"2026-10-19": 3}, 1))     # 9901、9903、新上櫃的 9904
        with database.get_connection() as c:
            stocks = {r[0]: (r[1], r[2]) for r in c.execute("SELECT stock_code, stock_name, market FROM stocks").fetchall()}
            days = {r[0]: r[1] for r in c.execute("SELECT stock_code, COUNT(*) FROM bars_1d GROUP BY stock_code").fetchall()}
        self.assertEqual(stocks["9901"], ("新名字", "OTC"))
        self.assertEqual(stocks["9904"], ("新上櫃", "OTC"))
        self.assertEqual(days, {"9901": 2, "9902": 1, "9903": 2, "9904": 1})                     # 上市的、可轉債、權證、ETF 都不動
        with patch.object(module, "market_days", return_value=["2026-10-16", "2026-10-19"]):
            again = module.repair_otc_from_mirror(date(2026, 10, 20), raw=self.mirror({"2026-10": month}))
        self.assertEqual((again["filled"], again.get("renamed")), (0, None))

    def test_reference_price_after_days_without_a_trade(self) -> None:
        # 2027-01-02 例行檢查：上櫃冷門股前幾天沒成交，官方漲跌是跟改過的參考價比；我們跟上一次成交的收盤比（-0.51% 對官方 -5.35%）
        import chips_daily
        from official_daily_bars import _save_day

        def bar(code: str, day: int, close: float) -> dict:
            return {"stock_code": code, "stock_name": code, "market": "OTC", "time": datetime(2026, 10, day, tzinfo=UTC),
                    "open": close, "high": close, "low": close, "close": close, "volume": 1}

        def quote(code: str, close: float, change: float | None) -> list:
            return [code, code, close, close, close, close, change, 1000]

        # 9901＝停兩天再成交，參考價從 19.7 改成 20.7；9902＝每天都有成交；9903＝停一天，官方寫 0（不比價）；9904＝停一天，參考價沒改
        traded = {"9901": {15: (19.7, 0.1), 20: (19.6, -1.1)}, "9902": {15: (50.0, 1.0), 16: (51.0, 1.0), 19: (51.0, 0.0), 20: (52.0, 1.0)},
                  "9903": {16: (30.0, 0.5), 20: (29.0, 0.0)}, "9904": {16: (40.0, 0.5), 20: (42.0, 2.0)}}
        _save_day([bar(code, d, c) for code, days in traded.items() for d, (c, _chg) in days.items()])
        month = {"month": "2026-10", "days": {f"2026-10-{d}": [quote(code, *days[d]) for code, days in traded.items() if d in days]
                                              + [["9905", "沒成交", None, None, None, None, None, 0]] for d in (15, 16, 19, 20)}}
        codes = sorted(traded)
        before = chips_daily.daily_quotes("2026-10-20", codes)
        self.assertEqual(before["9901"]["changePct"], -0.51)
        with patch.object(module, "market_days", return_value=list(month["days"])):
            result = module.repair_otc_from_mirror(date(2026, 10, 20), raw=self.mirror({"2026-10": month}))
            self.assertEqual(module.repair_otc_from_mirror(date(2026, 10, 20), raw=self.mirror({"2026-10": month}))["idleRefs"], 1)   # 再跑一次一樣
        self.assertEqual(result["idleRefs"], 1)
        after = chips_daily.daily_quotes("2026-10-20", codes)
        self.assertEqual((after["9901"]["prevClose"], after["9901"]["changePct"]), (20.7, -5.31))
        self.assertEqual({c: after[c] for c in codes[1:]}, {c: before[c] for c in codes[1:]})                # 其他檔不變
        self.assertEqual(price_adjust.load_events(["9901"]), {})                                            # 不是分割、減資：日K 不還原

    def test_repair_does_not_fill_todays_row_when_it_equals_yesterdays_quote(self) -> None:
        from official_daily_bars import _save_day

        _save_day([{"stock_code": "6173", "stock_name": "信昌電", "market": "OTC", "time": datetime(2026, 10, 6, tzinfo=UTC),
                    "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1}])
        month = {"month": "2026-10", "days": {
            "2026-10-19": [["6173", "信昌電", 271.5, 272.0, 270.0, 271.0, 0.0, 5000]],
            "2026-10-20": [["6173", "信昌電", 271.5, 272.0, 270.0, 271.0, 0.0, 5000]],     # 鏡像抓太早、拿到前一天的行情
        }}
        raw = self.mirror({"2026-10": month})
        with patch.object(module, "market_days", return_value=["2026-10-19", "2026-10-20"]):
            result = module.repair_otc_from_mirror(date(2026, 10, 20), raw=raw)
        self.assertEqual(result["filledDays"], {"2026-10-19": 1})


class EventTests(BaseCase):
    def test_official_events_and_inference(self) -> None:
        twse = {
            module.TWSE_REDUCTION_URL: {"stat": "OK", "fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價"],
                                        "data": [["113/01/22", "3432", "台端", "10.65", "19.69"]]},
            module.TWSE_PAR_URL: {"stat": "OK", "fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價"],
                                  "data": [["113/11/11", "8476", "台境", "58.80", "29.40"]]},
            module.TWSE_ETF_SPLIT_URL: {"stat": "OK", "fields": ["恢復買賣日期", "ETF代號", "名稱", "分割(反分割)", "停止買賣前收盤價格", "恢復買賣參考價", "漲停價格"],
                                        "data": [["113/11/26", "00T01", "編的", "分割", "245.30", "35.04", "38.54"], ["113/12/11", "00T02", "編的", "反分割", "3.28", "22.96", "9,999.95"]]},
        }

        def fetcher(url: str, params: dict) -> dict:
            return twse[url] if params["startDate"].startswith("2024") else {"stat": "很抱歉，沒有符合條件的資料!"}

        def raw(url: str) -> bytes:
            if "revivt-2024" in url:
                return json.dumps({"fields": ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格"],
                                   "data": [["1130205", "3064", "10.65", "35.50"]]}).encode()
            raise FileNotFoundError(url)

        out = module.refresh_official_events(2024, 2025, fetcher=fetcher, raw=raw, sleep=lambda s: None)
        self.assertEqual((out["twse"], out["tpex"]), (4, 1))
        self.assertEqual(len(out["errors"]), 1)          # 2025 櫃買鏡像沒有那一年
        self.assertEqual(sorted(price_adjust.load_events()), ["00T01", "00T02", "3064", "3432", "8476"])
        self.assertEqual([round(price_adjust.load_events()[c][0][1], 3) for c in ("00T01", "00T02")], [0.143, 7.0])      # 一拆七、七併一：官方表的不用是整數倍清單裡的

        # 推測：0050 停止買賣 5 天後一拆四
        from official_daily_bars import _save_day

        days = [date(2025, 6, d) for d in (9, 10, 11, 12, 13, 16, 17, 18)]
        for d in days:
            prices = filler()
            if d <= date(2025, 6, 10):
                prices["0050"] = 188.65
            elif d == date(2025, 6, 18):
                prices["0050"] = 47.5
            _save_day(tse_rows(d, prices))
        self.assertEqual(module.infer_events(date(2025, 1, 1)), 1)
        self.assertEqual(price_adjust.load_events()["0050"], [("2025-06-18", 0.25)])
        self.assertEqual(module.infer_events(date(2025, 1, 1)), 0)   # 已經有事件：不重複


class DividendRefreshTests(BaseCase):
    def test_next_year_tpex_file_missing_is_not_an_error(self) -> None:
        # 2026-12-11 例行檢查：12/11 會問到 2027 的櫃買除權息檔（還沒出，鏡像 404），不要記成錯誤
        import urllib.error
        asked = []

        def raw(url: str) -> bytes:
            asked.append(url.split("?")[0].rsplit("/", 1)[-1])
            if "exdiv-2027" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
            return json.dumps({"year": 2026, "fields": [], "data": []}).encode("utf-8")

        out = module.refresh_dividends(date(2026, 11, 1), date(2026, 12, 11), fetcher=lambda url, params: {}, raw=raw, sleep=lambda s: None)
        self.assertEqual(asked, ["exdiv-2026.json", "exdiv-2027.json"])
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["notPublished"], [2027])


    FIELDS = ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息", "漲停價格", "跌停價格", "開盤競價基準"]
    ROWS = {"202609": ["115年09月02日", "9101", "測試", "900.00", "300.00", "600.00", "權", "330.00", "270.00", "300.00"],
            "202612": ["115年12月03日", "9102", "測試", "50.00", "48.00", "2.00", "息", "52.80", "43.20", "48.00"]}

    def refresh(self, today: date, *, broken: str = "", empty: str = "", empty_otc: bool = False) -> tuple[dict, list[str], list[float]]:
        """broken＝這個月證交所抓不到、empty＝這個月證交所回「沒有資料」。回（結果, 問了哪幾個月, 每次停幾秒）。"""
        months: list[str] = []
        naps: list[float] = []

        def fetcher(url: str, params: dict) -> dict:
            month = params["startDate"][:6]
            months.append(month)
            if month == broken:
                raise RuntimeError("擋")
            other = [f"{int(month[:4]) - 1911}年{month[4:]}月05日", "9109", "測試", "50.00", "49.00", "1.00", "息", "53.90", "44.10", "49.00"]
            return {"fields": self.FIELDS, "data": [] if month in (empty, "202701") else [self.ROWS.get(month, other)]}   # 過完的月份都有資料，下個月還沒公布

        def raw(url: str) -> bytes:
            row = ["115/07/09", "9201", "測試", "20.00", "19.00", "1.00", "除息"]
            fields = ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息"]
            return json.dumps({"year": 2026, "fields": fields, "data": [] if empty_otc else [row]}).encode("utf-8")

        out = module.refresh_dividends(date(2026, 1, 1), today, fetcher=fetcher, raw=raw, sleep=naps.append)
        return out, months, naps

    def old_database(self) -> None:
        """規則改以前就在跑的資料庫：有除權事件，但低於 0.4 的那一筆當時沒有收。"""
        dividend_adjust.save_events([{"code": "9103", "date": "2026-12-10", "prevClose": 50.0, "refPrice": 45.0, "source": "twse", "note": "權"}])

    def test_rule_change_rereads_everything_once(self) -> None:
        self.old_database()
        out, months, naps = self.refresh(date(2026, 12, 27))
        self.assertEqual((months[0], months[-1], len(months)), ("202601", "202701", 13))      # 整段一個月一份
        self.assertEqual(naps, [module.TWSE_DELAY_SECONDS] * 13)                              # 每一份中間照樣停
        self.assertEqual((out["full"], out["errors"], out["oldCashChanged"]), (True, [], True))
        self.assertEqual(dividend_adjust.load_events(["9101"], include_rights=True), {"9101": [("2026-09-02", round(1 / 3, 8))]})
        for day in (date(2026, 12, 27), date(2026, 12, 28)):                                  # 成功過：重新啟動、之後每一輪都只抓最近 60 天
            out, months, _ = self.refresh(day)
            self.assertEqual(months, ["202610", "202611", "202612", "202701"])
            self.assertNotIn("full", out)
        with patch.object(dividend_adjust, "RULE_VERSION", "next"):                            # 規則再改：再整段抓一次
            self.assertEqual(len(self.refresh(date(2026, 12, 28))[1]), 13)

    def test_incomplete_reread_waits_until_the_next_day(self) -> None:
        self.old_database()
        for trouble in ({"broken": "202605"}, {"empty": "202605"}, {"empty_otc": True}):
            module._meta_set(module.DIVIDEND_FULL_META, "舊版")
            out, months, _ = self.refresh(date(2026, 12, 27), **trouble)
            self.assertEqual((len(months), out["full"]), (13, False), trouble)
            self.assertEqual(len(self.refresh(date(2026, 12, 27))[1]), 4, trouble)            # 同一天（重新啟動、下一輪）不再整段抓
            out, months, _ = self.refresh(date(2026, 12, 28))
            self.assertEqual((len(months), out["full"]), (13, True), trouble)

    def test_first_run_counts_as_the_full_read(self) -> None:
        self.assertEqual(len(self.refresh(date(2026, 12, 27))[1]), 13)
        self.assertEqual(len(self.refresh(date(2026, 12, 27))[1]), 4)


class RunTests(BaseCase):
    def test_changed_dividends_drop_adjusted_caches(self) -> None:
        import ma_rank
        import momentum_rank
        import trend_high

        for changed, kept in ((0, True), (1, False)):
            with patch.dict(trend_high._cache, {"key": "k", "payload": {}}), patch.dict(momentum_rank._cache, {("k", 5.0): {}}, clear=True), \
                 patch.dict(ma_rank._live_hist, {"day": "2026-12-28", "closes": {"9101": [1.0]}}), \
                 patch.object(module, "backfill_tse", return_value={"inserted": 0}), \
                 patch.object(module, "import_otc_from_mirror", return_value={"inserted": 0, "events": 0}), \
                 patch.object(module, "repair_otc_from_mirror", return_value={"repaired": 0}), \
                 patch.object(module, "refresh_official_events", return_value={"twse": 0, "tpex": 0, "errors": []}), \
                 patch.object(module, "infer_events", return_value=0), \
                 patch.object(module, "refresh_dividends", return_value={"twse": 0, "tpex": 0, "changed": changed, "oldCashChanged": True, "errors": []}), \
                 patch("heilong_backtest.rebuild", return_value={}) as rebuild:
                module.run_once()
                self.assertEqual((trend_high._cache["key"] is not None, bool(momentum_rank._cache), ma_rank._live_hist["day"] is not None), (kept,) * 3)
                self.assertEqual([c.kwargs for c in rebuild.call_args_list], [{"force": True}] if changed else [])

    def test_run_once_flow(self) -> None:
        with patch.object(module, "backfill_tse", return_value={"inserted": 0}) as tse, \
             patch.object(module, "import_otc_from_mirror", return_value={"inserted": 5, "events": 0}) as otc, \
             patch.object(module, "repair_otc_from_mirror", return_value={"repaired": 0}), \
             patch.object(module, "refresh_official_events", return_value={"twse": 1, "tpex": 0, "errors": []}), \
             patch.object(module, "infer_events", return_value=0), \
             patch.object(module, "refresh_dividends", return_value={"twse": 0, "tpex": 0, "changed": 0, "errors": []}), \
             patch("heilong_backtest.rebuild", return_value={"date": "2026-10-02", "dates": 250, "rows": 10, "written": 10}) as rebuild:
            result = module.run_once()
        self.assertEqual(result["status"], "ok")
        tse.assert_called_once()
        otc.assert_called_once()
        rebuild.assert_called_once_with(force=False)     # 上櫃有補進新的日K：黑龍表要重算（只補幾根：照常增量）
        state = module.status()
        self.assertEqual((state["running"], state["phase"], state["events"]["twse"]), (False, "done", 1))
        self.assertEqual(state["heilong"]["rows"], 10)

        with patch.object(module, "backfill_tse", return_value={"inserted": 0}), \
             patch.object(module, "import_otc_from_mirror", return_value={"inserted": 0, "events": 0}), \
             patch.object(module, "repair_otc_from_mirror", return_value={"repaired": 0}), \
             patch.object(module, "refresh_official_events", return_value={"twse": 0, "tpex": 0, "errors": []}), \
             patch.object(module, "infer_events", return_value=0), \
             patch.object(module, "refresh_dividends", return_value={"twse": 0, "tpex": 0, "changed": 0, "errors": []}), \
             patch("heilong_backtest.rebuild") as rebuild2:
            module.run_once()
        rebuild2.assert_not_called()                     # 什麼都沒變：不重算

    def test_bulk_backfill_forces_full_rebuild(self) -> None:
        with patch.object(module, "backfill_tse", return_value={"inserted": 4000}), \
             patch.object(module, "import_otc_from_mirror", return_value={"inserted": 3000, "events": 0}), \
             patch.object(module, "repair_otc_from_mirror", return_value={"repaired": 0}), \
             patch.object(module, "refresh_official_events", return_value={"twse": 0, "tpex": 0, "errors": []}), \
             patch.object(module, "infer_events", return_value=0), \
             patch.object(module, "refresh_dividends", return_value={"twse": 0, "tpex": 0, "changed": 0, "errors": []}), \
             patch("heilong_backtest.rebuild", return_value={}) as rebuild:
            module.run_once()
        rebuild.assert_called_once_with(force=True)      # 補了一大段歷史：整張重算

    def test_repaired_otc_bars_rebuild_tables_and_radar(self) -> None:
        with patch.object(module, "backfill_tse", return_value={"inserted": 0}), \
             patch.object(module, "import_otc_from_mirror", return_value={"inserted": 0, "events": 0}), \
             patch.object(module, "repair_otc_from_mirror", return_value={"repaired": 860, "days": {"2026-09-07": 860}}), \
             patch.object(module, "refresh_official_events", return_value={"twse": 0, "tpex": 0, "errors": []}), \
             patch.object(module, "infer_events", return_value=0), \
             patch.object(module, "refresh_dividends", return_value={"twse": 0, "tpex": 0, "changed": 0, "errors": []}), \
             patch("heilong_backtest.rebuild", return_value={}) as rebuild, \
             patch("grail_radar.backfill_close", return_value={}) as radar:
            result = module.run_once()
        self.assertEqual(result["otcRepair"]["repaired"], 860)
        rebuild.assert_called_once_with(force=True)      # 修了舊日子：黑龍表整張重算
        radar.assert_called_once_with(recompute=True)    # 飆股雷達往日名單也重算

    def test_target_start_and_coverage(self) -> None:
        self.assertEqual(module.target_start(date(2026, 10, 4), 3), date(2023, 10, 4))
        self.assertEqual(module.target_start(date(2028, 2, 29), 3), date(2025, 2, 28))
        cov = module.coverage()
        self.assertEqual((cov["bars"], cov["firstDate"]), (0, None))


if __name__ == "__main__":
    unittest.main()
