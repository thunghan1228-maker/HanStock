"""2026-12-11 例行檢查：/api/hub/stock-futures-live 在期交所 MIS 擋 Railway（HTTP 520）時每次等 3～8 秒、回錯誤，沒有備援。

這裡測：MIS 一檔都沒給 → 改問台灣版 Yahoo 近一（股期看板同一個 _yahoo_quotes，W<代號>&、日盤時段才收），回的形狀一樣、標 source；
MIS 剛失敗過（txf_mis 60 秒內不再打）就直接走 Yahoo，不用等；備援／失敗的結果留 30 秒。
"""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
import stock_futures_board
import stock_futures_rank as module
import txf_mis

TW = timezone(timedelta(hours=8))

# 台灣版 Yahoo StockServices.stockList 真實回應的欄位（2026-12-11 21:08 從沙盒抓的 WKUF&：最後一筆是 13:44:52 日盤收盤）
YAHOO_KUF = {"symbol": "WKUF&", "price": {"raw": "59.5", "fmt": "59.5"}, "regularMarketPreviousClose": {"raw": "64.1", "fmt": "64.1"},
             "change": {"raw": "-4.6", "fmt": "-4.60"}, "regularMarketTime": "2026-12-11T05:44:52Z"}
YAHOO_CDF_NIGHT = {"symbol": "WCDF&", "price": {"raw": "2017"}, "regularMarketPreviousClose": {"raw": "2008"},
                   "change": {"raw": "9"}, "regularMarketTime": "2026-12-11T13:05:24Z"}   # 夜盤的價：不收


class LiveFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._live_cache.update({"at": 0.0, "data": None})
        stock_futures_board._yahoo_state["failedAt"] = float("-inf")

    def tearDown(self) -> None:
        module._live_cache.update({"at": 0.0, "data": None})
        txf_mis._fail.update({"at": float("-inf"), "error": ""})
        stock_futures_board._yahoo_state["failedAt"] = float("-inf")
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_mis_down_uses_yahoo_and_keeps_shape(self):
        mis_calls, yahoo_calls = [], []

        def down(url, body):
            mis_calls.append(body["KindID"])
            raise OSError("HTTP Error 520")

        def yahoo(now):
            yahoo_calls.append(now)
            return {"KUF": {"last": 59.5, "ref": 64.1, "diff": -4.6, "pct": -7.18, "volume": None, "time": "13:44:52",
                            "date": "2026-12-11", "symbol": "KUF", "source": "yahoo"}}

        data = module.live_payload(down, yahoo=yahoo)
        self.assertEqual((data["status"], data["source"], data["count"], data["asOf"]), ("ok", "yahoo", 1, "13:44:52"))
        self.assertEqual(data["quotes"]["KUF"]["last"], 59.5)
        self.assertEqual(len(data["errors"]), 4)
        self.assertIs(module.live_payload(down, yahoo=yahoo), data)           # 30 秒內不再打 MIS、Yahoo
        self.assertEqual((len(mis_calls), len(yahoo_calls)), (4, 1))

    def test_both_down_returns_error_and_caches_it(self):
        def down(url, body):
            raise OSError("HTTP Error 520")

        def yahoo_down(now):
            raise RuntimeError("Yahoo 期貨報價剛剛讀不到")

        data = module.live_payload(down, yahoo=yahoo_down)
        self.assertEqual((data["status"], data["quotes"]), ("error", {}))
        self.assertIn("yahoo: RuntimeError", data["errors"][-1])
        self.assertIs(module.live_payload(down, yahoo=yahoo_down), data)      # 錯誤也留 30 秒：不用每次等

    def test_mis_ok_does_not_ask_yahoo(self):
        def ok(url, body):
            return {"RtData": {"QuoteList": [{"SymbolID": "CDFL6-F", "CLastPrice": "2010", "CDiffRate": "0.1", "CTime": "134459", "CDate": "20261211"}]}}

        data = module.live_payload(ok, yahoo=lambda now: self.fail("MIS 有資料不該問 Yahoo"))
        self.assertEqual((data["status"], data["source"]), ("ok", "taifex_mis"))

    def test_default_path_skips_mis_during_backoff_and_uses_board_yahoo_helper(self):
        """MIS 剛失敗（txf_mis 60 秒內不再打）→ 不連期交所，直接走 Yahoo；Yahoo 問最新一天成交量前幾名的契約、每 50 檔一批。"""
        module.save("2026-12-11", [
            {"contract": f"Z{i:02d}", "code": str(5000 + i), "name": "x", "shares": 2000, "volume": 1000 - i, "night": 0, "oi": 1, "near": None}
            for i in range(120)
        ] + [{"contract": "KUF", "code": "1802", "name": "台玻", "shares": 2000, "volume": 27296, "night": 0, "oi": 1, "near": None}])
        txf_mis._fail.update({"at": time.monotonic(), "error": "HTTPError: HTTP Error 520"})
        asked: list[list[str]] = []

        class _Resp:
            def __init__(self, rows):
                self.rows = rows

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                import json
                return json.dumps(self.rows).encode()

        def urlopen(request, timeout=None):
            url = request.full_url
            self.assertIn("tw.stock.yahoo.com", url)                         # 期交所一次都沒打
            symbols = url.split("symbols=")[1].split(",")
            asked.append(symbols)
            return _Resp([YAHOO_KUF, YAHOO_CDF_NIGHT] if "WKUF%26" in symbols else [])

        started = time.monotonic()
        with patch("urllib.request.urlopen", urlopen):
            data = module.live_payload()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual([len(batch) for batch in asked], [50, 50, 21])        # 121 個契約，每批 50
        self.assertEqual((data["status"], data["source"]), ("ok", "yahoo"))
        self.assertEqual(sorted(data["quotes"]), ["KUF"])                      # 夜盤時段的價（WCDF&）不收
        self.assertEqual(data["quotes"]["KUF"]["pct"], round((59.5 / 64.1 - 1) * 100, 2))
        self.assertEqual(data["quotes"]["KUF"]["source"], "yahoo")


if __name__ == "__main__":
    unittest.main()
