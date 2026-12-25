"""HanStock 股票期貨休市 Snapshot 時間正規化 policy。

Shioaji Snapshot 的 ``ts`` 在不同商品/版本可能出現兩種語意：
1. 正常 Unix epoch（轉成 Asia/Taipei 後即為 08:45~13:45）；
2. 台灣本地牆鐘時間被包成 UTC epoch（若再轉 +08 會變成 17:xx~21:xx）。

本 policy 只修休市 Snapshot 的市場時間，不修改盤中 QuoteFOPv1 即時行情。
若 ts 缺失、無效，或兩種解碼都不落在股票期貨日盤時段，不再拿查詢時間／週末時間
冒充市場時間；改用最近可能的日盤日期 13:45。網站端仍會以整個族群的主流交易日
做第二層驗證，因此遇到交易所休假日也不會讓少數 fallback 日期混入正式排名。
"""

from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Optional

import stock_futures_service as service
from trading_days import is_trading_day

TW_TZ = timezone(timedelta(hours=8))
UTC = timezone.utc


def _in_stock_futures_session(dt: datetime) -> bool:
    local = dt.astimezone(TW_TZ)
    if not is_trading_day(local):
        return False
    clock = local.time().replace(tzinfo=None)
    return dt_time(8, 45) <= clock <= dt_time(13, 45)


def _coerce_epoch_seconds(raw: Any) -> Optional[float]:
    try:
        ts = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if ts <= 0:
        return None
    # Shioaji Snapshot 常見 nanoseconds；兼容 microseconds / milliseconds / seconds。
    if ts > 1e17:
        ts /= 1e9
    elif ts > 1e14:
        ts /= 1e6
    elif ts > 1e11:
        ts /= 1e3
    if ts <= 0:
        return None
    return ts


def _recent_session_fallback(now: Optional[datetime] = None) -> datetime:
    """ts 不可信時給出最近可能的日盤日期；網站端還會再做族群日期一致性檢查。"""
    current = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    candidate = current
    clock = current.time().replace(tzinfo=None)
    if not is_trading_day(current) or clock < dt_time(8, 45):
        candidate = current - timedelta(days=1)
    while not is_trading_day(candidate):
        candidate -= timedelta(days=1)
    return candidate.replace(hour=13, minute=45, second=0, microsecond=0)


def normalized_snapshot_datetime(snapshot: Any) -> datetime:
    raw = getattr(snapshot, "ts", None)
    ts = _coerce_epoch_seconds(raw)
    if ts is None:
        return _recent_session_fallback()

    try:
        # A: 標準 Unix epoch -> 轉 Asia/Taipei。
        converted = datetime.fromtimestamp(ts, TW_TZ)
        # B: 部分 Snapshot 的 ts 實際已是台灣牆鐘值；先按 UTC 解碼，再只重貼 +08 tz。
        wall_clock = datetime.fromtimestamp(ts, UTC).replace(tzinfo=TW_TZ)
    except (TypeError, ValueError, OverflowError, OSError):
        return _recent_session_fallback()

    converted_ok = _in_stock_futures_session(converted)
    wall_ok = _in_stock_futures_session(wall_clock)
    if converted_ok and not wall_ok:
        return converted
    if wall_ok and not converted_ok:
        return wall_clock
    if converted_ok and wall_ok:
        # 兩者都合理時保留標準 epoch 語意。
        return converted

    # 兩種解碼都不可能是股票期貨日盤（例如週六 04:59 / 12:59）時，
    # 視為 Snapshot ts 不可信，改用最近可能的日盤日期。網站端的主流日期規則
    # 仍會負責最終把交易所休假日或少數異常 fallback 排除。
    return _recent_session_fallback()


def install() -> None:
    if getattr(service, "_hanstock_snapshot_time_policy_v1", False):
        return
    service._snapshot_datetime = normalized_snapshot_datetime
    service._hanstock_snapshot_time_policy_v1 = True


install()
