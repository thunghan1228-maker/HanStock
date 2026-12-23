from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import database
import stock_models as module


def weekdays(start: date, n: int) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def series(closes: list[float], *, vols: list[float] | None = None, opens: list[float] | None = None, start: date = date(2026, 1, 5),
           inst: dict | None = None, tdcc: list | None = None, revenue: dict | None = None, **kw) -> module.StockSeries:
    days = weekdays(start, len(closes))
    vols = vols or [1000.0] * len(closes)
    opens = opens or closes
    bars = [(d, o, max(o, c), min(o, c), c, v) for d, o, c, v in zip(days, opens, closes, vols)]
    inst = inst if inst is not None else {}
    return module.StockSeries("1234", bars, inst, set(days), tdcc or [], revenue or {}, **kw)


class ParserTests(unittest.TestCase):
    def test_institutional_sums_by_investor(self) -> None:
        payload = {"data": [
            {"date": "2026-11-24", "stock_id": "2330", "buy": 4970501, "name": "Foreign_Investor", "sell": 9068889},
            {"date": "2026-11-24", "stock_id": "2330", "buy": 10, "name": "Foreign_Dealer_Self", "sell": 0},
            {"date": "2026-11-24", "stock_id": "2330", "buy": 1039000, "name": "Investment_Trust", "sell": 121168},
            {"date": "2026-11-24", "stock_id": "2330", "buy": 170000, "name": "Dealer_self", "sell": 84000},
            {"date": "2026-11-24", "stock_id": "2330", "buy": 313808, "name": "Dealer_Hedging", "sell": 11340},
        ]}
        self.assertEqual(module.parse_institutional(payload), {"2026-11-24": {"2330": (4970511 - 9068889, 1039000 - 121168, 86000 + 302468)}})

    def test_margin_daytrade_revenue_index(self) -> None:
        self.assertEqual(module.parse_margin({"data": [{"date": "2026-11-25", "stock_id": "2330", "MarginPurchaseTodayBalance": 29305}]}), {"2026-11-25": {"2330": 29305}})
        self.assertEqual(module.parse_daytrade({"data": [{"stock_id": "2330", "date": "2026-11-25", "Volume": 20112000}]}), {"2026-11-25": {"2330": 20112}})
        rows = module.parse_revenue({"data": [{"date": "2026-11-01", "stock_id": "2330", "revenue": 586890319000, "revenue_month": 10, "revenue_year": 2026, "create_time": "2026-11-10"}]})
        self.assertEqual(rows, [("2330", "2026-10", 586890319000, "2026-11-10")])
        self.assertEqual(module.parse_index({"data": [{"date": "2026-11-24", "close": 40122.35}]}), {"2026-11-24": 40122.35})
        self.assertEqual(module.parse_institutional({"msg": "error", "status": 400}), {})


class RevenueTests(unittest.TestCase):
    def test_only_uses_announced_months(self) -> None:
        rev = {"2025-09": (100, "2025-10-09"), "2025-10": (100, "2025-11-10"), "2026-09": (130, "2026-10-08"), "2026-10": (160, "2026-11-10")}
        # 11/09 還沒公布 10 月營收：看到的是 9 月（年增 30%），上個月（8 月）沒有去年資料
        got0 = module.revenue_yoy_at(rev, "2026-11-09")
        self.assertEqual((got0[0], got0[2]), ("2026-09", None))
        self.assertAlmostEqual(got0[1], 30.0)
        got = module.revenue_yoy_at(rev, "2026-11-10")
        self.assertEqual(got[0], "2026-10")
        self.assertAlmostEqual(got[1], 60.0)
        self.assertAlmostEqual(got[2], 30.0)
        # 沒有公布日：當成營收月份隔月 10 號
        self.assertEqual(module.revenue_yoy_at({"2025-10": (100, None), "2026-10": (120, None)}, "2026-11-09"), None)
        self.assertEqual(module.revenue_yoy_at({"2025-10": (100, None), "2026-10": (120, None)}, "2026-11-10")[0], "2026-10")


class ConditionTests(unittest.TestCase):
    def test_kilo_bull(self) -> None:
        closes = [100 + i * 0.2 for i in range(80)]
        closes[-1] = closes[-2] + 3            # 創 20 日新高
        vols = [1000.0] * 75 + [3000.0] * 5    # 5 日均量 3 倍
        s = series(closes, vols=vols, tdcc=[("2026-03-27", 40.0, 20.0, 5000), ("2026-04-03", 40.2, 20.2, 4950), ("2026-04-10", 40.5, 20.5, 4900)])
        i = len(closes) - 1
        self.assertGreater(s.dates[i], "2026-04-10")
        got = module.cond_kilo_bull(s, i)
        self.assertIsNotNone(got)
        self.assertEqual(got["kiloUp"], 0.5)
        # 千張大戶只增加一週 → 不成立
        s2 = series(closes, vols=vols, tdcc=[("2026-03-27", 40.0, 20.6, 5000), ("2026-04-03", 40.2, 20.2, 4950), ("2026-04-10", 40.5, 20.5, 4900)])
        self.assertIsNone(module.cond_kilo_bull(s2, i))

    def test_big_inst_needs_inst_coverage(self) -> None:
        closes = [100 + i * 0.3 for i in range(40)]
        days = weekdays(date(2026, 1, 5), 40)
        inst = {d: (5000, 2000) for d in days}
        tdcc = [("2026-02-13", 40.0, 20.0, 5000), ("2026-02-20", 40.6, 20.0, 5000)]
        s = series(closes, inst=inst, tdcc=tdcc, vols=[20000.0] * 40)
        i = len(closes) - 1
        self.assertIsNotNone(module.cond_big_inst(s, i))
        s.inst_days = set(days[:-1])    # 最後一天整個市場沒有法人資料 → 不判斷
        self.assertIsNone(module.cond_big_inst(s, i))

    def test_inst_first_and_day_trade(self) -> None:
        n = 40
        closes = [100 + i * 0.2 for i in range(n)]
        days = weekdays(date(2026, 1, 5), n)
        inst = {d: (0, -1000) for d in days}
        inst[days[-1]] = (0, 80_000)          # 投信 80 張＝當天成交量 2000 張的 4%，不到 5%
        dt = {d: 200 for d in days}           # 當沖比 10%
        s = series(closes, inst=inst, vols=[2000.0] * n, daytrade=dt, daytrade_days=set(days))
        self.assertIsNone(module.cond_inst_first(s, n - 1))
        inst[days[-1]] = (0, 600_000)         # 600 張＝30%
        self.assertEqual(module.cond_inst_first(s, n - 1)["who"], "投信")
        s.daytrade = {d: 600 for d in days}   # 當沖比 30% → 熱度已起來
        self.assertIsNone(module.cond_inst_first(s, n - 1))


class BacktestTests(unittest.TestCase):
    def test_simulate_rules(self) -> None:
        closes = [100.0] * 30 + [101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111, 112]
        opens = list(closes)
        opens[31] = 100.5
        s = series(closes, opens=opens)
        trades = module.simulate(s, [(30, {}), (32, {})])   # 第二個訊號在持有中 → 不重複買
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertEqual((t["entryDate"], t["entry"]), (s.dates[31], 100.5))
        self.assertEqual(t["exitDate"], s.dates[31 + module.HOLD_DAYS - 1])
        self.assertAlmostEqual(t["ret"], round((s.close[40] / 100.5 - 1) * 100 - module.COST_PCT, 2))
        self.assertFalse(t["open"])
        # 開盤就漲停：跳過
        opens2 = list(closes)
        opens2[31] = 111.0                    # ≥ 101 × 1.095
        self.assertEqual(module.simulate(series(closes, opens=opens2), [(30, {})]), [])
        # 跌破月線：當天收盤出
        closes3 = [100.0] * 30 + [101, 90, 95]
        t3 = module.simulate(series(closes3), [(30, {})])[0]
        self.assertEqual((t3["exitDate"], t3["reason"], t3["open"]), (series(closes3).dates[31], "ma20", False))
        # 還沒到出場日：持有中
        t4 = module.simulate(series([100.0] * 30 + [101, 102, 103]), [(30, {})])[0]
        self.assertTrue(t4["open"])

    def test_signal_edge_only(self) -> None:
        s = series([100.0] * 10)
        flags = [False, True, True, False, True, True, True, False, False, True]
        got = module.signals_for(s, lambda _s, i: {"x": 1} if flags[i] else None, 1)
        self.assertEqual([i for i, _ in got], [1, 4, 9])

    def test_summarize_capital_and_return(self) -> None:
        closes = [100.0] * 30 + [100, 110, 110, 110, 110, 110, 110, 110, 110, 110, 110, 110]
        s = series(closes)
        trades = module.simulate(s, [(29, {})])   # 隔天（第 30 根）開盤 100 買
        stats = module.summarize(trades, {"1234": s}, s.dates[25:], {})
        self.assertEqual(stats["maxConcurrent"], 1)
        self.assertEqual(stats["maxCapital"], module.POSITION_NTD)
        self.assertEqual(stats["trades"], 1)
        self.assertAlmostEqual(stats["retOnCapital"], round(10 - module.COST_PCT, 1))
        self.assertEqual(stats["winRate"], 100.0)


class ComputeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_compute_end_to_end(self) -> None:
        import fundamentals_daily

        days = weekdays(date(2025, 8, 1), 330)
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, 'TSE', 'x')", [("1111", "甲"), ("2222", "乙")])
            rows = []
            for k, d in enumerate(days):
                c1 = 50 + k * 0.1 + (3 if k % 15 < 7 else 0)   # 一直往上、每 15 天上下一次（條件會反覆成立）
                rows.append(("1111", d + "T00:00:00", c1, c1 + 1, c1 - 1, c1, 5000))
                rows.append(("2222", d + "T00:00:00", 30.0, 30.5, 29.5, 30.0, 100))   # 成交值太小，不會入選
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            module._schema(connection)
            connection.executemany("INSERT INTO model_inst_daily (trade_date, stock_code, foreign_net, trust_net, dealer_net) VALUES (?, ?, ?, ?, 0)",
                                   [(d, "1111", 300_000, 100_000) for d in days])
            connection.executemany("INSERT INTO model_index_daily (index_id, trade_date, close) VALUES (?, ?, ?)",
                                   [(ix, d, 100 + k) for ix in ("TAIEX", "TPEx") for k, d in enumerate(days)])
        fridays = [d for d in days if date.fromisoformat(d).weekday() == 4]
        with database.get_connection() as connection:
            fundamentals_daily._schema(connection)
            rows = []
            for w, d in enumerate(fridays):   # 大戶每週 +0.6、千張每週 +0.2、總人數每週少 60
                rows += [(d, "1111", 12, 10, 1000, 10 + w * 0.6), (d, "1111", 15, 10, 1000, 20 + w * 0.2), (d, "1111", 17, 5000 - w * 60, 100000, 100.0)]
            connection.executemany("INSERT INTO tdcc_weekly (data_date, stock_code, level, holders, shares, pct) VALUES (?, ?, ?, ?, ?, ?)", rows)
        out = module.compute()
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["asOf"], days[-1])
        self.assertEqual([m["key"] for m in out["models"]], [m["key"] for m in module.MODELS])
        self.assertEqual(len(out["models"]), len(module.MODELS))   # 2026-12-06：最小阻力線多／空加進來後 14 個
        big = next(m for m in out["models"] if m["key"] == "bigInst")
        self.assertGreater(big["stats"]["trades"] + big["stats"]["open"], 0)
        self.assertTrue(all(t["code"] == "1111" for t in big["lastTrades"] + big["holding"]))
        self.assertTrue(out["index"]["taiex"])
        self.assertNotIn("taiex", big["stats"])
        self.assertEqual(out["coverage"]["stocks"], 2)
        # 前一、兩個交易日選到的（選股頁切「前一天」）：要跟「資料真的只到那一天」算出來的一樣
        self.assertEqual([p["date"] for p in out["past"]], [days[-2], days[-3]])

        def only_until(day: str) -> None:
            with database.get_connection() as connection:
                for table, col in (("bars_1d", "bar_time"), ("model_inst_daily", "trade_date"), ("model_index_daily", "trade_date")):
                    connection.execute(f"DELETE FROM {table} WHERE substr({col}, 1, 10) > ?", (day,))

        picked = max(t["signal"] for t in big["lastTrades"] + big["holding"])
        only_until(days[days.index(picked) + 1])                        # 退到「前一天剛好有選到股票」的那天
        out = module.compute()
        self.assertIn("1111", [p["code"] for p in out["past"][0]["models"]["bigInst"]])
        for p in out["past"]:
            only_until(p["date"])
            real = module.compute()
            self.assertEqual(real["asOf"], p["date"])
            self.assertEqual(p["models"], {m["key"]: m["picks"] for m in real["models"] if m["picks"]})
            for k in ("bull", "bear", "exitLong", "exitShort"):
                self.assertEqual({x["code"]: (x["close"], x["pct"]) for x in p["mrl"][k]}, {x["code"]: (x["close"], x["pct"]) for x in real["mrl"][k]})

    def test_day_picks_endpoint(self) -> None:
        from fastapi.testclient import TestClient

        import persistent_app

        client = TestClient(persistent_app.app)
        self.assertEqual(client.get("/api/hub/stock-models", params={"date": "2026-12-10"}).json()["status"], "pending")   # 還沒算過
        past = [{"date": "2026-12-10", "models": {"bigInst": [{"code": "9101"}]}, "mrl": {"bull": [], "bear": [], "exitLong": [], "exitShort": []}}]
        module._save_cache("latest", "k", {"status": "ok", "asOf": "2026-12-11", "models": [], "past": past})
        main = client.get("/api/hub/stock-models").json()
        self.assertEqual((main["asOf"], "past" in main), ("2026-12-11", False))                                            # 平常的回應不帶 past
        self.assertEqual(client.get("/api/hub/stock-models", params={"date": "2026-12-10"}).json(), {"status": "ok", **past[0]})
        self.assertEqual(client.get("/api/hub/stock-models", params={"date": "2026-12-09"}).json(), {"status": "none", "date": "2026-12-09", "asOf": "2026-12-11"})
        self.assertEqual(client.get("/api/hub/stock-models", params={"date": "abc"}).status_code, 422)
        full = {"status": "ok", "asOf": "2026-12-11", "models": [{"key": "bigInst", "picks": [{"code": "9102"}]}, {"key": "revBoom", "picks": []}],
                "mrl": {"bull": [{"code": "9103", "name": "丙", "close": 10.0, "pct": 1.0, "key": 9.5, "size": 3}], "live": {}}, "past": past}
        module._save_cache("latest", "k", full)                                                                              # 問的剛好是最新那天：照給
        own = client.get("/api/hub/stock-models", params={"date": "2026-12-11"}).json()
        self.assertEqual((own["status"], own["date"], own["models"]), ("ok", "2026-12-11", {"bigInst": [{"code": "9102"}]}))
        self.assertEqual(own["mrl"], {"bull": [{"code": "9103", "name": "丙", "close": 10.0, "pct": 1.0}], "bear": [], "exitLong": [], "exitShort": []})
        module._save_cache("latest", "k", {"status": "ok", "asOf": "2026-12-11", "models": []})                            # 舊版算的、沒有 past
        self.assertEqual(client.get("/api/hub/stock-models", params={"date": "2026-12-10"}).json()["status"], "none")

    def test_backfill_logs_and_skips(self) -> None:
        calls = []

        def fetch(params):
            calls.append(params)
            if params["dataset"] == "TaiwanStockInstitutionalInvestorsBuySell":
                d = params["start_date"]
                return {"data": [{"date": d, "stock_id": "1111", "buy": 2000, "sell": 500, "name": "Investment_Trust"}]}
            return {"data": []}

        days = ["2026-11-20", "2026-11-19"]
        with patch.object(module, "_now", return_value=module.datetime(2026, 11, 26, 20, 0, tzinfo=module.TW_TZ)):
            first = module.backfill(days, fetch=fetch)
            n1 = len(calls)
            second = module.backfill(days, fetch=fetch)
        self.assertEqual(first["inst"], 2)
        self.assertEqual(second["inst"], 0)          # 抓到資料的不再抓
        self.assertLess(len(calls) - n1, n1)          # 第二次只重試空的（margin／daytrade／營收），而且舊的一天只試一次
        with database.get_connection() as connection:
            got = connection.execute("SELECT trust_net FROM model_inst_daily WHERE trade_date = '2026-11-20' AND stock_code = '1111'").fetchone()
        self.assertEqual(got["trust_net"], 1500)


if __name__ == "__main__":
    unittest.main()


class DailyExtrasTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_official_overrides_finmind(self) -> None:
        import chips_daily
        import margin_balance

        with database.get_connection() as connection:
            module._schema(connection)
            chips_daily._schema(connection)
            margin_balance._schema(connection)
            connection.executemany("INSERT INTO model_inst_daily VALUES (?, '2344', ?, ?, 0)", [("2026-11-25", 1_000_000, 500_000), ("2026-11-26", 1, 1)])
            connection.executemany("INSERT INTO model_margin_daily VALUES (?, '2344', ?)", [("2026-11-25", 30000), ("2026-11-26", 1)])
            connection.executemany("INSERT INTO model_short_daily VALUES (?, '2344', ?)", [("2026-11-25", 380), ("2026-11-26", 1)])   # 融券：回補的先放，官方表有的那天蓋掉
        chips_daily.save_institutional("2026-11-26", "TSE", [{"code": "2344", "name": "華邦電", "foreign": 2_000_000, "trust": -400_000, "dealer": -300_000, "total": 1_300_000}], "test")
        with database.get_connection() as connection:
            connection.execute("INSERT INTO margin_daily (trade_date, stock_code, market, margin_buy, margin_sell, margin_repay, margin_prev, margin_balance, margin_limit, short_balance, source, updated_at) "
                               "VALUES ('2026-11-26', '2344', 'TSE', 0, 0, 0, 0, 31000, 0, 420, 'test', 'x')")
        got = module.daily_extras("2344")
        with database.get_connection() as connection:   # 開 K 線圖每檔都查一次：五張表都要走代號索引，不能整張掃
            for table in ("model_inst_daily", "institutional_daily", "model_margin_daily", "model_short_daily", "margin_daily"):
                plan = " ".join(str(row[3]) for row in connection.execute(f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE stock_code = ?", ("2344",)))
                self.assertIn("SEARCH", plan, table)
        self.assertEqual(got["2026-11-25"], {"instNet": 1500, "foreignNet": 1000, "trustNet": 500, "dealerNet": 0, "marginBal": 30000, "shortBal": 380})
        self.assertEqual(got["2026-11-26"], {"instNet": 1600, "foreignNet": 2000, "trustNet": -400, "dealerNet": -300, "marginBal": 31000, "shortBal": 420})


class RunOnceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._state.update({"running": False, "computedKey": None})

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_yesterdays_picks_survive_while_part_of_todays_bars_is_missing(self) -> None:
        """收盤後上市日K先到、上櫃還沒到（或那檔今天停牌）：前一天選到的不能少；到齊以後跟直接算的一樣。"""
        days = weekdays(date(2025, 8, 1), 331)
        def bars(code, ds):
            return [(code, d + "T00:00:00", c, c + 1, c - 1, c, 5000) for d in ds for c in [50 + days.index(d) * 0.1 + (3 if days.index(d) % 15 < 7 else 0)]]
        def insert(rows):
            with database.get_connection() as connection:
                connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        def run():
            with patch.object(module, "_finmind", side_effect=RuntimeError("off")):
                self.assertEqual(module.run_once(force=True)["status"], "ok")
            return module.cached()
        def codes(p):
            return {k: sorted(r["code"] for r in v) for kind in ("models", "mrl") for k, v in p[kind].items() if v}
        insert(bars("1111", days[:-1]) + bars("2222", days[:-1]))
        first = run()
        want = [codes(module._own_day(first)), codes(first["past"][0])]                       # 倒數第二天、第三天：兩檔都在的時候選到的
        self.assertTrue(any("2222" in v for v in want[0].values()), want)
        insert(bars("1111", days[-1:]))                                                      # 最新那天只到一檔
        part = run()
        self.assertEqual([p["date"] for p in part["past"]], [days[-2], days[-3]])
        self.assertEqual(part["coverage"]["stocks"], 1)
        self.assertEqual([codes(p) for p in part["past"]], want)
        self.assertEqual([codes(p) for p in run()["past"]], want)                             # 還沒到齊又重算一次：照樣在
        insert(bars("2222", days[-1:]))
        done = run()
        self.assertEqual([codes(p) for p in done["past"]], want)
        self.assertEqual([codes(p) for p in module.compute()["past"]], want)                   # 到齊了：不靠之前存的也一樣

    def test_group_rank_models_use_the_stored_list_as_a_whole(self) -> None:
        row = lambda code, close=1.0: {"code": code, "close": close}   # noqa: E731
        mrl = {"bull": [], "bear": [], "exitLong": [], "exitShort": []}
        now = {"past": [{"date": "2026-12-10", "models": {"groupPullback": [row("9101"), row("9109")], "bigInst": [row("9102", 2.0)]}, "mrl": dict(mrl)}, {"date": "2026-12-09", "models": {}, "mrl": dict(mrl)}]}
        before = {"asOf": "2026-12-10", "models": [{"key": "groupPullback", "picks": [row("9101"), row("9103")]}, {"key": "bigInst", "picks": [row("9102"), row("9104")]}], "mrl": {"bull": [row("9105")]}}
        whole = json.loads(json.dumps(now))
        module.keep_past(now, before, ["9101", "9102", "9109"], whole=False)
        self.assertEqual([r["code"] for r in now["past"][0]["models"]["groupPullback"]], ["9101", "9103"])      # 少了股票名次會變：整份用存的
        self.assertEqual([(r["code"], r["close"]) for r in now["past"][0]["models"]["bigInst"]], [("9102", 2.0), ("9104", 1.0)])   # 有日K的用新算的，沒有的補回來
        self.assertEqual([r["code"] for r in now["past"][0]["mrl"]["bull"]], ["9105"])
        self.assertEqual(now["past"][1]["models"], {})                                          # 沒存過那天：不動
        module.keep_past(now, None, [], whole=False)                                            # 第一次算、什麼都沒存過
        self.assertEqual([r["code"] for r in now["past"][0]["models"]["groupPullback"]], ["9101", "9103"])
        module.keep_past(whole, before, ["9101", "9102", "9109"], whole=True)                    # 到齊了：用新算的；9103 最新那天停牌才從存的補
        self.assertEqual([r["code"] for r in whole["past"][0]["models"]["groupPullback"]], ["9101", "9103", "9109"])

    def test_group_rank_list_repairs_itself_once_the_day_is_complete(self) -> None:
        """存過的名單是資料沒齊時算的（上市先到、上櫃晚到）：沒到齊的時候先沿用，一到齊就換成重新算的，不會一直錯。"""
        days = weekdays(date(2025, 8, 1), 331)
        groups = {f"測試{g:02d}": [(f"{9000 + g * 10 + k}", "") for k in range(3)] for g in range(24)}
        early = [c for g, m in enumerate(groups.values()) for c, _ in m if g % 2]                # 先到的那一半
        rest = [c for g, m in enumerate(groups.values()) for c, _ in m if not g % 2]
        def insert(codes, ds):
            at = {d: i for i, d in enumerate(days)}
            rows = [(c, d + "T00:00:00", p, p * 1.01, p * 0.99, p, 5000) for c in codes for d in ds for p in [50 * (1 + (int(c) // 10 - 900) * 1e-4) ** at[d]]]
            with database.get_connection() as connection:
                connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        def run():
            self.assertEqual(module.run_once(force=True)["status"], "ok")
            p = module.cached()
            return [sorted(r["code"] for r in (x["models"].get("groupPullback") or [])) for x in p["past"]]
        ranked = lambda s, i: {"rank": s.hot_rank[s.dates[i]]} if s.dates[i] in s.hot_rank else None   # noqa: E731
        with patch.object(module, "_finmind", side_effect=RuntimeError("off")), patch("stock_groups.STOCK_GROUPS", groups), \
                patch.dict(module.CONDITIONS, {"groupPullback": ranked}), patch.dict(module.SIGNALERS, {"groupPullback": module.level_signals}):
            insert(early + rest, days[:-2])
            insert(early, days[-2:-1])
            run()                                                                                # 倒數第二天：只有一半的時候算完就沒再算
            partial = sorted(r["code"] for m in module.cached()["models"] if m["key"] == "groupPullback" for r in m["picks"])
            insert(rest, days[-2:-1])
            insert(early, days[-1:])
            self.assertEqual(run()[0], partial)                                                  # 最新那天也只到一半：沿用存的
            insert(rest, days[-1:])
            full = run()
            fresh = [sorted(r["code"] for r in x["models"]["groupPullback"]) for x in module.compute()["past"]]
        self.assertNotEqual(full[0], partial)
        self.assertEqual(full, fresh)
        self.assertEqual(len(full[0]), 30)                                                       # 24 組取最強 10 組、每組 3 檔

    def test_run_once_computes_and_caches_even_when_finmind_fails(self) -> None:
        days = weekdays(date(2025, 8, 1), 330)
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('1111', ?, 50, 51, 49, 50, 5000)",
                                   [(d + "T00:00:00",) for d in days])

        def boom(params):
            raise RuntimeError("HTTP 400: nope")

        with patch.object(module, "_finmind", boom):
            out = module.run_once()
        self.assertEqual(out["status"], "ok")
        self.assertIsNone(module._state["lastError"])
        self.assertTrue(any("HTTP 400" in e for e in module._state["backfill"]["errors"]))
        self.assertEqual(module.cached()["asOf"], days[-1])
        with patch.object(module, "_finmind", boom):
            self.assertEqual(module.run_once()["status"], "unchanged")

    def test_official_institutional_data_arriving_triggers_a_recompute(self) -> None:
        """收盤後先算一次（法人還沒進來），官方法人表晚一點進來（上市、上櫃各一批）要再算（2026-12-07 使用者：選股模型停在 12/04）。"""
        import chips_daily

        days = weekdays(date(2025, 8, 1), 330)
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('1111', ?, 50, 51, 49, 50, 5000)",
                                   [(d + "T00:00:00",) for d in days])

        def boom(params):
            raise RuntimeError("HTTP 400: nope")

        row = {"code": "1111", "name": "x", "foreign": 1000, "trust": 0, "dealer": 0, "total": 1000}
        with patch.object(module, "_finmind", boom):
            self.assertEqual(module.run_once()["status"], "ok")
            self.assertEqual(module.run_once()["status"], "unchanged")
            self.assertNotEqual(module.cached()["coverage"]["instLast"], days[-1])   # 法人還沒進來：前端知道籌碼類還沒算到今天
            chips_daily.save_institutional(days[-1], "TWSE", [row], "test")      # 上市法人進來
            self.assertEqual(module.run_once()["status"], "ok")
            self.assertEqual(module.cached()["coverage"]["instLast"], days[-1])     # 算到今天了（就算 0 檔也是「已更新」）
            self.assertEqual(module.run_once()["status"], "unchanged")
            chips_daily.save_institutional(days[-1], "TPEX", [{**row, "code": "2222"}], "test")   # 上櫃晚一點也進來
            self.assertEqual(module.run_once()["status"], "ok")

    def test_fetch_day_tries_start_date_only_first(self) -> None:
        seen = []

        def fetch(params):
            seen.append(dict(params))
            if "end_date" in params:
                raise RuntimeError("HTTP 400")
            return {"data": []}

        module._fetch_day(fetch, "TaiwanStockDayTrading", "2026-11-26")
        self.assertEqual(seen, [{"dataset": "TaiwanStockDayTrading", "start_date": "2026-11-26"}])

        def only_range(params):
            if "end_date" not in params:
                raise RuntimeError("HTTP 400: a")
            return {"data": [1]}

        self.assertEqual(module._fetch_day(only_range, "X", "2026-11-26"), {"data": [1]})


class PerStockBackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        days = weekdays(date(2026, 1, 5), 40)
        with database.get_connection() as connection:
            rows = []
            for d in days:
                rows.append(("2330", d + "T00:00:00", 1000, 1010, 990, 1000, 30000))   # 很大
                rows.append(("1111", d + "T00:00:00", 50, 51, 49, 50, 1000))          # 5000 萬
                rows.append(("2222", d + "T00:00:00", 10, 10, 10, 10, 10))            # 太小，不補
                rows.append(("0050", d + "T00:00:00", 100, 100, 100, 100, 50000))     # ETF 不補
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def fake(self, calls, quota_after=None):
        def fetch(params):
            calls.append(dict(params))
            if quota_after is not None and len(calls) > quota_after:
                raise RuntimeError('HTTP 402: {"msg":"Requests reach the upper limit"}')
            if "data_id" not in params:
                raise RuntimeError('HTTP 400: {"msg":"Your level is register. Please update your user level."}')
            code, ds = params["data_id"], params["dataset"]
            if ds == "TaiwanStockInstitutionalInvestorsBuySell":
                return {"data": [{"date": "2026-02-02", "stock_id": code, "buy": 3000, "sell": 1000, "name": "Investment_Trust"}]}
            if ds == "TaiwanStockMarginPurchaseShortSale":
                return {"data": [{"date": "2026-02-02", "stock_id": code, "MarginPurchaseTodayBalance": 500, "ShortSaleTodayBalance": 40}]}
            if ds == "TaiwanStockDayTrading":
                return {"data": [{"date": "2026-02-02", "stock_id": code, "Volume": 200000}]}
            if ds == "TaiwanStockMonthRevenue":
                return {"data": [{"stock_id": code, "revenue": 100, "revenue_month": 1, "revenue_year": 2026, "create_time": "2026-02-09"}]}
            return {"data": [{"date": "2026-02-02", "close": 100}]}
        return fetch

    def test_level_error_switches_to_per_stock_and_is_remembered(self) -> None:
        calls: list = []
        now = module.datetime(2026, 2, 3, 20, 0, tzinfo=module.TW_TZ)
        with patch.object(module, "_now", return_value=now):
            r1 = module.backfill(["2026-02-02", "2026-01-30"], fetch=self.fake(calls))
        self.assertTrue(r1["levelBlocked"])
        self.assertEqual(r1["perStock"]["codes"], 2)                  # 2330、1111（2222 太小、0050 是 ETF）
        self.assertEqual(r1["perStock"]["done"], 2)
        by_date = [c for c in calls if "data_id" not in c and c["dataset"] != "TaiwanStockPrice"]
        self.assertLessEqual(len(by_date), 2)                         # 第一次等級錯誤就停（_fetch_day 兩種寫法各一次）
        with database.get_connection() as connection:
            self.assertEqual(connection.execute("SELECT trust_net FROM model_inst_daily WHERE stock_code = '2330'").fetchone()["trust_net"], 2000)
            self.assertEqual(connection.execute("SELECT lots FROM model_daytrade_daily WHERE stock_code = '1111'").fetchone()["lots"], 200)
            self.assertEqual(connection.execute("SELECT balance FROM model_short_daily WHERE stock_code = '1111'").fetchone()["balance"], 40)   # 融券餘額（券資比）
            self.assertEqual(connection.execute("SELECT balance FROM model_margin_daily WHERE stock_code = '1111'").fetchone()["balance"], 500)
            self.assertEqual(connection.execute("SELECT COUNT(*) AS n FROM model_revenue").fetchone()["n"], 2)
        calls.clear()
        with patch.object(module, "_now", return_value=now):
            r2 = module.backfill(["2026-02-02", "2026-01-30"], fetch=self.fake(calls))
        self.assertFalse([c for c in calls if "data_id" not in c and c["dataset"] != "TaiwanStockPrice"])   # 一天內不再試整個市場
        self.assertEqual(r2["perStock"]["calls"], 0)                  # 都補過了

    def test_quota_stops_and_resumes(self) -> None:
        calls: list = []
        now = module.datetime(2026, 2, 3, 20, 0, tzinfo=module.TW_TZ)
        with patch.object(module, "_now", return_value=now):
            with database.get_connection() as connection:
                module._schema(connection)
                module._log(connection, "meta", "level", 0)
            out = module.backfill_per_stock(self.fake(calls, quota_after=5), 100)
        self.assertEqual(out["stopped"], "quota")
        self.assertEqual(out["done"], 1)                              # 2330 五種都補完（第 6 次呼叫才用完額度），1111 還沒補
        calls.clear()
        with patch.object(module, "_now", return_value=now):
            out2 = module.backfill_per_stock(self.fake(calls), 100)
        self.assertEqual(out2["done"], 2)
        self.assertEqual(len(calls), len(module.PER_STOCK_KINDS))     # 只補 1111 的五種

    def test_loaders_merge_official_tables(self) -> None:
        import daytrade_rank
        import margin_balance
        import revenue_rank

        with database.get_connection() as connection:
            module._schema(connection)
            margin_balance._schema(connection)
            daytrade_rank._schema(connection)
            revenue_rank._schema(connection)
            connection.execute("INSERT INTO model_margin_daily VALUES ('2026-02-02', '2330', 500)")
            connection.execute("INSERT INTO margin_daily (trade_date, stock_code, market, margin_buy, margin_sell, margin_repay, margin_prev, margin_balance, margin_limit, short_balance, source, updated_at) "
                               "VALUES ('2026-02-03', '2330', 'TSE', 0, 0, 0, 0, 640, 0, 0, 't', 'x')")
        got, days = module._load_daily_map("model_margin_daily", "balance", "2026-01-01", "2026-12-31", ("margin_daily", "margin_balance", 1.0))
        self.assertEqual(got["2330"], {"2026-02-02": 500, "2026-02-03": 640})
        self.assertEqual(days, {"2026-02-02", "2026-02-03"})
        with database.get_connection() as connection:
            connection.execute("INSERT INTO revenue_month (code, ym, market, name, rev, last_year_rev, first_seen) VALUES ('2330', '2026-10', 'TSE', '台積電', 586890319, 400000000, '2026-11-10')")
        rev = module._load_revenue()
        self.assertEqual(rev["2330"]["2026-10"], (586890319000, "2026-11-10"))
        self.assertEqual(rev["2330"]["2025-10"], (400000000000, None))
        self.assertAlmostEqual(module.revenue_yoy_at(rev["2330"], "2026-11-12")[1], 46.72, places=1)
