"""櫃買指數官方收盤（otc_index_official.py）：月查詢解析、換掉每天最後一根的收盤、問不到就照舊。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

import otc_index_official as official
import persistent_app

TW = timezone(timedelta(hours=8))
PAYLOAD = {"stat": "ok", "tables": [{"title": "櫃買指數(月查詢)", "fields": ["日期", "開市", "最高", "最低", "收市", "漲/跌"], "data": [
    ["2026/11/30", "101.00", "104.00", "99.00", "1,102.50", "1.00"],
    ["115/12/01", "101.00", "104.00", "99.00", "100.50", "-2.00"],
    ["2026/12/02", "", "", "", "", ""],
    ["合計", "", "", "", "3", ""],
]}]}


def ms(day: str, hour: int, minute: int) -> int:
    return int(datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=TW).timestamp() * 1000)


def bar(day: str, hour: int, minute: int, close: float, **extra) -> dict:
    return {"ts": ms(day, hour, minute), "open": close, "high": close, "low": close, "close": close, "volume": 7, "tick_count": 1, **extra}


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=TW)


class Clean(unittest.TestCase):
    def setUp(self) -> None:
        for store in (official._closes, official._asked):
            saved = dict(store)
            store.clear()
            self.addCleanup(lambda store=store, saved=saved: (store.clear(), store.update(saved)))
        official._thread = None


class ParseTests(Clean):
    def test_month_table(self) -> None:
        self.assertEqual(official.parse_month(PAYLOAD), {"2026-11-30": 1102.5, "2026-12-01": 100.5})   # 西元、民國都認；空白、合計列不算

    def test_field_order_and_bad_payload(self) -> None:
        swapped = {"tables": [{"fields": ["收市", "日期"], "data": [["100.5", "2026/12/01"]]}]}
        self.assertEqual(official.parse_month(swapped), {"2026-12-01": 100.5})
        for bad in (None, [], {}, {"tables": None}, {"tables": [{"fields": ["日期"], "data": [["2026/12/01"]]}]}, {"tables": [{"fields": ["日期", "收市"], "data": []}]}):
            self.assertEqual(official.parse_month(bad), {})

    def test_refresh_keeps_going_when_one_month_fails(self) -> None:
        def fetcher(url: str):
            if "2026/11/01" in url:
                raise OSError("timeout")
            return PAYLOAD
        self.assertEqual(official.refresh(["2026-11", "2026-12"], fetcher), 2)
        self.assertEqual(official.close_of("2026-12-01", at("2026-12-02T09:30:00")), 100.5)


class WithOfficialCloseTests(Clean):
    def setUp(self) -> None:
        super().setUp()
        official._closes.update({"2026-12-01": 100.5, "2026-12-02": 103.0, "2026-12-03": 150.0})
        quiet = patch("otc_index_official.ensure", return_value=[])
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_replaces_only_the_last_bar_of_each_day(self) -> None:
        bars = [bar("2026-12-01", 13, 20, 101.0), bar("2026-12-01", 13, 25, 101.0), bar("2026-12-02", 13, 25, 102.0), bar("2026-12-04", 9, 0, 104.0)]
        before = [dict(b) for b in bars]
        out = official.with_official_close(bars, at("2026-12-04T09:10:00"))
        self.assertEqual([b["close"] for b in out], [101.0, 100.5, 103.0, 104.0])
        self.assertEqual((out[1]["high"], out[1]["low"], out[1]["open"], out[1]["volume"]), (101.0, 100.5, 101.0, 7))
        self.assertEqual((out[2]["high"], out[2]["low"]), (103.0, 102.0))
        self.assertEqual(bars, before)                      # Hub 那份不能被改到

    def test_one_minute_bars(self) -> None:
        out = official.with_official_close([bar("2026-12-01", 13, 28, 101.0), bar("2026-12-01", 13, 29, 101.0)], at("2026-12-02T09:00:00"))
        self.assertEqual([b["close"] for b in out], [101.0, 100.5])

    def test_leaves_odd_days_alone(self) -> None:
        now = at("2026-12-07T09:00:00")
        self.assertEqual(official.with_official_close([bar("2026-12-01", 11, 0, 101.0)], now)[0]["close"], 101.0)   # 斷線，沒收到尾盤
        self.assertEqual(official.with_official_close([bar("2026-12-03", 13, 25, 101.0)], now)[0]["close"], 101.0)  # 差太多，不採用
        self.assertEqual(official.with_official_close([bar("2026-12-04", 13, 25, 101.0)], now)[0]["close"], 101.0)  # 官方還沒有
        self.assertEqual(official.with_official_close([], now), [])

    def test_today_only_after_the_close(self) -> None:
        bars = [bar("2026-12-02", 13, 25, 102.0)]
        self.assertEqual(official.with_official_close(bars, at("2026-12-02T13:28:00"))[0]["close"], 102.0)
        self.assertEqual(official.with_official_close(bars, at("2026-12-02T13:31:00"))[0]["close"], 103.0)


class EnsureTests(Clean):
    def run_ensure(self, days, now: str):
        with patch("otc_index_official.threading.Thread") as thread:
            thread.return_value.is_alive.return_value = False
            return official.ensure(days, at(now)), thread.call_count

    def test_asks_once_per_ten_minutes(self) -> None:
        official._closes["2026-12-01"] = 100.5
        self.assertEqual(self.run_ensure(["2026-12-01"], "2026-12-02T09:00:00"), ([], 0))                               # 都有了，不問
        self.assertEqual(self.run_ensure(["2026-12-01", "2026-12-02"], "2026-12-02T13:00:00"), ([], 0))                 # 今天還沒收盤，不問
        self.assertEqual(self.run_ensure(["2026-11-30", "2026-12-02"], "2026-12-02T13:40:00"), (["2026-11", "2026-12"], 1))
        self.assertEqual(self.run_ensure(["2026-11-30", "2026-12-02"], "2026-12-02T13:41:00"), ([], 0))                 # 10 分鐘內不重問
        official._asked["2026-12"] -= official.RETRY_SECONDS
        self.assertEqual(self.run_ensure(["2026-11-30", "2026-12-02"], "2026-12-02T13:51:00"), (["2026-12"], 1))


class EndpointTests(Clean):
    """最近兩天的收盤都用官方的：今天的價、昨收、漲跌幅、5 分 K 最後一根。"""

    def setUp(self) -> None:
        super().setUp()
        today = datetime.now(TW).date()
        self.d1, self.d2 = (today - timedelta(days=2)).isoformat(), (today - timedelta(days=1)).isoformat()
        rows = [bar(self.d1, 12 + (i + 30) // 60, (i + 30) % 60, 99.0) for i in range(0, 60, 5)] + [bar(self.d2, 12 + (i + 30) // 60, (i + 30) % 60, 101.0) for i in range(0, 60, 5)]

        class Hub:
            def get_bars_5m(self, include_current=True):
                return [dict(b) for b in rows]
            get_bars_1m = get_bars_5m

            def get_latest_quote(self):
                return None

            def get_status(self):
                return {}
        official._closes.update({self.d1: 100.0, self.d2: 102.0})
        for target, value in (("persistent_app.get_otc_index_hub", Hub()), ("persistent_app._should_hold_previous_ranking", True), ("otc_index_official.ensure", [])):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(persistent_app.app)

    def test_strength_uses_official_closes(self) -> None:
        data = self.client.get("/api/hub/index/otc/strength").json()
        self.assertEqual((data["price"], data["prevClose"], data["changePct"]), (102.0, 100.0, 2.0))

    def test_bars_end_on_the_official_close(self) -> None:
        for path in ("bars", "bars1m"):
            rows = self.client.get(f"/api/hub/index/otc/{path}").json()["bars"]
            self.assertEqual([r["close"] for r in rows if r["close"] not in (99.0, 101.0)], [100.0, 102.0])


if __name__ == "__main__":
    unittest.main()
