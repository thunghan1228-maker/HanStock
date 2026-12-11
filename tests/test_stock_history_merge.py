"""2026-12-11 例行檢查：備援（Yahoo）歷史不能蓋掉資料庫裡校正過的 5 分K；1 分K 要留 13:30 收盤撮合；價格雜訊四捨五入。

2317 12/11 13:25 那根：資料庫（收盤後校正存的）收 206.0＝官方收盤；Yahoo 那根只有 13:25:00 一分鐘、收 206.5，
原本合併順序 db → kbars(這時是 Yahoo) 讓 Yahoo 蓋掉資料庫。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import stock_history_service as module
from history_quota import HistoryQuotaGate

TW = timezone(timedelta(hours=8))
DAY = "2026-12-10"
TODAY = "2026-12-11"
NOW_MS = int(datetime(2026, 12, 11, 20, 30, tzinfo=TW).timestamp() * 1000)


def ts(day: str, hour: int, minute: int) -> int:
    return int(datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00").replace(tzinfo=TW).timestamp() * 1000)


def session_5m(day: str, *, first_open: float = 206.0, last_close: float = 206.0, price: float = 206.0) -> list[dict]:
    out, minute = [], 9 * 60
    while minute <= 13 * 60 + 25:
        out.append({
            "ts": ts(day, minute // 60, minute % 60),
            "open": first_open if minute == 9 * 60 else price, "high": price + 0.5, "low": price - 0.5,
            "close": last_close if minute == 13 * 60 + 25 else price, "volume": 100,
        })
        minute += 5
    return out


class LowQuotaApi:
    def usage(self):
        return {"connections": 1, "bytes": 467_000_000, "limit_bytes": 500_000_000, "remaining_bytes": 33_000_000}

    def kbars(self, **kwargs):
        raise AssertionError("額度低於保留門檻，圖表請求不該打永豐 kbars")


def low_quota_service():
    return SimpleNamespace(
        api=LowQuotaApi(), state=SimpleNamespace(logged_in=True),
        ensure_stock_subscriptions=lambda codes: {"requested": list(codes), "failed": {}},
        _resolve_stock_contract=lambda code: object(),
    )


class FallbackDoesNotOverwriteDbTests(unittest.TestCase):
    def setUp(self) -> None:
        module.clear_stock_history_cache()
        self.patches = [
            patch.object(module, "history_quota", HistoryQuotaGate()),
            patch.object(module, "INTERACTIVE_RESERVE_BYTES", 100_000_000),
            patch.object(module, "stock_market", lambda code: "TSE"),
            patch.object(module, "load_stock_bars_5m_on", lambda code, trade_date: []),
        ]
        for p in self.patches:
            p.start()
        self.hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        module.clear_stock_history_cache()

    def _run(self, db_bars, yahoo_1m, official):
        with (
            patch.object(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: db_bars),
            patch.object(module, "fetch_minute_bars_chain", lambda *a, **k: (yahoo_1m, "yahoo")),
            patch.object(module, "load_official_daily_prices", lambda code, start, end: official),
        ):
            return module.get_stock_history_bars_5m("2317", calendar_days=3, service=low_quota_service(), hub=self.hub, now_ms=NOW_MS)

    def test_yahoo_only_fills_timestamps_the_db_does_not_have(self) -> None:
        db = [b for b in session_5m(DAY) if b["ts"] != ts(DAY, 10, 0)]           # 資料庫少 10:00 那根
        yahoo = session_5m(DAY, last_close=206.5, price=206.5)                    # Yahoo 每根都不一樣（13:25 收 206.5）
        result = self._run(db, yahoo, {DAY: {"open": 206.0, "high": 206.5, "low": 205.5, "close": 206.0}})
        closes = {bar["ts"]: bar["close"] for bar in result["bars"]}
        self.assertEqual(result["bootstrap"]["history_source"], "yahoo")
        self.assertTrue(result["bootstrap"]["fallback_fill_only"])
        self.assertEqual(result["bootstrap"]["db_days_price_mismatch"], [])
        self.assertEqual(closes[ts(DAY, 13, 25)], 206.0)                          # 資料庫那根（＝官方收盤）沒被蓋掉
        self.assertEqual(closes[ts(DAY, 9, 30)], 206.0)
        self.assertEqual(closes[ts(DAY, 10, 0)], 206.5)                           # 資料庫沒有的那根由 Yahoo 補
        self.assertEqual(len([b for b in result["bars"] if module.taipei_trade_date(b["ts"]) == DAY]), 54)

    def test_without_an_official_bar_the_db_still_wins(self) -> None:
        result = self._run(session_5m(DAY), session_5m(DAY, last_close=206.5, price=206.5), {})
        closes = {bar["ts"]: bar["close"] for bar in result["bars"]}
        self.assertEqual(closes[ts(DAY, 13, 25)], 206.0)

    def test_a_db_day_whose_prices_disagree_with_the_official_bar_is_replaced_by_yahoo(self) -> None:
        # 12/11 2408：09:00 重新部署漏掉開盤，資料庫 09:00 那根開 303、官方 306；Yahoo 跟官方一樣
        db = session_5m(DAY, first_open=303.0, price=306.0, last_close=306.0)
        yahoo = session_5m(DAY, first_open=306.0, price=306.0, last_close=306.0)
        result = self._run(db, yahoo, {DAY: {"open": 306.0, "high": 306.5, "low": 305.5, "close": 306.0}})
        first = [b for b in result["bars"] if b["ts"] == ts(DAY, 9, 0)][0]
        self.assertEqual(first["open"], 306.0)
        self.assertEqual(result["bootstrap"]["db_days_price_mismatch"], [DAY])

    def test_float32_noise_from_any_source_is_rounded(self) -> None:
        db = session_5m(DAY, price=85.4000015258789, first_open=85.4000015258789, last_close=85.4000015258789)
        result = self._run(db, [], {})
        self.assertEqual({bar["close"] for bar in result["bars"]}, {85.4})

    # ---- 2026-12-11 例行檢查（審查）：蓋過去的那天不能把收盤撮合的量蓋成 0；備援自己也錯就不蓋 ----

    def test_override_day_keeps_the_closing_auction_volume(self) -> None:
        # 2408 12/11 真實情況：資料庫 13:25 那根 1965 張（收盤撮合）；Yahoo 沒有 13:25～13:29，13:30 那分鐘量 0、只有收盤價
        db = session_5m(DAY, first_open=303.0, price=306.0, last_close=306.0)
        for bar in db:
            if bar["ts"] == ts(DAY, 9, 0):
                bar["volume"] = 879           # 重新部署漏掉開盤那幾分鐘，量也少
            if bar["ts"] == ts(DAY, 13, 25):
                bar.update(open=306.5, high=306.5, low=306.0, close=306.0, volume=1965)
        yahoo = [b for b in session_5m(DAY, first_open=306.0, price=306.0, last_close=306.0) if b["ts"] != ts(DAY, 13, 25)]
        for bar in yahoo:
            if bar["ts"] == ts(DAY, 9, 0):
                bar["volume"] = 2575
        yahoo.append({"ts": ts(DAY, 13, 30), "open": 306.0, "high": 306.0, "low": 306.0, "close": 306.0, "volume": 0})
        result = self._run(db, yahoo, {DAY: {"open": 306.0, "high": 306.5, "low": 305.5, "close": 306.0}})
        bars = {bar["ts"]: bar for bar in result["bars"]}
        self.assertEqual(result["bootstrap"]["db_days_price_mismatch"], [DAY])
        self.assertEqual((bars[ts(DAY, 9, 0)]["open"], bars[ts(DAY, 9, 0)]["volume"]), (306.0, 2575))   # 開盤用 Yahoo（量較多）
        close_bar = bars[ts(DAY, 13, 25)]
        self.assertEqual(close_bar["volume"], 1965)                                                       # 收盤撮合的量還在
        self.assertEqual((close_bar["open"], close_bar["high"], close_bar["close"]), (306.5, 306.5, 306.0))

    def test_yahoo_day_that_also_disagrees_with_official_does_not_replace_the_db(self) -> None:
        db = session_5m(DAY, first_open=303.0, price=306.0, last_close=306.0)     # 資料庫開盤錯
        yahoo = session_5m(DAY, first_open=306.0, price=306.0, last_close=305.0)  # Yahoo 開盤對、收盤錯
        result = self._run(db, yahoo, {DAY: {"open": 306.0, "high": 306.5, "low": 305.5, "close": 306.0}})
        bars = {bar["ts"]: bar for bar in result["bars"]}
        self.assertEqual(result["bootstrap"]["db_days_price_mismatch"], [])
        self.assertEqual(bars[ts(DAY, 9, 0)]["open"], 303.0)        # 不拿錯的換錯的：照舊只補資料庫沒有的
        self.assertEqual(bars[ts(DAY, 13, 25)]["close"], 306.0)


class StrictPriorityQuotaUnknownTests(unittest.TestCase):
    """2026-12-11 例行檢查（審查）：usage() 從沒成功過時，check_background 放行（量不到剩多少就當夠）。
    收盤後校正新加的那幾百檔用 interactive_strict：量不到剩餘額度就直接走備援，不打永豐。"""

    class UsageFailsApi:
        def __init__(self) -> None:
            self.kbars_calls = 0

        def usage(self):
            raise RuntimeError("usage endpoint down")

        def kbars(self, **kwargs):
            self.kbars_calls += 1
            return {"ts": [], "Open": [], "High": [], "Low": [], "Close": [], "Volume": []}

    def setUp(self) -> None:
        module.clear_stock_history_cache()
        self.patches = [
            patch.object(module, "history_quota", HistoryQuotaGate()),
            patch.object(module, "INTERACTIVE_RESERVE_BYTES", 100_000_000),
            patch.object(module, "stock_market", lambda code: "TSE"),
            patch.object(module, "load_stock_bars_5m_on", lambda code, trade_date: []),
            patch.object(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: []),
            patch.object(module, "load_official_daily_prices", lambda code, start, end: {}),
            patch.object(module, "fetch_minute_bars_chain", lambda *a, **k: (session_5m(DAY), "yahoo")),
        ]
        for p in self.patches:
            p.start()
        self.hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        module.clear_stock_history_cache()

    def _service(self, api):
        return SimpleNamespace(api=api, state=SimpleNamespace(logged_in=True),
                               ensure_stock_subscriptions=lambda codes: {"requested": list(codes), "failed": {}},
                               _resolve_stock_contract=lambda code: object())

    def test_strict_priority_goes_to_fallback_when_usage_is_unknown(self) -> None:
        api = self.UsageFailsApi()
        result = module.get_stock_history_bars_5m("2330", calendar_days=3, service=self._service(api), hub=self.hub,
                                                  now_ms=NOW_MS, priority=module.PRIORITY_INTERACTIVE_STRICT)
        self.assertEqual(api.kbars_calls, 0)
        self.assertEqual(result["bootstrap"]["history_source"], "yahoo")
        self.assertEqual(result["bar_count"], 54)

    def test_plain_interactive_is_unchanged_when_usage_is_unknown(self) -> None:
        api = self.UsageFailsApi()
        module.get_stock_history_bars_5m("2330", calendar_days=3, service=self._service(api), hub=self.hub, now_ms=NOW_MS)
        self.assertEqual(api.kbars_calls, 1)   # 開圖等原本的行為不變（只有收盤後校正新加的檔用 strict）

    def test_strict_priority_uses_shioaji_when_usage_is_known_and_above_the_reserve(self) -> None:
        class RichApi(self.UsageFailsApi):
            def usage(self):
                return {"limit_bytes": 500_000_000, "remaining_bytes": 400_000_000}

        api = RichApi()
        module.get_stock_history_bars_5m("2330", calendar_days=3, service=self._service(api), hub=self.hub,
                                         now_ms=NOW_MS, priority=module.PRIORITY_INTERACTIVE_STRICT)
        self.assertEqual(api.kbars_calls, 1)


class OneMinuteCloseMatchTests(unittest.TestCase):
    """1 分K 每天停在 13:24／13:29、沒有 13:30 收盤撮合那根（2374 最後收 51.9，官方 51.5）。"""

    def setUp(self) -> None:
        module.clear_stock_history_cache()

    def tearDown(self) -> None:
        module.clear_stock_history_cache()

    def test_live_hub_close_match_minute_is_kept(self) -> None:
        live_1m = [
            {"ts": ts(TODAY, 13, 24), "open": 51.9, "high": 51.9, "low": 51.9, "close": 51.9, "volume": 3, "tick_count": 1},
            {"ts": ts(TODAY, 13, 30), "open": 51.5, "high": 51.5, "low": 51.5, "close": 51.5, "volume": 900, "tick_count": 1},
            {"ts": ts(TODAY, 14, 0), "open": 51.5, "high": 51.5, "low": 51.5, "close": 51.5, "volume": 50, "tick_count": 1},
        ]
        hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: live_1m)
        service = SimpleNamespace(api=None, state=SimpleNamespace(logged_in=False),
                                  ensure_stock_subscriptions=lambda codes: {})
        with patch.object(module, "fetch_minute_bars_chain", lambda *a, **k: ([], None)):
            result = module.get_stock_history_bars_1m("2374", calendar_days=3, service=service, hub=hub,
                                                      now_ms=int(datetime(2026, 12, 11, 13, 40, tzinfo=TW).timestamp() * 1000))
        self.assertEqual([b["ts"] for b in result["bars"]], [ts(TODAY, 13, 24), ts(TODAY, 13, 30)])   # 14:00 盤後定價照舊不收
        self.assertEqual(result["bars"][-1]["close"], 51.5)

    def test_shioaji_kbar_labelled_1331_is_the_close_match_and_folds_into_the_1325_bar(self) -> None:
        # Shioaji kbars 的 ts 是收棒時間：13:31 那根＝13:30 起始那分鐘（收盤撮合）。原本被 normalize 丟掉。
        class GoodApi:
            def usage(self):
                return {"limit_bytes": 500_000_000, "remaining_bytes": 400_000_000}

            def kbars(self, *, contract, start, end):
                stamps = [datetime(2026, 12, 10, 13, 25, tzinfo=TW), datetime(2026, 12, 10, 13, 31, tzinfo=TW)]
                return {"ts": stamps, "Open": [2020.0, 2010.0], "High": [2020.0, 2010.0], "Low": [2015.0, 2010.0],
                        "Close": [2020.0, 2010.0], "Volume": [50, 748]}

        service = SimpleNamespace(api=GoodApi(), state=SimpleNamespace(logged_in=True),
                                  ensure_stock_subscriptions=lambda codes: {}, _resolve_stock_contract=lambda code: object())
        hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])
        with (
            patch.object(module, "history_quota", HistoryQuotaGate()),
            patch.object(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: []),
            patch.object(module, "load_stock_bars_5m_on", lambda code, trade_date: []),
        ):
            five = module.get_stock_history_bars_5m("2330", calendar_days=3, service=service, hub=hub, now_ms=NOW_MS)
            one = module.get_stock_history_bars_1m("2330", calendar_days=3, service=service, hub=hub, now_ms=NOW_MS)
        self.assertEqual([(b["ts"], b["close"]) for b in five["bars"]], [(ts(DAY, 13, 20), 2020.0), (ts(DAY, 13, 25), 2010.0)])
        self.assertEqual(one["bars"][-1]["ts"], ts(DAY, 13, 30))


if __name__ == "__main__":
    unittest.main()
