"""即時報價這一盤沒成交（z 是 "-"）的時候，價格怎麼來。"""

import unittest

import grail_radar
import worker_quotes


def _item(code, **kw):
    return {"c": code, "z": "-", "o": "100", "h": "105.5", "l": "99", "y": "100", "u": "110", "w": "90", "v": "900", "d": "20261214", "t": "10:00:00", "a": "-", "b": "-", **kw}


class NoTradeThisRoundTests(unittest.TestCase):
    def _bars(self, *items):
        universe = {i["c"]: {"market": "TSE"} for i in items}
        return grail_radar.fetch_live_bars(universe, fetcher=lambda url: {"msgArray": list(items)})

    def test_midpoint_says_it_is_one(self):
        bars = self._bars(_item("9101", b="105.00_104.50_", a="105.50_106.00_"), _item("9102", z="105.5", b="104.5_", a="105.5_"))
        self.assertEqual((bars["9101"]["close"], bars["9101"]["mid"]), (105.25, [105.0, 105.5]))
        self.assertEqual(bars["9102"]["close"], 105.5)
        self.assertNotIn("mid", bars["9102"])

    def test_locked_at_the_limit(self):
        bars = self._bars(_item("9101", b="110.00_", h="110"), _item("9102", a="90.00_", l="90"),          # 只剩一邊：就是那個價
                          _item("9103", l="90"), _item("9104", h="110"), _item("9105"))                    # 兩邊都沒有：到過跌停／漲停就是鎖在那裡，不然不回
        self.assertEqual({c: b["close"] for c, b in bars.items()}, {"9101": 110.0, "9102": 90.0, "9103": 90.0, "9104": 110.0})
        self.assertFalse(any("mid" in b for b in bars.values()))

    def test_worker_passes_it_on(self):
        quote = {"price": 105.25, "open": 100, "high": 106, "low": 99, "prevClose": 100, "volume": 900}
        payload = {"quoteDate": "2026-12-14", "quoteTime": "10:00:00", "quotes": {"9101": {**quote, "mid": [105, 105.5]}, "9102": quote, "9103": {**quote, "mid": [None, 1]}}}
        bars = worker_quotes.fetch_live_bars(["9101", "9102", "9103"], fetcher=lambda url: payload)
        self.assertEqual({c: b.get("mid") for c, b in bars.items()}, {"9101": [105, 105.5], "9102": None, "9103": None})


if __name__ == "__main__":
    unittest.main()
