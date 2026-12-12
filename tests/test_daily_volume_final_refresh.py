"""2026-12-11 例行檢查：日K成交量比官方少（2330 12-11 存 32658 張、證交所 MI_INDEX 39833 張）。

收集器第一次抓到的是只有一般交易的早期版本，之後 DO NOTHING 就一直留著。這裡測：
- 解析器讀的是 MI_INDEX／櫃買的「成交股數」（真實回應的欄位與數字）
- 今天 16:30 前不算收齊；最近兩個交易日 16:30 後、隔天 08:00 後各重抓一次（記在資料庫）
- 一次性補正最近 30 個交易日：只把量補大、價格不動、出錯就停
- bars_history 拿上櫃鏡像核對時，價格對得上但鏡像量比較大的也補大
"""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import bars_history
import daily_bars_collector as collector
import database
import official_daily_bars as module
from database import get_connection
from official_daily_bars import _save_day

UTC = timezone.utc
TW = timezone(timedelta(hours=8))

# 證交所 MI_INDEX 2026-12-11（type=ALLBUT0999）真實回應的欄位與兩列（2026-12-11 20:50 從沙盒抓的）
MI_INDEX_FIELDS = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價",
                   "漲跌(+/-)", "漲跌價差", "最後揭示買價", "最後揭示買量", "最後揭示賣價", "最後揭示賣量", "本益比"]
MI_INDEX_ROWS = [
    ["2330", "台積電", "39,832,879", "321,247", "80,230,835,936", "2,010.00", "2,035.00", "2,000.00", "2,010.00",
     "<p style= color:green>-</p>", "100.00", "2,010.00", "606", "2,015.00", "407", "20.46"],
    ["2317", "鴻海", "34,222,580", "36,115", "7,112,061,428", "209.50", "211.00", "206.00", "206.00",
     "<p style= color:green>-</p>", "7.00", "206.00", "213", "206.50", "750", "12.46"],
]
# 櫃買 dailyQuotes 2026-12-11 真實欄位與 6488 那一列；OpenAPI tpex_mainboard_daily_close_quotes 同一檔
TPEX_FIELDS = ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數", "成交金額(元)", "成交筆數", "最後買價",
               "最後買量(張數)", "最後賣價", "最後賣量(張數)", "發行股數", "次日 參考價", "次日 漲停價", "次日 跌停價"]
TPEX_ROW = ["6488", "環球晶", "505.00", "-44.00 ", "518.00", "522.00", "497.50", "505.33", "4,908,778", "2,480,546,615", "11,395",
            "505.00", "23", "506.00", "100", "528,113,725", "505.00", "555.00", "454.50"]
TPEX_OPENAPI_ROW = {"Date": "1151211", "SecuritiesCompanyCode": "6488", "CompanyName": "環球晶", "Close": "505.00", "Change": "-44.00 ",
                    "Open": "518.00", "High": "522.00", "Low": "497.50", "Average": "505.33", "TradingShares": "4908778",
                    "TransactionAmount": "2480546615", "TransactionNumber": "11395", "LatestBidPrice": "505.00", "LatesAskPrice": "506.00",
                    "Capitals": "528113725", "NextReferencePrice": "505.00", "NextLimitUp": "555.00", "NextLimitDown": "454.50"}


def _bar(code, day, volume, *, close=100.0, market="TSE"):
    return {"stock_code": code, "stock_name": code, "market": market, "time": datetime.fromisoformat(day).replace(tzinfo=UTC),
            "open": close, "high": close + 1, "low": close - 1, "close": close, "volume": volume}


def _row(code, day):
    with get_connection() as connection:
        row = connection.execute("SELECT open, high, low, close, volume FROM bars_1d WHERE stock_code = ? AND bar_time LIKE ?",
                                 (code, day + "%")).fetchone()
    return None if row is None else tuple(row)


def _clock(year, month, day, hour, minute):
    """official_daily_bars 裡的 datetime 換成固定時間（台北）。"""
    fixed = datetime(year, month, day, hour, minute, tzinfo=TW)

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    return _Now


class DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._refreshed_days.clear()
        module._volume_fix_state.clear()
        module._volume_fix_state.update({"status": "idle"})

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()


class ParserReadsOfficialVolumeTests(unittest.TestCase):
    def test_mi_index_reads_full_shares_traded(self):
        payload = {"stat": "OK", "tables": [{"title": "每日收盤行情", "fields": MI_INDEX_FIELDS, "data": MI_INDEX_ROWS}]}
        rows = {r["stock_code"]: r for r in module.parse_market_payload(payload, date(2026, 12, 11), "TSE")}
        self.assertEqual(rows["2330"]["volume"], 39833)   # 官方 39,832,879 股 → 四捨五入 39833 張（站上原本存 32658）
        self.assertEqual(rows["2317"]["volume"], 34223)   # 34,222,580 股
        self.assertEqual(rows["2330"]["close"], 2010.0)

    def test_tpex_daily_quotes_and_openapi_read_full_shares(self):
        payload = {"stat": "ok", "tables": [{"title": "上櫃股票行情", "fields": TPEX_FIELDS, "data": [TPEX_ROW]}]}
        self.assertEqual(module.parse_market_payload(payload, date(2026, 12, 11), "OTC")[0]["volume"], 4909)   # 4,908,778 股
        day, rows = module.fetch_tpex_openapi_snapshot(lambda *_a, **_k: [TPEX_OPENAPI_ROW])
        self.assertEqual((day, rows[0]["volume"], rows[0]["close"]), (date(2026, 12, 11), 4909, 505.0))

    def test_shares_round_to_nearest_lot(self):
        # 2026-12-11 例行檢查（複查）：原本無條件捨去，約一半的股票比官方張數少 1 張
        self.assertEqual([module.shares_to_lots(v) for v in (39832879, 14899612, 499, 500, 1499, 0, None, "x", -3000)],
                         [39833, 14900, 0, 1, 1, 0, 0, 0, 0])


class FinalRefreshTests(DbCase):
    def _seed(self, days, volume=100):
        for day in days:
            _save_day([_bar(f"{1000 + i}", day, volume) for i in range(520)])

    def test_today_is_not_done_before_1630(self):
        self._seed(["2026-12-10", "2026-12-11"])
        self.assertEqual(module._day_done(date(2026, 12, 11), datetime(2026, 12, 11, 15, 0, tzinfo=TW))[0], False)
        self.assertEqual(module._day_done(date(2026, 12, 11), datetime(2026, 12, 11, 16, 31, tzinfo=TW))[0], True)
        self.assertEqual(module._day_done(date(2026, 12, 10), datetime(2026, 12, 11, 15, 0, tzinfo=TW))[0], True)   # 昨天照舊

    def test_plan_covers_today_and_previous_trading_day_once(self):
        dates = [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]
        at_21 = datetime(2026, 12, 11, 21, 0, tzinfo=TW)
        self.assertEqual(module._final_refresh_plan(dates, datetime(2026, 12, 11, 15, 0, tzinfo=TW)), {date(2026, 12, 10): ["evening", "morning"]})
        self.assertEqual(module._final_refresh_plan(dates, at_21), {date(2026, 12, 11): ["evening"], date(2026, 12, 10): ["evening", "morning"]})
        module._mark_final_refresh(date(2026, 12, 11), ["evening"], {})
        module._mark_final_refresh(date(2026, 12, 10), ["evening", "morning"], {})
        self.assertEqual(module._final_refresh_plan(dates, at_21), {})
        # 週六早上：週五（12-11）的隔天早上那一次
        self.assertEqual(module._final_refresh_plan(dates + [date(2026, 12, 12)], datetime(2026, 12, 12, 9, 0, tzinfo=TW)),
                         {date(2026, 12, 11): ["morning"]})

    def _download(self, clock, twse, tpex=lambda *_a, **_k: []):
        finmind_calls = []

        def finmind(day):
            finmind_calls.append(day)
            return [], "test"

        with patch.object(module, "datetime", clock), patch.object(module, "fetch_twse_day", twse), \
                patch.object(module, "fetch_tpex_day", tpex), patch.object(module, "_finmind_otc_day", finmind), \
                patch.object(module, "_yahoo_otc_fill", lambda *_a, **_k: {}), \
                patch.object(module, "_otc_bars_exist", lambda *_a, **_k: True), \
                patch.object(module, "otc_day_complete", lambda *_a, **_k: True):
            result = module.download_official_daily_bars(days=5, delay=0, end_date=date(2026, 12, 12), run_triangle_scan=False)
        return result, finmind_calls

    def test_evening_and_next_morning_refresh_raise_volume_once(self):
        self._seed(["2026-12-10", "2026-12-11"], volume=100)        # 13:35 後第一次抓到的早期版本
        calls: list[str] = []
        official = {"2026-12-10": 130, "2026-12-11": 120}

        def twse(trade_date, **_kw):
            calls.append(trade_date.isoformat())
            volume = official.get(trade_date.isoformat())
            return [_bar(f"{1000 + i}", trade_date.isoformat(), volume) for i in range(520)] if volume else []

        result, finmind = self._download(_clock(2026, 12, 11, 21, 0), twse)
        self.assertEqual(_row("1000", "2026-12-11")[4], 120)
        self.assertEqual(_row("1000", "2026-12-10")[4], 130)
        self.assertEqual(set(result["final_refresh"]), {"2026-12-10", "2026-12-11"})
        self.assertEqual(sorted(finmind), [date(2026, 12, 10), date(2026, 12, 11)])   # 上櫃沒抓到時重抓的日子用 FinMind 補
        # 同一晚再跑一輪：做過了，不再打證交所
        calls.clear()
        result, _ = self._download(_clock(2026, 12, 11, 22, 0), twse)
        self.assertEqual([c for c in calls if c >= "2026-12-10"], [])   # 更早沒資料的日子照舊會試（測試沒放資料）
        self.assertEqual(result["final_refresh"], {})
        # 隔天（週六）早上：12-11 再抓一次（鉅額交易這時才算完），量又大了一點；量比較小的不會蓋回去
        official["2026-12-11"] = 125
        official["2026-12-10"] = 90
        calls.clear()
        result, _ = self._download(_clock(2026, 12, 12, 9, 0), twse)
        self.assertEqual([c for c in calls if c >= "2026-12-10"], ["2026-12-11"])
        self.assertEqual(_row("1000", "2026-12-11")[4], 125)
        self.assertEqual(_row("1000", "2026-12-10")[4], 130)

    def test_before_1630_today_upserts_bigger_volume_without_finmind(self):
        self._seed(["2026-12-10"], volume=100)
        self._seed(["2026-12-11"], volume=50)
        module._mark_final_refresh(date(2026, 12, 10), ["evening", "morning"], {})
        calls: list[str] = []

        def twse(trade_date, **_kw):
            calls.append(trade_date.isoformat())
            return [_bar(f"{1000 + i}", trade_date.isoformat(), 80) for i in range(520)] if trade_date == date(2026, 12, 11) else []

        result, finmind = self._download(_clock(2026, 12, 11, 15, 0), twse)
        self.assertEqual([c for c in calls if c >= "2026-12-10"], ["2026-12-11"])   # 昨天收齊、今天還不算收齊
        self.assertEqual(_row("1000", "2026-12-11")[4], 80)  # 官方量比較大：換掉
        self.assertEqual(finmind, [])                        # 今天 16:30 前不打 FinMind
        self.assertEqual(result["final_refresh"], {})        # 還沒到 16:30，不算做過最終重抓

    def test_collector_wakes_up_right_after_1630(self):
        with patch.object(collector, "_is_trading_day", return_value=True):
            at_16 = datetime(2026, 12, 11, 16, 0, tzinfo=TW)
            self.assertEqual(collector.next_sleep_seconds(at_16, counts=(1900, 1900)), 31 * 60 + 1)


class RaiseVolumesTests(DbCase):
    def test_only_raises_volume_when_close_matches(self):
        _save_day([_bar("2330", "2026-12-11", 32658, close=2010.0), _bar("2317", "2026-12-11", 34300, close=206.0),
                   _bar("1733", "2026-12-11", 70, close=29.4)])
        result = module.raise_volumes(date(2026, 12, 11), [
            {"stock_code": "2330", "close": 2010.0, "volume": 39832},
            {"stock_code": "2317", "close": 206.0, "volume": 34222},   # 官方比較小：不動
            {"stock_code": "1733", "close": 30.0, "volume": 183},      # 收盤對不上：不動、記下來
        ])
        self.assertEqual(result, {"checked": 3, "raised": 1, "lots": 39832 - 32658, "priceMismatch": 1})
        self.assertEqual(_row("2330", "2026-12-11"), (2010.0, 2011.0, 2009.0, 2010.0, 39832))
        self.assertEqual(_row("2317", "2026-12-11")[4], 34300)
        self.assertEqual(_row("1733", "2026-12-11")[4], 70)


class OneOffCorrectionTests(DbCase):
    DAYS = ["2026-12-08", "2026-12-09", "2026-12-10"]

    def setUp(self) -> None:
        super().setUp()
        for day in self.DAYS + ["2026-12-11"]:
            rows = [_bar(f"{1000 + i}", day, 100) for i in range(520)]
            rows.append(_bar("6488", day, 4000, close=505.0, market="OTC"))
            _save_day(rows)

    def twse(self, trade_date):
        self.calls.append(trade_date.isoformat())
        return [_bar(f"{1000 + i}", trade_date.isoformat(), 110) for i in range(520)]

    def months(self, ym):
        self.calls.append(ym)
        return {"month": ym, "days": {d: [["6488", "環球晶", 1.0, 1.0, 1.0, 505.0, 0.0, 4908778]] for d in self.DAYS[1:]}}

    def test_runs_once_and_records_flag(self):
        self.calls = []
        sleeps: list[float] = []
        now = datetime(2026, 12, 11, 21, 0, tzinfo=TW)
        result = module.correct_recent_volumes(days=30, sleep=sleeps.append, twse_loader=self.twse, otc_month_loader=self.months, now=now)
        self.assertEqual(result["status"], "done")
        self.assertEqual(self.calls, ["2026-12-10", "2026-12-09", "2026-12-08", "2026-12"])   # 今天不在裡面（交給 16:30 後的重抓）
        self.assertTrue(all(s >= 2.0 for s in sleeps) and len(sleeps) == 3)                 # 每個請求間隔至少 2 秒
        self.assertEqual((result["tse"]["raised"], result["tse"]["lots"]), (3 * 520, 3 * 520 * 10))
        self.assertEqual(result["otc"]["raised"], 2)
        self.assertEqual(result["otc"]["missingDays"], ["2026-12-08"])
        self.assertEqual(_row("1000", "2026-12-09")[4], 110)
        self.assertEqual(_row("6488", "2026-12-10")[4], 4909)
        self.assertEqual(_row("1000", "2026-12-11")[4], 100)
        # 第二次：資料庫記著做過了，不再打
        self.calls = []
        again = module.correct_recent_volumes(twse_loader=self.twse, otc_month_loader=self.months, now=now)
        self.assertEqual((again["status"], self.calls), ("done", []))
        self.assertEqual(module.volume_fix_status()["tse"]["raised"], 3 * 520)
        self.assertFalse(module.start_volume_fix_later(0))   # 做過了：不排背景執行緒

    def test_one_year_range_reaches_thousandfold_low_volumes(self):
        # 2026-12-12 例行檢查：上市 11xx～17xx 在 2026-03-30～08-14 的量只有千分之一（台泥 1101 存 18 張），30 天的補正碰不到
        self.assertGreaterEqual(module.VOLUME_FIX_DAYS, 250)
        self.assertNotEqual(module.VOLUME_FIX_KEY, "volume_fix_30d_2026_12_11")   # 換新 key：正式站上 30 天那次已經做過，這次要再跑
        old_day = "2026-05-04"
        rows = [_bar(f"{2000 + i}", old_day, 300) for i in range(520)]
        rows.append(_bar("1101", old_day, 18, close=24.35))
        _save_day(rows)
        self.calls = []

        def twse(trade_date):
            self.calls.append(trade_date.isoformat())
            if trade_date.isoformat() != old_day:
                return self.twse(trade_date)
            return [_bar(f"{2000 + i}", old_day, 300) for i in range(520)] + [_bar("1101", old_day, 18442, close=24.35)]

        result = module.correct_recent_volumes(sleep=lambda _s: None, twse_loader=twse, otc_month_loader=self.months,
                                               now=datetime(2026, 12, 12, 9, 0, tzinfo=TW))
        self.assertEqual(result["status"], "done")
        self.assertIn(old_day, self.calls)
        self.assertEqual(_row("1101", old_day)[4], 18442)
        self.assertEqual(_row("2000", old_day)[4], 300)        # 本來就對的不動
        self.assertEqual(result["byDay"][old_day], {"tse": 1})

    def test_stops_on_error_and_does_not_record(self):
        self.calls = []

        def flaky(trade_date):
            if trade_date == date(2026, 12, 9):
                raise RuntimeError("HTTP 307")
            return self.twse(trade_date)

        result = module.correct_recent_volumes(sleep=lambda _s: None, twse_loader=flaky, otc_month_loader=self.months,
                                               now=datetime(2026, 12, 11, 21, 0, tzinfo=TW))
        self.assertEqual(result["status"], "stopped")
        self.assertIn("2026-12-09", result["error"])
        self.assertEqual(self.calls, ["2026-12-10"])        # 出錯就停，上櫃也不跑
        self.assertIsNone(module._meta_get(module.VOLUME_FIX_KEY))
        self.assertEqual(module.volume_fix_status()["status"], "stopped")


class VolumeFixJobTests(DbCase):
    """2026-12-11 例行檢查（複查）：補正晚一點開始、bars_history 在跑就等；有補大的量就把黑龍表整張重算一次。"""

    def _job(self, fix_result=None, busy_answers=(), error=None):
        sleeps: list[float] = []
        rebuilds: list[int] = []
        answers = list(busy_answers)

        def fix():
            if error:
                raise error
            return fix_result

        result = module.run_volume_fix_job(delay_seconds=module.VOLUME_FIX_START_DELAY, sleep=sleeps.append,
                                           busy=lambda: answers.pop(0) if answers else False, fix=fix,
                                           rebuild=lambda: rebuilds.append(1) or {"rebuiltCount": 60, "rows": 99})
        return result, sleeps, rebuilds

    def test_starts_late_waits_for_bars_history_and_rebuilds_heilong_once(self):
        self.assertGreaterEqual(module.VOLUME_FIX_START_DELAY, 15 * 60)   # bars_history 第一輪（啟動後 3 分鐘）打完證交所再開始
        result, sleeps, rebuilds = self._job({"status": "done", "tse": {"raised": 5}, "otc": {"raised": 0}}, busy_answers=[True, True])
        self.assertEqual(sleeps, [module.VOLUME_FIX_START_DELAY, 60, 60])
        self.assertEqual(rebuilds, [1])
        self.assertEqual(result["heilong"], {"rebuilt": 60, "rows": 99, "error": None})

    def test_nothing_raised_or_error_does_not_rebuild(self):
        _, _, rebuilds = self._job({"status": "done", "tse": {"raised": 0}, "otc": {"raised": 0}})
        self.assertEqual(rebuilds, [])
        result, _, rebuilds = self._job(error=RuntimeError("boom"))
        self.assertEqual((result, rebuilds), (None, []))
        self.assertEqual(module.volume_fix_status()["status"], "stopped")

    def test_gives_up_waiting_after_max_wait(self):
        _, sleeps, _ = self._job({"tse": {"raised": 0}, "otc": {"raised": 0}}, busy_answers=[True] * 1000)
        self.assertEqual(sum(sleeps[1:]), module.VOLUME_FIX_MAX_WAIT)

    def test_already_done_does_not_rerun_or_rebuild(self):
        module._meta_set(module.VOLUME_FIX_KEY, json.dumps({"tse": {"raised": 9}, "otc": {"raised": 0}}))
        result, _, rebuilds = self._job({"tse": {"raised": 9}, "otc": {"raised": 0}})
        self.assertEqual((result, rebuilds), (None, []))


class BarsHistoryVolumeRaiseRebuildsHeilongTests(DbCase):
    """2026-12-11 例行檢查（複查）：bars_history 拿鏡像把上櫃量補大時，黑龍表也要重算（舊日子要整張重算）。"""

    def _run(self, repair):
        with patch.object(bars_history, "backfill_tse", return_value={"inserted": 0}), \
             patch.object(bars_history, "import_otc_from_mirror", return_value={"inserted": 0, "events": 0}), \
             patch.object(bars_history, "repair_otc_from_mirror", return_value=repair), \
             patch.object(bars_history, "refresh_official_events", return_value={"twse": 0, "tpex": 0, "errors": []}), \
             patch.object(bars_history, "infer_events", return_value=0), \
             patch.object(bars_history, "refresh_dividends", return_value={"twse": 0, "tpex": 0, "changed": 0, "errors": []}), \
             patch("heilong_backtest.rebuild", return_value={}) as rebuild:
            bars_history.run_once()
        return rebuild

    def test_old_day_forces_full_rebuild_recent_day_incremental(self):
        from trading_days import previous_trading_day

        today = datetime.now(TW).date()
        old = (today - timedelta(days=30)).isoformat()
        recent = previous_trading_day(today).isoformat()
        self._run({"repaired": 0, "volumeRaised": 800, "volumeDays": {old: 400, recent: 400}}).assert_called_once_with(force=True)
        self._run({"repaired": 0, "volumeRaised": 400, "volumeDays": {recent: 400}}).assert_called_once_with(force=False)
        self._run({"repaired": 0, "volumeRaised": 0, "volumeDays": {}}).assert_not_called()

    def test_tail_cutoff(self):
        friday = date(2026, 12, 11)
        self.assertFalse(bars_history.volume_raised_before_tail({"2026-12-10": 1, "2026-12-09": 1}, friday))
        self.assertTrue(bars_history.volume_raised_before_tail({"2026-12-08": 1}, friday))
        self.assertFalse(bars_history.volume_raised_before_tail({}, friday))


class MirrorRepairRaisesOtcVolumeTests(DbCase):
    def test_matching_prices_with_bigger_mirror_volume_raise_volume_only(self):
        _save_day([_bar("6488", "2026-12-04", 7269, close=578.0, market="OTC")])
        with get_connection() as connection:
            connection.execute("UPDATE bars_1d SET open = 629.0, high = 629.0, low = 575.0 WHERE stock_code = '6488'")
        month = {"month": "2026-12", "days": {"2026-12-04": [["6488", "環球晶", 629.0, 629.0, 575.0, 578.0, -24.0, 7300316]]}}
        index = {"months": {"2026-12": {"days": 1, "last": "2026-12-04"}}}

        def raw(url: str) -> bytes:
            if "index.json" in url:
                return json.dumps(index).encode()
            return gzip.compress(json.dumps(month).encode())

        with patch.object(bars_history, "market_days", return_value=["2026-12-04"]):
            result = bars_history.repair_otc_from_mirror(date(2026, 12, 11), months=1, raw=raw)
            self.assertEqual((result["repaired"], result["volumeRaised"], result["volumeDays"]), (0, 1, {"2026-12-04": 1}))
            self.assertEqual(_row("6488", "2026-12-04"), (629.0, 629.0, 575.0, 578.0, 7300))   # 7,300,316 股
            self.assertEqual(bars_history.repair_otc_from_mirror(date(2026, 12, 11), months=1, raw=raw)["volumeRaised"], 0)


if __name__ == "__main__":
    unittest.main()
