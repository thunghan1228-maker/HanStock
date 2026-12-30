"""ETF 專區的名單：哪些代號算、類型、漲跌（除息、分割換算）、量、排序、沒成交的照列。"""

from __future__ import annotations

import unittest

import chips_daily
import etf_list as el
from database import get_connection
from tests.test_flip_live import _bars, _dividend, _flat, _insert
from tests.test_pick_conds import DAY, WEEKDAYS, DbCase


class CodeTests(unittest.TestCase):
    def test_which_codes_are_etfs(self):
        for code in ("0050", "00878", "006208", "00679B", "00631L", "00403A", "00636K"):
            self.assertTrue(el.is_etf(code), code)
        for code in ("2330", "020011", "009", "00", "0050X", "00679BB", "030001", "9105", "00-12", "0o50", "00878\n"):
            self.assertFalse(el.is_etf(code), code)

    def test_kinds(self):
        want = {"0050": "股票型", "006208": "股票型", "00403A": "主動式", "00679B": "債券", "00687C": "債券", "00982D": "債券", "00631L": "槓桿", "00632R": "反向",
                "00635U": "期貨商品", "00981T": "平衡型", "00636K": "外幣", "00999X": "其他"}
        self.assertEqual({c: el.kind_of(c) for c in want}, want)


class ListTests(DbCase):
    def setUp(self):
        super().setUp()
        el._kept.clear()

    def _rows(self, day=DAY):
        out = el.payload(day)
        return out, {r[0]: dict(zip(out["fields"], r)) for r in out["rows"]}

    def test_rows(self):
        last = (100.0, 103.0, 99.0, 102.0, 5000)
        _insert(_bars("0091", _flat(29) + [last], end=DAY) + _bars("00911", _flat(29) + [(50.0, 51.0, 49.0, 49.0, 40000)], end=DAY)
                + _bars("00912B", _flat(8), end=DAY) + _bars("00913L", _flat(30), end=WEEKDAYS[2]) + _bars("00914", _flat(30), end="2026-11-30") + _bars("9101", _flat(30), end=DAY))
        _dividend("00911", DAY, 0.5)
        with get_connection() as connection:
            connection.executemany("INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, ?, '')",
                                   [("0091", "測試S&amp;P", "TSE"), ("00912B", "00912B", "OTC")])
        chips_daily.save_institutional(DAY, "TSE", [{"code": "0091", "foreign": 3000, "trust": -2000, "dealer": 5000, "total": 6000}], "x")
        out, rows = self._rows()
        self.assertEqual((out["status"], out["date"], out["instDate"], [r[0] for r in out["rows"]]), ("ok", DAY, DAY, ["00911", "00912B", "0091", "00913L"]))      # 成交值大到小；太久沒成交的、一般股票不列
        self.assertEqual(rows["0091"], {"code": "0091", "name": "測試S&P", "mkt": "市", "kind": "股票型", "close": 102.0, "chg": 2.0, "pct": 2.0, "vol": 5000, "v20": 9750, "vr": 0.5,
                                        "value": 5.1, "foreign": rows["0091"]["foreign"], "trust": rows["0091"]["trust"], "dealer": rows["0091"]["dealer"]})
        self.assertGreater(rows["0091"]["foreign"], 0)
        self.assertLess(rows["0091"]["trust"], 0)
        self.assertEqual((rows["00911"]["chg"], rows["00911"]["pct"], rows["00911"]["foreign"]), (-1.0, -2.0, None))      # 那天換算過：參考價 50
        self.assertEqual((rows["00912B"]["name"], rows["00912B"]["mkt"], rows["00912B"]["kind"], rows["00912B"]["v20"]), ("", "櫃", "債券", None))
        self.assertEqual((rows["00913L"]["vol"], rows["00913L"]["value"], rows["00913L"]["pct"], rows["00913L"]["close"], rows["00913L"]["vr"]), (0, 0.0, None, 100.0, None))      # 那天沒成交：照列

    def test_an_earlier_day_and_a_day_that_is_too_old(self):
        _insert(_bars("0091", _flat(29) + [(100.0, 103.0, 99.0, 102.0, 5000)], end=DAY))
        out, rows = self._rows(WEEKDAYS[1])
        self.assertEqual((out["date"], out["prev"], rows["0091"]["close"], rows["0091"]["vol"]), (WEEKDAYS[1], WEEKDAYS[2], 100.0, 10000))
        self.assertEqual(el.payload(WEEKDAYS[12])["status"], "none")


if __name__ == "__main__":
    unittest.main()
