"""翻轉直線・自選股盤中提醒（flip_live.py）：收盤後建狀態、盤中用最小阻力線那份報價（不多問永豐）、除權息日防呆、收盤確認、API。"""
from __future__ import annotations

import re
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import database
import dividend_adjust
import flip_live as fv
import mrl_daily_live as md
from database import get_connection, initialize_database
from otc_index import TW_TZ

DAY = "2026-12-14"                       # 星期一
PREV = "2026-12-11"
NAMES = {"2330": "台積電", "2317": "鴻海", "1101": "台泥", "6488": "環球晶", "2603": "長榮"}


def _weekdays(end: str, n: int) -> list[str]:
    out, d = [], date.fromisoformat(end)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return list(reversed(out))


def _bars(code: str, series: list[tuple[float, float, float, float, int]], end: str = PREV) -> list[tuple]:
    days = _weekdays(end, len(series))
    return [(code, d + "T00:00:00+00:00", o, h, lo, c, v) for d, (o, h, lo, c, v) in zip(days, series)]


def _flat(n=120, v=10000):
    return [(100.0, 101.0, 99.0, 100.0, v)] * n


def _bearish(v=10000):
    """60 根平盤、第 60 根跌破翻空（線 101）、再 59 根在 95 附近：明天收盤要站上 102.01 才翻多。"""
    return [(100.0, 101.0, 99.0, 100.0, v)] * 60 + [(99.0, 99.0, 94.0, 95.0, v)] + [(95.0, 96.0, 94.0, 95.0, v)] * 59


def _insert(rows):
    with get_connection() as connection:
        connection.executemany("INSERT OR REPLACE INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)


def _q(price, high=None, low=None, open_=None, volume=12000, ref=100.0):
    return {"price": price, "high": high if high is not None else price, "low": low if low is not None else price,
            "open": open_ if open_ is not None else ref, "volume": volume, "ref": ref}


def _dividend(code, day, factor):
    dividend_adjust.save_events([{"code": code, "date": day, "prevClose": 100.0, "refPrice": round(100.0 * factor, 4), "source": "twse", "note": "息"}])


def _rights(code, day, prev, ref, base, note="權"):
    """除權：base＝交易所那天的開盤基準價（現金增資的部分不扣，會跟除權參考價 ref 不一樣）。"""
    return dividend_adjust.save_events([{"code": code, "date": day, "prevClose": prev, "refPrice": ref, "basePrice": base, "source": "tpex", "note": note}])


def _at(hh, mm):
    return datetime(2026, 12, 14, hh, mm, tzinfo=TW_TZ)


class FlipLiveTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        fv._table_ready = False
        fv._book = None
        fv._day.update({"date": None, "rows": {}, "payload": {}})
        fv._expected.update({"day": None, "at": 0.0, "asOf": None})
        fv._api_cache.clear()
        fv._loop_state.update({"checkedAt": -1e9, "pruned": "", "preOpen": "", "evCheckedAt": -1e9})
        fv._pending["item"] = None
        fv._wake.clear()
        self.names = patch.object(fv, "_names", lambda: (lambda code: NAMES.get(code, "")))
        self.names.start()
        # 永豐、證交所：這裡完全不該被叫到
        self.no_sinopac = [patch.object(md, "_snapshot_quotes", side_effect=AssertionError("不該問永豐 Snapshot")),
                           patch("pick_list_preview.live_quotes", side_effect=AssertionError("不該問永豐／證交所")),
                           patch("snapshot_live_bars.fetch", side_effect=AssertionError("不該問永豐 Snapshot"))]
        for p in self.no_sinopac:
            p.start()
        _insert(_bars("2330", _bearish()) + _bars("2317", _flat()) + _bars("1101", _flat()) + _bars("6488", _flat(v=1)) + _bars("2603", _flat()))

    def tearDown(self):
        for p in self.no_sinopac:
            p.stop()
        self.names.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()
        fv._book = None

    def _build(self):
        book = fv.rebuild("test")
        self.assertIsNotNone(book)
        return book

    def _poll(self, when, quotes, ticks=None):
        return fv.on_quotes(DAY, when, quotes, extra=lambda codes, day: {c: q for c, q in (ticks or {}).items() if c in codes})

    def _rows(self, day=DAY):
        with get_connection() as connection:
            return {(r["code"], r["kind"]): dict(r) for r in connection.execute("SELECT * FROM flip_line_signals WHERE trade_date = ?", (day,))}

    def test_book_matches_a_full_pass_and_knows_liquidity(self):
        book = self._build()
        self.assertEqual(book["asOf"], PREV)
        self.assertEqual(set(book["entries"]), set(NAMES))
        e = book["entries"]["2330"]
        self.assertEqual((e.last_date, e.raw_last, e.state.sub.dir, e.state.sub.stop), (PREV, 95.0, -1, 101.0))
        self.assertTrue(e.liquid)
        self.assertFalse(book["entries"]["6488"].liquid)                      # 20 日均成交值太小
        self.assertEqual(book["liquid"], 4)
        self.assertEqual(book["entries"]["2317"].name, "鴻海")

    def test_events_loaded_once_adjust_exactly_like_the_chart_endpoint(self):
        """book 一次讀全部事件；跟 /api/hub/bars1d?adjusted=1 每檔自己讀事件（adjust_daily_bar_dicts 不給 events）結果一模一樣。"""
        import price_adjust
        from daily_bars_store import adjust_daily_bar_dicts, load_daily_bars

        _dividend("2330", "2026-10-01", 0.98)
        _dividend("2330", "2026-11-02", 0.9)
        dividend_adjust.save_events([{"code": "2330", "date": "2026-09-01", "prevClose": 100.0, "refPrice": 95.0, "source": "twse", "note": "權息"}])
        price_adjust.save_events([{"code": "2330", "date": "2026-08-03", "prevClose": 100.0, "refPrice": 25.0, "source": "twse", "kind": "split"}])
        bars = load_daily_bars("2330", 365)
        events = fv._load_events(["2330"])["2330"]
        self.assertEqual(len(events), 4)
        self.assertEqual(adjust_daily_bar_dicts("2330", bars, events=events), adjust_daily_bar_dicts("2330", bars))

    def test_one_row_per_stock_kind_and_day_with_live_gone_switching_and_market_counts(self):
        self._build()
        quotes = {"2330": _q(103.0, high=103.5, low=95.0, ref=95.0), "2317": _q(94.0, high=100.0, low=93.5), "1101": _q(100.5, high=101.0, low=99.5)}
        ticks = {"6488": _q(94.0, high=100.0, low=93.5)}
        s1 = self._poll(_at(9, 30), quotes, ticks)
        self.assertEqual((s1["greenNow"], s1["redNow"], s1["liquidQuoted"]), (1, 1, 3))   # 6488 不是流動股：有記、不算檔數
        rows = self._rows()
        self.assertEqual(set(rows), {("2330", "flipUp"), ("2317", "flipDn"), ("6488", "flipDn")})
        up = rows[("2330", "flipUp")]
        self.assertEqual((up["status"], up["live"], up["price"], up["prev_line"], up["market_green"], up["market_red"]), ("live", 1, 103.0, 101.0, 1, 1))
        self.assertAlmostEqual(up["level"], 96 * 1.005)
        first_ts = up["first_ts"]

        # 收盤價掉回 101.5：沒站上線 1%，直線不見了 → gone；6488 這輪沒報價：不動
        quotes2 = dict(quotes, **{"2330": _q(101.5, high=103.5, low=95.0, ref=95.0)})
        s2 = self._poll(_at(10, 0), quotes2)
        rows = self._rows()
        self.assertEqual((rows[("2330", "flipUp")]["status"], rows[("2330", "flipUp")]["live"]), ("gone", 0))
        self.assertEqual(rows[("6488", "flipDn")]["status"], "live")
        self.assertEqual((s2["greenNow"], s2["redNow"]), (1, 0))

        # 又站回去：同一筆回到 live（不會多記一筆），第一次看到的時間不變
        self._poll(_at(10, 30), quotes)
        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual((rows[("2330", "flipUp")]["status"], rows[("2330", "flipUp")]["first_ts"]), ("live", first_ts))
        self.assertGreater(rows[("2330", "flipUp")]["last_ts"], first_ts)
        payload = fv._load_payload(DAY)
        self.assertEqual((payload["greenPeak"], payload["redPeak"], payload["liquid"], payload["bookAsOf"]), (1, 1, 4, PREV))

        # 重開機：今天的列跟數字從資料庫讀回來，峰值不會歸零、不會重記
        fv._day.update({"date": None, "rows": {}, "payload": {}})
        self._poll(_at(10, 31), quotes2)
        self.assertEqual(len(self._rows()), 3)
        self.assertEqual(fv._load_payload(DAY)["redPeak"], 1)

    def test_ex_dividend_day_without_the_event_is_skipped_instead_of_a_fake_green_line(self):
        self._build()
        quote = {"1101": _q(97.5, high=98.0, low=96.5, ref=97.0)}             # 今天除息 3 元：參考價 97，事件表還沒有
        s = self._poll(_at(9, 30), quote)
        self.assertEqual(self._rows(), {})                                    # 沒還原的話最低 96.5 < 99 × 0.995 會變一根假的翻空直線
        self.assertEqual(s["refMismatch"], 1)
        self.assertEqual(fv._load_payload(DAY)["refMismatch"], {"1101": {"ref": 97.0, "base": 100.0, "baseDate": PREV}})
        self.assertEqual(s["liquidQuoted"], 0)                                # 也不算進全市場檔數

        _dividend("1101", DAY, 0.97)                                          # 盤中事件補進來 → 只重建這一檔
        self.assertEqual(fv.refresh_changed_events(), ["1101"])
        s = self._poll(_at(9, 40), quote)
        self.assertEqual((s["refMismatch"], s["liquidQuoted"]), (0, 1))
        self.assertEqual(self._rows(), {})                                    # 還原後 97 上下：沒有直線
        self.assertEqual(fv._load_payload(DAY)["refMismatch"], {})

    def test_ex_dividend_event_already_loaded_is_accepted(self):
        _dividend("1101", DAY, 0.97)
        self._build()
        e = fv._book["entries"]["1101"]
        self.assertAlmostEqual(e.state.last_close, 97.0)                      # 歷史已經乘上今天的因子
        s = self._poll(_at(9, 30), {"1101": _q(96.0, high=97.5, low=96.0, ref=97.0)})
        self.assertEqual((s["refMismatch"], s["liquidQuoted"]), (0, 1))
        self.assertEqual(self._rows(), {})

    def test_future_ex_date_scales_today_like_the_adjusted_history(self):
        _dividend("2317", "2026-12-21", 0.95)                                # 下星期除息：歷史整段乘 0.95，今天也要乘
        self._build()
        e = fv._book["entries"]["2317"]
        self.assertAlmostEqual(e.factor_after(DAY), 0.95)
        self._poll(_at(9, 30), {"2317": _q(94.0, high=100.0, low=93.5)})
        r = self._rows()[("2317", "flipDn")]
        self.assertEqual((r["line"], r["prev_line"]), (101.0, None))          # 線換回今天的價位（還原價 95.95 ÷ 0.95）

    def test_no_shared_quotes_falls_back_to_ticks_only(self):
        self._build()

        class FakeService:
            def get_stock_quotes(self, codes):
                return {c: ({"close": 94.0, "open": 100.0, "high": 100.0, "low": 93.5, "price_chg": -6.0, "total_volume": 12000,
                             "quote_age_seconds": 3, "tick_time": DAY + "T09:31:00"} if c == "2317" else None) for c in codes}

        fv._status["lastSharedAt"] = time.monotonic() - 1e6   # 很久沒收到共享報價（不能寫 0：CI 機器剛開機時 monotonic 可能還不到 90 秒）
        fv._loop_state["evCheckedAt"] = 1e18
        with patch("quote_service.get_quote_service", lambda: FakeService()):
            did = fv.tick(_at(9, 31))
        self.assertIn("ticks", did)
        self.assertEqual(set(self._rows()), {("2317", "flipDn")})
        self.assertEqual(fv._load_payload(DAY)["source"], "ticks")

    def test_no_book_yet_skips_the_poll_without_building_in_the_quote_thread(self):
        with patch.object(fv, "build", side_effect=AssertionError("報價執行緒不該建 book")):
            self.assertIsNone(fv.on_quotes(DAY, _at(9, 30), {"2317": _q(94.0)}))
        self.assertTrue(fv._wake.is_set())
        fv._wake.clear()

    def test_stale_book_is_not_used(self):
        self._build()
        _insert(_bars("2330", [(95.0, 96.0, 94.0, 95.0, 10000)], end=DAY))  # 日K表已經有今天（book 還是昨天的）
        self.assertIsNone(fv.on_quotes("2026-12-15", datetime(2026, 12, 15, 9, 30, tzinfo=TW_TZ), {"2317": _q(94.0)}))
        self.assertEqual(fv.status()["lastPoll"]["skipped"], "staleBook")

    def test_restart_during_the_session_builds_from_bars_before_today(self):
        _insert(_bars("2317", [(100.0, 100.0, 93.5, 94.0, 15000)], end=DAY))  # 不管什麼原因日K表已經有今天的K棒
        fv._status["lastSharedAt"] = 1e18
        self.assertEqual(fv.tick(_at(10, 5)), "build")
        self.assertEqual((fv._book["asOf"], fv._book["entries"]["2317"].last_date), (PREV, PREV))
        self.assertIsNotNone(self._poll(_at(10, 6), {"2317": _q(94.0, high=100.0, low=93.5)}))
        self.assertEqual(set(self._rows()), {("2317", "flipDn")})

    def test_close_confirms_vanishes_and_adds_close_only_lines(self):
        _dividend("1101", DAY, 0.97)
        self._build()
        self._poll(_at(9, 30), {"2330": _q(103.0, high=103.5, low=95.0, ref=95.0), "2317": _q(94.0, high=100.0, low=93.5),
                                "1101": _q(97.5, high=98.0, low=96.5, ref=97.0)}, {"6488": _q(94.0, high=100.0, low=93.5)})
        # 官方日K：2330 收 101.5（直線沒了）、2317 收 94（還在）、6488 收 99（沒了）、2603 盤中沒報價但收盤跌破（收盤才出現）
        _insert([("2330", DAY + "T00:00:00+00:00", 95.0, 103.5, 95.0, 101.5, 13000), ("2317", DAY + "T00:00:00+00:00", 100.0, 100.0, 93.5, 94.0, 15000),
                 ("6488", DAY + "T00:00:00+00:00", 100.0, 100.0, 98.6, 99.0, 1), ("2603", DAY + "T00:00:00+00:00", 100.0, 100.0, 93.0, 93.5, 15000),
                 ("1101", DAY + "T00:00:00+00:00", 97.0, 98.0, 96.5, 97.5, 9000)])
        fv._loop_state["checkedAt"] = -1e9
        did = fv.tick(_at(14, 10))
        self.assertEqual(did, "build,confirm")
        rows = self._rows()
        self.assertEqual({k: r["status"] for k, r in rows.items()},
                         {("2330", "flipUp"): "vanished", ("2317", "flipDn"): "confirmed", ("6488", "flipDn"): "vanished", ("2603", "flipDn"): "close"})
        self.assertEqual((rows[("2317", "flipDn")]["close_price"], rows[("2317", "flipDn")]["close_line"]), (94.0, 101.0))
        close_only = rows[("2603", "flipDn")]
        self.assertIsNone(close_only["first_ts"])
        self.assertEqual((close_only["price"], close_only["market_green"], close_only["market_red"]), (93.5, 2, 0))
        payload = fv._load_payload(DAY)
        self.assertEqual((payload["closeGreen"], payload["closeRed"], payload["closeComplete"]), (2, 0, True))
        again = fv.confirm(DAY, fv._book, _at(16, 40))                        # 再跑一次一樣（量補正後會重跑）
        self.assertEqual((again["changed"], again["added"]), (0, 0))
        api = fv.api_payload(DAY, codes=["2330", "2603"], now=_at(16, 41))
        self.assertEqual(api["phase"], "confirmed")
        self.assertEqual([(s["code"], s["status"]) for s in api["events"]], [("2603", "close"), ("2330", "vanished")])
        self.assertEqual((api["market"]["greenClose"], api["counts"]["greenFinal"], api["market"]["greenPeak"]), (2, 2, 1))

    def test_stock_skipped_for_a_missing_ex_dividend_event_is_unchecked_at_the_close(self):
        self._build()
        self._poll(_at(9, 30), {"1101": _q(97.5, high=98.0, low=96.5, ref=97.0)})
        _insert([(c, DAY + "T00:00:00+00:00", 100.0, 100.5, 99.5, 100.0, 10000) for c in ("2330", "2317", "6488", "2603")]
                + [("1101", DAY + "T00:00:00+00:00", 97.0, 98.0, 96.5, 97.5, 9000)])
        fv.rebuild("test")
        fv.confirm(DAY, fv._book, _at(14, 10))
        rows = self._rows()
        self.assertEqual({k: r["status"] for k, r in rows.items()}, {("1101", "flipDn"): "unchecked"})   # 事件還沒到：那根綠線是假的
        payload = fv._load_payload(DAY)
        self.assertEqual((payload["closeGreen"], payload["closeUnchecked"]), (0, 1))

    def test_ref_check_allows_less_than_one_tick_but_catches_a_missing_event(self):
        """事件表的除權息參考價沒照升降單位進位（例如 100.37），報價的參考價有（100 或 100.5）：差不到一個升降單位就算對；
        事件沒載入（因子 1）時參考價跟昨收都在升降單位上，只要不一樣就至少差一格 → 對不上。"""
        self.assertTrue(fv.ref_ok(100.0, 104.0, 100.37 / 104.0))              # 捨去：差 0.37%（舊的 0.2% 會擋掉）
        self.assertTrue(fv.ref_ok(100.5, 104.0, 100.37 / 104.0))              # 進位
        self.assertFalse(fv.ref_ok(100.0, 104.0, 1.0))                        # 事件沒載入
        self.assertFalse(fv.ref_ok(103.5, 104.0, 1.0))                        # 只差一個升降單位也算對不上
        self.assertTrue(fv.ref_ok(104.0, 104.0, 1.0))                         # 平常日子：參考價＝昨收
        self.assertFalse(fv.ref_ok(33.6 - (-0.05), 33.7, 1.0))                # 現價−漲跌的浮點雜訊不會剛好擠進一格以內
        self.assertTrue(fv.ref_ok(33.65, 33.7, 33.69 / 33.7))
        self.assertFalse(fv.ref_ok(30.04, 30.0, 1.0, etf=True))               # ETF 的升降單位比較細
        self.assertTrue(fv.ref_ok(30.04, 30.0, 1.0, etf=False))
        _dividend("1101", DAY, 0.9687)                                        # 事件表參考價 96.87，盤中參考價 96.8（照升降單位）
        self._build()
        s = self._poll(_at(9, 30), {"1101": _q(96.9, high=97.0, low=96.5, ref=96.8)})
        self.assertEqual((s["refMismatch"], s["liquidQuoted"]), (0, 1))

    def test_previous_day_bar_arriving_late_is_picked_up_during_the_session(self):
        """開盤前重建時 1101 昨天的日K還沒進來（上櫃晚到）：盤中 10 分鐘內補上，只重建那一檔；暫停交易（那天本來就沒K棒）的不動。"""
        with get_connection() as connection:
            connection.execute("DELETE FROM bars_1d WHERE stock_code = '1101' AND bar_time >= ?", (PREV,))
            connection.execute("DELETE FROM bars_1d WHERE stock_code = '6488' AND bar_time >= ?", (PREV,))   # 6488 暫停交易
        self.assertEqual(fv.tick(_at(8, 31)), "build,confirm")
        book = fv._book
        self.assertEqual((book["asOf"], book["entries"]["1101"].last_date, book["entries"]["6488"].last_date), (PREV, "2026-12-10", "2026-12-10"))
        _insert([("1101", PREV + "T00:00:00+00:00", 100.0, 101.0, 99.0, 100.0, 10000)])
        fv._status["lastSharedAt"] = time.monotonic() + 1e9
        fv._loop_state["evCheckedAt"] = -1e9
        self.assertEqual(fv.tick(_at(10, 30)), "refresh")
        new = fv._book
        self.assertEqual((new["entries"]["1101"].last_date, new["entries"]["6488"].last_date), (PREV, "2026-12-10"))
        self.assertIs(new["entries"]["2330"], book["entries"]["2330"])        # 其他的沒重建
        self.assertIs(new["entries"]["6488"], book["entries"]["6488"])
        self.assertEqual(new["key"], fv.book_key(PREV))
        fv._loop_state["evCheckedAt"] = -1e9
        self.assertEqual(fv.tick(_at(10, 41)), "")                            # 沒再變：不重建

    def test_start_in_the_pre_open_window_does_not_build_twice(self):
        self.assertEqual(fv.tick(_at(8, 40)), "build,confirm")
        fv._loop_state["checkedAt"] = -1e9
        self.assertEqual(fv.tick(_at(8, 45)), "")                             # key 沒變、開盤前那份已經建好了

    def test_after_close_only_changed_stocks_are_rebuilt_and_final_volume_is_flagged(self):
        self._build()
        day = DAY + "T00:00:00+00:00"
        _insert([("2330", day, 95.0, 96.0, 94.0, 95.0, 10000), ("2317", day, 100.0, 100.0, 93.5, 94.0, 15000), ("2603", day, 100.0, 100.5, 99.5, 100.0, 10000)])
        self.assertEqual(fv.tick(_at(14, 10)), "build,confirm")              # 上市先進來（新的一天：整個重建）
        payload = fv._load_payload(DAY)
        self.assertEqual((payload["closeComplete"], payload["closeFinal"], payload["closeGreen"]), (False, False, 1))
        before = fv._book
        _insert([("1101", day, 100.0, 100.5, 99.5, 100.0, 10000), ("6488", day, 100.0, 100.0, 93.5, 94.0, 1)])   # 上櫃晚到
        fv._loop_state["checkedAt"] = -1e9
        self.assertEqual(fv.tick(_at(14, 30)), "refresh,confirm")
        after = fv._book
        self.assertEqual({c for c in after["entries"] if after["entries"][c] is not before["entries"][c]}, {"1101", "6488"})
        payload = fv._load_payload(DAY)
        self.assertEqual((payload["closeComplete"], payload["closeFinal"]), (True, False))
        self.assertEqual(set(self._rows()), {("2317", "flipDn"), ("6488", "flipDn")})
        with get_connection() as connection:                                  # 量換大（盤後定價）只有 2317
            connection.execute("UPDATE bars_1d SET volume = 16000 WHERE stock_code = '2317' AND bar_time = ?", (day,))
        fv._loop_state["checkedAt"] = -1e9
        self.assertEqual(fv.tick(_at(15, 0)), "refresh,confirm")
        self.assertEqual({c for c in fv._book["entries"] if fv._book["entries"][c] is not after["entries"][c]}, {"2317"})
        fv._loop_state["checkedAt"] = -1e9
        self.assertEqual(fv.tick(_at(15, 10)), "")                            # 沒變：不重建、不確認
        with get_connection() as connection:                                  # 收集器 16:30 後重抓完最終量（量沒變也算）
            connection.execute("CREATE TABLE IF NOT EXISTS official_daily_bars_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute("INSERT INTO official_daily_bars_meta (key, value) VALUES (?, '{}')", (f"final_refresh:{DAY}:evening",))
        fv._loop_state["checkedAt"] = -1e9
        self.assertEqual(fv.tick(_at(16, 35)), "refresh,confirm")
        api = fv.api_payload(DAY, now=_at(16, 36))
        self.assertEqual((api["phase"], api["market"]["closeComplete"], api["market"]["closeFinal"]), ("confirmed", True, True))

    def test_partial_quote_coverage_holds_the_last_full_count_then_flags_partial(self):
        self._build()
        full = {"2330": _q(95.0, high=95.5, low=94.5, ref=95.0), "2317": _q(94.0, high=100.0, low=93.5), "1101": _q(100.0), "2603": _q(100.0)}
        s = self._poll(_at(9, 30), full)
        self.assertEqual((s["greenNow"], s["liquidQuoted"], s["partial"]), (1, 4, False))
        only = {"2317": _q(94.0, high=100.0, low=93.5)}                       # 這一輪 Snapshot 失敗：只剩一檔有報價
        s = self._poll(_at(9, 31), only)
        self.assertTrue(s["partial"])
        m = fv.api_payload(DAY, now=_at(9, 31))["market"]
        self.assertEqual((m["greenNow"], m["liquidQuoted"], m["partial"], m["source"]), (1, 4, False, "shared"))   # 3 分鐘內：沿用齊的那次
        s = self._poll(_at(9, 35), only)
        m = fv.api_payload(DAY, now=_at(9, 35))["market"]
        self.assertEqual((m["greenNow"], m["liquidQuoted"], m["liquid"], m["partial"]), (1, 1, 4, True))   # 太久沒齊：照這一輪寫、標 partial
        self._poll(_at(9, 36), full)
        self.assertFalse(fv.api_payload(DAY, now=_at(9, 36))["market"]["partial"])

    def test_shared_quotes_are_handed_to_the_flip_thread_not_computed_in_the_mrl_thread(self):
        self._build()
        with patch.object(fv, "on_quotes", side_effect=AssertionError("不該在最小阻力線的執行緒裡算")):
            fv._on_shared_quotes(DAY, _at(9, 30), {"2317": _q(94.0, high=100.0, low=93.5)})
        self.assertTrue(fv._wake.is_set())
        fv._schema()
        self.assertEqual(self._rows(), {})
        fv._status["lastSharedAt"] = time.monotonic() + 1e9
        fv._loop_state["evCheckedAt"] = 1e18
        with patch.object(fv, "_tick_quotes", lambda codes, day: {}):
            self.assertEqual(fv.tick(_at(9, 30)), "shared")
        self.assertEqual(set(self._rows()), {("2317", "flipDn")})
        self.assertEqual(fv._load_payload(DAY)["source"], "shared")
        self.assertIsNone(fv.drain_shared())                                  # 只算一次

    def test_user_facing_notes_have_no_english_status_codes(self):
        for phase, note in fv.PHASE_NOTES.items():
            self.assertIsNone(re.search(r"[A-Za-z]{2,}", note + fv.NOTE_TAIL), phase)   # 「日K」的 K 可以；live、gone…這些不行

    def test_api_shape(self):
        self._build()
        self._poll(_at(9, 30), {"2330": _q(103.0, high=103.5, low=95.0, ref=95.0), "2317": _q(94.0, high=100.0, low=93.5)})
        api = fv.api_payload(DAY, codes=["2317"], now=_at(9, 31))
        self.assertEqual(set(api), {"status", "tradeDate", "generatedAt", "phase", "latestDate", "counts", "market", "count", "events", "signals",
                                    "skipped", "note", "engine"})
        self.assertEqual((api["phase"], api["count"], api["latestDate"]), ("intraday", 1, DAY))
        ev = api["events"][0]
        self.assertEqual({k: ev[k] for k in ("code", "name", "kind", "color", "label", "price", "time", "status")},
                         {"code": "2317", "name": "鴻海", "kind": "flipDn", "color": "green", "label": "長線翻轉燈翻空", "price": 94.0, "time": "09:30",
                          "status": "live"})
        self.assertEqual(set(ev), {"code", "name", "kind", "color", "label", "price", "time", "status", "live", "firstTs", "lastTs", "line", "prevLine",
                                   "level", "marketGreen", "marketRed", "closePrice", "closeLine", "liquid", "uptrend", "updatedAt"})
        self.assertEqual(api["counts"], {"greenNow": 1, "redNow": 1, "greenFinal": None, "redFinal": None, "liquidTotal": 4, "liquidQuoted": 2})
        self.assertEqual((api["market"]["quietMax"], api["market"]["stale"]), (10, False))
        self.assertEqual(fv.api_payload(DAY, now=_at(13, 0))["market"]["stale"], True)   # 3 分鐘以上沒更新
        self.assertEqual(fv.api_payload("2026-12-13", now=_at(9, 31))["phase"], "idle")
        self.assertEqual(fv.api_payload(DAY, now=_at(8, 50))["phase"], "pre")


def _mrl_row():
    """選股模型 mrl.live 一列：空手、昨收 99、上方提醒線 100（跟 test_mrl_daily_live 的 _row 一樣）。"""
    base = {"pos": 0, "state": "x", "prevClose": 99.0, "keyUp": 110.0, "keyDn": 90.0, "ema": None, "atr": None, "slope": 0.0, "stop": None,
            "emaBack": None, "above": None, "below": None, "watchUp": 100.0, "watchDn": 95.0, "volAvg20": 1000.0}
    return [base[c] for c in md.COLS]


class SharedQuoteTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        md._table_ready = False

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_the_mrl_poll_shares_its_one_quote_fetch(self):
        got, calls = [], []

        def fake(codes, day):
            calls.append(list(codes))
            return {"2330": {"price": 99.5, "high": 100.3, "low": 98, "volume": 10, "open": 99.0, "ref": 99.0}}

        listener = lambda day, now, quotes: got.append((day, quotes))
        md.add_quote_listener(listener)
        md.add_quote_listener(listener)                                      # 掛兩次也只算一個
        try:
            mrl = {"asOf": "2026-12-07", "params": {}, "live": {"2330": _mrl_row()}}
            with patch("mrl_intraday._db_name", lambda code: ""):
                md.run_once(datetime(2026, 12, 8, 10, 0, tzinfo=TW_TZ), quotes=fake, mrl=mrl)
        finally:
            md.remove_quote_listener(listener)
        self.assertEqual(len(calls), 1)                                       # 報價只問一次
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][0], "2026-12-08")
        self.assertEqual(got[0][1]["2330"]["ref"], 99.0)

    def test_a_failing_listener_does_not_break_the_mrl_poll(self):
        def boom(day, now, quotes):
            raise RuntimeError("x")

        md.add_quote_listener(boom)
        try:
            mrl = {"asOf": "2026-12-07", "params": {}, "live": {"2330": _mrl_row()}}
            with patch("mrl_intraday._db_name", lambda code: ""):
                rows = md.run_once(datetime(2026, 12, 8, 10, 0, tzinfo=TW_TZ), quotes=lambda c, d: {"2330": {"price": 99.5, "high": 100.3, "low": 98, "volume": 10}}, mrl=mrl)
        finally:
            md.remove_quote_listener(boom)
        self.assertEqual([r["kind"] for r in rows], ["HU"])


if __name__ == "__main__":
    unittest.main()
