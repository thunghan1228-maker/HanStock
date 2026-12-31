"""選股頁「當沖率百大」「注意股」的原料：全市場當沖率、當天公布的注意股和第幾款（還沒公布的那個市場用前一個交易日）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
import daytrade_rank
import disposition_jail
import list_cache
import pick_extra as module

D1, D2, D3 = "2026-11-16", "2026-11-17", "2026-11-18"


def _dt(code: str, shares: int) -> dict:
    return {"code": code, "name": code, "shares": shares, "buy": 1, "sell": 1, "suspend": ""}


def _notice(code: str, day: str, market: str, info: str) -> dict:
    return {"code": code, "date": day, "market": market, "name": "測" + code, "clauses": disposition_jail.parse_clauses(info), "info": info, "close": 10.0}


class PickExtraTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        list_cache._entries.clear()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()
        list_cache._entries.clear()

    def _bars(self, rows) -> None:
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, 1, 1, 1, 1, ?)",
                                   [(c, f"{d}T00:00:00+00:00", v) for c, d, v in rows])

    def test_empty(self) -> None:
        out = module.payload()
        self.assertEqual((out["status"], out["date"], out["daytrade"], out["attention"]), ("ok", None, None, None))

    def test_ratio_of_every_stock(self) -> None:
        self._bars([("9601", D2, 1000), ("9602", D2, 400), ("9603", D2, 0), ("9601", D3, 2000), ("9602", D3, 800), ("9701", D3, 100)])
        daytrade_rank.save_daytrade(D2, "TSE", [_dt("9601", 500_000), _dt("9602", 100_000), _dt("9603", 5_000), _dt("00950", 900_000), _dt("9604", 7_000)], "t")
        daytrade_rank.save_daytrade(D2, "OTC", [_dt("9701", 1_000)], "t")
        got = module.payload()["daytrade"]
        self.assertEqual(got["date"], D2)
        # ETF 不列；那天沒有日K、成交量 0 的算不出比例，不列
        self.assertEqual({r[0]: r[1:] for r in got["rows"]}, {"9601": [500, 50.0, 1000], "9602": [100, 25.0, 400]})

    def test_wait_for_both_markets(self) -> None:
        self._bars([("9601", d, 1000) for d in (D2, D3)] + [("9701", d, 1000) for d in (D2, D3)])
        for day in (D2, D3):
            daytrade_rank.save_daytrade(day, "TSE", [_dt("9601", 300_000)], "t")
        daytrade_rank.save_daytrade(D2, "OTC", [_dt("9701", 400_000)], "t")
        self.assertEqual(module.payload()["daytrade"]["date"], D2)          # 上櫃還沒到：整份用兩邊都有的那天，不要只有上市的排行
        daytrade_rank.save_daytrade(D3, "OTC", [_dt("9701", 200_000)], "t")
        got = module.payload()["daytrade"]
        self.assertEqual((got["date"], {r[0]: r[2] for r in got["rows"]}), (D3, {"9601": 30.0, "9701": 20.0}))
        self.assertEqual(module.payload(D2)["daytrade"]["date"], D2)        # 前一天
        self.assertIsNone(module.payload(D1)["daytrade"])

    def test_attention_today_or_previous_day_by_market(self) -> None:
        disposition_jail.save_notices([
            _notice("9601", D2, "TSE", "最近六個營業日累積之漲幅達30%(第一款)；當日週轉率達16%(第四款)"), _notice("9701", D2, "OTC", "本益比異常(第十三款)"),
            _notice("9602", D3, "TSE", "當日週轉率達12%(第四款)")])
        got = module.payload()["attention"]
        self.assertEqual(got["markets"], {"TSE": D3, "OTC": D2})            # 上市今天公布了、上櫃還沒：上櫃用前一個交易日的
        self.assertEqual(got["date"], D3)
        self.assertEqual([[r[0], r[1], r[2]] for r in got["rows"]], [["9602", "TSE", [4]], ["9701", "OTC", [13]]])
        self.assertIn("第十三款", got["rows"][1][3])
        self.assertEqual((module.payload()["date"], module.payload(D2)["date"]), (D3, D2))   # date＝問的那一天：網頁認這個
        old = module.payload(D2)["attention"]
        self.assertEqual([r[0] for r in old["rows"]], ["9601", "9701"])
        self.assertEqual(old["rows"][0][2], [1, 4])

    def test_old_notices_are_not_used(self) -> None:
        disposition_jail.save_notices([_notice("9601", "2026-10-01", "TSE", "(第一款)"), _notice("9701", D3, "OTC", "(第二款)")])
        got = module.payload()["attention"]
        self.assertEqual(([r[0] for r in got["rows"]], got["markets"]), (["9701"], {"OTC": D3}))   # 隔太久的（資料斷了）不拿來充數

    def test_new_data_shows_up(self) -> None:
        disposition_jail.save_notices([_notice("9601", D2, "TSE", "(第一款)")])
        self.assertEqual([r[0] for r in module.payload()["attention"]["rows"]], ["9601"])
        disposition_jail.save_notices([_notice("9602", D3, "TSE", "(第二款)")])
        self.assertEqual([r[0] for r in module.payload()["attention"]["rows"]], ["9602"])


class RouteTests(unittest.TestCase):
    def test_route(self) -> None:
        import persistent_app

        self.assertIn("/api/hub/pick-extra", {getattr(r, "path", "") for r in persistent_app.app.routes})


if __name__ == "__main__":
    unittest.main()
