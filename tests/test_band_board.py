"""位階、月斜、均量比（band_board.py）：規則、盤中接現價、除權息日、往回幾天、全市場回應。"""
from __future__ import annotations

import math
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import band_board as bb
import database
import flip_live as fv
from database import get_connection, initialize_database
from otc_index import TW_TZ
from tests.test_flip_live import DAY, PREV, _bars, _dividend, _flat, _insert, _rights


def _wave(n=80, base=100.0, v=1000):
    return [(c, c + 1, c - 1, c, v + i * 10) for i, c in ((i, round(base + 5 * math.sin(i / 4) + i * 0.05, 2)) for i in range(n))]


def _dicts(series):
    return [{"ts": f"2026-01-{i:03d}", "open": o, "high": h, "low": lo, "close": c, "volume": v} for i, (o, h, lo, c, v) in enumerate(series)]


def _at(hh, mm, day=14):
    return datetime(2026, 12, day, hh, mm, tzinfo=TW_TZ)


class BandRuleTests(unittest.TestCase):
    def test_position_is_zero_on_the_mean_and_ten_on_the_upper_band(self):
        closes = [99.0, 101.0] * 10
        mean, sd = bb._band(closes)
        self.assertEqual((mean, sd), (100.0, 1.0))
        self.assertAlmostEqual(bb._pos(100, mean, sd), 0)
        self.assertAlmostEqual(bb._pos(102, mean, sd), 10)
        self.assertAlmostEqual(bb._pos(97, mean, sd), -15)

    def test_day_values_by_hand(self):
        bars = _dicts(_wave())
        d = bb.summarize(bars, bars)["days"][0]
        closes = [b["close"] for b in bars]
        ma, ma1 = sum(closes[-20:]) / 20, sum(closes[-21:-1]) / 20
        sd = (sum((c - ma) ** 2 for c in closes[-20:]) / 20) ** 0.5
        self.assertAlmostEqual(d["pos"], (closes[-1] - ma) / (2 * sd) * 10)
        self.assertAlmostEqual(d["slope"], (ma / ma1 - 1) * 100)
        self.assertAlmostEqual(d["bw"], 4 * sd / ma * 100)
        self.assertEqual(d["av"], sum(b["volume"] for b in bars[-21:-1]) / 20)          # 均量不含當天

    def test_candle_colour_and_the_day_before_by_hand(self):
        bars = _dicts(_wave()[:-1] + [(104.0, 106.0, 100.0, 101.4, 5000)])
        d, b = bb.summarize(bars, bars)["days"][0], bars[-2]
        self.assertAlmostEqual(d["oc"], (101.4 / 104 - 1) * 100)                        # 黑 K＝負的，跟前一天比是漲是跌不管
        self.assertEqual(d["vol1"], b["volume"])
        self.assertAlmostEqual(d["chg1"], (b["close"] / bars[-3]["close"] - 1) * 100)
        self.assertAlmostEqual(d["chg5"], (101.4 / bars[-6]["close"] - 1) * 100)        # 5 日漲跌＝跟 5 個交易日前比
        self.assertIsNone(bb.summarize(bars, bars[:-1] + [{**bars[-1], "open": 0}])["days"][0]["oc"])

    def test_the_day_before_is_in_todays_shares_after_a_split(self):
        raw = _dicts([(400.0, 401.0, 399.0, 400.0, 1000)] * 40 + [(100.0, 101.0, 99.0, 100.0, 4000)])       # 一股拆四股
        adj = [{**b, **({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": b["volume"] * 4} if b["close"] == 400 else {})} for b in raw]
        d = bb.summarize(adj, raw)["days"][0]
        self.assertEqual((d["vol1"], d["chg1"]), (4000, 0))
        seed = bb.summarize(raw[:-1], raw[:-1])["seed"]
        live = bb.live_day(seed, 400.0, 100.0, 100.0, 4000, 100.0)
        self.assertEqual((live["vol1"], live["chg1"], live["oc"]), (4000, 0, 0))
        self.assertEqual((d["chg5"], live["chg5"]), (0, 0))                             # 拆股不是跌 75%

    def test_live_candle_and_day_before_equal_the_closed_bar(self):
        bars = _dicts(_wave())
        seed = bb.summarize(bars[:-1], bars[:-1])["seed"]
        t, last = bars[-1], bars[-2]["close"]
        live, done = bb.live_day(seed, last, t["close"], last, t["volume"], t["open"]), bb.summarize(bars, bars)["days"][0]
        for k in ("oc", "vol1", "chg1", "chg5"):
            self.assertAlmostEqual(live[k], done[k])
        self.assertIsNone(bb.live_day(seed, last, t["close"], last, 1)["oc"])             # 沒有開盤價：不知道紅黑，不猜

    def test_past_days_equal_the_summary_of_that_day(self):
        bars = _dicts(_wave())
        days = bb.summarize(bars, bars)["days"]
        self.assertEqual(len(days), 1 + bb.BACK_DAYS)
        for k in range(1, 1 + bb.BACK_DAYS):
            self.assertEqual(days[k], bb.summarize(bars[:-k], bars[:-k])["days"][0])
        self.assertAlmostEqual(days[0]["pos1"], days[1]["pos"])

    def test_short_history(self):
        bars = _dicts(_wave())
        self.assertIsNone(bb.summarize(bars[:19], bars[:19]))
        d = bb.summarize(bars[:20], bars[:20])["days"]
        self.assertEqual(len(d), 1)
        self.assertIsNone(d[0]["slope"])
        self.assertIsNone(d[0]["av"])

    def test_flat_prices_have_no_position(self):
        bars = _dicts(_flat(40))
        self.assertIsNone(bb.summarize(bars, bars)["days"][0]["pos"])

    def test_edge_only_when_both_bands_open(self):
        bars = _dicts([(100 + (i % 2), 0, 0, 100 + (i % 2), 1000) for i in range(40)] + [(108, 0, 0, 108, 5000)])
        d = bb.summarize(bars, bars)["days"][0]
        self.assertEqual(d["edge"], 1)
        self.assertGreater(d["bwx"], 1.2)
        self.assertGreater(d["pos"], 10)

    def test_live_bar_equals_the_full_recompute(self):
        bars = _dicts(_wave())
        seed, want = bb.summarize(bars[:-1], bars[:-1])["seed"], bb.summarize(bars, bars)["days"][0]
        got = bb.live_day(seed, bars[-2]["close"], bars[-1]["close"], bars[-2]["close"], bars[-1]["volume"])
        for k in ("pos", "pos1", "slope", "bw", "bwx", "vol", "av", "edge", "brk"):
            self.assertAlmostEqual(got[k], want[k], places=9, msg=k)

    def test_ex_dividend_day_scales_the_live_price_back(self):
        """昨收 100、今天參考價 95、現價 95＝沒漲沒跌：位階要跟昨收 100 算出來的一樣，不是憑空跌 5%。"""
        bars = _dicts(_wave())
        seed, last = bb.summarize(bars, bars)["seed"], bars[-1]["close"]
        a, b = bb.live_day(seed, last, last * 0.95, last * 0.95, 1), bb.live_day(seed, last, last, last, 1)
        self.assertAlmostEqual(a["pos"], b["pos"])
        self.assertAlmostEqual(a["slope"], b["slope"])


    def test_average_volume_after_a_split_uses_the_same_unit(self):
        """一拆四：之前每天 1,000 張、之後 4,000 張，其實沒變 → 均量比是 1；盤中遇到拆股那天也一樣。"""
        raw = _dicts([(400, 0, 0, 400, 1000)] * 35 + [(100, 0, 0, 100, 4000)] * 5)
        adj = [{**b, "close": 100.0, "volume": 4000} for b in raw]
        got = bb.summarize(adj, raw)
        self.assertEqual([d["av"] for d in got["days"]], [4000, 4000, 4000])
        self.assertEqual(got["seed"]["av"], 4000)
        before = bb.summarize(raw[:35], raw[:35])["seed"]
        self.assertEqual(bb.live_day(before, 400.0, 100.0, 100.0, 4000)["av"], 4000)
        self.assertEqual(bb.summarize(adj[:35], raw[:35])["seed"]["av"], 1000)            # 最後一根還是拆股前的單位


def _range(n=130, low=95.0, high=105.0, close=100.0, lean=0.0):
    """盤整：每天最高 high、最低 low，收盤在中間；lean＝每天墊高（正）或墊低（負）多少，讓季線有方向。"""
    return [(close + lean * i, high + lean * i, low + lean * i, close + lean * i, 1000) for i in range(n)]


def _brk(series):
    bars = _dicts(series)
    return bb.summarize(bars, bars)["days"][0]["brk"]


class BreakoutTests(unittest.TestCase):
    def test_first_close_above_the_box_by_hand(self):
        series = _range(lean=0.01) + [(102, 108, 101, 107.0, 3000)]
        side, box, price, season, near = _brk(series)
        top, bottom = 105 + 0.01 * 129, 95 + 0.01 * 110                                   # 前 20 根＝第 110～129 根
        self.assertEqual((side, price), (1, round(top, 2)))
        self.assertEqual(box, round((top / bottom - 1) * 100, 2))
        closes = [b[3] for b in series]
        self.assertEqual(season, round((sum(closes[-60:]) / sum(closes[-65:-5]) - 1) * 100, 3))
        self.assertGreater(season, 0)
        self.assertEqual(near, round((107 / top - 1) * 100, 2))

    def test_first_close_below_the_box_is_the_mirror(self):
        side, box, price, season, near = _brk(_range(lean=-0.01) + [(98, 99, 92, 93.0, 800)])
        bottom = 95 - 0.01 * 129
        self.assertEqual((side, price, near), (-1, round(bottom, 2), round((93 / bottom - 1) * 100, 2)))
        self.assertGreater(box, 10)
        self.assertLess(season, 0)

    def test_only_the_first_day_counts(self):
        up, down = _range() + [(102, 108, 101, 107.0, 3000)], _range() + [(98, 99, 92, 93.0, 800)]
        self.assertIsNone(_brk(up + [(107, 111, 106, 110.0, 3000)]))                       # 昨天已經站上：今天再創高不是第一天
        self.assertIsNone(_brk(down + [(93, 94, 90, 91.0, 800)]))
        back = up + [(107, 108, 103, 104.0, 1000)]
        self.assertIsNone(_brk(back))
        self.assertEqual(_brk(back + [(104, 110, 104, 109.0, 1000)])[0], 1)                # 跌回去再站上＝重新算第一天

    def test_touching_the_edge_or_an_intraday_spike_is_not_a_breakout(self):
        self.assertIsNone(_brk(_range() + [(102, 105, 101, 105.0, 3000)]))
        self.assertIsNone(_brk(_range() + [(102, 109, 101, 104.5, 3000)]))
        self.assertIsNone(_brk(_range() + [(98, 99, 95, 95.0, 3000)]))
        self.assertEqual(_brk(_range() + [(102, 105.1, 101, 105.1, 3000)])[0], 1)

    def test_needs_half_a_year_of_bars_and_no_bad_prices(self):
        last = [(102, 108, 101, 107.0, 3000)]
        self.assertIsNone(_brk(_range(120) + last))
        self.assertIsNotNone(_brk(_range(121) + last))
        self.assertIsNone(_brk(_range(60) + [(100, 105, 0, 100, 1)] + _range(69) + last))

    def test_the_half_year_high_is_older_than_the_box(self):
        old = [(120, 125, 118, 120.0, 1000)] + _range(119)
        self.assertEqual(_brk(_range(20) + old + [(102, 108, 101, 107.0, 3000)])[4], round((107 / 125 - 1) * 100, 2))
        self.assertEqual(_brk(_range(20) + old + _range(1) + [(102, 108, 101, 107.0, 3000)])[4], round((107 / 105 - 1) * 100, 2))   # 超過 120 根就不看

    def test_live_price_gives_the_same_answer_as_the_closed_bar(self):
        for close in (107.0, 93.0, 100.0, 105.0, 95.0):
            series = _range(lean=0.01)
            bars, seed = _dicts(series + [(100, 112, 90, close, 3000)]), None
            seed = bb.summarize(bars[:-1], bars[:-1])["seed"]
            last = bars[-2]["close"]
            self.assertEqual(bb.live_day(seed, last, close, last, 3000)["brk"], bb.summarize(bars, bars)["days"][0]["brk"], close)

    def test_ex_dividend_day_moves_the_breakout_price_with_the_reference(self):
        """昨收 100、今天參考價 95：箱頂 105 換成 99.75。現價 99.75 只是碰到、99.8 才是站上；不會因為除息就說跌破。"""
        bars = _dicts(_range())
        seed = bb.summarize(bars, bars)["seed"]
        self.assertIsNone(bb.live_day(seed, 100.0, 99.75, 95.0, 1)["brk"])
        self.assertIsNone(bb.live_day(seed, 100.0, 91.0, 95.0, 1)["brk"])
        self.assertEqual(bb.live_day(seed, 100.0, 99.8, 95.0, 1)["brk"][:3], [1, round((105 / 95 - 1) * 100, 2), 99.75])

    def test_breakout_price_is_in_that_days_money(self):
        """之後除權息過：日K整段乘 0.5，前一天的突破價還是要寫那天實際的價位。"""
        raw = _dicts(_range() + [(102, 108, 101, 107.0, 3000)])
        adj = [{**b, **{k: b[k] * 0.5 for k in ("open", "high", "low", "close")}} for b in raw]
        self.assertEqual(bb.summarize(adj, raw)["days"][0]["brk"], bb.summarize(raw, raw)["days"][0]["brk"])


class LiveQuoteTests(unittest.TestCase):
    def test_the_source_with_more_volume_wins(self):
        import tick_runs
        import turnover_rank

        mis = {c: {"close": 91.0, "prevClose": 100.0, "volume": v, "time": "13:10:00"} for c, v in (("9101", 25000), ("9102", 1005), ("9103", 5))}
        mis["9101"]["mid"] = [90.5, 91.5]
        for q in mis.values():
            q["open"] = 95.0
        ticks = {c: {"price": 100.0, "ref": None, "volume": v, "src": "t"} for c, v in (("9101", 20.0), ("9102", 1000.0), ("9104", 7.0))}
        ticks["9102"]["open"] = 94.0
        with patch.object(turnover_rank, "_live_memo", {"date": DAY, "quotes": mis}), patch.object(tick_runs, "quotes", lambda day: ticks):
            got = bb.live_quotes(DAY)
        self.assertEqual((got["9101"]["mid"], "mid" in got["9103"]), ([90.5, 91.5], False))
        self.assertEqual({c: (q["src"], q["ref"]) for c, q in got.items()}, {"9101": ("m", 100.0), "9102": ("t", 100.0), "9103": ("m", 100.0), "9104": ("t", None)})
        self.assertEqual({c: q["open"] for c, q in got.items()}, {"9101": 95.0, "9102": 94.0, "9103": 95.0, "9104": None})   # 逐筆沒帶開盤價的用證交所的

    def test_market_refresh_asks_often_and_leaves_the_interval_to_turnover_rank(self):
        import turnover_rank

        self.assertLess(bb.MARKET_SECONDS, turnover_rank.LIVE_TTL_SECONDS / 4)


class BandBoardPayloadTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"),
                        patch.object(fv, "_names", lambda: (lambda code: "名" + code)),
                        patch.object(bb, "_refresh_market", lambda now: None),
                        patch.object(bb, "MIN_LIVE_QUOTES", 2)]
        for p in self.patches:
            p.start()
        initialize_database()
        fv._table_ready = False
        fv._book = None
        bb._cache.clear()
        bb._margin.update({"key": None, "map": {}})
        _insert(_bars("9101", _wave()) + _bars("9102", _wave(base=50)) + _bars("9103", _wave(base=20)) + _bars("0050", _wave()))
        self.quotes = {}
        p = patch.object(bb, "live_quotes", lambda day: {c: q for c, q in self.quotes.items() if day == DAY})
        p.start()
        self.patches.append(p)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()
        fv._book = None
        bb._cache.clear()

    def _get(self, now, date=None):
        bb._cache.clear()
        out = bb.payload(date, now=now)
        return out, {r[0]: dict(zip(out["fields"], r)) for r in out["rows"]}

    def test_not_ready(self):
        self.assertEqual(bb.payload(now=_at(9, 30))["status"], "warming")

    def test_before_the_open_lists_the_last_day_and_no_etf(self):
        fv.rebuild("test")
        out, rows = self._get(_at(8, 50))
        self.assertEqual((out["status"], out["date"], out["live"]), ("ok", PREV, False))
        self.assertEqual(sorted(rows), ["9101", "9102", "9103"])
        self.assertEqual(rows["9101"]["src"], "k")
        self.assertEqual(out["prevDate"], "2026-12-10")

    def test_live_prices_join_after_the_open_and_yesterday_is_still_there(self):
        fv.rebuild("test")
        last = fv._book["entries"]["9101"].raw_last
        self.quotes = {"9101": {"price": last * 1.05, "ref": last, "volume": 3580.0, "src": "t"},
                       "9102": {"price": 40.0, "ref": None, "volume": 10.0, "src": "m"}}
        out, rows = self._get(_at(9, 30))
        self.assertEqual((out["date"], out["live"], out["session"], out["prevDate"]), (DAY, True, True, PREV))
        self.assertEqual(sorted(rows), ["9101", "9102"])                                 # 還沒有報價的不列（不拿昨天的充數）
        self.assertAlmostEqual(rows["9101"]["chg"], 5.0)
        self.assertEqual(rows["9101"]["vr"], round(3580 / (sum(1000 + i * 10 for i in range(60, 80)) / 20), 2))
        out2, rows2 = self._get(_at(9, 30), PREV)
        self.assertEqual((out2["date"], out2["live"], len(rows2)), (PREV, False, 3))
        self.assertAlmostEqual(rows["9101"]["pos1"], rows2["9101"]["pos"])

    def test_a_breakout_shows_live_after_the_close_and_the_next_morning(self):
        series = _range(lean=0.01)
        _insert(_bars("9104", series))
        fv.rebuild("test")
        last = fv._book["entries"]["9104"].raw_last
        other = {"price": 50.0, "ref": fv._book["entries"]["9102"].raw_last, "volume": 9.0, "src": "m"}
        self.quotes = {"9104": {"price": 107.0, "ref": last, "volume": 3000.0, "src": "t"}, "9102": other}
        live = self._get(_at(10, 0))[1]
        self.assertEqual(live["9104"]["brk"][0], 1)
        self.assertIsNone(live["9102"]["brk"])                                           # 日K不到半年
        self.quotes["9104"] = {**self.quotes["9104"], "price": 104.0}                      # 盤中又跌回來：當場就不列
        self.assertIsNone(self._get(_at(11, 0))[1]["9104"]["brk"])
        self.assertIsNone(self._get(_at(11, 0), PREV)[1]["9104"]["brk"])
        _insert([("9104", DAY + "T00:00:00+00:00", 102, 108, 101, 107.0, 3000)])
        fv.rebuild("test")
        done = self._get(_at(16, 40))[1]["9104"]
        self.assertEqual((done["src"], done["brk"]), ("k", live["9104"]["brk"]))
        self.assertEqual(self._get(_at(8, 30, day=15), DAY)[1]["9104"]["brk"], done["brk"])

    def _box_stock(self, **kw):
        """9104：盤整 95～105、收 100；9102 陪襯。"""
        _insert(_bars("9104", _range(), **kw))
        fv.rebuild("test")
        self.quotes = {"9102": {"price": 50.0, "ref": fv._book["entries"]["9102"].raw_last, "volume": 9.0, "src": "m"}}

    def test_touching_the_edge_is_not_a_breakout_even_when_a_later_event_rescales_the_bars(self):
        for code, price in (("9105", 23.1), ("9106", 11.4)):
            k = price / (105 if code == "9105" else 95)
            _insert(_bars(code, [tuple(round(x * k, 2) for x in b[:4]) + (1000,) for b in _range()]))
            _dividend(code, "2026-12-24", 0.95696946)                                    # 還沒到的除息：日K整段乘過因子、只留四位小數
        self._box_stock()
        for code, price in (("9105", 23.1), ("9106", 11.4)):
            self.quotes[code] = {"price": price, "ref": fv._book["entries"][code].raw_last, "volume": 9.0, "src": "t"}
        rows = self._get(_at(10, 0))[1]
        self.assertEqual((rows["9105"]["brk"], rows["9106"]["brk"]), (None, None))
        self.quotes["9105"]["price"], self.quotes["9106"]["price"] = 23.15, 11.35            # 多一個升降單位就算
        rows = self._get(_at(10, 0))[1]
        self.assertEqual((rows["9105"]["brk"][0], rows["9106"]["brk"][0]), (1, -1))

    def test_a_late_ex_dividend_event_is_not_a_breakdown_after_the_close(self):
        self._box_stock()
        self.quotes["9104"] = {"price": 94.0, "ref": 94.0, "volume": 900.0, "src": "m"}      # 除息參考價 94＝沒漲沒跌；事件表還沒有
        self.assertIsNone(self._get(_at(10, 0))[1]["9104"]["brk"])
        _insert([("9104", DAY + "T00:00:00+00:00", 94, 95, 93, 94.0, 900)])
        fv.rebuild("test")
        row = self._get(_at(14, 30))[1]["9104"]
        self.assertEqual((row["src"], row["brk"]), ("k", None))
        self.quotes["9104"]["ref"] = 100.0                                               # 參考價就是昨收：那是真的跌破
        self.assertEqual(self._get(_at(14, 30))[1]["9104"]["brk"][0], -1)

    def test_a_missing_bar_yesterday_does_not_make_today_the_first_day(self):
        self._box_stock(end="2026-12-10")                                                # 昨天那根沒到，昨天其實已經跌到 93
        _insert([("9104", DAY + "T00:00:00+00:00", 93, 93, 91, 92.0, 900)])
        fv.rebuild("test")
        self.quotes["9104"] = {"price": 92.0, "ref": 93.0, "volume": 900.0, "src": "m"}
        self.assertIsNone(self._get(_at(14, 30))[1]["9104"]["brk"])
        self.quotes["9104"]["ref"] = 100.0                                               # 昨天沒成交
        self.assertEqual(self._get(_at(14, 30))[1]["9104"]["brk"][0], -1)

    def test_a_missing_bar_still_does_not_count_once_that_day_quotes_are_gone(self):
        self._box_stock(end="2026-12-10")                                                # 前一天那根沒到；隔天、重新啟動以後手上沒有那天的報價可以對
        _insert([("9104", DAY + "T00:00:00+00:00", 93, 93, 91, 92.0, 900)])
        _insert([(c, DAY + "T00:00:00+00:00", 50, 51, 49, 50.0, 900) for c in ("9101", "9102", "9103")])
        fv.rebuild("test")
        self.quotes = {}
        row = self._get(_at(14, 30))[1]["9104"]
        self.assertEqual((row["src"], row["brk"]), ("k", None))
        _insert([("9104", PREV + "T00:00:00+00:00", 100, 101, 99, 100.0, 900)])           # 那根補進來了：真的是今天才跌破
        fv.rebuild("test")
        self.assertEqual(self._get(_at(14, 30))[1]["9104"]["brk"][0], -1)

    def test_a_price_between_bid_and_ask_needs_that_side_past_the_edge_too(self):
        self._box_stock()
        last = fv._book["entries"]["9104"].raw_last
        for mid, want in (([105.0, 105.5], None), ([105.5, 106.0], 1), ([94.5, 95.0], None), ([94.0, 94.5], -1)):
            self.quotes["9104"] = {"price": sum(mid) / 2, "ref": last, "volume": 900.0, "src": "m", "mid": mid}
            brk = self._get(_at(10, 0))[1]["9104"]["brk"]
            self.assertEqual(brk and brk[0], want, mid)
        self.quotes["9104"] = {"price": 105.25, "ref": last, "volume": 900.0, "src": "m"}     # 真的成交在 105.25：照算
        self.assertEqual(self._get(_at(10, 0))[1]["9104"]["brk"][0], 1)

    def test_an_ex_dividend_day_without_a_reference_price_uses_the_event(self):
        _dividend("9104", DAY, 0.96)
        self._box_stock()
        self.quotes["9104"] = {"price": 94.0, "ref": None, "volume": 900.0, "src": "t"}      # 箱底 95 換成今天的錢是 91.2
        row = self._get(_at(9, 5))[1]["9104"]
        self.assertEqual((row["brk"], row["chg"]), (None, round((94 / 96 - 1) * 100, 2)))
        self.quotes["9104"]["price"] = 91.0
        self.assertEqual(self._get(_at(9, 5))[1]["9104"]["brk"][:3], [-1, 10.53, 91.2])

    def test_a_cash_issue_day_can_still_break_out_after_the_close(self):
        _rights("9104", DAY, 100.0, 95.0, 100.0)                                         # 現金增資：交易所的參考價還是昨收 100，還原價照 95 算
        _insert([("9104", DAY + "T00:00:00+00:00", 100, 107, 99, 106.0, 900)])
        self._box_stock()
        self.quotes["9104"] = {"price": 106.0, "ref": 100.0, "volume": 900.0, "src": "t"}
        _insert(_bars("9104", _range()))
        fv.rebuild("test")
        row = self._get(_at(14, 30))[1]["9104"]
        self.assertEqual((row["src"], row["brk"][0], row["brk"][2]), ("k", 1, 99.75))

    def test_a_holiday_without_quotes_keeps_the_last_day(self):
        fv.rebuild("test")
        self.assertEqual(self._get(_at(10, 0))[0]["date"], PREV)

    def test_after_the_close_daily_bars_win_and_the_late_market_uses_the_last_quote(self):
        _insert(_bars("9101", _wave(81), end=DAY))
        fv.rebuild("test")
        self.quotes = {c: {"price": 21.0, "ref": 20.0, "volume": 5.0, "src": "m"} for c in ("9101", "9103")}
        out, rows = self._get(_at(14, 30))
        self.assertEqual((out["date"], out["live"], out["session"], out["bars"]), (DAY, True, False, 1))
        self.assertEqual({c: r["src"] for c, r in rows.items()}, {"9101": "k", "9103": "m"})

    def test_stocks_without_a_daily_bar_stay_after_the_daily_bars_are_final(self):
        _insert(_bars("9101", _wave(81), end=DAY))
        fv.rebuild("test")
        fv._book["final"] = True
        self.quotes = {"9103": {"price": 21.0, "ref": 20.0, "volume": 5.0, "src": "m", "time": "13:30:00"}}
        with patch.object(bb, "_refresh_market") as refresh:
            out, rows = self._get(_at(18, 0))
            refresh.assert_not_called()                                                  # 到齊以後不再叫報價
        self.assertEqual({c: r["src"] for c, r in rows.items()}, {"9101": "k", "9103": "m"})
        self.assertEqual((out["bars"], out["count"], out["marketAsOf"]), (1, 2, "13:30:00"))
        with patch.object(bb, "live_quotes", lambda day: self.quotes if day == DAY else {}):
            out, rows = self._get(_at(8, 30, day=15))                                    # 隔天開盤前也還在
        self.assertEqual((out["date"], out["live"], sorted(rows)), (DAY, False, ["9101", "9103"]))

    def test_a_missing_bar_yesterday_is_not_treated_as_a_corporate_action(self):
        series = _wave()
        _insert(_bars("9104", series, end="2026-12-10") + _bars("9105", series, end="2026-12-10"))
        fv.rebuild("test")
        last = series[-1][3]
        self.quotes = {"9101": {"price": last, "ref": last, "volume": 9.0, "src": "t"},
                       "9104": {"price": last * 1.1, "ref": round(last * 1.09, 2), "volume": 9.0, "src": "m"},   # 昨天漲 9%、那根日K沒到
                       "9105": {"price": last * 1.1, "ref": last, "volume": 9.0, "src": "m"}}                     # 昨天沒成交
        out, rows = self._get(_at(9, 30))
        self.assertEqual((sorted(rows), out["behind"]), (["9101", "9105"], 1))

    def test_dates_that_are_not_kept(self):
        fv.rebuild("test")
        self.assertEqual(self._get(_at(8, 0), "2026-12-09")[0]["status"], "ok")
        self.assertEqual(self._get(_at(8, 0), "2026-12-08")[0]["status"], "none")
        self.assertEqual(self._get(_at(8, 0), DAY)[0]["status"], "none")

    def test_ex_dividend_change_uses_the_reference_price(self):
        _dividend("9101", PREV, 0.95)
        fv.rebuild("test")
        _out, rows = self._get(_at(8, 0))
        e = fv._book["entries"]["9101"]
        self.assertAlmostEqual(rows["9101"]["chg"], round((e.raw_last / (e.raw_prev * 0.95) - 1) * 100, 2))

    def test_a_cash_issue_day_reads_the_same_before_and_after_the_official_bar(self):
        last = _wave()[-1][3]
        _rights("9101", DAY, last, round(last * 0.95, 2), last)                                 # 現金增資：交易所的基準價還是昨收
        fv.rebuild("test")
        q = {"price": round(last * 1.01, 2), "ref": last, "volume": 2500.0, "src": "t", "open": last}
        self.quotes = {"9101": q, "9102": {"price": 55.0, "ref": fv._book["entries"]["9102"].raw_last, "volume": 9.0, "src": "t"}}
        live = self._get(_at(10, 0))[1]["9101"]
        fv._save(DAY, [], {"refMismatch": {"9101": {"ref": last, "base": last, "baseDate": PREV}}})
        c = q["price"]
        _insert([("9101", DAY + "T00:00:00+00:00", last, c, last, c, 2500)])
        fv.rebuild("test")
        out, rows = self._get(_at(16, 40))
        self.assertEqual((out["unchecked"], live["src"], rows["9101"]["src"]), (0, "t", "k"))
        self.assertAlmostEqual(rows["9101"]["chg"], 1.0, places=1)                       # 對昨收，不是對除權參考價（那樣是 +6%）
        self.assertEqual({**live, "src": ""}, {**rows["9101"], "src": ""})               # 盤中看到的跟收盤後一樣
        self.assertEqual(self._get(_at(8, 30, day=15), DAY)[1]["9101"]["chg"], rows["9101"]["chg"])   # 隔天看前一天也在

    def test_a_cash_issue_after_a_day_without_trades_is_not_dropped(self):
        series = _wave()
        _insert(_bars("9104", series, end="2026-12-10"))                                  # 昨天沒成交，今天現金增資除權
        last = series[-1][3]
        _rights("9104", DAY, last, round(last * 0.95, 2), last)
        fv.rebuild("test")
        quote = {"price": last, "ref": last, "volume": 9.0, "src": "m"}
        self.quotes = {"9104": quote, "9102": {**quote, "ref": fv._book["entries"]["9102"].raw_last}}
        out, rows = self._get(_at(9, 30))
        self.assertEqual((out["behind"], rows["9104"]["chg"]), (0, 0.0))

    def test_a_missing_bar_after_a_cash_issue_day_is_still_left_out(self):
        series = _wave()
        _insert(_bars("9104", series, end="2026-12-10"))                                  # 昨天除權、有成交，那根日K還沒到
        last = series[-1][3]
        _rights("9104", PREV, last, round(last * 0.9, 2), last)
        fv.rebuild("test")
        quote = {"price": last, "ref": round(last * 0.955, 1), "volume": 9.0, "src": "m"}  # 參考價＝昨天的收盤，剛好在除權參考價和前收盤之間
        self.quotes = {"9104": quote, "9102": {**quote, "ref": fv._book["entries"]["9102"].raw_last}}
        out, rows = self._get(_at(9, 30))
        self.assertEqual((out["behind"], sorted(rows)), (1, ["9102"]))

    def test_margin_ratios_use_the_newest_day_each_market_has(self):
        import margin_balance

        fv.rebuild("test")
        with get_connection() as connection:
            margin_balance._schema(connection)
            connection.executemany(
                "INSERT INTO margin_daily (trade_date, stock_code, market, margin_buy, margin_sell, margin_repay, margin_prev, margin_balance, margin_limit, short_balance, source, updated_at) "
                "VALUES (?, ?, 'TSE', 0, 0, 0, 0, ?, 5000, ?, '', '')",
                [("2026-12-10", "9101", 1000, 100), ("2026-12-10", "9102", 1000, 300), (PREV, "9101", 1000, 250), (PREV, "9103", 0, 5), (DAY, "9101", 1000, 900)])
        out, rows = self._get(_at(8, 0))
        self.assertEqual(out["marginDate"], PREV)
        self.assertEqual((rows["9101"]["ssr"], rows["9102"]["ssr"], rows["9103"]["ssr"]), (25.0, 30.0, None))   # 之後那天的不能用
        self.assertEqual((rows["9101"]["mur"], rows["9103"]["mur"]), (20.0, 0.0))


if __name__ == "__main__":
    unittest.main()
