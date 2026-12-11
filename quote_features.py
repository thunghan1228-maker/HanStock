"""Deployment switches for optional quote products."""

import os


STOCK_FUTURES_DISABLED_MESSAGE = "戰鬥版已停用個股期貨行情，訂閱名額保留給股票"
SHIOAJI_FUTURES_DISABLED_MESSAGE = "期貨行情已改用期交所 MIS，不再查永豐期貨（Snapshot／Kbars）"
_TRUE = {"1", "true", "yes", "on"}


def shioaji_futures_enabled() -> bool:
    """2026-12-11 使用者：永豐可能因為這個帳號期貨成交量少，限制／關掉期貨行情 API；每日查詢額度（500 MB，股票期貨共用）也快用完，
    官方文件也不准拿 Snapshot／Kbars 當即時報價輪詢 → 期貨（台指期、小台、微台、股期、小型股期、ETF 期貨）全部改用期交所 MIS（Yahoo 備援），
    沒有明確打開（SHIOAJI_FUTURES_ENABLED=true）就一律不碰永豐的期貨（Snapshot、Kbars、期貨合約、期貨訂閱）。股票照舊走永豐。"""
    return os.getenv("SHIOAJI_FUTURES_ENABLED", "false").strip().lower() in _TRUE


def stock_futures_enabled() -> bool:
    # The battle deployment runs equities only unless explicitly re-enabled.
    # 2026-12-11：永豐期貨總開關（shioaji_futures_enabled）關著時，股票期貨也一定關。
    return shioaji_futures_enabled() and os.getenv("SHIOAJI_STOCK_FUTURES_ENABLED", "false").strip().lower() in _TRUE
