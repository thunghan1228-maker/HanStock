from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import pytest

import stock_history_service
import intraday_kline_signals as module
from intraday_kline_signals import IntradayKlineSignalMonitor

TW_OFFSET_MS = 8 * 60 * 60 * 1000
BASE_DAY_UTC_MS = int(datetime(2026, 9, 18, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
FIVE_MIN_MS = 5 * 60 * 1000


def ts(hour: int, minute: int) -> int:
    """回傳2026-09-18當天，指定台北時間(hour:minute)的bar起始ms。"""
    return BASE_DAY_UTC_MS + (hour * 60 + minute) * 60 * 1000 - TW_OFFSET_MS


def bar(hour: int, minute: int, o: float, h: float, l: float, c: float) -> dict:
    return {"ts": ts(hour, minute), "open": o, "high": h, "low": l, "close": c}


def prev_day_bar(hour: int, minute: int, close: float, low: float | None = None, days_ago: int = 1) -> dict:
    """幾天前（預設昨天2026-09-17）的5分K，給MA20跨日種子用。"""
    low = close - 0.5 if low is None else low
    return {"ts": ts(hour, minute) - days_ago * 24 * 60 * 60 * 1000,
            "open": close, "high": close + 0.5, "low": low, "close": close, "volume": 10}


@pytest.fixture(autouse=True)
def _isolated_bars_5m_store(monkeypatch):
    """預設沒有昨天的5分K種子、也不真的寫本機資料庫；要測種子的測試自己再覆蓋。"""
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: [])
    monkeypatch.setattr(module, "save_stock_bars_5m_many", lambda bars_by_code: 0)
    monkeypatch.setattr(module, "save_stock_bars_5m", lambda code, bars: 0)
    monkeypatch.setattr(module, "prune_stock_bars_5m", lambda *args, **kwargs: 0)
    monkeypatch.setattr(module, "bars_5m_coverage_complete", lambda code, trade_date: False)
    # 2026-12-11：收盤後校正也掃 tick_scan_codes 多出來的那些；測試預設不帶（要測的自己覆蓋），也不碰資料庫
    monkeypatch.setattr(module, "tick_scan_codes", lambda: frozenset())
    monkeypatch.setattr(module, "bars_5m_coverage_report",
                        lambda code, trade_date: {"structureOk": False, "pricesOk": None, "complete": False})
    monkeypatch.setattr(module, "load_stock_bars_5m_on", lambda code, trade_date: [])
    monkeypatch.setattr(module, "_last_reset_trade_date", None)
    monkeypatch.setattr(module, "_pending_bars_5m", {})
    monkeypatch.setattr(module, "_pending_bars_count", 0)


def new_monitor(
    monkeypatch, prev_close: float | None = 100.0, prev_high: float | None = 101.0,
    ma_alignment_score: int | None = None, prev_low: float | None = None,
):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    previous = []
    if prev_close is not None:
        previous = [{"ts": "2026-09-17", "open": prev_close, "high": prev_high,
                     "low": prev_close if prev_low is None else prev_low, "close": prev_close, "volume": 1000}]
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: previous)
    monkeypatch.setattr(module, "latest_daily_trade_date_before", lambda trade_date: None)
    module._market_prev_cache.clear()
    # 創高黑龍用的六均線排列分數：跟load_daily_bars是不同的計算(需要240天
    # 歷史)，這裡直接mock掉分數本身，不用另外墊240筆假日K，跟其他測試
    # 意圖無關的訊號家族保持隔離。
    monkeypatch.setattr(module, "compute_ma_alignment_score", lambda code: ma_alignment_score)
    return IntradayKlineSignalMonitor()


def kinds(signals: list[dict]) -> list[str]:
    return [s["kind"] for s in signals]


def test_first_bar_only_establishes_baseline_no_signals(monkeypatch):
    monitor = new_monitor(monkeypatch)
    result = monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 101.5))
    assert result == []
    state = monitor._states["2330"]
    assert state.bar905_high == 102
    assert state.bar905_low == 99
    assert state.a8 == 100.5


def test_late_first_bar_skips_baseline_and_suppresses_905_family_signals(monkeypatch):
    # 即時路徑的股票訂閱是動態、有上限的：某檔股票如果比較晚才被訂閱到，
    # monitor收到的「第一根」bar其實是當天較晚才完整走完的某根K棒，不是
    # 真正的09:00-09:05。這裡模擬09:30才收到第一根bar(收盤09:35，遠超過
    # FIRST_BAR_MAX_CLOSE_MINUTE=09:10緩衝)，確認不會把它誤當905基準。
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=101.0)
    result = monitor.on_bar_completed("2330", bar(9, 30, 100, 102, 99, 101.5))
    assert result == []
    state = monitor._states["2330"]
    assert state.bar905_high is None
    assert state.bar905_low is None
    assert state.a8 is None
    assert state.today_open is None
    assert state.late_subscription is True

    # 之後同時「過905高」跟「過昨日高」也不該補發1+2多／905系列訊號——
    # 沒有可信的基準，寧可當天沒訊號、也不要給錯的訊號。「過昨日高」本身
    # 不依賴905基準(昨日高來自load_daily_bars，跟今天即時訂閱時機無關)，
    # 繼續正常觸發沒有問題，只有真正依賴905基準的家族要被壓下來。
    result2 = monitor.on_bar_completed("2330", bar(9, 35, 101.5, 110, 101.5, 109))
    assert "combo12Bull" not in kinds(result2)
    assert "firstCross905High" not in kinds(result2)
    assert "crossUp905" not in kinds(result2)
    assert "crossUpPrevHigh" in kinds(result2)


def test_first_cross_905_high_fires_once_without_5ma_requirement(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=200.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 101.5))
    result = monitor.on_bar_completed("2330", bar(9, 5, 101.5, 103, 101, 102.5))
    assert "firstCross905High" in kinds(result)
    # 再次收盤更高，不會重複觸發（一天一次）。
    result2 = monitor.on_bar_completed("2330", bar(9, 10, 102.5, 104, 102, 103.5))
    assert "firstCross905High" not in kinds(result2)


def test_cross_up_905_needs_long_ok_and_5ma_and_retriggers(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=1000.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 101.5))  # 905高=102
    # 累積5根收盤才有5MA；先用平淡的K棒墊出5MA視窗。
    for minute in (5, 10, 15, 20):
        monitor.on_bar_completed("2330", bar(9, minute, 101, 101.5, 100.5, 101))
    # 這根收盤103，超過905高(102)且高於剛算出的5MA，應該觸發【5】。
    result = monitor.on_bar_completed("2330", bar(9, 25, 101, 104, 101, 103))
    assert "crossUp905" in kinds(result)
    cross = next(s for s in result if s["kind"] == "crossUp905")
    assert cross["note"] == "第1次"
    # 跌回905高以下
    monitor.on_bar_completed("2330", bar(9, 30, 103, 103, 100, 101))
    # 再次收盤突破905高且高於5MA，應該重新觸發，變成第2次。
    result2 = monitor.on_bar_completed("2330", bar(9, 35, 101, 105, 101, 104))
    assert "crossUp905" in kinds(result2)
    cross2 = next(s for s in result2 if s["kind"] == "crossUp905")
    assert cross2["note"] == "第2次"


def test_cross_up_905_blocked_when_long_precondition_fails(monkeypatch):
    # 905收盤102，相對昨收100，漲幅2%，但昨收改成96→漲幅6.25%(>=6%)，前置條件不成立。
    monitor = new_monitor(monkeypatch, prev_close=96.0, prev_high=1000.0)
    monitor.on_bar_completed("2330", bar(9, 0, 96, 102, 95, 102))
    for minute in (5, 10, 15, 20):
        monitor.on_bar_completed("2330", bar(9, minute, 101, 101.5, 100.5, 101))
    result = monitor.on_bar_completed("2330", bar(9, 25, 101, 104, 101, 103))
    assert "crossUp905" not in kinds(result)


def test_cross_up_prev_high_retriggers_on_leave_and_return(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=101.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 100.5, 99, 100))
    result = monitor.on_bar_completed("2330", bar(9, 5, 100, 102, 100, 101.5))
    assert "crossUpPrevHigh" in kinds(result)
    monitor.on_bar_completed("2330", bar(9, 10, 101.5, 101.5, 100, 100.5))  # 跌回昨日高以下
    result2 = monitor.on_bar_completed("2330", bar(9, 15, 100.5, 103, 100.5, 102))
    assert "crossUpPrevHigh" in kinds(result2)


def test_combo12_bull_fires_once_when_both_905_high_and_prev_high_broken(monkeypatch):
    # 條件1=905高(102)，條件2=昨日高(105)；長多前置條件故意設成不成立
    # (905K收盤反而低於昨收，long_ok第一個條件就不成立)，確認1+2多不受這個
    # 前置條件限制。prev_close=100讓漲停價=110，後面所有收盤價都留在合法
    # 漲跌停範圍內，不會被漲停鎖死邏輯誤擋。
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=105.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 99.5))  # 905高=102
    # 只過905高(103)，還沒過昨日高(105)：不該觸發。
    result1 = monitor.on_bar_completed("2330", bar(9, 5, 99.5, 104, 99.5, 103))
    assert "combo12Bull" not in kinds(result1)
    # 同時過905高(102)跟昨日高(105)：觸發。
    result2 = monitor.on_bar_completed("2330", bar(9, 10, 103, 107, 103, 106))
    assert "combo12Bull" in kinds(result2)
    # 再次同時滿足條件，不會重複觸發（一天一次）。
    result3 = monitor.on_bar_completed("2330", bar(9, 15, 106, 108, 106, 107))
    assert "combo12Bull" not in kinds(result3)


def test_combo12_bull_not_fired_when_only_prev_high_broken(monkeypatch):
    # 過昨日高(101)但還沒過905高(105)：不該觸發。
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=101.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 105, 99, 100.5))  # 905高=105
    result = monitor.on_bar_completed("2330", bar(9, 5, 100.5, 103, 100.5, 102))
    assert "combo12Bull" not in kinds(result)


def test_combo12_bear_fires_once_when_both_905_low_and_prev_low_broken(monkeypatch):
    # 1+2空＝1+2多倒過來：條件1=905低(98)，條件2=昨日低(95)。prev_close=100 讓跌停價=90，
    # 後面收盤都在合法範圍內。
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=101.0, prev_low=95.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 101, 98, 99))  # 905低=98
    # 只破905低(97)，還沒破昨日低(95)：不該觸發。
    result1 = monitor.on_bar_completed("2330", bar(9, 5, 99, 99, 96.5, 97))
    assert "combo12Bear" not in kinds(result1)
    # 同時破905低(98)跟昨日低(95)：觸發。
    result2 = monitor.on_bar_completed("2330", bar(9, 10, 97, 97, 93.5, 94))
    assert "combo12Bear" in kinds(result2)
    assert "combo12Bull" not in kinds(result2)
    # 站回再跌破，不會重複觸發（一天一次）。
    monitor.on_bar_completed("2330", bar(9, 15, 94, 99, 94, 98.5))
    result3 = monitor.on_bar_completed("2330", bar(9, 20, 98.5, 98.5, 93, 93.5))
    assert "combo12Bear" not in kinds(result3)


def test_combo12_bear_not_fired_when_only_prev_low_broken(monkeypatch):
    # 破昨日低(99)但還沒破905低(96)：不該觸發。
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=101.0, prev_low=99.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 101, 96, 99.5))  # 905低=96
    result = monitor.on_bar_completed("2330", bar(9, 5, 99.5, 99.5, 97, 97.5))
    assert "combo12Bear" not in kinds(result)


def test_20ma_cross_needs_20_bars_and_fires_first_flag_once(monkeypatch):
    # prev_close=96：漲停價105.5，最後一根收盤105留在合法範圍內，同時
    # pct=(100/96-1)*100≈4.17%<6%且close>prev_close，維持long_ok=True
    # （crossUp20ma依規格需要long_ok成立才會觸發）。
    monitor = new_monitor(monkeypatch, prev_close=96.0, prev_high=200.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 101, 99, 100))
    minute = 5
    # 用19根平盤的K墊出滿20根視窗（含bar1共20根）；20MA在第20根才第一次算出來，
    # 這一根只用來建立「目前在20MA之下」的基準，還不能判定「跨越」（沒有前一根可比較）。
    for _ in range(19):
        result = monitor.on_bar_completed("2330", bar(9 + minute // 60, minute % 60, 100, 100.2, 99.8, 100))
        assert "crossUp20ma" not in kinds(result)
        minute += 5
    # 第21根收盤明顯拉高，才真正跨越20MA（跟第20根已經建立的「20MA之下」比較）。
    result = monitor.on_bar_completed("2330", bar(9 + minute // 60, minute % 60, 100, 106, 100, 105))
    assert "crossUp20ma" in kinds(result)
    assert "firstCrossUp20ma" in kinds(result)


def test_ma520_up_and_down_toggle(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=1000.0)
    minute = 0
    monitor.on_bar_completed("2330", bar(9, 0, 100, 100.5, 99.5, 100))
    minute = 5
    for _ in range(4):
        monitor.on_bar_completed("2330", bar(9, minute, 100, 100.2, 99.8, 100))
        minute += 5
    # 5MA/20MA都還沒有20筆；先確認ma5存在(5根)時520可以先算多方。
    result = monitor.on_bar_completed("2330", bar(9, minute, 100, 103, 100, 102))
    # ma20此時還沒有20筆資料，520不應該誤觸發。
    assert "ma520Up" not in kinds(result)


def test_a8_short_and_break905d_fire_once_before_1030(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=200.0)
    # 905高=102 905低=98 → A8=100
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 98, 100.5))
    # 收盤97.5同時跌破A8(100)跟905D(98)。
    result = monitor.on_bar_completed("2330", bar(9, 5, 100.5, 100.5, 97, 97.5))
    fired = kinds(result)
    assert "a8short" in fired
    assert "break905d" in fired
    # 一天一次：再跌一次不會重複。
    result2 = monitor.on_bar_completed("2330", bar(9, 10, 99, 99, 96, 96.5))
    assert "a8short" not in kinds(result2)
    assert "break905d" not in kinds(result2)


def test_a8_short_not_fired_after_1030(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=200.0)
    monitor.on_bar_completed("2330", bar(10, 30, 100, 102, 98, 100.5))
    result = monitor.on_bar_completed("2330", bar(10, 35, 100.5, 100.5, 90, 90))
    assert "a8short" not in kinds(result)
    assert "break905d" not in kinds(result)


def test_new_trade_date_resets_state_and_reloads_previous_day(monkeypatch):
    calls = []

    def fake_load(code, limit=1):
        calls.append(code)
        return [{"ts": "2026-09-17", "open": 1, "high": 55.0, "low": 1, "close": 50.0, "volume": 1}]

    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", fake_load)
    monkeypatch.setattr(module, "latest_daily_trade_date_before", lambda trade_date: "2026-09-17")
    monitor = IntradayKlineSignalMonitor()
    monitor.on_bar_completed("2330", bar(9, 0, 50, 51, 49, 50.5))
    # 重置新的一天只呼叫一次load_daily_bars（最近幾根），昨收/昨高跟創高黑龍用的前5日高點都從裡面挑。
    assert calls == ["2330"]
    state = monitor._states["2330"]
    assert state.prev_close == 50.0
    assert state.prev_high == 55.0


def test_stale_previous_day_bar_is_ignored_so_prev_high_signals_cannot_fire(monkeypatch):
    # 2026-09-23 的 6218（上櫃）：櫃買來源被擋、日K停在更早的日子，拿舊高點當昨高，09:10 沒過昨高卻發了 1+2多。
    # 這檔最新的日K比全市場上一個交易日舊 → 當作沒有昨日資料：不判 1+2多／過昨高，也不算漲跌停價。
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "compute_ma_alignment_score", lambda code: None)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [
        {"ts": "2026-09-15", "open": 60.0, "high": 61.0, "low": 59.0, "close": 60.0, "volume": 1000}])
    monkeypatch.setattr(module, "latest_daily_trade_date_before", lambda trade_date: "2026-09-17")
    module._market_prev_cache.clear()
    monitor = IntradayKlineSignalMonitor()
    monitor.on_bar_completed("6218", bar(9, 0, 60.0, 61.5, 59.5, 61.0))
    state = monitor._states["6218"]
    assert state.prev_high is None and state.prev_close is None and state.limit_up is None
    # 過 905 高又過（舊的）昨高，也不能發 1+2多／過昨日高
    signals = monitor.on_bar_completed("6218", bar(9, 5, 61.0, 63.5, 61.0, 63.4))
    assert "combo12Bull" not in kinds(signals) and "crossUpPrevHigh" not in kinds(signals)
    assert "firstCross905High" in kinds(signals)  # 只靠今天自己的 905 高的訊號照常

    # 同一檔如果日K有跟上（就是市場上一個交易日的那根），照常判定
    module._market_prev_cache.clear()
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [
        {"ts": "2026-09-17", "open": 60.0, "high": 61.0, "low": 59.0, "close": 60.0, "volume": 1000}])
    fresh = IntradayKlineSignalMonitor()
    fresh.on_bar_completed("6218", bar(9, 0, 60.0, 61.5, 59.5, 61.0))
    assert fresh._states["6218"].prev_high == 61.0
    assert "combo12Bull" in kinds(fresh.on_bar_completed("6218", bar(9, 5, 61.0, 63.5, 61.0, 63.4)))


def test_previous_day_bar_older_than_twelve_days_is_ignored_even_without_market_reference(monkeypatch):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "compute_ma_alignment_score", lambda code: None)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [
        {"ts": "2026-08-20", "open": 60.0, "high": 61.0, "low": 59.0, "close": 60.0, "volume": 1000}])
    monkeypatch.setattr(module, "latest_daily_trade_date_before", lambda trade_date: None)
    module._market_prev_cache.clear()
    monitor = IntradayKlineSignalMonitor()
    monitor.on_bar_completed("6218", bar(9, 0, 60.0, 61.5, 59.5, 61.0))
    assert monitor._states["6218"].prev_high is None


def test_reset_for_backfill_rebuilds_state_instead_of_accumulating(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=105.0)
    monitor.reset_for_backfill("2330", "2026-09-18")
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 101.5))
    monitor.on_bar_completed("2330", bar(9, 5, 101.5, 103, 101, 102.5))
    assert monitor._states["2330"].bar_count == 2

    # 模擬重試回補同一天：狀態應該被重建成乾淨的一天，不會疊加成兩天份。
    monitor.reset_for_backfill("2330", "2026-09-18")
    state = monitor._states["2330"]
    assert state.bar_count == 0
    assert state.closes == []
    assert state.prev_close == 100.0
    assert state.prev_high == 105.0

    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 101.5))
    assert monitor._states["2330"].bar_count == 1


def test_reset_for_backfill_normalizes_code_case(monkeypatch):
    monitor = new_monitor(monkeypatch)
    monitor.reset_for_backfill("abc1", "2026-09-18")
    assert "ABC1" in monitor._states
    assert "abc1" not in monitor._states


def test_backfill_today_kline_signals_replays_bars_and_records_failures(monkeypatch):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [
        {"ts": "2026-09-17", "open": 100.0, "high": 1000.0, "low": 100.0, "close": 100.0, "volume": 1},
    ])
    monkeypatch.setattr(module, "_monitor", None)

    def fake_history(code, *, calendar_days=3, service=None, hub=None, **kwargs):
        if code == "2330":
            bars = [
                bar(9, 0, 100, 102, 99, 101.5),
                bar(9, 5, 101.5, 103, 101, 102.5),  # 收盤102.5>905高(102)且>昨高(105不成立)…僅驗證重播筆數
                {**bar(9, 10, 1, 1, 1, 1), "ts": ts(9, 10) - 24 * 60 * 60 * 1000},  # 不同交易日，應被濾掉
            ]
            return {"status": "ok", "bars": bars}
        raise RuntimeError("history 服務暫時失敗")

    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電"), ("2317", "鴻海")]})
    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m", fake_history)

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert result["tradeDate"] == "2026-09-18"
    assert result["codeCount"] == 2
    assert result["codesProcessed"] == 1
    assert result["barsReplayed"] == 2  # 第三根不同交易日的bar被濾掉
    assert len(result["failures"]) == 1
    assert result["failures"][0]["code"] == "2317"

    monitor = module.get_intraday_kline_signal_monitor()
    assert monitor._states["2330"].bar_count == 2


def test_backfill_today_kline_signals_is_safe_to_rerun(monkeypatch):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    monkeypatch.setattr(
        stock_history_service,
        "get_stock_history_bars_5m",
        lambda code, *, calendar_days=3, service=None, hub=None, **kwargs: {
            "status": "ok",
            "bars": [bar(9, 0, 100, 102, 99, 101.5), bar(9, 5, 101.5, 103, 101, 102.5)],
        },
    )

    first = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)
    second = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert first["barsReplayed"] == second["barsReplayed"] == 2
    # 重播兩次，state不會疊加成4根bar；reset_for_backfill讓重跑保持乾淨。
    monitor = module.get_intraday_kline_signal_monitor()
    assert monitor._states["2330"].bar_count == 2


def test_backfill_deletes_existing_kline_signals_before_replaying_when_bars_are_found(monkeypatch):
    # 即時路徑可能因為股票訂閱較晚才啟動，把「當天第一根真正被偵測到的
    # bar」誤判成905基準bar，算出偏晚的錯誤訊號時間並先存進DB。
    # ONCE_PER_DAY_KINDS去重會讓backfill算出的正確時間被這筆舊資料擋掉，
    # 所以回補重播前要先清掉這檔股票當天的K線訊號家族舊紀錄，讓歷史
    # kbars重算出來的版本(不受即時訂閱時機影響)才是準的。
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    monkeypatch.setattr(
        stock_history_service,
        "get_stock_history_bars_5m",
        lambda code, *, calendar_days=3, service=None, hub=None, **kwargs: {
            "status": "ok",
            "bars": [bar(9, 0, 100, 102, 99, 101.5), bar(9, 5, 101.5, 103, 101, 102.5)],
        },
    )
    deleted_for = []
    monkeypatch.setattr(module, "delete_kline_signals_for_ticker", lambda trade_date, ticker: deleted_for.append((trade_date, ticker)))

    module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert deleted_for == [("2026-09-18", "2330")]


def test_backfill_does_not_delete_when_no_bars_found_for_the_date(monkeypatch):
    # 抓資料失敗/當天沒有bars時不該先刪除既有資料——不然會把正確的舊
    # 資料清空、卻補不回新資料，比什麼都不做更糟。
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    monkeypatch.setattr(
        stock_history_service,
        "get_stock_history_bars_5m",
        lambda code, *, calendar_days=3, service=None, hub=None, **kwargs: {"status": "ok", "bars": []},
    )
    deleted_for = []
    monkeypatch.setattr(module, "delete_kline_signals_for_ticker", lambda trade_date, ticker: deleted_for.append((trade_date, ticker)))

    module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert deleted_for == []


def test_start_kline_signal_backfill_today_threads_trade_date_through(monkeypatch):
    received = {}

    def fake_backfill(*, trade_date=None, **kwargs):
        received["trade_date"] = trade_date
        return {"tradeDate": trade_date, "codeCount": 0, "codesProcessed": 0,
                "barsReplayed": 0, "signalsEmitted": 0, "failures": []}

    monkeypatch.setattr(module, "backfill_today_kline_signals", fake_backfill)
    monkeypatch.setattr(module, "_backfill_status", {"running": False, "result": None})

    module.start_kline_signal_backfill_today(trade_date="2026-09-18")
    for _ in range(50):
        if not module.kline_signal_backfill_status()["running"]:
            break
        time.sleep(0.05)
    assert received["trade_date"] == "2026-09-18"
    assert module.kline_signal_backfill_status()["result"]["tradeDate"] == "2026-09-18"


def test_start_kline_signal_backfill_today_blocks_duplicate_and_reports_result(monkeypatch):
    started_event = threading.Event()
    release_event = threading.Event()

    def fake_backfill(**kwargs):
        started_event.set()
        assert release_event.wait(timeout=5), "release_event 逾時未被觸發"
        return {
            "tradeDate": "2026-09-18", "codeCount": 1, "codesProcessed": 1,
            "barsReplayed": 3, "signalsEmitted": 1, "failures": [],
        }

    monkeypatch.setattr(module, "backfill_today_kline_signals", fake_backfill)
    monkeypatch.setattr(module, "_backfill_status", {"running": False, "result": None})

    result = module.start_kline_signal_backfill_today()
    assert result == {"started": True}
    assert started_event.wait(timeout=5), "背景執行緒逾時未啟動"
    assert module.kline_signal_backfill_status()["running"] is True

    duplicate = module.start_kline_signal_backfill_today()
    assert duplicate == {"started": False, "reason": "already_running"}

    release_event.set()
    for _ in range(50):
        if not module.kline_signal_backfill_status()["running"]:
            break
        time.sleep(0.1)
    status = module.kline_signal_backfill_status()
    assert status["running"] is False
    assert status["result"]["barsReplayed"] == 3


def test_start_kline_signal_backfill_today_records_error_result(monkeypatch):
    def fake_backfill(**kwargs):
        raise RuntimeError("回補整體失敗")

    monkeypatch.setattr(module, "backfill_today_kline_signals", fake_backfill)
    monkeypatch.setattr(module, "_backfill_status", {"running": False, "result": None})

    module.start_kline_signal_backfill_today()
    for _ in range(50):
        if not module.kline_signal_backfill_status()["running"]:
            break
        time.sleep(0.1)
    status = module.kline_signal_backfill_status()
    assert status["running"] is False
    assert "回補整體失敗" in status["result"]["error"]


def test_limit_up_hit_suppresses_all_further_signal_detection(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=1000.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 101.5))  # 905K基準
    state = monitor._states["2330"]
    assert state.limit_up == 110.0
    assert state.limit_down == 90.0
    assert state.limit_hit is False

    # 收盤剛好等於漲停價：鎖死，這根本身也不該有任何訊號。
    result = monitor.on_bar_completed("2330", bar(9, 5, 108, 110, 108, 110.0))
    assert result == []
    assert state.limit_hit is True
    bar_count_after_hit = state.bar_count

    # 之後即使走勢看起來會觸發訊號（例如帶量急跌），鎖死後也不該再偵測。
    result2 = monitor.on_bar_completed("2330", bar(9, 10, 110.0, 110.0, 95.0, 96.0))
    assert result2 == []
    assert state.bar_count == bar_count_after_hit  # 鎖死後不再累積bar_count（closes 照記，只給 12空 用）


def test_limit_down_hit_suppresses_all_further_signal_detection(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=1000.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 101, 96, 96.5))  # 905K基準
    state = monitor._states["2330"]
    assert state.limit_down == 90.0

    result = monitor.on_bar_completed("2330", bar(9, 5, 92, 92, 90, 90.0))
    assert result == []
    assert state.limit_hit is True

    result2 = monitor.on_bar_completed("2330", bar(9, 10, 90.0, 105.0, 90.0, 104.0))
    assert result2 == []


def test_limit_hit_does_not_carry_over_to_next_trade_date(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=1000.0)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 101.5))
    monitor.on_bar_completed("2330", bar(9, 5, 108, 110, 108, 110.0))
    assert monitor._states["2330"].limit_hit is True

    monitor.reset_for_backfill("2330", "2026-09-19")
    state = monitor._states["2330"]
    assert state.limit_hit is False
    assert state.limit_up == 110.0  # 重新用(固定mock的)前一天收盤價換算，不是延續昨天鎖死的殘留值


def _black_dragon_monitor(monkeypatch, ma_alignment_score=10, five_day_high=108.0, in_groups=True):
    monkeypatch.setattr(module, "_group_lookup_cache", None)
    monkeypatch.setattr(
        module, "STOCK_GROUPS",
        {"測試群組": [("2330", "台積電")]} if in_groups else {},
    )
    # prev_close=105讓漲跌停範圍是[94.5,115.5]，測試用的09:00開盤110、
    # 11:00那根的高低收都留在合法範圍內，不會被漲停/跌停鎖死邏輯誤擋。
    monitor = new_monitor(
        monkeypatch, prev_close=105.0, prev_high=1000.0, ma_alignment_score=ma_alignment_score,
    )

    def fake_load(code, limit=1):
        # 最近 5 根日K：昨收 105（跟 new_monitor 的 prev_close=105 一致）、前 5 日高點 = five_day_high
        return [{"high": five_day_high, "close": 105.0}] * 5

    monkeypatch.setattr(module, "load_daily_bars", fake_load)
    return monitor


def test_black_dragon_fires_when_all_conditions_met(monkeypatch):
    monitor = _black_dragon_monitor(monkeypatch, ma_alignment_score=10, five_day_high=108.0)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))  # today_open=110
    # 11:00那根：高點109>前5日高點108(創高)，收盤105<今日開盤110。
    result = monitor.on_bar_completed("2330", bar(11, 0, 107, 109.0, 106, 105.0))
    assert "blackDragon" in kinds(result)


def test_black_dragon_fires_in_the_morning_before_1100(monkeypatch):
    # 2026-10-05 使用者：拿掉 11:00 後才成立的限制，9 點一開盤就開始偵測。
    monitor = _black_dragon_monitor(monkeypatch)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))
    result = monitor.on_bar_completed("2330", bar(9, 5, 107, 109.0, 106, 105.0))
    assert "blackDragon" in kinds(result)


def test_black_dragon_first_bar_itself_can_fire(monkeypatch):
    # 第一根905K：開110、最高111過前5日高108、收105低於開盤＝開高走低的黑K，一開盤就成立
    monitor = _black_dragon_monitor(monkeypatch)
    result = monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 104, 105.0))
    assert kinds(result) == ["blackDragon"]
    # 一天一次：後面再創高收黑也不重複
    again = monitor.on_bar_completed("2330", bar(9, 5, 106, 112.0, 103, 104.0))
    assert "blackDragon" not in kinds(again)


def test_black_dragon_stops_after_close(monkeypatch):
    monitor = _black_dragon_monitor(monkeypatch)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))
    result = monitor.on_bar_completed("2330", bar(13, 35, 107, 109.0, 106, 105.0))
    assert "blackDragon" not in kinds(result)


def test_black_dragon_equal_high_does_not_count_as_breakout(monkeypatch):
    monitor = _black_dragon_monitor(monkeypatch, five_day_high=108.0)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))
    # 高點剛好=前5日高點(平高)，不算創高。
    result = monitor.on_bar_completed("2330", bar(11, 0, 107, 108.0, 106, 105.0))
    assert "blackDragon" not in kinds(result)


def test_black_dragon_requires_close_below_today_open(monkeypatch):
    monitor = _black_dragon_monitor(monkeypatch, five_day_high=108.0)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))
    # 收盤110.5沒有低於今日開盤110。
    result = monitor.on_bar_completed("2330", bar(11, 0, 107, 109.0, 106, 110.5))
    assert "blackDragon" not in kinds(result)


def test_black_dragon_requires_ma_alignment_score_at_least_10(monkeypatch):
    monitor = _black_dragon_monitor(monkeypatch, ma_alignment_score=9, five_day_high=108.0)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))
    result = monitor.on_bar_completed("2330", bar(11, 0, 107, 109.0, 106, 105.0))
    assert "blackDragon" not in kinds(result)


def test_black_dragon_requires_stock_in_official_groups(monkeypatch):
    monitor = _black_dragon_monitor(monkeypatch, five_day_high=108.0, in_groups=False)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))
    result = monitor.on_bar_completed("2330", bar(11, 0, 107, 109.0, 106, 105.0))
    assert "blackDragon" not in kinds(result)


def test_black_dragon_fires_only_once_per_day(monkeypatch):
    monitor = _black_dragon_monitor(monkeypatch, five_day_high=108.0)
    monitor.on_bar_completed("2330", bar(9, 0, 110, 111, 109, 110.5))
    result1 = monitor.on_bar_completed("2330", bar(11, 0, 107, 109.0, 106, 105.0))
    assert "blackDragon" in kinds(result1)
    result2 = monitor.on_bar_completed("2330", bar(11, 5, 105, 110.0, 104, 103.0))
    assert "blackDragon" not in kinds(result2)


# ---------------------------------------------------------------------------
# 5分K MA20 跨日接續（昨天最後21根當種子）
# ---------------------------------------------------------------------------

def _yesterday_seed_bars(closes: list[float], lows: list[float] | None = None) -> list[dict]:
    """昨天收盤前最後len(closes)根5分K（13:30往回推），舊到新。"""
    bars = []
    count = len(closes)
    for index, close in enumerate(closes):
        minute_from_open = (13 * 60 + 25) - (count - 1 - index) * 5
        low = lows[index] if lows else None
        bars.append(prev_day_bar(minute_from_open // 60, minute_from_open % 60, close, low))
    return bars


def test_seeded_previous_day_bars_give_ma20_and_slope_from_first_bar(monkeypatch):
    monitor = new_monitor(monkeypatch)
    # 昨天最後23根一路走低：MA20 下彎（跟 3 根前比）、昨收在 20MA 下方。
    seeds = _yesterday_seed_bars([111.0 - i * 0.5 for i in range(23)])
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: seeds)

    result = monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 100.5))

    assert result == []  # 第一根照舊只建立基準、不發訊號
    state = monitor._states["2330"]
    assert state.seed_count == 23
    assert state.bar_count == 1
    assert len(state.closes) == 24  # 23根種子＋今天第一根
    assert state.ma20_slope == "down"
    assert state.prev_ma20 == pytest.approx(module._moving_average(state.closes, 20))
    assert state.above_20ma is False  # 最後20根（109…100 加今天的100.5）MA20 約 104.3，100.5 在下方


def test_seeds_do_not_emit_ma_signals_by_themselves_and_cross_is_relative_to_yesterday(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=98.0, prev_high=101.0)  # 第一根收99>昨收98：long_ok
    seeds = _yesterday_seed_bars([100.0] * 21)  # 平的 MA20 = 100
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: seeds)

    first = monitor.on_bar_completed("2330", bar(9, 0, 99.0, 99.5, 98.5, 99.0))  # 收在 20MA 下
    assert first == []
    state = monitor._states["2330"]
    assert state.above_20ma is False
    assert state.in_520_short is True  # 昨天平盤、今天開低：一開始就在五二零空的狀態，不算新事件

    second = monitor.on_bar_completed("2330", bar(9, 5, 99.0, 100.6, 99.0, 100.5))  # 站回 20MA 上
    assert "crossUp20ma" in kinds(second)  # 沒種子時要到第21根才可能出現
    assert "firstCrossUp20ma" in kinds(second)
    assert "ma520Up" in kinds(second)


def test_seed_bars_are_ignored_when_older_than_market_previous_trade_date(monkeypatch):
    monitor = new_monitor(monkeypatch)
    monkeypatch.setattr(module, "latest_daily_trade_date_before", lambda trade_date: "2026-09-17")
    module._market_prev_cache.clear()
    stale = _yesterday_seed_bars([100.0] * 21)
    stale = [{**b, "ts": b["ts"] - 2 * 24 * 60 * 60 * 1000} for b in stale]  # 09-15 的 K，缺 09-17
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: stale)

    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 100.5))
    state = monitor._states["2330"]
    assert state.seed_count == 0
    assert state.closes == [100.5]
    assert state.prev_ma20 is None


def test_seed_bars_older_than_twelve_days_are_ignored_without_market_reference(monkeypatch):
    monitor = new_monitor(monkeypatch)
    old = [{**b, "ts": b["ts"] - 20 * 24 * 60 * 60 * 1000} for b in _yesterday_seed_bars([100.0] * 21)]
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: old)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 100.5))
    assert monitor._states["2330"].seed_count == 0


def test_seed_loader_failure_falls_back_to_today_only(monkeypatch):
    monitor = new_monitor(monkeypatch)

    def boom(code, trade_date, limit):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(module, "load_stock_bars_5m_before", boom)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 100.5))
    assert monitor._states["2330"].seed_count == 0
    assert monitor._states["2330"].bar_count == 1


def test_seeds_keep_only_last_23_bars_before_trade_date(monkeypatch):
    seeds = _yesterday_seed_bars([100.0 + i for i in range(30)])
    todays = [bar(9, 0, 1, 1, 1, 1)]  # 今天的 K 不能混進種子
    result = module.previous_day_bars_5m("2330", "2026-09-18", seeds + todays)
    assert len(result) == module.SEED_BARS == 23   # 20MA＋跟 3 根前比（MA20_TURN_LAG）
    assert [b["close"] for b in result] == [107.0 + i for i in range(23)]


def test_live_bars_are_queued_and_flushed_in_one_batch(monkeypatch):
    monitor = new_monitor(monkeypatch)
    written: list[dict] = []
    monkeypatch.setattr(module, "save_stock_bars_5m_many", lambda batch: written.append(batch) or 1)
    monkeypatch.setattr(module, "PERSIST_FLUSH_SECONDS", 10_000.0)

    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 100.5))
    monitor.on_bar_completed("2317", bar(9, 0, 50, 51, 49, 50.5))
    assert written == []  # 還沒到時間、也沒累積到門檻，先排隊
    assert module._pending_bars_count == 2

    assert module.flush_pending_bars_5m(force=True) == 1
    assert list(written[0]) == ["2330", "2317"]
    assert written[0]["2330"][0]["close"] == 100.5
    assert module._pending_bars_count == 0


def test_first_bar_of_a_new_day_force_flushes_yesterdays_pending_bars(monkeypatch):
    monitor = new_monitor(monkeypatch)
    written: list[dict] = []
    monkeypatch.setattr(module, "save_stock_bars_5m_many", lambda batch: written.append(batch) or 1)
    monkeypatch.setattr(module, "PERSIST_FLUSH_SECONDS", 10_000.0)

    yesterday = {**bar(13, 25, 100, 101, 99, 100.5), "ts": ts(13, 25) - 24 * 60 * 60 * 1000}
    monitor.on_bar_completed("2330", yesterday)
    assert written == []
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102, 99, 100.5))  # 新的一天第一根
    assert len(written) == 1 and written[0]["2330"][0]["ts"] == yesterday["ts"]


def test_backfill_replays_with_persist_off_seeds_from_kbars_and_stores_all_bars(monkeypatch):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [
        {"ts": "2026-09-17", "open": 100.0, "high": 1000.0, "low": 100.0, "close": 100.0, "volume": 1},
    ])
    monkeypatch.setattr(module, "latest_daily_trade_date_before", lambda trade_date: "2026-09-17")
    module._market_prev_cache.clear()
    monkeypatch.setattr(module, "_monitor", None)
    queued: list[str] = []
    monkeypatch.setattr(module, "queue_bar_5m", lambda code, b: queued.append(code))
    stored: dict[str, int] = {}
    monkeypatch.setattr(module, "save_stock_bars_5m", lambda code, bars: stored.setdefault(code, len(bars)))
    pruned = []
    monkeypatch.setattr(module, "prune_stock_bars_5m", lambda *a, **k: pruned.append(True) or 7)

    seeds = _yesterday_seed_bars([100.0] * 21)

    def fake_history(code, *, calendar_days=3, service=None, hub=None, **kwargs):
        return {"status": "ok", "bars": seeds + [bar(9, 0, 100, 102, 99, 101.5), bar(9, 5, 101.5, 103, 101, 102.5)]}

    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m", fake_history)

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert result["barsReplayed"] == 2
    assert result["barsStored"] == 23  # 昨天21根＋今天2根一起存
    assert result["barsPruned"] == 7 and pruned == [True]
    assert queued == []  # 回補不走即時佇列
    state = module.get_intraday_kline_signal_monitor()._states["2330"]
    assert state.seed_count == 21
    assert state.bar_count == 2


# ---------------------------------------------------------------------------
# 收盤後校正：已經完整追到的股票跳過重抓（降低全市場逐檔掃描的成本）
# ---------------------------------------------------------------------------

def test_backfill_skips_codes_whose_live_coverage_is_already_complete(monkeypatch):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [
        {"ts": "2026-09-17", "open": 100.0, "high": 1000.0, "low": 100.0, "close": 100.0, "volume": 1},
    ])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電"), ("2317", "鴻海")]})

    complete = {"2330"}  # 2330 今天已經完整、2317 沒有（晚訂閱／有缺口）
    monkeypatch.setattr(module, "bars_5m_coverage_complete", lambda code, trade_date: code in complete)

    fetch_calls: list[str] = []

    def fake_history(code, *, calendar_days=3, service=None, hub=None, **kwargs):
        fetch_calls.append(code)
        return {"status": "ok", "bars": [bar(9, 0, 100, 102, 99, 101.5), bar(9, 5, 101.5, 103, 101, 102.5)]}

    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m", fake_history)
    deleted: list[str] = []
    monkeypatch.setattr(module, "delete_kline_signals_for_ticker", lambda trade_date, code: deleted.append(code))

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert fetch_calls == ["2317"]  # 完整的 2330 完全沒有打歷史 API
    assert deleted == ["2317"]
    assert result["codeCount"] == 2
    assert result["codesProcessed"] == 2
    assert result["codesSkippedComplete"] == 1
    assert result["barsReplayed"] == 2  # 只有 2317 重播
    monitor = module.get_intraday_kline_signal_monitor()
    assert "2330" not in monitor._states  # 沒碰過，維持即時路徑原本算出的狀態
    assert monitor._states["2317"].bar_count == 2


def test_backfill_replays_complete_codes_from_local_bars_with_current_rules(monkeypatch):
    # 2026-10-05：創高黑龍改成 09:00 起算當天，整天都追到的股票收盤後也要照新規則重算——
    # 用本機存的今天 5 分K 重播（不打歷史 API），早上那根創高收黑要補得出來。
    saved: list[dict] = []
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: saved.extend(rows) or rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [{"high": 108.0, "close": 105.0}] * 5)
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "_group_lookup_cache", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    monkeypatch.setattr(module, "compute_ma_alignment_score", lambda code: 12, raising=False)
    monkeypatch.setattr(module, "bars_5m_coverage_complete", lambda code, trade_date: True)
    local = [bar(9, 0, 104, 106, 103, 105.5), bar(9, 30, 106, 109.0, 103, 103.5)]   # 09:30 那根創前 5 日高 108、收盤低於開盤 104
    monkeypatch.setattr(module, "load_stock_bars_5m_on", lambda code, trade_date: local)
    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("完整的不該打歷史 API")))
    deleted: list[str] = []
    monkeypatch.setattr(module, "delete_kline_signals_for_ticker", lambda trade_date, code: deleted.append(code))

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert deleted == ["2330"]
    assert result["barsReplayed"] == 2
    assert result["codesSkippedComplete"] == 1
    assert [r["kind"] for r in saved if r["kind"] == "blackDragon"] == ["blackDragon"]


def _morning_bars(until_hour: int, until_minute: int, gap_at: tuple[int, int] | None = None) -> list[dict]:
    """09:00 起每 5 分一根（開 104），09:30 那根創前 5 日高 109、收 103.5 低於開盤＝創高黑龍。"""
    out, h, m = [], 9, 0
    while (h, m) <= (until_hour, until_minute):
        if (h, m) != gap_at:
            out.append(bar(h, m, 106, 109.0, 103, 103.5) if (h, m) == (9, 30) else bar(h, m, 104, 106, 103, 105.5))
        m += 5
        if m == 60:
            h, m = h + 1, 0
    return out


def _black_dragon_backfill_env(monkeypatch, local: dict):
    saved: list[dict] = []
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: saved.extend(rows) or rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [{"high": 108.0, "close": 105.0}] * 5)
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "_group_lookup_cache", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [(c, "股" + c) for c in local]})
    monkeypatch.setattr(module, "compute_ma_alignment_score", lambda code: 12)
    monkeypatch.setattr(module, "load_stock_bars_5m_on", lambda code, trade_date: local.get(code, []))
    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("盤中補訊號不該打歷史 API")))
    deleted: list[str] = []
    monkeypatch.setattr(module, "delete_kline_signals_for_ticker", lambda trade_date, code: deleted.append(code))
    slept: list[float] = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: slept.append(seconds))
    return saved, deleted, slept


def test_local_only_backfill_replays_contiguous_codes_midday(monkeypatch):
    # 2026-10-05 使用者：創高黑龍改成 09:00 起算，今天 9 點到現在的要馬上補——盤中只用本機存好的 5 分K，
    # 從 09:00 起連續的才重播（中間缺根的不動），不打永豐歷史 API、不用延遲。
    local = {"2330": _morning_bars(10, 40), "2317": _morning_bars(10, 40, gap_at=(10, 15))}
    saved, deleted, slept = _black_dragon_backfill_env(monkeypatch, local)

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0.3, local_only=True)

    assert deleted == ["2330"]
    assert result["codesSkippedGap"] == 1
    assert result["localOnly"] is True
    assert [(r["code"], r["barTs"]) for r in result["blackDragon"]] == [("2330", ts(9, 35))]
    assert [r["kind"] for r in saved if r["kind"] == "blackDragon"] == ["blackDragon"]
    assert slept == []
    # 重播完即時狀態也補齊：開盤基準在、創高黑龍記為今天已觸發（不會再發第二次）
    state = module.get_intraday_kline_signal_monitor()._states["2330"]
    assert state.today_open == 104 and state.fired_black_dragon and not state.late_subscription


def test_restart_warm_start_restores_today_state_from_stored_bars(monkeypatch):
    # 2026-10-05：盤中重新部署後第一根收到的是 10:45 那根，以前直接當晚訂閱、創高黑龍整天停擺；
    # 本機有 09:00~10:40 連續的 5 分K 就先安靜重播補回狀態（不發訊號），接著照常偵測。
    monitor = new_monitor(monkeypatch, prev_close=105.0, prev_high=1000.0, ma_alignment_score=12)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [{"high": 108.0, "close": 105.0}] * 5)
    monkeypatch.setattr(module, "_group_lookup_cache", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    # 09:30 那根換成普通 K（早上沒有創高黑龍），等一下才在 10:50 觸發
    stored = [bar(9, 30, 104, 106, 103, 105.5) if b["ts"] == ts(9, 30) else b for b in _morning_bars(10, 40)]
    monkeypatch.setattr(module, "load_stock_bars_5m_on", lambda code, trade_date: stored)
    monkeypatch.setattr(module, "queue_bar_5m", lambda code, b: None)
    monkeypatch.setattr(module, "flush_pending_bars_5m", lambda **kwargs: 0)

    first = monitor.on_bar_completed("2330", bar(10, 45, 105, 106, 104, 105.5))
    assert first == []                                   # 補狀態那段不發訊號
    state = monitor._states["2330"]
    assert state.today_open == 104 and not state.late_subscription
    later = monitor.on_bar_completed("2330", bar(10, 50, 106, 109.5, 103, 103.0))   # 創前 5 日高、收低於開盤 104
    assert "blackDragon" in kinds(later)


@pytest.mark.parametrize("hole", ["no_0900_bar", "four_missing_inside"])
def test_restart_without_usable_stored_bars_stays_late(monkeypatch, hole):
    # 沒有 09:00 那根（開盤基準不知道）、或中間一次缺超過 3 根：照舊當晚訂閱，不拿不完整的基準
    morning = _morning_bars(10, 40)
    if hole == "no_0900_bar":
        stored = morning[1:]
    else:
        stored = [b for b in morning if not ts(9, 45) <= b["ts"] <= ts(10, 0)]                   # 09:45～10:00 缺 4 根
    monitor = new_monitor(monkeypatch, prev_close=105.0, prev_high=1000.0, ma_alignment_score=12)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [{"high": 108.0, "close": 105.0}] * 5)
    monkeypatch.setattr(module, "_group_lookup_cache", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    monkeypatch.setattr(module, "load_stock_bars_5m_on", lambda code, trade_date: stored)
    monkeypatch.setattr(module, "queue_bar_5m", lambda code, b: None)
    monkeypatch.setattr(module, "flush_pending_bars_5m", lambda **kwargs: 0)

    monitor.on_bar_completed("2330", bar(10, 45, 105, 106, 104, 105.5))
    assert monitor._states["2330"].late_subscription
    later = monitor.on_bar_completed("2330", bar(10, 50, 106, 109.5, 103, 103.0))
    assert "blackDragon" not in kinds(later)


def _restart_env(monkeypatch, stored: list[dict]):
    monitor = new_monitor(monkeypatch, prev_close=105.0, prev_high=1000.0, ma_alignment_score=12)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [{"high": 108.0, "close": 105.0}] * 5)
    monkeypatch.setattr(module, "_group_lookup_cache", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    loads: list[tuple[str, str]] = []
    monkeypatch.setattr(module, "load_stock_bars_5m_on", lambda code, trade_date: loads.append((code, trade_date)) or stored)
    monkeypatch.setattr(module, "queue_bar_5m", lambda code, b: None)
    monkeypatch.setattr(module, "flush_pending_bars_5m", lambda **kwargs: 0)
    return monitor, loads


def test_restart_warm_start_bridges_gap_left_by_the_restart(monkeypatch):
    # 2026-12-17：盤中部署重開，重開前最後一根（10:30）跟重開後第一根（10:45）中間缺 10:35、10:40 兩根，
    # 以前整檔當晚訂閱、今天最高只從重開後算（7717、2471 早上衝過 +5% 的 123 抓不到）。缺 3 根以內照樣補狀態
    stored = [bar(9, 30, 104, 106, 103, 105.5) if b["ts"] == ts(9, 30) else b for b in _morning_bars(10, 30)]
    stored[3] = bar(9, 15, 104, 111.0, 103, 105.5)                                    # 早上衝到 111（+5.7%）
    monitor, loads = _restart_env(monkeypatch, stored)
    first = monitor.on_bar_completed("2330", bar(10, 45, 105, 106, 104, 105.5))
    assert first == []                                                                # 補狀態那段不發訊號
    assert loads == [("2330", "2026-09-18")]                                          # 只讀本機 bars_5m
    state = monitor._states["2330"]
    assert state.today_open == 104 and not state.late_subscription
    assert state.day_high == 111.0 and state.bar_count == len(stored) + 1
    assert len(state.k12_highs) == len(stored) + 1                                    # 缺的兩根不補假的 K 棒
    later = monitor.on_bar_completed("2330", bar(10, 50, 106, 109.5, 103, 103.0))    # 創前 5 日高、收低於開盤 104
    assert "blackDragon" in kinds(later)


def _bars_spans(*spans: tuple[int, int, int, int]) -> list[dict]:
    """(起時, 起分, 迄時, 迄分) 每段每 5 分一根普通 K（開 104、高 106、收 105.5）。"""
    out = []
    for h0, m0, h1, m1 in spans:
        h, m = h0, m0
        while (h, m) <= (h1, m1):
            out.append(bar(h, m, 104, 106, 103, 105.5))
            m += 5
            if m == 60:
                h, m = h + 1, 0
    return out


def test_second_restart_same_day_still_warm_starts(monkeypatch):
    # 2026-12-17 審查：12/17 盤中 10:25、11:53 兩次重開。第二次重開時本機 K 棒已經有第一次留下的洞（10:25、10:30），
    # 以前只看「09:00 起連續」整檔又當晚訂閱，早上的最高（+5.7%）丟掉、123 照樣抓不到（7717、2471）
    stored = _bars_spans((9, 0, 10, 20), (10, 35, 11, 45))
    stored[3] = bar(9, 15, 104, 111.0, 103, 105.5)                                     # 早上衝到 111
    monitor, _loads = _restart_env(monkeypatch, stored)
    monitor.on_bar_completed("2330", bar(12, 0, 105, 106, 104, 105.5))                # 11:50、11:55 也缺
    state = monitor._states["2330"]
    assert not state.late_subscription and state.today_open == 104
    assert state.day_high == 111.0 and len(state.k12_highs) == len(stored) + 1


def test_quiet_stock_with_a_no_trade_interval_warm_starts(monkeypatch):
    # 冷門股某 5 分鐘一筆都沒成交（沒有那根）：以前整檔當晚訂閱，現在缺 3 根以內照補
    stored = _bars_spans((9, 0, 9, 40), (9, 50, 10, 40))
    monitor, _loads = _restart_env(monkeypatch, stored)
    monitor.on_bar_completed("2330", bar(10, 45, 105, 106, 104, 105.5))
    state = monitor._states["2330"]
    assert not state.late_subscription and state.today_open == 104


def test_first_bar_after_a_bridged_restart_gap_emits_nothing(monkeypatch):
    # 2026-12-17 審查：重開缺了幾根，缺的那幾根裡真的發生的訊號會在重開後第一根才被偵測到（時間、價格都錯）。
    # 這一根狀態照更新、訊號不發不存（寧可當天沒訊號、也不要給錯的；收盤後校正照本機 K 棒重算補齊）
    saved: list[dict] = []
    stored = [bar(9, 30, 104, 106, 103, 105.5) if b["ts"] == ts(9, 30) else b for b in _morning_bars(10, 30)]
    monitor, _loads = _restart_env(monkeypatch, stored)
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: saved.extend(rows) or rows)
    first = monitor.on_bar_completed("2330", bar(10, 45, 106, 109.5, 103, 103.0))     # 創前 5 日高、收低於開盤＝創高黑龍的樣子
    assert first == [] and saved == []
    state = monitor._states["2330"]
    assert state.fired_black_dragon and not state.late_subscription                    # 一天一次的旗標照記（之後不會再補發一次）
    assert "blackDragon" not in kinds(monitor.on_bar_completed("2330", bar(10, 50, 106, 109.8, 103, 102.5)))
    # 重開那段沒缺根（接得剛好）：第一根照舊偵測、發訊號
    saved.clear()
    stored_full = [bar(9, 30, 104, 106, 103, 105.5) if b["ts"] == ts(9, 30) else b for b in _morning_bars(10, 40)]
    monitor2, _ = _restart_env(monkeypatch, stored_full)
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: saved.extend(rows) or rows)
    got = monitor2.on_bar_completed("2330", bar(10, 45, 106, 109.5, 103, 103.0))
    assert "blackDragon" in kinds(got) and "blackDragon" in kinds(saved)


@pytest.mark.parametrize("missing, warm", [(0, True), (1, True), (3, True), (4, False), (8, False)])
def test_restart_warm_start_gap_limit(monkeypatch, missing, warm):
    stored = _morning_bars(10, 30)
    monitor, _loads = _restart_env(monkeypatch, stored)
    first_after = ts(10, 30) + (missing + 1) * FIVE_MIN_MS
    minute = (first_after - ts(0, 0)) // 60000
    monitor.on_bar_completed("2330", bar(minute // 60, minute % 60, 105, 106, 104, 105.5))
    state = monitor._states["2330"]
    assert state.late_subscription is (not warm)
    assert (state.today_open == 104) is warm
    assert module.WARM_START_MAX_GAP_BARS == 3


def test_backfill_does_not_sleep_between_skipped_codes(monkeypatch):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電"), ("2317", "鴻海"), ("2454", "聯發科")]})
    monkeypatch.setattr(module, "bars_5m_coverage_complete", lambda code, trade_date: True)

    def boom(*args, **kwargs):
        raise AssertionError("全部都完整，不該打任何歷史 API")

    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m", boom)
    slept: list[float] = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: slept.append(seconds))

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0.3)

    assert result["codesSkippedComplete"] == 3
    assert result["codesProcessed"] == 3
    assert slept == []  # 跳過的檔不打外部API，不需要延遲


def test_bars_5m_coverage_complete_used_directly(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_complete(code, trade_date):
        calls.append((code, trade_date))
        return False

    monkeypatch.setattr(module, "bars_5m_coverage_complete", fake_complete)
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"測試群組": [("2330", "台積電")]})
    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m",
                         lambda code, *, calendar_days=3, service=None, hub=None, **kwargs: {"status": "ok", "bars": []})

    module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert calls == [("2330", "2026-09-18")]


def test_group_lookup_skips_stock_futures_list(monkeypatch):
    # 股期標的是特殊清單不是族群：只在那裡的股票沒有族群（創高黑龍不會觸發）；同時在一般族群的，以一般族群為準
    # （以前後面的股期標的覆蓋前面，會被標成「股期標的」）。2026-09-24 使用者：只掃 43 個族群。
    monkeypatch.setattr(module, "_group_lookup_cache", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {
        "被動元件": [("2327", "國巨")],
        "股期標的": [("2327", "國巨"), ("2412", "中華電")],
    })
    assert module._group_and_name("2327") == ("被動元件", "國巨")
    assert module._group_and_name("2412") == ("", "2412")


def test_industry_group_codes_excludes_futures_only_stocks():
    from stock_groups import STOCK_GROUPS, industry_group_codes

    codes = industry_group_codes()
    futures_only = {c for c, _ in STOCK_GROUPS["股期標的"]} - {c for n, m in STOCK_GROUPS.items() if n != "股期標的" for c, _ in m}
    assert futures_only and not (futures_only & codes)
    assert "2317" in codes and "2330" not in codes


# ---- 1️⃣2️⃣空（機器人 123）：今天曾衝高 3% 以上＋教學頁三條件（1高、破惡均下彎、2 不過 1高） ----
def _flat_seed_monitor(monkeypatch, level: float = 100.0):
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=101.0)
    seeds = _yesterday_seed_bars([level] * 21)
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: seeds)
    return monitor


def test_k12_on_after_rush_then_close_below_falling_ma20(monkeypatch):
    monitor = _flat_seed_monitor(monkeypatch)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 104, 100, 103))      # 衝高 +4%，收在 20MA 上
    assert monitor._states["2330"].k12_on is False
    monitor.on_bar_completed("2330", bar(9, 5, 103, 103, 98.5, 99))      # 收 99 < 20MA≈100.1，20MA 從 100.15 往下
    state = monitor._states["2330"]
    assert state.k12_on is True
    assert state.k12_since == ts(9, 10)
    snap = monitor.k12_snapshot()
    assert [x["code"] for x in snap["items"]] == ["2330"]
    item = snap["items"][0]
    assert item["dayHighPct"] == 4.0 and item["pct"] == -1.0
    monitor.on_bar_completed("2330", bar(9, 10, 99, 104, 99, 103.5))     # 站回 20MA 上：拿掉
    assert monitor._states["2330"].k12_on is False
    assert monitor.k12_snapshot()["items"] == []


def test_k12_needs_rush_of_three_percent(monkeypatch):
    monitor = _flat_seed_monitor(monkeypatch)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 102.5, 100, 102))   # 最高只有 +2.5%
    monitor.on_bar_completed("2330", bar(9, 5, 102, 102, 98.5, 99))
    assert monitor._states["2330"].k12_on is False


def test_k12_needs_ma20_turning_down(monkeypatch):
    monitor = _flat_seed_monitor(monkeypatch, level=95.0)               # 昨天在 95 附近：今天 20MA 一路往上
    monitor.on_bar_completed("2330", bar(9, 0, 100, 104, 100, 103))
    monitor.on_bar_completed("2330", bar(9, 5, 103, 103, 95.5, 96))     # 收 96 > 20MA≈95.4、20MA 還在往上
    assert monitor._states["2330"].k12_on is False


def test_k12_falls_back_to_last_seed_close_when_daily_bar_missing(monkeypatch):
    # 2026-10-20 信昌電（6173）：日K停在 10/06 沒有昨天那根 → 沒有昨收就永遠算不出「衝高 3%」，
    # 整天抓不到 1️⃣2️⃣空。日K沒有昨天時，改拿昨天最後一根 5 分 K 的收盤當昨收。
    monitor = new_monitor(monkeypatch, prev_close=None)
    seeds = _yesterday_seed_bars([100.0] * 21)
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: seeds)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 104, 100, 103))
    monitor.on_bar_completed("2330", bar(9, 5, 103, 103, 98.5, 99))
    state = monitor._states["2330"]
    assert state.prev_close is None and state.k12_ref_close == 100.0
    assert state.k12_on is True
    item = monitor.k12_snapshot()["items"][0]
    assert item["prevClose"] == 100.0 and item["dayHighPct"] == 4.0 and item["pct"] == -1.0


def test_k12_without_any_reference_close_stays_off(monkeypatch):
    monitor = new_monitor(monkeypatch, prev_close=None)
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: [])
    monitor.on_bar_completed("2330", bar(9, 0, 100, 104, 100, 103))
    monitor.on_bar_completed("2330", bar(9, 5, 103, 103, 98.5, 99))
    assert monitor._states["2330"].k12_on is False
    assert monitor.k12_snapshot()["items"] == []


def test_k12_keeps_tracking_after_limit_up_bar(monkeypatch):
    # 2026-11-13 老師 123 列了創意、世芯-KY 這種：盤中一根 5 分K收在漲停，打開後往下殺、跌破 20MA。
    # 漲停後其他 5 分K訊號照舊停，但 12空 要照算。
    monitor = _flat_seed_monitor(monkeypatch)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 104, 100, 103))
    monitor.on_bar_completed("2330", bar(9, 5, 103, 110, 103, 110.0))     # 收在漲停（110）：鎖死
    state = monitor._states["2330"]
    assert state.limit_hit is True and state.k12_on is False
    monitor.on_bar_completed("2330", bar(9, 10, 110, 110, 104, 105))
    monitor.on_bar_completed("2330", bar(9, 15, 105, 105, 96, 96.5))      # 打開往下殺、收在 20MA 下、20MA 下彎
    state = monitor._states["2330"]
    assert state.k12_on is True
    assert state.k12_h1 == 110.0
    assert [x["code"] for x in monitor.k12_snapshot()["items"]] == ["2330"]
    assert monitor.on_bar_completed("2330", bar(9, 20, 96.5, 97, 95, 95.5)) == []   # 其他訊號照樣不發


def test_k12_first_high_is_recent_peak_not_opening_spike(monkeypatch):
    # 教學頁：1高 ＝ 破惡前的最高（通常不是當日最高）。信昌電 10/20 開盤衝 298，1高是 10:15 的 286。
    monkeypatch.setattr(module, "K12_PRE_BREAK_BARS", 3)
    monitor = _flat_seed_monitor(monkeypatch)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 106, 100, 105))       # 開盤衝高 +6%（當日最高）
    monitor.on_bar_completed("2330", bar(9, 5, 105, 105, 104, 104.5))
    monitor.on_bar_completed("2330", bar(9, 10, 104.5, 104.6, 103, 104))   # 近幾根的高 104.6
    monitor.on_bar_completed("2330", bar(9, 15, 104, 104.2, 100.5, 101))
    monitor.on_bar_completed("2330", bar(9, 20, 101, 101, 97, 98))        # 收 98 < 20MA≈100.6：破惡、20MA 下彎
    state = monitor._states["2330"]
    assert state.k12_h1 == 104.6 and state.k12_on is True
    item = monitor.k12_snapshot()["items"][0]
    assert item["high1"] == 104.6 and item["high2"] is None
    monitor.on_bar_completed("2330", bar(9, 25, 98, 104.8, 97.5, 98.5))    # 反彈 2 過了 1高（104.6），收盤還在 20MA 下
    assert monitor._states["2330"].k12_on is False                        # 不打


def test_k12_second_high_below_first_high_stays_on(monkeypatch):
    monkeypatch.setattr(module, "K12_PRE_BREAK_BARS", 3)
    monitor = _flat_seed_monitor(monkeypatch)
    for args in [(9, 0, 100, 106, 100, 105), (9, 5, 105, 105, 104, 104.5), (9, 10, 104.5, 104.6, 103, 104),
                 (9, 15, 104, 104.2, 100.5, 101), (9, 20, 101, 101, 97, 98)]:
        monitor.on_bar_completed("2330", bar(*args))
    monitor.on_bar_completed("2330", bar(9, 25, 98, 100, 97.5, 98.5))      # 反彈 2 = 100，不過 1高
    state = monitor._states["2330"]
    assert state.k12_on is True and state.k12_h2 == 100
    assert monitor.k12_snapshot()["items"][0]["high2"] == 100


def test_k12_second_high_over_first_high_needs_a_fresh_break(monkeypatch):
    monkeypatch.setattr(module, "K12_PRE_BREAK_BARS", 3)
    monitor = _flat_seed_monitor(monkeypatch)
    for args in [(9, 0, 100, 106, 100, 105), (9, 5, 105, 105, 104, 104.5), (9, 10, 104.5, 104.6, 103, 104),
                 (9, 15, 104, 104.2, 100.5, 101), (9, 20, 101, 101, 97, 98),
                 (9, 25, 98, 104.8, 97.5, 98.5)]:                          # 2 過 1高：拿掉
        monitor.on_bar_completed("2330", bar(*args))
    monitor.on_bar_completed("2330", bar(9, 30, 98.5, 98.6, 96, 96.5))     # 還在 20MA 下，但沒有新的跌破：不列
    assert monitor._states["2330"].k12_on is False
    monitor.on_bar_completed("2330", bar(9, 35, 96.5, 104, 96, 103.5))     # 站回 20MA 上
    monitor.on_bar_completed("2330", bar(9, 40, 103.5, 103.6, 95, 95.5))   # 再次跌破：重新算，1高 = 近幾根最高
    state = monitor._states["2330"]
    assert state.k12_on is True and state.k12_h1 == 104


def test_k12_needs_a_break_from_above_20ma_today(monkeypatch):
    # 昨天就一直在 20MA 下、今天沒有從 20MA 上面跌破（沒有 1高→破惡）：不列。
    monitor = new_monitor(monkeypatch, prev_close=100.0, prev_high=101.0)
    seeds = _yesterday_seed_bars([110.0] * 10 + [100.0] * 11)
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: seeds)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 104, 100, 101))        # 最高 +4%、收 101 < 20MA≈104、20MA 下彎
    assert monitor._states["2330"].k12_on is False


# ---- 1️⃣2️⃣空名單：前一天均線分數（scoreY）、備份還原（2026-10-29 使用者：收盤後 123 要留著、對老師名單）----
@pytest.fixture
def k12_db(monkeypatch, tmp_path):
    import database
    import heilong_backtest

    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "k12.db")
    database.initialize_database()
    with database.get_connection() as c:
        heilong_backtest._schema(c)
        c.executemany(
            "INSERT INTO heilong_daily (trade_date, stock_code, open, high, low, close, volume, change_pct, score2, ma_bits, hi_bits, align_n) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [("2026-09-16", "2330", 1, 1, 1, 1, 1, 0.0, 9, 63, 63, 3), ("2026-09-17", "2330", 1, 1, 1, 1, 1, 0.0, 6, 63, 63, 3),
             ("2026-09-18", "2330", 1, 1, 1, 1, 1, 0.0, 12, 63, 63, 3)])     # 今天（9/18）的整表之後才出來，不能拿來當「前一天」
    monkeypatch.setattr(module, "_k12_last_save", {"sig": None, "at": 0.0})
    return database


def _k12_on_monitor(monkeypatch):
    monitor = _flat_seed_monitor(monkeypatch)
    monitor.on_bar_completed("2330", bar(9, 0, 100, 104, 100, 103))
    monitor.on_bar_completed("2330", bar(9, 5, 103, 103, 98.5, 99))
    return monitor


def test_k12_snapshot_carries_prior_day_score(monkeypatch, k12_db):
    monitor = _k12_on_monitor(monkeypatch)
    snap = monitor.k12_snapshot()
    assert snap["minScore"] == 7
    assert snap["items"][0]["code"] == "2330" and snap["items"][0]["scoreY"] == 6     # 9/17 收盤那天的分數，不是 9/16、也不是今天
    assert snap["items"][0]["scoreY2"] == 9     # 前兩個交易日（9/16）收盤的分數：前端「前一天或前兩天任一天 ≥7」用（2026-10-30 倍力）


def test_k12_snapshot_without_heilong_table_leaves_score_empty(monkeypatch, tmp_path):
    import database

    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "empty.db")
    database.initialize_database()
    monitor = _k12_on_monitor(monkeypatch)
    assert monitor.k12_snapshot()["items"][0]["scoreY"] is None
    assert monitor.k12_snapshot()["items"][0]["scoreY2"] is None


def test_k12_backup_survives_restart_until_a_newer_day(monkeypatch, k12_db):
    monitor = _k12_on_monitor(monkeypatch)
    live = module.k12_snapshot_with_backup(monitor)
    assert [x["code"] for x in live["items"]] == ["2330"] and "restored" not in live
    fresh = IntradayKlineSignalMonitor()                      # 重開：引擎沒有狀態
    assert fresh.k12_snapshot()["tracked"] == 0
    restored = module.k12_snapshot_with_backup(fresh)
    assert restored.get("restored") is True and [x["code"] for x in restored["items"]] == ["2330"] and restored["tradeDate"] == live["tradeDate"]
    # 隔天開盤第一根 5 分K：引擎有更新的交易日，就換成它的（備份的昨天名單消失）
    tomorrow = IntradayKlineSignalMonitor()
    tomorrow._states["2330"] = module._KlineState(trade_date="2026-09-19")
    tomorrow._states["2330"].last_bar_ts = 1
    nxt = tomorrow.k12_snapshot()
    assert nxt["tradeDate"] == "2026-09-19" and nxt["tracked"] == 1 and nxt["items"] == []
    served = module.k12_snapshot_with_backup(tomorrow)
    assert served["tradeDate"] == "2026-09-19" and "restored" not in served and served["items"] == []


def test_k12_backup_kept_while_engine_is_still_catching_up(monkeypatch, k12_db):
    monitor = _k12_on_monitor(monkeypatch)
    day = monitor.k12_snapshot()["tradeDate"]
    for code in ("1301", "1303", "2317"):                                                 # 備份那時候追了 4 檔
        monitor._states[code] = module._KlineState(trade_date=day)
        monitor._states[code].last_bar_ts = 1
    live = module.k12_snapshot_with_backup(monitor)
    assert [x["code"] for x in live["items"]] == ["2330"]
    stored_tracked = module.load_k12_snapshot()["tracked"]
    assert stored_tracked == 4
    # 重開後引擎先追到比備份少的檔數（同一個交易日、名單還是空的）：回備份、不蓋掉備份
    partial = IntradayKlineSignalMonitor()
    for code in ("1101", "1102"):
        partial._states[code] = module._KlineState(trade_date=live["tradeDate"])
        partial._states[code].last_bar_ts = 1
    snap = partial.k12_snapshot()
    assert 0 < snap["tracked"] < stored_tracked and snap["items"] == []
    module._k12_last_save.update({"sig": None, "at": 0.0})
    served = module.k12_snapshot_with_backup(partial)
    assert served.get("restored") is True and [x["code"] for x in served["items"]] == ["2330"]
    assert [x["code"] for x in module.load_k12_snapshot()["items"]] == ["2330"]           # 備份沒被空名單蓋掉


def _k12_backup_of_four(monkeypatch):
    """備份那時候追了 4 檔、名單 1 檔（2330），最新一根是 09:05 那根（09:10 收）。"""
    monitor = _k12_on_monitor(monkeypatch)
    day = monitor.k12_snapshot()["tradeDate"]
    for code in ("1301", "1303", "2317"):
        monitor._states[code] = module._KlineState(trade_date=day)
        monitor._states[code].last_bar_ts = 1
    module.k12_snapshot_with_backup(monitor)
    stored = module.load_k12_snapshot()
    assert stored["tracked"] == 4 and stored["lastBarTs"] == ts(9, 10)
    module._k12_last_save.update({"sig": None, "at": 0.0})
    return day, stored


def _k12_partial_engine(day: str, last_bar_ts: int, codes=("1101", "1102")) -> IntradayKlineSignalMonitor:
    engine = IntradayKlineSignalMonitor()
    for code in codes:
        engine._states[code] = module._KlineState(trade_date=day)
        engine._states[code].last_bar_ts = last_bar_ts
    return engine


def test_k12_backup_served_only_until_engine_has_a_newer_bar(monkeypatch, k12_db):
    # 2026-12-17：盤中部署重開後引擎追的檔數一直比備份少，kill12 整天回 10:25 的備份（123 停住、老師 8 檔我們 0 檔）
    day, stored = _k12_backup_of_four(monkeypatch)
    same_bar = module.k12_snapshot_with_backup(_k12_partial_engine(day, stored["lastBarTs"]))   # 引擎最新那根跟備份一樣新：還在回補
    assert same_bar.get("restored") is True and [x["code"] for x in same_bar["items"]] == ["2330"]
    newer = _k12_partial_engine(day, stored["lastBarTs"] + FIVE_MIN_MS)                         # 引擎有比備份新的一根：回引擎的
    served = module.k12_snapshot_with_backup(newer)
    assert "restored" not in served and served["tracked"] == 2 and served["lastBarTs"] == stored["lastBarTs"] + FIVE_MIN_MS
    assert served["items"] == []
    saved = module.load_k12_snapshot()                                                          # 並存成新的備份
    assert saved["tracked"] == 2 and saved["lastBarTs"] == stored["lastBarTs"] + FIVE_MIN_MS
    # 之後再重開（引擎還是空的）：給的是這份新的備份
    again = module.k12_snapshot_with_backup(IntradayKlineSignalMonitor())
    assert again.get("restored") is True and again["lastBarTs"] == stored["lastBarTs"] + FIVE_MIN_MS


def test_k12_backup_kept_until_the_engines_newer_bar_has_settled(monkeypatch, k12_db):
    # 2026-12-17 審查：重開後第一檔收完新的一根時，其他檔的同一根還在 4 秒收尾寬限內陸續進來；
    # 這時候回引擎的是很短的名單（worker 快取 10 秒、功課 5 分鐘紀錄只留第一份），而且會蓋掉備份。
    # 引擎那根收完（lastBarTs＝那根結束時間）過 15 秒才算數
    assert module.K12_BAR_SETTLE_MS == 15_000
    assert not hasattr(module, "K12_BACKUP_MAX_LAG_MS")          # 只看引擎最新那根的上限永遠不會生效，拿掉
    day, stored = _k12_backup_of_four(monkeypatch)
    live_ts = stored["lastBarTs"] + FIVE_MIN_MS
    for after_ms in (0, 4_000, 14_999):
        early = module.k12_snapshot_with_backup(_k12_partial_engine(day, live_ts), now_ms=live_ts + after_ms)
        assert early.get("restored") is True and [x["code"] for x in early["items"]] == ["2330"], after_ms
        assert module.load_k12_snapshot()["tracked"] == 4                                        # 備份沒被短名單蓋掉
    served = module.k12_snapshot_with_backup(_k12_partial_engine(day, live_ts), now_ms=live_ts + 15_000)
    assert "restored" not in served and served["tracked"] == 2 and served["lastBarTs"] == live_ts
    assert module.load_k12_snapshot()["tracked"] == 2
    # 備份很舊（中間停了很久）也一樣要等那根收齊
    module._k12_last_save.update({"sig": None, "at": 0.0})
    module.save_k12_snapshot(stored)
    far = stored["lastBarTs"] + 90 * 60 * 1000
    early = module.k12_snapshot_with_backup(_k12_partial_engine(day, far), now_ms=far + 2_000)
    assert early.get("restored") is True and early["lastBarTs"] == stored["lastBarTs"]


def test_k12_backup_not_rewritten_when_unchanged(monkeypatch, k12_db):
    monitor = _k12_on_monitor(monkeypatch)
    snap = monitor.k12_snapshot()
    assert module.save_k12_snapshot(snap) is True
    assert module.save_k12_snapshot(snap) is False            # 內容沒變
    assert module.load_k12_snapshot()["tradeDate"] == snap["tradeDate"]


def test_k12_backup_ignores_empty_engine(monkeypatch, k12_db):
    assert module.k12_snapshot_with_backup(IntradayKlineSignalMonitor())["tracked"] == 0     # 沒備份也沒狀態：照舊回空的


def test_ma20_turn_compares_with_three_bars_ago(monkeypatch):
    """2026-11-24 使用者：20MA 轉上彎／轉下彎照老師角度機器人——跟 3 根前的 20MA 比，不是跟前一根比。
    20MA 一路往上，中間只有一根比前一根低（還是比 3 根前高）：不算轉下彎；之後連著往下、比 3 根前低了才發一次轉下彎。"""
    monitor = new_monitor(monkeypatch)
    seeds = _yesterday_seed_bars([100.0 + i * 0.2 for i in range(23)])   # 昨天一路往上：20MA 上彎
    monkeypatch.setattr(module, "load_stock_bars_5m_before", lambda code, trade_date, limit: seeds)
    kinds = []
    minute = 0
    def feed(close):
        nonlocal minute
        h, m = 9 + minute // 60, minute % 60
        kinds.extend(s["kind"] for s in monitor.on_bar_completed("2330", bar(h, m, close, close + 0.3, close - 0.3, close)))
        minute += 5
    for c in (104.8, 105.0, 105.2):
        feed(c)
    assert monitor._states["2330"].ma20_slope == "up"
    feed(98.0)        # 20MA 比前一根低，但還比 3 根前高
    assert "ma20turnDown" not in kinds
    assert monitor._states["2330"].ma20_slope == "up"
    for c in (97.0, 96.0, 95.0, 94.0):
        feed(c)       # 連著往下：20MA 比 3 根前低了
    assert kinds.count("ma20turnDown") == 1
    assert monitor._states["2330"].ma20_slope == "down"


# ---------------------------------------------------------------------------
# 2026-12-11 例行檢查：收盤後校正也要掃 tick_scan_codes 多出來的那些（台積電只在股期標的、「其他」那組…），
# 而且新掃的、只有價格對不上的，不能吃收盤後校正保留的永豐額度
# ---------------------------------------------------------------------------

def _priority_env(monkeypatch, *, groups, tick_scan, reports):
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", groups)
    monkeypatch.setattr(module, "tick_scan_codes", lambda: frozenset(tick_scan))
    monkeypatch.setattr(module, "bars_5m_coverage_complete", lambda code, trade_date: reports[code]["complete"])
    monkeypatch.setattr(module, "bars_5m_coverage_report", lambda code, trade_date: reports[code])
    calls: list[tuple[str, str]] = []

    def fake_history(code, *, calendar_days=3, service=None, hub=None, priority="interactive", **kwargs):
        calls.append((code, priority))
        return {"status": "ok", "bars": [bar(9, 0, 100, 102, 99, 101.5)]}

    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m", fake_history)
    return calls


def test_backfill_also_covers_tick_scan_codes_after_group_codes_without_duplicates(monkeypatch):
    incomplete = {"structureOk": False, "pricesOk": None, "complete": False}
    calls = _priority_env(
        monkeypatch,
        groups={"晶圓代工": [("2303", "聯電")], "股期標的": [("2330", "台積電"), ("2303", "聯電")]},
        tick_scan={"2303", "2330", "8069"},
        reports={"2303": incomplete, "2330": incomplete, "8069": incomplete},
    )
    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)
    assert [code for code, _ in calls] == ["2303", "2330", "8069"]   # 族群股先、逐筆股後，2303 只掃一次
    assert result["codeCount"] == 3
    assert result["extraCodeCount"] == 2


def test_only_group_codes_with_missing_bars_may_use_the_correction_reserve(monkeypatch):
    structure_missing = {"structureOk": False, "pricesOk": True, "complete": False}
    price_mismatch = {"structureOk": True, "pricesOk": False, "complete": False}
    calls = _priority_env(
        monkeypatch,
        groups={"記憶體": [("2408", "南亞科"), ("2344", "華邦電")]},
        tick_scan={"2330"},
        reports={"2408": price_mismatch, "2344": structure_missing, "2330": structure_missing},
    )
    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)
    assert dict(calls) == {"2344": "backfill", "2408": "interactive_strict", "2330": "interactive_strict"}
    assert result["codesInteractive"] == 2


def test_reserved_quota_never_spends_shioaji_for_new_checks_and_yahoo_fills_the_gap(monkeypatch):
    """整合：額度剩 33 MB（保留門檻 100 MB），一檔族群股價格對不上、台積電少 13:25 → 都走 Yahoo、一次 kbars 都沒打；
    台積電的 13:25 那根由 Yahoo 補上（收盤撮合價），族群股那天整天換成跟官方一樣的 Yahoo。"""
    from types import SimpleNamespace

    from history_quota import HistoryQuotaGate

    kbars_calls: list[str] = []

    class LowQuotaApi:
        def usage(self):
            return {"connections": 1, "bytes": 467_000_000, "limit_bytes": 500_000_000, "remaining_bytes": 33_000_000}

        def kbars(self, **kwargs):
            kbars_calls.append(kwargs.get("start"))
            raise AssertionError("額度低於保留門檻，不該打永豐 kbars")

    service = SimpleNamespace(api=LowQuotaApi(), state=SimpleNamespace(logged_in=True),
                              ensure_stock_subscriptions=lambda codes: {"requested": list(codes), "failed": {}},
                              _resolve_stock_contract=lambda code: object())
    hub = SimpleNamespace(get_live_bars=lambda code: [], get_live_bars_1m=lambda code: [])

    def session(open_first: float, close_last: float, *, last=True):
        out, minute = [], 9 * 60
        while minute <= 13 * 60 + (25 if last else 20):
            price = open_first if minute == 9 * 60 else 100.0
            out.append({"ts": ts(minute // 60, minute % 60), "open": price, "high": max(price, 100.5), "low": 99.5,
                        "close": close_last if minute == 13 * 60 + 25 else 100.0, "volume": 10})
            minute += 5
        return out

    stored = {"2408": session(97.0, 100.0), "2330": session(100.0, 100.0, last=False)}
    yahoo = {"2408": session(100.0, 100.0), "2330": session(100.0, 99.5)}
    official = {"2408": {"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0},
                "2330": {"open": 100.0, "high": 100.5, "low": 99.5, "close": 99.5}}

    def chain(code, start, end, *, market=None, fetcher=None):
        # Yahoo 1 分K：每根 5 分K 拆成一分鐘一根就夠了（aggregate 會再併回來）
        return [dict(b, tick_count=1) for b in yahoo[code]], "yahoo"

    stock_history_service.clear_stock_history_cache()
    monkeypatch.setattr(stock_history_service, "history_quota", HistoryQuotaGate())
    monkeypatch.setattr(stock_history_service, "INTERACTIVE_RESERVE_BYTES", 100_000_000)
    monkeypatch.setattr(stock_history_service, "fetch_minute_bars_chain", chain)
    monkeypatch.setattr(stock_history_service, "stock_market", lambda code: "TSE")
    monkeypatch.setattr(stock_history_service, "load_stock_bars_5m_before", lambda code, trade_date, limit: [])
    monkeypatch.setattr(stock_history_service, "load_stock_bars_5m_on", lambda code, trade_date: stored[code])
    monkeypatch.setattr(stock_history_service, "load_official_daily_prices",
                        lambda code, start, end: {"2026-09-18": official[code]})
    now_ms = ts(20, 30)   # 週五晚上 20:30（跟這次檢查同一個時間）
    real_history = stock_history_service.get_stock_history_bars_5m
    saved: dict[str, list[dict]] = {}

    def history(code, **kwargs):
        return real_history(code, now_ms=now_ms, **kwargs)

    monkeypatch.setattr(stock_history_service, "get_stock_history_bars_5m", history)
    monkeypatch.setattr(module, "save_stock_bars_5m", lambda code, bars: saved.setdefault(code, bars) and len(bars))
    monkeypatch.setattr(module, "save_intraday_signals", lambda rows: rows)
    monkeypatch.setattr(module, "load_daily_bars", lambda code, limit=1: [])
    monkeypatch.setattr(module, "_monitor", None)
    monkeypatch.setattr(module, "STOCK_GROUPS", {"記憶體": [("2408", "南亞科")]})
    monkeypatch.setattr(module, "tick_scan_codes", lambda: frozenset({"2330"}))
    reports = {"2408": {"structureOk": True, "pricesOk": False, "complete": False},
               "2330": {"structureOk": False, "pricesOk": True, "complete": False}}
    monkeypatch.setattr(module, "bars_5m_coverage_complete", lambda code, trade_date: False)
    monkeypatch.setattr(module, "bars_5m_coverage_report", lambda code, trade_date: reports[code])

    result = module.backfill_today_kline_signals(service=service, hub=hub, trade_date="2026-09-18", delay=0)

    stock_history_service.clear_stock_history_cache()
    assert kbars_calls == []
    assert result["failures"] == []
    assert len(saved["2330"]) == 54 and saved["2330"][-1]["close"] == 99.5          # Yahoo 補上 13:25 收盤撮合那根
    assert saved["2330"][0]["open"] == 100.0
    assert len(saved["2408"]) == 54 and saved["2408"][0]["open"] == 100.0           # 那天價格對不上 → 整天用 Yahoo（跟官方一樣）


# ---------------------------------------------------------------------------
# 2026-12-11 例行檢查（審查）：逐筆股（不在族群）收盤後校正只修 K 棒，不刪／不存 K 線訊號、不動偵測狀態。
# 即時路徑只對族群股跑 K 線訊號（market_data_hub industry_group_codes），不然收盤後 20MA 轉折、盤中選股
# 會冒出一堆不在族群裡的股票。
# ---------------------------------------------------------------------------

def _spy_signal_side_effects(monkeypatch):
    touched: dict[str, list[str]] = {"deleted": [], "reset": [], "replayed": []}
    monkeypatch.setattr(module, "delete_kline_signals_for_ticker",
                        lambda trade_date, code: touched["deleted"].append(code) or 0)
    real_reset = IntradayKlineSignalMonitor.reset_for_backfill
    real_on_bar = IntradayKlineSignalMonitor.on_bar_completed

    def reset(self, code, *args, **kwargs):
        touched["reset"].append(code)
        return real_reset(self, code, *args, **kwargs)

    def on_bar(self, code, *args, **kwargs):
        touched["replayed"].append(code)
        return real_on_bar(self, code, *args, **kwargs)

    monkeypatch.setattr(IntradayKlineSignalMonitor, "reset_for_backfill", reset)
    monkeypatch.setattr(IntradayKlineSignalMonitor, "on_bar_completed", on_bar)
    return touched


def test_extra_tick_scan_codes_get_bars_stored_but_signals_are_never_touched(monkeypatch):
    incomplete = {"structureOk": False, "pricesOk": None, "complete": False}
    calls = _priority_env(monkeypatch, groups={"記憶體": [("2408", "南亞科")]}, tick_scan={"2330", "6173"},
                          reports={"2408": incomplete, "2330": incomplete, "6173": incomplete})
    saved_bars: dict[str, list[dict]] = {}
    monkeypatch.setattr(module, "save_stock_bars_5m", lambda code, bars: saved_bars.setdefault(code, list(bars)) and len(bars))
    touched = _spy_signal_side_effects(monkeypatch)

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert [code for code, _ in calls] == ["2408", "2330", "6173"]      # 逐筆股照樣抓、照樣存 K 棒
    assert sorted(saved_bars) == ["2330", "2408", "6173"]
    assert touched["deleted"] == ["2408"]                               # 只有族群股的訊號被刪掉重算
    assert set(touched["reset"]) == {"2408"}
    assert set(touched["replayed"]) == {"2408"}
    assert result["extraCodeCount"] == 2
    assert result["failures"] == []


def test_complete_extra_codes_are_not_replayed(monkeypatch):
    complete = {"structureOk": True, "pricesOk": True, "complete": True}
    calls = _priority_env(monkeypatch, groups={"記憶體": [("2408", "南亞科")]}, tick_scan={"2330"},
                          reports={"2408": complete, "2330": complete})
    loaded: list[str] = []
    monkeypatch.setattr(module, "load_stock_bars_5m_on",
                        lambda code, trade_date: loaded.append(code) or [bar(9, 0, 100, 102, 99, 101.5)])
    touched = _spy_signal_side_effects(monkeypatch)

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0)

    assert calls == []                      # 都完整：不打任何歷史
    assert loaded == ["2408"]
    assert touched["deleted"] == ["2408"]
    assert set(touched["replayed"]) == {"2408"}
    assert result["codesSkippedComplete"] == 2


def test_local_only_replays_group_codes_only(monkeypatch):
    calls = _priority_env(monkeypatch, groups={"記憶體": [("2408", "南亞科")]}, tick_scan={"2330"},
                          reports={"2408": {"complete": False}, "2330": {"complete": False}})
    loaded: list[str] = []
    monkeypatch.setattr(module, "load_stock_bars_5m_on", lambda code, trade_date: loaded.append(code) or [])
    touched = _spy_signal_side_effects(monkeypatch)

    result = module.backfill_today_kline_signals(trade_date="2026-09-18", delay=0, local_only=True)

    assert calls == [] and loaded == ["2408"]
    assert touched["deleted"] == []
    assert result["codeCount"] == 1 and result["extraCodeCount"] == 0
