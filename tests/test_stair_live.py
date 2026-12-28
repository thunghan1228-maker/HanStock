"""老師連三買／連三賣的預估名單（stair_live.py）：規則跟正式名單同一套，只把收盤換成現價；用收盤價預估＝收盤後的正式名單。代號都是編的，不問永豐。"""
from __future__ import annotations

import random
import unittest
from datetime import datetime
from unittest.mock import patch

import band_board as bb
import flip_live as fv
import lamp4
import stair_live as sl
import stair_streak as ss
from otc_index import TW_TZ
from tests import test_stair_streak as base
from tests.test_flip_live import DAY, PREV, _bars, _dividend, _flat, _insert, _weekdays

UP, HOLD, DOWN = base.UP, base.HOLD, base.DOWN
NEXT = "2026-12-15"


def _at(hh, mm, day=14):
    return datetime(2026, 12, day, hh, mm, tzinfo=TW_TZ)


def _b(o, h, lo, c):
    return {"open": o, "high": h, "low": lo, "close": c, "volume": 1000}


class NextSidesTests(unittest.TestCase):
    def test_adding_the_price_as_a_bar_gives_the_same_sides(self):
        rng = random.Random(7)
        for size in (12, 13, 14, 30, 54, 55, 56, 90, 200):
            for _ in range(40):
                c, bars = 100.0, []
                for _k in range(size + 1):
                    o, c = c, round(max(5.0, c * (1 + rng.uniform(-0.03, 0.03))), 1)
                    bars.append(_b(o, max(o, c) + round(rng.uniform(0, 1), 1), min(o, c) - round(rng.uniform(0, 1), 1), c))
                want = [(s > 0) - (s < 0) for s in lamp4.summarize(bars)["st"]]
                self.assertEqual(lamp4.next_sides(lamp4.summarize(bars[:-1]), bars[-1]["close"]), want)

    def test_equal_to_the_high_is_not_a_break(self):
        lamp = lamp4.summarize([_b(100, 101, 99, 100)] * 60)
        self.assertEqual(lamp4.next_sides(lamp, 101.0), [0] * 4)
        self.assertEqual(lamp4.next_sides(lamp, 101.05), [1] * 4)
        self.assertEqual(lamp4.next_sides(lamp, 98.95), [-1] * 4)


class StairLiveTests(base.StairStreakTests):
    """借用上榜次數那份的資料庫、假的主力檔（setUp）；報價一律用假的。"""

    def setUp(self):
        super().setUp()
        self.quotes = {}
        self.extra = [patch.object(bb, "live_quotes", lambda day: dict(self.quotes) if day == DAY else {}), patch.object(bb, "_refresh_market", lambda now: None), patch.object(bb, "MIN_LIVE_QUOTES", 1)]
        for p in self.extra:
            p.start()
        self._clear()

    def tearDown(self):
        for p in self.extra:
            p.stop()
        self._clear()
        super().tearDown()

    def _clear(self):
        sl._cache.update({"key": None, "at": 0.0, "ttl": 0, "payload": None})
        sl._chips.update({"key": None, "at": 0.0, "ttl": 0, "value": None})
        lamp4._bases.clear()

    def _live(self, now=None):
        self._clear()
        ss._main["at"] = None
        if fv._book is None:
            self.assertIsNotNone(fv.rebuild("test"))
        return sl.payload(now=now or _at(10, 30))

    def _quote(self, code, price, volume=800.0, ref=None):
        self.quotes[code] = {"price": price, "ref": ref if ref is not None else fv._book["entries"][code].raw_last if fv._book else None, "volume": volume, "src": "t"}

    def test_a_price_above_every_high_joins_and_falls_out_again(self):
        _insert(_bars("9401", _flat(120)))                                     # 一直在 100，四組都還沒亮過
        base._inst("9401", [5000] * 6)
        fv.rebuild("test")
        self._quote("9401", 104.0)
        out = self._live()
        self.assertEqual((out["status"], out["date"], out["phase"], out["base"], out["chips"], out["state"]), ("ok", DAY, "live", PREV, PREV, "ok"))
        row = self._row(out, "9401")
        self.assertEqual((row["price"], row["chg"], row["vol"], row["m"], row["t"], row["k"], row["was"], row["need"], row["src"]), (104.0, 4.0, 800, 1, 0, 0, 0, None, "t"))
        high = max(b[1] for b in _flat(1))
        self._quote("9401", high)                                              # 剛好等於前高：不算站上，但很近 → 差一點
        row = self._row(self._live(), "9401")
        self.assertEqual((row["need"], row["keep"]), (high, None))
        self._quote("9401", 97.0)                                              # 離前高 3% 以上：不列
        self.assertIsNone(self._row(self._live(), "9401"))

    def test_yesterdays_stairs_stay_until_the_low_breaks_and_volume_is_reported(self):
        _insert(_bars("9402", _flat(116) + [UP, HOLD, HOLD, HOLD]))
        base._inst("9402", [5000] * 8)
        fv.rebuild("test")
        self._quote("9402", 102.0, 499.0)
        row = self._row(self._live(), "9402")
        low = min(b[2] for b in _flat(116)[-9:] + [UP, HOLD, HOLD, HOLD])
        self.assertEqual((row["was"], row["vol"], row["need"], row["keep"]), (1, 499, None, low))      # 量不到 500 也列，網頁自己分
        self._quote("9402", low - 0.1)
        self.assertIsNone(self._row(self._live(), "9402"))                     # 跌破 13 根最低：那一組翻空，離前高又遠

    def test_the_estimate_at_the_closing_price_is_the_official_list(self):
        rng, closes = random.Random(3), {}
        for n in range(40):
            code, c, series = str(9500 + n), 100.0, []
            drift = rng.choice((-0.006, 0, 0.006))
            for _k in range(121):
                o, c = c, round(c * (1 + drift + rng.uniform(-0.02, 0.02)), 1)
                series.append((o, max(o, c) + 0.3, min(o, c) - 0.3, c, rng.choice((300, 900, 5000))))
            _insert(_bars(code, series[:-1]))
            closes[code] = series[-1]
            base._inst(code, [rng.choice((-4000, 4000, 4000))] * 5, trust=rng.choice((-3000, 3000)))
        base._inst("9491", [0] * 24)
        self._main({c: [rng.choice((-50, 50))] * 6 for c in closes})
        fv.rebuild("test")
        for code, (o, h, lo, c, v) in closes.items():
            self._quote(code, c, float(v))
        for code in ("9491", "9492", "9493"):
            self._quote(code, 103.0, 30000.0)
        live = self._live()
        got = {r["code"]: (r["m"], r["t"], r["k"]) for r in (dict(zip(live["fields"], x)) for x in live["rows"]) if r["need"] is None and r["vol"] >= 500}
        for code, bar in {**closes, **{c: HOLD for c in ("9491", "9492", "9493")}}.items():
            _insert(_bars(code, [bar], end=DAY))
        fv.rebuild("test")
        final = self._out()
        self.assertEqual(final["days"][-1]["date"], DAY)
        want = {r["code"]: (r["m"][-1], r["t"][-1], r["k"][-1]) for r in (dict(zip(final["fields"], x)) for x in final["rows"]) if r["m"][-1] or r["t"][-1] or r["k"][-1]}
        self.assertEqual(got, want)
        self.assertGreater(len({v for v in want.values()}), 3)                 # 真的有好幾種，不是空對空
        self.assertTrue(any(1 in v for v in want.values()) and any(-1 in v for v in want.values()))

    def test_an_ex_dividend_gap_is_not_a_break(self):
        _insert(_bars("9403", _flat(116) + [UP, HOLD, HOLD, HOLD]))
        base._inst("9403", [5000] * 8)
        _dividend("9403", DAY, 0.9)                                            # 今天除息一成：參考價 92.7
        fv.rebuild("test")
        self._quote("9403", 93.2, ref=92.7)
        row = self._row(self._live(), "9403")
        self.assertEqual((row["chg"], row["need"], row["m"]), (0.54, None, 1))
        self.assertAlmostEqual(row["keep"], 0.9 * 99.0, places=1)              # 掉出去的價位也換成今天的價位（昨天看是 99）
        self.quotes.clear()
        row = self._row(self._live(_at(8, 40)), "9403")
        self.assertEqual((row["price"], row["need"]), (92.7, None))            # 還沒開盤：先列參考價，不當成跌了一成

    def test_before_the_open_and_the_next_trading_day(self):
        _insert(_bars("9402", _flat(116) + [UP, HOLD, HOLD, HOLD]))
        base._inst("9402", [5000] * 8)
        fv.rebuild("test")
        out = self._live(_at(8, 30))
        row = self._row(out, "9402")
        self.assertEqual((out["date"], out["phase"], row["price"], row["vol"], row["chg"], row["src"]), (DAY, "pre", 103.0, None, None, "c"))
        self.assertEqual(self._live(_at(10, 0))["phase"], "pre")               # 開盤了但還沒有報價：照舊先用昨天收盤
        for code in ("9402", "9491", "9492", "9493"):
            _insert(_bars(code, [HOLD], end=DAY))
        fv.rebuild("test")
        out = self._live(_at(15, 0))                                           # 今天的日K到齊、今天的法人還沒來
        self.assertEqual((out["date"], out["phase"], out["state"], out["rows"]), (NEXT, "next", "none", []))
        base._inst("9402", [5000] * 9, end=DAY)
        base._inst("9491", [0] * 24, end=DAY)
        base._inst("9492", [0] * 24, market="OTC", end=DAY)
        out = self._live(_at(21, 0))
        row = self._row(out, "9402")
        self.assertEqual((out["base"], out["chips"], out["state"], row["was"], row["m"]), (DAY, DAY, "ok", 1, 1))

    def test_part_of_the_official_bars_arrived(self):
        for code in ("9401", "9402"):
            _insert(_bars(code, _flat(116) + [UP, HOLD, HOLD, HOLD]))
            base._inst(code, [5000] * 8)
        fv.rebuild("test")
        _insert(_bars("9401", [HOLD], end=DAY))
        for code in ("9402", "9491", "9492", "9493"):
            self._quote(code, 103.0)
        fv.rebuild("test")
        out = self._live(_at(14, 20))
        self.assertEqual((out["date"], out["phase"]), (DAY, "after"))
        self.assertEqual((self._row(out, "9401")["src"], self._row(out, "9402")["src"]), ("k", "t"))

    def test_warming_and_off_estimate(self):
        fv._book = None
        self.assertEqual(sl.payload()["status"], "warming")
        with patch.object(fv, "enabled", return_value=False):
            self.assertEqual((sl.payload()["status"], sl.payload()["rows"]), ("off", []))


for _name in [n for n in dir(base.StairStreakTests) if n.startswith("test_")]:      # 只借 setUp，那邊的測試不要再跑一次
    setattr(StairLiveTests, _name, None)
del _name


if __name__ == "__main__":
    unittest.main()
