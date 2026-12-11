"""2026-12-11 例行檢查：上櫃投信買賣超跟櫃買 dailyTrade 對不上（8069 元太 901 vs 911 張、7717 0 vs 213、3491 +14 vs -48）。

原本上櫃法人只在「這天還沒存」時寫一次（16:46 鏡像那份），櫃買事後修正投信就永遠不會進來。這裡測：
- dailyTrade（指定日期報表）的解析：欄位名重複，照位置讀（用 12-11 真實回應的欄位與數字）
- 先試直接抓 dailyTrade，抓不到退回開放資料／鏡像，失敗後 6 小時內不再試
- 存過的每輪都比，新的不一樣就整天換掉；新的一份太少（不完整）不換
- 最近幾天一次性核對（只跑一次、記在資料庫）
"""

from __future__ import annotations

import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import chips_daily as module
import database

TW = timezone(timedelta(hours=8))

# 櫃買 insti/dailyTrade?type=Daily&sect=EW&date=2026/12/11 真實回應的欄位與三列（2026-12-11 21:02 從沙盒抓的）
DT_FIELDS = ["代號", "名稱", "買進股數", "賣出股數", "買賣超股數", "買進股數", "賣出股數", "買賣超股數", "買進股數", "賣出股數", "買賣超股數",
             "買進股數", "賣出股數", "買賣超股數", "買進股數", "賣出股數", "買賣超股數", "買進股數", "賣出股數", "買賣超股數",
             "買進股數", "賣出股數", "買賣超股數", "三大法人買賣超股數合計"]
DT_ROWS = [
    ["3491", "昇達科", "435,174", "307,671", "127,503", "0", "0", "0", "435,174", "307,671", "127,503", "14,000", "62,000", "-48,000",
     "8,215", "17,730", "-9,515", "38,542", "51,381", "-12,839", "46,757", "69,111", "-22,354", "57,149"],
    ["7717", "萊德光電-KY", "662,148", "525,000", "137,148", "0", "0", "0", "662,148", "525,000", "137,148", "213,000", "0", "213,000",
     "0", "36,168", "-36,168", "11,037", "32,738", "-21,701", "11,037", "68,906", "-57,869", "292,279"],
    ["8069", "元太", "7,441,456", "6,300,946", "1,140,510", "0", "0", "0", "7,441,456", "6,300,946", "1,140,510", "912,000", "1,000", "911,000",
     "37,170", "437,774", "-400,604", "90,512", "151,785", "-61,273", "127,682", "589,559", "-461,877", "1,589,633"],
]
FILLER = [[f"{9000 + i}", f"填充{i}"] + ["0"] * 21 + ["1,000"] for i in range(400)]   # 湊滿一天的檔數（≥300 才當成完整的一份）


def daily_trade(date_ymd, rows):
    return {"columnNum": 25, "date": date_ymd, "stat": "ok", "tables": [
        {"title": "三大法人買賣明細資訊", "date": "115/12/11", "fields": DT_FIELDS, "data": rows, "totalCount": len(rows)}]}


def openapi_item(code, name, foreign, trust, dealer, total, roc="1151211"):
    return {"Date": roc, "SecuritiesCompanyCode": code, "CompanyName": name,
            "ForeignInvestorsInclude MainlandAreaInvestors-Difference": str(foreign),
            "SecuritiesInvestmentTrustCompanies-Difference": str(trust), "Dealers-Difference": str(dealer), "TotalDifference": str(total)}


EARLY = [openapi_item("8069", "元太", 1140510, 901000, -461877, 1579633), openapi_item("7717", "萊德光電-KY", 137148, 0, -57869, 79279),
         openapi_item("3491", "昇達科", 127503, 14000, -22354, 119149)]
FIXED = [openapi_item("8069", "元太", 1140510, 911000, -461877, 1589633), openapi_item("7717", "萊德光電-KY", 137148, 213000, -57869, 292279),
         openapi_item("3491", "昇達科", 127503, -48000, -22354, 57149)]


class ParseDailyTradeTests(unittest.TestCase):
    def test_reads_columns_by_position(self):
        day, rows = module.parse_tpex_daily_trade(daily_trade("20261211", DT_ROWS))
        self.assertEqual(day, "2026-12-11")
        by_code = {r["code"]: (r["foreign"], r["trust"], r["dealer"], r["total"]) for r in rows}
        self.assertEqual(by_code["8069"], (1140510, 911000, -461877, 1589633))
        self.assertEqual(by_code["7717"], (137148, 213000, -57869, 292279))
        self.assertEqual(by_code["3491"], (127503, -48000, -22354, 57149))
        for code, (foreign, trust, dealer, total) in by_code.items():
            self.assertEqual(foreign + trust + dealer, total, code)   # 外資合計＋投信＋自營商合計＝三大法人合計

    def test_holiday_and_layout_change(self):
        self.assertEqual(module.parse_tpex_daily_trade(daily_trade("20261213", [])), ("2026-12-13", []))
        broken = daily_trade("20261211", DT_ROWS)
        broken["tables"][0]["fields"] = DT_FIELDS[:-1]
        with self.assertRaises(RuntimeError):
            module.parse_tpex_daily_trade(broken)


class CollectRecheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._daily_trade_blocked_until = 0.0
        self.mirror_latest = EARLY
        self.mirror_days: dict[str, list] = {}
        self.direct = None   # None＝被擋
        self.direct_by_day: dict[str, dict] | None = None
        self.calls: list[str] = []

    def tearDown(self) -> None:
        module._daily_trade_blocked_until = 0.0
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def fetch(self, url):
        self.calls.append(url)
        if "twse.com.tw" in url:
            return {"stat": "很抱歉，沒有符合條件的資料!"}
        if "insti/dailyTrade" in url:
            if self.direct_by_day is not None:   # 照日期回；沒放的日子＝還沒公布（stat ok、空表）
                slash = url.split("date=")[1].split("&")[0]
                return self.direct_by_day.get(slash) or daily_trade(slash.replace("/", ""), [])
            if self.direct is None:
                raise urllib.error.HTTPError(url, 403, "Forbidden", None, None)
            return self.direct
        if url == module.TPEX_OPENAPI_URL:
            raise OSError("blocked")
        if "/3insti-latest.json" in url:
            return self.mirror_latest
        if "/index.json?v=" in url:
            return sorted(self.mirror_days, reverse=True)
        for day, rows in self.mirror_days.items():
            if url.endswith(f"/3insti-{day}.json"):
                return rows
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

    def stored(self, code, day="2026-12-11"):
        with database.get_connection() as c:
            row = c.execute("SELECT trust_net, total_net, source FROM institutional_daily WHERE trade_date = ? AND stock_code = ?", (day, code)).fetchone()
        return None if row is None else tuple(row)

    def collect(self, hour=21, minute=0, day=11):
        with patch.object(module, "BACKFILL_DAYS", 2):
            return module.collect_once(now=datetime(2026, 12, day, hour, minute, tzinfo=TW), fetcher=self.fetch, delay=0)

    def test_mirror_correction_overwrites_stored_day(self):
        self.collect(16, 46)                                   # 16:46 鏡像第一份（投信還沒修正）
        self.assertEqual(self.stored("8069"), (901000, 1579633, "mirror"))
        self.mirror_latest = FIXED                             # 18:40／20:40 鏡像再推一次（櫃買修正後）
        result = self.collect(21, 0)
        self.assertEqual(self.stored("8069"), (911000, 1589633, "mirror"))
        self.assertEqual(self.stored("7717")[0], 213000)
        self.assertEqual(self.stored("3491")[0], -48000)
        self.assertEqual(result["tpex"], [{"date": "2026-12-11", "rows": 3, "source": "mirror", "changed": 3}])
        again = self.collect(21, 15)                           # 一樣：不動
        self.assertEqual(again["tpex"], [])

    def test_direct_daily_trade_is_primary_and_backs_off_when_blocked(self):
        self.collect(16, 46)
        self.assertEqual(sum("insti/dailyTrade" in u for u in self.calls), 1)        # 試過一次、被擋
        self.calls.clear()
        self.collect(17, 0)
        self.assertEqual(sum("insti/dailyTrade" in u for u in self.calls), 0)        # 6 小時內不再試
        module._daily_trade_blocked_until = 0.0
        self.direct = daily_trade("20261211", DT_ROWS + FILLER)
        result = self.collect(21, 0)
        self.assertIn("date=2026/12/11", next(u for u in self.calls if "insti/dailyTrade" in u))
        self.assertEqual(self.stored("8069"), (911000, 1589633, "tpex-daily"))
        self.assertEqual(result["tpex"][0]["source"], "tpex-daily")

    def test_stale_fallback_never_overwrites_daily_trade_copy(self):
        """2026-12-11 例行檢查（複查）：dailyTrade 存好的修正版，不能被開放資料／鏡像的舊版蓋回去
        （隔天 15:00 後 dailyTrade 當天還沒公布、或抓失敗的 6 小時內，備援拿到的是前一天的舊版）。"""
        stale = EARLY + [openapi_item(f"{9000 + i}", f"填充{i}", 0, 0, 0, 1000) for i in range(400)]   # 跟 dailyTrade 一樣多檔
        self.direct_by_day = {"2026/12/11": daily_trade("20261211", DT_ROWS + FILLER)}
        self.mirror_latest = stale
        self.collect(21, 0)
        self.assertEqual(self.stored("8069"), (911000, 1589633, "tpex-daily"))
        result = self.collect(15, 30, day=14)                  # 週一 15:30：12-14 的 dailyTrade 還是空的，鏡像還是 12-11 舊版
        self.assertEqual(self.stored("8069"), (911000, 1589633, "tpex-daily"))
        self.assertEqual(self.stored("7717")[0], 213000)
        self.assertEqual(result["tpex"], [])
        module._daily_trade_blocked_until = 10 ** 12            # dailyTrade 失敗後的 6 小時：只剩備援
        self.collect(22, 0)
        self.assertEqual(self.stored("3491"), (-48000, 57149, "tpex-daily"))
        # dailyTrade 自己的新版還是可以換
        module._daily_trade_blocked_until = 0.0
        newer = [list(r) for r in DT_ROWS]
        newer[2][13], newer[2][23] = "921,000", "1,599,633"
        self.direct_by_day = {"2026/12/11": daily_trade("20261211", newer + FILLER)}
        self.collect(22, 30)
        self.assertEqual(self.stored("8069"), (921000, 1599633, "tpex-daily"))

    def test_replace_is_one_transaction(self):
        module.save_institutional("2026-12-11", "OTC", [{"code": "8069", "foreign": 1, "trust": 901000, "dealer": 0, "total": 901001}], "mirror")
        with patch.object(module, "_INSERT_INSTITUTIONAL", "INSERT INTO no_such_table VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"):
            with self.assertRaises(Exception):
                module.save_if_changed("2026-12-11", "OTC", [{"code": "8069", "foreign": 1, "trust": 911000, "dealer": 0, "total": 911001}], "mirror")
        self.assertEqual(self.stored("8069"), (901000, 901001, "mirror"))   # 寫新的失敗：舊的還在，不會整天變空的

    def test_incomplete_new_copy_does_not_replace(self):
        module.save_institutional("2026-12-11", "OTC", [{"code": f"{9000 + i}", "foreign": 1, "trust": 1, "dealer": 0, "total": 2} for i in range(10)], "mirror")
        self.assertEqual(module.save_if_changed("2026-12-11", "OTC", [{"code": "9000", "foreign": 5, "trust": 5, "dealer": 0, "total": 10}], "mirror"), 0)
        self.assertEqual(self.stored("9000")[0], 1)

    def test_one_off_recheck_fixes_recent_days_once(self):
        module.save_institutional("2026-12-10", "OTC", module.parse_tpex_3insti([openapi_item("8069", "元太", 1, 500, 0, 501, "1151210")])[1], "mirror")
        self.mirror_days["2026-12-10"] = [openapi_item("8069", "元太", 1, 600, 0, 601, "1151210")]
        self.mirror_latest = FIXED
        result = self.collect(21, 0)
        self.assertEqual(result["otcRecheck"]["changed"], {"2026-12-10": 1})
        self.assertEqual(self.stored("8069", "2026-12-10")[0], 600)
        self.assertIsNotNone(module._meta_get(module.OTC_RECHECK_KEY))
        self.assertNotIn("otcRecheck", self.collect(21, 15))   # 只跑一次


if __name__ == "__main__":
    unittest.main()
