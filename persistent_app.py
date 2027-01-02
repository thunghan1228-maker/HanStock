"""HanStock 持久化 app：只保留台股即時行情與主力副圖所需的持久化端點。"""

from __future__ import annotations

import gzip
import logging
import os
import re
import time
from bisect import bisect_right
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Callable

from fastapi import Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from hanstock_app import app, _normalize_stock_code
from main_force_collector import start_main_force_collector
from main_force_store import (
    latest_trade_date_with_data,
    load_daily_big_amounts,
    load_daily_io_volumes,
    load_daily_main_force_net,
    load_main_force_bars,
    load_holder_timeline,
    load_main_force_ranking,
    main_force_storage_status,
)
from main_force_backfill_jobs import list_main_force_backfill_jobs, prune_pending_backfill_jobs, queue_backfill_for_all_group_stocks, request_main_force_backfill
from disposition_stocks import disposition_status, get_disposition_map, start_disposition_collector
from quote_book import quote_book_payload
from stock_groups import industry_group_codes, tick_scan_codes
from brew_launch_history import (
    PREOPEN_FROM_MINUTE,
    _preopen_window,
    backfill_holder_force as brew_launch_backfill_holder_force,
    count_mis_preopen,
    count_preopen_ticks,
    group_quotes_payload,
    history as brew_launch_history,
    overlay_realtime_ticks,
    purge_false_relaunches as brew_launch_purge_false_relaunches,
    scan_status as brew_launch_scan_status,
    set_group_quote_tick_provider,
    start_brew_launch_scan,
)
from trading_days import is_trading_day, previous_trading_day
from watchlist_store import PairBusy, WatchlistError, load as watchlist_load, pair_create as watchlist_pair_create, pair_join as watchlist_pair_join, save as watchlist_save
from chips_daily import inst_rank as inst_rank_payload, trust_big_rank as trust_big_payload, chips_daily as chips_daily_payload, collector_status as chips_collector_status, run_collect as run_chips_collect, start_chips_collector
from swing_report import run_once as run_swing_report, start_swing_report_collector, swing_report as swing_report_payload
from etf_holdings import collector_status as etf_status, run_collect as run_etf_collect, start_etf_collector
from heilong_backtest import backtest as heilong_backtest_payload, collector_status as heilong_status, rebuild as rebuild_heilong
from heilong_picker import payload as picker_payload
from chip_radar import latest_chips as chip_radar_latest, payload as chip_radar_payload, stock as chip_radar_stock, weekly_report as chip_weekly_report
from grail_radar import collector_status as grail_radar_status, day_payload as grail_radar_payload, run_close as grail_radar_run_close
from ma_rank import hits as ma_rank_hits, query as ma_rank_query, ranking as ma_rank_payload
from screener import PARAM_KEYS as SCREENER_KEYS, screen as screener_screen, stock as screener_stock
from grail_radar import start_grail_radar_collector
from turnover_rank import turnover_rank as turnover_rank_payload, turnover_watch as turnover_watch_payload, turnover_watch_market as turnover_watch_market_payload
from daytrade_rank import collector_status as daytrade_collector_status, daytrade_rank as daytrade_rank_payload, run_collect as run_daytrade_collect, start_daytrade_collector
from margin_maintenance import collector_status as margin_maintenance_status, payload as margin_maintenance_payload, start_margin_maintenance_collector
from stock_futures_rank import collector_status as stock_futures_status, payload as stock_futures_payload, run_collect as run_stock_futures_collect, start_stock_futures_collector
from disposition_jail import build_payload as jail_payload, collect_on_request as jail_collect_on_request, collector_status as jail_status
from disposition_jail import start_jail_collector, stock_detail as jail_stock_detail
from revenue_rank import build_payload as revenue_payload, collector_status as revenue_status, run_collect as revenue_run_collect
from revenue_rank import start_revenue_collector, stock_detail as revenue_stock_detail
from stock_checkup import checkup as checkup_payload, collector_status as checkup_status, diag as diag_payload, rebuild as rebuild_checkup
from fundamentals_daily import collector_status as fundamentals_status, run_collect as run_fundamentals_collect, start_fundamentals_collector
from stock_trading_eligibility import (
    contract_debug,
    peek_trading_eligibility,
    start_trading_eligibility_warmer,
    trading_eligibility_warmer_status,
)
from history_sources import OTC_INDEX_CODE, history_sources_status, probe_history_sources, stock_market
from intraday_large_order_collector import start_intraday_large_order_collector, collector_status as large_order_collector_status
from four_gate_signals_collector import start_four_gate_signals_collector
from stock_universe_subscriber import start_stock_universe_subscriber, status as stock_universe_status
from daily_bars_collector import collector_status as daily_bars_collector_status, start_daily_bars_collector
from daily_bars_store import daily_bars_storage_status, latest_daily_trade_date_before, load_daily_bars
from after_hours_fixed_price_collector import start_after_hours_fixed_price_collector
from after_hours_fixed_price import load_after_hours_day, load_latest_after_hours_day
from otc_gap_backfill import start_otc_gap_backfill, backfill_state as otc_gap_backfill_state
from daily_bars_history_backfill import start_group_history_backfill, backfill_state as group_history_backfill_state
from bars_history import coverage as bars_history_coverage, run_in_background as run_bars_history, start_bars_history_collector, status as bars_history_status
from price_adjust import list_events as list_price_adjust_events
from four_gate_signals import fix_stale_four_gate_labels
from intraday_signal_store import load_latest_signals, load_latest_signals_by_kind, load_recent_trade_dates, load_signals_for_ticker, find_out_of_session_kline_signals, purge_out_of_session_kline_signals
from intraday_kline_signals import kline_signal_backfill_status, start_kline_signal_backfill_today
from kline_signal_backfill_collector import start_kline_signal_backfill_collector
from market_data_hub import get_market_data_hub
from main_force_flip_backfill_collector import start_main_force_flip_backfill_collector
from gap_vwap_backfill_collector import start_gap_vwap_backfill_collector
from gap_vwap_signals import gap_vwap_backfill_status, get_gap_vwap_monitor, start_gap_vwap_backfill
from main_force_flip_signals import (
    flip_signal_backfill_status,
    get_main_force_flip_monitor,
    inspect_flip_signals,
    start_flip_signal_backfill,
)
from history_quota import history_quota
from otc_index import OTC_INDEX_DISPLAY_NAME, OTC_INDEX_HUB_CODE, TW_TZ, taipei_trade_date
from otc_index_hub import get_otc_index_hub
from otc_index_official import close_of as otc_official_close, with_official_close
from otc_index_service import get_otc_index_service
from otc_index_store import save_index_bars_5m
from stock_history_service import get_stock_history_bars_1m, get_stock_history_bars_5m
from stock_bar_bootstrap import stock_bar_repair_status
from stock_bar_repair_collector import backfill_pause_reason, repair_collector_running, start_stock_bar_repair_collector
from quote_service import get_quote_service

# 證交所整批抓不到時（2026-10-21 12:10 被切連線），首頁報價改用 Shioaji 逐筆成交供應
set_group_quote_tick_provider(lambda codes: get_quote_service().get_stock_quotes(codes))
from memory_diag import note_request as memory_note_request, payload as memory_payload, rss_mb, start_memory_sampler
from memory_diag import table_sizes as memory_table_sizes


_market_data_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _persistent_lifespan(fastapi_app):
    async with _market_data_lifespan(fastapi_app) as state:
        # 主力副圖是唯一保留的持久化背景工作。
        # 備援 Railway 專案不登入 Shioaji，因此不啟動沒有工作的保存執行緒。
        from quote_service import quote_deployment_role

        start_memory_sampler()  # 記憶體診斷：每 30 秒取樣、暴增時記下誰在跑（2026-10-10 使用者）

        # 純本機SQLite文字修正，跟Shioaji/角色無關，兩個Railway都可以跑；
        # 已經是最新文字的列不會被UPDATE命中，重複執行成本趨近於0。
        try:
            fix_stale_four_gate_labels()
        except Exception:  # noqa: BLE001
            pass
        try:
            import dividend_adjust

            dividend_adjust.prepare()  # 除權息事件表加欄位：趁背景工作還沒開始寫資料庫（2026-12-24）；失敗的話第一次用到時會再試
        except Exception:  # noqa: BLE001
            pass
        try:
            import industry_index

            industry_index.ensure_schema()  # 族群指數表加 stairs 欄位（2026-12-27），同上
        except Exception:  # noqa: BLE001
            pass

        if quote_deployment_role() == "primary":
            # 櫃買指數每收掉一根5分K就存進SQLite：重新部署/跨日後的MA20歷史不再
            # 只能靠Shioaji kbars（額度用完就整天「資料蒐集中」）。
            get_otc_index_hub().set_bar_persister(save_index_bars_5m)
            start_main_force_collector()
            start_intraday_large_order_collector()
            start_stock_universe_subscriber()  # 盤中 67 個族群 576 檔都訂逐筆（主連線滿了用共享連線，2026-10-13 使用者）
            start_four_gate_signals_collector()
            start_daily_bars_collector()
            start_after_hours_fixed_price_collector()
            start_otc_gap_backfill()
            start_group_history_backfill()
            start_brew_launch_scan()  # 醞釀快照＋盤中發動紀錄（每日保存）
            start_chips_collector()  # 盤後籌碼：三大法人（上市直抓、上櫃鏡像）＋主力大單每日
            from stock_models import start_stock_models_collector

            start_stock_models_collector()  # 選股模型十個＋一年回測（FinMind 回補法人、融資、當沖、營收；2026-11-26 使用者）
            start_daytrade_collector()  # 現股當沖排行：上市證交所直抓、上櫃鏡像（首頁「週轉率高／現股當沖」，2026-11-19 使用者）
            from warrant_main_force import start_warrant_main_force_collector

            start_warrant_main_force_collector()  # 權證主力：K 線圖打開的股票，成交前 15 大權證的 FinMind 分點（溫老師版第 4 格箭頭，2026-12-02 使用者）
            start_fundamentals_collector()  # 本益比、月營收、股本、集保週籌碼（波段日報第二階段）
            start_etf_collector()  # 主動式 ETF 五檔每日持股（下午報第三階段）
            start_swing_report_collector()  # 波段日報：收盤後整理、每日保存（2026-09-26 使用者）
            start_bars_history_collector()  # 日K補到三年＋分割減資還原事件（創高黑選股，2026-10-04 使用者）
            start_grail_radar_collector()  # 飆股雷達：15 個聖杯邏輯照時間點算、收盤再算一次（2026-10-07 使用者）
            start_jail_collector()  # 處置監獄：證交所／櫃買注意股、處置股公告（2026-10-09 使用者）
            start_revenue_collector()  # 營收成長榜：觀測站每月營收彙總表鏡像、公布日、隔日漲跌（2026-10-09 使用者）
            from financials import start_financials_collector

            start_financials_collector()  # 每季財報：觀測站綜合損益表彙總報表鏡像，河流圖的單季 EPS、營益率、近 4 季 EPS（2026-10-16 使用者）
            from heilong_noon import start_heilong_noon_collector

            start_heilong_noon_collector()  # 創高黑龍 12:00 暫定名單：MIS 即時報價組今天K棒套同一組參數（2026-10-10 使用者）
            from pick_list_preview import start_pick_list_preview_collector

            start_pick_list_preview_collector()  # 每日名單的 13:10 尾盤預告：即時報價接在日K 後面套收盤名單同一套規則（2026-12-04 使用者）
            from mrl_daily_live import start_mrl_daily_live_collector

            start_mrl_daily_live_collector()  # 最小阻力線日線盤中提醒：後端每 30 秒比一次、存起來，每台電腦看到的一樣（2026-12-08 使用者）
            from flip_live import start_flip_live_collector

            start_flip_live_collector()  # 翻轉直線・自選股盤中提醒：用最小阻力線那份報價（不多問永豐）算今天這根有沒有紅綠直線（2026-12-12 使用者）
            from tick_runs import start_tick_runs_collector

            start_tick_runs_collector()  # 連次連量、買賣盤竭盡：用本來就訂著的逐筆算，存起來之後算勝率（2026-12-24 使用者）
            from pick_pops import start_pick_pops_collector

            start_pick_pops_collector()  # 盤中選股跳窗：焦點、高危、兩種紅線今天幾點第一次符合，只用手上有的報價，不問永豐（2026-12-31 使用者）
            from gap_pops import start_gap_pops_collector

            start_gap_pops_collector()  # 隔日沖追蹤：昨天隔日沖買的，今天開高走低、翻黑、大單在倒幾點第一次出現（2026-12-31 使用者）
            from stock_futures_board import start_stock_futures_close_grabber

            start_stock_futures_close_grabber()  # 股期看板：收盤後、夜盤前自己抓幾次，記下 13:45 白天盤收盤那筆（2026-12-09）
            from futures_mis_history import start_futures_history_collector

            start_futures_history_collector()  # 期貨 1 分K（期交所 MIS）：13:47、05:02 收整盤存起來，啟動後先收一次——前幾天的 K 線不再查永豐 Kbars（2026-12-11）
            from macro_calendar import start_macro_calendar_collector

            start_macro_calendar_collector()  # 國際大事行事曆：TradingView 經濟日曆每小時更新公布值（2026-10-10 使用者）
            from margin_balance import start_margin_collector

            from list_cache import start_list_cache_warmer

            start_list_cache_warmer()  # 形態選股、融資斷頭線：日K進來後先算好，選股頁打開不用等（2026-12-24 使用者）
            start_margin_collector()  # 個股融資餘額：上市證交所直抓、上櫃走鏡像，融資斷頭線看那檔融資還剩多少（2026-10-23 使用者）
            from sbl_balance import start_sbl_collector

            start_sbl_collector()  # 借券賣出餘額：上市證交所直抓、上櫃走鏡像，開機 12 分鐘後才開始、盤中不抓（2026-12-27）
            from old_chips import start_old_chips

            start_old_chips()  # 以前（2025-10～2026-09）每一檔的法人、融資：鏡像上有就搬進來，只給 K 線圖副圖用；搬完就收工、盤中不搬（2027-01-01 使用者）
            from older_bars import start_older_bars

            start_older_bars()  # 更早的日K（2021 年起），只給選股頁條件的週線、月線用；開機 30 分鐘後、盤後慢慢補，補完就不再抓（2026-12-31 使用者）
            from pick_conds import start_pick_conds

            start_pick_conds()  # 選股頁條件分頁：均線、K線、指標、籌碼每一條全市場哪幾檔符合，收盤資料到了算一次存起來（2026-12-27）
            start_margin_maintenance_collector()  # 大盤融資維持率：證交所融資融券彙總×收盤價，每天 21:00 後（首頁融資那塊最上面，2026-11-21 使用者）
            start_stock_futures_collector()  # 股票期貨成交量排行：期交所每日行情，收盤後 13:50 起每 20 分鐘看（2026-11-22 使用者）
            from fund_umbrella import start_fund_umbrella_collector

            start_fund_umbrella_collector()  # 資金保護傘：上市融資餘額＋加權／櫃買日K（FinMind 公開資料），每天晚上更新（2026-10-10 使用者）
            from futures_chips import start_futures_chips_collector

            start_futures_chips_collector()  # 外資空單：台指期／小台／微台／台指選三大法人未平倉、P/C、三大法人現貨（2026-10-15 使用者）
            from insider_watch import start_insider_collector

            start_insider_collector()  # 內部人研究室：觀測站內部人持股異動月報鏡像（tw-groups data 分支），每天拉一次（2026-10-10 使用者）
            # 之前只有stock_bar_repair_status(唯讀查詢)被匯入，start_
            # stock_bar_repair_collector從來沒被呼叫過──main_force_backfill_
            # jobs佇列裡的工作因此永遠不會被process_main_force_backfill_job
            # 處理，不管優先序設多高，attempts永遠停在0。這裡補上真正啟動
            # 這個背景執行緒。
            start_stock_bar_repair_collector()
            # 5分鐘K盤中訊號(905/1+2多/創高黑龍等)收盤後(13:35+)用歷史
            # kbars自動重播校正一次，修正即時路徑受動態訂閱時機影響、當天
            # 可能已經算錯或漏掉的訊號；之前這個回補只有手動觸發的端點，
            # 沒有排程，沒人記得打就永遠不會自動修正。
            start_kline_signal_backfill_collector()
            # 主力累計翻多空：收盤後用kbars+已落盤的主力副圖重播今天，補回偵測器
            # 不在線時漏掉的訊號；額度用完那天補不成就隔天開盤前再補。
            start_main_force_flip_backfill_collector()
            # 88 開低站上VWAP／87 開高跌破VWAP：收盤後用當天完整 1 分 K 重播今天（2026-11-02 使用者）
            start_gap_vwap_backfill_collector()
            start_disposition_collector()
            # 冷門股整根 5 分 K 沒成交就等不到下一筆 tick 收尾：時間到了由背景執行緒收掉（123 才抓得到燁興這種）
            get_market_data_hub().start_bar_flusher()
            start_trading_eligibility_warmer(_eligibility_codes, _market_stock_codes)
            # 排全族群股票的主力副圖回補，不用等使用者自己點開每一支才觸發；
            # 純SQLite寫入(無Shioaji連線)但幾百檔股票還是有感時間，丟背景
            # 執行緒避免拖慢啟動就緒。只排最近3個平日（使用者明確說主力副圖
            # 補3天就夠，不用30天）：逐筆回補是Shioaji歷史額度的最大消耗者，
            # 之前排的30天批次留下的舊pending工作一併清掉，之後的日子由每天
            # 的即時落盤自然累積。
            import threading as _threading

            def _queue_recent_main_force_backfill() -> None:
                prune_pending_backfill_jobs(days=3)
                queue_backfill_for_all_group_stocks(days=3)

            _threading.Thread(
                target=_queue_recent_main_force_backfill,
                name="hanstock-main-force-group-backfill-queue",
                daemon=True,
            ).start()
        try:
            yield state
        finally:
            # 部署／重啟（SIGTERM）走到這裡：即時路徑走完的 5 分K 先排隊、約 30 秒才成批寫進 bars_5m，
            # 排隊中還沒寫的會跟著程序一起消失。重啟後 Hub 只在記憶體重新累積，開盤到重啟之間的 K 棒要靠 bars_5m 補
            # （見 stock_history_service._db_today_5m），所以關閉前先把排隊中的存起來，重啟當下不會缺最後那一兩根。
            try:
                from intraday_kline_signals import flush_pending_bars_5m

                flush_pending_bars_5m(force=True)
            except Exception:  # noqa: BLE001
                logging.getLogger("hanstock.persistent_app").exception("關閉前寫入排隊中的 5 分K失敗")
            try:
                from tick_runs import flush_on_exit

                flush_on_exit()
            except Exception:  # noqa: BLE001
                logging.getLogger("hanstock.persistent_app").exception("關閉前寫入連次連量失敗")


app.router.lifespan_context = _persistent_lifespan


@app.middleware("http")
async def _memory_watch(request: Request, call_next):
    started = time.monotonic()
    before = rss_mb()
    response = await call_next(request)
    memory_note_request(request.url.path, before, rss_mb(), time.monotonic() - started)
    return response


@app.get("/api/hub/memory")
def get_memory_diag(minutes: int = Query(120, ge=1, le=1440)) -> dict[str, Any]:
    """記憶體診斷：程序／容器用量、每條執行緒在跑什麼、暴增紀錄、最近 minutes 分鐘的取樣。"""
    return {"status": "ok", "data": memory_payload(minutes)}


@app.get("/api/hub/memory/tables")
def get_memory_tables(refresh: int = Query(0)) -> dict[str, Any]:
    """資料庫每張表（含索引）佔多少 MB；要讀整個資料庫檔，背景算、結果留 6 小時。"""
    return {"status": "ok", "data": memory_table_sizes(refresh=bool(refresh))}


@app.get("/api/hub/persistence/status")
def get_persistence_status() -> dict[str, Any]:
    return {
        "status": "ok",
        "data": {
            "mainForceCollectorEnabled": os.getenv(
                "HANSTOCK_MAIN_FORCE_COLLECTOR_ENABLED", "true"
            ).strip().lower() not in {"0", "false", "no", "off"},
            "mainForceHistory": main_force_storage_status(),
            "instantLargeOrderCollectorEnabled": os.getenv(
                "HANSTOCK_INSTANT_LARGE_ENABLED", "true"
            ).strip().lower() not in {"0", "false", "no", "off"},
            "instantLargeOrder": large_order_collector_status(),
            "fourGateCollectorEnabled": os.getenv(
                "HANSTOCK_FOUR_GATE_COLLECTOR_ENABLED", "true"
            ).strip().lower() not in {"0", "false", "no", "off"},
            "dailyBarsCollectorEnabled": os.getenv(
                "HANSTOCK_DAILY_BARS_COLLECTOR_ENABLED", "true"
            ).strip().lower() not in {"0", "false", "no", "off"},
            "dailyBarsHistory": daily_bars_storage_status(),
            "dailyBarsCollector": daily_bars_collector_status(),
            "otcGapBackfillEnabled": os.getenv(
                "HANSTOCK_OTC_GAP_BACKFILL_ENABLED", "true"
            ).strip().lower() not in {"0", "false", "no", "off"},
            "otcGapBackfill": otc_gap_backfill_state(),
            "groupHistoryBackfill": group_history_backfill_state(),
            "barsHistory": bars_history_status(),
            "stockBarAutoRepairEnabled": repair_collector_running(),   # 2026-12-11 例行檢查：原本寫死 False，執行緒明明在跑
            "stockBarAutoRepair": stock_bar_repair_status(),
            "mainForceBackfillPausedReason": backfill_pause_reason(),
            "klineSignalBackfillCollectorEnabled": os.getenv(
                "HANSTOCK_KLINE_SIGNAL_BACKFILL_COLLECTOR_ENABLED", "true"
            ).strip().lower() not in {"0", "false", "no", "off"},
            "klineSignalBackfill": kline_signal_backfill_status(),
            "mainForceFlip": get_main_force_flip_monitor().status(),
            "mainForceFlipBackfill": flip_signal_backfill_status(),
            "gapVwap": get_gap_vwap_monitor().status(),
            "gapVwapBackfill": gap_vwap_backfill_status(),
        },
    }


@app.get("/api/hub/quote-health")
def get_quote_health() -> dict[str, Any]:
    """即時行情健康檢查：stock_quote_age_seconds/last_stock_quote_time可以
    直接看出Shioaji股票tick是不是還在正常流入(main_force_collector等背景
    工作都只是被動讀取Hub已經聚合好的bar，tick本身停了的話這些背景工作
    不會報錯，只會一直沒有新資料)，不用再去翻Railway log找關鍵字才能
    確認。這個檢查本來就存在(QuoteService.get_stock_health，
    intraday_large_order_collector背景工作本身就有在用)，只是先前只有
    沒有部署的api_server.py才對外暴露，這裡補上讓正式部署的app也能查。"""
    service = get_quote_service()
    api = getattr(service, "api", None)
    return {
        "status": "ok",
        "data": {
            **service.get_stock_health(),
            # Shioaji歷史資料流量額度：kbars回補(個股主力副圖/櫃買指數)失敗時先看這裡。
            "historyQuota": history_quota.snapshot(api),
            "otcIndex": {**get_otc_index_hub().get_status(), "lastError": get_otc_index_service().last_error},
            # 族群股票逐筆訂閱（2026-10-13）：上一輪送了幾檔、新訂幾檔、失敗幾檔
            "universeSubscriber": stock_universe_status(),
        },
    }


def _kick_otc_index_bootstrap(hub: Any) -> None:
    """跨日rollover或kbars補齊失敗後hub的bootstrap_ok會是False：趁前端輪詢時在背景重補，
    不用等下一次重新部署/重連才有MA20歷史。"""
    try:
        if hub.get_status().get("bootstrap_ok"):
            return
        service = get_quote_service()
        if not bool(getattr(getattr(service, "state", None), "logged_in", False)):
            return
        get_otc_index_service().ensure_bootstrapped(service.api)
    except Exception:  # noqa: BLE001
        pass


def main_force_threshold() -> dict[str, Any]:
    """主力大單的判定門檻（張數；金額門檻預設關閉），給 API 回給前端顯示用。"""
    from market_data_hub import MAIN_FORCE_MIN_AMOUNT, MAIN_FORCE_MIN_LOTS

    return {"minLots": int(MAIN_FORCE_MIN_LOTS), "minAmount": float(MAIN_FORCE_MIN_AMOUNT)}


def _group_stock_codes() -> list[str]:
    from stock_groups import industry_group_codes

    return sorted(industry_group_codes())  # 只標 67 個族群的股票（股期標的清單不是族群）


def _eligibility_codes() -> list[str]:
    """能不能融資券／現股當沖要在背景查好的股票：67 個族群的，加上每日名單做空名單上的那幾檔
    （做空是全市場選的，可能不在族群裡；沒查的話名單上只能寫「還不知道」。2026-12-04）。名單讀不到就只查族群的，不能讓背景暖機停掉。"""
    codes = set(_group_stock_codes())
    try:
        import pick_list_flags

        codes |= pick_list_flags.short_list_codes()
    except Exception:  # noqa: BLE001
        pass
    try:  # 13:10 尾盤預告裡做空的那幾檔也要查（2026-12-04），讀不到一樣不能讓暖機停掉
        import pick_list_preview

        codes |= pick_list_preview.short_codes()
    except Exception:  # noqa: BLE001
        pass
    return sorted(codes)


_market_codes_cache: dict[str, Any] = {"at": float("-inf"), "codes": [], "otc": []}
MARKET_CODES_TTL_SECONDS = 600


def _market_stock_codes() -> list[str]:
    """全市場個股（4 位數代號、不含 00 開頭的 ETF；跟選股頁、聖杯雷達同一份 stocks 表），10 分鐘讀一次。
    讀不到就回上一份（空的也行），不能讓背景暖機停掉。"""
    import time as _time

    now = _time.monotonic()
    if now - _market_codes_cache["at"] < MARKET_CODES_TTL_SECONDS:
        return list(_market_codes_cache["codes"])
    try:
        from grail_radar import _universe

        universe = _universe()
        codes = sorted(universe)
        otc = [code for code in codes if (universe[code] or {}).get("market") == "OTC"]
    except Exception:  # noqa: BLE001
        logging.getLogger("hanstock.persistent_app").exception("[Eligibility] 全市場代號清單讀不到")
        codes, otc = list(_market_codes_cache["codes"]), list(_market_codes_cache.get("otc") or [])
    _market_codes_cache.update({"at": now, "codes": codes, "otc": otc})
    return list(codes)


def _market_otc_codes() -> list[str]:
    """全市場裡哪些是上櫃（其餘是上市），跟上面那份清單同一次讀、同一個快取（2027-01-02 選股名單的「只看上市／只看上櫃」）。"""
    _market_stock_codes()
    return list(_market_codes_cache.get("otc") or [])


@app.get("/api/hub/stock-flags/market")
def get_stock_flags_market() -> dict[str, Any]:
    """全市場每一檔的可交易條件，精簡版（2026-12-26 使用者：選股頁的 K 線圖要標融資融券、停資停券、能不能現股當沖；
    選股是全市場選的，/api/hub/stock-flags 只有 67 個族群那五百多檔）。

    rows[代號] = [可融資, 可融券, 現股當沖, 處置, 注意, 暫停交易, 處置到哪一天]：
      可融資／可融券 1＝可、0＝停資／停券、null＝還不知道；現股當沖 "yes"（可先買也可先賣）、"onlybuy"（只能先買後賣）、"no"、null；
      其餘 1／0，處置到期日沒有就是 null。還不知道、也不是處置股的不列。
    otc＝上櫃股票的代號（不管 rows 有沒有列；不在裡面的四碼股票就是上市），讀不到是空的。
    只讀背景查好的快取（族群那些有信用額度查詢，其餘只讀登入時下載好的合約資訊），請求路徑不碰永豐。"""
    from stock_trading_eligibility import market_eligibility_status, market_short_rule

    short_rule = market_short_rule()
    disposition = get_disposition_map()
    sources = disposition_status().get("sources") or {}
    official_ok = bool((sources.get("shioaji") or {}).get("ok")) or all((sources.get(k) or {}).get("ok") for k in ("twse", "tpex"))
    start_trading_eligibility_warmer(_eligibility_codes, _market_stock_codes)
    codes = sorted(set(_market_stock_codes()) | set(_group_stock_codes()))
    rows: dict[str, list[Any]] = {}
    unknown = 0
    info_dates: dict[str, int] = {}
    for code in codes:
        info = peek_trading_eligibility(code)
        item = disposition.get(code)
        if info is None:
            unknown += 1
            if not item:
                continue
            info = {}
        marginable, shortable = info.get("marginable"), info.get("shortable")
        source = str(info.get("source") or "")
        if "credit" not in source:
            if "info" not in source:
                marginable = shortable = None   # 只有用餘額猜的那一種來源：寧可不標，不要標成停資／停券
            elif short_rule["use"] and shortable and info.get("marginShortable") is False:
                shortable = False               # 券商的個股資訊說不能融券賣出（停券）；融券成數還在不代表可以券
        level = int(info.get("dispositionLevel") or 0) if not official_ok else 0   # 公告清單抓不到時才看永豐的處置等級（跟上面那支同一套）
        info_date = info.get("infoDate")
        if info_date:
            info_dates[info_date] = info_dates.get(info_date, 0) + 1
        rows[code] = [
            None if marginable is None else int(bool(marginable)),
            None if shortable is None else int(bool(shortable)),
            info.get("dayTrade") if info.get("dayTrade") in ("yes", "onlybuy", "no") else None,
            int(bool(item) or level > 0),
            int(bool(info.get("attention"))),
            int(bool(info.get("tradingSuspended"))),
            (item.get("end") if item else None) or None,
        ]
    return {
        "status": "ok",
        "updatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
        "fields": ["marginable", "shortable", "dayTrade", "disposition", "attention", "suspended", "dispositionUntil"],
        "infoDate": max(info_dates, key=lambda d: (info_dates[d], d)) if info_dates else None,   # 券商這份資料大多是哪一天的
        "count": len(rows),
        "total": len(codes),
        "otc": _market_otc_codes(),
        "unknown": unknown,
        "rows": rows,
        "warmer": market_eligibility_status(),
        "shortRule": short_rule,   # 停券有沒有多看個股資訊的 margin_shortable（對過信用額度查詢才用）
    }


@app.get("/api/hub/stock-flags")
def get_stock_flags(summary: bool = Query(False)) -> dict[str, Any]:
    """全部族群個股的可交易旗標（可融資／可融券／可現股當沖／有股期）與是否為處置股，給訊號中心
    每一列標註用；一次回全部，前端幾分鐘抓一次就好。融資券旗標由背景每分鐘更新的快取供應（合約
    清單還沒下載完時為 null，之後幾輪內會填滿），這裡只讀快取、不查合約，不會卡住回 502；
    處置股來自 TWSE／TPEx 官方公告，抓取狀態放在 disposition 裡。"""
    from stock_trading_eligibility import futures_kinds_status, has_stock_futures, stock_futures_kinds

    disposition = get_disposition_map()
    # 2026-10-16：公告清單抓得到時以公告為準。永豐合約的處置等級會慢一天（和益 10/15 處置到期，10/16 等級還是 1，
    # 刀劍空因此把它當處置股排掉），只在公告清單抓不到時才拿來補：永豐 punish（上市上櫃都有）或證交所＋櫃買中心都成功就算抓得到。
    sources = disposition_status().get("sources") or {}
    official_ok = bool((sources.get("shioaji") or {}).get("ok")) or all((sources.get(k) or {}).get("ok") for k in ("twse", "tpex"))
    codes = _group_stock_codes()
    start_trading_eligibility_warmer(_eligibility_codes)  # 沒被 lifespan 啟動（例如測試環境）也能自救
    stocks: dict[str, Any] = {}
    for code in codes:
        info = peek_trading_eligibility(code) or {
            "marginable": None, "shortable": None, "dayTradeEligible": None, "hasStockFutures": has_stock_futures(code),
        }
        kinds = stock_futures_kinds(code)
        # 2026-10-16：有股期＝原本的「股期標的」清單或永豐期貨合約有標準型股期；有小型股期只看期貨合約（還沒掃過＝None，不標）
        info["hasStockFutures"] = bool(info.get("hasStockFutures")) or bool(kinds and kinds.get("regular"))
        info["hasMiniStockFutures"] = kinds.get("mini") if kinds is not None else None
        item = disposition.get(code)
        level = int(info.get("dispositionLevel") or 0) if not official_ok else 0
        # 公告清單沒抓到（TPEx 被擋 403 之類）時，永豐個股資訊列的處置等級也算處置中。
        info["disposition"] = bool(item) or level > 0
        info["dispositionUntil"] = item.get("end") if item else None
        # 2026-10-20：處置開始日。盤前（還沒開盤）的刀劍空名單照老師用「昨天收盤時」的狀態：今天才開始處置的還不算處置股。
        info["dispositionStart"] = item.get("start") if item else None
        info["dispositionReason"] = (item.get("reason") if item else None) or (f"永豐合約處置等級 {level}" if level > 0 else None)
        stocks[code] = info
    unknown = sum(1 for info in stocks.values() if info.get("marginable") is None)
    sample_code = "2330" if "2330" in stocks else (codes[0] if codes else "")
    counts = {
        "marginable": sum(1 for info in stocks.values() if info.get("marginable")),
        "shortable": sum(1 for info in stocks.values() if info.get("shortable")),
        "dayTradeEligible": sum(1 for info in stocks.values() if info.get("dayTradeEligible")),
        "miniStockFutures": sum(1 for info in stocks.values() if info.get("hasMiniStockFutures")),
        "disposition": sum(1 for info in stocks.values() if info.get("disposition")),
        "attention": sum(1 for info in stocks.values() if info.get("attention")),
        "total": len(stocks),
    }
    return {
        "status": "ok",
        "updatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
        # summary=true 只看摘要與診斷，不回 455 檔明細
        "stocks": {} if summary else stocks,
        "counts": counts,
        "sample": {code: stocks[code] for code in ("2330", "1101", "3532") if code in stocks},
        "unknownEligibilityCount": unknown,
        "eligibilityWarmer": trading_eligibility_warmer_status(),
        # 公告清單（TWSE／TPEx／Shioaji punish）＋ 永豐個股資訊列處置等級 > 0 的，合在一起
        "dispositionCodes": sorted(code for code, info in stocks.items() if info.get("disposition")),
        "dispositionLevelCodes": sorted(code for code, info in stocks.items() if int(info.get("dispositionLevel") or 0) > 0),
        # 官方注意股（永豐個股資訊列的 attention_flag，交易所當天公布注意交易資訊的股票）
        "attentionCodes": sorted(code for code, info in stocks.items() if info.get("attention")),
        "disposition": disposition_status(),
        "futuresKinds": futures_kinds_status(),
        # 診斷：背景暖機上一輪對一檔合約的檢查結果（合約型別、contracts.info 欄位、各條路的耗時），
        # 融資券旗標全是 null／false 時看這裡；請求路徑本身不碰 Shioaji。
        "debug": contract_debug(sample_code) if sample_code else None,
    }


@app.get("/api/hub/history-sources")
def get_history_sources(
    probe: str | None = Query(None),
    trade_date: str | None = Query(None),
    symbols: str | None = Query(None),
    finmind_id: str | None = Query(None),
) -> dict[str, Any]:
    """歷史分K來源自檢：永豐額度、FinMind/Yahoo備援統計。帶 probe=代號 會真的各打一次
    FinMind 與 Yahoo（不碰永豐額度），回傳筆數與首尾K棒，用來驗證備援的欄位、分鐘標籤
    跟成交量單位；trade_date 預設最近一個已收盤的交易日。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    service = get_quote_service()
    data: dict[str, Any] = {"shioaji": history_quota.snapshot(getattr(service, "api", None))}
    if probe:
        raw = str(probe).strip().upper()
        # 櫃買指數（OTC_INDEX／TPEX／^TWOII）走指數專用 probe：Yahoo 1 分／5 分 K 與 FinMind 櫃買分 K。
        code = OTC_INDEX_CODE if raw in {"OTC_INDEX", "OTC", "TPEX", "^TWOII"} else _normalize_stock_code(probe)
        if not trade_date:
            now = datetime.now(TW_TZ)
            settled_today = is_trading_day(now) and (now.hour, now.minute) >= (13, 35)
            trade_date = (now.date() if settled_today else previous_trading_day(now)).isoformat()
        data["probe"] = probe_history_sources(
            code, trade_date, market=None if code == OTC_INDEX_CODE else stock_market(code),
            yahoo_symbols=[item for item in (symbols or "").split(",") if item.strip()] or None,
            finmind_id=finmind_id,
        )
    # 統計放在 probe 之後才拿，成交量單位校準、資料集自動換名這些 probe 觸發的結果才看得到。
    data["sources"] = history_sources_status()
    return {"status": "ok", "data": data}


# 2026-12-11 例行檢查：過去幾天 5 分K（少 13:25、開盤價不對）手動重建；不會自己跑，預設只試算
@app.post("/api/hub/stock-bars/rebuild-days")
def post_stock_bars_rebuild_days(
    dates: str = Query(..., description="YYYY-MM-DD，逗號分開"),
    codes: str | None = Query(None, description="不帶就是收盤後校正那份（族群股＋逐筆股）"),
    dry_run: bool = Query(True),
    source: str = Query("shioaji", pattern="^(shioaji|yahoo)$"),
    budget_mb: float = Query(40.0, gt=0, le=300),
    reserve_mb: float = Query(150.0, ge=100),
    spacing_seconds: float = Query(1.0, ge=0.2, le=30),
    include_empty: bool = Query(False),
    max_code_days: int = Query(2000, ge=1, le=5000),
    allow_during_session: bool = Query(False),
) -> dict[str, Any]:
    from stock_bars_5m_rebuild import start_rebuild

    try:
        result = start_rebuild(
            [item for item in dates.split(",") if item.strip()],
            [item for item in codes.split(",") if item.strip()] if codes else None,
            dry_run=dry_run, source=source, budget_mb=budget_mb, reserve_mb=reserve_mb,
            spacing_seconds=spacing_seconds, include_empty=include_empty, max_code_days=max_code_days,
            allow_during_session=allow_during_session,
        )
    except ValueError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "ok", **result}


@app.get("/api/hub/stock-bars/rebuild-days/status")
def get_stock_bars_rebuild_days_status() -> dict[str, Any]:
    from stock_bars_5m_rebuild import rebuild_status

    return {"status": "ok", **rebuild_status()}


@app.post("/api/hub/main-force-flip/backfill")
def post_main_force_flip_backfill(trade_date: str | None = Query(None)) -> dict[str, Any]:
    """手動觸發主力累計翻多空的當日重播回補（背景執行，結果看 backfill-status）；
    預設今天。盤中觸發會跟即時偵測互相干擾，請在收盤後或開盤前使用。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    return {"status": "ok", **start_flip_signal_backfill(trade_date)}


@app.get("/api/hub/main-force-flip/backfill-status")
def get_main_force_flip_backfill_status() -> dict[str, Any]:
    return {"status": "ok", "data": flip_signal_backfill_status()}


@app.post("/api/hub/gap-vwap/backfill")
def post_gap_vwap_backfill(trade_date: str | None = Query(None)) -> dict[str, Any]:
    """手動觸發 88（開低站上VWAP）／87（開高跌破VWAP）的當日重播回補（背景執行，結果看
    backfill-status）；預設今天。盤中觸發會跟即時偵測互相干擾，請在收盤後或開盤前使用。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    return {"status": "ok", **start_gap_vwap_backfill(trade_date)}


@app.get("/api/hub/gap-vwap/backfill-status")
def get_gap_vwap_backfill_status() -> dict[str, Any]:
    return {"status": "ok", "data": gap_vwap_backfill_status()}


@app.get("/api/hub/main-force-flip/inspect")
def get_main_force_flip_inspect(
    code: str = Query(...),
    trade_date: str | None = Query(None),
    trace: bool = Query(False),
) -> dict[str, Any]:
    """單檔重播主力累計翻多空的判定過程：每個零軸／VWAP 穿越的時間、同步視窗內被哪個濾網擋下
    （nearMisses），trace=true 再附每根 1 分 K 的累計／VWAP／量比，用來跟另一台工具對條件。
    不寫入訊號、不動即時偵測器；價量走 kbars 或備援來源，只涵蓋最近 5 個日曆天。"""
    stock = _normalize_stock_code(code)
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    else:
        trade_date = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    return {"status": "ok", "data": inspect_flip_signals(stock, trade_date, include_trace=trace)}


@app.get("/api/hub/intraday-signals")
def get_intraday_signals(
    trade_date: str | None = Query(None),
    kind: str | None = Query(None),
    limit: int = Query(200, ge=1, le=20000),
    include_chart_kinds: bool = Query(False),
) -> dict[str, Any]:
    """讀取已永久保存的盤中訊號。

    5 分鐘K線結構性訊號(1+2多/創高黑龍等)由intraday_kline_signals.py
    在本機即時偵測寫入；即時大單與四項精選也共用同一個永久訊號表。此端點
    只讀取已保存資料，不對外連線。不指定 kind 的當日總表預設不含只在 K 線圖
    上疊符號的 5 分 K 訊號（905／20MA 穿越等），那些一天就幾千筆，會把早盤的
    其他訊號擠出 limit；要完整資料帶 include_chart_kinds=true。
    """
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    date = trade_date or datetime.now(TW_TZ).strftime("%Y-%m-%d")
    signals = (
        load_latest_signals_by_kind(date, kind, limit=limit)
        if kind
        else load_latest_signals(date, limit=limit, include_chart_kinds=include_chart_kinds)
    )
    return {
        "status": "ok",
        "tradeDate": date,
        "kind": kind,
        "count": len(signals),
        "signals": signals,
    }


@app.get("/api/hub/mrl-signals")
def get_mrl_signals(trade_date: str | None = Query(None), limit: int = Query(2000, ge=1, le=20000), tf: str = Query("m5")) -> dict[str, Any]:
    """最小阻力線盤中即時訊號，新的在前。只讀已存的資料。
    tf=m5（預設）：5 分K（mrl_intraday.py）；tf=daily：日線盤中提醒（mrl_daily_live.py，2026-12-08 從網頁搬到後端算，每台電腦看到的一樣）；
    tf=rsi15：RSI 共振 15 分K 盤中名單（rsi_intraday.py，2026-12-08）；tf=bbsq：布林擠壓突破盤中名單（bb_intraday.py，2026-12-10）。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    date = trade_date or datetime.now(TW_TZ).strftime("%Y-%m-%d")
    if tf == "rsi15":   # 2026-12-08 RSI 共振 15 分K 盤中名單（rsi_intraday.py）
        from rsi_intraday import load_signals as load_rsi

        signals = load_rsi(date, limit=limit)
        return {"status": "ok", "tf": "rsi15", "tradeDate": date, "count": len(signals), "signals": signals}
    if tf == "bbsq":   # 2026-12-10 布林擠壓突破盤中名單（bb_intraday.py）
        from bb_intraday import load_signals as load_bb

        signals = load_bb(date, limit=limit)
        return {"status": "ok", "tf": "bbsq", "tradeDate": date, "count": len(signals), "signals": signals}
    if tf == "daily":
        from mrl_daily_live import load_signals as load_daily

        signals = load_daily(date, limit=limit)
        return {"status": "ok", "tf": "daily", "tradeDate": date, "count": len(signals), "signals": signals}
    from mrl_intraday import load_signals

    signals = load_signals(date, limit=limit)
    return {"status": "ok", "tradeDate": date, "count": len(signals), "signals": signals}


@app.get("/api/hub/flip-signals")
def get_flip_signals(trade_date: str | None = Query(None), codes: str | None = Query(None, max_length=8000),
                     limit: int = Query(3000, ge=1, le=20000)) -> dict[str, Any]:
    """翻轉直線（K 線圖蔡老師版／綜合版日K的紅綠直線）盤中提醒＋收盤確認（flip_live.py，2026-12-12 使用者）。只讀已存的資料。
    codes＝只回這幾檔（自選股，逗號分隔）；全市場（流動股）現在幾檔翻綠／翻紅（market、counts）不管有沒有給 codes 都回。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    from flip_live import api_payload

    wanted = [c.strip().upper() for c in codes.split(",") if c.strip()][:1000] if codes else None
    return api_payload(trade_date, codes=wanted, limit=limit)


@app.get("/api/hub/lamp4")
def get_lamp4(date: str | None = Query(None)) -> dict[str, Any]:
    """四組天燈（2026-12-23 使用者：選股頁先加 4 天燈）：全市場每檔最新一根日K亮幾盞（收盤站上／跌破前 13／21／34／55 根高低點）、
    上一次幾盞、連續幾根、四組各在多方還是空方。用翻轉直線那份記憶體裡的還原日K算好的（lamp4.py），只讀、不問永豐。
    date（YYYY-MM-DD）＝要前一、兩個交易日的名單；不是那幾天回 status none。"""
    from lamp4 import payload

    if date is not None:
        try:
            date = datetime.strptime(date, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return payload(date=date)


@app.get("/api/hub/stair-streak")
def get_stair_streak() -> dict[str, Any]:
    """老師連三買／連三賣最近兩週每天有哪些股票上榜、每天的還原收盤（2026-12-27 使用者：上榜次數排行）。
    欄位 x＝老師現在用的條件（2026-12-31：主力到前一個交易日連買 3 天以上、當天也還在買，加上外資那一腳要四樓梯、或投信那一腳要 10 日均線在 60 日均線上面）；
    欄位 m＝以前比較寬的：四樓梯＋外資連買 3 天以上，欄位 t 把外資換成主力（分點）、投信都連買 3 天以上，欄位 k 只看主力連買 3 天以上。只讀記憶體裡的還原日K、法人日資料和 tw-groups 的分點主力（stair_streak.py），不問永豐。"""
    from stair_streak import payload

    return payload()


@app.get("/api/hub/stair-live")
def get_stair_live() -> dict[str, Any]:
    """老師連三買／連三賣的預估名單（2026-12-28 使用者：「另外做一個預估名單」；stair_live.py）：同一個規則，但用盤中現價當收盤來算；
    收盤後、日K到齊就換成下一個交易日的預估。另外列「價格差 3% 以內」的。只用現成的報價和記憶體裡的日K，不問永豐。"""
    from stair_live import payload

    return payload()


def _day_param(date: str | None) -> str | None:
    if date is None:
        return None
    try:
        return datetime.strptime(date, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc


@app.get("/api/hub/band-board")
def get_band_board(date: str | None = Query(None)) -> dict[str, Any]:
    """位階、月斜、均量比、帶寬、券資比（2026-12-24 使用者：選股頁的強勢股、弱勢股名單；band_board.py）：全市場每檔一列。
    brk＝剛起漲／剛起跌的材料（收盤第一天站上／跌破前 20 天的最高／最低價）。
    開盤以後就是今天的（盤中用現成的報價即時算，不問永豐）；date（YYYY-MM-DD）＝要前幾個交易日的，不是那幾天回 status none。"""
    from band_board import payload

    return payload(date=_day_param(date))


@app.get("/api/hub/pick-conds")
def get_pick_conds(date: str | None = Query(None), tf: str = Query("d", pattern="^[dwm]$"), u: str | None = Query(None, pattern="^etf$")) -> Response:
    """選股頁條件分頁（2026-12-27；pick_conds.py）：均線、K線、指標、萬紫千紅、量、籌碼每一條全市場哪幾檔符合。
    收盤資料到了在背景算一次、存在資料庫，這裡只讀；盤中不重算、不問永豐。codes＝名單範圍（跟 lamp4 一樣），conds＝每一條符合的 codes 索引，
    none＝算不出來的和原因，quad＝乖離／均線四項每檔亮哪幾項，sig 一樣的幾份 codes 才一樣。date（YYYY-MM-DD）＝要前一、兩個交易日的，不是那幾天回 status none；tf＝d 日線、w 週線、m 月線（只有技術類）；u＝etf＝同一套規則、名單換成 ETF。"""
    from pick_conds import body

    return Response(content=body(_day_param(date), tf, u == "etf"), media_type="application/json")


@app.get("/api/hub/pick-ma")
def get_pick_ma(request: Request, date: str | None = Query(None), tf: str = Query("d", pattern="^[dwm]$"), u: str | None = Query(None, pattern="^etf$")) -> Response:
    """選股頁均線分頁換參數用的原料（2026-12-27；pick_conds.py）：每檔一列數字——收盤、指數均線、均線和標準差、轉換線、樞紐線的今天和前一根，當天量、20 日均量。
    跟 /api/hub/pick-conds 同一次算好、壓縮存起來，這裡只讀；同一天的 codes、sig 一樣。date、tf、u 的用法也一樣。"""
    from pick_conds import ma_blob

    blob = ma_blob(_day_param(date), tf, u == "etf")
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(content=blob, media_type="application/json", headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return Response(content=gzip.decompress(blob), media_type="application/json")


@app.get("/api/hub/etf-list")
def get_etf_list(date: str | None = Query(None)) -> dict[str, Any]:
    """選股頁「ETF 專區」的名單（2026-12-30；etf_list.py）：最近十個交易日有成交的上市櫃 ETF，一檔一列——類型、收盤、漲跌、量、20 日均量、成交值、三大法人，照成交值由大到小。
    date 沒給＝跟 /api/hub/pick-conds?u=etf 最新那天同一天。只讀日K，不連外。"""
    from etf_list import payload

    return payload(_day_param(date))


@app.get("/api/hub/pick-extra")
def get_pick_extra(date: str | None = Query(None)) -> dict[str, Any]:
    """選股頁「當沖率百大」「注意股」（2026-12-31；pick_extra.py）：全市場當沖率、當天公布的注意股和第幾款（還沒公布的市場用前一次）。
    date（YYYY-MM-DD）＝那一天（含）以前最近的一次。只讀資料庫，不連外。"""
    from pick_extra import payload

    return payload(_day_param(date))


@app.get("/api/hub/pick-conds/status")
def get_pick_conds_status() -> dict[str, Any]:
    """選股頁條件分頁：算好哪幾天、哪幾條算不出來和原因、自營商避險和借券賣出餘額各收到哪幾天、最後一次抓的結果。"""
    from pick_conds import status

    return {"status": "ok", **status()}


@app.get("/api/hub/pick-pops")
def get_pick_pops(date: str | None = Query(None)) -> dict[str, Any]:
    """盤中選股跳窗（2026-12-31 使用者；pick_pops.py）：資金關注焦點、大量換手高危、紅線・首次天燈、紅線・長線翻多今天幾點第一次符合、現在還符不符合。
    不給 date＝今天有資料就今天，不然最近有資料的一天。只讀記下來的，不問永豐。"""
    from pick_pops import payload

    return payload(date=_day_param(date))


@app.get("/api/hub/gap-pops")
def get_gap_pops(date: str | None = Query(None)) -> dict[str, Any]:
    """隔日沖盤中追蹤（2026-12-31 使用者；gap_pops.py）：前一個交易日隔日沖買的那幾檔，今天開高走低、翻黑、大單在倒幾點第一次出現、現在還是不是；watch＝每一檔現在怎樣（盤前 08:30 起就有名單）。
    不給 date＝交易日 08:30 起是今天，其他時候是最近有名單的一天。只讀記下來的，不問永豐。只是提醒，不是買賣訊號。"""
    from gap_pops import payload

    return payload(date=_day_param(date))


@app.get("/api/hub/tick-runs")
def get_tick_runs(date: str | None = Query(None)) -> dict[str, Any]:
    """連次連量＋最後一次買盤／賣盤竭盡（2026-12-24 使用者；tick_runs.py）：訂著逐筆的約 780 檔。date＝那天收盤時存下來的。"""
    from tick_runs import payload

    return payload(date=_day_param(date))


@app.get("/api/hub/tick-runs/events")
def get_tick_run_events(date: str | None = Query(None), code: str | None = Query(None, max_length=10),
                        limit: int = Query(50_000, ge=1, le=200_000)) -> dict[str, Any]:
    """那一天的每一次竭盡和之後 5／15／30 分鐘的價位（算勝率用，只讀）。"""
    from tick_runs import events_payload

    return events_payload(_day_param(date), code.strip().upper() if code else None, limit)


@app.get("/api/hub/intraday-signals/dates")
def get_intraday_signal_dates(limit: int = Query(10, ge=1, le=60)) -> dict[str, Any]:
    """有保存訊號紀錄的交易日清單，供歷史查詢分頁使用。"""
    return {"status": "ok", "dates": load_recent_trade_dates(limit=limit)}


@app.get("/api/hub/intraday-signals/stock/{stock_code}")
def get_intraday_signals_for_stock(
    stock_code: str,
    trade_date: str | None = Query(None),
    limit: int = Query(500, ge=1, le=2000),
) -> dict[str, Any]:
    """單一股票當日所有已保存K線訊號（905/1+2多/520等），依時間
    由舊到新排序，供K線圖疊上符號標記使用。"""
    code = _normalize_stock_code(stock_code)
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    date = trade_date or datetime.now(TW_TZ).strftime("%Y-%m-%d")
    signals = load_signals_for_ticker(code, date, limit=limit)
    return {
        "status": "ok",
        "code": code,
        "tradeDate": date,
        "count": len(signals),
        "signals": signals,
    }


@app.get("/api/hub/kline-signals/backfill-today")
def trigger_kline_signal_backfill_today(
    trade_date: str | None = Query(None), local_only: bool = Query(False),
) -> dict[str, Any]:
    """一次性回補：用Shioaji歷史kbars重播trade_date(預設今天)已經走完的
    5分K，補回905/520/1+2多/創高黑龍等訊號偵測引擎剛上線那天漏掉的
    部分。也可以指定過去幾天內的日期(例如假日想先驗證上一個交易日的
    資料)，只要在Shioaji歷史kbars查詢範圍內就抓得到。背景執行緒跑，
    馬上回應；進度看/api/hub/kline-signals/backfill-today/status。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    # local_only=true（2026-10-05）：盤中只用本機存好的今天 5 分K 重播（從 09:00 起連續的才做），不打永豐歷史 API；
    # 規則改了要馬上補今天的訊號、或盤中重新部署後要把即時狀態補回來時用。
    return start_kline_signal_backfill_today(trade_date=trade_date, local_only=local_only)


@app.get("/api/hub/kline-signals/backfill-today/status")
def get_kline_signal_backfill_today_status() -> dict[str, Any]:
    return {"status": "ok", **kline_signal_backfill_status()}


@app.get("/api/hub/kill12")
def get_kill12_snapshot() -> dict[str, Any]:
    """1️⃣2️⃣空（機器人 123，2026-10-18 第一版）：現在「今天曾衝高 3% 以上、5 分 K 收在 20MA 下、20MA 往下彎」的股票。
    盤中每根 5 分 K 收完更新；收盤後回補重算也會更新。前端只取老師固定那些族群的成分股。"""
    from intraday_kline_signals import get_intraday_kline_signal_monitor, k12_snapshot_with_backup

    return k12_snapshot_with_backup(get_intraday_kline_signal_monitor())


@app.get("/api/hub/big-holder")
def get_big_holder(
    codes: str = Query(...),
    trade_date: str | None = Query(default=None),
) -> Any:
    """老師版大戶%（同秒併單 ≥7 張、開盤第一筆算賣、÷ 近 5 日平均成交值）：每檔今天累積值＋每根 5 分 K 收完時的值（回放用）。"""
    from big_holder import payload as big_holder_payload

    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError:
            return JSONResponse(status_code=422, content={"status": "error", "error": "trade_date 必須是 YYYY-MM-DD"})
    try:
        return big_holder_payload(codes.split(","), trade_date, hub=get_market_data_hub())
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})


@app.get("/api/hub/extra-holder")
def get_extra_holder(codes: str = Query(...)) -> Any:
    """族群表以外股票的收盤後大戶力（2026-11-15 使用者）：有算好的回 pct，沒算好的排進背景用歷史逐筆補算。"""
    from extra_holder import payload as extra_holder_payload

    try:
        return extra_holder_payload(codes.split(","))
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})


@app.post("/api/hub/big-holder/backfill")
def post_big_holder_backfill(codes: str = Query(...), trade_date: str = Query(...)) -> Any:
    """補某一天的老師版大戶欄位（用歷史逐筆重算，只寫回已經存在的 K 棒的 big_*；這功能上線前的日子用）。"""
    from big_holder import backfill_day

    try:
        datetime.strptime(trade_date, "%Y-%m-%d")
        return backfill_day(get_quote_service(), codes.split(","), trade_date, quota_check=history_quota.check)
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})
    except RuntimeError as exc:
        return JSONResponse(status_code=503, content={"status": "error", "error": str(exc)})


@app.post("/api/hub/homework-snapshot")
def post_homework_snapshot(body: dict[str, Any] = Body(...)) -> Any:
    """今日功課盤中紀錄：網站前端每 5 分鐘送一份刀劍空名單（只收今天、現在這個時段，同一時段先到的算數）。"""
    from homework_snapshots import save_snapshot

    try:
        return save_snapshot(body)
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})


@app.get("/api/hub/homework-snapshots")
def get_homework_snapshots(date: str | None = Query(default=None)) -> Any:
    """今日功課某一天的全部 5 分鐘紀錄（回放、刀功課廣播用）；沒給日期＝今天，今天還沒有就給最近有紀錄的那天。"""
    from homework_snapshots import load_snapshots

    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            return JSONResponse(status_code=422, content={"status": "error", "error": "date 必須是 YYYY-MM-DD"})
    return load_snapshots(date)


@app.get("/api/hub/holder-force/recalc")
def get_holder_force_recalc(
    codes: str = Query(...),
    date: str | None = Query(default=None),
    cutoffs: str | None = Query(default=None),
    raw: bool = Query(default=False),
) -> Any:
    """用歷史逐筆重算大戶%（單筆／同秒併單 × 5/7/10/20 張），對照別家工具「同秒併單 ≥7 張」的算法用。
    只讀不寫；同一檔同一天的逐筆會快取，今天的 2 分鐘後重抓。"""
    from daytrade_flow import resolve_trade_date
    from holder_force_recalc import parse_cutoff, recalc

    try:
        trade_date = resolve_trade_date(date)
        cutoff_secs = [parse_cutoff(value) for value in (cutoffs or "").split(",") if value.strip()]
        return recalc(
            get_quote_service(), codes.split(","), trade_date, cutoff_secs,
            raw=raw, quota_check=history_quota.check,
        )
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})
    except RuntimeError as exc:
        return JSONResponse(status_code=503, content={"status": "error", "error": str(exc)})


@app.get("/api/hub/kline-signals/audit-out-of-session")
def audit_kline_signals_out_of_session(trade_date: str | None = Query(None)) -> dict[str, Any]:
    """稽核用：列出trade_date(預設今天)裡，K線訊號家族(905/520/
    1+2多/創高黑龍等)中bar_ts落在09:00~13:30正常盤中時段之外的異常
    資料列——這是盤前試撮tick混入bar聚合器的舊bug留下的髒資料(bug已
    在market_data_hub修掉，這裡只是清點bug修復之前寫入的舊資料)。
    只讀不刪，要實際清除請呼叫
    /api/hub/kline-signals/purge-out-of-session並帶confirm=true。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    date = trade_date or datetime.now(TW_TZ).strftime("%Y-%m-%d")
    rows = find_out_of_session_kline_signals(date)
    return {
        "status": "ok",
        "tradeDate": date,
        "count": len(rows),
        "signals": rows,
    }


@app.get("/api/hub/kline-signals/purge-out-of-session")
def purge_kline_signals_out_of_session(
    trade_date: str | None = Query(None),
    confirm: bool = Query(False),
) -> dict[str, Any]:
    """實際刪除audit-out-of-session會列出的那些時段外髒資料列。要求
    confirm=true才會真的刪，避免誤觸。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    date = trade_date or datetime.now(TW_TZ).strftime("%Y-%m-%d")
    if not confirm:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="要實際刪除請帶 confirm=true")
    deleted = purge_out_of_session_kline_signals(date)
    return {"status": "ok", "tradeDate": date, "deleted": deleted}


@app.get("/api/hub/force/bars/{stock_code}")
def get_persisted_main_force_bars(
    stock_code: str,
    interval: str = Query("5m", pattern="^(1m|5m)$"),
    trade_date: str | None = Query(None),
    days: int = Query(31, ge=1, le=400),
    limit: int = Query(20000, ge=1, le=100000),
    backfill: bool = Query(True),
) -> dict[str, Any]:
    """讀取永久保存的主力進出副圖；可選擇建立受限歷史補抓請求。"""
    code = _normalize_stock_code(stock_code)
    date = trade_date
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    bars = load_main_force_bars(code, interval, trade_date=date, days=days, limit=limit)
    backfill_result = None
    if date and backfill:
        try:
            backfill_result = request_main_force_backfill(code, date)
        except ValueError as error:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail=str(error)) from error
    return {
        "status": "ok",
        "code": code,
        "interval": interval,
        "tradeDate": date,
        "bar_count": len(bars),
        "bars": bars,
        "persistent": True,
        "source": "railway_sqlite_shioaji_ticks",
        "backfill": backfill_result,
        # 前端副圖標題下要寫出真正的大戶定義（不是寫死的示範文字）：單筆成交 ≥ 這麼多張就算主力大單
        "mainForceMinLots": main_force_threshold()["minLots"],
        "mainForceMinAmount": main_force_threshold()["minAmount"],
    }


@app.get("/api/hub/force/backfill-status/{stock_code}")
def get_main_force_backfill_status(stock_code: str) -> dict[str, Any]:
    """查詢指定股票的主力副圖背景回補佇列狀態；診斷「為什麼歷史主力買賣力
    還沒補回來」用——status是complete/pending，pending時看attempts跟
    result裡的錯誤訊息判斷是還沒輪到還是每次都失敗。"""
    code = _normalize_stock_code(stock_code)
    return {"status": "ok", "code": code, "jobs": list_main_force_backfill_jobs(code)}


RANKING_HOLD_UNTIL_MINUTE = 8 * 60 + 45  # 下一個交易日開盤前 15 分鐘


def _should_hold_previous_ranking(now: datetime) -> bool:
    """今天還沒有主力資料時，要不要繼續給上一個交易日的排行。使用者 2026-09-24：
    盤中大戶力／族群大戶力／族群綜合表的資料過午夜不能不見，要留到下一個交易日開盤前
    15 分鐘（08:45）。週末、國定假日（trading_days 的休市日曆）整天都留；交易日 08:45 起清空等開盤。"""
    if not is_trading_day(now):
        return True
    return now.hour * 60 + now.minute < RANKING_HOLD_UNTIL_MINUTE


@app.get("/api/hub/main-force/ranking")
def get_main_force_ranking(
    interval: str = Query("5m", pattern="^(1m|5m)$"),
    trade_date: str | None = Query(None),
    limit: int = Query(30, ge=1, le=1000),
) -> dict[str, Any]:
    """今日（或指定交易日）主力累計買賣超排行；只讀取既有主力副圖資料，不新增任何 Shioaji 連線。
    limit 上限放寬到 1000：族群大戶力（前端逐族群取排行前幾名）要一次拿到全市場的排行，
    不能被 30／200 檔的預設上限漏掉排名較後面的族群成員。"""
    date = trade_date
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    else:
        date = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    # 只排 55 個一般族群裡的股票：收集器也會追蹤開過圖的 ETF 等族群外的代號，使用者 2026-09-23
    # 要求排行不要出現 ETF；2026-09-24 再要求只看 67 個族群（股期標的清單不算）。
    codes = tick_scan_codes()   # 2026-12-05：有逐筆的族群股＋XQ 細產業新增的（stock_groups.TICK_ADD_CODES）
    ranking = load_main_force_ranking(date, interval=interval, limit=limit, codes=codes)
    held_from = None
    if not trade_date and not ranking:
        # 沒指定日期、今天還沒有資料（休市日、午夜過後到開盤前、或交易日但沒開盤／停止交易）：沿用上一個交易日的最終排行，
        # tradeDate 回真正的資料日期，heldFrom 標示是替哪一天暫留的；今天一有資料就換回今天（使用者 2026-10-23：沒開盤就放最近交易日的資料，不再 08:45 清空）。
        previous = latest_trade_date_with_data(date, interval=interval)
        if previous:
            ranking = load_main_force_ranking(previous, interval=interval, limit=limit, codes=codes)
            held_from = date
            date = previous
    return {
        "status": "ok",
        "tradeDate": date,
        "heldFrom": held_from,
        "interval": interval,
        "count": len(ranking),
        "ranking": ranking,
        "source": "railway_sqlite_shioaji_ticks",
    }


@app.get("/api/hub/main-force/holder-timeline")
def get_holder_timeline(
    trade_date: str | None = Query(None),
    interval: str = Query("5m", pattern="^(1m|5m)$"),
) -> dict[str, Any]:
    """盤中大戶力每檔第一次進名單（累計大單淨量 ≥ ±500 張）的時間、那時的大戶力%、最高（最低）大戶力%、收盤還在不在。
    2026-10-13 使用者：盤中大戶力多／空只剩收盤那一刻的名單，早上進過名單、後來掉出去的要補回來。
    沒指定日期時跟排行一樣：今天還沒資料（午夜到開盤前）就給上一個交易日。"""
    date = trade_date
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    else:
        date = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    codes = tick_scan_codes()
    stocks = load_holder_timeline(date, interval=interval, codes=codes)
    held_from = None
    if not trade_date and not stocks:
        previous = latest_trade_date_with_data(date, interval=interval)
        if previous:
            stocks = load_holder_timeline(previous, interval=interval, codes=codes)
            held_from = date
            date = previous
    return {"status": "ok", "tradeDate": date, "heldFrom": held_from, "interval": interval, "count": len(stocks), "stocks": stocks}


@app.get("/api/hub/index/otc/status")
def get_otc_index_status() -> dict[str, Any]:
    """櫃買指數 Hub 狀態與最新 Quote。"""
    hub = get_otc_index_hub()
    return {
        "status": "ok",
        "data": hub.get_status(),
        "quote": hub.get_latest_quote(),
    }


@app.get("/api/hub/index/otc/bars")
def get_otc_index_bars(
    include_current: bool = Query(default=False, description="是否包含尚未收棒的目前 5 分 K"),
) -> dict[str, Any]:
    """櫃買指數今日正式 5 分 K。"""
    hub = get_otc_index_hub()
    bars = with_official_close(hub.get_bars_5m(include_current=include_current))   # 每天最後一根收在官方收盤（2027-01-01）
    return {
        "status": "ok",
        "code": OTC_INDEX_HUB_CODE,
        "name": OTC_INDEX_DISPLAY_NAME,
        "interval": "5m",
        "include_current": include_current,
        "bar_count": len(bars),
        "bars": bars,
        "hub": hub.get_status(),
    }


@app.get("/api/hub/index/otc/bars1m")
def get_otc_index_bars_1m(include_current: bool = Query(default=True)) -> dict[str, Any]:
    """櫃買指數今日正式 1 分 K。"""
    hub = get_otc_index_hub()
    bars = with_official_close(hub.get_bars_1m(include_current=include_current))
    return {
        "status": "ok",
        "code": OTC_INDEX_HUB_CODE,
        "name": OTC_INDEX_DISPLAY_NAME,
        "interval": "1m",
        "include_current": include_current,
        "bar_count": len(bars),
        "bars": bars,
        "hub": hub.get_status(),
    }


@app.get("/api/hub/index/otc/strength")
def get_otc_index_strength() -> dict[str, Any]:
    """櫃買盤勢：依5分K換算「站上/跌破20MA」與「站上/跌破今日第3根5K低點」兩個條件。

    兩個條件都成立（都站上）＝強多；都不成立（都跌破）＝強空；一個成立一個
    不成立＝個股震盪。第3根5K只比低點，不看高點（跟20MA一樣是單一門檻的
    上/下二分判斷，不是三段式的上/下/區間內）。

    20MA允許跨日計算（bootstrap_today已經改成回補近幾個交易日的歷史K棒，
    不用每天早上重新等今天自己累積20根、開盤後1小時40分才有第一個訊號）；
    但「今日第3根5K」語意上必須是今天自己的bar，不能被歷史K棒頂替，所以
    另外篩today_bars只給這個門檻用。
    """
    hub = get_otc_index_hub()
    bars = with_official_close(hub.get_bars_5m(include_current=True))   # 2027-01-01：收盤價、昨收用官方的，不是 13:30 以前最後一筆
    quote = hub.get_latest_quote()
    now = datetime.now(TW_TZ)
    today = now.strftime("%Y-%m-%d")
    today_bars = [b for b in bars if taipei_trade_date(int(b["ts"])) == today]
    held_from = None
    held_reason = None
    # 使用者 2026-09-25：過午夜不能變成「資料蒐集中」，上一個交易日收盤時的判斷要留到下一個交易日
    # 開盤前 15 分鐘（08:45），跟大戶力排行同一條規則（週末整天留）；沿用時價格用那天最後一根 5 分 K 的收盤。
    # 使用者 2026-10-23：沒開盤、或停止交易休息（颱風假等，日曆上是交易日但今天一根 5 分 K 都沒有）時，也不要顯示「資料蒐集中」，
    # 一樣放最近一個交易日的資料；今天一有第一根 5 分 K 就自動換回今天的。heldReason：before-open＝還沒到開盤，no-trading＝過了 08:45 今天還是沒有資料。
    if not today_bars and bars:
        last_day = taipei_trade_date(int(bars[-1]["ts"]))
        if last_day < today:
            held_reason = "before-open" if _should_hold_previous_ranking(now) else "no-trading"
            held_from, today = today, last_day
            today_bars = [b for b in bars if taipei_trade_date(int(b["ts"])) == today]
            quote = None
    if quote and otc_official_close(today) is not None:
        quote = None    # 今天的官方收盤公布了：用官方的（已經換進最後一根 K 棒），不再用收盤前後最後一筆報價
    # 櫃買指數今天的漲跌幅（盤中打 333 的「漲幅 ≥ 櫃買%」用）：昨收＝上一個交易日最後一根 5 分 K 的收盤。
    prev_bars = [b for b in bars if taipei_trade_date(int(b["ts"])) < today]
    prev_close = float(prev_bars[-1]["close"]) if prev_bars else None
    quote_close_early = quote.get("close") if quote else None
    early_price = float(quote_close_early) if quote_close_early else (float(today_bars[-1]["close"]) if today_bars else None)
    change_pct = round((early_price / prev_close - 1) * 100, 2) if (prev_close and early_price) else None
    if len(bars) < 20 or not today_bars:
        _kick_otc_index_bootstrap(hub)
        hub_status = hub.get_status()
        bootstrap_error = str(hub_status.get("bootstrap_error") or "").strip()
        return {
            "status": "ok",
            "ready": False,
            "prevClose": prev_close,
            "changePct": change_pct,
            "reason": (
                f"資料不足（5分K {len(bars)}/20 根、今日 {len(today_bars)} 根、"
                f"即時報價{'有' if quote else '無'}），歷史5分K補齊中"
                + (f"；補齊失敗：{bootstrap_error[:220]}" if bootstrap_error else "")
            ),
            "barCount": len(bars),
            "todayBarCount": len(today_bars),
            "hub": hub_status,
        }
    closes = [float(b["close"]) for b in bars[-20:]]
    ma20 = sum(closes) / len(closes)
    # 收盤後、或剛重啟還沒收到第一筆報價時，用今天最後一根 5 分 K 的收盤價；有即時報價就用報價。
    quote_close = quote.get("close") if quote else None
    price_source = "quote" if quote_close else "lastBar"
    price = float(quote_close) if quote_close else float(today_bars[-1]["close"])
    above_ma20 = price > ma20

    ref_bar = today_bars[2] if len(today_bars) > 2 else today_bars[0]
    ref_low = float(ref_bar["low"])
    above_ref_low = price > ref_low

    if above_ma20 and above_ref_low:
        label = "強多"
    elif not above_ma20 and not above_ref_low:
        label = "強空"
    else:
        label = "個股震盪"

    return {
        "status": "ok",
        "ready": True,
        "label": label,
        "price": price,
        "prevClose": prev_close,
        "changePct": round((price / prev_close - 1) * 100, 2) if prev_close else None,
        "ma20": round(ma20, 2),
        "aboveMa20": above_ma20,
        "refBarIndex": 3,
        "refLow": ref_low,
        "aboveRefLow": above_ref_low,
        "priceSource": price_source,
        "tradeDate": today,
        "heldFrom": held_from,  # 有值＝今天沒有 5 分 K（還沒到 08:45 開盤前、或沒開盤／停止交易），畫面上是 tradeDate 那天收盤時的判斷
        "heldReason": held_reason,
        "updatedAt": datetime.now(TW_TZ).isoformat(),
        "hub": hub.get_status(),
    }


@app.get("/api/hub/group-daily-changes")
def get_group_daily_changes_endpoint(days: int = Query(3, ge=1, le=10)) -> dict[str, Any]:
    """67 個族群最近幾個交易日的平均漲跌幅與名次（昨天、前天…），給盤中打 333 的 188 做多／199 做空
    名單與 ⚔️🔪 標記用；來源是官方日K，半小時快取。"""
    from group_daily_changes import get_group_daily_changes

    return get_group_daily_changes(days)


@app.get("/api/hub/stock-futures-board")
def get_stock_futures_board_endpoint() -> Any:
    """股票期貨價格板（2026-10-16 使用者：首頁「股票期貨排名(155)」照老師用股期價格算）：
    族群裡有股期的標的各取標準型近月的成交價／漲跌幅，加台指期近月；60 秒快取。
    2026-12-11 起全部用期交所 MIS（不碰永豐 Snapshot）；收盤後給白天盤收盤（session＝day-close）。"""
    from stock_futures_board import get_stock_futures_board

    try:
        return get_stock_futures_board()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "error": str(exc)[:300], "quotes": {}, "tx": None}, status_code=503)


@app.get("/api/hub/group-rank-checkpoints")
def get_group_rank_checkpoints_endpoint(date: str | None = Query(None, description="YYYY-MM-DD，不給＝今天")) -> Any:
    """67 族今天每半小時的族群名次（09:05、09:30、10:00…）：老師族群明細最下面「今天23-3-11-24」那排，
    馬火多(30) 只收最近一次沒有往下掉的族群。用資料庫已存的每檔 5 分 K 算，60 秒快取。"""
    from group_rank_checkpoints import get_group_rank_checkpoints

    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            return JSONResponse({"status": "error", "error": "date 必須是 YYYY-MM-DD"}, status_code=422)
    return get_group_rank_checkpoints(date)


@app.get("/api/hub/group-quotes")
def get_group_quotes_endpoint(codes: str = Query("", description="代號，逗號分隔（最多 600 檔）")) -> Any:
    """證交所即時報價代抓（2026-10-06 使用者：tw-groups 首頁報價在使用者那邊一直抓不到，醞釀／發動、刀劍空全空）。
    tw-groups worker 自己向證交所抓失敗時改問這裡：每檔 price／prevClose／change／changePercent／open／
    limitUp／limitDown／volume／name，加上報價日期時間與沒抓到的檔數；同一批代號 10 秒內共用一份。"""
    try:
        payload = group_quotes_payload(codes)
        try:   # 逐筆成交比證交所那份即時：有比較新的就蓋上去，Shioaji 沒連上就維持證交所那份
            ticks = get_quote_service().get_stock_quotes(list(payload.get("quotes") or {}))
        except Exception:  # noqa: BLE001
            ticks = None
        return overlay_realtime_ticks(payload, ticks)
    except ValueError as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=400)
    except Exception as error:  # noqa: BLE001
        return JSONResponse({"status": "error", "error": f"證交所報價抓不到：{error}"}, status_code=502)


@app.get("/api/hub/quote-book")
def get_quote_book_endpoint(code: str = Query("", description="股票代號（一檔）")) -> Any:
    """證交所五檔代抓（2026-12-17 使用者：看盤版面 2355 五檔整片「—」）。tw-groups worker 向證交所要五檔被擋
    （520／525、不回）時改問這裡；格式跟 worker 的 /api/quote-book 一樣，同一檔 3 秒共用、問不到 2 分鐘內給上一份（見 quote_book.py）。"""
    try:
        return quote_book_payload(code)
    except ValueError as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=400)
    except Exception as error:  # noqa: BLE001
        return JSONResponse({"status": "error", "error": str(error)}, status_code=502)


PREOPEN_MIN_TICKS = 30  # 盤前試撮逐筆至少要有這麼多檔，才提前解除「暫留昨收」（Shioaji 沒連上、還沒有試撮就維持原樣到 08:45）


def release_hold_for_preopen(result: dict[str, Any], now: datetime | None = None, ticks_fn: Callable[[list[str]], Any] | None = None,
                             mis_fn: Callable[[list[str]], Any] | None = None) -> dict[str, Any]:
    """盤前撮合（2026-10-22 使用者）：交易日 08:30～09:00、試撮逐筆已經有一批時，把 held 改成 False（並標 preopen=True），
    tw-groups 首頁就不再用昨收取代報價，改用 group-quotes 蓋上去的試撮價，各名單從盤前撮合就開始算；
    試撮資料不夠（沒登入／還沒開始）就維持 held（08:45 前照舊顯示昨收）。"""
    now = now or datetime.now(TW_TZ)
    if not result.get("held") or not result.get("tradingDay", True) or not _preopen_window(now):
        return result
    codes = list((result.get("stocks") or {}).keys())
    if not codes:
        return result
    try:
        ticks = (ticks_fn or (lambda c: get_quote_service().get_stock_quotes(c)))(codes)
    except Exception:  # noqa: BLE001
        ticks = None
    source = "shioaji"
    if count_preopen_ticks(ticks, now) < PREOPEN_MIN_TICKS:
        # 2026-11-23 使用者：08:30 開始撮合首頁卻停在昨收到 08:45——那天永豐試撮逐筆只有 2 檔。改看證交所的試撮價（委買委賣）夠不夠
        try:
            mis = (mis_fn or (lambda c: group_quotes_payload(",".join(c))))(codes)
        except Exception:  # noqa: BLE001
            return result
        if count_mis_preopen((mis or {}).get("quotes"), now) < PREOPEN_MIN_TICKS:
            return result
        source = "mis"
    return {**result, "held": False, "preopen": True, "preopenSource": source,
            "preopenFrom": f"{PREOPEN_FROM_MINUTE // 60:02d}:{PREOPEN_FROM_MINUTE % 60:02d}"}


@app.get("/api/hub/session-close")
def get_session_close_endpoint() -> dict[str, Any]:
    """休市日（週末、假日）與交易日 08:45 前，tw-groups 首頁／盤中333 等即時行情改顯示上一個交易日收盤用：
    回現在該不該暫留（held）、要顯示的那個交易日（session），以及族群成員那天的日K收盤／漲跌／成交量／
    漲跌停旗標。使用者 2026-10-04：週末 TWSE 測試盤會回假價，不能再拿即時報價。快取 5 分鐘。
    2026-10-22 起：08:30～09:00（11/02 起，原本 08:40）盤前試撮資料夠多時不暫留（held=False、preopen=True），改用試撮價算。"""
    from session_close import get_session_close

    return release_hold_for_preopen(get_session_close())


@app.get("/api/hub/official-close")
def get_official_close_endpoint() -> dict[str, Any]:
    """最新一個交易日的官方收盤價（全市場，{代號: 收盤}）：tw-groups 收盤後的報價拿來換掉「沒成交、用委買委賣中間價推估」的價格
    （2026-12-22 使用者）。只讀日K資料表，快取 1 分鐘。"""
    from session_close import get_official_close

    return get_official_close()


@app.get("/api/hub/day-closes")
def get_day_closes_endpoint(dates: str = Query(..., max_length=80)) -> dict[str, Any]:
    """指定幾天的全市場收盤（還原價）和總量，給選股頁「排行圖表」算週漲跌、上榜後漲跌（2027-01-02）。
    ?dates=last,2026-12-31,2026-12-24（最多 6 天；last＝最新一個收盤日）。只讀日K表，不會向永豐要資料。"""
    from session_close import get_day_closes

    days = [d for d in (x.strip() for x in dates.split(",")) if d == "last" or re.fullmatch(r"20\d\d-\d\d-\d\d", d)]
    if not days:
        raise HTTPException(status_code=422, detail="dates 要像 2026-12-31,2026-12-24")
    return get_day_closes(days)


@app.get("/api/hub/brew-launch")
def get_brew_launch_endpoint(codes: str | None = Query(None, description="只回這些代號（逗號分隔），查特定個股用")) -> dict[str, Any]:
    """醞釀／發動選股（67 個族群成員）：每檔的近 10 日箱頂／箱底、六條均線與均線分數、給前端用即時價
    重算均線的部分和、5 日均量、發行張數，以及上一個交易日收盤是否符合「醞釀」；「發動」要用即時價量，
    由前端判斷。來源是官方日K＋市值，半小時快取。"""
    from brew_launch import get_brew_launch

    payload = get_brew_launch()
    if codes:
        wanted = {code.strip().upper() for code in codes.split(",") if code.strip()}
        payload = dict(payload, stocks={code: info for code, info in payload["stocks"].items() if code in wanted})
    return payload


@app.get("/api/hub/brew-launch/history")
def get_brew_launch_history(days: int = Query(10, ge=1, le=60), date: str | None = Query(None)) -> dict[str, Any]:
    """醞釀／發動每日保存：每個交易日的醞釀名單快照＋盤中第一次發動的紀錄（時間、價格、分數、周轉）。
    使用者 2026-09-25：訊號要永久保存，不能明天就不見。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return {**brew_launch_history(days=days, date=date), "scan": brew_launch_scan_status()}


@app.post("/api/hub/brew-launch/purge-false-relaunches")
def post_brew_launch_purge_false_relaunches(date: str | None = Query(None), dry_run: bool = Query(True)) -> dict[str, Any]:
    """刪掉當天確定是假的發動紀錄：兩筆之間 1 分K 從沒跌回箱頂以下、分數也沒掉下門檻的「重新發動」；
    收盤後再加上 13:26 以後收盤試撮時段記到、但收盤那一盤沒成交或收盤價不是發動的。
    預設 dry_run=true 只回報會刪哪些；確認後帶 dry_run=false 才真的刪。"""
    return brew_launch_purge_false_relaunches(trade_date=date, dry_run=dry_run)


@app.post("/api/hub/watchlist/load")
def post_watchlist_load(body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    """自選股（2026-10-05 使用者）：用同步碼讀清單；沒存過回空清單（版本 0）。同步碼放在內容裡，不放網址。"""
    try:
        return watchlist_load(body.get("key"), body.get("have"))
    except WatchlistError as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=400)


@app.post("/api/hub/watchlist/save")
def post_watchlist_save(body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    """自選股存檔：body＝{key, data, baseVersion}。別台電腦已經先存過（版本不同）回 409＋最新的一份，不會互相蓋掉。"""
    try:
        result = watchlist_save(body.get("key"), body.get("data"), body.get("baseVersion"))
    except WatchlistError as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=400)
    return JSONResponse(result, status_code=409) if result["status"] == "conflict" else result


@app.post("/api/hub/watchlist/pair")
def post_watchlist_pair(body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    """已經有清單的那台要 6 個數字（10 分鐘內有效），給手機、iPad、另一台電腦打。"""
    try:
        return watchlist_pair_create(body.get("key"))
    except PairBusy as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=429)
    except WatchlistError as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=400)


@app.post("/api/hub/watchlist/join")
def post_watchlist_join(body: dict[str, Any] = Body(default_factory=dict)) -> Any:
    """新的那台打 6 個數字：回同一個同步碼，之後就自動同步。打錯太多次先不收（429）。"""
    try:
        return watchlist_pair_join(body.get("code"))
    except PairBusy as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=429)
    except WatchlistError as error:
        return JSONResponse({"status": "error", "error": str(error)}, status_code=400)


@app.post("/api/hub/brew-launch/backfill-holder-force")
def post_brew_launch_backfill_holder_force(
    date: str | None = Query(None),
    days: int = Query(10, ge=1, le=60),
) -> dict[str, Any]:
    """手動觸發：幫發動永久紀錄裡還沒有盤中大戶力（strengthPct 等欄位是 None）的舊列，
    用當時存的 trade_date 重新查一次主力排行補回去。給 date 就只補那天，不給就補最近
    days 天內有發動紀錄的日子。冪等，可以重複觸發。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return {"status": "ok", **brew_launch_backfill_holder_force([date] if date else None, limit_dates=days)}


@app.get("/api/hub/chips/daily")
def get_chips_daily(date: str | None = Query(None)) -> dict[str, Any]:
    """盤後籌碼排行（第一步）：67 個族群股票那一天的主力大單淨額、三大法人買賣超（張）、連續天數、收盤與漲跌幅。
    date 沒給就是最新有法人資料的交易日。使用者 2026-09-25：盤後籌碼排行先做。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return chips_daily_payload(date)


@app.get("/api/hub/inst-rank")
def get_inst_rank(date: str | None = Query(None)) -> dict[str, Any]:
    """研究室「外資買賣超」「投信買賣超」：一天全市場（上市＋上櫃）一般股票的外資、投信買賣超（張）＋收盤、漲跌幅、連買連賣天數、近 5 日累計。
    date 沒給就是最新有法人資料的交易日；dates 是日期選單（帶各日已有哪些市場）。排序與篩選（上市／上櫃、外資投信同買同賣）由前端做。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return inst_rank_payload(date)


@app.get("/api/hub/trust-big")
def get_trust_big(top: int = Query(20, ge=5, le=50), date: str | None = Query(None)) -> dict[str, Any]:
    """首頁「大戶＋投信同買／同賣」（2026-11-22 使用者：大戶跟投信同時買超的前二十大，買超／賣超切換）：
    大戶＝老師版大戶（同秒併單 ≥7 張）那天淨額，投信＝三大法人買賣超；兩邊同方向的照合計金額排。date 沒給就是最新有法人＋大戶資料的交易日。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return trust_big_payload(date, top)


@app.get("/api/hub/turnover-rank")
def get_turnover_rank(top: int = Query(20, ge=1, le=50)) -> dict[str, Any]:
    """首頁「週轉率高」（2026-11-19 使用者：強中強下面，每天前 20 檔，當沖最愛）：今天成交量 ÷ 已發行股數。
    盤中用證交所即時報價（3 分鐘更新），抓不到或還沒開盤就用最近一個交易日的官方日K。"""
    return turnover_rank_payload(top)


@app.get("/api/hub/turnover-watch")
def get_turnover_watch(codes: str | None = Query(None, max_length=4000), scope: str = Query("mine", pattern="^(mine|market)$")) -> dict[str, Any]:
    """首頁「週轉率觀察」（2026-11-21 使用者）：指定股票（逗號分隔，最多 400 檔）的即時週轉率、成交值，
    有沒有股期／小型股期，最近一天的現股當沖占比；照週轉率排，另附成交最熱絡（hot）、當沖占比最高（dtTop）。
    scope=market：不看名單，全市場週轉率前 50 名，hot／dtTop 也從全市場挑（「全市場／我的名單」切換）。"""
    if scope == "market":
        return turnover_watch_market_payload()
    if not codes or len(codes.strip()) < 4:
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="我的名單模式要給 codes")
    return turnover_watch_payload(codes.split(","))


@app.get("/api/hub/industry-index")
def get_industry_index(date: str | None = Query(None)) -> dict[str, Any]:
    """細產業指數（2026-12-03 使用者：細產業要有指數點數＋K 線）：每個細產業（ind:／node:／sub: 開頭，跟 tw-groups 細產業面板同一份分類）
    最近兩天的收盤點數與成交值；市值加權、還原價算漲跌、第一次算的那天＝1000 點。官方日K進來後背景重算（約幾秒）。
    2026-12-27：多 xq:（XQ 細產業指標，等權）、grp:（網站自己的族群）、20 日均成交值；date＝看哪一個交易日，沒有那天回空的。
    2026-12-30：多 cap:（同一批細產業指標的市值加權版，100 點起算，成分股用網站自己整理的名單）。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    from industry_index import summary_payload

    return summary_payload(date or None)


@app.get("/api/hub/industry-index/bars")
def get_industry_index_bars(key: str = Query(..., pattern="^(ind|node|sub|xq|cap|grp):[0-9A-Z:]{2,30}$"),
                            limit: int = Query(260, ge=1, le=2000)) -> dict[str, Any]:
    """一個族群指數的日K（格式跟個股日K一樣，舊到新）＋成分股股本（張；前端盤中用即時報價接今天那根；xq: 是等權，每檔都給 1）。"""
    from industry_index import bars_payload

    return bars_payload(key, limit)


@app.get("/api/hub/industry-index/status")
def get_industry_index_status() -> dict[str, Any]:
    from industry_index import status as industry_index_status

    return {"status": "ok", **industry_index_status()}


@app.get("/api/hub/margin-maintenance")
def get_margin_maintenance(days: int = Query(20, ge=2, le=120)) -> dict[str, Any]:
    """大盤融資維持率（2026-11-21 使用者：首頁融資那塊最上面，每天更新）：上市所有融資股票市值 ÷ 融資借款；
    最新一天、比前一天差多少、最近幾天走勢（新到舊）；130% 是追繳線。"""
    return margin_maintenance_payload(days)


@app.get("/api/hub/margin-maintenance/status")
def get_margin_maintenance_status() -> dict[str, Any]:
    return {"status": "ok", **margin_maintenance_status()}


@app.get("/api/hub/stock-futures-rank")
def get_stock_futures_rank(top: int = Query(30, ge=5, le=100)) -> dict[str, Any]:
    """股票期貨成交量排行（2026-11-22 使用者：股票期貨成交量大的前 30 名）：期交所每日行情，契約為單位（一般、小型分開），
    成交量＝全部月份、前一晚盤後＋當天一般時段；附未平倉、近月收盤與漲跌幅、前一個交易日的量與名次。"""
    return stock_futures_payload(top)


@app.get("/api/hub/stock-futures-volumes")
def get_stock_futures_volumes() -> dict[str, Any]:
    """每個股期近月、日盤的官方成交量（最新一個交易日，13:50 以後公布）：自選股、看盤版面收盤後的「總量」用（2027-01-02）。只讀資料庫。"""
    from stock_futures_rank import near_volumes

    return near_volumes()


@app.get("/api/hub/stock-futures-live")
def get_stock_futures_live() -> dict[str, Any]:
    """股期近月即時報價（2026-11-23 使用者：盤前撮合了，期貨那欄也沒動）：期交所 MIS 一次抓全部股期，15 秒快取。"""
    from stock_futures_rank import live_payload

    return live_payload()


@app.get("/api/hub/stock-futures-rank/status")
def get_stock_futures_status() -> dict[str, Any]:
    return {"status": "ok", **stock_futures_status()}


@app.post("/api/hub/stock-futures-rank/collect")
def post_stock_futures_collect() -> dict[str, Any]:
    return {"status": "ok", "result": run_stock_futures_collect()}


@app.get("/api/hub/daytrade-rank")
def get_daytrade_rank(top: int = Query(20, ge=1, le=50), date: str | None = Query(None)) -> dict[str, Any]:
    """首頁「現股當沖」（2026-11-19 使用者：照券商 App 現股當沖個股排行榜）：最近一個收盤日當沖成交張數前幾名＋當沖占比%。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return daytrade_rank_payload(top, date)


@app.get("/api/hub/daytrade/status")
def get_daytrade_status() -> dict[str, Any]:
    return {"status": "ok", **daytrade_collector_status()}


@app.post("/api/hub/daytrade/collect")
def post_daytrade_collect() -> dict[str, Any]:
    """立刻抓一次（tw-groups 的排程工作流程把上櫃現股當沖推到鏡像後會戳這裡）。"""
    return {"status": "ok", "result": run_daytrade_collect()}


@app.get("/api/hub/stock-models")
def get_stock_models(date: str | None = Query(None)) -> dict[str, Any]:
    """選股模型（十個）：今天入選的股票＋近一年回測（2026-11-26 使用者）。收盤後背景算好存起來，這裡只讀快取。
    date（YYYY-MM-DD）＝只要前一、兩個交易日選到的股票；不是那幾天回 status none。"""
    from stock_models import day_picks

    if date is not None:
        try:
            date = datetime.strptime(date, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    payload = day_picks(date)
    return payload or {"status": "pending", "reason": "第一次計算中（要先回補一年的法人、融資、當沖、營收），約半小時後再看"}


@app.get("/api/hub/stock-models/tuning")
def get_stock_models_tuning() -> dict[str, Any]:
    """只看籌碼的五個模型：各種調整前後的回測比較（2026-11-27 使用者：調只看籌碼那幾個模型的條件）。收盤後跟模型一起算好存起來。"""
    from stock_models import cached as stock_models_cached

    payload = stock_models_cached("tuning")
    return payload or {"status": "pending", "reason": "還沒算好（收盤後跟選股模型一起算），晚點再看"}


@app.get("/api/hub/pick-lists")
def get_pick_lists() -> dict[str, Any]:
    """每日名單：做多／做空各最多 5 檔＋大盤燈號＋近一年回測＋實盤成績（2026-12-04 使用者）。收盤後跟選股模型一起算好存起來，這裡只讀快取。"""
    from stock_models import cached as stock_models_cached

    # 2026-12-04 使用者：要加 13:10 的尾盤預告名單。預告另外存一張表（pick_list_preview），回應的時候才接上來，放在 preview；
    # 名單還沒算好也照樣帶（第一天上線、或正式名單出不來的時候，預告是唯一看得到的）。
    from pick_list_preview import attach as attach_pick_list_preview

    payload = stock_models_cached("pickLists")
    if not payload:
        return attach_pick_list_preview({"status": "pending", "reason": "還沒算好（收盤後跟選股模型一起算），晚點再看"})
    # 2026-12-04 使用者：注意股、處置股要在名單上標出來，做空名單要標能不能現股當沖。
    # 這些標示回應的時候才查（公告晚上才進來、當沖資格是券商連線上的資料），放在 flags；名單本身（上面那份快取）不動。
    from pick_list_flags import attach as attach_pick_list_flags

    return attach_pick_list_preview(attach_pick_list_flags(payload))


@app.get("/api/hub/pick-lists/preview/status")
def get_pick_list_preview_status() -> dict[str, Any]:
    """13:10 尾盤預告的排程狀態和最新一份預告的摘要（查「今天為什麼沒有預告」用）。"""
    from pick_list_preview import status as pick_list_preview_status

    return {"status": "ok", **pick_list_preview_status()}


@app.post("/api/hub/pick-lists/preview/run")
def post_pick_list_preview_run(dry: int = Query(1), day: str | None = Query(None), scale: float | None = Query(None, gt=0, le=5)) -> dict[str, Any]:
    """立刻算一次尾盤預告。預設 dry=1：只算不存，把整份結果回來看（收盤後可以用 day＝那一天、scale=1 拿收盤報價試跑，對照正式名單）。
    dry=0＝存成今天的預告（盤中 13:10 那次沒算成時補算用；只能存今天的，而且只在 13:10～13:25 之間）。"""
    from pick_list_preview import VOLUME_SCALE, run_preview

    if day:
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException

            raise HTTPException(status_code=422, detail="day 必須是 YYYY-MM-DD") from exc
    return {"status": "ok", "result": run_preview(day=day or None, scale=VOLUME_SCALE if scale is None else scale, store=not dry)}


@app.get("/api/hub/stock-models/status")
def get_stock_models_status() -> dict[str, Any]:
    from stock_models import status as stock_models_status

    return stock_models_status()


@app.post("/api/hub/stock-models/run")
def post_stock_models_run(force: bool = Query(False)) -> dict[str, Any]:
    """背景重跑一次（回補＋重算）。"""
    import threading as _threading

    from stock_models import run_once as stock_models_run

    _threading.Thread(target=lambda: stock_models_run(force=force), name="stock-models-run", daemon=True).start()
    return {"status": "started"}


@app.get("/api/hub/chips/status")
def get_chips_status() -> dict[str, Any]:
    return {"status": "ok", **chips_collector_status()}


@app.post("/api/hub/chips/collect")
def post_chips_collect() -> dict[str, Any]:
    """立刻抓一次（tw-groups 的排程工作流程把上櫃資料推到鏡像後會戳這裡）。"""
    return {"status": "ok", "result": run_chips_collect()}


@app.get("/api/hub/swing-report")
def get_swing_report(date: str | None = Query(None)) -> dict[str, Any]:
    """波段日報（第一階段）：今日摘要、產業觀察、籌碼面／技術面／均線轉強精選，每檔附防守價與風險；
    date 沒給就是最新一份，可回看近 10 個交易日（2026-09-26 使用者：照波段精選日報做）。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return swing_report_payload(date)


@app.get("/api/hub/margin-balance/status")
def get_margin_balance_status() -> dict[str, Any]:
    """個股融資餘額收集狀態（證交所直抓、櫃買走 tw-groups 鏡像）：最近幾天有資料的日期、上一輪結果。"""
    from margin_balance import collector_status as margin_balance_status

    return {"status": "ok", **margin_balance_status()}


@app.get("/api/hub/margin-history")
def get_margin_history(code: str = Query(..., min_length=1, max_length=12, pattern=r"^[0-9A-Za-z]+$"), days: int = Query(60, ge=1, le=260)) -> dict[str, Any]:
    """單檔融資餘額每日序列（K線圖日線／分K 的融資副圖：每天增減、餘額、使用率；2026-10-23 使用者）。證交所／櫃買每天晚上才公布，歷史只有收集器補到的那幾十天。"""
    from margin_balance import series as margin_balance_series

    rows = margin_balance_series(code, days)
    return {"status": "ok" if rows else "empty", "code": code.upper(), "days": days, "rows": rows,
            **({} if rows else {"reason": "本站還沒有這檔的融資餘額紀錄（只有上市櫃普通股有，歷史約一個月）"})}


@app.post("/api/hub/margin-balance/collect")
def post_margin_balance_collect() -> dict[str, Any]:
    """手動跑一輪個股融資餘額收集（櫃買鏡像工作流程推完會戳這裡）；冪等。"""
    from margin_balance import run_collect as run_margin_balance_collect

    return {"status": "ok", "result": run_margin_balance_collect()}


@app.get("/api/hub/margin-line")
def get_margin_line(code: str = Query(..., min_length=1, max_length=12, pattern=r"^[0-9A-Za-z]+$"), date: str | None = Query(None)) -> dict[str, Any]:
    """單檔斷頭價 A／B（K線圖日線畫線、5 分K 離線近才畫；2026-10-23 使用者）。算法同 /api/hub/margin-call。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    from margin_call_lines import single as margin_line_single

    return margin_line_single(code, date)


@app.get("/api/hub/patterns")
def get_patterns(date: str | None = Query(None), codes: str | None = Query(None)) -> dict[str, Any]:
    """形態選股（2026-10-23 使用者：VCP 收斂、C 不破 A 的低、W 底、頭肩底）：全部族群股符合形態的候選＋觸發價（頸線／樞紐）、停損、目標價；
    state＝candidate（等突破）／breakout（最近 3 根內剛突破）。日K算的，收盤後才變；盤中突破由前端用即時價判斷。"""
    from fastapi import HTTPException

    from chart_patterns import payload as patterns_payload

    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    split = lambda text: [x.strip() for x in str(text or "").replace("，", ",").split(",") if x.strip()]  # noqa: E731
    return patterns_payload(date, split(codes) or None)


@app.get("/api/hub/kbar-dojo/quiz")
def get_kbar_dojo_quiz(n: int = Query(10, ge=1, le=20), seed: int | None = Query(None)) -> dict[str, Any]:
    """K 棒型態道場：出 n 題（五個型態平均、同一檔不重複），每題＝型態最後一根以前的日K＋後 10 根（跑圖用）＋框起來的位置。
    案例池第一次要背景建（status＝building，前端過幾秒再問）。"""
    from kbar_dojo import quiz

    return quiz(n, seed)


@app.get("/api/hub/kbar-dojo/lessons")
def get_kbar_dojo_lessons() -> dict[str, Any]:
    """K 棒型態道場：上課用的五個真實案例（每個型態一個）。"""
    from kbar_dojo import lessons

    return lessons()


@app.get("/api/hub/margin-call")
def get_margin_call(date: str | None = Query(None), groups: str | None = Query(None), codes: str | None = Query(None), limit: int = Query(60, ge=1, le=1000)) -> dict[str, Any]:
    """融資斷頭線（2026-10-23 使用者貼老師 10/22「斷頭線就在腳下」）：A＝近 20 個交易日盤中最高 × 0.78（上櫃 × 0.65），B＝月高那天的 5 日均價 × 0.78（上櫃 × 0.65）；
    名單照 B 離今收的距離排，已破（今收低於斷頭價）在最前面。groups＝族群名逗號分隔（沒給＝被動元件、記憶體、矽晶圓；all＝全部族群），codes＝額外代號。"""
    from fastapi import HTTPException

    from margin_call_lines import payload as margin_call_payload

    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    split = lambda text: [x.strip() for x in str(text or "").replace("，", ",").replace("、", ",").split(",") if x.strip()]  # noqa: E731
    return margin_call_payload(date, split(groups) or None, split(codes) or None, limit)


@app.post("/api/hub/swing-report/refresh")
def post_swing_report_refresh(rebuild_days: int = Query(0, ge=0, le=15)) -> dict[str, Any]:
    """立刻重算最新一天（並補齊近幾天沒存的）。rebuild_days＞0＝近幾個交易日已存的也一起重算（改規則後用）。"""
    return {"status": "ok", "result": run_swing_report(rebuild_days=rebuild_days)}


@app.get("/api/hub/fundamentals/status")
def get_fundamentals_status() -> dict[str, Any]:
    return {"status": "ok", **fundamentals_status()}


@app.post("/api/hub/fundamentals/collect")
def post_fundamentals_collect(force: int = Query(0)) -> dict[str, Any]:
    """立刻抓一次本益比、月營收、股本、集保週資料（排程主機推完鏡像會戳這裡），抓完重算波段日報；force=1 本益比與集保都重抓。"""
    return {"status": "ok", "result": run_fundamentals_collect(force=bool(force))}


@app.get("/api/hub/etf/status")
def get_etf_status() -> dict[str, Any]:
    return {"status": "ok", **etf_status()}


@app.post("/api/hub/etf/collect")
def post_etf_collect(days: int = Query(15, ge=1, le=60)) -> dict[str, Any]:
    """立刻從鏡像拉主動式 ETF 五檔的持股（排程主機晚上推完會戳這裡），有新的就重算下午報；
    days＝看鏡像最近幾個資料日（2026-10-10 持股雷達要更長的歷史，回補時放大到 60）。"""
    return {"status": "ok", "result": run_etf_collect(limit=days)}


@app.get("/api/hub/heilong")
def get_heilong(
    score: int = Query(10), k: str = Query("black"), lo: float = Query(-10.0, alias="min"), hi: float = Query(3.0, alias="max"),
    week: float | None = Query(None), gavg: float | None = Query(None), hits: int | None = Query(None), val: float | None = Query(None),
    exdispo: int = Query(1), cap: int = Query(0), sort: str = Query("score"), tp: float = Query(3.0), mine: str = Query("both"),
    days: int = Query(10), amt: float = Query(50.0), algo: str = Query("site"),
    bmin: float | None = Query(None), bmax: float | None = Query(None), exattn: int = Query(0), exout: int = Query(0),
    pmin: float | None = Query(None), pmax: float | None = Query(None), vmin: int | None = Query(None), fut: int = Query(0),
    scope: str = Query("groups"), fee: float = Query(0.0),
) -> dict[str, Any]:
    """黑龍回測：照參數（均線分數、K棒、漲跌幅、週籌碼、族群平均分、近 20 日漲逾 8% 次數、5 日均成交值、排除處置、每天最多幾檔；
    2026-10-04 加月季乖離、排除注意股、排除剛出關、收盤價範圍、當天成交量、只看有股期、範圍族群表內／全市場、費用）
    挑每天的名單，用 D+1 開高低收算各種出場方式的績效、累積曲線、爆發力，附今日名單與每日明細（2026-09-28 使用者：照創高黑龍績效分析做）。"""
    from fastapi import HTTPException

    try:
        return heilong_backtest_payload({
            "score": score, "k": k, "min": lo, "max": hi, "week": week, "gavg": gavg, "hits": hits, "val": val,
            "exdispo": exdispo, "cap": cap, "sort": sort, "tp": tp, "mine": mine, "days": days, "amt": amt, "algo": algo,
            "bmin": bmin, "bmax": bmax, "exattn": exattn, "exout": exout, "pmin": pmin, "pmax": pmax, "vmin": vmin, "fut": fut,
            "scope": scope, "fee": fee,
        })
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/hub/bars-history/status")
def get_bars_history_status() -> dict[str, Any]:
    """日K補到三年的進度（上市逐日、上櫃鏡像、還原事件）與目前涵蓋範圍。older＝更早的日K（2021 年起，只給選股頁條件的週線、月線用）補到哪裡。"""
    import old_chips
    import older_bars

    return {"status": "ok", **bars_history_status(), "coverage": bars_history_coverage(), "older": older_bars.status(), "oldChips": old_chips.status()}


@app.post("/api/hub/bars-history/run")
def post_bars_history_run() -> dict[str, Any]:
    """立刻補一輪（背景跑，馬上回狀態）；tw-groups 的上櫃日K鏡像推完會戳這裡。"""
    return run_bars_history()


@app.get("/api/hub/price-adjust/events")
def get_price_adjust_events(limit: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
    """分割減資還原事件（最新的在前）：來源 twse／tpex 官方表、tpex-quote 櫃買行情反推、inferred 日K推測。"""
    return {"status": "ok", "events": list_price_adjust_events(limit)}


@app.get("/api/hub/trend-high")
def get_trend_high() -> dict[str, Any]:
    """熱門趨勢概念股（2026-11-14 使用者：照券商 App「動能選股 → 熱門趨勢概念股」做機器人代碼）：最新一天收盤離 240 日最高收盤
    12% 以內的股票，每檔帶 240 日最高收盤、240 日漲幅（還原股價），以及下一個交易日盤中用即時價重算要的 hi239／b239。"""
    from trend_high import payload as trend_high_payload

    return trend_high_payload()


@app.get("/api/hub/momentum-rank")
def get_momentum_rank(top: float = Query(5)) -> dict[str, Any]:
    """動能排行（2026-11-14 使用者：照券商 App「動能選股 → 動能排行」做機器人代碼）：收盤創 240 日新高、本週／本月／本季／今年以來
    漲幅都在全市場前 top%（預設 5%）的股票；另回「差一個」（三個在前 top%）的名單。"""
    from fastapi import HTTPException

    from momentum_rank import payload as momentum_payload

    try:
        return momentum_payload(top)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/hub/momentum-pulse")
def get_momentum_pulse() -> dict[str, Any]:
    """日動能／週動能／法人動能（2026-11-14 使用者：照券商 App「動能節奏測驗」，用我們自己的規則）：動能＝1.4×(收盤÷8 日指數平均線−1)×100，
    強勢 ≥ +6、弱勢 ≤ −6 照成交金額排；另回每檔到最新一天的 EMA／上榜天數狀態（rows＋cols），網頁盤中拿即時價重算。法人動能四張名單。"""
    from momentum_pulse import payload as momentum_pulse_payload

    return momentum_pulse_payload()


@app.get("/api/hub/picker")
def get_picker(request: Request) -> dict[str, Any]:
    """創高黑選股（2026-10-04 使用者：照老師 App「創高黑」做）：view＝today（模擬帳戶、今天要做）／picks（選股漏斗、每週名單、
    每日新進、條件池）／perf（實績：各種出場方式）／rules；其餘查詢參數是模組參數（見 heilong_picker.DEFAULTS），
    date＝看哪一天、week＝每週名單看第幾週、lists＝使用者改過的名單『週一:代號,代號;…』、stars＝設成優先的代號。"""
    from fastapi import HTTPException

    query = dict(request.query_params)
    view = query.pop("view", "today")
    day = query.pop("date", None)
    week = query.pop("week", None)
    lists = query.pop("lists", None)
    stars = query.pop("stars", None)
    try:
        return picker_payload(view, query, day=day, week=int(week) if week not in (None, "") else None, lists=lists, stars=stars)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/hub/chip-radar")
def get_chip_radar(week: str | None = Query(None)) -> dict[str, Any]:
    """籌碼暴增雷達（2026-10-04 使用者：照老師 zhuang.tw/radar 做）：集保週資料的大戶增減，本週買超／賣超榜（最近 8 週）、
    上榜累積榜、族群排名、連續增排行、熱門股。week＝看哪一週（集保結算日 YYYY-MM-DD），不給＝最新一週。"""
    from fastapi import HTTPException

    try:
        return chip_radar_payload(week or None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/hub/chip-radar/latest")
def get_chip_radar_latest() -> dict[str, Any]:
    """最新一週每檔的籌碼%（2026-10-15 使用者：首頁族群成分股視窗加「本週籌碼%」）：{代號: [籌碼%, 連續同方向週數（負＝連減）, 買超榜名次]}。"""
    return chip_radar_latest()


@app.get("/api/hub/chip-radar/weekly")
def get_chip_weekly(week: str | None = Query(None)) -> dict[str, Any]:
    """籌碼週報（2026-10-10 使用者：照老師雷達頁的「籌碼週報・可回看 4 週」做）：本週摘要、上週榜對帳、族群排名、
    整族一起動、單獨上榜、賣超。week＝集保結算日 YYYY-MM-DD，不給＝最新一週；weeks 回最近 4 週可以切。"""
    from fastapi import HTTPException

    try:
        return chip_weekly_report(week or None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _ma_date(date: str | None) -> str | None:
    from fastapi import HTTPException

    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return date or None


@app.get("/api/hub/ma-rank")
def get_ma_rank(date: str | None = Query(None), teacher: bool = Query(False)) -> dict[str, Any]:
    """均線分數排行（2026-10-10 使用者：照老師 zhuang.tw/ma 做）：個股分數前 60（昨天名次、連續上榜）＋族群分數前十大。
    date＝選股日期 YYYY-MM-DD，不給＝最新一天；dates 回最近 20 個交易日可以切。"""
    from fastapi import HTTPException

    try:
        return ma_rank_payload(_ma_date(date), teacher=teacher)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/ma-rank/strength")
def get_ma_rank_strength(side: str = Query("strong"), date: str | None = Query(None)) -> dict[str, Any]:
    """今日強勢股／弱勢股（2026-10-12 使用者）：族群分數前十大（弱勢＝倒數十名）裡，均線分數 ≥12（弱勢 ≤3）的股票。"""
    from fastapi import HTTPException

    from ma_rank import strength

    try:
        return strength(side, _ma_date(date))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/ma-rank/hits")
def get_ma_rank_hits(days: int = Query(20), top: int = Query(10), show: int = Query(20), date: str | None = Query(None), teacher: bool = Query(False)) -> dict[str, Any]:
    """前十名常客：近 days 個交易日（10／20／40／60），每天取前 top 名（5／10／20／30，同分並列全部算），列 show 檔（20／30／50）。"""
    from fastapi import HTTPException

    try:
        return ma_rank_hits(days, top, show, _ma_date(date), teacher=teacher)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/ma-rank/q")
def get_ma_rank_query(code: str | None = Query(None), group: str | None = Query(None), date: str | None = Query(None)) -> dict[str, Any]:
    """均線分數查詢：code＝股號（列出所屬族群全部成員）或 group＝族群名，依均線分數排序。"""
    from fastapi import HTTPException

    try:
        return ma_rank_query(code=_normalize_stock_code(code) if code else None, group=group, date=_ma_date(date))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/eps-board")
def get_eps_board(season: str | None = Query(None, pattern=r"^20[0-9]{2}Q[1-4]$")) -> dict[str, Any]:
    """季報 EPS 榜（2026-10-29 使用者：老師頁的 Q3 季報 EPS 族群分析、多觀察分析）：一季裡已公布的公司——單季 EPS、去年同季、年增、
    單季毛利率／營益率／淨利率比上一季、三率三升、🚀／🐢、公布日與公布隔日漲跌。不給 season＝最新有資料的一季；族群與多觀察名單由前端分。"""
    from fastapi import HTTPException

    from financials import eps_board

    try:
        return eps_board(season)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/sf-snapshots")
def get_sf_snapshots_endpoint(cids: str = Query("")) -> Any:
    """股期近月報價（永豐 Snapshot，2026-12-03 自選股放股期近月）：cids＝PJF,QFF,…（兩個英文字母＋F），各取近月連續合約 R1，一次一批，15 秒快取。
    2026-12-11：期貨不走永豐了（SHIOAJI_FUTURES_ENABLED 沒打開就回 410，連共享連線都不拿）；股期報價改用 /api/hub/txf-mis（cid＝ALL＋kind、TMF）。"""
    from quote_features import SHIOAJI_FUTURES_DISABLED_MESSAGE, shioaji_futures_enabled

    if not shioaji_futures_enabled():
        return JSONResponse({"status": "disabled", "enabled": False, "reason": SHIOAJI_FUTURES_DISABLED_MESSAGE, "quotes": {}}, status_code=410)
    from stock_futures_snapshots import get_sf_snapshots

    try:
        return get_sf_snapshots(cids.split(","))
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc), "quotes": {}}, status_code=422)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "error": str(exc)[:300], "quotes": {}}, status_code=503)


@app.get("/api/hub/txf-mis")
def get_txf_mis(market: str = Query("0"), cid: str = Query("TXF"), kind: str = Query("")) -> dict[str, Any]:
    """期交所 MIS 報價代打（tw-groups 的 Worker 直接打期交所被回 HTTP 520 時改走這裡）；原樣回期交所的 JSON。
    cid＝TXF（臺指期）／CDF（台積電期）／CCF（聯電期）／NYF（台灣50ETF期），2026-11-30 首頁加後三個；2026-12-11 加 TMF（微型臺指）、MXF（小型臺指）；
    2026-12-03 起其他股期（兩個英文字母＋F）也代打，kind＝4 股票期貨、5 ETF 期貨、8 小型股票期貨、9 小型 ETF 期貨；
    cid＝ALL＋kind：那一類全部股期、每個商品只回近月那一列（自選股一次拿幾十檔股期報價）。"""
    from fastapi import HTTPException
    from txf_mis import quote_list

    try:
        return quote_list(market, cid, kind or None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"期交所 MIS 讀不到：{exc}") from exc


@app.get("/api/hub/txf-mis-chart")
def get_txf_mis_chart(symbol: str = Query(...)) -> dict[str, Any]:
    """期交所 MIS 單一合約今天這一盤的 1 分K 代打（例如 CDFL6-F 日盤、CDFL6-M 夜盤）；原樣回期交所的 JSON。"""
    from fastapi import HTTPException
    from txf_mis import chart_1m

    try:
        return chart_1m(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"期交所 MIS 讀不到：{exc}") from exc


@app.get("/api/hub/futures-mis-history/status")
def get_futures_mis_history_status() -> dict[str, Any]:
    """期貨 1 分K（期交所 MIS）收集狀態：要收哪些商品、上一次收的結果（2026-12-11）。"""
    from futures_mis_history import collector_status

    return {"status": "ok", **collector_status()}


@app.get("/api/hub/obs-weekly")
def get_obs_weekly(date: str | None = Query(None)) -> dict[str, Any]:
    """收盤觀察股 週分析（2026-10-29 使用者：波段日報新增「每週多觀察全方面解析」，照老師的版面做）：名單異動、族群總覽、功課重點、
    已噴在高檔、月線下（含即將穿越）、危險個股、觀察、四週回測、功課提醒。date＝名單日 YYYY-MM-DD，不給＝最新一個交易日收盤。"""
    from fastapi import HTTPException

    from obs_weekly import build as obs_weekly_build

    try:
        return obs_weekly_build(_ma_date(date))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/hub/obs-weekly-custom")
def post_obs_weekly_custom(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """自選觀察股 週分析（2026-11-01 使用者：籌碼日報再加一個單位，統計自選股裡自己建的分組）。
    body＝{groups: [{name, codes: [代號], names: {代號: 股名}}], date?: YYYY-MM-DD}；自選股只存在使用者的瀏覽器，所以名單由前端送來。"""
    from fastapi import HTTPException

    from obs_weekly import build_custom

    date = body.get("date") if isinstance(body.get("date"), str) else None
    try:
        return build_custom(body.get("groups"), _ma_date(date))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/hub/river")
def get_river(q: str = Query(...)) -> dict[str, Any]:
    """估值河流圖・本站版（2026-10-10 使用者：照老師估值河流圖做）：q＝股號或股名；分水嶺＝近 4 季 EPS × 同族群本益比中位數，
    四區 ×0.618／0.8／1.2／1.382，附河道歷史、本益比、淨值比、近月營收。"""
    from fastapi import HTTPException

    from river import query as river_query

    try:
        return river_query(q)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/river/list")
def get_river_list() -> dict[str, Any]:
    """河流圖查詢框的股號／股名清單。"""
    from river import stock_list

    return {"status": "ok", "stocks": stock_list()}


@app.get("/api/hub/river/ma10")
def get_river_ma10() -> dict[str, Any]:
    """⭐ 均線分數 ≥10 × 便宜區（含特價、跌破特價）。"""
    from river import ma10

    return ma10()


@app.get("/api/hub/river/hit")
def get_river_hit(code: str = Query(...)) -> JSONResponse:
    """河流圖每查一檔記一筆（本週查詢排行用；/api/river 有 Cloudflare 快取，後端看不到每一次，前端另外打這個）。"""
    from river import record_hit

    return JSONResponse({"status": "ok", "counted": record_hit(code)}, headers={"Cache-Control": "no-store"})


@app.get("/api/hub/river/top")
def get_river_top() -> dict[str, Any]:
    """本週查詢排行：近 7 天被查最多次的 12 檔（收盤、最新一季單季 EPS、營收年增、目前位置、查詢次數）。"""
    from river import top_queries

    return top_queries()


@app.get("/api/hub/financials/status")
def get_financials_status() -> dict[str, Any]:
    from financials import collector_status

    return {"status": "ok", **collector_status()}


@app.post("/api/hub/financials/collect")
def post_financials_collect() -> dict[str, Any]:
    """馬上從鏡像拉一次每季財報（排程主機推完綜合損益表彙總報表會戳這裡）。"""
    from financials import run_collect

    return {"status": "ok", "result": run_collect()}


@app.get("/api/hub/etf-radar")
def get_etf_radar(date: str | None = Query(None)) -> dict[str, Any]:
    """主動式 ETF 持股雷達（2026-10-10 使用者：照老師 zhuang.tw/etf 做，併進籌碼日報）：五檔卡片、今天／這一週五檔合計
    加碼出貨前十（依金額）、最多人共同持有、資金潮汐；date＝回測那一天。"""
    from etf_radar import overview

    return overview(date)


@app.get("/api/hub/etf-radar/fund")
def get_etf_radar_fund(code: str = Query(...), date: str | None = Query(None)) -> dict[str, Any]:
    """單一檔主動式 ETF：最新一日動作、近 5 日累計流向、連續同向動作、持股權重前 20。"""
    from fastapi import HTTPException

    from etf_radar import fund

    try:
        return fund(code, date)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/etf-radar/stock")
def get_etf_radar_stock(q: str = Query(...)) -> dict[str, Any]:
    """個股 × 全部主動式 ETF：每一檔什麼時候買、什麼時候賣（最近 3 個月）＋目前持股與估計成本。"""
    from fastapi import HTTPException

    from etf_radar import stock

    try:
        return stock(q)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/screener")
def get_screener(request: Request, date: str | None = Query(None)) -> dict[str, Any]:
    """選股系統・條件選股（2026-10-10 使用者：照老師選股系統做，併進個股研究）：score／chip／etf／inst3／inst5／sword／dispo
    門檻，fut／mini／exdispo＝1 勾選，k＝any／red／black 與 kmin／kmax 漲跌幅區間；date＝資料日（回測指定日）。"""
    from fastapi import HTTPException

    raw = {k: request.query_params.get(k) for k in SCREENER_KEYS}
    try:
        return screener_screen(raw, _ma_date(date))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/hub/fundamentals/pe-history/backfill")
def post_pe_history_backfill(months: int = Query(36, ge=1, le=120)) -> dict[str, Any]:
    """背景回補上市個股過去 months 個月、每月月底的本益比（估值河流圖要用歷史本益比推參考本益比）。"""
    from fundamentals_daily import start_pe_history_backfill

    return start_pe_history_backfill(months)


@app.get("/api/hub/fundamentals/pe-history")
def get_pe_history(code: str | None = Query(None)) -> dict[str, Any]:
    """code 給了回那檔存下來的歷史本益比；沒給回回補進度。"""
    from fundamentals_daily import pe_history, pe_history_status

    if code:
        return {"status": "ok", "code": _normalize_stock_code(code), "rows": pe_history(_normalize_stock_code(code))}
    return {"status": "ok", **pe_history_status()}


@app.get("/api/hub/screener/stock")
def get_screener_stock(code: str = Query(...), date: str | None = Query(None)) -> dict[str, Any]:
    """選股系統的個股完整彙整：一檔在資料日的全部欄位。"""
    from fastapi import HTTPException

    try:
        return screener_stock(_normalize_stock_code(code), _ma_date(date))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/grail-radar")
def get_grail_radar(date: str | None = Query(None)) -> dict[str, Any]:
    """飆股雷達（2026-10-07 使用者：照老師 App 的飆股雷達做）：紫殺四個聖杯 15 個邏輯，每個邏輯照固定時間點
    （盤中用證交所即時報價、收盤用官方日K）篩出來的名單。date＝看哪一天（YYYY-MM-DD），不給＝最新有資料的一天。"""
    from fastapi import HTTPException

    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return grail_radar_payload(date or None)


@app.get("/api/hub/grail-radar/status")
def get_grail_radar_status() -> dict[str, Any]:
    return {"status": "ok", **grail_radar_status()}


@app.post("/api/hub/grail-radar/run-close")
def post_grail_radar_run_close(date: str = Query(...), force: bool = Query(False), own: bool = Query(False)) -> dict[str, Any]:
    """用官方日K重算某一天的「收盤」名單（日K修正後、或想補某天時用）。own＝只重算自選條件（月線攻防），不動老師那 15 個。"""
    from fastapi import HTTPException

    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    from grail_radar import OWN_KEYS

    return {"status": "ok", "result": grail_radar_run_close(date, force=force, logic_keys=OWN_KEYS if own else None)}


@app.get("/api/hub/jail")
def get_jail(date: str | None = Query(default=None)) -> Any:
    """處置監獄（2026-10-09 使用者：照老師「處置股・出獄與嫌疑名單」做）：一週出獄時間表、犯罪集團、今日入獄、
    嫌疑名單（明天門檻）、今日第一次第一款、前科索引。資料是證交所／櫃買中心的注意股、處置股公告。
    date＝看前幾天的名單（2026-11-15 使用者：照老師的「每日名單」日期切換）。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            return JSONResponse(status_code=422, content={"status": "error", "error": "date 必須是 YYYY-MM-DD"})
    return jail_payload(as_of=date)


@app.get("/api/hub/jail/stock")
def get_jail_stock(code: str = Query(...)) -> dict[str, Any]:
    """個股前科查詢：處置紀錄、近 30 個交易日注意款別、明天判定。"""
    import re

    from fastapi import HTTPException

    code = code.strip()
    if not re.fullmatch(r"[0-9A-Za-z]{4,6}", code):
        raise HTTPException(status_code=422, detail="code 格式不對")
    return jail_stock_detail(code)


@app.get("/api/hub/jail/status")
def get_jail_status() -> dict[str, Any]:
    return {"status": "ok", **jail_status()}


@app.post("/api/hub/jail/collect")
def post_jail_collect(days: int | None = Query(None, ge=1, le=400), force: bool = Query(False)) -> dict[str, Any]:
    """馬上抓一次（上櫃鏡像推完會戳這裡）；days＝往回抓幾天（不給：第一次 150 天、之後 10 天）。
    交易日盤中（08:45～13:35）不抓、回 status="quiet"（2026-12-05：鏡像的排程晚到開盤後才戳的時候，不能在盤中抓）；真的要抓就 force=1。"""
    return jail_collect_on_request(days=days, force=force)


@app.get("/api/hub/revenue")
def get_revenue(month: str | None = Query(None)) -> dict[str, Any]:
    """營收成長榜（2026-10-09 使用者：照老師「每月營收成長榜」做）：某個營收月份（YYYY-MM，不給＝最新）全部已公布公司的
    年增、月增、累計年增、月營收、收盤、成交量、公布日、公布隔日漲跌、上月年增；加上歷月「公布→隔日」統計。"""
    import re

    from fastapi import HTTPException

    if month is not None and not re.fullmatch(r"\d{4}-\d{2}", month.strip()):
        raise HTTPException(status_code=422, detail="month 必須是 YYYY-MM")
    return revenue_payload(month.strip() if month else None)


@app.get("/api/hub/revenue/stock")
def get_revenue_stock(code: str = Query(...)) -> dict[str, Any]:
    """查個股營收：每個月的年增、月增、累計年增、公布日、公布隔日漲跌。"""
    import re

    from fastapi import HTTPException

    code = code.strip()
    if not re.fullmatch(r"[0-9A-Za-z]{4,6}", code):
        raise HTTPException(status_code=422, detail="code 格式不對")
    return revenue_stock_detail(code)


@app.get("/api/hub/revenue/status")
def get_revenue_status() -> dict[str, Any]:
    return {"status": "ok", **revenue_status()}


@app.get("/api/hub/revenue-chart")
def get_revenue_chart(code: str = Query(..., min_length=4, max_length=6, pattern=r"^[0-9A-Za-z]+$")) -> dict[str, Any]:
    """個股月營收圖（2026-11-23 使用者：做出這種個股的營收圖）：近 34 個月營收、月增、年增、月底收盤（FinMind，點開才抓、存 6 小時），
    單季毛利率／營益率／淨利率（季報彙總表），基本面（年增、月增、利益率的全市場百分位）、技術面（基期＋均線分數）各 100 分。"""
    from revenue_chart import chart as revenue_chart_payload

    return revenue_chart_payload(code)


@app.get("/api/hub/revenue-tech")
def get_revenue_tech(top: int = Query(20, ge=5, le=50)) -> dict[str, Any]:
    """首頁「營收＋技術面」（2026-11-22 使用者：營收面跟技術面綜合評分比較好的個股抓 20 檔，每天更新）：
    營收分（年增、累計年增、加速、月增，滿分 50）＋技術分（均線分數 score2 換算，滿分 50），5 日均成交值 ≥5,000 萬。"""
    from revenue_tech import payload as revenue_tech_payload

    return revenue_tech_payload(top)


@app.get("/api/hub/revenue-hunt")
def get_revenue_hunt() -> dict[str, Any]:
    """營收獵股（2026-12-17 使用者：照先探營收獵股班做營收排行、選股）：全市場（上市＋上櫃 4 碼一般股＋KY）每檔一列——
    最新月份營收、年增、近 3 月年增、月增、今年累計、連續成長、轉正月份、單季毛利率／營益率（去年同季）、收盤、離月線／年線、
    均線分數、籌碼分數、營收分數（我們的算法）、下月低標、5 日均成交值、同族群年增中位數；照營收分數、年增排。快取 10 分鐘。"""
    from revenue_hunt import payload as revenue_hunt_payload

    return revenue_hunt_payload()


@app.post("/api/hub/revenue/collect")
def post_revenue_collect(force: bool = Query(False)) -> dict[str, Any]:
    """馬上從鏡像拉一次（排程主機推完營收彙總表會戳這裡）。平常只重抓最新 3 個月＋還沒存過、不完整的月份；force=1 全部重抓
    （最多 10 分鐘一次，太密就照平常抓；上一輪還在跑 → result 回 busy）。"""
    return {"status": "ok", "result": revenue_run_collect(force=force)}


@app.get("/api/hub/macro-calendar")
def get_macro_calendar() -> dict[str, Any]:
    """國際大事行事曆（2026-10-10 使用者：照老師 zhuang.tw/calendar 做）：美／中／日／歐重要數據與央行會議（台灣時間、星等、
    前值／預期／公布）、台指期結算、美股季度結算、公司法說，加上名詞小學堂。還沒抓過（剛部署）就先抓一次。"""
    import macro_calendar

    payload = macro_calendar.calendar()
    if payload["updatedAt"] is None:
        try:
            macro_calendar.fetch()
            payload = macro_calendar.calendar()
        except Exception as exc:  # noqa: BLE001
            payload["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return payload


@app.get("/api/hub/macro-calendar/status")
def get_macro_calendar_status() -> dict[str, Any]:
    import macro_calendar

    return {"status": "ok", **macro_calendar.collector_status()}


@app.post("/api/hub/macro-calendar/fetch")
def post_macro_calendar_fetch() -> dict[str, Any]:
    """馬上重抓一次經濟日曆。"""
    import macro_calendar

    return {"status": "ok", "result": macro_calendar.fetch()}


@app.get("/api/hub/fund-umbrella")
def get_fund_umbrella() -> dict[str, Any]:
    """資金保護傘（2026-10-10 使用者）：上市融資水位（日／週／月增減、三年百分位、歷次崩盤前融資高點對照）、加權與櫃買的
    多空轉折（月線／季線位置、明天要守的價、最近一次站上／跌破月線）、指數與融資背離，合成保護傘等級。還沒抓過就先抓一次。"""
    import fund_umbrella

    body = fund_umbrella.payload()
    if body["status"] == "missing":
        try:
            fund_umbrella.fetch()
            body = fund_umbrella.payload()
        except Exception as exc:  # noqa: BLE001
            body["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return body


@app.get("/api/hub/index-score")
def get_index_score() -> dict[str, Any]:
    """指數均線分數（2026-10-24 使用者：均線分數排行右上角「櫃買分數」小卡，加權、櫃買兩個）：跟個股同一套 15 分算法，
    近 3 日平均，分水嶺 6 分。今天＝前一個收盤算的、明天＝最新收盤算的。"""
    import index_score

    return index_score.payload()


@app.post("/api/hub/fund-umbrella/fetch")
def post_fund_umbrella_fetch() -> dict[str, Any]:
    import fund_umbrella

    return {"status": "ok", "result": fund_umbrella.fetch(), "collector": fund_umbrella.collector_status()}


@app.get("/api/hub/futures-chips")
def get_futures_chips() -> dict[str, Any]:
    """外資空單（2026-10-15 使用者：照老師「外資空單 × 散戶小台・微台 × 加權指數」）：外資台指期淨未平倉與增減、投信／自營淨、
    外資買權／賣權淨未平倉、散戶小台／微台淨未平倉與多空比、全市場 P/C、上市三大法人現貨買賣超，附近一年每天的序列。還沒抓過就先抓一次。"""
    import futures_chips

    body = futures_chips.payload()
    if body["status"] == "missing":
        try:
            futures_chips.fetch()
            body = futures_chips.payload()
        except Exception as exc:  # noqa: BLE001
            body["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return body


@app.get("/api/hub/futures-daily")
def get_futures_daily(cid: str = Query("TX")) -> dict[str, Any]:
    """期貨日K存檔（日盤＋前一晚夜盤、結算價，近七個月；2026-12-25）。cid＝期交所商品代號（TX 台指期、CDF 台積電期…）。"""
    import futures_daily

    return futures_daily.payload(cid)


@app.post("/api/hub/futures-chips/fetch")
def post_futures_chips_fetch() -> dict[str, Any]:
    import futures_chips

    return {"status": "ok", "result": futures_chips.fetch(), "collector": futures_chips.collector_status()}


@app.get("/api/hub/insider")
def get_insider(month: str | None = Query(None)) -> dict[str, Any]:
    """內部人研究室（2026-10-10 使用者）：某個月（YYYY-MM，不給＝最新）董監＋經理人持股淨增減、估算金額、集中市場買賣明細，
    疊上集保 400 張大戶比與近 4 週變化（雙買／雙賣）。"""
    import re

    import insider_watch
    from fastapi import HTTPException

    if month is not None and not re.fullmatch(r"\d{4}-\d{2}", month.strip()):
        raise HTTPException(status_code=422, detail="month 必須是 YYYY-MM")
    return insider_watch.overview(month.strip() if month else None)


@app.get("/api/hub/insider/stock")
def get_insider_stock(code: str = Query(...)) -> dict[str, Any]:
    """查個股的內部人：每個月董監／經理人／大股東持股與增減、集中市場明細、400 張大戶每週持股比。"""
    import re

    import insider_watch
    from fastapi import HTTPException

    code = code.strip()
    if not re.fullmatch(r"[0-9A-Za-z]{4,6}", code):
        raise HTTPException(status_code=422, detail="code 格式不對")
    return insider_watch.stock(code)


@app.post("/api/hub/insider/collect")
def post_insider_collect() -> dict[str, Any]:
    """馬上從鏡像拉一次（排程主機推完內部人月報會戳這裡）。"""
    import insider_watch

    return {"status": "ok", "result": insider_watch.collect()}


@app.get("/api/hub/stock-profile")
def get_stock_profile(code: str = Query(...)) -> dict[str, Any]:
    """個股研究補強（2026-10-10 使用者）：族群／產業白話介紹、同族群與同產業公司、近 8 季季報（營收、三率、EPS、年增）、
    近四季 EPS 與本益比。"""
    import re

    import stock_profile
    from fastapi import HTTPException

    code = code.strip()
    if not re.fullmatch(r"[0-9A-Za-z]{4,6}", code):
        raise HTTPException(status_code=422, detail="code 格式不對")
    return stock_profile.profile(code)


@app.get("/api/hub/watch-digest")
def get_watch_digest(codes: str = Query(..., max_length=1200)) -> dict[str, Any]:
    """自選股一頁看完（2026-10-10 使用者）：一批代號（逗號分隔，最多 120 檔）的內部人近三月動向＋400 張大戶、下次法說、
    近四季 EPS／最新一季 EPS 年增／本益比。季報沒快取的每次補抓幾檔，pending 列出還沒補到的，前端過幾秒再要一次。"""
    import watch_digest

    return watch_digest.digest(codes)


@app.get("/api/hub/chip-radar/stock")
def get_chip_radar_stock(code: str = Query(...)) -> dict[str, Any]:
    """籌碼暴增雷達的個股查詢：九週籌碼軌跡、同族群當週排名、三大法人（每週加總、近 5 日）。"""
    from fastapi import HTTPException

    try:
        return chip_radar_stock(code)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/hub/heilong/status")
def get_heilong_status() -> dict[str, Any]:
    return {"status": "ok", **heilong_status()}


@app.post("/api/hub/heilong/noon/run")
def post_heilong_noon_run() -> dict[str, Any]:
    """立刻算一次創高黑龍 12:00 暫定名單（盤中補算用；用的是現在的即時報價）。"""
    from heilong_noon import collector_status as noon_status, run_noon

    return {"status": "ok", "result": run_noon(), "collector": noon_status()}


@app.post("/api/hub/heilong/rebuild")
def post_heilong_rebuild(force: int = Query(0)) -> dict[str, Any]:
    """立刻補齊／重算黑龍表（force=1 全部重算）。"""
    return {"status": "ok", "result": rebuild_heilong(force=bool(force))}


@app.get("/api/hub/checkup")
def get_checkup(codes: str = Query(""), date: str | None = Query(None)) -> dict[str, Any]:
    """每日持股健診（2026-09-28 使用者）：codes＝『2481/2408,2344』這樣的股號清單，回每檔的三面向分數、綜合、防守線、
    七科小體檢；資料是收盤後跟下午報一起算好存的。date＝指定哪一天收盤的（只留最近 3 個交易日；形態觀察股看昨天／前天用）。"""
    if date:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return checkup_payload(codes, date)


@app.get("/api/hub/diag")
def get_diag(code: str = Query("")) -> dict[str, Any]:
    """個股問診（2026-09-28 使用者）：一檔的三面向分數、七科、防守線、近 120 根日K、同族對照、族群強度榜與今日名單、穿惡名單。"""
    return diag_payload(code)


@app.get("/api/hub/dragon123")
def get_dragon123(code: str = Query(...), days: int = Query(250)) -> dict[str, Any]:
    """123 黑龍戰法（2026-10-12 使用者）：K線圖日線標進場點——創高黑龍的黑K，創 20 日新高後第 1／2／3 個，區 1／區 2。"""
    from stock_checkup import dragon123_marks

    return dragon123_marks(code, days)


@app.get("/api/hub/checkup/status")
def get_checkup_status() -> dict[str, Any]:
    return {"status": "ok", **checkup_status()}


@app.post("/api/hub/checkup/rebuild")
def post_checkup_rebuild() -> dict[str, Any]:
    """立刻重算最新一天的健診表。"""
    return {"status": "ok", "result": rebuild_checkup()}


@app.get("/api/hub/warrant-main-force/{stock_code}")
def get_warrant_main_force(stock_code: str, days: int = Query(120, ge=1, le=400)) -> dict[str, Any]:
    """權證主力（K 線圖溫老師版第 4 格箭頭）：這檔成交金額前 15 大權證的 FinMind 分點，認購買進算多、認售買進算空，
    買超前 15 家＋賣超前 15 家＝淨額（元）；> 0 權證主力買進、< 0 賣出。第一次查會在背景補最近約 3 個月（pending=true）。"""
    from warrant_main_force import warrant_main_force_payload

    return warrant_main_force_payload(_normalize_stock_code(stock_code), days)


@app.get("/api/hub/bars1d/{stock_code}")
def get_daily_bars(
    stock_code: str,
    limit: int = Query(260, ge=1, le=2000),
    adjusted: bool = Query(False),
) -> dict[str, Any]:
    """個股日K；來源是官方 TWSE/TPEx 盤後資料（跟 Shioaji 訂閱無關），
    adjusted=1：還原日線（分割減資＋除息），K 線圖溫老師版用（照 XQ 還原日線圖）。
    背景收集器每天定期回補最新交易日，並只保留最近365個交易日。

    每根日K會補上 mainNet（當天主力淨量），來源是主力副圖 5 分K依交易日
    彙總；主力副圖只保留最近約30個交易日，比這個範圍舊的日K會沒有 mainNet
    （null），是保留政策造成的預期限制。

    ioBuy／ioSell／ioNet（張）：當天全部外盤、內盤、外盤減內盤（不分大小單），同樣來自主力副圖 5 分K，含 13:30 收盤撮合
    （2026-12-21 使用者：後端存內外盤，要跟 XQ 萬紫千紅對數字）。寧可 null 也不給少算的：欄位上線前的舊日子、
    存的 5 分K 不滿 54 根（重新部署停掉的那段、盤中才訂閱；冷門股某 5 分鐘沒成交也算）、有一根只收到一部分逐筆
    （重新部署後、盤中才訂閱的第一根）三個都是 null，不是 0；詳見 main_force_store.load_daily_io_volumes。
    還原日線（adjusted=1）不會調整這三個張數，跟 mainNet 一樣。

    shortBal（張）：融券餘額，來源跟 marginBal 一樣（官方表晚上才公布，沒有的日子用回補的）；兩邊都沒有是 null。
    sblBal（張）：借券賣出餘額（sbl_balance.py 每晚收的，沒有收到的日子是 null；2026-12-31 K 線圖副圖「借券」）。
    bigLotPct／bigLotN／bigLotDate：千張大戶（集保 1,000 張以上）持股比例 %、人數、那次結算日——每根帶「那天以前最近一次
    結算」的數字（集保每週五結算），第一次結算以前、集保沒有這檔的是 null（2026-12-23 使用者：K 線圖副圖加千張大戶、融券）。"""
    code = _normalize_stock_code(stock_code)
    bars = load_daily_bars(code, limit=limit)
    daily_net = load_daily_main_force_net(code)
    big = load_daily_big_amounts(code)   # 老師版大戶（2026-10-23 使用者：日線副圖切「老師版」也要有統計）
    io = load_daily_io_volumes(code)   # 全部外盤／內盤（2026-12-21 使用者：後端存內外盤）
    try:
        from stock_models import daily_extras

        extras = daily_extras(code)   # 外資＋投信淨買、融資餘額（個股頁主力成本線、散戶副圖，2026-11-26 使用者）
    except Exception:  # noqa: BLE001
        extras = {}
    try:
        from fundamentals_daily import thousand_lot_weekly

        lot_weeks = thousand_lot_weekly(code)   # 千張大戶：集保每週五結算（K 線圖副圖，2026-12-23 使用者）
    except Exception:  # noqa: BLE001
        lot_weeks = []
    try:
        from sbl_balance import balances_of

        lending = balances_of(code)
    except Exception:  # noqa: BLE001
        lending = {}
    # 春節前「只結算不交易」的那幾天也會是結算日（那天沒有 K 棒）：算在前一個交易日那根，才不會跟下一週的併成一次
    lot_days = [w[0] if is_trading_day(w[0]) else previous_trading_day(w[0]).isoformat() for w in lot_weeks]
    for bar in bars:
        day = str(bar["ts"])[:10]
        ex = extras.get(day) or {}
        lot = lot_weeks[bisect_right(lot_days, day) - 1] if lot_days and lot_days[0] <= day else None   # 那天以前最近一次結算
        bar["shortBal"] = ex.get("shortBal")
        bar["sblBal"] = lending.get(day)
        bar["bigLotPct"] = lot[1] if lot else None
        bar["bigLotN"] = lot[2] if lot else None
        bar["bigLotDate"] = lot[0] if lot else None
        bar["instNet"] = ex.get("instNet")
        bar["foreignNet"] = ex.get("foreignNet")
        bar["trustNet"] = ex.get("trustNet")
        bar["dealerNet"] = ex.get("dealerNet")   # 自營商買賣超（張，含避險）
        bar["marginBal"] = ex.get("marginBal")
        bar["mainNet"] = daily_net.get(day)
        amounts, close = big.get(day), bar.get("close")
        bar["bigNet"] = round((amounts[0] - amounts[1]) / (float(close) * 1000), 1) if amounts and close else None   # 張：金額 ÷（收盤價 × 1000），跟前端分K 的換算一樣
        io_day = io.get(day)
        bar["ioBuy"] = io_day[0] if io_day else None
        bar["ioSell"] = io_day[1] if io_day else None
        bar["ioNet"] = io_day[0] - io_day[1] if io_day else None
    adjust_events: list[dict[str, Any]] = []
    if adjusted:
        from daily_bars_store import adjust_daily_bar_dicts

        bars, adjust_events = adjust_daily_bar_dicts(code, bars)
    return {
        "status": "ok",
        "code": code,
        "interval": "1d",
        "bar_count": len(bars),
        "bars": bars,
        "source": "twse_tpex_official_after_hours",
        **({"adjusted": True, "adjust_events": adjust_events} if adjusted else {}),
    }


@app.get("/api/hub/after-hours-fixed-price")
def get_after_hours_fixed_price(
    trade_date: str | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    latest: bool = Query(False),
) -> dict[str, Any]:
    """盤後定價交易（14:00-14:30撮合，14:30公布）成交價/成交量排行；來源是官方
    TWSE盤後公開資料（exchangeReport/BFT41U），跟Shioaji訂閱無關。14:35前或
    尚未收集到當天資料時，entries會是空list（不是錯誤，是還沒公布）。
    latest=true（且沒指定trade_date）時改回最近一個已收集的交易日——今天還沒
    公布就是前一個交易日——tradeDate/isToday會標明實際是哪一天的資料。"""
    if trade_date:
        try:
            datetime.strptime(trade_date, "%Y-%m-%d")
        except ValueError as exc:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="trade_date 必須是 YYYY-MM-DD") from exc
    today = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    if latest and not trade_date:
        latest_date, entries = load_latest_after_hours_day(limit=limit, on_or_before=today)
        date = latest_date or today
    else:
        date = trade_date or today
        entries = load_after_hours_day(date, limit=limit)
    return {
        "status": "ok",
        "tradeDate": date,
        "isToday": date == today,
        "count": len(entries),
        "entries": entries,
        "source": "twse_official_after_hours_fixed_price",
    }


@app.get("/api/hub/history5m/{stock_code}")
def get_strategy_history_5m(
    stock_code: str,
    calendar_days: int = Query(14, ge=3, le=31),
) -> dict[str, Any]:
    """股票 K 線歷史資料；保留供即時行情頁面的個股圖表使用。"""
    code = _normalize_stock_code(stock_code)
    return get_stock_history_bars_5m(code, calendar_days=calendar_days, blocking=False)   # 圖表請求不等 Shioaji kbars（常常 30 秒才逾時），背景補、前端會重抓


@app.get("/api/hub/day-bars")
def get_day_bars(date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"), codes: str = Query(..., max_length=2400)) -> dict[str, Any]:
    """一天、很多檔的 5 分K＋前幾根日K 一次給（首頁 905／1+2 突破、跌破那幾欄，2026-12-26）。只讀資料庫：不訂閱、不抓永豐。
    盤中也可以問：只會拿到前幾根日K（m5 是 null）；少給的原因在 skipped，前端改問單檔的 bars1d、history5m。"""
    from stock_bars_5m_store import day_bars_batch

    skipped: dict[str, str] = {}
    try:
        stocks = day_bars_batch(date, codes.split(","), skipped)
    except ValueError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="date 必須是 YYYY-MM-DD") from exc
    return {"status": "ok", "date": date, "stocks": stocks, "skipped": skipped}


@app.get("/api/hub/history1m/{stock_code}")
def get_strategy_history_1m(
    stock_code: str,
    calendar_days: int = Query(5, ge=3, le=10),
) -> dict[str, Any]:
    """股票1分K多日歷史（含今天）；跟history5m共用同一份Shioaji多日kbars快取，
    不會為了1分K多打一次Shioaji歷史查詢。"""
    code = _normalize_stock_code(stock_code)
    return get_stock_history_bars_1m(code, calendar_days=calendar_days, blocking=False)
