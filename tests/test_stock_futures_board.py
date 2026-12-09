"""股票期貨價格板（首頁股票期貨排名(155) 用）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import database
import stock_futures_board as module


class FakeFutures:
    def __init__(self, tx):
        self.TXF = SimpleNamespace(TXFR1=tx)


class FakeApi:
    def __init__(self, snaps, tx=None):
        self._snaps = snaps
        self.calls = []
        self.Contracts = SimpleNamespace(Futures=FakeFutures(tx))

    def snapshots(self, contracts):
        self.calls.append([c.code for c in contracts])
        return [self._snaps[c.code] for c in contracts if c.code in self._snaps]


def contract(code, target):
    return SimpleNamespace(code=code, target_code=target)


class StockFuturesBoardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        module._contracts.clear()
        module._contract_failures.clear()
        module._cache.update({"at": 0.0, "value": None})
        module._tx_day.update({"quote": None, "loaded": False})
        module._sf_day.update({"date": None, "quotes": {}, "loaded": False, "savedAt": float("-inf")})

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_snapshot_prices_and_tx(self) -> None:
        contracts = {"2330": contract("CDFR1", "CDFK6"), "2317": contract("DHFR1", "DHFK6")}
        tx = contract("TXFR1", "TXFK6")
        snaps = {
            "CDFR1": SimpleNamespace(code="CDFR1", close=1515.0, change_price=15.0, change_rate=1.0, total_volume=1200, ts=1792119000000000000),
            "DHFR1": SimpleNamespace(code="DHFR1", close=200.0, change_price=-4.0, change_rate=None, total_volume=50, ts=0),
            "TXFR1": SimpleNamespace(code="TXFR1", close=23000.0, change_price=-230.0, change_rate=-0.99, total_volume=1, ts=0),
        }
        api = FakeApi(snaps, tx=tx)

        def resolver(_api, code, _mode):
            if code not in contracts:
                raise ValueError("無股期")
            return contracts[code]

        out = module.compute_board(api, ["2330", "2317", "1101"], resolver=resolver, now=1000.0)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["requested"], 3)
        self.assertEqual(out["resolved"], 2)
        self.assertEqual(out["quotes"]["2330"]["changePct"], 1.0)
        self.assertEqual(out["quotes"]["2330"]["futuresCode"], "CDFK6")
        self.assertAlmostEqual(out["quotes"]["2317"]["changePct"], -1.961, places=3)   # 沒給漲跌幅就用參考價算
        self.assertEqual(out["tx"]["changePct"], -0.99)
        self.assertNotIn("1101", out["quotes"])
        self.assertEqual(len(api.calls), 1)                                            # 一批抓完

    def test_missing_snapshot_falls_back_to_product_r1(self) -> None:
        # 2026-12-09：華通等幾檔 futures_by_underlying 給的合約抓不到 Snapshot，用商品代號 FTFR1 補抓
        contracts = {"2313": contract("FT1R1", "FT1L6"), "2330": contract("CDFR1", "CDFL6"), "3714": contract("QB1R1", "QB1L6")}
        snaps = {
            "CDFR1": SimpleNamespace(code="CDFR1", close=1515.0, change_price=15.0, change_rate=1.0, total_volume=1200, ts=0),
            "FTFL6": SimpleNamespace(code="FTFL6", close=214.0, change_price=-9.5, change_rate=-4.25, total_volume=3434, ts=0),
        }

        class Api(FakeApi):
            def snapshots(self, contracts):
                self.calls.append([c.code for c in contracts])
                return [self._snaps[k] for c in contracts for k in (c.code, c.target_code) if k in self._snaps][:len(contracts)]

        api = Api(snaps)
        looked = []

        def lookup(_api, code):
            looked.append(code)
            return {"FTFR1": contract("FTFR1", "FTFL6")}.get(code)

        out = module.compute_board(api, ["2313", "2330", "3714"], resolver=lambda a, c, m: contracts[c], lookup=lookup, now=1000.0)
        self.assertEqual(out["quotes"]["2313"]["changePct"], -4.25)
        self.assertEqual(out["quotes"]["2313"]["futuresCode"], "FTFL6")
        self.assertEqual(out["quotes"]["2330"]["changePct"], 1.0)
        self.assertNotIn("3714", out["quotes"])                     # 兩條路都抓不到
        self.assertEqual(out["noQuote"], {"3714": "QB1R1"})
        self.assertIn("FTFR1", looked)
        self.assertNotIn("CDFR1", looked)                           # 有報價的不用補抓

    def test_close_grab_schedule(self) -> None:
        from datetime import datetime
        tz = module.TW_TZ
        at = lambda h, m: datetime(2026, 12, 9, h, m, tzinfo=tz)
        self.assertIsNone(module._due_grab(at(13, 45), set()))                       # 還沒收完
        self.assertEqual(module._due_grab(at(13, 46), set()), "2026-12-09 13:46")
        self.assertIsNone(module._due_grab(at(13, 47), {"2026-12-09 13:46"}))         # 抓過了，下一次 13:52
        self.assertEqual(module._due_grab(at(14, 0), {"2026-12-09 13:46"}), "2026-12-09 13:52")
        self.assertIsNone(module._due_grab(at(15, 0), set()))                         # 15:00 夜盤開始就不抓（會抓到夜盤的）
        self.assertEqual(module._due_grab(at(14, 57), {"2026-12-08 14:56", "2026-12-09 13:46", "2026-12-09 13:52", "2026-12-09 14:30"}), "2026-12-09 14:56")

    def test_contract_cache_and_failure_backoff(self) -> None:
        calls = []

        def resolver(_api, code, _mode):
            calls.append(code)
            if code == "9999":
                raise ValueError("無股期")
            return contract(code + "R1", code + "K6")

        api = FakeApi({})
        module.compute_board(api, ["2330", "9999"], resolver=resolver, now=1000.0)
        module.compute_board(api, ["2330", "9999"], resolver=resolver, now=1100.0)
        self.assertEqual(calls, ["2330", "9999"])                                       # 近月合約、找不到的都先記住
        module.compute_board(api, ["2330", "9999"], resolver=resolver, now=1000.0 + module.CONTRACT_RECHECK_SECONDS + 1)
        self.assertEqual(calls, ["2330", "9999", "2330", "9999"])

    def test_all_snapshots_fail_raises(self) -> None:
        class BadApi(FakeApi):
            def snapshots(self, contracts):
                raise RuntimeError("down")

        with self.assertRaises(RuntimeError):
            module.compute_board(BadApi({}), ["2330"], resolver=lambda a, c, m: contract("CDFR1", "CDFK6"), now=1.0)

    def test_underlyings_only_ranked_groups_with_futures(self) -> None:
        groups = {"半導體": [("2330", "台積電"), ("1101", "台泥")], "金融股": [("2886", "兆豐金")], "股期標的": [("2454", "聯發科")]}
        with patch("stock_groups.STOCK_GROUPS", groups), patch("stock_trading_eligibility.has_stock_futures", lambda c: c in {"2330", "2886", "2454"}):
            self.assertEqual(module.board_underlyings(), ["2330"])

    def test_snapshot_time_is_local_and_tx_uses_day_close_after_hours(self) -> None:
        local_ns = lambda h, m: int((__import__("datetime").datetime(2026, 10, 16, h, m, tzinfo=__import__("datetime").timezone.utc)).timestamp() * 1e9)  # noqa: E731
        tx = contract("TXFR1", "TXFK6")
        day = {"TXFR1": SimpleNamespace(code="TXFR1", close=47284.0, change_price=800.0, change_rate=1.72, total_volume=1, ts=local_ns(13, 44))}
        out = module.compute_board(FakeApi(day, tx=tx), [], resolver=lambda *a: None, now=1.0)
        self.assertEqual(out["tx"]["time"], "2026-10-16T13:44:00+08:00")   # 不多加 8 小時
        self.assertEqual(out["tx"]["session"], "day")
        night = {"TXFR1": SimpleNamespace(code="TXFR1", close=46793.0, change_price=-491.0, change_rate=-1.04, total_volume=1, ts=local_ns(22, 5))}
        out = module.compute_board(FakeApi(night, tx=tx), [], resolver=lambda *a: None, now=2.0)
        self.assertEqual(out["tx"]["changePct"], 1.72)                       # 收盤後空方線用白天盤收盤
        self.assertEqual(out["tx"]["session"], "day-close")
        module._tx_day.update({"quote": None, "loaded": False})              # 晚上重新部署：記憶體清空
        out = module.compute_board(FakeApi(night, tx=tx), [], resolver=lambda *a: None, now=3.0)
        self.assertEqual((out["tx"]["changePct"], out["tx"]["session"]), (1.72, "day-close"))   # 從資料庫讀回白天盤收盤
        with database.get_connection() as connection:
            connection.execute("DELETE FROM stock_futures_board_meta")
        module._tx_day.update({"quote": None, "loaded": False})
        out = module.compute_board(FakeApi(night, tx=tx), [], resolver=lambda *a: None, now=4.0)
        self.assertEqual(out["tx"]["session"], "night")                      # 都沒記到白天盤就照樣給夜盤、標出來

    def test_stock_futures_keep_the_day_close_after_three_pm(self) -> None:
        """2026-12-08：下午 3 點以後有幾檔漲跌變成 0、有幾檔整個沒回——收盤後給白天盤收盤那筆（晚上重新部署也讀得回來）。"""
        from datetime import datetime as dt, timezone as tz
        local_ns = lambda d, h, m: int(dt(2026, 12, d, h, m, tzinfo=tz.utc).timestamp() * 1e9)   # noqa: E731
        at = lambda d, h, m: dt(2026, 12, d, h, m, tzinfo=module.TW_TZ).timestamp()            # noqa: E731
        contracts = {"2327": contract("LXFR1", "LXFL6"), "6442": contract("VRFR1", "VRFL6")}
        resolver = lambda _api, code, _mode: contracts[code]                                       # noqa: E731
        day = {"LXFR1": SimpleNamespace(code="LXFR1", close=357.5, change_price=-2.5, change_rate=-0.69, total_volume=6958, ts=local_ns(8, 13, 42)),
               "VRFR1": SimpleNamespace(code="VRFR1", close=995.0, change_price=-5.0, change_rate=-0.5, total_volume=80, ts=local_ns(8, 13, 44))}
        out = module.compute_board(FakeApi(day), ["2327", "6442"], resolver=resolver, now=at(8, 13, 46))
        self.assertEqual(out["quotes"]["2327"]["changePct"], -0.69)
        evening = {"LXFR1": SimpleNamespace(code="LXFR1", close=357.5, change_price=0.0, change_rate=0.0, total_volume=6958, ts=local_ns(8, 13, 42)),
                   "VRFR1": SimpleNamespace(code="VRFR1", close=0.0, change_price=0.0, change_rate=0.0, total_volume=0, ts=local_ns(8, 13, 44))}
        out = module.compute_board(FakeApi(evening), ["2327", "6442"], resolver=resolver, now=at(8, 19, 56))
        self.assertEqual((out["quotes"]["2327"]["changePct"], out["quotes"]["2327"]["session"]), (-0.69, "day-close"))
        self.assertEqual(out["quotes"]["6442"]["changePct"], -0.5)                         # 晚上整個沒回的也補回來
        self.assertEqual(out["count"], 2)
        module._sf_day.update({"date": None, "quotes": {}, "loaded": False})              # 晚上重新部署：記憶體清空
        out = module.compute_board(FakeApi(evening), ["2327", "6442"], resolver=resolver, now=at(8, 20, 30))
        self.assertEqual(out["quotes"]["6442"]["changePct"], -0.5)                         # 從資料庫讀回白天盤收盤
        nxt = {"LXFR1": SimpleNamespace(code="LXFR1", close=360.0, change_price=2.5, change_rate=0.7, total_volume=10, ts=local_ns(9, 8, 50)),
               "VRFR1": SimpleNamespace(code="VRFR1", close=1000.0, change_price=5.0, change_rate=0.5, total_volume=3, ts=local_ns(9, 8, 50))}
        out = module.compute_board(FakeApi(nxt), ["2327", "6442"], resolver=resolver, now=at(9, 8, 51))
        self.assertEqual((out["quotes"]["2327"]["changePct"], out["quotes"]["2327"]["session"]), (0.7, "day"))   # 隔天開盤照新的

    def test_endpoint_returns_503_on_error(self) -> None:
        from fastapi.testclient import TestClient

        import persistent_app

        with patch.object(module, "get_stock_futures_board", side_effect=RuntimeError("股期共享連線還沒準備好")):
            resp = TestClient(persistent_app.app).get("/api/hub/stock-futures-board")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["status"], "error")


class SnapshotApiTests(unittest.TestCase):
    def test_snapshot_api_works_when_stock_futures_subscriptions_disabled(self) -> None:
        # 正式環境關掉股期即時訂閱（名額留給現貨逐筆），Snapshot 不訂閱，照樣要拿得到共享連線
        import stock_futures_service as sfs

        service = sfs.StockFuturesQuoteService(api_factory=lambda: object())
        service._stock_futures_enabled = False
        pool_api = object()
        service._pools = [SimpleNamespace(healthy=False, api=object()), SimpleNamespace(healthy=True, api=pool_api)]
        with patch.object(service, "_ensure_pools", lambda: None):
            self.assertIs(service.snapshot_api(), pool_api)
            service._pools = [SimpleNamespace(healthy=False, api=object())]
            with self.assertRaises(RuntimeError):
                service.snapshot_api()


if __name__ == "__main__":
    unittest.main()
