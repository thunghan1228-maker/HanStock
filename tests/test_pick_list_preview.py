"""13:10 尾盤預告名單：今天到 13:10 的 K 棒接在日K 後面、套收盤名單同一套規則；估全天量、13:10 的大盤、前一天的券資比；
存取、跟正式名單對照、排程時間窗、不碰實盤紀錄。"""

from __future__ import annotations

import inspect
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import persistent_app
import pick_list_preview as module
import pick_lists as pl
import stock_groups
import stock_models as sm
from test_pick_lists import idx_rows, long_base, short_base

DAY = "2026-04-24"            # long_base()／short_base() 的最後一天（週五）：當成「今天」
YDAY = "2026-04-23"
DBY = "2026-04-22"             # 昨天的前一個交易日
GROUPS = {"強勢": ["1001", "1002", "1003"]}
NAMES = {"1001": "甲", "1002": "乙", "1003": "丙", "2222": "空"}


def split(s: sm.StockSeries, *, volume: float | None = None, code: str | None = None) -> tuple[sm.StockSeries, dict]:
    """把一檔完整的日K 拆成（到昨天為止的日K, 今天 13:10 的即時 K 棒）。即時量預設＝當天的量 ÷ 估量倍數——估回來剛好是原本那天的量。"""
    bars = list(zip(s.dates, s.open, s.high, s.low, s.close, s.vol))
    hist = sm.StockSeries(code or s.code, bars[:-1], {}, set(), [], {})
    d, o, h, l, c, v = bars[-1]
    return hist, {"date": d, "time": "13:10:02", "open": o, "high": h, "low": l, "close": c,
                  "volume": v / module.VOLUME_SCALE if volume is None else volume, "prevClose": bars[-2][4]}


def universe(*, long_volume: float | None = None) -> tuple[dict[str, sm.StockSeries], dict[str, dict]]:
    """三檔做多條件都符合的（同一個族群，才排得出族群名次）＋一檔做空條件符合的。回（到昨天的日K, 今天的即時 K 棒）。"""
    series, live = {}, {}
    for code in ("1001", "1002", "1003"):
        series[code], live[code] = split(long_base()[0], code=code, volume=long_volume if code == "1001" else None)
    series["2222"], live["2222"] = split(short_base()[0], code="2222")
    return series, live


def index_until_yesterday(above: bool = True) -> list[tuple[str, float]]:
    """加權指數到昨天為止：above＝一路漲到 1078（月線上），False＝一路跌到 1922（月線下）。"""
    return idx_rows([1000.0 + k for k in range(79)] if above else [2000.0 - k for k in range(79)])


def preview(series, live, taiex: float, *, above: bool = True, **kwargs) -> dict:
    return module.preview_lists(series, live, DAY, YDAY, index_until_yesterday(above), taiex, names=NAMES, groups=GROUPS, **kwargs)


def codes(rows: list[dict]) -> list[str]:
    return [r["code"] for r in rows]


class WithTodayTests(unittest.TestCase):
    def test_todays_bar_goes_after_the_daily_bars_with_the_volume_scaled_to_a_full_day(self) -> None:
        hist, bar = split(long_base()[0], volume=500.0)
        got, skipped = module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY)
        s = got["1234"]
        self.assertEqual((s.dates[-1], s.dates[-2], len(s.dates)), (DAY, YDAY, len(hist.dates) + 1))
        self.assertEqual((s.open[-1], s.high[-1], s.low[-1], s.close[-1]), (bar["open"], bar["high"], bar["low"], bar["close"]))
        self.assertAlmostEqual(s.vol[-1], 500.0 * module.VOLUME_SCALE)
        self.assertEqual(skipped, {"noQuote": 0, "halted": 0, "refJump": 0})

    def test_the_history_passed_in_is_not_changed(self) -> None:
        hist, bar = split(long_base()[0])
        hist.margin, hist.margin_days, hist.short, hist.short_days = {YDAY: 100}, {YDAY}, {YDAY: 10}, {YDAY}
        module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY)
        self.assertEqual((hist.dates[-1], hist.margin, hist.margin_days, hist.short, hist.short_days), (YDAY, {YDAY: 100}, {YDAY}, {YDAY: 10}, {YDAY}))

    def test_scale_can_be_set(self) -> None:
        hist, bar = split(long_base()[0], volume=500.0)
        self.assertEqual(module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY, scale=1.0)[0]["1234"].vol[-1], 500.0)

    def test_a_stock_without_a_quote_today_is_left_out(self) -> None:
        hist, bar = split(long_base()[0])
        for quote in (None, {**bar, "date": YDAY}, {**bar, "date": None}, {**bar, "close": None}, {**bar, "open": 0}, {**bar, "volume": 0}, {**bar, "high": "x"}, "x"):
            got, skipped = module.with_today({"1234": hist}, {"1234": quote} if quote is not None else {}, DAY, YDAY)
            self.assertEqual((got, skipped["noQuote"]), ({}, 1), quote)

    def test_a_stock_that_did_not_trade_yesterday_is_left_out(self) -> None:
        # prepare_inputs() 也是這樣：最後一根日K 不是最近那個交易日的（停牌）不進名單
        full = long_base()[0]
        bars = list(zip(full.dates, full.open, full.high, full.low, full.close, full.vol))
        hist = sm.StockSeries("1234", bars[:-2], {}, set(), [], {})
        got, skipped = module.with_today({"1234": hist}, {"1234": split(full)[1]}, DAY, YDAY)
        self.assertEqual((got, skipped["halted"]), ({}, 1))

    def test_a_reference_price_far_from_yesterdays_close_is_left_out(self) -> None:
        # 今天減資／分割恢復買賣：還原後的日K 要收盤後才進來，這時候拿今天的價去比昨天以前的會整個錯
        hist, bar = split(long_base()[0])
        last = hist.close[-1]
        got, skipped = module.with_today({"1234": hist}, {"1234": {**bar, "prevClose": last * 1.12}}, DAY, YDAY)
        self.assertEqual((got, skipped["refJump"]), ({}, 1))
        near, _ = module.with_today({"1234": hist}, {"1234": {**bar, "prevClose": last * 0.9}}, DAY, YDAY)     # 除息、一般漲跌停範圍內：照算
        self.assertIn("1234", near)
        unknown, _ = module.with_today({"1234": hist}, {"1234": {**bar, "prevClose": None}}, DAY, YDAY)        # 沒給參考價：照算
        self.assertIn("1234", unknown)

    def test_high_and_low_always_contain_the_open_and_the_last_price(self) -> None:
        hist, bar = split(long_base()[0])
        s = module.with_today({"1234": hist}, {"1234": {**bar, "open": 131.0, "close": 128.0, "high": 129.0, "low": 130.0}}, DAY, YDAY)[0]["1234"]
        self.assertEqual((s.high[-1], s.low[-1]), (131.0, 128.0))

    def test_it_refuses_to_run_when_the_daily_bars_already_reach_today(self) -> None:
        hist, bar = split(long_base()[0])
        with self.assertRaises(ValueError):
            module.with_today({"1234": hist}, {"1234": bar}, DAY, DAY)

    def test_yesterdays_short_ratio_is_carried_to_today(self) -> None:
        # 今天的融資融券晚上才公布：預告先用前一天的券資比
        hist, bar = split(short_base()[0])
        hist.margin, hist.margin_days, hist.short, hist.short_days = {YDAY: 100}, {YDAY}, {YDAY: 40}, {YDAY}
        s = module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY)[0]["1234"]
        self.assertEqual(pl.short_ratio_at(s, len(s.dates) - 1), 40.0)

    def test_a_stock_with_no_margin_rows_yesterday_counts_as_zero_like_the_final_list(self) -> None:
        hist, bar = split(short_base()[0])
        hist.margin, hist.margin_days, hist.short, hist.short_days = {}, {YDAY}, {}, {YDAY}
        s = module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY)[0]["1234"]
        self.assertEqual(pl.short_ratio_at(s, len(s.dates) - 1), 0.0)

    def test_without_yesterdays_margin_table_the_ratio_is_not_judged(self) -> None:
        hist, bar = split(short_base()[0])
        hist.margin, hist.margin_days, hist.short, hist.short_days = {"2026-04-22": 100}, {"2026-04-22"}, {"2026-04-22": 90}, {"2026-04-22"}
        s = module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY)[0]["1234"]
        self.assertIsNone(pl.short_ratio_at(s, len(s.dates) - 1))


class PreviewListsTests(unittest.TestCase):
    def test_market_above_the_monthly_line_gives_the_long_list_and_no_short_list(self) -> None:
        got = preview(*universe(), 1079.0)
        self.assertEqual((got["status"], got["date"], got["market"]["above"], got["market"]["close"]), ("ok", DAY, True, 1079.0))
        self.assertEqual((got["long"]["enabled"], sorted(codes(got["long"]["picks"])), got["long"]["watch"]), (True, ["1001", "1002", "1003"], []))
        self.assertEqual((got["short"]["enabled"], got["short"]["picks"]), (False, []))

    def test_a_pick_shows_the_1310_price_the_change_from_yesterday_and_why(self) -> None:
        row = preview(*universe(), 1079.0)["long"]["picks"][0]
        self.assertEqual((row["code"], row["name"], row["rank"], row["close"], row["pct"]), ("1001", "甲", 1, 130.0, round((130 / 128.5 - 1) * 100, 2)))
        self.assertEqual((row["why"]["group"], row["why"]["groupRank"], row["why"]["quietDays"]), ("強勢", 1, 2))
        self.assertNotIn("_sort", row["why"])

    def test_same_answer_as_the_final_list_when_the_day_ends_where_it_was_at_1310(self) -> None:
        # 即時量 × 估量倍數＝那天真正的量、13:10 的價＝收盤價：預告要跟收盤後的名單一模一樣
        series, live = universe()
        got = preview(series, live, 1079.0)
        final = {code: long_base()[0] for code in ("1001", "1002", "1003")}
        for code, s in final.items():
            s.code = code
        sm.attach_hot_groups(final, GROUPS)
        market = pl.market_map(index_until_yesterday() + [(DAY, 1079.0)])
        expect = pl.run_backtest(final, final["1001"].dates[60:], market, side="long")["picks"][DAY]
        self.assertEqual([(p["code"], p["rank"], p["why"]) for p in got["long"]["picks"]], [(p["code"], p["rank"], p["why"]) for p in expect])

    def test_market_below_gives_the_short_list_and_a_long_watch_list(self) -> None:
        got = preview(*universe(), 1921.0, above=False)
        self.assertEqual((got["market"]["above"], got["long"]["enabled"], got["long"]["picks"]), (False, False, []))
        self.assertEqual(sorted(codes(got["long"]["watch"])), ["1001", "1002", "1003"])
        self.assertEqual((got["short"]["enabled"], codes(got["short"]["picks"]), got["short"]["picks"][0]["name"]), (True, ["2222"], "空"))
        self.assertEqual((got["short"]["picks"][0]["close"], got["short"]["picks"][0]["pct"]), (95.0, -5.0))

    def test_the_light_uses_the_index_at_1310_not_yesterdays_close(self) -> None:
        # 昨天收盤還在月線上（一路漲到 1078），今天 13:10 掉到 900：預告要當成月線下
        got = preview(*universe(), 900.0)
        self.assertEqual((got["market"]["above"], got["long"]["enabled"], got["short"]["enabled"]), (False, False, True))

    def test_todays_index_row_in_the_history_is_replaced_by_the_1310_value(self) -> None:
        series, live = universe()
        rows = index_until_yesterday() + [(DAY, 5000.0)]
        got = module.preview_lists(series, live, DAY, YDAY, rows, 900.0, names=NAMES, groups=GROUPS)
        self.assertEqual((got["market"]["close"], got["market"]["above"]), (900.0, False))
        # 換掉、不是多加一列：月線還是「前 19 天＋13:10 這一筆」算出來的（日K 表裡那一列今天的不能混進去）
        low = module.preview_lists(series, live, DAY, YDAY, index_until_yesterday() + [(DAY, 100.0)], 1079.0, names=NAMES, groups=GROUPS)
        self.assertEqual((low["market"]["close"], low["market"]["ma20"], low["market"]["gapPct"]), (1079.0, 1069.5, 0.89))

    def test_close_to_the_line_is_flagged_and_gives_the_other_side_too(self) -> None:
        # 月線＝(1060+…+1078+今天) ÷ 20；今天 1075 → 高 0.53%（很近，收盤可能翻到線下）；1079 → 高 0.89%（不算近）
        near = preview(*universe(), 1075.0)
        self.assertEqual((near["market"]["above"], near["market"]["near"], near["market"]["gapPct"]), (True, True, 0.53))
        self.assertEqual(codes(near["short"]["alt"]), ["2222"])
        far = preview(*universe(), 1079.0)
        self.assertEqual((far["market"]["near"], far["short"]["alt"]), (False, []))
        below = preview(*universe(), 1065.0)       # 低 0.36%：線下、很近；做多那邊的候選本來就放在觀察名單
        self.assertEqual((below["market"]["above"], below["market"]["near"], sorted(codes(below["long"]["watch"])), below["short"]["alt"]),
                         (False, True, ["1001", "1002", "1003"], []))

    def test_the_quiet_volume_rule_uses_the_projected_full_day_volume(self) -> None:
        # 量縮條件：今天的量 ≤ 自己 20 日均量的 0.7 倍。13:10 累計 550 張 × 1.2 ＝ 660（0.69 倍，過）；560 張 × 1.2 ＝ 672（0.705 倍，不過）
        self.assertIn("1001", codes(preview(*universe(long_volume=550.0), 1079.0)["long"]["picks"]))
        self.assertNotIn("1001", codes(preview(*universe(long_volume=560.0), 1079.0)["long"]["picks"]))
        self.assertIn("1001", codes(preview(*universe(long_volume=560.0), 1079.0, scale=1.0)["long"]["picks"]))

    def test_stocks_still_held_in_the_live_log_are_not_picked_again(self) -> None:
        got = preview(*universe(), 1079.0, held={"1002"})
        self.assertEqual(sorted(codes(got["long"]["picks"])), ["1001", "1003"])

    def test_stocks_still_held_are_left_off_the_watch_list_too(self) -> None:
        # 收盤名單的觀察名單也不放還抱著的
        got = preview(*universe(), 1921.0, above=False, held={"1002"})
        self.assertEqual(sorted(codes(got["long"]["watch"])), ["1001", "1003"])

    def test_only_todays_quotes_are_counted(self) -> None:
        series, live = universe()
        live["9999"] = {**live["1001"], "date": YDAY}
        live["9998"] = "x"
        self.assertEqual(preview(series, live, 1079.0)["quotes"], 4)

    def test_a_stock_the_replay_is_still_holding_is_not_previewed_again(self) -> None:
        # 昨天就符合條件的（連 3 天量縮）：收盤名單的回測裡它昨天被選到、今天開盤買進、還抱著，今天不會再選一次——預告要一樣。
        # 所以做多不能只看今天這一天，要跟收盤名單一樣整段重播。
        series, live = {}, {}
        for code in ("1001", "1002", "1003"):
            full = long_base()[0]
            bars = [(d, o, h, l, c, 400.0 if k >= 77 else v) for k, (d, o, h, l, c, v) in enumerate(zip(full.dates, full.open, full.high, full.low, full.close, full.vol))]
            series[code], live[code] = split(sm.StockSeries(code, bars, {}, set(), [], {}), code=code)
        self.assertEqual(preview(series, live, 1079.0)["long"]["picks"], [])
        # 對照：昨天還沒符合（只縮 1 天）的那一組，今天照樣選得到
        self.assertEqual(len(preview(*universe(), 1079.0)["long"]["picks"]), 3)

    def test_yesterdays_short_ratio_above_30_keeps_a_stock_off_the_short_list(self) -> None:
        series, live = universe()
        s = series["2222"]
        s.margin, s.margin_days, s.short, s.short_days = {YDAY: 100}, {YDAY}, {YDAY: 31}, {YDAY}
        self.assertEqual(preview(series, live, 1921.0, above=False)["short"]["picks"], [])
        s.short = {YDAY: 30}
        got = preview(series, live, 1921.0, above=False)["short"]["picks"]
        self.assertEqual((codes(got), got[0]["why"]["shortRatio"]), (["2222"], 30.0))

    def test_counts_what_was_used_and_what_was_left_out(self) -> None:
        series, live = universe()
        del live["1003"]
        got = preview(series, live, 1079.0)
        self.assertEqual((got["quotes"], got["skipped"]["noQuote"], got["volumeScale"], got["at"]), (3, 1, module.VOLUME_SCALE, "13:10"))

    def test_other_stocks_come_in_batches_and_the_short_list_is_ranked_across_all_of_them(self) -> None:
        # 做空照 20 日均成交值排：每一批只留前幾名，最後全部一起再排一次。七檔分三批給，成交值最大的兩檔在最後一批
        series, live = universe()
        batches = []
        for k, code in enumerate(("3001", "3002", "3003", "3004", "3005", "3006", "3007")):
            full = short_base()[0]
            bars = [(d, o, h, l, c, 1000.0 + 100 * k) for d, o, h, l, c in zip(full.dates, full.open, full.high, full.low, full.close)]
            hist, quote = split(sm.StockSeries(code, bars, {}, set(), [], {}), code=code)
            live[code] = quote
            batches.append({code: hist})
        grouped = [{**batches[0], **batches[1], **batches[2]}, {**batches[3], **batches[4]}, {**batches[5], **batches[6]}]
        got = preview(series, live, 1921.0, above=False, more=iter(grouped))
        self.assertEqual(codes(got["short"]["picks"]), ["3007", "3006", "3005", "3004", "3003"])
        self.assertEqual([p["rank"] for p in got["short"]["picks"]], [1, 2, 3, 4, 5])
        self.assertEqual((got["short"]["picks"][0]["close"], got["short"]["picks"][0]["pct"], got["quotes"]), (95.0, -5.0, 11))

    def test_stocks_left_out_of_a_batch_are_counted(self) -> None:
        series, live = universe()
        hist, _quote = split(short_base()[0], code="3001")
        got = preview(series, live, 1921.0, above=False, more=iter([{"3001": hist}]))
        self.assertEqual((got["skipped"]["noQuote"], codes(got["short"]["picks"])), (1, ["2222"]))

    def test_the_other_stocks_are_not_even_read_when_no_short_list_is_needed(self) -> None:
        # 月線上、離月線不近：不用看做空，其他股票那幾批連拿都不拿（盤中少讀一千多檔日K）
        def never():
            raise AssertionError("不該去讀其他股票")
            yield {}

        series, live = universe()
        self.assertEqual(sorted(codes(preview(series, live, 1079.0, more=never())["long"]["picks"])), ["1001", "1002", "1003"])
        with self.assertRaises(AssertionError):
            preview(series, live, 1075.0, more=never())       # 離月線很近：要列做空的候選，就會去讀

    def test_without_20_days_of_index_history_it_says_pending(self) -> None:
        series, live = universe()
        got = module.preview_lists(series, live, DAY, YDAY, index_until_yesterday()[-10:], 1079.0, names=NAMES, groups=GROUPS)
        self.assertEqual((got["status"], got["date"]), ("pending", DAY))
        self.assertNotIn("long", got)


class DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        self.groups_patch = patch.object(stock_groups, "STOCK_GROUPS", {name: [(c, NAMES[c]) for c in members] for name, members in GROUPS.items()})
        self.groups_patch.start()
        self.min_patch = patch.object(module, "MIN_DAYS", 60)       # 測試資料只有 79 個交易日
        self.min_patch.start()
        self.series, self.live = universe()
        self.seed(self.series)

    def tearDown(self) -> None:
        for p in (self.min_patch, self.groups_patch, self.db_patch):
            p.stop()
        self.temp_dir.cleanup()

    def seed(self, series: dict[str, sm.StockSeries], *, index_above: bool = True) -> None:
        rows = [(code, d + "T00:00:00", o, h, l, c, v) for code, s in series.items() for d, o, h, l, c, v in zip(s.dates, s.open, s.high, s.low, s.close, s.vol)]
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            for code in series:
                connection.execute("INSERT OR REPLACE INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, ?, ?)", (code, NAMES[code], "TSE", YDAY))
            sm._schema(connection)
            connection.executemany("INSERT OR REPLACE INTO model_index_daily (index_id, trade_date, close) VALUES ('TAIEX', ?, ?)", index_until_yesterday(index_above))

    def run_preview(self, *, taiex: float | None = 1079.0, live: dict | None = None, at: str = "13:10:20", **kwargs) -> dict:
        now = datetime.fromisoformat(f"{DAY}T{at}+08:00")
        quotes = self.live if live is None else live
        return module.run_preview(now=now, live=lambda universe: {c: q for c, q in quotes.items() if c in universe}, taiex=lambda day: taiex, min_quotes=2, **kwargs)


class RunPreviewTests(DbCase):
    def test_reads_the_daily_bars_fetches_quotes_and_stores_one_preview_for_the_day(self) -> None:
        result = self.run_preview()
        self.assertEqual((result["date"], result["quotes"], result["long"], result["short"]), (DAY, 4, 3, 0))
        got = module.load_preview(DAY)
        self.assertEqual((got["status"], got["date"], got["market"]["above"], sorted(codes(got["long"]["picks"]))), ("ok", DAY, True, ["1001", "1002", "1003"]))
        self.assertEqual(got["computedAt"], f"{DAY}T13:10:20+08:00")
        self.assertEqual(module.load_preview()["date"], DAY)

    def test_running_again_the_same_day_replaces_the_stored_preview(self) -> None:
        self.run_preview()
        self.run_preview(taiex=900.0, at="13:15:00")
        got = module.load_preview(DAY)
        self.assertEqual((got["market"]["above"], codes(got["short"]["picks"]), got["computedAt"]), (False, ["2222"], f"{DAY}T13:15:00+08:00"))
        with database.get_connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) AS n FROM pick_list_preview").fetchone()["n"], 1)

    def test_too_few_quotes_is_skipped_and_nothing_is_stored(self) -> None:
        result = module.run_preview(now=datetime.fromisoformat(f"{DAY}T13:10:20+08:00"), live=lambda universe: {"1001": self.live["1001"]}, taiex=lambda day: 1079.0, min_quotes=3)
        self.assertIn("即時報價", result["skipped"])
        self.assertIsNone(module.load_preview(DAY))

    def test_a_handful_of_quotes_is_not_enough_even_when_every_listed_stock_has_one(self) -> None:
        # 前一天的日K 只進來一小部分的時候，「該有的檔數」本身就很少、每一檔都有報價也只是那一小部分：至少要有 min_quotes 檔才算
        result = module.run_preview(now=datetime.fromisoformat(f"{DAY}T13:10:20+08:00"), live=lambda universe: self.live, taiex=lambda day: 1079.0, min_quotes=5)
        self.assertIn("即時報價", result["skipped"])
        self.assertIsNone(module.load_preview(DAY))

    def test_too_little_history_is_skipped(self) -> None:
        with patch.object(module, "MIN_DAYS", 500):
            self.assertIn("日K 不夠", self.run_preview()["skipped"])
        self.assertIsNone(module.load_preview(DAY))

    def test_only_long_positions_still_open_count_as_held(self) -> None:
        log = [{"code": "1001", "side": "long", "status": "closed"}, {"code": "1003", "side": "short", "status": "open"}, {"code": "1002", "side": "long", "status": "open"}]
        with patch.object(pl, "log_rows", return_value=log):
            self.run_preview()
        self.assertEqual(sorted(codes(module.load_preview(DAY)["long"]["picks"])), ["1001", "1003"])

    def test_stocks_with_too_few_bars_or_no_bar_yesterday_are_not_loaded(self) -> None:
        # 跟收盤名單（prepare_inputs）一樣：不到 30 根的（剛掛牌）、最後一根不是前一個交易日的（停牌）不讀
        dates = self.series["1001"].dates
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('7001', ?, 10, 10, 10, 10, 100)",
                                   [(d + "T00:00:00",) for d in dates[-29:]])
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('7002', ?, 10, 10, 10, 10, 100)",
                                   [(d + "T00:00:00",) for d in dates[-40:-1]])
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('7003', ?, 10, 10, 10, 10, 100)",
                                   [(d + "T00:00:00",) for d in dates[-30:]])
        flat = {"date": DAY, "time": "13:10:02", "open": 10, "high": 10, "low": 10, "close": 10, "volume": 100, "prevClose": 10}
        live = {"1001": self.live["1001"], "7001": flat, "7002": flat, "7003": flat}
        got: dict = {}
        for batch, _skipped in module._load_today(["1001", "7001", "7002", "7003"], dates[0], YDAY, DAY, live, 1.0, ({}, set()), ({}, set())):
            got.update(batch)
        self.assertEqual(sorted(got), ["1001", "7003"])
        self.assertEqual({s.dates[-1] for s in got.values()}, {DAY})          # 讀出來就已經接上今天那一根

    def test_no_index_value_is_skipped_and_nothing_is_stored(self) -> None:
        result = self.run_preview(taiex=None)
        self.assertIn("加權指數", result["skipped"])
        self.assertIsNone(module.load_preview(DAY))

    def test_unfinished_bars_dated_today_neither_block_nor_change_the_preview(self) -> None:
        # 2026-11-24 出過這種事：收盤前就有一根「今天」的日K 被寫進去（量只有一小段）。13:10 那時候的「今天的日K」一定是沒走完的，
        # 不能因為它在就不算，也不能拿它來算——今天那一根只用即時報價
        with database.get_connection() as connection:
            connection.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, 1, 1, 1, 1, 9)",
                                   [(code, DAY + "T00:00:00") for code in self.series])
        result = self.run_preview()
        self.assertEqual((result.get("skipped"), result["stored"], result["long"]), (None, True, 3))
        got = module.load_preview(DAY)
        self.assertEqual((sorted(codes(got["long"]["picks"])), got["long"]["picks"][0]["close"]), (["1001", "1002", "1003"], 130.0))

    def test_a_preview_is_only_stored_while_the_market_is_still_trading_at_1310_to_1325(self) -> None:
        # 存起來的那份會掛在名單上寫「13:10 尾盤預告」：太早（量還估不準）、收盤後（報價已經是收盤價，正式名單晚上就出）都不存
        for clock in ("09:30:00", "13:09:59", "13:25:00", "13:31:00", "16:00:00"):
            result = self.run_preview(at=clock)
            self.assertIn("13:10", result.get("skipped", ""), clock)
            self.assertIn(clock[:5], result["skipped"], clock)
            self.assertIsNone(module.load_preview(DAY), clock)
        for clock in ("13:10:00", "13:24:59"):
            self.assertEqual((self.run_preview(at=clock).get("skipped"), module.load_preview(DAY)["at"]), (None, clock[:5]), clock)

    def test_a_dry_run_is_not_tied_to_the_preview_window(self) -> None:
        result = self.run_preview(at="16:00:00", store=False)
        self.assertEqual((result.get("skipped"), result["stored"], result["long"]), (None, False, 3))

    def test_skipped_when_yesterdays_bars_have_not_arrived(self) -> None:
        with database.get_connection() as connection:
            connection.execute("DELETE FROM bars_1d WHERE bar_time >= ?", (YDAY,))
        result = self.run_preview()
        self.assertIn("2026-04-22", result["skipped"])
        self.assertIsNone(module.load_preview(DAY))

    def test_quotes_dated_another_day_are_not_used(self) -> None:
        stale = {c: {**q, "date": YDAY} for c, q in self.live.items()}
        self.assertIn("即時報價", self.run_preview(live=stale)["skipped"])

    def test_stocks_held_in_the_live_log_are_left_off_the_long_preview(self) -> None:
        trade = {"status": "open", "reason": None, "entryDate": YDAY, "entry": 128.5, "exitDate": None, "exit": 128.5, "ret": 0.0, "days": 1, "signal": "2026-04-22"}
        pl.record("2026-04-22", {"long": [{"code": "1002", "rank": 1, "i": 0, "why": {}, "trade": trade}]}, NAMES, datetime(2026, 4, 22, 20, 0))
        self.run_preview()
        self.assertEqual(sorted(codes(module.load_preview(DAY)["long"]["picks"])), ["1001", "1003"])

    def test_it_never_writes_the_live_log_or_the_list_cache(self) -> None:
        self.assertEqual(self.run_preview()["long"], 3)
        with database.get_connection() as connection:
            tables = {r["name"] for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            logged = connection.execute("SELECT COUNT(*) AS n FROM pick_list_log").fetchone()["n"] if "pick_list_log" in tables else 0
            days = connection.execute("SELECT COUNT(*) AS n FROM pick_list_days").fetchone()["n"] if "pick_list_days" in tables else 0
            cached = connection.execute("SELECT COUNT(*) AS n FROM stock_models_cache").fetchone()["n"] if "stock_models_cache" in tables else 0
        self.assertEqual((logged, days, cached), (0, 0, 0))

    def test_dry_run_computes_but_does_not_store(self) -> None:
        result = self.run_preview(store=False)
        self.assertEqual((result["date"], result["long"], sorted(codes(result["preview"]["long"]["picks"]))), (DAY, 3, ["1001", "1002", "1003"]))
        self.assertIsNone(module.load_preview(DAY))

    def test_close_to_the_line_the_other_stocks_are_read_for_the_short_candidates(self) -> None:
        self.run_preview(taiex=1075.0)
        got = module.load_preview(DAY)
        self.assertEqual((got["market"]["near"], got["short"]["picks"], codes(got["short"]["alt"]), sorted(codes(got["long"]["picks"]))),
                         (True, [], ["2222"], ["1001", "1002", "1003"]))

    def test_the_time_shown_is_when_it_was_really_computed(self) -> None:
        self.run_preview(at="13:17:40")
        self.assertEqual(module.load_preview(DAY)["at"], "13:17")

    def test_only_todays_preview_can_be_stored(self) -> None:
        now = datetime.fromisoformat("2026-04-25T10:00:00+08:00")
        result = module.run_preview(now=now, day=DAY, live=lambda universe: self.live, taiex=lambda day: 1079.0, min_quotes=2)
        self.assertIn("今天", result["skipped"])
        self.assertIsNone(module.load_preview(DAY))

    def test_dry_run_still_works_after_the_days_official_bars_are_in(self) -> None:
        # 收盤後試跑：那天的正式日K 已經在資料庫裡，預告照樣只拿前一天為止的日K 來接
        with database.get_connection() as connection:
            connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES ('1001', ?, 1, 1, 1, 1, 9)", (DAY + "T00:00:00",))
        result = self.run_preview(store=False)
        self.assertEqual((result["stored"], sorted(codes(result["preview"]["long"]["picks"])), result["preview"]["long"]["picks"][0]["close"]),
                         (False, ["1001", "1002", "1003"], 130.0))

    def test_a_second_run_while_one_is_going_is_skipped(self) -> None:
        with module._run_lock:
            self.assertIn("還在算", self.run_preview()["skipped"])
        self.assertIsNone(module.load_preview(DAY))
        self.assertEqual(self.run_preview()["long"], 3)

    def test_a_stored_run_insists_on_a_fresh_index_quote_and_a_dry_run_does_not(self) -> None:
        seen = []

        def fake(day: str, *, now=None, fetcher=None):
            seen.append(now)
            return 1079.0

        clock = datetime.fromisoformat(f"{DAY}T13:10:20+08:00")
        with patch.object(module, "fetch_taiex_now", side_effect=fake), patch.object(module, "_now", return_value=clock):
            module.run_preview(now=clock, live=lambda universe: self.live, min_quotes=2)
            module.run_preview(now=clock, live=lambda universe: self.live, min_quotes=2, store=False)
        self.assertEqual(seen, [clock, None])

    def test_it_reads_exactly_the_days_the_final_list_will_read(self) -> None:
        # 收盤名單讀「回測天數＋暖身天數＋5」個交易日（含今天）、回測最後「回測天數」天；預告接上今天之後要剛好一樣，不然 DIF、還抱著的會對不起來
        from heilong_backtest import _load_bars as real_load

        dates = self.series["1001"].dates
        loaded, replayed = [], []

        def load(codes, **kwargs):
            loaded.append(kwargs["since"])
            return real_load(codes, **kwargs)

        real_backtest = pl.run_backtest

        def backtest(series, days, market, **kwargs):
            if kwargs.get("side") == "long":
                replayed.append(list(days))
            return real_backtest(series, days, market, **kwargs)

        with patch.object(sm, "BACKTEST_DAYS", 30), patch.object(sm, "WARMUP_DAYS", 40), patch.object(sm, "MRL_EXTRA_DAYS", 0), patch.object(sm, "RSI_EXTRA_DAYS", 0), \
             patch("heilong_backtest._load_bars", side_effect=load), patch.object(pl, "run_backtest", side_effect=backtest):
            self.assertEqual(self.run_preview()["long"], 3)
        self.assertEqual(set(loaded), {dates[-74]})                      # 30＋40＋5＝75 天含今天 → 今天以前 74 天
        self.assertEqual(replayed, [dates[-29:] + [DAY]])                # 回測 30 天含今天

    def test_most_of_the_market_must_have_a_quote(self) -> None:
        # 四檔只到三檔（75%）：有一整段沒抓到，名次會歪——不算，晚點再試
        partial = {c: q for c, q in self.live.items() if c != "1003"}
        self.assertIn("即時報價", self.run_preview(live=partial)["skipped"])

    def test_by_default_the_quotes_come_from_live_quotes(self) -> None:
        # 2026-12-07：預設的報價來源是 live_quotes（永豐 Snapshot 先、證交所補），不是直接問證交所
        asked = []

        def fake(universe, day=None):
            asked.append((sorted(universe), day))
            return {c: q for c, q in self.live.items() if c in universe}

        with patch.object(module, "live_quotes", side_effect=fake):
            result = module.run_preview(now=datetime.fromisoformat(f"{DAY}T13:10:20+08:00"), taiex=lambda day: 1079.0, min_quotes=2)
        self.assertEqual((result["quotes"], asked), (4, [(["1001", "1002", "1003", "2222"], DAY)]))

    def test_the_run_says_where_the_quotes_came_from(self) -> None:
        # 給排程狀態看（/preview/status 的 lastRun）：幾檔是永豐、幾檔是證交所（含 Worker 代問的）；沒算成的也要有
        mixed = {c: ({**q, "via": "shioaji"} if c in ("1001", "1002") else {**q, "via": "worker"} if c == "1003" else q) for c, q in self.live.items()}
        self.assertEqual(self.run_preview(live=mixed)["sources"], {"shioaji": 2, "twse": 2})
        few = module.run_preview(now=datetime.fromisoformat(f"{DAY}T13:10:20+08:00"), live=lambda universe: {"1001": mixed["1001"]}, taiex=lambda day: 1079.0, min_quotes=3)
        self.assertEqual((few["sources"], "即時報價" in few["skipped"]), ({"shioaji": 1, "twse": 0}, True))

    def test_dry_run_can_use_another_day_and_scale(self) -> None:
        # 收盤後拿今天的收盤報價試跑（scale=1：報價裡的量已經是全天量）
        now = datetime.fromisoformat("2026-04-25T10:00:00+08:00")
        full = {c: {**q, "volume": q["volume"] * module.VOLUME_SCALE} for c, q in self.live.items()}
        result = module.run_preview(now=now, day=DAY, scale=1.0, store=False, live=lambda universe: full, taiex=lambda day: 1079.0, min_quotes=2)
        self.assertEqual((result["date"], result["preview"]["volumeScale"], sorted(codes(result["preview"]["long"]["picks"]))), (DAY, 1.0, ["1001", "1002", "1003"]))


class LiveQuotesTests(unittest.TestCase):
    """預設的報價來源（2026-12-07 第一次正式預告：證交所只問得到 188 檔，沒算成）：永豐 Snapshot 先問，沒問到的才問證交所。"""

    UNIVERSE = {"1001": {"market": "TSE"}, "1002": {"market": "OTC"}, "1003": {"market": "TSE"}}

    def setUp(self) -> None:
        self.share = patch.object(module, "MIN_QUOTE_SHARE", 0.3)    # 這幾個只看怎麼分流：三檔裡一檔有今天的就算永豐正常（永豐回來太少的另外測）
        self.share.start()

    def tearDown(self) -> None:
        self.share.stop()

    def test_snapshot_quotes_come_first_and_only_the_unanswered_go_to_the_exchange(self) -> None:
        asked = []

        def mis(universe):
            asked.append(dict(universe))
            return {"1003": {"date": DAY, "close": 3.0}, "1001": {"date": DAY, "close": 9.9}}

        snap = {"1001": {"date": DAY, "close": 1.0, "via": "shioaji"}}
        got = module.live_quotes(self.UNIVERSE, snapshot=lambda universe: (dict(snap), {"1003"}), mis=mis)
        self.assertEqual(asked, [{"1003": {"market": "TSE"}}])         # 1002 問到了、只是今天還沒成交：不用再問
        self.assertEqual(got, {"1001": snap["1001"], "1003": {"date": DAY, "close": 3.0}})   # 永豐有的不被蓋掉

    def test_when_every_stock_is_answered_the_exchange_is_not_asked(self) -> None:
        asked = []
        got = module.live_quotes(self.UNIVERSE, snapshot=lambda universe: ({"1001": {"date": DAY}}, set()), mis=lambda universe: asked.append(universe) or {})
        self.assertEqual((got, asked), ({"1001": {"date": DAY}}, []))

    def test_when_the_snapshot_connection_is_down_the_exchange_is_asked_for_everything(self) -> None:
        def down(universe):
            raise RuntimeError("股期共享連線還沒準備好")

        asked = []
        got = module.live_quotes(self.UNIVERSE, snapshot=down, mis=lambda universe: asked.append(dict(universe)) or {"1002": {"date": DAY}})
        self.assertEqual((got, asked), ({"1002": {"date": DAY}}, [self.UNIVERSE]))

    def test_an_exchange_failure_keeps_what_the_snapshot_got(self) -> None:
        def broken(universe):
            raise TimeoutError("MIS")

        got = module.live_quotes(self.UNIVERSE, snapshot=lambda universe: ({"1001": {"date": DAY}}, {"1003"}), mis=broken)
        self.assertEqual(got, {"1001": {"date": DAY}})

    def test_too_few_of_todays_bars_from_the_snapshot_sends_the_rest_to_the_exchange(self) -> None:
        # 永豐「問到了」卻大多不是今天的（例如整批停在上一個交易日）：只靠「沒問到的才補」會一檔都不補、預告一定沒算成。
        # 今天的K棒不到該有的 MIN_QUOTE_SHARE，就把沒有今天K棒的全部拿去問證交所，證交所今天的取代永豐舊的
        asked = []

        def mis(universe):
            asked.append(sorted(universe))
            return {"1001": {"date": DAY, "close": 1.5}, "1002": {"date": DAY, "close": 9.9}, "1003": {"date": DAY, "close": 3.0}}

        snap = {"1001": {"date": YDAY, "close": 1.0, "via": "shioaji"}, "1002": {"date": DAY, "close": 2.0, "via": "shioaji"}}
        with patch.object(module, "MIN_QUOTE_SHARE", 0.85):
            got = module.live_quotes(self.UNIVERSE, day=DAY, snapshot=lambda universe: (dict(snap), set()), mis=mis)
        self.assertEqual(asked, [["1001", "1003"]])
        self.assertEqual(got, {"1001": {"date": DAY, "close": 1.5}, "1002": snap["1002"], "1003": {"date": DAY, "close": 3.0}})


class TaiexNowTests(unittest.TestCase):
    def test_reads_todays_index_from_the_worker(self) -> None:
        seen = []

        def fetch(url: str):
            seen.append(url)
            return {"status": "ok", "date": DAY, "price": 41035.76, "time": f"{DAY}T05:10:00.000Z"}

        self.assertEqual(module.fetch_taiex_now(DAY, fetcher=fetch), 41035.76)
        self.assertTrue(seen[0].endswith("/api/taiex-live"))

    def test_falls_back_to_the_exchange_when_the_worker_has_no_value_for_today(self) -> None:
        def fetch(url: str):
            if "taiex-live" in url:
                return {"status": "ok", "date": YDAY, "price": 40000.0}
            return {"msgArray": [{"c": "t00", "d": DAY.replace("-", ""), "z": "41035.76", "y": "41147.44"}]}

        self.assertEqual(module.fetch_taiex_now(DAY, fetcher=fetch), 41035.76)

    def test_a_stale_worker_quote_is_not_used(self) -> None:
        # 國際版 Yahoo 的加權指數會慢 20 分鐘：報價時間離現在超過 5 分鐘的不用，改問證交所
        now = datetime.fromisoformat(f"{DAY}T13:10:30+08:00")

        def fetch(url: str):
            if "taiex-live" in url:
                return {"status": "ok", "date": DAY, "price": 40000.0, "time": f"{DAY}T04:50:00.000Z"}     # 12:50
            return {"msgArray": [{"c": "t00", "d": DAY.replace("-", ""), "t": "13:10:05", "z": "41035.76"}]}

        self.assertEqual(module.fetch_taiex_now(DAY, now=now, fetcher=fetch), 41035.76)
        self.assertEqual(module.fetch_taiex_now(DAY, fetcher=fetch), 40000.0)          # 沒給現在的時間（收盤後試跑）：不檢查

    def test_fresh_quotes_pass_and_none_when_both_are_stale_or_have_no_time(self) -> None:
        now = datetime.fromisoformat(f"{DAY}T13:10:30+08:00")
        fresh = lambda url: {"status": "ok", "date": DAY, "price": 41000.0, "time": f"{DAY}T05:06:00.000Z"}       # 13:06，4 分半前
        self.assertEqual(module.fetch_taiex_now(DAY, now=now, fetcher=fresh), 41000.0)

        def stale(url: str):
            if "taiex-live" in url:
                return {"status": "ok", "date": DAY, "price": 40000.0}                                         # 沒有時間
            return {"msgArray": [{"c": "t00", "d": DAY.replace("-", ""), "t": "13:05:00", "z": "41035.76"}]}    # 5 分半前

        self.assertIsNone(module.fetch_taiex_now(DAY, now=now, fetcher=stale))

    def test_none_when_neither_source_has_todays_value(self) -> None:
        def fetch(url: str):
            if "taiex-live" in url:
                raise OSError("boom")
            return {"msgArray": [{"c": "t00", "d": YDAY.replace("-", ""), "z": "41035.76"}]}

        self.assertIsNone(module.fetch_taiex_now(DAY, fetcher=fetch))
        self.assertIsNone(module.fetch_taiex_now(DAY, fetcher=lambda url: {"status": "ok", "date": DAY, "price": "-"}))
        self.assertIsNone(module.fetch_taiex_now(DAY, fetcher=lambda url: "x"))


class TaiexStatusTests(unittest.TestCase):
    def test_a_worker_answer_that_is_not_ok_is_not_used(self) -> None:
        answer = {"status": "error", "date": DAY, "price": 41035.76, "time": f"{DAY}T05:10:00.000Z"}
        self.assertIsNone(module.fetch_taiex_now(DAY, fetcher=lambda url: answer if "taiex-live" in url else {}))
        self.assertEqual(module.fetch_taiex_now(DAY, fetcher=lambda url: {**answer, "status": "ok"} if "taiex-live" in url else {}), 41035.76)


class DueTests(unittest.TestCase):
    def at(self, text: str) -> datetime:
        return datetime.fromisoformat(text + "+08:00")

    def test_due_between_1310_and_1324_on_a_trading_day(self) -> None:
        self.assertFalse(module.due(self.at(f"{DAY}T13:09:59"), None))
        self.assertTrue(module.due(self.at(f"{DAY}T13:10:00"), None))
        self.assertTrue(module.due(self.at(f"{DAY}T13:24:59"), None))
        self.assertFalse(module.due(self.at(f"{DAY}T13:25:00"), None))

    def test_not_due_twice_the_same_day(self) -> None:
        self.assertFalse(module.due(self.at(f"{DAY}T13:12:00"), DAY))
        self.assertTrue(module.due(self.at(f"{DAY}T13:12:00"), YDAY))

    def test_not_due_on_a_weekend(self) -> None:
        self.assertFalse(module.due(self.at("2026-04-25T13:12:00"), None))

    def test_can_be_switched_off(self) -> None:
        with patch.dict("os.environ", {"HANSTOCK_PICK_PREVIEW": "0"}):
            self.assertFalse(module.due(self.at(f"{DAY}T13:12:00"), None))


class StepTests(unittest.TestCase):
    """排程的一步：什麼時候算、沒算成隔多久再試、一天最多試幾次。"""

    def setUp(self) -> None:
        self.calls: list[datetime] = []
        self.results: list[dict] = []
        self.took = 0.0               # 假裝每一次嘗試花了幾秒（抓全市場報價）
        self.mono = 1000.0
        self.patches = [patch.object(module, "run_preview", side_effect=self.fake_run), patch.object(module, "load_preview", return_value=None),
                        patch.dict(module._state, {"lastRun": None, "lastError": None}),
                        patch.object(module, "_tick", create=True, side_effect=lambda: self.mono)]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()

    def fake_run(self, *, now: datetime) -> dict:
        self.calls.append(now)
        self.mono += self.took
        result = self.results.pop(0) if self.results else {"date": now.date().isoformat(), "quotes": 1800}
        if isinstance(result, Exception):
            raise result
        return result

    def at(self, clock: str, day: str = DAY) -> datetime:
        return datetime.fromisoformat(f"{day}T{clock}+08:00")

    def test_runs_once_at_1310_and_not_again_that_day(self) -> None:
        memo: dict = {}
        module.step(self.at("13:09:50"), memo)
        self.assertEqual(self.calls, [])
        module.step(self.at("13:10:05"), memo)
        module.step(self.at("13:10:25"), memo)
        module.step(self.at("13:20:00"), memo)
        self.assertEqual(self.calls, [self.at("13:10:05")])
        self.assertEqual((memo["done"], module._state["lastRun"]["quotes"]), (DAY, 1800))

    def test_a_skipped_run_is_retried_later_with_longer_and_longer_waits(self) -> None:
        self.results = [{"date": DAY, "skipped": "報價不夠"}, {"date": DAY, "skipped": "報價不夠"}]
        memo: dict = {}
        module.step(self.at("13:10:00"), memo)
        module.step(self.at("13:10:44"), memo)            # 第 1 次沒成：等 45 秒
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((module._state["lastRun"]["skipped"], module._state["lastRun"]["tries"], module._state["lastRun"]["gaveUp"]), ("報價不夠", 1, False))
        module.step(self.at("13:10:45"), memo)
        module.step(self.at("13:12:14"), memo)            # 第 2 次沒成：等 90 秒
        self.assertEqual(len(self.calls), 2)
        module.step(self.at("13:12:15"), memo)            # 第 3 次成了
        module.step(self.at("13:13:00"), memo)
        self.assertEqual((len(self.calls), memo["done"]), (3, DAY))

    def test_an_error_counts_as_a_failed_try_and_is_reported(self) -> None:
        self.results = [RuntimeError("boom")]
        memo: dict = {}
        module.step(self.at("13:10:00"), memo)
        self.assertEqual((module._state["lastError"], module._state["lastRun"]["skipped"], memo["tries"]), ("RuntimeError: boom", "程式出錯", 1))
        module.step(self.at("13:10:45"), memo)
        self.assertEqual((len(self.calls), memo["done"], module._state["lastError"]), (2, DAY, None))

    def test_gives_up_after_the_maximum_number_of_tries(self) -> None:
        self.results = [{"date": DAY, "skipped": "報價不夠"}] * 20
        memo: dict = {}
        clock = self.at("13:10:00")
        while clock < self.at("13:30:00"):
            module.step(clock, memo)
            clock += timedelta(seconds=10)
        # 沒算成的時候每一次都要重抓全市場的報價：最多 5 次、越隔越久（13:10:00、:50、13:12:20、13:14:40、13:17:40），
        # 不能為了一份預告在盤中一直重抓；也要在飆股雷達 13:20 那一輪之前收工
        self.assertEqual((module.MAX_TRIES, len(self.calls)), (5, 5))
        self.assertTrue(module._state["lastRun"]["gaveUp"])
        self.assertEqual([t.strftime("%H:%M:%S") for t in self.calls], ["13:10:00", "13:10:50", "13:12:20", "13:14:40", "13:17:40"])

    def test_the_wait_before_a_retry_starts_when_the_failed_try_ended(self) -> None:
        # 2026-12-05 複查：證交所慢的時候，沒算成的那一次自己就要一兩分鐘。等待如果從「開始」起算，45 秒早就過了，
        # 等於一次接一次連著重抓全市場報價——要從那一次「結束」起算
        self.results = [{"date": DAY, "skipped": "報價不夠"}] * 2
        self.took = 100.0
        memo: dict = {}
        module.step(self.at("13:10:00"), memo)            # 13:11:40 才結束
        module.step(self.at("13:12:24"), memo)            # 結束後 44 秒：還不能試
        self.assertEqual(len(self.calls), 1)
        module.step(self.at("13:12:25"), memo)            # 結束後 45 秒
        self.assertEqual(len(self.calls), 2)

    def test_no_retry_starts_from_1318_on(self) -> None:
        # 重試最晚 13:18 前開始：再晚會跟飆股雷達 13:20 那一輪撞在一起（兩邊同時抓全市場報價）。
        # 每次花 100 秒：13:10:00 → 等 45 秒 → 13:12:30 → 等 90 秒 → 13:15:40 → 再等 135 秒就過 13:18 了，不試第 4 次
        self.results = [{"date": DAY, "skipped": "報價不夠"}] * 20
        self.took = 100.0
        memo: dict = {}
        clock = self.at("13:10:00")
        while clock < self.at("13:30:00"):
            module.step(clock, memo)
            clock += timedelta(seconds=10)
        self.assertEqual([t.strftime("%H:%M:%S") for t in self.calls], ["13:10:00", "13:12:30", "13:15:40"])
        # 不會再試了就馬上說（gaveUp）：網頁改顯示「今天沒算出來」，不用空等到 13:25
        self.assertEqual((module._state["lastRun"]["tries"], module._state["lastRun"]["gaveUp"]), (3, True))

    def test_a_first_try_late_in_the_window_is_still_made_but_not_retried(self) -> None:
        # 13:18 以後才第一次算（例如剛好重開機）：照算一次；沒算成就不再試
        self.results = [{"date": DAY, "skipped": "報價不夠"}] * 5
        memo: dict = {}
        clock = self.at("13:19:00")
        while clock < self.at("13:30:00"):
            module.step(clock, memo)
            clock += timedelta(seconds=10)
        self.assertEqual([t.strftime("%H:%M:%S") for t in self.calls], ["13:19:00"])
        self.assertTrue(module._state["lastRun"]["gaveUp"])

    def test_the_next_trading_day_starts_fresh(self) -> None:
        self.results = [{"date": DAY, "skipped": "報價不夠"}] * module.MAX_TRIES
        memo: dict = {}
        clock = self.at("13:10:00")
        while clock < self.at("13:25:00"):
            module.step(clock, memo)
            clock += timedelta(seconds=10)
        module.step(self.at("13:10:05", "2026-04-27"), memo)
        self.assertEqual((self.calls[-1], memo["done"]), (self.at("13:10:05", "2026-04-27"), "2026-04-27"))

    def test_a_preview_already_stored_today_is_not_computed_again_after_a_restart(self) -> None:
        with patch.object(module, "load_preview", return_value={"status": "ok", "date": DAY}):
            module.step(self.at("13:12:00"), {})
        self.assertEqual(self.calls, [])

    def test_retry_waits(self) -> None:
        self.assertEqual([module.retry_wait(k) for k in (1, 2, 3, 4, 5, 30)], [45, 90, 135, 180, 180, 180])


def stored(day: str = DAY, *, above: bool = True, long: tuple[str, ...] = ("1001", "1002"), short: tuple[str, ...] = (), watch: tuple[str, ...] = (),
           alt: tuple[str, ...] = ()) -> dict:
    row = lambda code, rank: {"code": code, "name": NAMES.get(code, code), "close": 100.0, "pct": 1.0, "rank": rank, "why": {}}
    rows = lambda cs: [row(c, k) for k, c in enumerate(cs, 1)]
    return {"status": "ok", "date": day, "at": "13:10", "computedAt": f"{day}T13:10:20+08:00", "quotes": 1700, "skipped": {"noQuote": 3, "halted": 1, "refJump": 0},
            "volumeScale": 1.2, "market": {"status": "ok", "date": day, "close": 1079.0, "ma20": 1069.5, "above": above, "gapPct": 0.89, "streak": 5, "near": False},
            "long": {"enabled": above, "picks": rows(long), "watch": rows(watch)}, "short": {"enabled": not above, "picks": rows(short), "alt": rows(alt)}}


def final_list(day: str, *, status: str = "ok", above: bool = True, long: tuple[str, ...] = (), short: tuple[str, ...] = ()) -> dict:
    row = lambda code, rank: {"code": code, "name": NAMES.get(code, code), "close": 100.0, "pct": 1.0, "rank": rank, "why": {}}
    if status != "ok":
        return {"status": status, "asOf": day, "reason": "等加權指數", "long": {"holding": []}, "live": {}}
    return {"status": "ok", "asOf": day, "market": {"above": above}, "long": {"enabled": above, "picks": [row(c, k) for k, c in enumerate(long, 1)]},
            "short": {"enabled": not above, "picks": [row(c, k) for k, c in enumerate(short, 1)]}}


class ViewTests(unittest.TestCase):
    """名單那支 API 回應時要不要帶預告、帶什麼。"""

    AFTERNOON = datetime.fromisoformat(f"{DAY}T13:30:00+08:00")

    def view(self, payload: dict, preview: dict | None, now: datetime | None = None) -> dict | None:
        with patch.object(module.pick_list_flags, "build", return_value={"status": "ok", "tradeDay": "2026-04-27", "notice": {}, "stocks": {}}):
            return module.preview_view(payload, preview, now or self.AFTERNOON)

    def test_before_todays_final_list_exists_the_whole_preview_is_shown(self) -> None:
        got = self.view(final_list(YDAY, long=("1003",)), stored())
        self.assertEqual((got["state"], got["date"], got["at"], codes(got["long"]["picks"]), got["market"]["above"]), ("ahead", DAY, "13:10", ["1001", "1002"], True))
        self.assertEqual(got["flags"], {"status": "ok", "tradeDay": "2026-04-27", "notice": {}, "stocks": {}})

    def test_the_labels_are_worked_out_for_the_previewed_stocks_and_the_day_after_the_preview(self) -> None:
        with patch.object(module.pick_list_flags, "build", return_value={"status": "ok"}) as build:
            module.preview_view(final_list(YDAY), stored(above=False, long=(), short=("2222",), watch=("1001",)), self.AFTERNOON)
        asked = build.call_args.args[0]
        self.assertEqual((asked["asOf"], codes(asked["long"]["picks"]), codes(asked["short"]["picks"])), (DAY, ["1001"], ["2222"]))
        with patch.object(module.pick_list_flags, "build", return_value={"status": "ok"}) as build:      # 離月線很近時先列的做空候選也要標
            module.preview_view(final_list(YDAY), stored(long=("1001",), alt=("2222",)), self.AFTERNOON)
        self.assertEqual(codes(build.call_args.args[0]["short"]["picks"]), ["2222"])

    def test_labels_that_cannot_be_worked_out_do_not_hide_the_preview(self) -> None:
        with patch.object(module.pick_list_flags, "build", side_effect=RuntimeError("boom")):
            got = module.preview_view(final_list(YDAY), stored(), self.AFTERNOON)
        self.assertEqual((got["state"], got["flags"]), ("ahead", {"status": "error"}))

    # ---- 2026-12-05 使用者：做空名單裡「不能當沖／處置中」的直接拿掉——預告也一樣 ----
    BLOCKED = {"status": "ok", "tradeDay": "2026-04-27", "notice": {},
               "stocks": {"2222": {"dayTrade": {"value": "no", "why": "disposition", "infoDate": DAY}},
                          "1002": {"dayTrade": {"value": "onlybuy", "why": "shortSuspended", "infoDate": DAY}},
                          "1003": {"dayTrade": {"value": None, "why": "stale", "infoDate": YDAY, "broker": "no"}}}}

    def test_the_preview_takes_blocked_shorts_off_too(self) -> None:
        preview = stored(above=False, long=(), short=("1001", "2222", "1003"))
        with patch.object(module.pick_list_flags, "build", return_value=self.BLOCKED):
            got = module.preview_view(final_list(YDAY), preview, self.AFTERNOON)
        self.assertEqual([(r["code"], r["rank"]) for r in got["short"]["picks"]], [("1001", 1), ("1003", 2)])      # 1003 還不確定：照列
        self.assertEqual(got["short"]["removed"], [{"code": "2222", "name": "空", "rank": 2, "reason": "disposition"}])
        self.assertEqual(codes(preview["short"]["picks"]), ["1001", "2222", "1003"])                               # 存著的那份不動

    def test_the_candidates_close_to_the_line_are_cleaned_the_same_way(self) -> None:
        with patch.object(module.pick_list_flags, "build", return_value=self.BLOCKED):
            got = module.preview_view(final_list(YDAY), stored(long=("1001",), alt=("1002", "1003")), self.AFTERNOON)
        self.assertEqual((codes(got["short"]["alt"]), got["short"]["removed"]), (["1003"], []))
        self.assertEqual(got["short"]["altRemoved"], [{"code": "1002", "name": "乙", "rank": 1, "reason": "shortSuspended"}])
        self.assertEqual(codes(got["long"]["picks"]), ["1001"])                                                     # 做多不動

    def test_nothing_is_taken_off_the_preview_when_the_labels_are_unreadable(self) -> None:
        with patch.object(module.pick_list_flags, "build", side_effect=RuntimeError("boom")):
            got = module.preview_view(final_list(YDAY), stored(above=False, long=(), short=("2222",)), self.AFTERNOON)
        self.assertEqual(codes(got["short"]["picks"]), ["2222"])
        self.assertNotIn("removed", got["short"])

    def test_the_comparison_leaves_out_what_the_final_list_took_off(self) -> None:
        final = final_list(DAY, above=False, short=("1001",))
        final["short"]["removed"] = [{"code": "2222", "name": "空", "rank": 2, "reason": "disposition"}]
        got = self.view(final, stored(above=False, long=(), short=("1001", "2222")), datetime.fromisoformat(f"{DAY}T17:00:00+08:00"))
        self.assertEqual({k: codes(v) for k, v in got["short"].items()}, {"previewed": ["1001"], "kept": ["1001"], "dropped": [], "added": []})

    def test_while_todays_list_is_still_waiting_for_the_index_the_preview_stays(self) -> None:
        self.assertEqual(self.view(final_list(DAY, status="pending"), stored())["state"], "ahead")

    def test_once_todays_final_list_is_out_it_becomes_a_comparison(self) -> None:
        got = self.view(final_list(DAY, long=("1001", "1003")), stored(long=("1001", "1002")), datetime.fromisoformat(f"{DAY}T17:00:00+08:00"))
        self.assertEqual((got["state"], got["date"], got["at"], got["marketSame"]), ("settled", DAY, "13:10", True))
        self.assertEqual({k: codes(v) for k, v in got["long"].items()}, {"previewed": ["1001", "1002"], "kept": ["1001"], "dropped": ["1002"], "added": ["1003"]})
        self.assertEqual(got["long"]["dropped"][0]["name"], "乙")
        self.assertEqual({k: codes(v) for k, v in got["short"].items()}, {"previewed": [], "kept": [], "dropped": [], "added": []})
        self.assertNotIn("flags", got)

    def test_the_comparison_says_when_the_light_changed_side_by_the_close(self) -> None:
        got = self.view(final_list(DAY, above=False, short=("2222",)), stored(long=("1001",)), datetime.fromisoformat(f"{DAY}T17:00:00+08:00"))
        self.assertEqual((got["marketSame"], codes(got["long"]["dropped"]), codes(got["short"]["added"])), (False, ["1001"], ["2222"]))

    def test_an_old_preview_is_not_shown(self) -> None:
        self.assertIsNone(self.view(final_list("2026-04-27", long=("1001",)), stored()))
        # 那天的正式名單一直沒出來：過了那份名單本來該定案的時間（下一個平日 08:30）就不再拿出來
        self.assertIsNone(self.view(final_list(YDAY), stored(), datetime.fromisoformat("2026-04-27T08:30:00+08:00")))
        self.assertEqual(self.view(final_list(YDAY), stored(), datetime.fromisoformat("2026-04-27T08:29:00+08:00"))["state"], "ahead")

    def test_nothing_without_a_usable_preview(self) -> None:
        for bad in (None, {}, {"status": "pending", "date": DAY}, "x", {"status": "ok"}, {"status": "ok", "date": 5}, {**stored(), "status": "pending"}):
            self.assertIsNone(self.view(final_list(YDAY), bad), bad)

    def test_a_list_payload_that_never_computed_gets_the_preview_too(self) -> None:
        self.assertEqual(self.view({"status": "pending", "reason": "還沒算好"}, stored())["state"], "ahead")


class NoticeTests(unittest.TestCase):
    """今天還沒有預告可以給的時候，要讓人知道是還沒到時間、正在算、還是今天沒算出來。"""

    def notice(self, clock: str, payload: dict | None = None, *, last: dict | None = None, running: bool = True) -> dict | None:
        with patch.dict(module._state, {"running": running, "lastRun": last}):
            return module.notice_view(final_list(YDAY) if payload is None else payload, datetime.fromisoformat(f"{clock}+08:00"))

    def test_before_1310_it_says_waiting(self) -> None:
        self.assertEqual(self.notice(f"{DAY}T09:30:00"), {"state": "waiting", "date": DAY, "at": "13:10"})
        self.assertEqual(self.notice(f"{DAY}T13:09:59")["state"], "waiting")

    def test_from_1310_it_says_computing_until_the_window_closes(self) -> None:
        self.assertEqual(self.notice(f"{DAY}T13:10:00"), {"state": "computing", "date": DAY, "at": "13:10"})
        self.assertEqual(self.notice(f"{DAY}T13:24:59", last={"date": DAY, "skipped": "報價不夠", "tries": 3, "gaveUp": False})["state"], "computing")

    def test_after_the_window_it_says_missing_with_the_last_reason(self) -> None:
        last = {"date": DAY, "skipped": "今天的即時報價只有 12 檔", "tries": 8, "gaveUp": True}
        self.assertEqual(self.notice(f"{DAY}T13:25:00", last=last), {"state": "missing", "date": DAY, "at": "13:10", "reason": "今天的即時報價只有 12 檔"})
        self.assertEqual(self.notice(f"{DAY}T15:00:00")["reason"], None)                      # 重新部署過、不知道原因：照樣講沒算出來
        self.assertEqual(self.notice(f"{DAY}T15:00:00", last={"date": YDAY, "skipped": "昨天的原因"})["reason"], None)

    def test_the_window_ends_at_1325_sharp(self) -> None:
        self.assertEqual(self.notice(f"{DAY}T13:25:00")["state"], "missing")

    def test_giving_up_yesterday_says_nothing_about_today(self) -> None:
        self.assertEqual(self.notice(f"{DAY}T13:12:00", last={"date": YDAY, "skipped": "報價不夠", "tries": 8, "gaveUp": True})["state"], "computing")

    def test_missing_as_soon_as_the_scheduler_gave_up(self) -> None:
        last = {"date": DAY, "skipped": "報價不夠", "tries": 8, "gaveUp": True}
        self.assertEqual(self.notice(f"{DAY}T13:21:00", last=last)["state"], "missing")

    def test_nothing_on_a_day_without_trading_or_when_the_scheduler_is_not_running(self) -> None:
        self.assertIsNone(self.notice("2026-04-25T13:30:00"))
        self.assertIsNone(self.notice(f"{DAY}T13:30:00", running=False))

    def test_nothing_once_todays_final_list_is_out(self) -> None:
        self.assertIsNone(self.notice(f"{DAY}T16:30:00", final_list(DAY, long=("1001",))))
        self.assertEqual(self.notice(f"{DAY}T16:30:00", final_list(DAY, status="pending"))["state"], "missing")


class AttachTests(DbCase):
    def test_attach_puts_the_stored_preview_on_the_payload(self) -> None:
        self.run_preview()
        payload = module.attach(final_list(YDAY), now=datetime.fromisoformat(f"{DAY}T13:30:00+08:00"))
        self.assertEqual((payload["preview"]["state"], payload["preview"]["date"]), ("ahead", DAY))

    def test_attach_never_breaks_the_list(self) -> None:
        payload = final_list(YDAY)
        with patch.object(module, "load_preview", side_effect=RuntimeError("boom")):
            self.assertIs(module.attach(payload), payload)
        self.assertNotIn("preview", payload)
        self.assertEqual(module.attach("x"), "x")

    def test_attach_tells_when_today_has_no_preview(self) -> None:
        with patch.dict(module._state, {"running": True, "lastRun": None}):
            payload = module.attach(final_list(YDAY), now=datetime.fromisoformat(f"{DAY}T09:00:00+08:00"))
        self.assertEqual((payload["previewNotice"], "preview" in payload), ({"state": "waiting", "date": DAY, "at": "13:10"}, False))

    def test_last_fridays_comparison_and_todays_notice_can_both_be_there(self) -> None:
        # 週一早上：畫面上是上週五的名單和它的預告對照，同時要講今天的預告 13:10 才有
        self.run_preview()
        monday = datetime.fromisoformat("2026-04-27T09:00:00+08:00")
        with patch.dict(module._state, {"running": True, "lastRun": None}):
            payload = module.attach(final_list(DAY, long=("1001",)), now=monday)
        self.assertEqual((payload["preview"]["state"], payload["preview"]["date"]), ("settled", DAY))
        self.assertEqual(payload["previewNotice"], {"state": "waiting", "date": "2026-04-27", "at": "13:10"})

    def test_no_notice_once_todays_preview_is_stored(self) -> None:
        self.run_preview()
        with patch.dict(module._state, {"running": True, "lastRun": {"date": DAY, "skipped": "先前那次沒成"}}):
            payload = module.attach(final_list(YDAY), now=datetime.fromisoformat(f"{DAY}T13:11:00+08:00"))
        self.assertEqual((payload["preview"]["state"], "previewNotice" in payload), ("ahead", False))

    def test_an_error_leaves_neither_key_behind(self) -> None:
        self.run_preview()
        payload = final_list(DAY, long=("1001",))
        with patch.dict(module._state, {"running": True, "lastRun": None}), patch.object(module, "notice_view", side_effect=RuntimeError("boom")):
            module.attach(payload, now=datetime.fromisoformat("2026-04-27T09:00:00+08:00"))
        self.assertEqual(("preview" in payload, "previewNotice" in payload, payload["status"]), (False, False, "ok"))

    def test_switched_off_means_nothing_is_attached(self) -> None:
        self.run_preview()
        with patch.dict("os.environ", {"HANSTOCK_PICK_PREVIEW": "0"}), patch.dict(module._state, {"running": True}):
            payload = module.attach(final_list(YDAY), now=datetime.fromisoformat(f"{DAY}T13:30:00+08:00"))
        self.assertEqual(("preview" in payload, "previewNotice" in payload), (False, False))

    def test_no_preview_key_when_there_is_nothing_to_show(self) -> None:
        payload = module.attach(final_list(YDAY), now=datetime.fromisoformat(f"{DAY}T13:30:00+08:00"))      # 這一台沒在跑排程：連提示都不給
        self.assertEqual(("preview" in payload, "previewNotice" in payload), (False, False))

    def test_short_codes_lists_the_previewed_shorts_for_the_eligibility_warmer(self) -> None:
        self.assertEqual(module.short_codes(), set())
        self.run_preview(taiex=900.0)
        self.assertEqual(module.short_codes(), {"2222"})

    def test_short_codes_include_the_candidates_listed_when_close_to_the_line(self) -> None:
        self.run_preview(taiex=1075.0)
        self.assertEqual((module.load_preview(DAY)["short"]["picks"], module.short_codes()), ([], {"2222"}))

    def test_a_stored_row_that_cannot_be_read_counts_as_no_preview(self) -> None:
        self.run_preview()
        with database.get_connection() as connection:
            connection.execute("UPDATE pick_list_preview SET payload = '{broken'")
        self.assertIsNone(module.load_preview(DAY))
        with database.get_connection() as connection:
            connection.execute("UPDATE pick_list_preview SET payload = '[1, 2]'")
        self.assertIsNone(module.load_preview(DAY))

    def test_route_carries_the_preview_and_the_dry_run_route_does_not_store(self) -> None:
        self.run_preview()
        client = TestClient(persistent_app.app)
        with patch.object(sm, "cached", return_value=final_list(YDAY)), patch.object(module, "_now", return_value=datetime.fromisoformat(f"{DAY}T13:30:00+08:00")):
            body = client.get("/api/hub/pick-lists").json()
        self.assertEqual((body["preview"]["state"], body["preview"]["date"], sorted(codes(body["preview"]["long"]["picks"]))), ("ahead", DAY, ["1001", "1002", "1003"]))
        self.assertEqual(body["flags"]["status"], "ok")
        status = client.get("/api/hub/pick-lists/preview/status").json()
        self.assertEqual((status["status"], status["latest"]["date"], status["latest"]["long"], status["latest"]["short"]), ("ok", DAY, 3, 0))

    def test_route_gives_the_preview_even_before_any_list_was_ever_computed(self) -> None:
        self.run_preview()
        with patch.object(sm, "cached", return_value=None), patch.object(module, "_now", return_value=datetime.fromisoformat(f"{DAY}T13:30:00+08:00")):
            body = TestClient(persistent_app.app).get("/api/hub/pick-lists").json()
        self.assertEqual((body["status"], body["preview"]["state"], body["preview"]["date"]), ("pending", "ahead", DAY))

    def test_run_route_is_a_dry_run_unless_told_otherwise(self) -> None:
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return {"date": DAY, "stored": kwargs["store"]}

        client = TestClient(persistent_app.app)
        with patch.object(module, "run_preview", side_effect=fake):
            self.assertEqual(client.post("/api/hub/pick-lists/preview/run").json(), {"status": "ok", "result": {"date": DAY, "stored": False}})
            client.post(f"/api/hub/pick-lists/preview/run?day={DAY}&scale=1")
            client.post("/api/hub/pick-lists/preview/run?dry=0")
            self.assertEqual(client.post("/api/hub/pick-lists/preview/run?day=tomorrow").status_code, 422)
            self.assertEqual(client.post("/api/hub/pick-lists/preview/run?scale=0").status_code, 422)
        self.assertEqual(calls, [{"day": None, "scale": module.VOLUME_SCALE, "store": False}, {"day": DAY, "scale": 1.0, "store": False},
                                 {"day": None, "scale": module.VOLUME_SCALE, "store": True}])

    def test_the_scheduler_is_started_with_the_other_collectors(self) -> None:
        self.assertIn("start_pick_list_preview_collector()", inspect.getsource(persistent_app._persistent_lifespan))

    def test_eligibility_warmer_also_covers_the_previewed_shorts(self) -> None:
        self.run_preview(taiex=900.0)
        with patch.object(persistent_app, "_group_stock_codes", return_value=["2330"]), patch.object(module.pick_list_flags, "short_list_codes", return_value=set()):
            self.assertEqual(persistent_app._eligibility_codes(), ["2222", "2330"])


if __name__ == "__main__":
    unittest.main()


class MarginArrivalTests(unittest.TestCase):
    """2026-12-05 複查：預告沿用「前一天」的券資比，可是前一天的融資融券表也可能還沒到齊（上市、上櫃分開進來，鏡像排程漏跑過）。
    要照收盤名單同一條規則看前一天的到了沒：這檔前天有、昨天沒有＝還沒到，不能當成 0%；卡片要知道這次有沒有真的篩過。"""

    def marginable(self, series: dict[str, sm.StockSeries], *, arrived: tuple[str, ...], short: int = 10) -> None:
        """每一檔前天都有融資融券資料；arrived 這幾檔昨天也有（其他的＝昨天的還沒到）。昨天的表本身有東西（別檔的）。"""
        for code, s in series.items():
            has = code in arrived
            s.margin = {DBY: 100, **({YDAY: 100} if has else {})}
            s.short = {DBY: short, **({YDAY: short} if has else {})}
            s.margin_days, s.short_days = {DBY, YDAY}, {DBY, YDAY}

    def test_a_row_missing_yesterday_but_there_the_day_before_is_not_read_as_zero(self) -> None:
        hist, bar = split(short_base()[0])
        self.marginable({"1234": hist}, arrived=(), short=46)
        s = module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY)[0]["1234"]
        self.assertIsNone(pl.short_ratio_at(s, len(s.dates) - 1))

    def test_a_row_there_on_both_days_is_carried_as_before(self) -> None:
        hist, bar = split(short_base()[0])
        self.marginable({"1234": hist}, arrived=("1234",), short=25)
        s = module.with_today({"1234": hist}, {"1234": bar}, DAY, YDAY)[0]["1234"]
        self.assertEqual(pl.short_ratio_at(s, len(s.dates) - 1), 25.0)

    def test_the_preview_says_the_ratio_was_checked_when_yesterdays_table_is_all_there(self) -> None:
        series, live = universe()
        self.marginable(series, arrived=("1001", "1002", "1003", "2222"))
        got = preview(series, live, 1921.0, above=False)["short"]
        self.assertEqual((got["ratioChecked"], codes(got["picks"]), got["picks"][0]["why"]["shortRatio"]), (True, ["2222"], 10.0))

    def test_the_preview_says_it_was_not_checked_when_yesterdays_table_is_only_partly_there(self) -> None:
        # 四檔裡只有一檔昨天的到了：2222 的券資比看不出來——照樣列（跟收盤名單一樣），可是不寫 0%，而且整份標成「沒篩過」
        series, live = universe()
        self.marginable(series, arrived=("1001",), short=46)
        got = preview(series, live, 1921.0, above=False)["short"]
        self.assertEqual((got["ratioChecked"], codes(got["picks"])), (False, ["2222"]))
        self.assertIsNone(got["picks"][0]["why"]["shortRatio"])

    def test_the_preview_says_it_was_not_checked_when_yesterdays_table_is_missing(self) -> None:
        series, live = universe()
        for s in series.values():
            s.margin, s.short, s.margin_days, s.short_days = {DBY: 100}, {DBY: 46}, {DBY}, {DBY}
        got = preview(series, live, 1921.0, above=False)["short"]
        self.assertEqual((got["ratioChecked"], codes(got["picks"])), (False, ["2222"]))
        self.assertIsNone(got["picks"][0]["why"]["shortRatio"])

    def test_with_no_margin_data_at_all_it_was_not_checked(self) -> None:
        series, live = universe()
        self.assertIs(preview(series, live, 1921.0, above=False)["short"]["ratioChecked"], False)

    def test_stocks_read_in_later_batches_count_towards_whether_the_table_arrived(self) -> None:
        series, live = universe()
        self.marginable(series, arrived=("1001", "1002", "1003", "2222"))
        batch = {}
        for k in range(7):
            hist, quote = split(short_base()[0], code=f"300{k}")
            live[f"300{k}"] = quote
            batch[f"300{k}"] = hist
        self.marginable(batch, arrived=())                  # 後面那一批（其他股票）昨天的都還沒到：4 ÷ 11，不算到齊
        self.assertIs(preview(series, live, 1921.0, above=False, more=iter([batch]))["short"]["ratioChecked"], False)
        self.marginable(batch, arrived=tuple(batch))
        self.assertIs(preview(series, live, 1921.0, above=False, more=iter([batch]))["short"]["ratioChecked"], True)

    def test_the_candidates_listed_close_to_the_line_carry_the_same_flag(self) -> None:
        series, live = universe()
        self.marginable(series, arrived=("1001",))
        got = preview(series, live, 1075.0)["short"]        # 月線上、離月線很近：做空候選
        self.assertEqual((got["ratioChecked"], codes(got["alt"])), (False, ["2222"]))


class RunPreviewMarginTests(DbCase):
    """真的從資料庫讀的時候：融資融券表要連前幾天的一起讀，才分得出「昨天的還沒到」跟「本來就不能融資融券」。"""

    def margins(self, rows: list[tuple[str, str, int, int]]) -> None:
        """rows＝[(日期, 代號, 融資餘額, 融券餘額)]"""
        with database.get_connection() as connection:
            sm._schema(connection)
            connection.executemany("INSERT OR REPLACE INTO model_margin_daily (trade_date, stock_code, balance) VALUES (?, ?, ?)", [(d, c, m) for d, c, m, _s in rows])
            connection.executemany("INSERT OR REPLACE INTO model_short_daily (trade_date, stock_code, balance) VALUES (?, ?, ?)", [(d, c, sh) for d, c, _m, sh in rows])

    def short_side(self) -> dict:
        return self.run_preview(taiex=900.0, store=False)["preview"]["short"]

    def test_a_row_that_has_not_arrived_yesterday_is_not_taken_for_zero(self) -> None:
        both = [(d, c, 100, 10) for d in (DBY, YDAY) for c in ("1001", "1002", "1003")]
        self.margins(both + [(DBY, "2222", 100, 46)])        # 2222 前天券資比 46%，昨天的還沒到
        got = self.short_side()
        self.assertEqual((got["ratioChecked"], codes(got["picks"])), (False, ["2222"]))
        self.assertIsNone(got["picks"][0]["why"]["shortRatio"])

    def test_with_yesterdays_rows_in_the_30_percent_rule_is_applied(self) -> None:
        self.margins([(d, c, 100, 10) for d in (DBY, YDAY) for c in ("1001", "1002", "1003")] + [(DBY, "2222", 100, 20), (YDAY, "2222", 100, 31)])
        got = self.short_side()
        self.assertEqual((got["ratioChecked"], got["picks"]), (True, []))

    def test_a_stock_that_was_never_marginable_is_still_zero(self) -> None:
        self.margins([(d, c, 100, 10) for d in (DBY, YDAY) for c in ("1001", "1002", "1003")])      # 2222 兩天都沒有：本來就不能融資融券
        got = self.short_side()
        self.assertEqual((got["ratioChecked"], codes(got["picks"]), got["picks"][0]["why"]["shortRatio"]), (True, ["2222"], 0.0))


class LoadTests(DbCase):
    """2026-12-05 複查：13:10 是盤中，這一段計算不能比需要的重。"""

    def test_each_stock_series_is_built_only_once(self) -> None:
        # 原本每一檔先建一次（到昨天的日K）、接上今天那一根再建一次，均線那些全部算兩遍
        built: list[str] = []
        real = sm.StockSeries

        class Counting(real):
            def __init__(self, code, *args, **kwargs):
                built.append(code)
                super().__init__(code, *args, **kwargs)

        with patch.object(sm, "StockSeries", Counting):
            result = self.run_preview(taiex=900.0, store=False)
        self.assertEqual((result["short"], sorted(built)), (1, ["1001", "1002", "1003", "2222"]))

    def test_bars_are_read_a_few_stocks_at_a_time_with_a_pause_before_each_batch(self) -> None:
        # 一次讀太多檔，資料庫那一下會佔住 CPU 幾十毫秒，盤中報價的請求只能等；一批少一點、每批之前停一下讓別人先跑
        from heilong_backtest import _load_bars as real_load

        sizes: list[int] = []
        pauses: list[float] = []

        def load(codes, **kwargs):
            sizes.append(len(codes))
            return real_load(codes, **kwargs)

        with patch.object(module, "LOAD_CHUNK", 2, create=True), patch("heilong_backtest._load_bars", side_effect=load), \
             patch.object(module.time, "sleep", side_effect=pauses.append):
            result = self.run_preview(taiex=900.0, store=False)
        self.assertEqual((result["short"], sizes), (1, [2, 1, 1]))          # 有族群的三檔分兩批；其他股票一檔
        self.assertEqual(pauses, [module.PAUSE_SECONDS] * 3)
        self.assertLessEqual(module.LOAD_CHUNK, 50)

    def test_the_other_stocks_are_not_read_when_no_short_list_is_needed(self) -> None:
        from heilong_backtest import _load_bars as real_load

        sizes: list[int] = []

        def load(codes, **kwargs):
            sizes.append(len(codes))
            return real_load(codes, **kwargs)

        with patch("heilong_backtest._load_bars", side_effect=load):
            self.run_preview(store=False)                   # 月線上、離月線不近
        self.assertEqual(sizes, [3])


class QuoteTimeTests(DbCase):
    """2026-12-05 複查：卡片上寫「用幾點幾分的報價」，要寫真的讀到報價的時間。"""

    def slow(self, seconds: float, at: str, **kwargs) -> dict:
        tick = [1000.0]

        def live(universe):
            tick[0] += seconds                              # 抓全市場報價花了這麼久
            return {c: q for c, q in self.live.items() if c in universe}

        with patch.object(module, "_tick", create=True, side_effect=lambda: tick[0]):
            return module.run_preview(now=datetime.fromisoformat(f"{DAY}T{at}+08:00"), live=live, taiex=lambda day: 1079.0, min_quotes=2, **kwargs)

    def test_the_time_shown_is_when_the_quotes_were_read_not_when_the_fetch_began(self) -> None:
        self.slow(125.0, "13:10:20")
        got = module.load_preview(DAY)
        self.assertEqual((got["at"], got["computedAt"]), ("13:12", f"{DAY}T13:12:25+08:00"))

    def test_quotes_read_after_1325_are_not_stored(self) -> None:
        # 開始抓的時候還沒 13:25、讀到的時候已經進了收盤前的集合競價：那不是「盤中現在的價」，不存
        result = self.slow(20.0, "13:24:50")
        self.assertIn("13:25", result["skipped"])
        self.assertIsNone(module.load_preview(DAY))

    def test_a_dry_run_reports_the_time_too_but_is_not_tied_to_the_window(self) -> None:
        result = self.slow(20.0, "13:24:50", store=False)
        self.assertEqual((result["at"], result["stored"]), ("13:25", False))
