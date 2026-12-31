import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
import main_force_store
from main_force_collector import collect_once
from main_force_store import (
    classify_holder_strength,
    compute_holder_strength_pct,
    latest_trade_date_with_data,
    list_tracked_stock_codes,
    load_daily_big_amounts,
    load_daily_io_volumes,
    load_daily_main_force_net,
    load_daily_main_force_net_amount,
    load_holder_timeline,
    load_main_force_bars,
    load_main_force_ranking,
    main_force_storage_status,
    previous_trade_date_with_data,
    prune_old_bars,
    purge_out_of_session_bars,
    save_main_force_bars,
)
from otc_index import taipei_trade_date

BASE_TS = 1_786_413_600_000  # 2026-08-11 10:00:00+08:00（盤中連續交易時段內）
DAY_OPEN_TS = BASE_TS - 3_600_000  # 2026-08-11 09:00:00+08:00


def full_day_5m(open_ts, buy=10, sell=5, neutral=1, **extra):
    """一整天 54 根 5 分K（09:00～13:25 起始），每根都有內外盤；extra 直接併進每一根。"""
    return [{
        "ts": open_ts + index * 300_000, "main_force_available": True,
        "buy_volume": buy, "sell_volume": sell, "neutral_volume": neutral, **extra,
    } for index in range(54)]


class HolderStrengthComputationTests(unittest.TestCase):
    def test_compute_pct_is_none_without_turnover(self):
        self.assertIsNone(compute_holder_strength_pct(1000, 0, 0))
        self.assertIsNone(compute_holder_strength_pct(1000, 0, -5))

    def test_compute_pct_formula(self):
        pct = compute_holder_strength_pct(40_000_000, 5_000_000, 200_000_000)
        self.assertEqual(pct, 17.5)

    def test_classify_returns_bull_label_at_signal_threshold(self):
        pct, label = classify_holder_strength(40_000_000, 5_000_000, 200_000_000)
        self.assertEqual(pct, 17.5)
        self.assertEqual(label, "盤中大戶偏買")

    def test_classify_returns_strong_buy_label_above_28_percent(self):
        pct, label = classify_holder_strength(70_000_000, 5_000_000, 200_000_000)
        self.assertEqual(pct, 32.5)
        self.assertEqual(label, "盤中大戶強力買進")

    def test_classify_returns_bear_labels_symmetrically(self):
        pct, label = classify_holder_strength(5_000_000, 40_000_000, 200_000_000)
        self.assertEqual(pct, -17.5)
        self.assertEqual(label, "盤中大戶偏賣")
        pct, label = classify_holder_strength(5_000_000, 70_000_000, 200_000_000)
        self.assertEqual(pct, -32.5)
        self.assertEqual(label, "盤中大戶強力賣出")

    def test_classify_label_none_when_below_12_percent(self):
        pct, label = classify_holder_strength(50_000_000, 45_000_000, 200_000_000)
        self.assertEqual(pct, 2.5)
        self.assertIsNone(label)

    def test_classify_label_none_when_turnover_below_1e_yuan_floor(self):
        # 百分比達門檻，但累計成交額不到1億元。
        pct, label = classify_holder_strength(4_000_000, 500_000, 10_000_000)
        self.assertEqual(pct, 35.0)
        self.assertIsNone(label)

    def test_classify_label_none_when_net_amount_below_30m_floor(self):
        # 百分比達20%（超過12%門檻），但淨額本身沒到3,000萬元（只有2,000萬）。
        pct, label = classify_holder_strength(20_500_000, 500_000, 100_000_000)
        self.assertEqual(pct, 20.0)
        self.assertIsNone(label)


class MainForceStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_persists_multiple_days_without_zero_filling_missing_data(self):
        valid = {
            "ts": BASE_TS,
            "main_buy_volume": 12,
            "main_sell_volume": 7,
            "main_buy_amount": 1_200_000,
            "main_sell_amount": 700_000,
            "main_tick_count": 2,
            "main_force_available": True,
        }
        missing = {"ts": valid["ts"] + 60_000, "main_net_volume": 0}
        self.assertEqual(save_main_force_bars("2330", "1m", [valid, missing]), 1)
        rows = load_main_force_bars("2330", "1m", days=400)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["main_net_volume"], 5)
        self.assertEqual(main_force_storage_status()["stockCount"], 1)

    def test_rejects_bars_outside_regular_trading_session(self):
        # 09:00-13:30以外的bar（例如14:30盤後定價撮合被上游誤判成一根K棒）
        # 不能存進main_force_bars，否則MAX(bar_ts)會被撮合時間蓋掉，讓排行
        # 「最後更新時間」看起來像只有盤後資料、缺了整個盤中時段。
        after_hours_ts = BASE_TS - (10 * 60 * 60 * 1000) + (14 * 60 + 30) * 60 * 1000  # 同一天14:30
        pre_market_ts = BASE_TS - (10 * 60 * 60 * 1000) + 8 * 60 * 60 * 1000  # 同一天08:00
        saved = save_main_force_bars("2330", "5m", [
            {"ts": BASE_TS, "main_buy_volume": 10, "main_sell_volume": 0, "main_force_available": True},
            {"ts": after_hours_ts, "main_buy_volume": 999, "main_sell_volume": 0, "main_force_available": True},
            {"ts": pre_market_ts, "main_buy_volume": 999, "main_sell_volume": 0, "main_force_available": True},
        ])
        self.assertEqual(saved, 1)
        rows = load_main_force_bars("2330", "5m", days=400)
        self.assertEqual([row["ts"] for row in rows], [BASE_TS])

    def test_purge_out_of_session_bars_removes_only_dirty_rows(self):
        after_hours_ts = BASE_TS - (10 * 60 * 60 * 1000) + (14 * 60 + 30) * 60 * 1000  # 同一天14:30
        save_main_force_bars("2330", "5m", [
            {"ts": BASE_TS, "main_buy_volume": 10, "main_sell_volume": 0, "main_force_available": True},
        ])
        # 模擬修復前就已經寫進去的髒資料：直接寫DB，跳過現在會擋掉它的save_main_force_bars。
        with database.get_connection() as connection:
            connection.execute(
                """INSERT INTO main_force_bars
                    (stock_code, trade_date, interval, bar_ts, main_buy_volume, main_sell_volume,
                     main_net_volume, main_buy_amount, main_sell_amount, main_net_amount,
                     main_tick_count, updated_at)
                    VALUES ('2330', ?, '5m', ?, 999, 0, 999, 0, 0, 0, 0, ?)""",
                (taipei_trade_date(after_hours_ts), after_hours_ts, "2026-08-11T14:30:00+08:00"),
            )
        self.assertEqual(len(load_main_force_bars("2330", "5m", days=400)), 2)

        purged = purge_out_of_session_bars()

        self.assertEqual(purged, 1)
        rows = load_main_force_bars("2330", "5m", days=400)
        self.assertEqual([row["ts"] for row in rows], [BASE_TS])
        self.assertEqual(purge_out_of_session_bars(), 0)  # 冪等：清完之後再跑不會再刪

    def test_collector_snapshots_all_active_codes_and_intervals(self):
        bar = {
            "ts": BASE_TS,
            "main_buy_volume": 3,
            "main_sell_volume": 1,
            "main_force_available": True,
        }

        class Service:
            def get_active_stock_codes(self):
                return ["2330", "2317"]

        class Hub:
            def get_live_bars_1m(self, code):
                return [bar]

            def get_live_bars(self, code):
                return [bar]

        result = collect_once(service=Service(), hub=Hub())
        self.assertEqual(result, {"stockCount": 2, "saved1m": 2, "saved5m": 2})
        self.assertEqual(main_force_storage_status()["barCount"], 4)

    def test_collector_only_rewrites_latest_bars(self):
        bars = [{
            "ts": BASE_TS + offset * 60_000,
            "main_buy_volume": offset + 1,
            "main_sell_volume": 0,
            "main_force_available": True,
        } for offset in range(5)]

        class Service:
            def get_active_stock_codes(self):
                return ["2330"]

        class Hub:
            def get_live_bars_1m(self, code):
                return bars

            def get_live_bars(self, code):
                return bars

        result = collect_once(service=Service(), hub=Hub())
        # 5 分K 寫最後兩根；1 分K 多寫一根（2026-12-21：一輪超過 60 秒時，上上一分鐘最後幾秒才不會漏寫）
        self.assertEqual(result, {"stockCount": 1, "saved1m": 3, "saved5m": 2})
        self.assertEqual([row["ts"] for row in load_main_force_bars("2330", "1m")], [bar["ts"] for bar in bars[-3:]])

    def test_collector_marks_partial_first_bar_from_hub(self):
        # 2026-12-21 使用者（後端存內外盤）：重新部署後 Hub 的第一根只收到後半段 → 落盤時標成不完整，蓋掉重啟前存的半根
        bars_1m = [{"ts": BASE_TS + offset * 60_000, "main_force_available": True, "main_buy_volume": 1,
                    "buy_volume": 4, "sell_volume": 2, "neutral_volume": 0} for offset in range(2)]
        bars_5m = [{"ts": BASE_TS, "main_force_available": True, "main_buy_volume": 1,
                    "buy_volume": 8, "sell_volume": 3, "neutral_volume": 0}]
        save_main_force_bars("9101", "5m", [{**bars_5m[0], "buy_volume": 50, "sell_volume": 40}])   # 重啟前存的那半根

        class Service:
            def get_active_stock_codes(self):
                return ["9101"]

        class Hub:
            def get_live_bars_1m(self, code):
                return bars_1m

            def get_live_bars(self, code):
                return bars_5m

            def io_partial_bar_ts(self, code, interval):
                return BASE_TS

        collect_once(service=Service(), hub=Hub())
        self.assertEqual(self._io_columns("9101", "1m"), [(BASE_TS, 0, 0, 0, -1), (BASE_TS + 60_000, 4, 2, 0, 1)])
        self.assertEqual(self._io_columns("9101", "5m"), [(BASE_TS, 50, 40, 0, -1)])
        self.assertNotIn("io_partial", bars_1m[0])                               # Hub 給的即時 K 棒不被改到
        self.assertNotIn("buy_volume", load_main_force_bars("9101", "5m", days=400)[0])

    def test_ranking_orders_by_absolute_net_volume_desc(self):
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_force_available": True,
        }])
        save_main_force_bars("2317", "5m", [{
            "ts": base_ts, "main_buy_volume": 5, "main_sell_volume": 300,
            "main_force_available": True,
        }])
        save_main_force_bars("1101", "5m", [{
            "ts": base_ts, "main_buy_volume": 20, "main_sell_volume": 15,
            "main_force_available": True,
        }])

        ranking = load_main_force_ranking(trade_date, interval="5m", limit=2)

        self.assertEqual([row["code"] for row in ranking], ["2317", "2330"])
        self.assertEqual(ranking[0]["side"], "sell")
        self.assertEqual(ranking[0]["netVolume"], -295)
        self.assertEqual(ranking[0]["buyVolume"], 5)
        self.assertEqual(ranking[0]["sellVolume"], 300)
        self.assertEqual(ranking[1]["side"], "buy")
        self.assertEqual(ranking[1]["netVolume"], 90)

    def test_ranking_includes_net_amount_in_dollars(self):
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_buy_amount": 40_000_000, "main_sell_amount": 5_000_000,
            "main_force_available": True,
        }])

        ranking = {row["code"]: row for row in load_main_force_ranking(trade_date, interval="5m")}

        self.assertEqual(ranking["2330"]["netAmount"], 35_000_000)

    def test_ranking_defaults_to_empty_when_no_data_for_date(self):
        self.assertEqual(load_main_force_ranking("2000-01-01"), [])

    def test_latest_trade_date_with_data_looks_back_across_all_stocks(self):
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_force_available": True,
        }])
        self.assertEqual(latest_trade_date_with_data("2026-09-24"), trade_date)
        self.assertIsNone(latest_trade_date_with_data(trade_date))  # 不含當天
        self.assertIsNone(latest_trade_date_with_data("2026-09-24", interval="1m"))

    def test_latest_trade_date_with_data_is_remembered_until_a_new_day_is_written(self):
        import main_force_store
        from unittest.mock import patch

        trade_date = taipei_trade_date(BASE_TS)
        bar = {"main_buy_volume": 100, "main_sell_volume": 10, "main_force_available": True}
        save_main_force_bars("2330", "5m", [{"ts": BASE_TS, **bar}])
        far = "2099-01-01"
        self.assertEqual(latest_trade_date_with_data(far), trade_date)
        # 第二次不查資料庫（要掃整張表）：把連線換成會丟錯的，照樣答得出來
        with patch.object(main_force_store.database, "get_connection", side_effect=AssertionError("不該再查")):
            self.assertEqual(latest_trade_date_with_data(far), trade_date)
            with self.assertRaises(AssertionError):   # 1 分K 不記（版本只跟 5 分K 走）
                latest_trade_date_with_data(far, interval="1m")
        # 多出一個新的日子 → 版本變了 → 重查，答案跟著變
        next_ts = BASE_TS + 86400 * 1000 * 3
        save_main_force_bars("2330", "5m", [{"ts": next_ts, **bar}])
        self.assertEqual(latest_trade_date_with_data(far), taipei_trade_date(next_ts))
        # 記太久（6 小時）也重查
        with patch.object(main_force_store, "LATEST_DATE_MEMO_SECONDS", 0.0), \
                patch.object(main_force_store.database, "get_connection", side_effect=AssertionError("有重查")):
            with self.assertRaises(AssertionError):
                latest_trade_date_with_data(far)

    def test_ranking_codes_filter_keeps_only_listed_codes(self):
        # 收集器會追蹤任何開過圖的股票（含 ETF），排行端點用 codes 限縮在官方族群範圍。
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        for code, buy in (("2330", 100), ("00632R", 500), ("00991A", 400)):
            save_main_force_bars(code, "5m", [{
                "ts": base_ts, "main_buy_volume": buy, "main_sell_volume": 0,
                "main_force_available": True,
            }])
        unfiltered = [row["code"] for row in load_main_force_ranking(trade_date, interval="5m")]
        self.assertEqual(unfiltered, ["00632R", "00991A", "2330"])
        filtered = [row["code"] for row in load_main_force_ranking(trade_date, interval="5m", codes={"2330", "2317"})]
        self.assertEqual(filtered, ["2330"])
        self.assertEqual(load_main_force_ranking(trade_date, interval="5m", codes=set()), [])

    def test_ranking_includes_official_strength_pct_and_label(self):
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_buy_amount": 40_000_000, "main_sell_amount": 5_000_000,
            "total_amount": 200_000_000, "main_force_available": True,
        }])

        ranking = {row["code"]: row for row in load_main_force_ranking(trade_date, interval="5m")}

        # (40,000,000-5,000,000)/200,000,000*100 = 17.5%；達+12%正式門檻，未達28%強力
        self.assertEqual(ranking["2330"]["strengthPct"], 17.5)
        self.assertEqual(ranking["2330"]["holderLabel"], "盤中大戶偏買")

    def test_holder_timeline_keeps_morning_entries(self):
        """2026-10-13 使用者：盤中大戶力多／空只剩收盤那一刻的名單——早上進過名單、後來掉出去的也要找得到，時間＝第一次進名單。"""
        trade_date = taipei_trade_date(BASE_TS)
        step = 5 * 60 * 1000

        def bar(i, buy, sell, buy_amt, sell_amt, total):
            return {"ts": BASE_TS + i * step, "main_buy_volume": buy, "main_sell_volume": sell, "main_buy_amount": buy_amt,
                    "main_sell_amount": sell_amt, "total_amount": total, "main_force_available": True}

        # 2330：第 1 根 +300、第 2 根 +300（累計 600 ≥ 500 → 10:05 進多方）、第 3 根 −200（累計 400，收盤掉出去）
        save_main_force_bars("2330", "5m", [
            bar(0, 300, 0, 30_000_000, 0, 100_000_000),
            bar(1, 300, 0, 30_000_000, 0, 200_000_000),
            bar(2, 0, 200, 0, 20_000_000, 300_000_000),
        ])
        # 2317：一路賣，第 1 根就 −600 → 進空方，收盤還在
        save_main_force_bars("2317", "5m", [bar(0, 0, 600, 0, 50_000_000, 100_000_000), bar(1, 0, 100, 0, 5_000_000, 150_000_000)])
        # 1101：只有 +100，沒進名單
        save_main_force_bars("1101", "5m", [bar(0, 100, 0, 1_000_000, 0, 50_000_000)])

        timeline = load_holder_timeline(trade_date, interval="5m")
        self.assertEqual(set(timeline), {"2330", "2317"})
        bull = timeline["2330"]["bull"]
        self.assertEqual(bull["firstTs"], BASE_TS + step)
        self.assertEqual(bull["firstPct"], 30.0)            # 60,000,000 ÷ 200,000,000
        self.assertEqual((bull["peakPct"], bull["peakTs"]), (30.0, BASE_TS + step))
        self.assertFalse(bull["still"])                      # 收盤累計只剩 400 張
        self.assertNotIn("bear", timeline["2330"])
        bear = timeline["2317"]["bear"]
        self.assertEqual(bear["firstTs"], BASE_TS)
        self.assertEqual(bear["firstPct"], -50.0)
        self.assertTrue(bear["still"])
        self.assertEqual(set(load_holder_timeline(trade_date, interval="5m", codes={"2317"})), {"2317"})

    def test_holder_timeline_hot_times_for_strong_and_weak_stocks(self):
        """2026-10-13 使用者：今日強勢股要有發生時間——大戶力 ≥ +10% 第一次到的時間、這一次站上的時間（不管 500 張門檻）。"""
        trade_date = taipei_trade_date(BASE_TS)
        step = 5 * 60 * 1000

        def bar(i, buy_amt, sell_amt, total):
            return {"ts": BASE_TS + i * step, "main_buy_volume": 10, "main_sell_volume": 0, "main_buy_amount": buy_amt,
                    "main_sell_amount": sell_amt, "total_amount": total, "main_force_available": True}

        # 3287：累計 +20%（第 0 根）→ +5%（第 1 根，跌破）→ +12%（第 2 根，站回來）→ 最後還在：First＝第 0 根、Since＝第 2 根
        save_main_force_bars("3287", "5m", [
            bar(0, 2_000_000, 0, 10_000_000),
            bar(1, 0, 1_500_000, 10_000_000),
            bar(2, 1_900_000, 0, 20_000_000),
        ])
        # 6488：一路賣到 −15%，最後還在
        save_main_force_bars("6488", "5m", [bar(0, 0, 1_500_000, 10_000_000)])
        # 2330：+12% 後跌回 +3%，最後不在：Since＝None
        save_main_force_bars("2330", "5m", [bar(0, 1_200_000, 0, 10_000_000), bar(1, 0, 900_000, 10_000_000)])

        timeline = load_holder_timeline(trade_date, interval="5m")
        self.assertEqual(timeline["3287"]["hot"], {"upFirst": BASE_TS, "upSince": BASE_TS + 2 * step, "downFirst": None, "downSince": None})
        self.assertNotIn("bull", timeline["3287"])           # 沒到 500 張，不算進盤中大戶力名單
        self.assertEqual(timeline["6488"]["hot"]["downSince"], BASE_TS)
        self.assertEqual((timeline["2330"]["hot"]["upFirst"], timeline["2330"]["hot"]["upSince"]), (BASE_TS, None))

    def test_ranking_strength_pct_is_none_without_turnover_data(self):
        # 舊資料沒有total_amount欄位（或這個bar沒有主力金額），無法算百分比。
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_force_available": True,
        }])

        ranking = {row["code"]: row for row in load_main_force_ranking(trade_date, interval="5m")}

        self.assertIsNone(ranking["2330"]["strengthPct"])
        self.assertIsNone(ranking["2330"]["holderLabel"])

    def test_ranking_label_is_none_below_eligibility_even_if_pct_crosses_threshold(self):
        # 百分比達12%以上，但累計成交額沒有達1億元的門檻，不算正式訊號。
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_buy_amount": 4_000_000, "main_sell_amount": 500_000,
            "total_amount": 10_000_000, "main_force_available": True,
        }])

        ranking = {row["code"]: row for row in load_main_force_ranking(trade_date, interval="5m")}

        self.assertEqual(ranking["2330"]["strengthPct"], 35.0)
        self.assertIsNone(ranking["2330"]["holderLabel"])

    def test_ranking_includes_stock_name_when_available_and_falls_back_to_code(self):
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_force_available": True,
        }])
        save_main_force_bars("9999", "5m", [{
            "ts": base_ts, "main_buy_volume": 50, "main_sell_volume": 0,
            "main_force_available": True,
        }])
        with database.get_connection() as connection:
            connection.execute(
                "INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, ?, ?)",
                ("2330", "台積電", "TSE", "2026-09-18T00:00:00+00:00"),
            )

        ranking = {row["code"]: row for row in load_main_force_ranking(trade_date, interval="5m")}

        self.assertEqual(ranking["2330"]["name"], "台積電")
        self.assertEqual(ranking["9999"]["name"], "9999")

    def test_load_daily_main_force_net_aggregates_per_trade_date(self):
        base_ts = BASE_TS
        day2_ts = base_ts + 86_400_000 * 3
        trade_date1 = taipei_trade_date(base_ts)
        trade_date2 = taipei_trade_date(day2_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 100, "main_sell_volume": 10,
            "main_force_available": True,
        }, {
            "ts": base_ts + 300_000, "main_buy_volume": 20, "main_sell_volume": 5,
            "main_force_available": True,
        }])
        save_main_force_bars("2330", "5m", [{
            "ts": day2_ts, "main_buy_volume": 3, "main_sell_volume": 50,
            "main_force_available": True,
        }])

        result = load_daily_main_force_net("2330")

        self.assertEqual(result[trade_date1], 105)  # (100-10) + (20-5)
        self.assertEqual(result[trade_date2], -47)  # 3-50
        self.assertEqual(len(result), 2)

    def test_load_daily_main_force_net_empty_for_untracked_code(self):
        self.assertEqual(load_daily_main_force_net("9999"), {})

    def test_load_daily_main_force_net_amount_aggregates_per_trade_date(self):
        base_ts = BASE_TS
        day2_ts = base_ts + 86_400_000 * 3
        trade_date1 = taipei_trade_date(base_ts)
        trade_date2 = taipei_trade_date(day2_ts)
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_amount": 1_000_000, "main_sell_amount": 100_000,
            "main_force_available": True,
        }, {
            "ts": base_ts + 300_000, "main_buy_amount": 200_000, "main_sell_amount": 50_000,
            "main_force_available": True,
        }])
        save_main_force_bars("2330", "5m", [{
            "ts": day2_ts, "main_buy_amount": 30_000, "main_sell_amount": 500_000,
            "main_force_available": True,
        }])

        result = load_daily_main_force_net_amount("2330")

        self.assertEqual(result[trade_date1], 1_050_000)  # (1,000,000-100,000)+(200,000-50,000)
        self.assertEqual(result[trade_date2], -470_000)  # 30,000-500,000
        self.assertEqual(len(result), 2)

    def test_load_daily_big_amounts_only_full_days_with_teacher_data(self):
        base_ts = BASE_TS
        day2_ts = base_ts + 86_400_000 * 3
        day3_ts = base_ts + 86_400_000 * 4
        d1, d2, d3 = taipei_trade_date(base_ts), taipei_trade_date(day2_ts), taipei_trade_date(day3_ts)
        # 第一天：兩根都有老師版 → 彙總買賣金額；第二天：沒有老師版欄位（還沒開始存）；第三天：一根有、一根沒有（半天）→ 都不給
        save_main_force_bars("2330", "5m", [
            {"ts": base_ts, "main_force_available": True, "big_buy_amount": 5_000_000, "big_sell_amount": 1_000_000},
            {"ts": base_ts + 300_000, "main_force_available": True, "big_buy_amount": 2_000_000, "big_sell_amount": 500_000},
        ])
        save_main_force_bars("2330", "5m", [{"ts": day2_ts, "main_buy_volume": 3, "main_sell_volume": 50, "main_force_available": True}])
        save_main_force_bars("2330", "5m", [
            {"ts": day3_ts, "main_force_available": True, "big_buy_amount": 1_000_000, "big_sell_amount": 0},
            {"ts": day3_ts + 300_000, "main_buy_volume": 1, "main_sell_volume": 0, "main_force_available": True},
        ])

        result = load_daily_big_amounts("2330")

        self.assertEqual(result, {d1: (7_000_000.0, 1_500_000.0)})
        self.assertNotIn(d2, result)
        self.assertNotIn(d3, result)
        self.assertEqual(load_daily_big_amounts("9999"), {})

    def test_daily_bars_endpoint_carries_teacher_big_net(self):
        from fastapi.testclient import TestClient

        import persistent_app

        d1 = taipei_trade_date(BASE_TS)
        save_main_force_bars("2330", "5m", [
            {"ts": BASE_TS, "main_force_available": True, "main_buy_volume": 30, "main_sell_volume": 10, "big_buy_amount": 5_000_000, "big_sell_amount": 1_000_000},
            {"ts": BASE_TS + 300_000, "main_force_available": True, "main_buy_volume": 5, "main_sell_volume": 0, "big_buy_amount": 2_000_000, "big_sell_amount": 500_000},
        ])
        with database.get_connection() as connection:
            for day, close in ((d1, 100.0), ("2026-08-12", 101.0)):
                connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   ("2330", day + "T00:00:00+00:00", close, close, close, close, 1000))
        bars = {b["ts"][:10]: b for b in TestClient(persistent_app.app).get("/api/hub/bars1d/2330").json()["bars"]}
        self.assertEqual(bars[d1]["mainNet"], 25)                                 # 單筆 20 張版（原本就有）
        self.assertEqual(bars[d1]["bigNet"], round((7_000_000 - 1_500_000) / (100.0 * 1000), 1))   # 老師版：金額 ÷（收盤價 × 1000）＝ 55.0 張
        self.assertIsNone(bars["2026-08-12"]["bigNet"])                           # 沒有老師版資料的日子是 None，不是 0

    def _io_columns(self, code, interval="5m"):
        with database.get_connection() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT bar_ts, buy_volume, sell_volume, neutral_volume, io_available FROM main_force_bars "
                "WHERE stock_code = ? AND interval = ? ORDER BY bar_ts", (code, interval)).fetchall()]

    def test_io_volumes_round_trip(self):
        """2026-12-21 使用者：後端存內外盤——每根 K 的全部外盤／內盤／中性量存進去、讀得回來。"""
        save_main_force_bars("9101", "5m", [{
            "ts": BASE_TS, "main_force_available": True, "main_buy_volume": 30, "main_sell_volume": 10,
            "buy_volume": 820, "sell_volume": 640, "neutral_volume": 15,
        }])
        rows = load_main_force_bars("9101", "5m", days=400)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["buy_volume"], rows[0]["sell_volume"], rows[0]["neutral_volume"]), (820, 640, 15))
        self.assertEqual(rows[0]["main_net_volume"], 20)                     # 主力欄位照舊
        self.assertEqual(self._io_columns("9101"), [(BASE_TS, 820, 640, 15, 1)])

    def test_bar_without_io_keys_loads_without_io_and_is_not_available(self):
        # 沒有內外盤欄位（或只有外盤沒有內盤）的 K 棒：存成 io_available=0，讀回來不給內外盤鍵，不能當成真的 0
        # 內外盤數字壞掉：主力欄位照存，只當這根沒有內外盤
        saved = save_main_force_bars("9101", "5m", [
            {"ts": BASE_TS, "main_force_available": True, "main_buy_volume": 3, "main_sell_volume": 1},
            {"ts": BASE_TS + 300_000, "main_force_available": True, "buy_volume": 50},
            {"ts": BASE_TS + 600_000, "main_force_available": True, "main_buy_volume": 4, "buy_volume": "x", "sell_volume": 5},
            {"ts": BASE_TS + 900_000, "main_force_available": True, "sell_volume": 40},   # 只有內盤沒有外盤：一樣當沒有
        ])
        self.assertEqual(saved, 4)
        rows = load_main_force_bars("9101", "5m", days=400)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2]["main_buy_volume"], 4)
        for row in rows:
            for key in ("buy_volume", "sell_volume", "neutral_volume"):
                self.assertNotIn(key, row)
        self.assertEqual([r[1:] for r in self._io_columns("9101")], [(0, 0, 0, 0)] * 4)

    def test_upsert_without_io_keys_keeps_earlier_io(self):
        save_main_force_bars("9101", "5m", [{
            "ts": BASE_TS, "main_force_available": True, "main_buy_volume": 5, "main_sell_volume": 0,
            "buy_volume": 300, "sell_volume": 200, "neutral_volume": 4,
        }])
        # 同一根再寫一次但沒有內外盤欄位：主力欄位照常更新，內外盤保留先前存的
        save_main_force_bars("9101", "5m", [{
            "ts": BASE_TS, "main_force_available": True, "main_buy_volume": 9, "main_sell_volume": 2,
        }])
        rows = load_main_force_bars("9101", "5m", days=400)
        self.assertEqual(rows[0]["main_net_volume"], 7)
        self.assertEqual((rows[0]["buy_volume"], rows[0]["sell_volume"], rows[0]["neutral_volume"]), (300, 200, 4))
        self.assertEqual(self._io_columns("9101"), [(BASE_TS, 300, 200, 4, 1)])

    def test_upsert_with_io_overwrites_earlier_io(self):
        save_main_force_bars("9101", "1m", [{
            "ts": BASE_TS, "main_force_available": True, "buy_volume": 10, "sell_volume": 5, "neutral_volume": 1,
        }])
        save_main_force_bars("9101", "1m", [{
            "ts": BASE_TS, "main_force_available": True, "buy_volume": 25, "sell_volume": 12,
        }])
        rows = load_main_force_bars("9101", "1m", days=400)
        self.assertEqual((rows[0]["buy_volume"], rows[0]["sell_volume"], rows[0]["neutral_volume"]), (25, 12, 0))
        # 先沒有、後來有：io_available 變 1
        save_main_force_bars("9202", "1m", [{"ts": BASE_TS, "main_force_available": True}])
        save_main_force_bars("9202", "1m", [{"ts": BASE_TS, "main_force_available": True, "buy_volume": 7, "sell_volume": 8}])
        self.assertEqual(self._io_columns("9202", "1m"), [(BASE_TS, 7, 8, 0, 1)])

    def test_load_daily_io_volumes_only_full_days_with_io_data(self):
        days = [DAY_OPEN_TS + 86_400_000 * offset for offset in (0, 1, 2, 3, 6)]
        d1, d2, d3, d4, d5 = (taipei_trade_date(ts) for ts in days)
        # d1：一整天 54 根都有內外盤 → 加總（第一根量不一樣，確認是真的加總）
        bars = full_day_5m(days[0], buy=10, sell=5)
        bars[0] = {**bars[0], "buy_volume": 100, "sell_volume": 40}
        save_main_force_bars("9101", "5m", bars)
        # d2：54 根但有一根沒有內外盤欄位（欄位上線前寫的）→ 不給
        bars = full_day_5m(days[1])
        del bars[10]["buy_volume"]
        save_main_force_bars("9101", "5m", bars)
        # d3：只存了 11:00 以後（盤中才訂閱、或重新部署停掉前面那段）：每根都有內外盤，但根數不滿 → 不給
        save_main_force_bars("9101", "5m", full_day_5m(days[2])[24:])
        # d4：中間少一根（重新部署停掉一整根）→ 不給
        save_main_force_bars("9101", "5m", full_day_5m(days[3])[:30] + full_day_5m(days[3])[31:])
        # d5：54 根都在，但重新部署後的第一根只收到一部分 → 不給
        bars = full_day_5m(days[4])
        bars[20] = {**bars[20], "io_partial": True}
        save_main_force_bars("9101", "5m", bars)

        result = load_daily_io_volumes("9101")

        self.assertEqual(result, {d1: (10 * 53 + 100, 5 * 53 + 40)})
        for day in (d2, d3, d4, d5):
            self.assertNotIn(day, result)
        self.assertEqual(load_daily_io_volumes("9101", interval="1m"), {})
        self.assertEqual(load_daily_io_volumes("9999"), {})
        with self.assertRaises(ValueError):
            load_daily_io_volumes("9101", interval="1d")

    def test_load_daily_io_volumes_one_minute_needs_270_bars(self):
        bars = [{"ts": DAY_OPEN_TS + index * 60_000, "main_force_available": True, "buy_volume": 2, "sell_volume": 1}
                for index in range(270)]   # 09:00～13:29
        save_main_force_bars("9101", "1m", bars[:-1])
        self.assertEqual(load_daily_io_volumes("9101", interval="1m"), {})
        save_main_force_bars("9101", "1m", bars[-1:])
        self.assertEqual(load_daily_io_volumes("9101", interval="1m"), {taipei_trade_date(BASE_TS): (540, 270)})

    def test_partial_bar_hides_io_until_complete_data_overwrites_it(self):
        # 2026-12-21 使用者（後端存內外盤）：重新部署後第一根只收到後半段逐筆 → 蓋掉重啟前存的半根、標成不完整
        save_main_force_bars("9101", "5m", [{
            "ts": BASE_TS, "main_force_available": True, "main_buy_volume": 5, "buy_volume": 300, "sell_volume": 200,
        }])
        save_main_force_bars("9101", "5m", [{
            "ts": BASE_TS, "main_force_available": True, "main_buy_volume": 7, "buy_volume": 40, "sell_volume": 10,
            "io_partial": True,
        }])
        rows = load_main_force_bars("9101", "5m", days=400)
        self.assertEqual(rows[0]["main_buy_volume"], 7)                     # 主力欄位照舊更新
        for key in ("buy_volume", "sell_volume", "neutral_volume"):
            self.assertNotIn(key, rows[0])
        self.assertEqual(self._io_columns("9101")[0][4], -1)
        # 之後沒有內外盤欄位的寫入：維持不完整
        save_main_force_bars("9101", "5m", [{"ts": BASE_TS, "main_force_available": True, "main_buy_volume": 8}])
        self.assertEqual(self._io_columns("9101")[0][4], -1)
        # 歷史逐筆（整根完整）再寫一次：恢復
        save_main_force_bars("9101", "5m", [{
            "ts": BASE_TS, "main_force_available": True, "buy_volume": 320, "sell_volume": 210, "neutral_volume": 3,
        }])
        self.assertEqual(self._io_columns("9101"), [(BASE_TS, 320, 210, 3, 1)])
        # 沒有先前資料就直接是不完整的：存成 -1、數字 0
        save_main_force_bars("9202", "5m", [{"ts": BASE_TS, "main_force_available": True, "buy_volume": 9, "sell_volume": 9,
                                             "io_partial": True}])
        self.assertEqual(self._io_columns("9202"), [(BASE_TS, 0, 0, 0, -1)])
        self.assertNotIn("buy_volume", load_main_force_bars("9202", "5m", days=400)[0])

    def test_mark_io_partial_marks_only_that_bar_without_touching_input(self):
        bars = [{"ts": BASE_TS, "buy_volume": 1}, {"ts": BASE_TS + 300_000, "buy_volume": 2}]
        marked = main_force_store.mark_io_partial(bars, BASE_TS + 300_000)
        self.assertEqual(marked, [bars[0], {"ts": BASE_TS + 300_000, "buy_volume": 2, "io_partial": True}])
        self.assertNotIn("io_partial", bars[1])
        for partial_ts in (None, True, "x"):
            self.assertEqual(main_force_store.mark_io_partial(bars, partial_ts), bars)

    def test_old_schema_table_gets_io_columns_and_old_rows_load_without_io(self):
        # 線上資料庫是這欄位上線前建的表：_ensure_table 要用 ALTER TABLE 補欄位，舊列讀回來沒有內外盤鍵
        with database.get_connection() as connection:
            connection.executescript(
                """
                CREATE TABLE main_force_bars (
                    stock_code TEXT NOT NULL, trade_date TEXT NOT NULL, interval TEXT NOT NULL, bar_ts INTEGER NOT NULL,
                    main_buy_volume INTEGER NOT NULL DEFAULT 0, main_sell_volume INTEGER NOT NULL DEFAULT 0,
                    main_net_volume INTEGER NOT NULL DEFAULT 0, main_buy_amount REAL NOT NULL DEFAULT 0,
                    main_sell_amount REAL NOT NULL DEFAULT 0, main_net_amount REAL NOT NULL DEFAULT 0,
                    main_tick_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
                    total_amount REAL NOT NULL DEFAULT 0, big_buy_amount REAL NOT NULL DEFAULT 0,
                    big_sell_amount REAL NOT NULL DEFAULT 0, big_available INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (stock_code, interval, bar_ts)
                );
                """
            )
            connection.execute(
                """INSERT INTO main_force_bars (stock_code, trade_date, interval, bar_ts, main_buy_volume, main_sell_volume,
                       main_net_volume, updated_at) VALUES ('9101', ?, '5m', ?, 12, 2, 10, '2026-08-11T10:05:00+08:00')""",
                (taipei_trade_date(BASE_TS), BASE_TS),
            )
        with patch.object(main_force_store, "_table_ready_path", None):
            rows = load_main_force_bars("9101", "5m", days=400)
            with database.get_connection() as connection:
                columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(main_force_bars)").fetchall()}
            self.assertTrue({"buy_volume", "sell_volume", "neutral_volume", "io_available"} <= columns)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["main_net_volume"], 10)
            self.assertNotIn("buy_volume", rows[0])
            self.assertEqual(self._io_columns("9101"), [(BASE_TS, 0, 0, 0, 0)])
            self.assertEqual(load_daily_io_volumes("9101"), {})
            # 補完欄位後，新資料照常寫進去；舊那根沒內外盤，所以那天仍然不給日彙總
            save_main_force_bars("9101", "5m", [{
                "ts": BASE_TS + 300_000, "main_force_available": True, "buy_volume": 9, "sell_volume": 4,
            }])
            rows = load_main_force_bars("9101", "5m", days=400)
            self.assertEqual([("buy_volume" in r) for r in rows], [False, True])
            self.assertEqual(load_daily_io_volumes("9101"), {})

    def test_daily_bars_endpoint_carries_io_net(self):
        from fastapi.testclient import TestClient

        import persistent_app

        d1 = taipei_trade_date(BASE_TS)
        d2 = taipei_trade_date(DAY_OPEN_TS + 86_400_000)
        bars = full_day_5m(DAY_OPEN_TS, buy=10, sell=8, main_buy_volume=1, main_sell_volume=0)
        bars[0] = {**bars[0], "main_buy_volume": 30, "main_sell_volume": 10, "buy_volume": 500, "sell_volume": 320}
        save_main_force_bars("9101", "5m", bars)
        # d2：只存了半天（每根都有內外盤），不能給少算的數字
        save_main_force_bars("9101", "5m", full_day_5m(DAY_OPEN_TS + 86_400_000)[27:])
        with database.get_connection() as connection:
            for day, close in ((d1, 100.0), (d2, 101.0), ("2026-08-13", 102.0)):
                connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   ("9101", day + "T00:00:00+00:00", close, close, close, close, 1000))
        client = TestClient(persistent_app.app)
        bars = {b["ts"][:10]: b for b in client.get("/api/hub/bars1d/9101").json()["bars"]}
        self.assertEqual((bars[d1]["ioBuy"], bars[d1]["ioSell"], bars[d1]["ioNet"]), (1030, 744, 286))
        self.assertEqual(bars[d1]["mainNet"], 20 + 53)                             # 原本的欄位不受影響
        self.assertIsNone(bars[d1]["bigNet"])
        for day in (d2, "2026-08-13"):
            for key in ("ioBuy", "ioSell", "ioNet"):
                self.assertIsNone(bars[day][key])                                  # 半天、沒有內外盤資料的日子是 None，不是 0

        # 還原日線（adjusted=1）：開高低收量照還原，內外盤張數原樣帶過去（跟 mainNet 一樣不調整）
        with patch("price_adjust.load_events", return_value={"9101": [("2026-08-12", 0.5)]}), \
                patch("dividend_adjust.load_events", return_value={}):
            data = client.get("/api/hub/bars1d/9101?adjusted=1").json()
        adjusted = {b["ts"][:10]: b for b in data["bars"]}
        self.assertTrue(data["adjusted"])
        self.assertEqual(adjusted[d1]["close"], 50.0)
        self.assertEqual((adjusted[d1]["ioBuy"], adjusted[d1]["ioSell"], adjusted[d1]["ioNet"]), (1030, 744, 286))
        self.assertIsNone(adjusted[d2]["ioNet"])

    def test_daily_bars_endpoint_carries_short_balance_and_thousand_lot(self):
        """融券餘額照日期帶；千張大戶每根帶「那天以前最近一次結算」的數字，第一次結算以前是 None。"""
        from fastapi.testclient import TestClient

        import fundamentals_daily
        import margin_balance
        import persistent_app

        days = ["2026-08-06", "2026-08-07", "2026-08-10", "2026-08-13", "2026-08-14", "2026-08-17"]
        with database.get_connection() as connection:
            margin_balance._schema(connection)
            for day in days:
                connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   ("9102", day + "T00:00:00+00:00", 50.0, 50.0, 50.0, 50.0, 1000))
            connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('9104', '2026-08-14T00:00:00+00:00', 9, 9, 9, 9, 1)")
            for day, short in (("2026-08-10", 300), ("2026-08-13", 0)):
                connection.execute("INSERT INTO margin_daily (trade_date, stock_code, market, margin_buy, margin_sell, margin_repay, margin_prev, margin_balance, "
                                   "margin_limit, short_balance, source, updated_at) VALUES (?, '9102', 'TSE', 0, 0, 0, 0, 5000, 0, ?, 'test', 'x')", (day, short))
        fundamentals_daily.save_tdcc("2026-08-07", [("9102", 15, 12, 40_000_000, 40.5), ("9102", 17, 9000, 100_000_000, 100.0), ("9103", 15, 3, 1, 9.9)])
        fundamentals_daily.save_tdcc("2026-08-14", [("9102", 15, 13, 41_000_000, 41.25), ("9102", 14, 5, 1, 1.0)])
        self.assertEqual(fundamentals_daily.thousand_lot_weekly("9102"), [("2026-08-07", 40.5, 12), ("2026-08-14", 41.25, 13)])
        self.assertEqual(fundamentals_daily.thousand_lot_weekly("9199"), [])
        client = TestClient(persistent_app.app)
        bars = {b["ts"][:10]: b for b in client.get("/api/hub/bars1d/9102").json()["bars"]}
        self.assertEqual([bars[d]["shortBal"] for d in days], [None, None, 300, 0, None, None])      # 0 張是 0，不是 None
        self.assertEqual([bars[d]["marginBal"] for d in days], [None, None, 5000, 5000, None, None])
        self.assertEqual([bars[d]["bigLotPct"] for d in days], [None, 40.5, 40.5, 40.5, 41.25, 41.25])
        self.assertEqual([bars[d]["bigLotN"] for d in days], [None, 12, 12, 12, 13, 13])
        self.assertEqual([bars[d]["bigLotDate"] for d in days], [None, "2026-08-07", "2026-08-07", "2026-08-07", "2026-08-14", "2026-08-14"])
        # 春節前只結算不交易的日子（2026-02-12、02-13 休市）：那週的結算算在前一個交易日 02-11 那根，不跟下一週併在一起
        with database.get_connection() as connection:
            for day in ("2026-02-10", "2026-02-11", "2026-02-23", "2026-02-26"):
                connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('9105', ?, 9, 9, 9, 9, 1)", (day + "T00:00:00+00:00",))
        for day, pct in (("2026-02-06", 30.0), ("2026-02-13", 31.0), ("2026-02-26", 32.0)):
            fundamentals_daily.save_tdcc(day, [("9105", 15, 5, 1, pct)])
        got = [(b["ts"][:10], b["bigLotPct"], b["bigLotDate"]) for b in client.get("/api/hub/bars1d/9105").json()["bars"]]
        self.assertEqual(got, [("2026-02-10", 30.0, "2026-02-06"), ("2026-02-11", 31.0, "2026-02-13"), ("2026-02-23", 31.0, "2026-02-13"), ("2026-02-26", 32.0, "2026-02-26")])
        other = client.get("/api/hub/bars1d/9104").json()["bars"]                                     # 別檔沒有集保、融券資料：欄位在、都是 None
        self.assertEqual([(b["bigLotPct"], b["bigLotN"], b["bigLotDate"], b["shortBal"]) for b in other], [(None, None, None, None)])

    def test_daily_bars_endpoint_carries_lending_balance(self):
        """借券賣出餘額（張）：資料庫存的是股，照日期帶；0 是 0、沒有收到的日子和沒有這檔的是 None。查一檔要走代號索引。"""
        from fastapi.testclient import TestClient

        import persistent_app
        import sbl_balance

        days = ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-28"]
        with database.get_connection() as connection:
            for code in ("9106", "9107"):
                for day in days:
                    connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, 9, 9, 9, 9, 1)", (code, day + "T00:00:00+00:00"))
        sbl_balance.save("2026-12-23", "TSE", [{"code": "9106", "prev": 0, "balance": 1_234_600}], "test")
        sbl_balance.save("2026-12-24", "TSE", [{"code": "9106", "prev": 1_234_600, "balance": 0}, {"code": "9108", "prev": 0, "balance": 5000}], "test")
        client = TestClient(persistent_app.app)
        bars = client.get("/api/hub/bars1d/9106").json()["bars"]
        self.assertEqual([(b["ts"][:10], b["sblBal"]) for b in bars], [(days[0], None), (days[1], 1235), (days[2], 0), (days[3], None)])
        self.assertEqual([b["sblBal"] for b in client.get("/api/hub/bars1d/9107").json()["bars"]], [None] * 4)
        with database.get_connection() as connection:
            plan = " ".join(str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN SELECT trade_date, balance FROM sbl_daily WHERE stock_code = ?", ("9106",)))
        self.assertIn("SEARCH", plan)

    def test_load_daily_main_force_net_amount_empty_for_untracked_code(self):
        self.assertEqual(load_daily_main_force_net_amount("9999"), {})

    def test_previous_trade_date_with_data_finds_most_recent_prior_day(self):
        base_ts = BASE_TS
        day_ms = 24 * 60 * 60 * 1000
        dates = []
        for offset in range(3):
            ts = base_ts + offset * day_ms
            dates.append(taipei_trade_date(ts))
            save_main_force_bars("2330", "5m", [{
                "ts": ts, "main_buy_volume": 1, "main_sell_volume": 0, "main_force_available": True,
            }])
        today = taipei_trade_date(base_ts + 3 * day_ms)

        self.assertEqual(previous_trade_date_with_data("2330", today), dates[-1])
        self.assertEqual(previous_trade_date_with_data("2330", dates[0]), None)
        self.assertIsNone(previous_trade_date_with_data("9999", today))

    def test_list_tracked_stock_codes_returns_sorted_distinct_codes_for_date(self):
        base_ts = BASE_TS
        trade_date = taipei_trade_date(base_ts)
        save_main_force_bars("2330", "1m", [{
            "ts": base_ts, "main_buy_volume": 1, "main_sell_volume": 0, "main_force_available": True,
        }])
        save_main_force_bars("1101", "1m", [{
            "ts": base_ts + 60_000, "main_buy_volume": 1, "main_sell_volume": 0, "main_force_available": True,
        }])
        save_main_force_bars("2330", "5m", [{
            "ts": base_ts, "main_buy_volume": 1, "main_sell_volume": 0, "main_force_available": True,
        }])
        self.assertEqual(list_tracked_stock_codes(trade_date, "1m"), ["1101", "2330"])
        self.assertEqual(list_tracked_stock_codes(trade_date, "5m"), ["2330"])
        self.assertEqual(list_tracked_stock_codes("2000-01-01", "1m"), [])

    def test_prune_old_bars_keeps_only_most_recent_trading_days(self):
        base_ts = BASE_TS
        day_ms = 24 * 60 * 60 * 1000
        dates = []
        for offset in range(6):
            ts = base_ts + offset * day_ms
            dates.append(taipei_trade_date(ts))
            save_main_force_bars("2330", "1m", [{
                "ts": ts, "main_buy_volume": 1, "main_sell_volume": 0, "main_force_available": True,
            }])
        deleted = prune_old_bars(keep_days=4)
        remaining_dates = sorted({row["trade_date"] for row in load_main_force_bars("2330", "1m", days=400)})
        self.assertEqual(remaining_dates, sorted(dates[-4:]))
        self.assertEqual(deleted, 2)

    def test_prune_old_bars_no_op_when_fewer_days_than_keep(self):
        base_ts = BASE_TS
        save_main_force_bars("2330", "1m", [{
            "ts": base_ts, "main_buy_volume": 1, "main_sell_volume": 0, "main_force_available": True,
        }])
        self.assertEqual(prune_old_bars(keep_days=4), 0)


if __name__ == "__main__":
    unittest.main()
