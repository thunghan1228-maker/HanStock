"""證交所五檔代抓（quote_book.py、/api/hub/quote-book）：格式跟 tw-groups worker 一樣、3 秒共用、問不到 2 分鐘內給上一份、端點。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import persistent_app
import quote_book as module


ROW = {"c": "2355", "n": "敬鵬", "ex": "tse", "z": "63.5", "y": "58.6", "o": "60.8", "h": "64.3", "l": "59.4", "v": "41044", "tv": "3",
       "t": "10:03:35", "d": "20261217", "u": "64.4", "w": "52.8",
       "a": "63.6_63.7_63.8_63.9_64_", "f": "15_27_63_188_308_", "b": "63.5_63.4_63.3_63.2_63.1_", "g": "18_28_92_137_117_"}


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class QuoteBookTest(unittest.TestCase):
    def setUp(self) -> None:
        module._reset_quote_book()

    def test_parse_like_worker(self) -> None:
        urls: list[str] = []

        def fetch(url: str):
            urls.append(url)
            return {"msgArray": [ROW]}

        d = module.quote_book_payload("2355", fetcher=fetch, clock=Clock())
        self.assertIn("ex_ch=tse_2355.tw%7Cotc_2355.tw", urls[0])
        self.assertEqual(d["status"], "ok")
        self.assertEqual((d["price"], d["prevClose"], d["open"], d["high"], d["low"], d["volume"]), (63.5, 58.6, 60.8, 64.3, 59.4, 41044))
        self.assertEqual(d["bids"][0], {"p": 63.5, "v": 18})
        self.assertEqual(d["asks"][4], {"p": 64.0, "v": 308})
        self.assertEqual(len(d["bids"]), 5)
        self.assertEqual(d["source"], "backend")
        self.assertNotIn("stale", d)

    def test_no_trade_and_market_order(self) -> None:
        row = dict(ROW, z="-", a="-", f="-", b="64.4_", g="999_")   # 漲停鎖死：沒成交、只剩委買
        d = module.quote_book_payload("2355", fetcher=lambda u: {"msgArray": [{"c": "2355", "ex": "otc"}, row]}, clock=Clock())
        self.assertIsNone(d["price"])
        self.assertEqual(d["bids"], [{"p": 64.4, "v": 999}])
        self.assertEqual(d["asks"], [])
        self.assertEqual(d["market"], "tse")

    def test_cache_and_last_good(self) -> None:
        clock, calls = Clock(), []

        def ok(url: str):
            calls.append(url)
            return {"msgArray": [ROW]}

        def down(url: str):
            calls.append(url)
            raise TimeoutError("timed out")

        module.quote_book_payload("2355", fetcher=ok, clock=clock)
        clock.t += 2
        module.quote_book_payload("2355", fetcher=down, clock=clock)
        self.assertEqual(len(calls), 1)   # 3 秒內共用
        clock.t += 28
        d = module.quote_book_payload("2355", fetcher=down, clock=clock)
        self.assertEqual(len(calls), 2)
        self.assertTrue(d["stale"])
        self.assertEqual(d["age"], 30)
        self.assertEqual(d["bids"][0]["p"], 63.5)
        clock.t += 120
        with self.assertRaises(RuntimeError):
            module.quote_book_payload("2355", fetcher=down, clock=clock)

    def test_empty_and_bad_code(self) -> None:
        self.assertEqual(module.quote_book_payload("9999", fetcher=lambda u: {"msgArray": []}, clock=Clock())["status"], "empty")
        with self.assertRaises(ValueError):
            module.quote_book_payload("bad!", fetcher=lambda u: {}, clock=Clock())
        with self.assertRaises(ValueError):
            module.quote_book_payload("IDX_TXF", fetcher=lambda u: {}, clock=Clock())

    def test_endpoint(self) -> None:
        client = TestClient(persistent_app.app)
        self.assertEqual(client.get("/api/hub/quote-book?code=").status_code, 400)
        with patch.object(module, "_default_fetcher", lambda url: {"msgArray": [ROW]}):
            ok = client.get("/api/hub/quote-book?code=2355")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["asks"][0], {"p": 63.6, "v": 15})
        module._reset_quote_book()

        def boom(url: str):
            raise OSError("525")

        with patch.object(module, "_default_fetcher", boom):
            down = client.get("/api/hub/quote-book?code=2355")
        self.assertEqual(down.status_code, 502)
        self.assertIn("證交所報價抓不到", down.json()["error"])


if __name__ == "__main__":
    unittest.main()
