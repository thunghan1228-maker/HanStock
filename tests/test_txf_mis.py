"""期交所 MIS 臺指期報價代打：日盤／夜盤參數、短時間內快取、讀不到時往上丟。"""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

import txf_mis as module


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TxfMisTests(unittest.TestCase):
    def setUp(self) -> None:
        module._cache.clear()

    def test_market_param_and_cache(self) -> None:
        calls: list[dict] = []

        def fake_urlopen(request, timeout=0):
            calls.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse(json.dumps({"RtCode": "0", "RtData": {"QuoteList": [{"SymbolID": "TXFK6-F", "CLastPrice": "44995.00"}]}}).encode("utf-8"))

        with patch.object(module.urllib.request, "urlopen", fake_urlopen):
            day = module.quote_list("0")
            self.assertEqual(day["RtData"]["QuoteList"][0]["CLastPrice"], "44995.00")
            module.quote_list("0")                                   # 4 秒內再問不再打期交所
            self.assertEqual(len(calls), 1)
            self.assertEqual((calls[0]["MarketType"], calls[0]["CID"], calls[0]["KindID"]), ("0", "TXF", "1"))
            module.quote_list("1")                                   # 夜盤另外一份
            self.assertEqual(calls[1]["MarketType"], "1")
            module.quote_list("abc")                                 # 亂給的當日盤，用到日盤那份快取
            self.assertEqual(len(calls), 2)

    def test_stock_futures_cid_kind_and_chart(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_urlopen(request, timeout=0):
            calls.append((request.full_url, json.loads(request.data.decode("utf-8"))))
            return FakeResponse(json.dumps({"RtCode": "0", "RtData": {"QuoteList": [], "Ticks": [["084600", "1", "1", "1", "1", "1"]]}}).encode("utf-8"))

        with patch.object(module.urllib.request, "urlopen", fake_urlopen):
            module.quote_list("1", "cdf")
            module.quote_list("0", "NYF")
            module.quote_list("0", "TXF")                              # 臺指期跟股期各自一份快取
            self.assertEqual([(c[1]["CID"], c[1]["KindID"], c[1]["MarketType"]) for c in calls], [("CDF", "4", "1"), ("NYF", "5", "0"), ("TXF", "1", "0")])
            with self.assertRaises(ValueError):
                module.quote_list("0", "ZZF")                          # 不在名單內不代打
            data = module.chart_1m("ccfl6-m")
            self.assertEqual(data["RtData"]["Ticks"][0][0], "084600")
            self.assertTrue(calls[-1][0].endswith("getChartData1M"))
            self.assertEqual(calls[-1][1], {"SymbolID": "CCFL6-M"})
            module.chart_1m("CCFL6-M")                                 # 10 秒內再問用快取
            self.assertEqual(len(calls), 4)
            for bad in ("CCF", "XXXFL6-F", "CCFL6-Z", "../x"):   # 2026-12-03 起其他股期合約（兩個字母＋F）也收
                with self.assertRaises(ValueError):
                    module.chart_1m(bad)

    def test_other_stock_futures_need_kind(self) -> None:
        """2026-12-03：自選股放真的股期近月——名單外的股期（兩個英文字母＋F）要給 kind（4／5／8／9）才代打。"""
        calls: list[dict] = []

        def fake_urlopen(request, timeout=0):
            calls.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse(json.dumps({"RtCode": "0", "RtData": {"QuoteList": []}}).encode("utf-8"))

        with patch.object(module.urllib.request, "urlopen", fake_urlopen):
            module.quote_list("0", "qff", "8")                         # 小型台積電期
            module.quote_list("0", "PJF", "4")                         # 台光電期
            module.quote_list("0", "CDF", "8")                         # 名單內的照名單（台積電期一律 4）
            self.assertEqual([(c["CID"], c["KindID"]) for c in calls], [("QFF", "8"), ("PJF", "4"), ("CDF", "4")])
            for cid, kind in (("ZZF", None), ("ZZF", "1"), ("ZZZZ", "4"), ("Z1F", "4")):
                with self.assertRaises(ValueError):
                    module.quote_list("0", cid, kind)
            module.chart_1m("qffl6-f")
            self.assertEqual(calls[-1], {"SymbolID": "QFFL6-F"})

    def test_error_propagates(self) -> None:
        def boom(request, timeout=0):
            raise OSError("連不上")

        with patch.object(module.urllib.request, "urlopen", boom):
            with self.assertRaises(OSError):
                module.quote_list("0")


if __name__ == "__main__":
    unittest.main()
