"""股期近月報價（永豐 Snapshot）：2026-12-03 自選股放股期近月。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import stock_futures_snapshots as module


class FakeApi:
    def __init__(self, snaps):
        self._snaps = snaps
        self.calls = []

    def snapshots(self, contracts):
        self.calls.append([c.code for c in contracts])
        return [self._snaps[c.target_code] for c in contracts if c.target_code in self._snaps]


def snap(code, close, change, volume, o, h, l):
    return SimpleNamespace(code=code, close=close, change_price=change, change_rate=None, total_volume=volume, open=o, high=h, low=l, ts=None)


class StockFuturesSnapshotsTests(unittest.TestCase):
    def setUp(self) -> None:
        module._contracts.clear()
        module._cache.clear()

    def test_quotes_by_product_code_with_ohlc(self) -> None:
        contracts = {"PJFR1": SimpleNamespace(code="PJFR1", target_code="PJFL6"), "QFFR1": SimpleNamespace(code="QFFR1", target_code="QFFL6")}
        api = FakeApi({"PJFL6": snap("PJFL6", 4600, 410, 321, 4230, 4600, 4230), "QFFL6": snap("QFFL6", 2296, -23, 4271, 2300, 2313, 2285)})
        looked = []

        def lookup(_api, code):
            looked.append(code)
            return contracts.get(code)

        out = module.compute_snapshots(api, ["pjf", "QFF", "ZZF", "bad", "2330"], lookup=lookup)
        self.assertEqual(out["requested"], 3)                     # 2330、bad 格式不對直接丟掉
        self.assertEqual(out["resolved"], 2)                      # ZZF 找不到合約
        self.assertEqual(sorted(out["quotes"]), ["PJF", "QFF"])
        pj = out["quotes"]["PJF"]
        self.assertEqual((pj["price"], pj["change"], pj["reference"], pj["volume"], pj["open"], pj["high"], pj["low"], pj["futuresCode"]),
                         (4600, 410, 4190, 321, 4230, 4600, 4230, "PJFL6"))
        self.assertAlmostEqual(out["quotes"]["QFF"]["changePct"], -0.992, places=3)
        self.assertEqual(api.calls, [["PJFR1", "QFFR1"]])         # 一批一次
        self.assertEqual(sorted(looked), ["PJFR1", "QFFR1", "ZZFR1"])
        module.compute_snapshots(api, ["PJF", "ZZF"], lookup=lookup)   # 找到的合約半小時內不重查；找不到的下次再找
        self.assertEqual(sorted(looked), ["PJFR1", "QFFR1", "ZZFR1", "ZZFR1"])

    def test_all_chunks_failing_raises(self) -> None:
        class Broken:
            def snapshots(self, contracts):
                raise RuntimeError("down")

        with self.assertRaises(RuntimeError):
            module.compute_snapshots(Broken(), ["PJF"], lookup=lambda _a, c: SimpleNamespace(code=c, target_code=c))

    def test_needs_valid_codes(self) -> None:
        with self.assertRaises(ValueError):
            module.get_sf_snapshots(["2330", ""])


if __name__ == "__main__":
    unittest.main()
