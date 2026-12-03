"""週轉率排行：今天成交量 ÷ 已發行股數；盤中用 MIS 即時報價，抓不到或檔數太少用最近一個交易日的官方日K。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
import fundamentals_daily
import turnover_rank as module

TW = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 19, 10, 30, tzinfo=TW)   # 星期四、盤中


class TurnoverRankTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._cache.update({"at": None, "payload": None})
        module._live_memo.update({"date": None, "quotes": {}})
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, ?, ?)",
                                   [("2368", "金像電", "TSE", "x"), ("6182", "合晶", "OTC", "x"), ("3037", "欣興", "TSE", "x"),
                                    ("0050", "元大台灣50", "TSE", "x"), ("9999", "沒股數", "TSE", "x")])
            bars = [("2368", "2026-11-17T00:00:00+00:00", 100, 2000), ("2368", "2026-11-18T00:00:00+00:00", 110, 5000),
                    ("6182", "2026-11-17T00:00:00+00:00", 50, 100), ("6182", "2026-11-18T00:00:00+00:00", 45, 40000)]
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, 1, 1, 1, ?, ?)", bars)
        # 股數（股）：金像電 1 億股、合晶 5 億股、欣興 15 億股
        fundamentals_daily.save_shares("TSE", {"2368": 100_000_000, "3037": 1_500_000_000, "0050": 10_000_000})
        fundamentals_daily.save_shares("OTC", {"6182": 500_000_000})

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def mis(self, quotes: dict[str, tuple[float, float, int]], calls: list | None = None):
        """quotes：{代號: (現價, 昨收, 量 張)}，回 MIS 格式的假抓取。"""
        def fetcher(url: str):
            if calls is not None:
                calls.append(url)
            return {"msgArray": [{"c": code, "o": f"{px:.2f}", "h": f"{px * 1.02:.2f}", "l": f"{px * 0.98:.2f}", "z": f"{px:.2f}", "y": f"{prev:.2f}",
                                  "v": str(vol), "d": "20261119", "t": "10:29:55"} for code, (px, prev, vol) in quotes.items()]}
        return fetcher

    def test_live_ranks_by_volume_over_shares(self) -> None:
        live = {"2368": (121.0, 110.0, 8000), "6182": (40.5, 45.0, 60000), "3037": (200.0, 200.0, 30000), "0050": (180.0, 179.0, 900000)}
        with patch.object(module, "MIN_LIVE_QUOTES", 2):
            payload = module.turnover_rank(20, now=NOW, fetcher=self.mis(live))
        self.assertEqual(payload["source"], "mis")
        self.assertEqual(payload["date"], "2026-11-19")
        self.assertEqual(payload["asOf"], "10:29:55")
        self.assertTrue(payload["session"])
        codes = [r["code"] for r in payload["rows"]]
        self.assertEqual(codes, ["6182", "2368", "3037"])          # 12%、8%、2%；ETF 不算、沒股數的不列
        top = payload["rows"][0]
        self.assertEqual(top["turnover"], 12.0)                      # 60,000 張 ×1000 ÷ 5 億股
        self.assertEqual(top["chg"], -10.0)
        self.assertEqual(top["sharesLots"], 500_000)
        self.assertEqual(top["amp"], 3.6)                            # 振幅：(41.31 − 39.69) ÷ 昨收 45
        self.assertEqual(payload["rows"][1]["turnover"], 8.0)

    def test_top_limits_rows_and_cache_skips_refetch(self) -> None:
        calls: list = []
        live = {"2368": (121.0, 110.0, 8000), "6182": (40.5, 45.0, 60000), "3037": (200.0, 200.0, 30000)}
        with patch.object(module, "MIN_LIVE_QUOTES", 2):
            first = module.turnover_rank(2, now=NOW, fetcher=self.mis(live, calls))
            n = len(calls)
            second = module.turnover_rank(1, now=NOW, fetcher=self.mis(live, calls))
        self.assertEqual([r["code"] for r in first["rows"]], ["6182", "2368"])
        self.assertEqual([r["code"] for r in second["rows"]], ["6182"])
        self.assertEqual(len(calls), n)                              # 3 分鐘內不再打證交所
        self.assertEqual(second["refreshSeconds"], module.LIVE_TTL_SECONDS)

    def test_falls_back_to_latest_daily_bars_when_mis_has_too_few(self) -> None:
        with patch.object(module, "_now", return_value=NOW):
            payload = module.turnover_rank(20, now=NOW, fetcher=self.mis({"2368": (121.0, 110.0, 8000)}))
        self.assertEqual(payload["source"], "bars")
        self.assertEqual(payload["date"], "2026-11-18")
        self.assertIsNone(payload["asOf"])
        self.assertEqual([r["code"] for r in payload["rows"]], ["6182", "2368"])   # 8%、5%
        self.assertEqual(payload["rows"][0]["chg"], -10.0)

    def test_mis_error_also_falls_back(self) -> None:
        def broken(url: str):
            raise OSError("blocked")
        with patch.object(module, "_now", return_value=NOW), patch("grail_radar.time.sleep"):
            payload = module.turnover_rank(20, now=NOW, fetcher=broken)
        self.assertEqual(payload["source"], "bars")
        self.assertEqual(len(payload["rows"]), 2)

    def test_watch_returns_requested_codes_with_futures_and_daytrade(self) -> None:
        import daytrade_rank
        live = {"2368": (121.0, 110.0, 8000), "6182": (40.5, 45.0, 60000), "3037": (200.0, 200.0, 30000)}
        daytrade_rank.save_daytrade("2026-11-18", "TSE", [{"code": "2368", "name": "金像電", "shares": 2_500_000, "buy": 1, "sell": 1, "suspend": ""}], "twse")
        with patch.object(module, "MIN_LIVE_QUOTES", 2), patch("screener.futures_sets", return_value=({"2368", "3037"}, {"2368"}, "期交所")):
            payload = module.turnover_watch(["3037", "2368", "9999", "0050"], now=NOW, fetcher=self.mis(live))
        self.assertEqual([r["code"] for r in payload["rows"]], ["2368", "3037"])     # 照週轉率排；沒資料、ETF 不列
        self.assertEqual(payload["missing"], ["9999", "0050"])
        top = payload["rows"][0]
        self.assertTrue(top["std"] and top["mini"])
        self.assertEqual(top["value"], 9.68)                                   # 8,000 張 × 121 元 ÷ 1e5 ＝ 9.68 億
        self.assertEqual(top["dtLots"], 2500)
        self.assertEqual(top["dtRatio"], 50.0)                                 # 2,500 張 ÷ 11/18 日K 5,000 張
        self.assertEqual(payload["dtDate"], "2026-11-18")
        self.assertFalse(payload["rows"][1]["mini"])
        self.assertIsNone(payload["rows"][1]["dtRatio"])

    def test_watch_market_scope_ranks_whole_market_with_hot_lists(self) -> None:
        import daytrade_rank
        module._market_cache.update({"key": None, "payload": None})
        live = {"2368": (121.0, 110.0, 8000), "6182": (40.5, 45.0, 60000), "3037": (200.0, 200.0, 30000)}
        daytrade_rank.save_daytrade("2026-11-18", "TSE", [{"code": "2368", "name": "金像電", "shares": 4_000_000, "buy": 1, "sell": 1, "suspend": ""}], "twse")
        with patch.object(module, "MIN_LIVE_QUOTES", 2), patch("screener.futures_sets", return_value=({"3037"}, set(), "期交所")):
            payload = module.turnover_watch_market(now=NOW, fetcher=self.mis(live))
            again = module.turnover_watch_market(now=NOW, fetcher=self.mis(live))
        self.assertIs(again, payload)                                           # 週轉率、當沖資料沒換就不重算
        self.assertEqual(payload["scope"], "market")
        self.assertEqual([r["code"] for r in payload["rows"]], ["6182", "2368", "3037"])
        self.assertEqual([r["code"] for r in payload["hot"]], ["3037", "6182", "2368"])   # 成交值：60 億、24.3 億、9.68 億
        self.assertEqual([r["code"] for r in payload["dtTop"]], ["2368"])                  # 只有金像電有當沖、11/18 成交 5,000 張 ≥ 1,000
        self.assertEqual(payload["dtTop"][0]["dtRatio"], 80.0)
        self.assertTrue(next(r for r in payload["rows"] if r["code"] == "3037")["std"])

    def test_watch_mine_scope_also_returns_hot_lists(self) -> None:
        live = {"2368": (121.0, 110.0, 8000), "6182": (40.5, 45.0, 60000), "3037": (200.0, 200.0, 30000)}
        with patch.object(module, "MIN_LIVE_QUOTES", 2), patch("screener.futures_sets", return_value=(set(), set(), "期交所")):
            payload = module.turnover_watch(["2368", "3037"], now=NOW, fetcher=self.mis(live))
        self.assertEqual(payload["scope"], "mine")
        self.assertEqual([r["code"] for r in payload["hot"]], ["3037", "2368"])
        self.assertEqual(payload["dtTop"], [])

    def test_same_day_live_quotes_accumulate_across_rounds(self) -> None:
        # 2026-12-03：證交所不穩時一輪只抓到一部分，這輪沒抓到的先用上一輪的
        with patch.object(module, "MIN_LIVE_QUOTES", 2):
            module.turnover_rank(20, now=NOW, fetcher=self.mis({"2368": (121.0, 110.0, 8000), "6182": (40.5, 45.0, 60000)}))
            module._cache.update({"at": None, "payload": None})
            payload = module.turnover_rank(20, now=NOW, fetcher=self.mis({"3037": (200.0, 200.0, 30000), "2368": (122.0, 110.0, 9000)}))
        self.assertEqual(payload["source"], "mis")
        self.assertEqual([r["code"] for r in payload["rows"]], ["6182", "2368", "3037"])
        self.assertEqual(payload["rows"][1]["turnover"], 9.0)                 # 金像電用這一輪的新量
        self.assertEqual(payload["quoted"], 3)

    def test_worker_fills_codes_mis_missed(self) -> None:
        import grail_radar
        import worker_quotes

        universe = {"2368": {"name": "金像電", "market": "TSE"}, "6182": {"name": "合晶", "market": "OTC"}, "3037": {"name": "欣興", "market": "TSE"}}
        asked: list[str] = []

        def worker(url: str):
            asked.append(url)
            return {"status": "ok", "quoteDate": "2026-11-19", "quoteTime": "10:30:01", "quotes": {
                "6182": {"price": 40.5, "changePercent": -10, "volume": 60000, "open": 44, "high": 44.5, "low": 40.5, "prevClose": 45},
                "3037": {"price": 200, "changePercent": 0, "volume": 0, "open": None, "high": None, "low": None, "prevClose": 200}}}

        with patch.object(worker_quotes, "WORKER_BASE", "https://w.example"):
            out = grail_radar.fetch_live_bars(universe, fetcher=self.mis({"2368": (121.0, 110.0, 8000)}), worker_fetcher=worker)
        self.assertEqual(sorted(out), ["2368", "6182"])                       # 欣興今天還沒成交（沒開盤價）不回
        self.assertNotIn("via", out["2368"])
        self.assertEqual(out["6182"]["via"], "worker")
        self.assertEqual((out["6182"]["close"], out["6182"]["volume"], out["6182"]["prevClose"], out["6182"]["date"]), (40.5, 60000.0, 45.0, "2026-11-19"))
        self.assertEqual(asked, ["https://w.example/api/ic-quotes?codes=3037,6182"])   # 只問 MIS 沒抓到的

    def test_worker_not_asked_when_mis_covers_enough(self) -> None:
        import grail_radar

        universe = {"2368": {"name": "金像電", "market": "TSE"}}
        asked: list[str] = []
        out = grail_radar.fetch_live_bars(universe, fetcher=self.mis({"2368": (121.0, 110.0, 8000)}), worker_fetcher=lambda url: asked.append(url) or {})
        self.assertEqual(list(out), ["2368"])
        self.assertEqual(asked, [])

    def test_no_shares_yet(self) -> None:
        with database.get_connection() as connection:
            connection.execute("DELETE FROM stock_shares")
        payload = module.turnover_rank(20, now=NOW, fetcher=self.mis({}))
        self.assertEqual(payload["status"], "empty")
        self.assertEqual(payload["rows"], [])


if __name__ == "__main__":
    unittest.main()
