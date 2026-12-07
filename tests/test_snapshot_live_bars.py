"""全市場盤中K棒（永豐 Snapshot）：2026-12-07 第一次正式的 13:10 預告，證交所只問得到 188 檔，預告沒算成。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import snapshot_live_bars as module


def ts(text: str) -> int:
    """Snapshot.ts：台灣當地時間當成 UTC 的奈秒（stock_futures_board._snap_dt 同一個慣例）。"""
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp() * 1_000_000_000)


def snap(code: str, *, o: float, h: float, l: float, c: float, change: float | None, volume: float, at: str = "2026-12-07T13:10:05") -> SimpleNamespace:
    return SimpleNamespace(code=code, open=o, high=h, low=l, close=c, change_price=change, total_volume=volume, ts=ts(at))


class Stocks:
    def __init__(self, known: set[str]) -> None:
        self.known = known

    def __getitem__(self, code: str):
        if code not in self.known:
            raise KeyError(code)
        return SimpleNamespace(code=code)


class FakeApi:
    def __init__(self, snaps: dict[str, SimpleNamespace], *, contracts: set[str] | None = None, broken: set[int] = frozenset()) -> None:
        self.snaps = snaps
        self.Contracts = SimpleNamespace(Stocks=Stocks(set(snaps) if contracts is None else contracts))
        self.broken = broken
        self.calls: list[list[str]] = []

    def snapshots(self, contracts):
        self.calls.append([c.code for c in contracts])
        if len(self.calls) in self.broken:
            raise TimeoutError("snapshot timeout")
        return [self.snaps[c.code] for c in contracts if c.code in self.snaps]


UNIVERSE = {code: {"market": "TSE", "name": code} for code in ("1101", "2330", "6488")}


class FetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pause = patch.object(module, "PAUSE_SECONDS", 0)
        self.pause.start()

    def tearDown(self) -> None:
        self.pause.stop()

    def test_each_snapshot_becomes_todays_bar_so_far(self) -> None:
        api = FakeApi({
            "2330": snap("2330", o=1500, h=1520, l=1490, c=1510, change=15, volume=23456),
            "6488": snap("6488", o=400, h=410, l=395, c=398, change=-2.5, volume=3210, at="2026-12-07T13:09:58"),
        })
        bars, unanswered = module.fetch({"2330": UNIVERSE["2330"], "6488": UNIVERSE["6488"]}, api=api)
        self.assertEqual(bars["2330"], {"date": "2026-12-07", "time": "13:10:05", "open": 1500.0, "high": 1520.0, "low": 1490.0, "close": 1510.0,
                                        "volume": 23456.0, "prevClose": 1495.0, "via": "shioaji"})   # 量是張（跟證交所 MIS 一樣）；昨收＝現價－漲跌
        self.assertEqual((bars["6488"]["time"], bars["6488"]["prevClose"]), ("13:09:58", 400.5))
        self.assertEqual(unanswered, set())

    def test_a_stock_that_has_not_traded_today_is_answered_but_gets_no_bar(self) -> None:
        # 今天還沒成交過（開盤價 0）＝問到了、只是沒有今天的K棒：不要再拿去問證交所（證交所也沒有）
        api = FakeApi({"1101": snap("1101", o=0, h=0, l=0, c=24.7, change=0, volume=0), "2330": snap("2330", o=1500, h=1520, l=1490, c=1510, change=15, volume=1)})
        bars, unanswered = module.fetch(UNIVERSE, api=api)
        self.assertEqual(sorted(bars), ["2330"])
        self.assertEqual(unanswered, {"6488"})                    # 6488 這次沒回快照（合約有）＝沒問到

    def test_a_snapshot_from_an_earlier_day_keeps_its_own_date(self) -> None:
        # 停牌或今天還沒成交、快照停在上一個交易日：日期照快照的，呼叫端再挑今天的
        api = FakeApi({"2330": snap("2330", o=1500, h=1520, l=1490, c=1510, change=15, volume=9, at="2026-12-04T13:30:00")})
        bars, _ = module.fetch({"2330": UNIVERSE["2330"]}, api=api)
        self.assertEqual(bars["2330"]["date"], "2026-12-04")

    def test_codes_without_a_contract_or_in_a_failed_batch_are_left_for_the_other_source(self) -> None:
        snaps = {code: snap(code, o=10, h=11, l=9, c=10, change=0, volume=5) for code in ("1101", "2330", "6488")}
        api = FakeApi(snaps, contracts={"1101", "2330", "6488"}, broken={2})
        with patch.object(module, "BATCH", 2):
            bars, unanswered = module.fetch({**UNIVERSE, "9999": {"market": "OTC", "name": "x"}}, api=api)
        self.assertEqual(api.calls, [["1101", "2330"], ["6488"]])   # 一批 BATCH 檔，照代號排
        self.assertEqual(sorted(bars), ["1101", "2330"])
        self.assertEqual(unanswered, {"6488", "9999"})              # 第二批出錯、9999 找不到合約

    def test_the_close_stays_inside_the_days_range(self) -> None:
        api = FakeApi({"2330": snap("2330", o=1500, h=1520, l=1490, c=1530, change=None, volume=7)})
        bars, _ = module.fetch({"2330": UNIVERSE["2330"]}, api=api)
        self.assertEqual((bars["2330"]["close"], bars["2330"]["prevClose"]), (1520.0, None))

    def test_a_snapshot_without_a_time_is_not_used(self) -> None:
        broken = snap("2330", o=1500, h=1520, l=1490, c=1510, change=15, volume=7)
        broken.ts = None
        bars, unanswered = module.fetch({"2330": UNIVERSE["2330"]}, api=FakeApi({"2330": broken}))
        self.assertEqual((bars, unanswered), ({}, set()))

    def test_without_an_api_it_uses_the_shared_snapshot_connection(self) -> None:
        api = FakeApi({"2330": snap("2330", o=1500, h=1520, l=1490, c=1510, change=15, volume=7)})
        service = SimpleNamespace(snapshot_api=lambda: api)
        with patch("stock_futures_service.get_stock_futures_quote_service", return_value=service):
            bars, _ = module.fetch({"2330": UNIVERSE["2330"]})
        self.assertEqual(sorted(bars), ["2330"])


if __name__ == "__main__":
    unittest.main()
