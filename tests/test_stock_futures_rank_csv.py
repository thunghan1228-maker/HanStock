"""2026-12-11 例行檢查：首頁「股期成交量前 30」收盤後一直停在前一天。

期交所開放資料 DailyMarketReportFut 晚上或隔天早上才換新的一天（12-11 19:58 還是 12-10）；網站每日行情下載檔（futDataDown）
收盤後不久就有。這裡測：下載檔（真實的欄位、12-11 台積電期貨的真實列）解析成跟開放資料一樣、先用下載檔、
沒有那天／未沖銷量還沒出來／抓不到就退回開放資料（今天原本的行為）。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
import stock_futures_rank as module


def lists_page() -> str:
    """期交所股票期貨標的頁（簡化）：台積電一般／小型、0050、聯電，再湊滿 100 個契約。"""
    def row(two, code, name, shares):
        return (f"<tr><td>{two}</td><td>某某股份有限公司</td><td>{code}</td><td>{name}</td><td>● 是股票期貨標的</td><td></td><td></td>"
                f"<td>◎ 是上市普通股標的證券</td><td></td><td></td><td></td><td>{shares}</td><td>8:45~13:45</td></tr>")
    rows = [row("CD", "2330", "台積電", "2,000"), row("QF", "2330", "台積電", "100"), row("SR", "0050", "元大台灣50ETF", "1,000"),
            row("CC", "2303", "聯電", "2,000")]
    filler = [f"{a}{b}" for a in "XYW" for b in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"][:100]
    rows += [row(two, str(5000 + i), f"填充{i}", "2,000") for i, two in enumerate(filler)]
    return "<table>" + "".join(rows) + "</table>"


# 開放資料（前一天才有的那份）：日期 2026-11-20
DAILY = [
    {"Date": "20261120", "Contract": "CDF", "ContractMonth(Week)": "202612", "Last": "1997", "%": "-5.40%", "Volume": "15982",
     "OpenInterest": "25025", "TradingSession": "一般"},
]

TW = timezone(timedelta(hours=8))

# futDataDown（down_type=1、commodity_id=all、2026/12/11）真實回應的表頭與台積電期貨幾列（2026-12-11 21:00 從沙盒抓的，原本是 cp950）
CSV_HEADER = "交易日期,契約,到期月份(週別),開盤價,最高價,最低價,收盤價,漲跌價,漲跌%,成交量,結算價,未沖銷契約數,最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,交易時段,價差對單式委託成交量"
CSV_1211 = "\r\n".join([
    CSV_HEADER,
    "2026/12/11,CDF,202612  ,2033,2034,1999,2009,-107,-5.06%,14065,2008,17888,2007,2010,2730,1795,,一般,,",
    "2026/12/11,CDF,202612  ,2108,2130,2033,2043,-73,-3.45%,3428,-,-,2042,2048,2730,1795,,盤後,,",
    "2026/12/11,CDF,202701  ,2037,2041,2008,2017,-107,-5.04%,6398,2016,10316,2015,2018,2356,1881,,一般,,",
    "2026/12/11,CDF,202701  ,2117,2138,2043,2050,-74,-3.48%,754,-,-,2049,2056,2356,1881,,盤後,,",
    "2026/12/11,CDF,202612/202701,8,8,8,8,-,-,120,-,-,-,-,-,-,,一般,,",
    "2026/12/11,TX,202612  ,37500,37600,36900,37000,-500,-1.33%,100000,37010,80000,36990,37010,40000,20000,,一般,,",
    "",
])


class CsvParseTests(unittest.TestCase):
    def test_csv_rows_parse_like_openapi(self):
        rows = module.parse_daily_csv(CSV_1211)
        self.assertEqual(rows[0]["Date"], "20261211")
        self.assertEqual((rows[0]["Contract"], rows[0]["ContractMonth(Week)"], rows[0]["TradingSession"]), ("CDF", "202612", "一般"))
        mapping = module.parse_contracts(lists_page())
        day, parsed = module.parse_daily(rows, mapping)
        cdf = {r["contract"]: r for r in parsed}["CDF"]
        self.assertEqual(day, "2026-12-11")
        self.assertEqual((cdf["volume"], cdf["night"], cdf["oi"]), (14065 + 3428 + 6398 + 754, 3428 + 754, 17888 + 10316))   # 價差那列不算
        self.assertEqual(cdf["near"], {"month": "202612", "last": 2009.0, "pct": -5.06, "volume": 14065})

    def test_target_day(self):
        self.assertEqual(module.target_day(datetime(2026, 12, 11, 14, 0, tzinfo=TW)), "2026-12-11")
        self.assertEqual(module.target_day(datetime(2026, 12, 11, 13, 0, tzinfo=TW)), "2026-12-10")
        self.assertEqual(module.target_day(datetime(2026, 12, 12, 10, 0, tzinfo=TW)), "2026-12-11")   # 週六


class CollectWithCsvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._contracts.update({"at": 0.0, "map": None})
        self.large_patch = patch.object(module, "_fetch_csv", side_effect=OSError("測試不連網"))
        self.large_patch.start()
        self.bodies: list[str] = []

    def tearDown(self) -> None:
        module._contracts.update({"at": 0.0, "map": None})
        self.large_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def poster(self, text):
        def post(url, body):
            self.assertEqual(url, module.CSV_URL)
            self.bodies.append(body)
            if isinstance(text, Exception):
                raise text
            return text
        return post

    def collect(self, poster, now=datetime(2026, 12, 11, 15, 0, tzinfo=TW)):
        return module.collect_once(fetcher=lambda url: DAILY, text_fetcher=lambda url: lists_page(), now=now, poster=poster)

    def test_csv_first_gives_today_soon_after_close(self):
        result = self.collect(self.poster(CSV_1211))
        self.assertEqual((result["date"], result["source"]), ("2026-12-11", "csv"))
        self.assertIn("commodity_id=all", self.bodies[0])
        self.assertIn("queryStartDate=2026%2F12%2F11&queryEndDate=2026%2F12%2F11", self.bodies[0])
        data = module.payload(10)
        self.assertEqual(data["date"], "2026-12-11")
        self.assertEqual(data["rows"][0]["contract"], "CDF")

    def test_falls_back_to_openapi_when_csv_missing_or_blocked(self):
        for text in ("", CSV_1211.replace("2026/12/11", "2026/12/10"), OSError("HTTP Error 520")):
            result = self.collect(self.poster(text))
            self.assertEqual((result["date"], result["source"]), ("2026-11-20", "openapi"), text)   # 開放資料那天（測試資料是 11-20）
            self.assertIn("csv", result)

    def test_csv_without_open_interest_yet_is_not_used(self):
        early = CSV_1211.replace(",17888,", ",-,").replace(",10316,", ",-,").replace(",80000,", ",-,")
        result = self.collect(self.poster(early))
        self.assertEqual(result["source"], "openapi")


if __name__ == "__main__":
    unittest.main()
