# 每日名單（做多／做空） Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每個交易日收盤後產生做多、做空各最多 5 檔的名單，附大盤燈號、同條件近一年回測、公布後不能改的實盤成績表，放在網站工具列的「每日名單」。

**Architecture:** HanStock 新增 `pick_lists.py`（純函式：特徵、訊號、模擬、逐日回測、燈號；加一張 SQLite 實盤紀錄表），由 `stock_models.run_once()` 算完模型後用同一份 `ctx` 呼叫，結果存進 `stock_models_cache` 的 `pickLists`，`GET /api/hub/pick-lists` 只讀快取。tw-groups 的 Worker 轉發 `/api/pick-lists`，前端加一個面板。

**Tech Stack:** Python 3.13 純標準函式庫（不加 numpy／pandas）、SQLite（`database.get_connection`）、FastAPI、pytest／unittest；前端是 `build/client_body.html` 的原生 JS，`node build/assemble.js` 產生 `src/index.js`。

**Spec:** `docs/superpowers/specs/2026-12-04-daily-pick-lists-design.md`

## Global Constraints

- 做多：+10% 停利、−10% 停損、最多 5 個交易日；近 20 日漲幅 ≥ 15%；量 ≤ 20 日均量 × 0.7 連續 2 天；最強 5 個族群；收盤 > 樞紐線、DIF > 0；加權收盤 > 月線。
- 做空：加權收盤 < 月線；今天收盤 < 轉換線且 < 樞紐線、昨天不是；DIF < 0 且前 5 天內有 ≥ 0；券資比 > 30% 不選（沒資料不看）；停損 +5%、收盤回補。
- 共同：收盤 ≥ 10、20 日均成交值 ≥ 50,000,000、至少 60 根日K；每天每張名單最多 5 檔。
- 成本用 `stock_models.COST_PCT`（做多）、`stock_models.DAYTRADE_COST_PCT`（當沖空）；漲跌停門檻用 `stock_models.LIMIT_UP_GAP_PCT`（9.5）。
- 回測挑名單不能用隔天以後的資料（先排序取前 5，再模擬）。
- 計算只在 `stock_models.run_once()` 的背景執行緒跑；API 請求路徑只讀快取。
- 不改原本 12 個模型的條件、數字、輸出。
- 網站文字用繁體中文；程式註解照專案慣例（繁體中文、寫日期與原因）。
- tw-groups：改 `build/` → `node build/assemble.js` → `node --check src/index.js`，`src/index.js` 一起 commit。

## Review Focus

1. `until` 那天的加權指數還沒進來：燈號要是 pending、整包回 `status: "pending"`，不能當成「月線之下」出做空名單，也不能寫進實盤紀錄。（Task 1、Task 6 的測試）
2. 凍結後重算（隔天 10:00 部署、`until` 還是昨天）：實盤紀錄不能變，頁面顯示的名單要是紀錄裡那份，不是重算出來的另一份。（Task 5、Task 6）
3. 某檔那天沒有日K（停牌）或開盤漲停／跌停：不能被選、或選了但標 `skipped` 不算成績、也不佔「持有中」。（Task 3、Task 4）
4. 同一檔連續幾天符合：持有中不重複選；出場隔天才可以再選；名額要往下遞補而不是空著。（Task 4）
5. 前端拿到 `pending`、`error`、空陣列、缺欄位：面板顯示說明文字，不能整個壞掉；名稱、族群名要跳脫。（Task 8）

---

### Task 1: 特徵與大盤燈號

**Files:**
- Create: `pick_lists.py`
- Test: `tests/test_pick_lists.py`

**Interfaces:**
- Consumes: `stock_models.StockSeries`（`dates/open/high/low/close/vol/v20/value20/hot_rank/hot_group/cold_group/short_ratio`）、`stock_models._ma`
- Produces:
  - 常數 `LONG_TARGET_PCT=10.0, LONG_STOP_PCT=10.0, LONG_HOLD_DAYS=5, LONG_MIN_GAIN20=15.0, QUIET_RATIO=0.7, QUIET_DAYS=2, SHORT_STOP_PCT=5.0, SHORT_MAX_RATIO=30.0, DIF_FRESH_DAYS=5, MIN_VALUE=50_000_000, MIN_BARS=60, MAX_PICKS=5, GROUP_TOP=5, TENKAN_DAYS=9, KIJUN_DAYS=26`
  - `features(s: StockSeries) -> dict[str, list]`：鍵 `tenkan, kijun, dif, vol_ratio`，各一串跟 `s.dates` 等長（算不出來的位置是 `None`）；結果快取在 `s._pl`。
  - `market_map(index_rows: list[tuple[str, float]]) -> dict[str, bool]`：只含有滿 20 根的日期，值＝收盤 > 20 日均。
  - `market_light(index_rows, until: str) -> dict`：`{"status": "ok", "date", "close", "ma20", "above", "gapPct", "streak"}`；`until` 不在 `market_map` 裡回 `{"status": "pending", "date": 最後一天或 None}`。

- [ ] **Step 1: 寫測試**（`tests/test_pick_lists.py`，檔頭放共用的合成日K 產生器）

```python
def mk(closes, *, highs=None, lows=None, opens=None, vols=None, code="1234", start=date(2026, 1, 5)) -> sm.StockSeries
# highs／lows 沒給＝max／min(open, close)；vols 沒給＝每天 1000 張

class FeatureTests(unittest.TestCase):
    def test_tenkan_kijun_are_midpoints_of_9_and_26_bars(self):
        s = mk([100.0] * 30, highs=[110.0] * 29 + [130.0], lows=[90.0] * 30)
        f = pl.features(s)
        self.assertIsNone(f["tenkan"][7]); self.assertEqual(f["tenkan"][8], 100.0)
        self.assertIsNone(f["kijun"][24]); self.assertEqual(f["kijun"][25], 100.0)
        self.assertEqual(f["tenkan"][29], 110.0); self.assertEqual(f["kijun"][29], 110.0)
    def test_dif_is_ema12_minus_ema26_seeded_with_first_close(self):
        s = mk([100.0, 110.0, 110.0]); f = pl.features(s)
        self.assertEqual(f["dif"][0], 0.0)
        self.assertAlmostEqual(f["dif"][1], 10 * (2 / 13 - 2 / 27), places=9)
    def test_vol_ratio_needs_20_days(self):
        s = mk([100.0] * 21, vols=[1000.0] * 20 + [500.0]); f = pl.features(s)
        self.assertIsNone(f["vol_ratio"][18]); self.assertEqual(f["vol_ratio"][19], 1.0)
        self.assertAlmostEqual(f["vol_ratio"][20], 500 / 975, places=9)
    def test_features_cached_on_series(self): self.assertIs(pl.features(s), pl.features(s))

class MarketTests(unittest.TestCase):
    def test_map_skips_first_19_days_and_compares_with_ma20(self):   # 20 天都 100、第 21 天 101 → 第 20 天 False（等於不算之上）、第 21 天 True
    def test_light_ok_fields(self):      # above、gapPct（兩位小數）、streak＝同一邊連續天數
    def test_light_pending_when_until_missing(self):
        self.assertEqual(pl.market_light(rows, "2026-03-02")["status"], "pending")
    def test_light_pending_when_no_rows(self): self.assertEqual(pl.market_light([], "2026-03-02"), {"status": "pending", "date": None})
```

- [ ] **Step 2: 跑測試確認失敗** `python -m pytest tests/test_pick_lists.py -q` → `ModuleNotFoundError: pick_lists`
- [ ] **Step 3: 實作** 上面三個函式。EMA：`e[0]=close[0]`、`e[i]=a*close[i]+(1-a)*e[i-1]`、`a=2/(n+1)`。
- [ ] **Step 4: 跑測試確認通過**
- [ ] **Step 5: Commit**

### Task 2: 做多、做空訊號

**Files:** Modify `pick_lists.py`；Test `tests/test_pick_lists.py`

**Interfaces:**
- Consumes: Task 1 的 `features`
- Produces:
  - `long_signal(s, i: int, market: dict[str, bool] | None, *, need_market: bool = True) -> dict | None`
    回 `{"group", "groupRank"(1 起算), "gain20"(%, 1 位), "volRatio"(2 位), "quietDays", "aboveTenkan", "tenkan", "kijun", "_sort": 未四捨五入的量比}`
  - `short_signal(s, i: int, market: dict[str, bool] | None) -> dict | None`
    回 `{"tenkan", "kijun", "dayPct"(%, 2 位), "difDays"(DIF 翻負第幾天，1～5), "shortRatio"(1 位或 None), "group", "_sort": -value20}`
  - `market=None`＝不判斷大盤（單元測試用）；有給時做多要 `market.get(日期) is True`、做空要 `is False`（缺日期兩邊都不成立）。

- [ ] **Step 1: 寫測試**：先做一個「全部符合」的基準序列（`long_base()`、`short_base()` 各回 `(s, i)`），每個測試只弄壞一條再斷言 `None`。

```python
class LongSignalTests(unittest.TestCase):
    def test_base_series_passes_with_expected_why(self):
        # 80 根：前 59 根 100，之後 20 根一路漲到 130（近 20 日 +30%），最後 2 天量 400（20 日均量 1000 上下 → 量比 < 0.7）
        why = pl.long_signal(s, i, {s.dates[i]: True})
        self.assertEqual(why["group"], "測試族群"); self.assertEqual(why["groupRank"], 1); self.assertEqual(why["quietDays"], 2)
    def test_needs_market_above(self):            # market={日期: False} → None；need_market=False → 有
    def test_market_date_missing_fails(self):     # market={} → None
    def test_needs_top5_group(self):              # hot_rank 5（第 6 名）→ None；沒有 hot_rank → None
    def test_needs_gain20_15(self):               # 近 20 日 +14.9% → None
    def test_needs_two_quiet_days(self):          # 昨天量比 0.71 → None
    def test_needs_above_kijun_and_dif_positive(self)
    def test_needs_price_value_and_60_bars(self)  # 收盤 9.9、value20 4999 萬、i=58 各自 → None
class ShortSignalTests(unittest.TestCase):
    def test_base_series_passes(self):            # difDays、dayPct 對
    def test_needs_market_below(self):            # {日期: True} → None；{} → None
    def test_yesterday_already_below_both_fails(self)
    def test_below_only_one_line_fails(self)
    def test_dif_negative_longer_than_5_days_fails(self)
    def test_short_ratio_above_30_fails_and_missing_is_ignored(self)
```

- [ ] **Step 2: 跑測試確認失敗**
- [ ] **Step 3: 實作**。`quietDays`＝從 i 往回連續 `vol_ratio ≤ 0.7` 的天數。`hot_rank`／`cold_group` 測試裡直接塞 `s.hot_rank = {日期: 0}`、`s.hot_group = {日期: "測試族群"}`。
- [ ] **Step 4: 跑測試確認通過**
- [ ] **Step 5: Commit**

### Task 3: 單筆模擬與統計

**Files:** Modify `pick_lists.py`；Test `tests/test_pick_lists.py`

**Interfaces:**
- Produces:
  - `simulate_long(s, i) -> dict`、`simulate_short(s, i) -> dict`：一定回 dict，`status` ∈ `pending`（還沒有隔天K）、`skipped`（開盤漲停／跌停，`reason` ∈ `limitUp`／`limitDown`）、`open`（做多還沒出場，照最新收盤算）、`closed`。
    欄位：`code, signal, status, reason, entryDate, entry, exitDate, exit, ret, days, entryIdx, exitIdx`（pending／skipped 沒有的填 `None`）。`reason`：做多 `target｜stop｜time`，做空 `stop｜close`。`ret` 是 %（兩位）、已扣成本。
  - `summarize(trades) -> dict`：只算 `closed`。`{"trades", "wins", "winRate", "targetRate", "stopRate", "avgRet", "avgWin", "avgLoss"(負數), "total"}`；沒有交易時數字欄位是 `None`、`trades` 是 0。
  - `months(trades) -> list[dict]`：依 `signal` 的年月，`[{"ym", "trades", "winRate", "avgRet"}]` 舊到新，只算 `closed`。

- [ ] **Step 1: 寫測試**

```python
class SimulateLongTests(unittest.TestCase):
    # 訊號日收盤 100；隔天開 100
    def test_target_hit_intraday(self):       # 第 2 天高 111 → exit 110、reason target、ret = 10 - COST_PCT
    def test_stop_hit_intraday(self):         # 低 89 → exit 90、ret = -10 - COST_PCT
    def test_same_day_both_counts_as_stop(self)
    def test_gap_open_beyond_stop_uses_open(self):    # 第 2 天開 85 → exit 85
    def test_gap_open_beyond_target_uses_open(self):  # 第 2 天開 115 → exit 115
    def test_entry_day_gap_rules_do_not_apply(self):  # 進場那天的開盤就是進場價，只看高低
    def test_time_exit_on_fifth_day_close(self):      # 5 天都沒碰到 → 第 5 天收盤、reason time、days 5
    def test_open_when_less_than_five_days(self):     # 只有 3 根 → status open、exit＝最新收盤
    def test_pending_without_next_bar(self)
    def test_limit_up_open_is_skipped(self):          # 開 109.5 → skipped／limitUp
class SimulateShortTests(unittest.TestCase):
    def test_cover_at_close(self):            # 開 100 收 97 高 101 → ret = 3 - DAYTRADE_COST_PCT
    def test_stop_at_plus_5(self):            # 高 105 → exit 105、ret = -5 - DAYTRADE_COST_PCT
    def test_limit_down_open_is_skipped(self) # 開 90.5
    def test_pending_without_next_bar(self)
class SummaryTests(unittest.TestCase):
    def test_counts_only_closed(self); def test_rates_and_averages(self); def test_empty(self); def test_months_grouping(self)
```

- [ ] **Step 2–4: 失敗 → 實作 → 通過**。做多迴圈：進場日 `e=i+1`，`last=e+4`；`j>e` 時先看開盤跳空（≤ 停損價或 ≥ 停利價照開盤價），再看 `low ≤ stop`（先停損），再看 `high ≥ target`，`j == last` 收盤出。
- [ ] **Step 5: Commit**

### Task 4: 逐日回測（每天最多 5 檔、做多不重複選）

**Files:** Modify `pick_lists.py`；Test `tests/test_pick_lists.py`

**Interfaces:**
- Produces: `run_backtest(series: dict[str, StockSeries], days: list[str], market: dict[str, bool] | None, *, side: str, hold_out: set[str] | None = None, need_market: bool = True) -> dict`
  回 `{"trades": [open／closed 的交易，依訊號日、名次], "picks": {日期: [{"code", "rank"(1 起算), "i", "why", "trade"}]}}`。
  `days` 舊到新；`hold_out`＝最後一天不選的代號（實盤紀錄裡還在持有的）。`need_market=False` 只給做多觀察名單用。

- [ ] **Step 1: 寫測試**（訊號函式用 `unittest.mock.patch.object(pl, "long_signal", ...)` 換成查表的假訊號，專心測排序／上限／不重複）

```python
class BacktestTests(unittest.TestCase):
    def test_top5_by_sort_key_no_lookahead(self):   # 7 檔同一天有訊號、量比最小的第 2 檔隔天開盤漲停：picks 是量比最小的 5 檔（含那檔，trade.status skipped），trades 只有 4 筆
    def test_no_repick_while_holding(self):         # 同一檔連 3 天有訊號、第一筆抱滿 5 天：只選一次；出場那天的訊號也不選，出場隔天的訊號才選
    def test_skipped_pick_does_not_block_next_day(self)
    def test_slot_refills_when_held_stock_is_excluded(self):  # 持有中的那檔排第 1 名也不佔名額，名單往下補滿 5 檔
    def test_hold_out_applies_only_to_last_day(self)
    def test_short_side_ranks_by_value_and_allows_repeat_days(self)
    def test_stock_without_bar_that_day_is_not_picked(self)
    def test_last_day_picks_are_pending(self)
```

- [ ] **Step 2–4: 失敗 → 實作 → 通過**。做法：每檔從 `bisect_left(s.dates, days[0])` 起逐日呼叫訊號函式，依日期分桶；再依 `days` 順序處理：做多先去掉 `i <= busy[code]` 的，最後一天再去掉 `hold_out`；依 `(why["_sort"], code)` 排序取前 `MAX_PICKS`；逐一模擬，`open`／`closed` 的進 `trades` 並設 `busy[code] = exitIdx`。輸出前把 `why` 裡的 `_sort` 拿掉。
- [ ] **Step 5: Commit**

### Task 5: 實盤紀錄表

**Files:** Modify `pick_lists.py`；Test `tests/test_pick_lists_log.py`（暫存 SQLite，照 `tests/test_stock_models.py` 的 `patch.object(database, "DB_PATH", ...)` 作法）

**Interfaces:**
- Produces:
  - 表 `pick_list_log(list_date, side, stock_code, stock_name, rank, why, status, entry_date, entry, exit_date, exit, ret, reason, held_days, logged_at, PRIMARY KEY (list_date, side, stock_code))`
  - `frozen(list_date: str, now: datetime) -> bool`：`list_date` 之後有任何一個平日「已經過了 08:30」就是 True。
  - `record(list_date, side, picks: list[dict], names: dict[str, str], now) -> bool`：凍結了回 False 什麼都不動；否則把那天那一邊整份換掉（`picks` 空的也照換）回 True。
  - `settle(series) -> int`：`status` 是 `pending`／`open` 的列用 `simulate_long`／`simulate_short` 重算並寫回；`closed`／`skipped` 不動；回更新的列數。
  - `log_rows(*, limit: int = 300) -> list[dict]`（新到舊；`why` 已解成 dict）、`logged_picks(list_date, side) -> list[dict]`（依名次）。

- [ ] **Step 1: 寫測試**

```python
class FrozenTests(unittest.TestCase):
    def test_same_evening_not_frozen(self)            # 週五 12/04 的名單、12/04 20:00 → False
    def test_weekend_not_frozen(self)                 # 12/06 週日 23:00 → False
    def test_monday_before_0830_not_frozen(self)      # 12/07 08:29 → False
    def test_monday_0830_frozen(self)                 # 12/07 08:30 → True
    def test_later_days_frozen(self)                  # 12/09 → True
class RecordSettleTests(unittest.TestCase):
    def test_record_replaces_until_frozen(self)       # 晚上寫兩次 → 留第二份；週一 09:00 再寫 → 回 False、內容不變
    def test_record_empty_list_clears_that_side_only(self)
    def test_settle_pending_to_open_to_closed(self)   # 分三次給越來越長的日K
    def test_settle_marks_limit_up_open_as_skipped(self)
    def test_closed_rows_never_change(self)           # 結算後把日K 價格改掉再 settle → ret 不變
    def test_settle_ignores_rows_without_series_or_date(self)
```

- [ ] **Step 2–4: 失敗 → 實作 → 通過**
- [ ] **Step 5: Commit**

### Task 6: 組 payload、接上選股模型的排程、API

**Files:**
- Modify: `pick_lists.py`（`build`、`taiex_rows`、文字常數）
- Modify: `stock_models.py`（`_input_key`、新 `_run_pick_lists`、`run_once`）
- Modify: `persistent_app.py`（新路由，放在 `/api/hub/stock-models/tuning` 後面）
- Test: `tests/test_pick_lists_log.py`

**Interfaces:**
- Produces:
  - `taiex_rows(ctx: dict) -> list[tuple[str, float]]`：`ctx["index"]["TAIEX"]` 加上 `fund_umbrella_series` 裡 `series='taiex'` 的列（同一天以後者為準），依日期排序。
  - `build(ctx: dict, now: datetime | None = None) -> dict`：見 spec 的 payload；`ctx["status"] != "ok"` 原樣回傳；燈號 pending 時回 `{"status": "pending", "reason": "等加權指數今天的收盤資料", "asOf": until}` 且不寫紀錄。
    每個 pick：`{"code", "name", "close", "pct", "rank", "why"}`。`long.logged`／`short.logged`＝這份名單有沒有進實盤紀錄。
    `long.holding`：紀錄裡 `status == "open"` 的做多，加 `last`（最新收盤）、`stillOk`（今天不看大盤還符合）。
    `long.watch`：大盤在月線下時 `run_backtest(..., need_market=False)` 最後一天的名單（不寫紀錄）；月線上是 `[]`。
    `live`: `{"since": 紀錄最早的 list_date 或 None, "long": summarize(...), "short": summarize(...), "rows": 最新 60 列}`。
  - `stock_models._run_pick_lists(ctx, input_key) -> None`：`build` → `_save_cache("pickLists", ...)`；例外只記 `_state["pickListsError"]`。
  - `GET /api/hub/pick-lists`：`cached("pickLists")`，沒有回 `{"status": "pending", "reason": "還沒算好（收盤後跟選股模型一起算），晚點再看"}`。

- [ ] **Step 1: 寫測試**

```python
class BuildTests(unittest.TestCase):   # 用 3～4 檔合成序列組一個小 ctx（series、bt_days、until、names、index）
    def test_pending_when_index_missing_for_until_and_nothing_logged(self)
    def test_market_above_gives_long_picks_and_no_short(self)      # long.enabled True、short.enabled False、short.picks == []
    def test_market_below_gives_watch_not_picks(self)              # long.picks == []、long.watch 有、紀錄裡沒有做多
    def test_recompute_after_freeze_shows_logged_list(self)        # 晚上算一次；隔天 10:00 換一個會選到別檔的 ctx 再算 → picks 還是原本那檔、logged True
    def test_late_first_run_is_not_logged(self)                    # 第一次就在凍結後算 → picks 有、logged False、紀錄是空的
    def test_holding_and_live_stats_come_from_log(self)
    def test_payload_is_json_serializable_and_has_no_private_keys(self)   # json.dumps 過、why 裡沒有 "_sort"
class HookTests(unittest.TestCase):
    def test_run_pick_lists_saves_cache(self)                      # patch pick_lists.build 回 {"status":"ok"} → cached("pickLists") 拿得到
    def test_run_pick_lists_swallows_errors(self)                  # build 丟例外 → 不往外丟、_state["pickListsError"] 有字
```

- [ ] **Step 2–4: 失敗 → 實作 → 通過**。`_input_key()` 尾端多接 `fund_umbrella.latest_index_date()`（包 try，失敗當空字串）。`run_once` 在 `_run_tuning(ctx, key)` 後面呼叫 `_run_pick_lists(ctx, key)`。
- [ ] **Step 5: 全部測試** `python -m pytest -q` → 全過（原本的測試數量不減）
- [ ] **Step 6: Commit**

### Task 7: 用三年考試資料重播驗證（不進版控）

**Files:** 暫存區腳本 `/tmp/claude-0/s/609559595736/scratchpad/exam/replay_prod.py`

- [ ] **Step 1:** 把考試的 `bars/*.npz`（還原日K）轉成 `StockSeries`，用正式的 `attach_hot_groups`（`UNRANKED_GROUP_NAMES` 排除）和加權指數（`taiex.json`）跑 `run_backtest`，`days`＝第 61 個交易日起。
- [ ] **Step 2:** 印 `summarize`：做多要在 730 筆上下（±15%）、勝率 53～57%、每筆 +0.9%～+1.5%；做空 546 筆上下（±15%）、勝率 56～60%、每筆 +0.35%～+0.65%。超出範圍就查出差在哪（不是調門檻去湊）。
- [ ] **Step 3:** 最近 250 天那一段另外印一次（正式站頁面上會看到的近一年數字大概長這樣）。

### Task 8: 前端面板（tw-groups）

**Files:**
- Modify: `build/assemble.js`（`/api/stock-models` 路由後面加 `/api/pick-lists` → `proxyHanstockBars("/api/hub/pick-lists", 120)`）
- Modify: `build/client_body.html`（樣式、`#picksModal`、工具列第一顆 `data-label="每日名單"`、JS、手機選股頁的分頁鈕）
- Regenerate: `src/index.js`

**Interfaces:**
- Consumes: Task 6 的 payload
- Produces: `picksPanelHtml(d) -> string`（純函式：吃 payload 回 HTML，方便用假資料測）、`openPicksPanel()`、`closePicksPanel()`、`renderPicksPanel()`；分頁狀態 `pkTab` ∈ `long｜short｜live`（存 `localStorage.pkTab`）。

- [ ] **Step 1:** 先寫假資料檢查腳本（暫存區）：用 Playwright 開本機頁面，攔 `/api/pick-lists` 回 4 種假資料（正常、大盤月線下、pending、缺欄位的怪資料），每種點開面板、切三個分頁，斷言沒有 console error、看得到關鍵字（「大盤」「做多名單」「實盤成績」），電腦寬度與 390px 各截圖。
- [ ] **Step 2:** 跑一次確認失敗（還沒有面板）。
- [ ] **Step 3:** 實作。版面照 spec：燈號橫條 → 三個分頁 → 名單列（`.hr-stk` + `data-code`，點了 `openStockChart`）→ 回測數字 → 按月份 → 最近 20 筆 → 規則、但書。所有後端字串過 `wlEsc`。
- [ ] **Step 4:** `node build/assemble.js && node --check src/index.js`，重跑檢查腳本到全過，看截圖。
- [ ] **Step 5: Commit**（`build/` 和 `src/index.js` 一起）

### Task 9: 上線與核對

- [ ] HanStock：push 分支 → PR → CI 過 → squash merge；等 Railway 部署好。
- [ ] 經 Worker 打 `/api/stock-models` 確認原本的還正常，再看 `/api/hub/pick-lists`（tw-groups 上線前可用 `ops.yml` 或等前端上線）。
- [ ] tw-groups：照專案慣例合併到 main → Cloudflare 部署。
- [ ] 正式站核對：`/api/pick-lists` 有資料、首頁報價 API（`/api/quotes` 之類首頁在用的）回應正常、面板打得開（截圖）。
