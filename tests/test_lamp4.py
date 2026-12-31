"""四組天燈（lamp4.py）：收盤站上／跌破前 13／21／34／55 根高低點各一盞；首次 4 天燈、連續幾根、四組各自在多方還是空方；
全市場名單直接用翻轉直線那份還原日K（flip_live 的 book），不另外讀日K、不問永豐。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
import flip_live as fv
import lamp4
import price_adjust
import mrl_daily_live as md
from database import get_connection, initialize_database
from tests.test_flip_live import PREV, _bars, _dividend, _flat, _insert, _rights


def _b(high, low, close, volume=1000):
    return {"ts": "", "open": close, "high": high, "low": low, "close": close, "volume": volume}


def _quiet(n, high=101.0, low=99.0, close=100.0):
    return [_b(high, low, close) for _ in range(n)]


class LampCountTests(unittest.TestCase):
    def test_one_lamp_per_window_whose_previous_bars_are_all_below_the_close(self):
        for prior, want in ((12, 0), (13, 1), (20, 1), (21, 2), (33, 2), (34, 3), (54, 3), (55, 4), (300, 4)):
            bars = _quiet(prior) + [_b(103, 100, 102)]
            self.assertEqual(lamp4.counts(bars)[-1], want, prior)

    def test_close_must_be_above_the_high_not_just_equal(self):
        bars = _quiet(60) + [_b(101.5, 100, 101.0)]                 # 收盤＝前高：不算
        self.assertEqual(lamp4.counts(bars)[-1], 0)
        bars = _quiet(60) + [_b(103, 100, 101.01)]
        self.assertEqual(lamp4.counts(bars)[-1], 4)

    def test_a_higher_bar_inside_the_window_cuts_the_count(self):
        bars = _quiet(40) + [_b(110, 99, 100)] + _quiet(20) + [_b(103, 100, 102)]   # 前 21 根以前有一根高點 110
        self.assertEqual(lamp4.counts(bars)[-1], 1)                  # 只高過最近 20 根 → 13 那一組

    def test_ground_lamps_are_negative_and_mirror_the_rule(self):
        for prior, want in ((12, 0), (13, -1), (21, -2), (34, -3), (55, -4)):
            bars = _quiet(prior) + [_b(100, 97, 98)]
            self.assertEqual(lamp4.counts(bars)[-1], want, prior)
        bars = _quiet(60) + [_b(100, 98.5, 99.0)]                    # 收盤＝前低：不算
        self.assertEqual(lamp4.counts(bars)[-1], 0)

    def test_prices_that_differ_only_by_rounding_noise_are_not_a_breakout(self):
        bars = _quiet(60) + [_b(103, 100, 101.0 * (1 + 5e-10))]     # 還原價乘出來差十億分之一以內：當成一樣
        self.assertEqual(lamp4.counts(bars)[-1], 0)
        bars = _quiet(60) + [_b(103, 100, 101.0 * (1 + 1e-7))]
        self.assertEqual(lamp4.counts(bars)[-1], 4)
        bars = _quiet(60) + [_b(100, 97, 99.0 * (1 - 5e-10))]
        self.assertEqual(lamp4.counts(bars)[-1], 0)

    def test_stair_sums_match_the_single_stock_sides(self):
        bars = [{"high": 100 + (i * 37) % 23 + i / 3, "low": 90 + (i * 29) % 19 + i / 3, "close": 95 + (i * 41) % 27 + i / 3, "volume": 1} for i in range(140)]
        sums = lamp4.stair_sums(bars)
        for end in (1, 14, 40, 70, 139, 140):                        # 每一根都要跟「把那一根當成最後一根」的 st 同一邊
            st = lamp4.summarize(bars[:end])["st"]
            self.assertEqual(sums[end - 1], sum((x > 0) - (x < 0) for x in st))
        self.assertEqual(lamp4.stair_sums([]), [])

    def test_every_bar_gets_its_own_count(self):
        bars = _quiet(55) + [_b(103, 100, 102), _b(103, 101, 102.5), _b(106, 102, 105)]
        self.assertEqual(lamp4.counts(bars)[-3:], [4, 0, 4])        # 中間那根收 102.5 沒過前一根高點 103


class LampSummaryTests(unittest.TestCase):
    def test_first_four_means_the_previous_lit_bar_was_not_four_sky_lamps(self):
        base = _quiet(55)
        s = lamp4.summarize(base + [_b(103, 100, 102)])
        self.assertEqual((s["n"], s["prev"], s["run"]), (4, 0, 1))
        self.assertTrue(lamp4.is_first(s))
        s = lamp4.summarize(base + [_b(103, 100, 102), _b(106, 102, 105)])      # 昨天就 4 盞了
        self.assertEqual((s["n"], s["prev"], s["run"]), (4, 4, 2))
        self.assertEqual(s["st"], [2, 2, 2, 2])                      # 同一邊再亮一次不算重新翻：還是從第一根算起
        self.assertFalse(lamp4.is_first(s))
        # 4 盞 → 隔一根沒亮 → 又 4 盞：上一次亮燈是 4 盞，不算首次；連續只算 1 根
        s = lamp4.summarize(base + [_b(103, 100, 102), _b(103, 101, 102.5), _b(106, 102, 105)])
        self.assertEqual((s["n"], s["prev"], s["run"], s["c5"]), (4, 4, 1, [0, 0, 4, 0, 4]))
        self.assertFalse(lamp4.is_first(s))

    def test_first_four_again_after_a_smaller_or_opposite_lamp(self):
        # 前面有一根高點 104（離今天 14～20 根）：今天收 103 只過最近 13 根＝1 盞；隔天收 106 全過＝4 盞，上一次是 1 盞 → 首次
        bars = _quiet(40) + [_b(104, 99, 100)] + _quiet(15) + [_b(103.5, 100, 103), _b(107, 103, 106)]
        s = lamp4.summarize(bars)
        self.assertEqual((s["n"], s["prev"], s["run"]), (4, 1, 1))  # 連續只算 4 盞的：昨天那根 1 盞不算進去
        self.assertTrue(lamp4.is_first(s))
        s = lamp4.summarize(_quiet(55) + [_b(100, 97, 98), _b(104, 98, 103)])   # 昨天 4 盞地燈、今天 4 盞天燈：也是首次
        self.assertEqual((s["n"], s["prev"], s["run"], s["st"]), (4, -4, 1, [1, 1, 1, 1]))
        self.assertTrue(lamp4.is_first(s))
        down = lamp4.summarize(_quiet(55) + [_b(100, 97, 98)])
        self.assertEqual((down["n"], down["prev"], down["run"]), (-4, 0, 1))
        self.assertTrue(lamp4.is_first(down))
        down = lamp4.summarize(_quiet(55) + [_b(100, 97, 98), _b(98, 95, 96), _b(96, 93, 94)])   # 連三根 4 盞地燈
        self.assertEqual((down["n"], down["prev"], down["run"], down["c5"]), (-4, -4, 3, [0, 0, -4, -4, -4]))
        self.assertFalse(lamp4.is_first(down))
        self.assertFalse(lamp4.is_first(lamp4.summarize(_quiet(60))))

    def test_each_window_remembers_its_side_and_how_long_ago_it_flipped(self):
        s = lamp4.summarize(_quiet(55) + [_b(103, 100, 102)] + [_b(103, 101, 102) for _ in range(3)])
        self.assertEqual(s["st"], [4, 4, 4, 4])                      # 四組都在 3 根前翻多（含當根共 4 根）
        self.assertEqual(s["n"], 0)
        # 3 根後有一根下影線打到 96；再 15 根後收 98.5：只破最近 15 根的低點 → 只有 13 那一組翻空，其他三組還在多方
        bars = (_quiet(55) + [_b(103, 100, 102)] + [_b(103, 101, 102) for _ in range(3)] + [_b(103, 96, 102)]
                + [_b(103, 101, 102) for _ in range(15)] + [_b(102, 98, 98.5)])
        s = lamp4.summarize(bars)
        self.assertEqual(s["n"], -1)
        self.assertEqual(s["st"], [-1, 21, 21, 21])
        self.assertEqual(lamp4.summarize(_quiet(80))["st"], [0, 0, 0, 0])   # 從來沒突破、跌破過

    def test_ten_day_average_against_sixty_day_average_for_the_last_bars(self):
        """老師連三買「主力＋投信」那一類：每一根的 10 日均線在 60 日均線上面 1／下面 −1／一樣 0／不滿 60 根 0；下一根收在哪裡會變邊也對得起來。"""
        import random

        rng = random.Random(4)
        for size in (1, 11, 58, 59, 60, 61, 71, 72, 130):
            for _ in range(8):
                close, bars = 50.0, []
                for k in range(size + 1):
                    close = round(max(1.0, close * (1 + rng.uniform(-0.04, 0.04))), 2)
                    bars.append({**_b(close + 0.5, close - 0.5, close), "ts": f"d{k:03}", "volume": 1000})
                closes = [b["close"] for b in bars]

                def side(end):
                    if end < 60:
                        return 0
                    gap = round(6 * sum(closes[end - 10:end]) - sum(closes[end - 60:end]), 6)
                    return (gap > 0) - (gap < 0)

                before, after = lamp4.summarize(bars[:-1], bars[:-1]), lamp4.summarize(bars, bars)
                self.assertEqual(after["ma"], side(size + 1))
                self.assertEqual([r[5] for r in after["hist"]], [side(end) for end in range(max(size + 1 - lamp4.HIST_DAYS, 0) + 1, size + 2)] if after["hist"] else [])
                self.assertEqual(bool(after["hist"]), any(side(end) for end in range(max(size + 1 - lamp4.HIST_DAYS, 0) + 1, size + 2)) or any(r[1] for r in after["hist"]))
                self.assertEqual(lamp4.next_ma(before, closes[-1]), after["ma"])       # 昨天的合計＋今天的價格＝今天收盤後算的
                level = lamp4.ma_level(before)
                self.assertEqual(level is None, size < 59)
                if level is not None:
                    self.assertEqual([lamp4.next_ma(before, level + d) for d in (0.01, 0, -0.01)], [1, 0, -1])

    def test_equal_averages_are_on_neither_side(self):
        s = lamp4.summarize(_quiet(80))
        self.assertEqual((s["ma"], lamp4.ma_level(s)), (0, s["end"]))
        self.assertEqual([lamp4.ma_side(1000.0, v) for v in (6000.0, 5999.99, 6000.01)], [0, 1, -1])

    def test_short_or_empty_history(self):
        self.assertIsNone(lamp4.summarize([]))
        s = lamp4.summarize(_quiet(3) + [_b(103, 100, 102)])
        self.assertEqual((s["n"], s["c5"], s["st"]), (0, [0, 0, 0, 0, 0], [0, 0, 0, 0]))


class LampPayloadTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        fv._table_ready = False
        fv._book = None
        lamp4._cache.update({"key": None, "payload": None})
        names = {"2330": "甲", "2317": "乙", "1101": "丙", "0050": "丁", "2881A": "戊", "6488": "己"}
        self.names = patch.object(fv, "_names", lambda: (lambda code: names.get(code, "")))
        self.names.start()
        self.no_sinopac = [patch.object(md, "_snapshot_quotes", side_effect=AssertionError("不該問永豐 Snapshot")),
                           patch("pick_list_preview.live_quotes", side_effect=AssertionError("不該問永豐／證交所")),
                           patch("snapshot_live_bars.fetch", side_effect=AssertionError("不該問永豐 Snapshot"))]
        for p in self.no_sinopac:
            p.start()
        up = _flat(119) + [(101.0, 104.0, 100.0, 103.0, 30000)]                  # 最後一根收 103：四盞天燈
        down = _flat(119) + [(99.0, 100.0, 96.0, 97.0, 30000)]                   # 最後一根收 97：四盞地燈
        _insert(_bars("2330", up) + _bars("2317", down) + _bars("1101", _flat()) + _bars("0050", up) + _bars("2881A", up)
                + _bars("6488", _flat(110), end="2026-12-10"))                    # 6488 最後一天沒成交

    def tearDown(self):
        for p in self.no_sinopac:
            p.stop()
        self.names.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()
        fv._book = None
        lamp4._cache.update({"key": None, "payload": None})

    def _rows(self, out):
        return {r[0]: dict(zip(out["fields"], r)) for r in out["rows"]}

    def test_warming_until_the_book_is_built(self):
        out = lamp4.payload()
        self.assertEqual((out["status"], out["rows"], out["date"]), ("warming", [], None))

    def test_market_rows_come_from_the_flip_book_without_reading_anything_else(self):
        self.assertIsNotNone(fv.rebuild("test"))
        real, sql = database.get_connection, []

        class Spy:                                                               # 記下 payload() 這一次問了資料庫什麼
            def __init__(self):
                self.cm = real()

            def __enter__(self):
                conn = self.cm.__enter__()
                conn.set_trace_callback(sql.append)
                return conn

            def __exit__(self, *exc):
                return self.cm.__exit__(*exc)

        with patch.object(fv, "get_connection", Spy), patch.object(database, "get_connection", Spy):
            out = lamp4.payload()
        asked = [q for q in sql if q.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE", "REPLACE"))]
        self.assertTrue(all("flip_line_days" in q and q.lstrip().upper().startswith("SELECT") for q in asked), asked)   # 只讀那天存的那一筆
        self.assertLessEqual(len(asked), 1)
        self.assertFalse(any("bars_1d" in q for q in asked), asked)              # 日K一根都不再讀
        with patch.object(fv, "get_connection", side_effect=AssertionError("book 沒變不該碰資料庫")), \
                patch.object(database, "get_connection", side_effect=AssertionError("book 沒變不該碰資料庫")):
            self.assertIs(lamp4.payload(), out)
        self.assertEqual((out["status"], out["date"], out["windows"]), ("ok", PREV, [13, 21, 34, 55]))
        rows = self._rows(out)
        self.assertEqual(sorted(rows), ["1101", "2317", "2330"])                 # ETF、特別股、最後一天沒成交的不列
        self.assertEqual((out["count"], out["total"], out["complete"], out["unchecked"]), (3, 4, False, 0))   # 4 檔裡只到 3 檔（不到九成）
        a = rows["2330"]
        self.assertEqual((a["name"], a["close"], a["chg"], a["n"], a["prev"], a["run"], a["c5"], a["st"]),
                         ("甲", 103.0, 3.0, 4, 0, 1, [0, 0, 0, 0, 4], [1, 1, 1, 1]))
        self.assertEqual(a["v20"], (19 * 10000 + 30000) / 20)
        self.assertEqual(a["vol"], 30000)                                        # 當天量（沒還原的那份）
        b = rows["2317"]
        self.assertEqual((b["chg"], b["n"], b["st"]), (-3.0, -4, [-1, -1, -1, -1]))
        self.assertEqual((rows["1101"]["n"], rows["1101"]["st"]), (0, [0, 0, 0, 0]))

    def test_same_book_is_answered_from_cache_and_a_changed_book_is_recomputed(self):
        fv.rebuild("test")
        first = lamp4.payload()
        self.assertIs(lamp4.payload(), first)
        _insert(_bars("1101", _flat(119) + [(101.0, 104.0, 100.0, 103.0, 30000)]))   # 那天的日K換了（晚到、量補正）
        self.assertEqual(fv.refresh_changed(), ["1101"])
        again = lamp4.payload()
        self.assertIsNot(again, first)
        self.assertEqual(self._rows(again)["1101"]["n"], 4)

    def test_change_percent_uses_the_ex_dividend_reference_price(self):
        _dividend("2330", PREV, 0.95)                                            # 除息日：參考價＝前一天收盤 100 × 0.95
        fv.rebuild("test")
        a = self._rows(lamp4.payload())["2330"]
        self.assertEqual(a["chg"], round((103.0 / 95.0 - 1) * 100, 2))
        self.assertEqual(a["n"], 4)                                              # 還原以後前面的高點變 95.95，一樣全過

    def test_lamps_are_counted_on_adjusted_prices_so_an_ex_dividend_gap_is_not_a_breakdown(self):
        _insert(_bars("9501", _flat(119) + [(95.0, 96.0, 94.5, 95.0, 30000)]))   # 除息日收 95＝參考價：其實平盤
        _dividend("9501", PREV, 0.95)
        fv.rebuild("test")
        a = self._rows(lamp4.payload())["9501"]
        self.assertEqual((a["n"], a["chg"], a["st"]), (0, 0.0, [0, 0, 0, 0]))    # 用沒還原的價位算會是 4 盞地燈

    def test_a_stock_whose_ex_dividend_event_is_still_missing_is_left_out_until_it_arrives(self):
        _insert(_bars("9501", _flat(119) + [(95.0, 96.0, 94.5, 95.0, 30000)]))   # 除息日收 95，可是事件表還沒有這一筆
        fv.rebuild("test")
        fv._save(PREV, [], {"refMismatch": {"9501": {"ref": 95.0}, "2330": {"ref": 100.0}}})   # 盤中：參考價 95 跟昨收 100 對不上；2330 是日K晚到，現在對得上
        out = lamp4.payload()
        self.assertEqual(out["unchecked"], 1)
        self.assertNotIn("9501", self._rows(out))                                # 還原價是錯的：假的 4 盞地燈不列
        self.assertIn("2330", self._rows(out))
        _dividend("9501", PREV, 0.95)                                            # 事件補進來：book 換、名單回來，而且不是地燈
        self.assertEqual(fv.refresh_changed(), ["9501"])
        out = lamp4.payload()
        self.assertEqual((out["unchecked"], self._rows(out)["9501"]["n"]), (0, 0))

    def _cash_issue(self, ref, *, prev=100.0, theory=95.0, base=100.0, note="權"):
        """9501 今天除權（前一天收盤 prev、除權參考價 theory、交易所的開盤基準價 base）收 103；ref＝盤中報價的參考價（None＝盤中沒輪到這檔）。
        回 (不列幾檔, 9501 那列或 None)。"""
        _insert(_bars("9501", _flat(119) + [(101.0, 104.0, 100.0, 103.0, 30000)]))
        if theory:
            _rights("9501", PREV, prev, theory, base, note)
        fv.rebuild("test")
        fv._save(PREV, [], {"refMismatch": {"9501": {"ref": ref, "base": 100.0}} if ref else {}})
        return self._list("9501")

    def _list(self, code):
        lamp4._cache.update({"key": None, "payload": None})
        out = lamp4.payload()
        return out["unchecked"], self._rows(out).get(code)

    def test_a_cash_issue_whose_exchange_base_is_the_previous_close_is_listed(self):
        skipped, a = self._cash_issue(100.0)                                     # 現金增資：交易所的基準價＝昨收，沒扣掉增資那部分
        self.assertEqual((skipped, a["n"], a["chg"]), (0, 4, 3.0))               # 漲跌照交易所的基準價（103 對 100），不是對 95

    def test_a_cash_issue_nobody_polled_still_reads_the_exchange_change(self):
        skipped, a = self._cash_issue(None)                                      # 冷門股盤中沒輪到、或事件收盤後才進來：沒有對不上的紀錄
        self.assertEqual((skipped, a["chg"]), (0, 3.0))                          # 以前是 +8.42%（對除權參考價 95）

    def test_a_cash_issue_with_a_dividend_on_the_same_day_is_listed(self):
        skipped, a = self._cash_issue(98.0, base=98.0, note="權息")              # 同一天配息 2 元：基準價只扣掉息
        self.assertEqual((skipped, a["chg"]), (0, round((103 / 98 - 1) * 100, 2)))

    def test_a_cash_issue_priced_above_the_market_is_listed(self):
        skipped, a = self._cash_issue(95.0, theory=96.0, base=95.0, note="權息")  # 認購價比市價高：基準價比除權參考價還低
        self.assertEqual((skipped, a["chg"]), (0, round((103 / 95 - 1) * 100, 2)))

    def test_other_mismatches_stay_hidden(self):
        for why, kw in {"事件還沒補": {"ref": 97.0, "theory": None}, "參考價不是交易所的基準價": {"ref": 97.5},
                        "前一根日K沒到（事件記的昨收不一樣）": {"ref": 105.0, "prev": 108.0, "theory": 102.6, "base": 105.0},
                        "表上沒有基準價": {"ref": 100.0, "base": None}}.items():
            with self.subTest(why):
                self.tearDown()
                self.setUp()
                self.assertEqual(self._cash_issue(**kw), (1, None))

    def test_a_late_event_stays_hidden_until_the_book_has_it(self):
        _insert(_bars("9501", _flat(119) + [(80.0, 82.0, 79.0, 81.0, 30000)]))   # 配股除權：100 → 80，事件還沒進來
        fv.rebuild("test")
        fv._save(PREV, [], {"refMismatch": {"9501": {"ref": 80.0, "base": 100.0}}})
        self.assertEqual(self._list("9501"), (1, None))
        _rights("9501", PREV, 100.0, 80.0, 80.0)
        self.assertEqual(self._list("9501"), (1, None))                          # 資料庫有了、book 還沒換：還原價還是錯的（假的 4 盞地燈）
        self.assertEqual(fv.refresh_changed(), ["9501"])
        skipped, a = self._list("9501")
        self.assertEqual((skipped, a["n"], a["chg"]), (0, 4, 1.25))                 # 還原以後是創新高，不是跌破

    def test_a_capital_reduction_in_the_same_gap_uses_the_whole_factor(self):
        """停牌減資（100 → 125）那段日子又除息 2 元：漲跌要對 122.5，不是對交易所除息那天的 98。"""
        _insert(_bars("9501", _flat(119) + [(121.0, 124.0, 120.0, 122.5, 30000)]))
        _rights("9501", PREV, 100.0, 98.0, 98.0, "息")
        price_adjust.save_events([{"code": "9501", "date": PREV, "prevClose": 100.0, "refPrice": 125.0, "source": "tpex", "kind": "reduction", "note": ""}])
        fv.rebuild("test")
        skipped, a = self._list("9501")
        self.assertEqual((skipped, abs(a["chg"])), (0, 0.0))

    def test_events_are_read_once_per_book(self):
        import dividend_adjust

        with patch.object(dividend_adjust, "recent_events", wraps=dividend_adjust.recent_events) as read:
            self._cash_issue(None)
            for _ in range(3):
                self.assertEqual(self._list("9501")[1]["chg"], 3.0)
        self.assertEqual(read.call_count, 1)

    def test_events_that_cannot_be_read_keep_the_stock_hidden(self):
        with patch("dividend_adjust.recent_events", side_effect=RuntimeError("db locked")), self.assertLogs("lamp4", level="WARNING"):
            self.assertEqual(self._cash_issue(100.0), (1, None))

    def test_reference_check_failure_never_breaks_the_list(self):
        fv.rebuild("test")
        with patch.object(fv, "_load_payload", side_effect=RuntimeError("db locked")), self.assertLogs("lamp4", level="WARNING"):
            out = lamp4.payload()
        self.assertEqual((out["status"], out["count"], out["unchecked"]), ("ok", 3, 0))

    def test_partly_arrived_day_is_flagged_incomplete_and_completes_when_the_rest_lands(self):
        codes = ["%04d" % c for c in range(9401, 9421)]                          # 20 檔：先到 10 檔（上市先到、上櫃晚到）
        _insert([r for c in codes for r in _bars(c, _flat(119), end="2026-12-10")])
        _insert([r for c in codes[:10] for r in _bars(c, [(100.0, 101.0, 99.0, 100.0, 10000)])])
        fv.rebuild("test")
        out = lamp4.payload()
        self.assertEqual((out["status"], out["date"], out["complete"]), ("ok", PREV, False))
        self.assertEqual((out["count"], out["total"]), (13, 24))                 # 6488 也是最近還有成交的：算進分母
        _insert([r for c in codes[10:] for r in _bars(c, [(100.0, 101.0, 99.0, 100.0, 10000)])])
        self.assertEqual(len(fv.refresh_changed()), 10)
        out = lamp4.payload()
        self.assertEqual((out["count"], out["total"], out["complete"]), (23, 24, True))

    def test_long_gone_stocks_do_not_count_against_completeness(self):
        _insert(_bars("9101", _flat(110), end="2026-10-01"))                     # 兩個多月前就沒成交（下市、長期停牌）：book 裡本來就沒有
        _insert([r for c in ("9102", "9103", "9104", "9105", "9106", "9107") for r in _bars(c, _flat())])
        fv.rebuild("test")
        out = lamp4.payload()
        self.assertEqual((out["count"], out["total"], out["complete"]), (9, 10, True))   # 10 檔裡到 9 檔（6488 當天沒成交）：剛好九成＝到齊

    def test_small_fields(self):
        _insert(_bars("9201", _flat(19)) + _bars("9202", _flat(20)) + _bars("9203", _flat(1)))
        book = fv.rebuild("test")
        rows = self._rows(lamp4.payload())
        self.assertIsNone(rows["9201"]["v20"])                                   # 不滿 20 根：沒有 20 日均量
        self.assertEqual(rows["9202"]["v20"], 10000)
        self.assertEqual((rows["9203"]["chg"], rows["9203"]["n"], rows["9203"]["c5"]), (None, 0, [0, 0, 0, 0, 0]))   # 只有一根：沒有昨收
        self.assertIs(lamp4.payload()["final"], bool(book["final"]))
        self.assertIs(lamp4.payload(dict(book, final=True, builtAt="x"))["final"], True)
        self.assertIs(lamp4.payload(dict(book, final=False, builtAt="y"))["final"], False)

    def test_a_full_rebuild_with_the_same_key_is_recomputed(self):
        book = fv.rebuild("test")
        first = lamp4.payload()
        again = dict(book, builtAt=book["builtAt"] + "x", entries={k: v for k, v in book["entries"].items() if k != "2330"})
        out = lamp4.payload(again)                                               # key 一樣、builtAt 不一樣：重排
        self.assertIsNot(out, first)
        self.assertNotIn("2330", self._rows(out))

    def test_session_book_reports_the_previous_trading_day(self):
        from tests.test_flip_live import DAY
        _insert(_bars("2330", [(103.0, 110.0, 103.0, 109.0, 50000)], end=DAY))   # 今天的日K已經有了（盤中重開機）：book 只用到昨天
        fv.rebuild("test", before=DAY)
        out = lamp4.payload()
        self.assertEqual((out["date"], self._rows(out)["2330"]["close"]), (PREV, 103.0))

    def test_past_days_equal_the_list_of_a_book_that_really_ended_on_that_day(self):
        import random
        rnd = random.Random(7)
        def walk(n, vol=10000):
            p, out = 100.0, []
            for _ in range(n):
                p *= 1 + rnd.gauss(0.002, 0.03)
                out.append((p, round(p * 1.01, 2), round(p * 0.99, 2), round(p, 2), vol + rnd.randrange(5000)))
            return out
        for c in range(9501, 9541):
            _insert(_bars(str(c), walk(120)))
        _insert(_bars("9541", walk(20)) + _bars("9542", walk(2)) + _bars("9543", walk(1)))     # 剛上市的：均量、昨收不夠算
        fv.rebuild("test")
        now = lamp4.payload()
        days = lamp4._market_days(fv._book)
        self.assertEqual((len(days), days[0]), (3, PREV))
        got = [lamp4.payload(date=d) for d in days[1:]]
        self.assertIs(lamp4.payload(date=days[1]), got[0])                       # 同一份 book 只排一次
        self.assertIs(lamp4.payload(), now)                                      # 最新那份不受影響
        self.assertIs(lamp4.payload(date=PREV), now)
        seen, stairs = set(), set()
        for d, out in zip(days[1:], got):
            with get_connection() as connection:
                connection.execute("DELETE FROM bars_1d WHERE substr(bar_time, 1, 10) > ?", (d,))
            fv.rebuild("test")
            real = lamp4.payload()
            self.assertEqual((real["date"], out["date"], out["status"]), (d, d, "ok"))
            a, b = self._rows(out), self._rows(real)
            self.assertEqual(sorted(a), sorted(b))
            for code, r in b.items():
                self.assertEqual(a[code], r, (d, code))                          # 四組在哪一邊、當天量也要是那天的（四樓梯切前一天用）
                seen.add(r["n"])
                stairs.add(tuple(x > 0 for x in r["st"]))
            self.assertEqual((out["count"], out["fields"]), (real["count"], real["fields"]))
        self.assertTrue({4, -4} & seen and len(seen) >= 5, seen)
        self.assertTrue((True,) * 4 in stairs and len(stairs) >= 4, stairs)

    def test_other_days_are_not_answered_with_a_different_day(self):
        self.assertEqual(lamp4.payload(date="2026-12-10")["status"], "warming")
        fv.rebuild("test")
        out = lamp4.payload(date="2026-01-05")
        self.assertEqual((out["status"], out["date"], out["rows"]), ("none", "2026-01-05", []))

    def test_past_day_keeps_the_ex_dividend_reference_of_that_day(self):
        day = lamp4._market_days(fv.rebuild("test"))[1]
        _insert(_bars("9501", _flat(118) + [(95.0, 96.0, 94.5, 95.0, 30000), (97.0, 98.0, 96.0, 97.0, 30000)]))   # 前一天除息、收 95＝平盤
        _dividend("9501", day, 0.95)
        fv.rebuild("test")
        a = self._rows(lamp4.payload(date=day))["9501"]
        self.assertEqual((a["close"], a["chg"], a["n"]), (95.0, 0.0, 0))

    def test_a_broken_lamp_calculation_never_drops_the_flip_entry(self):
        with patch.object(lamp4, "summarize", side_effect=RuntimeError("boom")):
            book = fv.rebuild("test")
        self.assertEqual(set(book["entries"]), {"2330", "2317", "1101", "0050", "2881A", "6488"})
        self.assertIsNone(book["entries"]["2330"].lamp)
        self.assertEqual(lamp4.payload()["rows"], [])

    def test_engine_switched_off(self):
        with patch.object(fv, "enabled", return_value=False):
            self.assertEqual(lamp4.payload()["status"], "off")

    def test_endpoint(self):
        from fastapi.testclient import TestClient

        import persistent_app

        fv.rebuild("test")
        client = TestClient(persistent_app.app)
        def snapshot():
            with get_connection() as connection:
                tables = [r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
                return {t: connection.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}

        fv._schema()                                                             # 正式站翻轉直線一開機就建好這兩張表
        before = snapshot()
        out = client.get("/api/hub/lamp4").json()
        self.assertEqual((out["status"], out["count"]), ("ok", 3))
        self.assertEqual(snapshot(), before)                                     # 只讀：每張表的列數都沒變
        self.assertEqual(before["bars_1d"], 5 * 120 + 110)


if __name__ == "__main__":
    unittest.main()
