"""最小阻力線 5 分K 盤中即時偵測（mrl_intraday.py）。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import database
import mrl_intraday as mi
from database import initialize_database
from otc_index import TW_TZ
from stock_bars_5m_store import save_stock_bars_5m

BAR_MS = 300_000


def _day_starts(first: datetime, days: int, bars_per_day: int = 54) -> list[int]:
    """連續幾個交易日、每天 54 根 5 分K（09:00～13:25 起算）的 bar-start 毫秒。"""
    out, d = [], first
    while len(out) < days * bars_per_day:
        if d.weekday() < 5:
            start = d.replace(hour=9, minute=0, second=0, microsecond=0)
            out += [int((start + timedelta(minutes=5 * k)).timestamp() * 1000) for k in range(bars_per_day)]
        d += timedelta(days=1)
    return out


def _trend_closes(n: int) -> list[float]:
    """慢慢往上、整理一段、再突破（跟 test_min_resistance 同一種形狀，拉長到 5 分K 的量）。"""
    closes = [100 + i * 0.05 for i in range(n - 20)]
    top = closes[-1]
    closes += [top - x for x in (0.4, 0.7, 0.9, 0.7, 0.6, 0.85, 0.7, 0.65, 0.5, 0.6, 0.7, 0.6, 0.55, 0.5)]   # 回檔 ≥ 2 個 ATR（之字波段才會確認前面那個高點），而且離關鍵點至少 1 個 ATR
    closes += [top + 0.6, top + 0.9, top + 1.2, top + 1.4, top + 1.5, top + 1.6]
    return closes[:n] if len(closes) >= n else closes


class MrlIntradayTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()
        mi._table_ready = False

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _bars(self, code: str):
        closes = _trend_closes(300)
        starts = _day_starts(datetime(2026, 11, 2, tzinfo=TW_TZ), 6)[: len(closes)]
        return [{"ts": ts, "open": c, "high": c * 1.001, "low": c * 0.999, "close": c, "volume": 100} for ts, c in zip(starts, closes)]

    def test_names_come_from_stocks_table_for_codes_outside_groups(self):
        with database.get_connection() as c:
            c.execute("INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES ('1101', '台泥', 'TSE', 'x')")
        mi._name_cache = None
        with patch("intraday_kline_signals._group_and_name", return_value=("", "1101")):
            self.assertEqual(mi._group_and_name("1101"), ("", "台泥"))
        mi.save_signals([{"tradeDate": "2026-12-07", "code": "1101", "name": "1101", "groupName": "", "kind": "TB", "barTs": 1, "price": 24.45, "ema": 24.0, "key": None}])
        self.assertEqual(mi.load_signals("2026-12-07")[0]["name"], "台泥")   # 以前存成代號的，讀出來也補中文名

    def test_emits_entry_only_on_the_bar_that_breaks_out_and_saves_it(self):
        bars = self._bars("2330")
        mon = mi.MrlIntradayMonitor()
        emitted = []
        with patch.object(mi, "_group_and_name", return_value=("測試族群", "測試股")):
            for b in bars:
                emitted += mon.on_bar_completed("2330", b)
        kinds = [e["kind"] for e in emitted]
        self.assertIn("LE", kinds)
        first = next(e for e in emitted if e["kind"] == "LE")
        self.assertEqual(first["code"], "2330")
        self.assertEqual(first["barTs"] % BAR_MS, 0)
        self.assertLess(first["key"], first["price"])   # 收盤站上關鍵點
        saved = mi.load_signals(first["tradeDate"])
        self.assertTrue(any(s["kind"] == "LE" and s["code"] == "2330" and s["label"].startswith("多單進場") for s in saved))
        # 同一根重送不會多存
        before = len(mi.load_signals(first["tradeDate"]))
        with patch.object(mi, "_group_and_name", return_value=("", "x")):
            mon.on_bar_completed("2330", bars[-1])
        self.assertEqual(len(mi.load_signals(bars and first["tradeDate"])), before)

    def test_emits_trend_flip_once_when_the_state_turns_bull(self):
        """趨勢剛轉成多頭確認（2026-12-06 使用者：轉折要有警示）：只在狀態變成多頭的那一根提醒一次，在進場之前。"""
        bars = self._bars("2330")
        mon = mi.MrlIntradayMonitor()
        emitted = []
        with patch.object(mi, "_group_and_name", return_value=("", "測試股")):
            for b in bars:
                emitted += mon.on_bar_completed("2330", b, persist=False)
        kinds = [e["kind"] for e in emitted]
        self.assertEqual(kinds.count("TB"), 1, kinds)
        tb = next(e for e in emitted if e["kind"] == "TB")
        le = next(e for e in emitted if e["kind"] == "LE")
        self.assertLessEqual(tb["barTs"], le["barTs"])   # 轉多頭確認不會晚於進場（同一根也可以）
        self.assertEqual(tb["barTs"] % BAR_MS, 0)
        self.assertTrue(tb["key"] is None or tb["key"] > 0)
        self.assertIn("TB", mi.KIND_NAMES)

    def test_flat_break_of_a_key_level_alerts_even_without_a_trend(self):
        """空手時收盤突破上方關鍵點／跌破下方關鍵點，不管偏多、偏空、盤整都要提醒（2026-12-06 使用者）；剛好進場（LE）的那一根不重複。"""
        bars = self._bars("2330")
        mon = mi.MrlIntradayMonitor()
        emitted = []
        with patch.object(mi, "_group_and_name", return_value=("", "測試股")):
            for b in bars:
                emitted += mon.on_bar_completed("2330", b, persist=False)
        le_ts = {e["barTs"] for e in emitted if e["kind"] == "LE"}
        self.assertFalse(any(e["kind"] == "KU" and e["barTs"] in le_ts for e in emitted))   # 進場那根不再多跳一個 KU
        self.assertIn("KU", mi.KIND_NAMES)
        self.assertIn("KD", mi.KIND_NAMES)
        # 盤整（不是偏多）時收盤突破上方關鍵點：跳 KU
        flat = [100 + (0.6 if k % 2 else -0.6) for k in range(260)] + [100.2, 100.1, 99.9, 100.0, 104.0]
        starts = _day_starts(datetime(2026, 11, 2, tzinfo=TW_TZ), 6)[: len(flat)]
        fb = [{"ts": ts, "open": c, "high": c + 0.3, "low": c - 0.3, "close": c, "volume": 100} for ts, c in zip(starts, flat)]
        mon2 = mi.MrlIntradayMonitor()
        out = []
        with patch.object(mi, "_group_and_name", return_value=("", "x")):
            for b in fb:
                out += mon2.on_bar_completed("1101", b, persist=False)
        ku = [e for e in out if e["kind"] == "KU"]
        self.assertTrue(ku, [e["kind"] for e in out])
        last = ku[-1]
        self.assertEqual(last["barTs"], fb[-1]["ts"] + BAR_MS)
        self.assertGreater(last["price"], last["key"])

    def test_warm_start_uses_stored_bars_so_no_100_bar_wait(self):
        bars = self._bars("2454")
        cut = len(bars) - 25                      # 前面都已經存在資料庫，監控是「重開機」後才開始收新的
        save_stock_bars_5m("2454", [{"ts": b["ts"], "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "volume": b["volume"]} for b in bars[:cut]])
        mon = mi.MrlIntradayMonitor()
        emitted = []
        with patch.object(mi, "_group_and_name", return_value=("", "x")):
            for b in bars[cut:]:
                emitted += mon.on_bar_completed("2454", b)
        self.assertIn("LE", [e["kind"] for e in emitted])

    def test_flat_market_emits_nothing(self):
        mon = mi.MrlIntradayMonitor()
        starts = _day_starts(datetime(2026, 11, 2, tzinfo=TW_TZ), 6)[:300]
        out = []
        with patch.object(mi, "_group_and_name", return_value=("", "x")):
            for k, ts in enumerate(starts):
                c = 100 + (0.2 if k % 2 else -0.2)
                out += mon.on_bar_completed("1101", {"ts": ts, "open": c, "high": c + 0.1, "low": c - 0.1, "close": c, "volume": 1})
        # 盤整：沒有任何進出場、突破／跌破、翻轉；影線碰到前高（提醒線）可以提醒，但同一個價位一天只記一次（2026-12-07）
        self.assertEqual([e for e in out if e["kind"] not in ("HU", "HD")], [])
        per_day: dict[tuple[str, str, float], int] = {}
        for e in out:
            k = (e["tradeDate"], e["kind"], e["key"])
            per_day[k] = per_day.get(k, 0) + 1
        self.assertTrue(all(v == 1 for v in per_day.values()), per_day)
        self.assertIn("HU", mi.KIND_NAMES)
        self.assertIn("FU", mi.KIND_NAMES)


if __name__ == "__main__":
    unittest.main()
