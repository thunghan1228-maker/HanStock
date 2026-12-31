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

UP, HOLD, DOWN, SHELF, SHELF_DOWN = base.UP, base.HOLD, base.DOWN, base.SHELF, base.SHELF_DOWN
NEXT = "2026-12-15"
OLD_LIVE = (69, "547374e358a9aea0")                             # 加 x 之前那一版跑 _random_quotes() 的（四樓梯已經到了的列，不含 keep）(幾列, 指紋)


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

    def test_the_key_price_is_where_the_four_groups_agree(self):
        """關鍵價是用昨天的四組算的：這一邊過了就四組都在，另一邊就不是。拿 next_sides 一檔一檔對。"""
        rng, seen = random.Random(11), {"none": 0, "back": 0, "flip": 0}
        for n in range(1500):
            c, bars, drift = 100.0, [], rng.choice((-0.004, 0, 0.004))
            for _k in range(rng.choice((40, 55, 70, 120))):
                o, c = c, max(5.0, c * (1 + drift + rng.uniform(-0.02, 0.02)))
                bars.append(_b(o, max(o, c) * 1.004, min(o, c) * 0.996, c))
            lamp = lamp4.summarize(bars)
            for side in (1, -1):
                level = sl._stair_level(lamp, side)
                if level is None:
                    seen["none"] += 1
                    self.assertNotEqual(lamp4.next_sides(lamp, 1e6 if side > 0 else 1e-6), [side] * 4)
                    continue
                self.assertEqual(lamp4.next_sides(lamp, level * (1 + side * 1e-6)), [side] * 4)
                self.assertNotEqual(lamp4.next_sides(lamp, level * (1 - side * 1e-6)), [side] * 4)
                seen["back" if all(s * side > 0 for s in lamp["st"]) else "flip"] += 1
        self.assertGreater(min(seen.values()), 100, seen)

    def test_a_key_price_exactly_at_the_limit_is_out_of_reach_on_both_sides(self):
        for side, level, price in ((1, 110.0, 109.0), (-1, 90.0, 91.0)):       # 要過漲（跌）停才算＝今天到不了；90／100−1 會差一點點不到 10 %
            self.assertEqual(sl._near(level, {"end": 100.0}, side, price, 100.0, 100.0), sl.FAR)
            self.assertNotEqual(sl._near(level - side * 0.1, {"end": 100.0}, side, price, 100.0, 100.0), sl.FAR)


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
        self._quote("9402", low - 0.1)                                         # 跌破 13 根最低一點點：收盤回到那個低點上面，四組就還是昨天那一邊 → 差一點，不是要過前高
        row = self._row(self._live(), "9402")
        self.assertEqual((row["was"], row["need"], row["keep"]), (1, low, None))
        self._quote("9402", round(low * 0.96, 1))                              # 離低點 3% 以上
        self.assertIsNone(self._row(self._live(), "9402"))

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
        # 老師現在用的條件：最後一天的籌碼還沒公布 → 正式的 x＝預估的 x 只留價格到了的那幾腳
        got_x = {r["code"]: v for r in (dict(zip(live["fields"], x)) for x in live["rows"]) if r["vol"] >= 500 and (v := self._teacher(r))}
        self.assertEqual((final["days"][-1]["hold"], got_x), ("none", self._x(final)))
        self.assertGreaterEqual(len(set(got_x.values())), 4)
        self.assertTrue(set(got_x) - set(got))                                 # 有只靠投信那一腳（四樓梯沒到）的
        self.assertGreater(len({v for v in want.values()}), 3)                 # 真的有好幾種，不是空對空
        self.assertTrue(any(1 in v for v in want.values()) and any(-1 in v for v in want.values()))

    def _teacher(self, r):
        """網頁的算法：x 裡價格已經到了的那幾腳（need、needT 是 null）。"""
        side = (r["x"] > 0) - (r["x"] < 0)
        return side * (abs(r["x"]) & ((1 if r["need"] is None else 0) | (2 if r["needT"] is None else 0)))

    def _trust_stock(self, code, series, *, foreign=0, trust=3000, main=9):
        _insert(_bars(code, series))
        base._inst(code, [foreign] * 24, trust=trust)
        self.main["rows"][code] = [main] * 24

    def test_the_trust_leg_is_listed_without_the_stairs(self):
        """投信那一腳只看 10 日均線要高過 60 日均線：四樓梯沒到也列（need −1、m／t／k 都 0，舊的網頁不會列出來）。"""
        series = _flat(109) + [(100.0, 110.0, 99.0, 100.0, 9000)] + [SHELF] * 10      # 前高 110 還很遠：四樓梯到不了
        self._trust_stock("9401", series)
        fv.rebuild("test")
        closes = [b[3] for b in series]
        level = (sum(closes[-59:]) - 6 * sum(closes[-9:])) / 5
        self._quote("9401", 100.0)
        row = self._row(self._live(), "9401")
        self.assertEqual((row["m"], row["t"], row["k"], row["need"], row["keep"]), (0, 0, 0, -1, None))
        self.assertEqual((row["x"], row["needT"], row["keepT"], row["was"], row["wasX"]), (2, None, round(level, 2), 0, 1))
        self._quote("9401", round(level + 0.02, 2))
        self.assertIsNone(self._row(self._live(), "9401")["needT"])
        self._quote("9401", round(level - 0.02, 2))                            # 低一點點：掉出去了，可是還差很近
        row = self._row(self._live(), "9401")
        self.assertEqual((row["needT"], row["keepT"], row["wasX"]), (round(level, 2), None, 1))
        self._quote("9401", round(level * 0.96, 2))                            # 差 4%：兩腳都到不了，不列
        self.assertIsNone(self._row(self._live(), "9401"))

    def test_the_trust_leg_short_side_is_the_mirror(self):
        series = _flat(109) + [(100.0, 101.0, 90.0, 100.0, 9000)] + [SHELF_DOWN] * 10
        self._trust_stock("9401", series, trust=-3000, main=-9)
        fv.rebuild("test")
        closes = [b[3] for b in series]
        level = (sum(closes[-59:]) - 6 * sum(closes[-9:])) / 5
        self._quote("9401", 100.0)
        row = self._row(self._live(), "9401")
        self.assertEqual((row["k"], row["need"], row["x"], row["needT"], row["keepT"], row["wasX"]), (0, -1, -2, None, round(level, 2), 1))
        self._quote("9401", round(level + 0.02, 2))
        row = self._row(self._live(), "9401")
        self.assertEqual((row["needT"], row["keepT"]), (round(level, 2), None))
        self._quote("9401", round(level * 1.04, 2))
        self.assertIsNone(self._row(self._live(), "9401"))

    def test_each_leg_has_its_own_key_price(self):
        shelf = _flat(110) + [SHELF] * 10
        self._trust_stock("9401", shelf, foreign=5000)                         # 三方：均線到了、四樓梯差一點
        self._trust_stock("9402", shelf, foreign=5000, trust=0)                # 只有主力＋外資
        self._trust_stock("9403", _flat(110) + [(100.0, 101.0, 99.0, 99.9, 9000)] * 10, foreign=5000)      # 三方：四樓梯差一點，均線要再高一點
        self._trust_stock("9404", shelf, main=0)                               # 主力沒連買：投信自己買不算
        self._trust_stock("9405", _flat(119) + [UP], foreign=5000)             # 兩腳都到了
        self._trust_stock("9406", shelf[-58:])                                 # 加上今天才 59 根
        self._trust_stock("9407", shelf[-59:])                                 # 加上今天剛好 60 根
        fv.rebuild("test")
        for code in ("9401", "9402", "9403", "9404", "9406", "9407"):
            self._quote(code, 100.5)
        self._quote("9403", 100.0)
        self._quote("9405", 103.0)
        out = self._live()
        got = {r["code"]: r for r in (dict(zip(out["fields"], x)) for x in out["rows"])}
        self.assertEqual(sorted(got), ["9401", "9402", "9403", "9405", "9406", "9407"])
        self.assertEqual([(got[c]["x"], got[c]["m"], got[c]["k"], got[c]["need"], got[c]["needT"]) for c in ("9401", "9402", "9405")], [(3, 1, 1, 101.0, None), (1, 1, 1, 101.0, -1), (3, 1, 1, None, None)])
        self.assertEqual((got["9402"]["keepT"], got["9403"]["x"], got["9403"]["need"]), (None, 3, 101.0))
        self.assertEqual(got["9403"]["needT"], 100.88)                         # (近 59 根合計 5899 − 6×近 9 根合計 899.1)／5
        self.assertEqual((got["9406"]["needT"], got["9407"]["needT"], got["9406"]["x"]), (-1, None, 2))      # 9406 還列著是因為四樓梯差一點；均線不滿 60 根＝到不了
        self.assertEqual(out["fields"], ["code", "name", "price", "chg", "vol", "v20", "m", "t", "k", "was", "need", "keep", "src", "x", "needT", "keepT", "wasX"])

    def test_far_up_there_is_no_price_that_drops_it(self):
        self._trust_stock("9401", [(10.0, 10.1, 9.9, 10.0, 9000)] * 110 + [(100.0, 101.0, 99.0, 100.0, 9000)] * 10)
        fv.rebuild("test")
        self._quote("9401", 100.0)
        row = self._row(self._live(), "9401")
        self.assertEqual((row["x"], row["needT"], row["keepT"]), (2, None, None))      # 關鍵價算出來是負的：怎麼跌都還在上面

    def test_a_key_price_beyond_the_daily_limit_is_out_of_reach(self):
        """離現價不到 3%，可是要漲（跌）停以上才過得了：那一腳今天到不了（−1）。昨收 100、現價 107.5（空方 92.5）。"""
        def dip(gap):                                                          # 倒數 9 根裡 8 根收低 gap 元：關鍵價＝100 + 8 × gap
            return _flat(111) + [(100.0, 101.0, 98.0, 100.0 - gap, 9000)] * 8 + [(100.0, 101.0, 98.0, 100.0, 9000)]

        def bump(gap):
            return _flat(111) + [(100.0, 102.0, 99.0, 100.0 + gap, 9000)] * 8 + [(100.0, 102.0, 99.0, 100.0, 9000)]

        self._trust_stock("9401", dip(1.3))                                    # 投信那一腳：要高過 110.4，比漲停還高
        self._trust_stock("9402", dip(1.2))                                    # 要高過 109.6：到得了
        self._trust_stock("9403", bump(1.3), trust=-3000, main=-9)
        self._trust_stock("9404", bump(1.2), trust=-3000, main=-9)
        for code, high in (("9405", 110.0), ("9406", 109.9)):                  # 四樓梯那一腳同一種規矩
            self._trust_stock(code, _flat(109) + [(100.0, high, 99.0, 100.0, 9000)] + _flat(10), foreign=5000, trust=0)
        fv.rebuild("test")
        for code in ("9401", "9402", "9403", "9404", "9405", "9406"):
            self._quote(code, 92.5 if code in ("9403", "9404") else 107.5, ref=100.0)
        out = self._live()
        self.assertEqual([(self._row(out, c)["x"], self._row(out, c)["need"], self._row(out, c)["needT"]) for c in ("9401", "9402", "9403", "9404")],
                         [(2, None, -1), (2, None, 109.6), (-2, None, -1), (-2, None, 90.4)])
        self.assertIsNone(self._row(out, "9405"))
        self.assertEqual((self._row(out, "9406")["x"], self._row(out, "9406")["need"]), (1, 109.9))

    def test_was_x_follows_the_teachers_rule_of_the_day_before(self):
        """前一個交易日在不在榜：照 x 的規則（當天轉賣的不算），跟 was（以前那三類）分開。"""
        for code in ("9401", "9402"):
            self._trust_stock(code, _flat(118) + [UP, HOLD], foreign=5000, trust=0)
        self._trust_stock("9403", _flat(118) + [UP, HOLD])
        base._inst("9403", [5000] * 23 + [-5000], trust=[0] * 21 + [3000] * 3)      # 外資昨天轉賣：昨天那一腳拿掉；投信到昨天才滿 3 天
        fv.rebuild("test")
        self.main["rows"]["9402"] = [9] * 19 + [0, 9, 9, 9, 9]                 # 主力到昨天連買 4 天、到前天 3 天
        self.main["rows"]["9401"] = [9] * 20 + [0, 9, 9, 9]                    # 到昨天 3 天、到前天才 2 天：昨天不在榜
        for code in ("9401", "9402", "9403"):
            self._quote(code, 103.0)
        out = self._live()
        self.assertEqual([(self._row(out, c)["x"], self._row(out, c)["was"], self._row(out, c)["wasX"]) for c in ("9401", "9402", "9403")], [(1, 1, 0), (1, 1, 1), (2, 1, 0)])

    def test_the_trust_key_price_is_todays_price_after_an_ex_dividend(self):
        series = _flat(110) + [SHELF] * 10
        self._trust_stock("9401", series)
        self._trust_stock("9402", series)                                      # 除息事件還沒進來：照報價的參考價換算
        _dividend("9401", DAY, 0.9)
        fv.rebuild("test")
        closes = [b[3] for b in series]
        level = (sum(closes[-59:]) - 6 * sum(closes[-9:])) / 5
        for code in ("9401", "9402"):
            self._quote(code, 90.5, ref=90.45)
        out = self._live()
        for code in ("9401", "9402"):
            row = self._row(out, code)
            self.assertEqual((row["x"], row["needT"]), (2, None), code)        # 沒換算的話 90.5 比 95.6 低，會被當成掉出去
            self.assertAlmostEqual(row["keepT"], level * 0.9, places=1)
        for price, need, need_t in ((89.5, 90.9, None), (85.9, -1, round(level * 0.9, 2))):      # 還沒到的關鍵價也要換算：四樓梯 101 × 0.9、均線 95.6 × 0.9
            for code in ("9401", "9402"):
                self._quote(code, price, ref=90.45)
            out = self._live()
            self.assertEqual([(self._row(out, c)["need"], self._row(out, c)["needT"]) for c in ("9401", "9402")], [(need, need_t)] * 2)
        self.quotes.clear()
        row = self._row(self._live(_at(8, 40)), "9401")                        # 還沒開盤：先當作平盤
        self.assertEqual((row["price"], row["needT"], row["src"]), (90.45, None, "c"))

    def test_the_official_bar_decides_the_trust_leg(self):
        for code in ("9401", "9402"):
            self._trust_stock(code, _flat(110) + [SHELF] * 10)
        _insert(_bars("9401", [(100.0, 101.0, 99.0, 100.5, 9000)], end=DAY) + _bars("9402", [(100.0, 100.2, 91.0, 92.0, 9000)], end=DAY))
        for code in ("9491", "9492", "9493"):
            self._quote(code, 103.0, ref=103.0)
        fv.rebuild("test")
        out = self._live(_at(14, 20))
        row = self._row(out, "9401")
        self.assertEqual((row["src"], row["x"], row["need"], row["needT"], row["keepT"]), ("k", 2, -1, None, None))
        self.assertIsNone(self._row(out, "9402"))                              # 收盤已經定了：沒到就是沒到，不列差一點

    def _random_quotes(self):
        rng = random.Random(23)
        for code, bars, foreign, trust, held in base._market(5, 160):
            _insert(_bars(code, bars))
            base._inst(code, [v * 1000 for v in foreign], trust=[v * 1000 for v in trust])
            self.main["rows"][code] = held
        fv.rebuild("test")
        for code in fv._book["entries"]:
            self._quote(code, round(fv._book["entries"][code].raw_last * (1 + rng.uniform(-0.06, 0.06)), 1), rng.choice((100.0, 499.0, 500.0, 8000.0)))

    def test_the_old_columns_did_not_move(self):
        """四樓梯已經到了的列，舊欄位（keep 除外）要跟加 x 之前那一版逐字一樣（指紋是拿舊版程式跑同一份資料記下來的）；多出來的列 m、t、k 都是 0，舊的網頁不會列。"""
        self._random_quotes()
        out = self._live()
        old = [r[:11] + r[12:13] for r in out["rows"] if r[10] is None]
        extra = [r for r in out["rows"] if r[10] == -1]
        self.assertGreaterEqual(len(extra), 2)
        self.assertTrue(all(r[6:9] == [0, 0, 0] and r[14] != -1 and abs(r[13]) >= 2 for r in extra))
        self.assertEqual((len(old), base._digest(old)), OLD_LIVE)

    def test_a_stair_that_turned_today_falls_out_at_the_old_high(self):
        """今天才翻上來的那一組，收盤回到前高以下就又不算了；不是要跌破前低才掉出去。"""
        _insert(_bars("9404", _flat(120)))
        base._inst("9404", [5000] * 6)
        fv.rebuild("test")
        high = max(b[1] for b in _flat(1))
        self._quote("9404", round(high * 1.02, 1))
        row = self._row(self._live(), "9404")
        self.assertEqual((row["need"], row["keep"]), (None, high))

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
