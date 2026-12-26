"""期貨 1 分K（期交所 MIS）自己存＋永豐期貨總開關（2026-12-11 使用者：期貨全部不走永豐）。"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import database
import futures_bar_bootstrap
import futures_mis_history as module
from otc_index import TW_TZ

CONTRACTS = {
    "CDF": {"code": "2330", "name": "台積電", "shares": 2000}, "QFF": {"code": "2330", "name": "台積電", "shares": 100},
    "NYF": {"code": "0050", "name": "元大台灣50", "shares": 10000}, "SRF": {"code": "0050", "name": "元大台灣50", "shares": 1000},
    "PJF": {"code": "2383", "name": "台光電", "shares": 2000},
}


def tw(month: int, day: int, h: int, m: int, s: int = 0) -> datetime:
    return datetime(2026, month, day, h, m, s, tzinfo=TW_TZ)


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def chart(ticks, cdate=None):
    quote = {"CDate": cdate} if cdate else {}
    return {"RtCode": "0", "RtData": {"Quote": quote, "Field": ["T", "O", "H", "L", "C", "V"], "Ticks": ticks}}


def tick(label, o, h=None, l=None, c=None, v=1):
    return [label, str(o), str(h if h is not None else o), str(l if l is not None else o), str(c if c is not None else o), str(v)]


def minutes(start_h, start_m, count, base=100.0):
    """end-time 標籤的 Ticks：從 start 那一分鐘開始 count 根（第一根標籤＝start＋1 分）。"""
    out = []
    for i in range(count):
        total = start_h * 60 + start_m + i + 1
        hh, mm = (total // 60) % 24, total % 60
        out.append(tick(f"{hh:02d}{mm:02d}00", base + i, base + i + 2, base + i - 1, base + i + 1, 10 + i))
    return out


class FakeMis:
    """假的期交所 MIS：quote_list(market, cid, kind)、chart_1m(symbol)。"""

    def __init__(self, rows=None, charts=None):
        self.rows = rows or {}
        self.charts = charts or {}
        self.calls: list[tuple] = []

    def quote_list(self, market, cid="TXF", kind=None):
        self.calls.append(("list", market, cid, kind))
        return {"RtData": {"QuoteList": self.rows.get((market, cid, kind), [])}}

    def chart_1m(self, symbol):
        self.calls.append(("chart", symbol))
        if isinstance(self.charts.get(symbol), Exception):
            raise self.charts[symbol]
        return self.charts.get(symbol, chart([]))


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        module._written.clear()
        module._session_cache.clear()
        module._mis_state["failedAt"] = float("-inf")
        module._contracts_state["failedAt"] = float("-inf")
        module._collector.update({"done": set(), "retry": {}})
        futures_bar_bootstrap.clear_futures_bar_bootstrap_cache()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()


class ParseChartTests(StoreTestCase):
    def test_day_ticks_are_end_times_and_use_cdate(self) -> None:
        bars = module.parse_chart("TXFL6-F", chart([tick("084600", 37500, 37540, 37321, 37386, 1352), tick("134500", 36526, 36558, 36501, 36554, 4509)],
                                                   "20261211"), now=tw(12, 11, 20, 0))
        self.assertEqual([b["ts"] for b in bars], [ms(tw(12, 11, 8, 45)), ms(tw(12, 11, 13, 44))])   # 084600＝08:45～08:46
        self.assertEqual((bars[0]["open"], bars[0]["high"], bars[0]["low"], bars[0]["close"], bars[0]["volume"]), (37500, 37540, 37321, 37386, 1352))
        self.assertEqual((bars[0]["session"], bars[0]["session_date"]), ("day", "2026-12-11"))

    def test_night_after_midnight_belongs_to_next_day(self) -> None:
        ticks = [tick("150100", 1), tick("235900", 2), tick("000000", 3), tick("000100", 4), tick("050000", 5)]
        bars = module.parse_chart("TXFL6-M", chart(ticks, "20261210"), now=tw(12, 11, 5, 2))   # 星期四晚上那一盤，星期五清晨收
        self.assertEqual([b["ts"] for b in bars], [ms(tw(12, 10, 15, 0)), ms(tw(12, 10, 23, 58)), ms(tw(12, 10, 23, 59)),
                                                   ms(tw(12, 11, 0, 0)), ms(tw(12, 11, 4, 59))])
        self.assertEqual({b["session_date"] for b in bars}, {"2026-12-10"})
        self.assertEqual({b["session"] for b in bars}, {"night"})

    def test_friday_night_continues_into_saturday(self) -> None:
        ticks = [tick("150100", 1), tick("043000", 2)]
        for now in (tw(12, 12, 5, 2), tw(12, 13, 10, 0), tw(12, 14, 8, 0)):   # 星期六清晨、星期日、星期一開盤前都是星期五晚上那一盤
            bars = module.parse_chart("TXFL6-M", chart(ticks), now=now)
            self.assertEqual([b["ts"] for b in bars], [ms(tw(12, 11, 15, 0)), ms(tw(12, 12, 4, 29))], now)
        self.assertEqual(module.night_start_date(tw(12, 26, 5, 2)).isoformat(), "2026-12-24")   # 12/25 休市：往前找到交易日

    def test_wrong_session_is_dropped(self) -> None:
        old = [tick("150100", 1), tick("050000", 2)]
        self.assertEqual(module.parse_chart("TXFL6-M", chart(old, "20261209"), now=tw(12, 12, 5, 2)), [])    # CDate 是更早那盤
        self.assertEqual(module.parse_chart("TXFL6-M", chart(old), now=tw(12, 11, 15, 30)), [])              # 15:00 剛換盤還是上一盤：推出來在未來
        self.assertEqual(module.parse_chart("TXFL6-F", chart([tick("084600", 1)]), now=tw(12, 12, 20, 0))[0]["session_date"], "2026-12-11")   # 沒 CDate：最近交易日
        self.assertEqual(module.parse_chart("TXFL6", chart(old)), [])
        self.assertEqual(module.parse_chart("TXFL6-F", {"RtData": {"Ticks": [["bad"], ["084600", "", "1", "1", "1", "1"]]}}, now=tw(12, 11, 9, 0)), [])


class CollectorStatusTests(StoreTestCase):
    def test_blocked_requests_show_up_as_the_last_error(self) -> None:
        # 2026-12-26 例行檢查：期交所整批回 403、一根都沒收到，狀態卻是沒有錯誤
        bad = {"market": "0", "stored": {}, "skipped": {}, "errors": {"list:TXF": "HTTPError: 403", "list:CDF": "HTTPError: 403"}}
        with patch.object(module, "collect_session", return_value=bad), patch.object(module, "collect_ok", return_value=False):
            module.run_collect("0", tw(12, 11, 13, 50))
        self.assertEqual(module.collector_status()["lastError"], "list:TXF：HTTPError: 403；list:CDF：HTTPError: 403")
        with patch.object(module, "collect_session", return_value={**bad, "errors": {}}), patch.object(module, "collect_ok", return_value=True):
            module.run_collect("0", tw(12, 11, 13, 50))
        self.assertIsNone(module.collector_status()["lastError"])


class StoreAndServeTests(StoreTestCase):
    def test_record_chart_writes_only_changed_bars(self) -> None:
        first = chart(minutes(8, 45, 3), "20261211")
        self.assertEqual(module.record_chart("CDFL6-F", first, now=tw(12, 11, 8, 48)), 3)
        self.assertEqual(module.record_chart("CDFL6-F", first, now=tw(12, 11, 8, 48)), 0)        # 一樣的不再寫
        second = chart(minutes(8, 45, 3)[:2] + [tick("084800", 200, 210, 190, 205, 99)], "20261211")
        self.assertEqual(module.record_chart("CDFL6-F", second, now=tw(12, 11, 8, 48)), 1)       # 還在走的那一根變了
        rows = module.stored_bars("CDF", 0, 2**62)
        self.assertEqual([(r["close"], r["volume"]) for r in rows][-1], (205.0, 99))
        self.assertEqual(len(rows), 3)

    def test_get_bars_combines_store_and_current_session(self) -> None:
        night = module.parse_chart("TXFL6-M", chart(minutes(15, 0, 10, base=200.0), "20261210"), now=tw(12, 11, 5, 2))
        module.save_bars("TXF", night)
        mis = FakeMis(rows={("0", "TXF", None): [{"SymbolID": "TXFA7-F"}, {"SymbolID": "TXFL6-F", "CTotalVolume": "5"}]},
                      charts={"TXFL6-F": chart(minutes(8, 45, 78), "20261211")})   # 08:45～10:02（10:02 那根還在走）
        kwargs = dict(history_days=4, now_ms=ms(tw(12, 11, 10, 2, 30)), chart=mis.chart_1m, quote_list=mis.quote_list, contracts_of=lambda: CONTRACTS)
        one = module.get_bars("TXFR1", "1m", **kwargs)
        self.assertEqual((one["status"], one["code"], one["session"], one["bootstrap"]["source"]), ("ok", "TXFR1", "day", "taifex_mis_store"))
        self.assertEqual((one["bootstrap"]["history_1m"], one["bootstrap"]["live_count"]), (10, 78))
        self.assertEqual(one["bars"][0]["ts"], ms(tw(12, 10, 15, 0)))                      # 前一晚的夜盤在前面
        self.assertEqual(one["bars"][-1]["ts"], ms(tw(12, 11, 10, 1)))                     # 還在走的那一分鐘不給
        self.assertEqual(one["bar_count"], 10 + 77)
        self.assertEqual(set(one["bars"][0]), {"ts", "open", "high", "low", "close", "volume", "tick_count"})
        self.assertIn(("chart", "TXFL6-F"), mis.calls)                                     # 近月是 L6，不是 A7
        live = module.get_bars("TXFR1", "1m", live_refresh=True, **kwargs)
        self.assertEqual(live["bars"][-1]["ts"], ms(tw(12, 11, 10, 2)))
        self.assertTrue(live["bootstrap"]["live_refresh"]["ok"])
        five = module.get_bars("TXFR1", "5m", **kwargs)
        first = five["bars"][0]
        self.assertEqual((first["ts"], first["open"], first["high"], first["low"], first["close"], first["volume"]),
                         (ms(tw(12, 10, 15, 0)), 200.0, 206.0, 199.0, 205.0, 10 + 11 + 12 + 13 + 14))   # 5 分聚合：開＝第一根、收＝最後一根
        self.assertEqual(five["bars"][-1]["ts"], ms(tw(12, 11, 9, 55)))                    # 10:00 那根還沒走完
        five_live = module.get_bars("TXFR1", "5m", live_refresh=True, **kwargs)
        self.assertEqual(five_live["bars"][-1]["ts"], ms(tw(12, 11, 10, 0)))               # live：含正在走的那一根
        self.assertEqual(len([c for c in mis.calls if c[0] == "chart"]), 1)                # 同一盤 30 秒內共用

    def test_mis_failure_backs_off_and_serves_store(self) -> None:
        module.save_bars("CDF", module.parse_chart("CDFL6-F", chart(minutes(8, 45, 5), "20261210"), now=tw(12, 10, 20, 0)))
        mis = FakeMis(rows={("0", "ALL", "4"): [{"SymbolID": "CDFL6-F", "CTotalVolume": "9"}]}, charts={"CDFL6-F": OSError("520")})
        kwargs = dict(history_days=4, chart=mis.chart_1m, quote_list=mis.quote_list, contracts_of=lambda: CONTRACTS)
        out = module.get_bars("CDFR1", "1m", now_ms=ms(tw(12, 11, 9, 0)), monotonic_fn=lambda: 1000.0, **kwargs)
        self.assertEqual((out["status"], out["bar_count"], out["bootstrap"]["history_ok"]), ("ok", 5, True))
        out = module.get_bars("CDFR1", "1m", now_ms=ms(tw(12, 11, 9, 0)), monotonic_fn=lambda: 1030.0, **kwargs)
        self.assertEqual(out["bar_count"], 5)
        self.assertEqual(len([c for c in mis.calls if c[0] == "chart"]), 1)                # 60 秒內不再打 MIS
        self.assertEqual(("list", "0", "ALL", "4"), mis.calls[0])                          # 台積電期＝股票期貨（KindID 4）整類那份

    def test_tmf_resolves_through_kind_1(self) -> None:
        mis = FakeMis(rows={("1", "TMF", None): [{"SymbolID": "TMF-P"}, {"SymbolID": "TMFL6-M", "CTotalVolume": "111986"}]},
                      charts={"TMFL6-M": chart(minutes(15, 0, 3), "20261211")})
        out = module.get_bars("TMFR1", "1m", now_ms=ms(tw(12, 11, 19, 20)), chart=mis.chart_1m, quote_list=mis.quote_list)
        self.assertEqual((out["session"], out["bar_count"]), ("night", 3))
        self.assertEqual(mis.calls[0], ("list", "1", "TMF", None))


class CollectorTests(StoreTestCase):
    def test_due_times(self) -> None:
        self.assertIsNone(module.due_collect(tw(12, 11, 13, 46), set()))
        self.assertEqual(module.due_collect(tw(12, 11, 13, 47), set()), ("2026-12-11 day", "0"))
        self.assertIsNone(module.due_collect(tw(12, 11, 13, 50), {"2026-12-11 day"}))
        self.assertIsNone(module.due_collect(tw(12, 11, 15, 0), set()))                  # 夜盤開始就不抓日盤
        self.assertEqual(module.due_collect(tw(12, 12, 5, 2), set()), ("2026-12-11 night", "1"))   # 星期六清晨：星期五晚上那一盤
        self.assertIsNone(module.due_collect(tw(12, 14, 5, 2), set()))                   # 星期一清晨：星期日沒有夜盤
        self.assertIsNone(module.due_collect(tw(12, 12, 13, 50), set()))                 # 星期六沒有日盤
        self.assertIsNone(module.due_collect(tw(12, 25, 13, 50), set()))                 # 休市日

    def test_collect_session_spaces_requests_and_skips_finished(self) -> None:
        rows = {
            ("0", "TXF", None): [{"SymbolID": "TXFL6-F", "CTotalVolume": "100", "CDate": "20261211"}],
            ("0", "TMF", None): [{"SymbolID": "TMFL6-F", "CTotalVolume": "100", "CDate": "20261211"}],
            ("0", "ALL", "4"): [{"SymbolID": "CDFL6-F", "CTotalVolume": "10", "CDate": "20261211"},
                                {"SymbolID": "PJFL6-F", "CTotalVolume": "", "CDate": "20261211"}],   # 台光電期今天沒成交：不抓
            ("0", "ALL", "8"): [{"SymbolID": "QFFL6-F", "CTotalVolume": "10", "CDate": "20261211"}],
        }
        full_day = chart(minutes(8, 45, 300), "20261211")
        mis = FakeMis(rows=rows, charts={s: full_day for s in ("TXFL6-F", "TMFL6-F", "CDFL6-F", "QFFL6-F")})
        sleeps: list[float] = []
        run = lambda: module.collect_session("0", roots=["TXF", "TMF", "CDF", "QFF", "PJF"], now=tw(12, 11, 13, 47), sleep=sleeps.append,   # noqa: E731
                                             chart=mis.chart_1m, quote_list=mis.quote_list, contracts_of=lambda: CONTRACTS)
        result = run()
        self.assertEqual(result["stored"], {"TXF": 300, "TMF": 300, "CDF": 300, "QFF": 300})
        self.assertEqual(result["errors"], {})
        self.assertEqual(len(module.stored_bars("QFF", 0, 2**62)), 300)
        requests = [c for c in mis.calls]
        self.assertEqual(len(sleeps), len(requests) - 1)                                  # 每一次打 MIS 之間都隔開
        self.assertTrue(all(s >= 1.0 for s in sleeps))
        self.assertEqual({c[3] for c in requests if c[0] == "list" and c[2] == "ALL"}, {"4", "8"})   # 只問用得到的那幾類
        mis.calls.clear()
        again = run()
        self.assertEqual(sorted(again["skipped"]), ["CDF", "QFF", "TMF", "TXF"])          # 收齊的不重抓
        self.assertFalse([c for c in mis.calls if c[0] == "chart"])

    def test_forming_last_bar_written_before_close_is_refetched(self) -> None:
        """2026-12-11 審查：13:44:30 有人看圖，寫穿先寫進還在走的 13:44 那根（收 100.2、量 5）；13:47 收的時候不能當成收齊略過，
        要重抓、蓋成真的收盤那根（收 105、量 900）。收盤後寫過的才算收齊。"""
        forming = chart(minutes(13, 40, 4) + [tick("134500", 100, 101, 99, 100.2, 5)], "20261211")
        self.assertEqual(module.record_chart("TXFL6-F", forming, now=tw(12, 11, 13, 44, 30)), 5)
        final = chart(minutes(13, 40, 4) + [tick("134500", 100, 106, 99, 105, 900)], "20261211")
        mis = FakeMis(rows={("0", "TXF", None): [{"SymbolID": "TXFL6-F", "CTotalVolume": "100", "CDate": "20261211"}]}, charts={"TXFL6-F": final})
        run = lambda: module.collect_session("0", roots=["TXF"], now=tw(12, 11, 13, 47, 5), sleep=lambda _s: None,   # noqa: E731
                                             chart=mis.chart_1m, quote_list=mis.quote_list)
        result = run()
        self.assertEqual((result["stored"], result["skipped"]), ({"TXF": 5}, []))
        last = module.stored_bars("TXF", ms(tw(12, 11, 13, 44)), ms(tw(12, 11, 13, 45)))[0]
        self.assertEqual((last["close"], last["volume"]), (105.0, 900))
        self.assertEqual(run()["skipped"], ["TXF"])                                       # 這次是收盤後寫的：收齊了
        # 最後一根收盤前就已經是最後的樣子（之後沒變），收盤後收的時候照樣記下時間，下次就算收齊
        module.save_bars("CDF", module.parse_chart("CDFL6-F", final, now=tw(12, 11, 13, 44, 59)), now=tw(12, 11, 13, 44, 59))
        mis = FakeMis(rows={("0", "ALL", "4"): [{"SymbolID": "CDFL6-F", "CTotalVolume": "10", "CDate": "20261211"}]}, charts={"CDFL6-F": final})
        kwargs = dict(roots=["CDF"], now=tw(12, 11, 13, 47, 5), sleep=lambda _s: None, chart=mis.chart_1m, quote_list=mis.quote_list, contracts_of=lambda: CONTRACTS)
        self.assertEqual(module.collect_session("0", **kwargs)["stored"], {"CDF": 5})
        self.assertEqual(module.collect_session("0", **kwargs)["skipped"], ["CDF"])

    def test_collect_retries_until_complete(self) -> None:
        """2026-12-11 審查：13:47 那次期交所回 520 → 沒收齊不能記 done，2、5、10…分鐘後再收（只在 13:47～15:00 之間）；收齊才記 done。"""
        results = [{"market": "0", "resolved": 0, "stored": {}, "skipped": [], "errors": {"TXF": "OSError: HTTP Error 520"}},
                   {"error": "RuntimeError: boom"},
                   {"market": "0", "resolved": 70, "stored": {"TXF": 300}, "skipped": [], "errors": {}}]
        runs: list[tuple[str, datetime]] = []

        def run(market, now):
            runs.append((market, now))
            return results[len(runs) - 1]

        key = "2026-12-11 day"
        self.assertIsNotNone(module.collect_step(tw(12, 11, 13, 47), 1000.0, run))
        self.assertNotIn(key, module._collector["done"])
        self.assertIsNone(module.collect_step(tw(12, 11, 13, 48), 1060.0, run))           # 2 分鐘還沒到
        module.collect_step(tw(12, 11, 13, 49), 1120.0, run)                               # 第二次：整個失敗
        self.assertEqual(module._collector["retry"][key][0], 2)
        self.assertIsNone(module.collect_step(tw(12, 11, 13, 53), 1360.0, run))           # 這次要等 5 分鐘
        module.collect_step(tw(12, 11, 13, 54), 1420.0, run)                               # 第三次：收齊
        self.assertIn(key, module._collector["done"])
        self.assertNotIn(key, module._collector["retry"])
        self.assertIsNone(module.collect_step(tw(12, 11, 14, 30), 9999.0, run))           # 收齊了就不再收
        self.assertEqual([m for m, _ in runs], ["0", "0", "0"])
        self.assertIsNone(module.collect_step(tw(12, 11, 15, 0), 99999.0, run))            # 15:00 以後不收日盤
        self.assertFalse(module.collect_ok({"market": "0", "resolved": 0, "stored": {}, "skipped": [], "errors": {}}))   # 一個近月都找不到也不算

    def test_default_roots_cover_watchlist_and_env(self) -> None:
        roots = module.collect_roots()
        self.assertEqual(roots[:3], ["TXF", "TMF", "MXF"])
        self.assertTrue({"CDF", "CCF", "NYF", "PJF", "QFF", "SRF", "QRF"} <= set(roots))
        with patch.dict(os.environ, {"HANSTOCK_FUT_HISTORY_CIDS": "pjf, 2330 ,ZZF"}):
            self.assertEqual(module.collect_roots(), ["TXF", "TMF", "MXF", "PJF", "ZZF"])


class ExplodingShioajiApi:
    """假的永豐 api：Snapshot、Kbars、期貨合約，碰到就失敗。"""

    def snapshots(self, *_a, **_k):
        raise AssertionError("不可以打永豐 Snapshot")

    def kbars(self, *_a, **_k):
        raise AssertionError("不可以打永豐 Kbars")

    @property
    def Contracts(self):  # noqa: N802
        raise AssertionError("不可以讀永豐期貨合約")

    @property
    def contracts(self):
        raise AssertionError("不可以查永豐合約")


class Exploding:
    def __init__(self, label):
        self._label = label

    def __getattr__(self, name):
        raise AssertionError(f"不可以碰 {self._label}.{name}")


class ShioajiFuturesKillSwitchTests(StoreTestCase):
    """SHIOAJI_FUTURES_ENABLED 沒打開（預設）：任何期貨路徑都不能碰永豐。"""

    def setUp(self) -> None:
        super().setUp()
        self.env = patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "false", "SHIOAJI_STOCK_FUTURES_ENABLED": "true"})
        self.env.start()
        self.service = SimpleNamespace(api=ExplodingShioajiApi(), state=SimpleNamespace(logged_in=True), _target_code="TXFL6",
                                       ensure_extra_futures_subscription=lambda *_a: (_ for _ in ()).throw(AssertionError("不可以訂閱期貨")))
        self.mis = FakeMis(
            rows={("0", "TXF", None): [{"SymbolID": "TXFL6-F", "CTotalVolume": "1"}], ("0", "TMF", None): [{"SymbolID": "TMFL6-F", "CTotalVolume": "1"}],
                  ("0", "MXF", None): [{"SymbolID": "MXFL6-F", "CTotalVolume": "1"}], ("0", "ALL", "4"): [{"SymbolID": "CDFL6-F", "CTotalVolume": "1"},
                                                                                                         {"SymbolID": "PJFL6-F", "CTotalVolume": "1"}]},
            charts={s: chart(minutes(8, 45, 10), "20261211") for s in ("TXFL6-F", "TMFL6-F", "MXFL6-F", "CDFL6-F", "PJFL6-F")})
        boom = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不可以走永豐路徑"))   # noqa: E731
        self.patches = [
            self.env,
            patch.object(futures_bar_bootstrap, "_resolve_contract", boom),
            patch.object(futures_bar_bootstrap, "_bootstrap_history", boom),
            patch.object(futures_bar_bootstrap, "_query_history_1m", boom),
            patch.object(futures_bar_bootstrap, "_live_session_bars", boom),
            patch.object(futures_bar_bootstrap, "_default_service", lambda: self.service),
            patch.object(futures_bar_bootstrap, "_default_hub", lambda: Exploding("hub")),
            patch("stock_futures_service.get_stock_futures_quote_service", boom),
            patch("txf_mis.quote_list", self.mis.quote_list),
            patch("txf_mis.chart_1m", self.mis.chart_1m),
            patch("stock_futures_rank.contracts", lambda fetcher=None: CONTRACTS),
        ]
        for p in self.patches[1:]:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        super().tearDown()

    def test_flags(self) -> None:
        from quote_features import shioaji_futures_enabled, stock_futures_enabled

        self.assertFalse(shioaji_futures_enabled())
        self.assertFalse(stock_futures_enabled())             # 股期開關打開也沒用：總開關關著
        with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "true"}):
            self.assertTrue(shioaji_futures_enabled() and stock_futures_enabled())
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(shioaji_futures_enabled())       # 預設關

    def test_every_code_and_mode_serves_mis_store(self) -> None:
        now_ms = ms(tw(12, 11, 9, 0))
        for code in ("TXFR1", "MXFR1", "TMFR1", "CDFR1", "PJFR1", "TXFL6"):
            for interval in ("1m", "5m", "1d"):
                for kw in ({}, {"allow_stock_history": True}, {"allow_stock_history": True, "live_refresh": True}, {"live_refresh": True}):
                    out = futures_bar_bootstrap.get_resilient_futures_bars(code, interval, service=self.service, hub=Exploding("hub"), now_ms=now_ms, **kw)
                    if out["status"] == "disabled":   # 股期沒給 allow_stock_history：照舊回停用（也沒碰永豐）
                        self.assertFalse(kw.get("allow_stock_history"))
                        self.assertNotIn(code[:3], ("TXF", "MXF", "TMF"))
                        continue
                    self.assertEqual((out["status"], out["bootstrap"]["source"]), ("ok", "taifex_mis_store"), (code, interval, kw))
                    self.assertGreater(out["bar_count"], 0, (code, interval, kw))
            # 沒傳 service／hub（正式路由的呼叫法）也一樣
            out = futures_bar_bootstrap.get_resilient_futures_bars(code, "5m", now_ms=now_ms, allow_stock_history=True, live_refresh=True)
            self.assertEqual(out["bootstrap"]["source"], "taifex_mis_store")

    def test_route_never_reaches_shioaji(self) -> None:
        from fastapi.testclient import TestClient

        import hanstock_app
        import persistent_app  # noqa: F401  先載入（它會在同一個 app 加 middleware；app 開始跑之後就不能加，單獨跑這個檔案時會失敗）

        client = TestClient(hanstock_app.app)
        for path in ("/api/hub/futures-bars/TXFR1?interval=5m&days=7", "/api/hub/futures-bars/TMFR1?interval=1m&days=4",
                     "/api/hub/futures-bars/MXFR1?interval=1m", "/api/hub/futures-bars/CDFR1?interval=5m&live=1",
                     "/api/hub/futures-bars/pjfr1?interval=1m&days=4&live=1"):
            response = client.get(path)
            self.assertEqual(response.status_code, 200, path)
            body = response.json()
            self.assertEqual((body["status"], body["bootstrap"]["source"]), ("ok", "taifex_mis_store"), path)
            self.assertIn("bars", body)

    def test_sf_snapshots_refuses_before_shioaji(self) -> None:
        from fastapi.testclient import TestClient

        import persistent_app
        import stock_futures_snapshots

        response = TestClient(persistent_app.app).get("/api/hub/sf-snapshots?cids=TMF,PJF")
        self.assertEqual(response.status_code, 410)
        self.assertEqual((response.json()["status"], response.json()["quotes"]), ("disabled", {}))
        self.assertEqual(stock_futures_snapshots.get_sf_snapshots(["PJF"])["status"], "disabled")   # 函式本身也擋

    def test_board_and_futures_kinds_never_touch_shioaji(self) -> None:
        import stock_futures_board
        import stock_trading_eligibility

        payload = {"status": "ok", "quotes": {"CDF": {"last": 2010.0, "ref": 2008.0, "diff": 2.0, "pct": 0.1, "volume": 1, "time": "13:44:59",
                                                      "date": "2026-12-11", "symbol": "CDFL6-F"}}}
        stock_futures_board._map_state.update({"map": None, "failedAt": float("-inf")})
        with patch("stock_futures_rank.live_payload", lambda fetcher=None: payload):
            out = stock_futures_board.compute_board(["2330"], tx_live=lambda: None, yahoo_quotes=lambda cids, clock: {})
        self.assertEqual(out["quotes"]["2330"]["futuresCode"], "CDFL6")
        stock_trading_eligibility._futures_kinds_last_run = None
        try:
            status = stock_trading_eligibility.refresh_futures_kinds(service=self.service, force=True)
            self.assertEqual((status["error"], status["source"]), (None, "taifex"))
            self.assertEqual(stock_trading_eligibility.stock_futures_kinds("2330"), {"regular": True, "mini": True})
            self.assertEqual(stock_trading_eligibility.stock_futures_kinds("2383"), {"regular": True, "mini": False})
            stock_trading_eligibility._futures_kinds_last_run = None
            with patch("stock_futures_rank.contracts", lambda fetcher=None: (_ for _ in ()).throw(OSError("taifex down"))):
                status = stock_trading_eligibility.refresh_futures_kinds(service=self.service, force=True)   # 期交所讀不到：也不退回永豐
            self.assertIn("期交所", status["error"])
        finally:
            stock_trading_eligibility._futures_kinds.clear()
            stock_trading_eligibility._futures_kinds_last_run = None


if __name__ == "__main__":
    unittest.main()
