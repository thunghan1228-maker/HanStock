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
        for k in ("pos", "pos1", "slope", "bw", "bwx", "vol", "av", "edge"):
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


class LiveQuoteTests(unittest.TestCase):
    def test_the_source_with_more_volume_wins(self):
        import tick_runs
        import turnover_rank

        mis = {c: {"close": 91.0, "prevClose": 100.0, "volume": v, "time": "13:10:00"} for c, v in (("9101", 25000), ("9102", 1005), ("9103", 5))}
        ticks = {c: {"price": 100.0, "ref": None, "volume": v, "src": "t"} for c, v in (("9101", 20.0), ("9102", 1000.0), ("9104", 7.0))}
        with patch.object(turnover_rank, "_live_memo", {"date": DAY, "quotes": mis}), patch.object(tick_runs, "quotes", lambda day: ticks):
            got = bb.live_quotes(DAY)
        self.assertEqual({c: (q["src"], q["ref"]) for c, q in got.items()}, {"9101": ("m", 100.0), "9102": ("t", 100.0), "9103": ("m", 100.0), "9104": ("t", None)})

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
        q = {"price": round(last * 1.01, 2), "ref": last, "volume": 2500.0, "src": "t"}
        self.quotes = {"9101": q, "9102": {"price": 55.0, "ref": fv._book["entries"]["9102"].raw_last, "volume": 9.0, "src": "t"}}
        live = self._get(_at(10, 0))[1]["9101"]
        fv._save(DAY, [], {"refMismatch": {"9101": {"ref": last, "base": last, "baseDate": PREV}}})
        c = q["price"]
        _insert([("9101", DAY + "T00:00:00+00:00", c, c, c, c, 2500)])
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
