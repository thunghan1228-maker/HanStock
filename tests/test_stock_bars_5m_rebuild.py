"""2026-12-11 例行檢查：過去幾天 5 分K 手動重建工具（選哪些檔×天、怎麼寫回、額度／用量上限、只在人打 POST 時跑）。
全部用假的資料／假的永豐 api，不會真的打永豐。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import database
import stock_bars_5m_rebuild as rebuild
from database import initialize_database, save_bars
from otc_index import TW_TZ
from stock_bars_5m_store import load_stock_bars_5m_on, save_stock_bars_5m


def _ts(day: int, hour: int, minute: int) -> int:
    return int(datetime(2026, 12, day, hour, minute, tzinfo=TW_TZ).timestamp() * 1000)


def _session(day: int, *, open_=100.0, close=100.0, skip=(), high=101.0, low=99.0, tag=None) -> list[dict]:
    """09:00～13:25 共 54 根；第一根開 open_、最後一根收 close，當天最高 high、最低 low。"""
    bars = []
    for index in range(54):
        minute = 9 * 60 + index * 5
        hour, mins = divmod(minute, 60)
        if (hour, mins) in skip:
            continue
        bar = {"ts": _ts(day, hour, mins), "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0, "volume": 5}
        if index == 0:
            bar["open"] = open_
            bar["high"] = max(bar["high"], open_)
            bar["low"] = min(bar["low"], open_)
        if index == 53:
            bar["close"] = close
        if index == 10:
            bar["high"] = high
        if index == 20:
            bar["low"] = low
        if tag is not None:
            bar["tag"] = tag
        bars.append(bar)
    return bars


def _report(bar_count=54, structure=True, prices=True, problems=()):
    return {"barCount": bar_count, "structureOk": structure, "pricesOk": prices,
            "complete": bool(bar_count) and structure and prices is not False, "problems": list(problems)}


class SelectionTests(unittest.TestCase):
    def test_only_failing_code_days_are_selected_and_empty_days_skipped_by_default(self):
        reports = {
            "2026-12-10": {"2330": _report(53, False, True, ["少 1 根（13:25）"]), "2308": _report()},
            "2026-12-11": {"2330": _report(53, False, False), "2308": _report(54, True, False, ["09:00 開盤 303，官方 306"]),
                           "6173": _report(0, False, None)},
        }
        calls = []

        def fake_reports(day, codes):
            calls.append((day, list(codes)))
            return reports[day]

        result = rebuild.select_rebuild_targets(["2026-12-10", "2026-12-11"], ["2330", "2308", "6173"], reports_fn=fake_reports)
        self.assertEqual(len(calls), 2)  # 一天查一次，不是一檔一次
        self.assertEqual([(t["code"], t["date"], t["kind"]) for t in result["targets"]], [
            ("2330", "2026-12-10", "missing_bars"),
            ("2308", "2026-12-11", "price_mismatch"),
            ("2330", "2026-12-11", "missing_and_price"),
        ])
        self.assertEqual(result["skippedComplete"], 1)
        self.assertEqual(result["skippedEmpty"], 2)  # 12/10 的 6173 沒報告＋12/11 的 6173 一根都沒有
        self.assertEqual(result["byDate"], {"2026-12-10": 1, "2026-12-11": 2})
        self.assertEqual(result["targets"][1]["problems"], ["09:00 開盤 303，官方 306"])

    def test_include_empty_adds_days_without_any_bars(self):
        result = rebuild.select_rebuild_targets(["2026-12-11"], ["6173"], include_empty=True,
                                                reports_fn=lambda day, codes: {})
        self.assertEqual([(t["code"], t["kind"]) for t in result["targets"]], [("6173", "no_bars")])

    def test_default_universe_is_the_after_close_correction_universe(self):
        with patch.object(rebuild, "correction_universe", lambda: ["2330", "2408"]):
            result = rebuild.select_rebuild_targets(["2026-12-11"], None, reports_fn=lambda day, codes: {
                code: _report(53, False, True) for code in codes})
        self.assertEqual(result["codesChecked"], 2)
        self.assertEqual(sorted(t["code"] for t in result["targets"]), ["2330", "2408"])

    def test_estimate_bytes_is_zero_for_yahoo(self):
        self.assertEqual(rebuild.estimate_bytes(10, "yahoo"), 0)
        self.assertEqual(rebuild.estimate_bytes(10, "shioaji", 40_000), 400_000)


class ApplyDayTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        initialize_database()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def _official(self, code, day, *, open_=100.0, high=101.0, low=99.0, close=100.0):
        save_bars("bars_1d", code, [{"time": datetime(2026, 12, day, tzinfo=timezone.utc), "open": open_, "high": high,
                                     "low": low, "close": close, "volume": 10**7}])

    def test_yahoo_only_fills_the_missing_1325_bar_when_db_prices_are_right(self):
        save_stock_bars_5m("2330", _session(10, skip={(13, 25)}))
        self._official("2330", 10)
        fresh = _session(10, close=100.0)
        for bar in fresh:
            bar["volume"] = 999  # Yahoo 的量不能蓋掉資料庫原本的
        result = rebuild.apply_day("2330", "2026-12-10", fresh, "yahoo")
        self.assertEqual(result["outcome"], "fixed")
        self.assertEqual(result["saved"], 1)
        stored = load_stock_bars_5m_on("2330", "2026-12-10")
        self.assertEqual(len(stored), 54)
        self.assertEqual({bar["volume"] for bar in stored[:-1]}, {5})

    def test_day_with_wrong_open_is_replaced_by_fresh_bars_that_match_official(self):
        save_stock_bars_5m("2308", _session(11, open_=95.0, low=95.0))  # 09:00 重新部署漏掉開盤：開 95、官方 100
        self._official("2308", 11)
        self.assertFalse(rebuild.check_day_bars_5m(load_stock_bars_5m_on("2308", "2026-12-11"),
                                                   {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0})["complete"])
        result = rebuild.apply_day("2308", "2026-12-11", _session(11), "yahoo")
        self.assertEqual(result["before"]["pricesOk"], False)
        self.assertEqual(result["outcome"], "fixed")
        self.assertEqual(result["saved"], 54)
        self.assertEqual(load_stock_bars_5m_on("2308", "2026-12-11")[0]["open"], 100.0)

    def test_fresh_bars_that_disagree_with_official_never_overwrite_existing_bars(self):
        save_stock_bars_5m("2330", _session(10, skip={(13, 25)}))
        self._official("2330", 10)
        bad = _session(10, open_=90.0, close=100.0)  # 來源自己開盤就錯
        result = rebuild.apply_day("2330", "2026-12-10", bad, "shioaji")
        self.assertEqual(result["saved"], 1)  # 只補 13:25
        self.assertEqual(load_stock_bars_5m_on("2330", "2026-12-10")[0]["open"], 100.0)
        self.assertEqual(result["outcome"], "fixed")

    def test_shioaji_bars_matching_official_overwrite_the_whole_day(self):
        save_stock_bars_5m("2330", _session(10, skip={(13, 25)}))
        self._official("2330", 10)
        result = rebuild.apply_day("2330", "2026-12-10", _session(10), "shioaji")
        self.assertEqual(result["saved"], 54)
        self.assertEqual(result["outcome"], "fixed")

    def test_no_fresh_bars_for_that_day_is_no_data(self):
        save_stock_bars_5m("2330", _session(10, skip={(13, 25)}))
        result = rebuild.apply_day("2330", "2026-12-10", _session(9), "yahoo")  # 只有別天的
        self.assertEqual(result["outcome"], "no_data")
        self.assertEqual(result["saved"], 0)

    def test_still_incomplete_when_fresh_source_lacks_the_missing_bar_too(self):
        save_stock_bars_5m("2330", _session(10, skip={(13, 25)}))
        self._official("2330", 10)
        result = rebuild.apply_day("2330", "2026-12-10", _session(10, skip={(13, 25)}), "yahoo")
        self.assertEqual(result["outcome"], "still_incomplete")

    # ---- 2026-12-11 例行檢查（審查）：Yahoo 蓋整天時不能把收盤撮合的量蓋成 0；量是 0 的那種要用永豐修 ----

    def test_yahoo_replacing_a_wrong_day_keeps_the_closing_auction_volume(self):
        existing = _session(11, open_=95.0, low=95.0)
        existing[0]["volume"] = 2                          # 漏了開盤那幾分鐘
        existing[-1]["volume"] = 1965                      # 收盤撮合
        save_stock_bars_5m("2408", existing)
        self._official("2408", 11)
        fresh = _session(11)
        fresh[0]["volume"] = 9
        fresh[-1]["volume"] = 0                            # Yahoo 13:30 那分鐘：只有收盤價、量 0
        result = rebuild.apply_day("2408", "2026-12-11", fresh, "yahoo")
        stored = load_stock_bars_5m_on("2408", "2026-12-11")
        self.assertEqual((stored[0]["open"], stored[0]["volume"]), (100.0, 9))
        self.assertEqual((stored[-1]["close"], stored[-1]["volume"]), (100.0, 1965))
        self.assertEqual(result["outcome"], "fixed")

    def test_zero_volume_close_bar_is_fixed_by_shioaji_but_not_by_yahoo(self):
        existing = _session(10)
        existing[-1]["volume"] = 0                         # 收盤後校正用 Yahoo 補的 13:25
        save_stock_bars_5m("2330", existing)
        self._official("2330", 10)
        yahoo = _session(10)
        yahoo[-1]["volume"] = 0
        self.assertEqual(rebuild.apply_day("2330", "2026-12-10", yahoo, "yahoo")["outcome"], "still_incomplete")
        shioaji = _session(10)
        shioaji[-1]["volume"] = 748
        result = rebuild.apply_day("2330", "2026-12-10", shioaji, "shioaji")
        self.assertEqual(result["outcome"], "fixed")
        self.assertEqual(load_stock_bars_5m_on("2330", "2026-12-10")[-1]["volume"], 748)

    def test_selection_picks_zero_volume_close_bars_only_with_an_official_bar(self):
        save_stock_bars_5m("2330", [dict(bar, volume=0) if index == 53 else bar for index, bar in enumerate(_session(10))])
        save_stock_bars_5m("2317", [dict(bar, volume=0) if index == 53 else bar for index, bar in enumerate(_session(10))])
        save_stock_bars_5m("2308", _session(10))
        self._official("2330", 10)
        self._official("2308", 10)                         # 2317 沒官方日K：不知道那天有沒有成交，不挑
        result = rebuild.select_rebuild_targets(["2026-12-10"], ["2330", "2317", "2308"])
        self.assertEqual([(t["code"], t["kind"]) for t in result["targets"]], [("2330", "close_volume_zero")])
        self.assertIn("13:25", result["targets"][0]["problems"][-1])
        self.assertEqual(result["skippedComplete"], 2)

    def test_volume_counted_twice_is_picked_and_fixed_by_shioaji(self):
        # 2026-12-29：同一檔兩三條連線都有訂閱，價格都對、量多算兩倍；檢查原本只看價格，這種永遠不會被重抓
        once = _session(10)
        total = sum(bar["volume"] for bar in once)
        save_stock_bars_5m("9101", [dict(bar, volume=bar["volume"] * 2) for bar in once])
        save_stock_bars_5m("9102", once)
        for code in ("9101", "9102"):
            save_bars("bars_1d", code, [{"time": datetime(2026, 12, 10, tzinfo=timezone.utc), "open": 100.0, "high": 101.0,
                                         "low": 99.0, "close": 100.0, "volume": total}])
        pick = lambda: [(t["code"], t["kind"]) for t in rebuild.select_rebuild_targets(["2026-12-10"], ["9101", "9102"])["targets"]]  # noqa: E731
        self.assertEqual(pick(), [("9101", "volume_over")])
        self.assertEqual(rebuild.apply_day("9101", "2026-12-10", once, "shioaji")["outcome"], "fixed")
        self.assertEqual(sum(bar["volume"] for bar in load_stock_bars_5m_on("9101", "2026-12-10")), total)
        self.assertEqual(pick(), [])


class FakeUsageApi:
    """usage() 每次回 remaining 清單的下一個值（用完就停在最後一個）。"""

    def __init__(self, remaining):
        self.remaining = list(remaining)
        self.usage_calls = 0

    def usage(self):
        value = self.remaining[min(self.usage_calls, len(self.remaining) - 1)]
        self.usage_calls += 1
        return {"remaining_bytes": value, "limit_bytes": 500_000_000, "bytes": 0, "connections": 1}


def _targets(n, day="2026-12-11"):
    return [{"code": f"{1000 + i}", "date": day, "kind": "missing_bars"} for i in range(n)]


def _ok_apply(code, day, bars, source):
    report = {"problems": []}
    return {"outcome": "fixed", "before": report, "after": report, "saved": len(bars)}


class RunRebuildTests(unittest.TestCase):
    def setUp(self):
        self.gate = patch.object(rebuild, "history_quota", MagicMock(check_background=MagicMock(return_value=None)))
        self.quota = self.gate.start()
        self.sleeps = []
        self.fetched = []

    def tearDown(self):
        self.gate.stop()

    def _fetch(self, code, day):
        self.fetched.append((code, day))
        return [{"ts": 1}]

    def _run(self, targets, api, **overrides):
        kwargs = dict(source="shioaji", service=SimpleNamespace(api=api), budget_bytes=10_000_000,
                      reserve_bytes=100_000_000, spacing_seconds=1.5, bytes_per_code_day=1_000,
                      fetch_day=self._fetch, apply_fn=_ok_apply, sleep=self.sleeps.append,
                      clock=lambda: datetime(2026, 12, 14, 8, 10, tzinfo=TW_TZ))   # 週一開盤前，不受跑測試的時間影響
        kwargs.update(overrides)
        return rebuild.run_rebuild(targets, **kwargs)

    def test_refuses_to_start_below_reserve(self):
        result = self._run(_targets(3), FakeUsageApi([33_000_000]))
        self.assertEqual(self.fetched, [])
        self.assertIn("低於保留", result["stoppedReason"])

    def test_refuses_when_remaining_quota_cannot_be_measured(self):
        result = self._run(_targets(3), SimpleNamespace())  # 沒有 usage()
        self.assertEqual(self.fetched, [])
        self.assertIn("量不到", result["stoppedReason"])

    def test_spaces_calls_and_measures_bytes_per_code_day(self):
        api = FakeUsageApi([300_000_000, 299_970_000])
        result = self._run(_targets(3), api)
        self.assertEqual(len(self.fetched), 3)
        self.assertEqual(self.sleeps, [1.5, 1.5])  # 每檔之間停一下，最後一檔後面不用
        self.assertEqual(result["outcomes"], {"fixed": 3})
        self.assertEqual(result["measuredBytesPerCodeDay"], 10_000)
        self.assertIsNone(result["stoppedReason"])

    def test_stops_at_byte_budget_before_spending_it(self):
        result = self._run(_targets(10), FakeUsageApi([300_000_000]), budget_bytes=2_500, bytes_per_code_day=1_000)
        self.assertEqual(len(self.fetched), 2)
        self.assertIn("用量上限", result["stoppedReason"])

    def test_measured_usage_drives_budget_and_reserve_every_probe(self):
        # 第 10 檔後量到剩 99 MB（< 保留 100 MB）→ 停，不打第 11 檔
        api = FakeUsageApi([150_000_000, 99_000_000])
        result = self._run(_targets(30), api)
        self.assertEqual(len(self.fetched), 10)
        self.assertIn("低於保留", result["stoppedReason"])

    def test_shared_quota_gate_stops_the_run(self):
        self.quota.check_background.side_effect = [None, "history_quota_reserved: 剩餘 90 MB"]
        result = self._run(_targets(5), FakeUsageApi([300_000_000]))
        self.assertEqual(len(self.fetched), 1)
        self.assertTrue(result["stoppedReason"].startswith("history_quota_reserved"))
        self.assertEqual(self.quota.check_background.call_args.kwargs["reserve_bytes"], 100_000_000)

    def test_pending_usage_probe_from_another_thread_does_not_stop_the_run(self):
        self.quota.check_background.return_value = "history_usage_check_pending"
        result = self._run(_targets(2), FakeUsageApi([300_000_000]))
        self.assertEqual(len(self.fetched), 2)
        self.assertIsNone(result["stoppedReason"])

    def test_errors_are_recorded_and_the_run_continues(self):
        def flaky(code, day):
            self.fetched.append(code)
            if code == "1000":
                raise LookupError("找不到股票合約：1000")
            return [{"ts": 1}]

        progress = {}
        result = self._run(_targets(2), FakeUsageApi([300_000_000]), fetch_day=flaky, progress=progress)
        self.assertEqual(result["outcomes"], {"error": 1, "fixed": 1})
        self.assertEqual(result["items"][0]["error"], "找不到股票合約：1000")
        self.assertEqual(progress["done"], 2)
        self.assertEqual(progress["lastCode"], "1001")

    def test_yahoo_source_needs_no_quota(self):
        result = self._run(_targets(2), None, source="yahoo", service=None)
        self.assertEqual(len(self.fetched), 2)
        self.assertEqual(result["spentBytes"], 0)
        self.quota.check_background.assert_not_called()

    def test_shioaji_run_stops_when_the_trading_session_starts(self):
        # 2026-12-11 例行檢查（審查）：08:40 開始、跑到 08:45 就要停，不能一路打永豐打進盤中
        times = iter([datetime(2026, 12, 14, 8, 44, 30, tzinfo=TW_TZ), datetime(2026, 12, 14, 8, 44, 59, tzinfo=TW_TZ)]
                     + [datetime(2026, 12, 14, 8, 45, tzinfo=TW_TZ)] * 10)
        result = self._run(_targets(5), FakeUsageApi([300_000_000]), clock=lambda: next(times))
        self.assertEqual(len(self.fetched), 2)
        self.assertIn("盤中", result["stoppedReason"])

    def test_session_check_can_be_overridden_and_does_not_apply_to_yahoo(self):
        during = lambda: datetime(2026, 12, 14, 9, 30, tzinfo=TW_TZ)  # noqa: E731
        self._run(_targets(2), FakeUsageApi([300_000_000]), clock=during, allow_during_session=True)
        self.assertEqual(len(self.fetched), 2)
        self.fetched.clear()
        self._run(_targets(2), None, source="yahoo", service=None, clock=during)
        self.assertEqual(len(self.fetched), 2)

    def test_yahoo_range_fetcher_calls_once_per_code(self):
        calls = []

        def fake_fetch(code, start, end, market=None):
            calls.append((code, start, end))
            return [{"ts": _ts(day, 9, minute), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
                    for day in (10, 11) for minute in range(5)]

        with patch("history_sources.fetch_yahoo_minute_bars", fake_fetch), \
                patch("history_sources.stock_market", lambda code: "TSE"):
            fetcher = rebuild._YahooRangeFetcher(["2026-12-10", "2026-12-11"], _ts(12, 9, 0))
            day10 = fetcher("2330", "2026-12-10")
            day11 = fetcher("2330", "2026-12-11")
            fetcher("2308", "2026-12-11")
        self.assertEqual(calls, [("2330", "2026-12-10", "2026-12-11"), ("2308", "2026-12-10", "2026-12-11")])
        self.assertEqual([len(day10), len(day11)], [1, 1])
        self.assertEqual(day11[0]["ts"], _ts(11, 9, 0))


class StartRebuildTests(unittest.TestCase):
    MONDAY_EARLY = datetime(2026, 12, 14, 8, 10, tzinfo=TW_TZ)

    def setUp(self):
        rebuild._reset_state_for_tests()
        self.selection = {"count": 3, "codesChecked": 2, "skippedComplete": 1, "skippedEmpty": 0, "byKind": {},
                          "byDate": {}, "targets": [
                              {"code": "2330", "date": "2026-12-10"}, {"code": "2308", "date": "2026-12-11"},
                              {"code": "2330", "date": "2026-12-11"}]}
        self.runs = []

    def tearDown(self):
        rebuild._reset_state_for_tests()

    def _select(self, dates, codes, include_empty=False):
        self.selected = (dates, codes, include_empty)
        return self.selection

    def _run(self, targets, **kwargs):
        self.runs.append((targets, kwargs))
        return {"outcomes": {"fixed": len(targets)}, "items": []}

    def _start(self, **overrides):
        kwargs = dict(dry_run=False, service=SimpleNamespace(api=None), now=self.MONDAY_EARLY, run_in_thread=False,
                      select_fn=self._select, run_fn=self._run)
        kwargs.update(overrides)
        return rebuild.start_rebuild(["2026-12-10", "2026-12-11"], ["2330", "2308"], **kwargs)

    def test_dry_run_lists_targets_and_estimates_bytes_without_running(self):
        result = self._start(dry_run=True)
        self.assertFalse(result["started"])
        self.assertTrue(result["dryRun"])
        self.assertEqual(result["willRebuild"], 3)
        self.assertEqual(result["estimatedBytes"], 3 * rebuild.BYTES_PER_CODE_DAY)
        self.assertEqual(len(result["targets"]), 3)
        self.assertEqual(self.runs, [])
        self.assertFalse(rebuild.rebuild_status()["running"])
        self.assertIsNone(rebuild.rebuild_status()["startedAt"])

    def test_dry_run_is_the_default(self):
        result = rebuild.start_rebuild(["2026-12-11"], ["2330"], now=self.MONDAY_EARLY, select_fn=self._select,
                                       run_fn=self._run)
        self.assertTrue(result["dryRun"])
        self.assertEqual(self.runs, [])

    def test_real_run_before_the_session_runs_most_recent_day_first(self):
        result = self._start()
        self.assertTrue(result["started"])
        targets, kwargs = self.runs[0]
        self.assertEqual([(t["code"], t["date"]) for t in targets],
                         [("2308", "2026-12-11"), ("2330", "2026-12-11"), ("2330", "2026-12-10")])
        self.assertEqual(kwargs["budget_bytes"], 40_000_000)
        self.assertEqual(kwargs["reserve_bytes"], 150_000_000)
        status = rebuild.rebuild_status()
        self.assertFalse(status["running"])
        self.assertEqual(status["result"]["outcomes"], {"fixed": 3})

    def test_yahoo_run_groups_targets_by_code(self):
        self._start(source="yahoo")
        targets, _ = self.runs[0]
        self.assertEqual([(t["code"], t["date"]) for t in targets],
                         [("2308", "2026-12-11"), ("2330", "2026-12-10"), ("2330", "2026-12-11")])

    def test_reserve_cannot_go_below_the_background_reserve(self):
        self._start(reserve_mb=10)
        self.assertEqual(self.runs[0][1]["reserve_bytes"], 100_000_000)

    def test_shioaji_run_is_refused_during_the_trading_session(self):
        during = datetime(2026, 12, 14, 9, 30, tzinfo=TW_TZ)
        result = self._start(now=during)
        self.assertFalse(result["started"])
        self.assertIn("08:45", result["reason"])
        self.assertEqual(self.runs, [])
        self._start(now=during, allow_during_session=True)
        self.assertEqual(len(self.runs), 1)

    def test_yahoo_run_is_allowed_during_the_session(self):
        result = self._start(now=datetime(2026, 12, 14, 9, 30, tzinfo=TW_TZ), source="yahoo")
        self.assertTrue(result["started"])

    def test_allow_during_session_is_passed_to_the_run(self):
        self._start()
        self.assertFalse(self.runs[0][1]["allow_during_session"])
        self._start(allow_during_session=True)
        self.assertTrue(self.runs[1][1]["allow_during_session"])

    def test_yahoo_run_skips_zero_volume_close_targets(self):
        self.selection["targets"] = [{"code": "2330", "date": "2026-12-10", "kind": "close_volume_zero"},
                                     {"code": "2308", "date": "2026-12-11", "kind": "price_mismatch"}]
        result = self._start(source="yahoo")
        self.assertEqual([t["code"] for t in self.runs[0][0]], ["2308"])
        self.assertEqual(result["skippedNeedShioaji"], 1)
        self._start(source="shioaji")
        self.assertEqual(len(self.runs[1][0]), 2)

    def test_second_start_while_running_is_rejected(self):
        release = threading.Event()

        def slow_run(targets, **kwargs):
            release.wait(5)
            return {"outcomes": {}, "items": []}

        first = self._start(run_in_thread=True, run_fn=slow_run)
        self.assertTrue(first["started"])
        self.assertTrue(rebuild.rebuild_status()["running"])
        second = self._start()
        self.assertEqual(second["reason"], "already_running")
        release.set()
        for thread in threading.enumerate():
            if thread.name == "hanstock-bars5m-rebuild":
                thread.join(5)
        self.assertFalse(rebuild.rebuild_status()["running"])

    def test_date_validation(self):
        now = self.MONDAY_EARLY
        for bad in (["2026-12-14"], ["2026-12-15"], ["2026-11-10"], ["2026-12-12", "2026-12-13"], ["12/11"]):
            with self.subTest(dates=bad), self.assertRaises(ValueError):
                rebuild.start_rebuild(bad, now=now, select_fn=self._select, run_fn=self._run)
        many = [f"2026-12-{day:02d}" for day in (1, 2, 3, 4, 7, 8, 9, 10, 11)] + ["2026-11-30", "2026-11-27"]
        with self.assertRaises(ValueError):
            rebuild.start_rebuild(many, now=now, select_fn=self._select, run_fn=self._run)
        with self.assertRaises(ValueError):
            rebuild.start_rebuild(["2026-12-11"], source="finmind", now=now, select_fn=self._select, run_fn=self._run)
        # 週末自動略過
        rebuild.start_rebuild(["2026-12-11", "2026-12-12"], now=now, select_fn=self._select, run_fn=self._run)
        self.assertEqual(self.selected[0], ["2026-12-11"])


class EndpointTests(unittest.TestCase):
    def setUp(self):
        import persistent_app

        self.client = TestClient(persistent_app.app)
        rebuild._reset_state_for_tests()

    def tearDown(self):
        rebuild._reset_state_for_tests()

    def test_post_defaults_to_dry_run_and_passes_params(self):
        captured = {}

        def fake_start(dates, codes, **kwargs):
            captured.update(dates=dates, codes=codes, **kwargs)
            return {"started": False, "dryRun": kwargs["dry_run"], "willRebuild": 0}

        with patch.object(rebuild, "start_rebuild", fake_start):
            response = self.client.post("/api/hub/stock-bars/rebuild-days?dates=2026-12-10,2026-12-11&codes=2330,%202308")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["dryRun"])
        self.assertEqual(captured["dates"], ["2026-12-10", "2026-12-11"])
        self.assertEqual(captured["codes"], ["2330", " 2308"])
        self.assertEqual(captured["source"], "shioaji")
        self.assertEqual(captured["reserve_mb"], 150.0)

    def test_bad_params_are_422(self):
        self.assertEqual(self.client.post("/api/hub/stock-bars/rebuild-days?dates=2026-12-11&reserve_mb=50").status_code, 422)
        self.assertEqual(self.client.post("/api/hub/stock-bars/rebuild-days?dates=2026-12-11&source=finmind").status_code, 422)
        with patch.object(rebuild, "start_rebuild", MagicMock(side_effect=ValueError("只能重建今天以前的日子"))):
            response = self.client.post("/api/hub/stock-bars/rebuild-days?dates=2099-01-01")
        self.assertEqual(response.status_code, 422)
        self.assertIn("今天以前", response.json()["detail"])

    def test_status_endpoint(self):
        body = self.client.get("/api/hub/stock-bars/rebuild-days/status").json()
        self.assertEqual(body["status"], "ok")
        self.assertFalse(body["running"])


if __name__ == "__main__":
    unittest.main()
