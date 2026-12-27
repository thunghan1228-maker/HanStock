"""三層自動重連監控模組。

Layer 1: Shioaji ↔ Backend（由 QuoteService._reconnect_loop 處理）
Layer 2: Backend WebSocket ↔ Browser（由 ws_server.py heartbeat 處理）
Layer 3: Browser WebSocket 斷線重連（由前端 useWebSocketMarket hook 處理）

本模組提供：
1. 重連狀態統一查詢 API
2. Shioaji 連線健康監控（定期檢查 quote_stale → 主動觸發重連）
3. 連線事件日誌
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Optional

from trading_days import is_trading_day

logger = logging.getLogger("hanstock.reconnect_monitor")

TW_TZ = timezone(timedelta(hours=8))

# 若 Shioaji 行情超過此秒數無更新，視為斷線並觸發重連
STALE_THRESHOLD_SECONDS = 120
# 健康檢查間隔
HEALTH_CHECK_INTERVAL = 30
# 事件日誌最大保留數
MAX_EVENT_LOG = 200
# 只在「應該一直有成交」的盤中判斷多久沒成交：交易日 09:00～13:25。
# 13:30 以後、週末、休市日本來就沒有成交，不能當成斷線（2026-12-20 例行檢查：收盤後 13:32 起被誤判，
# 登出、登入、重新訂閱連做 10 次，約 29 分鐘）。13:25～13:30 收盤集合競價只有試撮、也不判斷：
# 萬一在這段誤判重連，13:30 的收盤價會收不到，比漏抓這 5 分鐘裡的斷線更糟。
# intraday_large_order_collector 的看門狗也用這一套時段。
TICK_SESSION_OPEN = dtime(9, 0)
TICK_SESSION_STALE_END = dtime(13, 25)


def tick_session_start(now: Optional[datetime] = None) -> Optional[float]:
    """現在在盤中（交易日 09:00～13:25）就回今天 09:00 的 epoch 秒，盤外回 None。"""
    now = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
    if not is_trading_day(now.date()):
        return None
    if not (TICK_SESSION_OPEN <= now.time() < TICK_SESSION_STALE_END):
        return None
    return datetime.combine(now.date(), TICK_SESSION_OPEN, TW_TZ).timestamp()


def ticks_expected_now(now: Optional[datetime] = None) -> bool:
    """現在是不是應該一直收到成交（盤中）。盤外沒有成交是正常的。"""
    return tick_session_start(now) is not None


@dataclass
class ReconnectEvent:
    """重連事件紀錄。"""
    layer: str  # "shioaji" | "ws_server" | "browser"
    event: str  # "disconnected" | "reconnecting" | "reconnected" | "failed"
    timestamp: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "layer": self.layer,
            "event": self.event,
            "timestamp": self.timestamp,
            "detail": self.detail,
        }


class ReconnectMonitor:
    """三層重連狀態監控。"""

    def __init__(self) -> None:
        self._events: deque[ReconnectEvent] = deque(maxlen=MAX_EVENT_LOG)
        self._lock = threading.Lock()
        self._monitor_thread: Optional[threading.Thread] = None
        self._shutdown = threading.Event()
        self._shioaji_reconnect_count = 0
        self._ws_reconnect_count = 0
        self._silent_since: Optional[float] = None   # 盤中第一次看到「主連線已登入、有訂閱，但啟動後一筆都沒收過」（epoch 秒）
        self._silent_day = ""                        # 今天為了這個重連過了（YYYY-MM-DD）

    def start(self) -> None:
        """啟動背景健康監控執行緒。"""
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._shutdown.clear()
        self._monitor_thread = threading.Thread(
            target=self._health_check_loop,
            name="reconnect-monitor",
            daemon=True,
        )
        self._monitor_thread.start()
        logger.info("[ReconnectMonitor] 健康監控已啟動")

    def stop(self) -> None:
        self._shutdown.set()
        if self._monitor_thread:
            self._monitor_thread.join(timeout=5)

    def log_event(self, layer: str, event: str, detail: str = "") -> None:
        """記錄重連事件。"""
        now = datetime.now(TW_TZ).isoformat()
        entry = ReconnectEvent(layer=layer, event=event, timestamp=now, detail=detail)
        with self._lock:
            self._events.append(entry)
            if layer == "shioaji" and event == "reconnected":
                self._shioaji_reconnect_count += 1
            elif layer == "ws_server" and event == "reconnected":
                self._ws_reconnect_count += 1
        logger.info("[ReconnectMonitor] %s/%s: %s", layer, event, detail)

    def get_status(self) -> dict[str, Any]:
        """取得三層重連狀態摘要。"""
        from quote_service import get_quote_service
        from market_data_hub import get_market_data_hub

        svc = get_quote_service()
        hub = get_market_data_hub()

        # Layer 1: Shioaji
        health = svc.get_health()
        shioaji_status = "connected" if health.get("quote_connected") else "disconnected"
        if health.get("quote_stale"):
            shioaji_status = "stale"

        # Layer 2: WebSocket Server
        hub_status = hub.get_hub_status()
        ws_clients = hub_status.get("websocket_clients", 0)

        with self._lock:
            recent_events = [e.to_dict() for e in list(self._events)[-20:]]

        return {
            "layers": {
                "shioaji_backend": {
                    "status": shioaji_status,
                    "quote_connected": health.get("quote_connected"),
                    "quote_stale": health.get("quote_stale"),
                    "quote_age_seconds": health.get("quote_age_seconds"),
                    "reconnect_count": health.get("reconnect_count", 0),
                    "last_event": health.get("last_event"),
                },
                "backend_websocket": {
                    "status": "active" if ws_clients > 0 else "idle",
                    "connected_clients": ws_clients,
                    "total_reconnects": self._ws_reconnect_count,
                },
                "browser_websocket": {
                    "status": "managed_by_frontend",
                    "note": "Browser reconnect handled by useWebSocketMarket hook (exponential backoff, max 10 attempts)",
                },
            },
            "recent_events": recent_events,
            "total_shioaji_reconnects": self._shioaji_reconnect_count,
        }

    def _health_check_loop(self) -> None:
        """定期檢查 Shioaji 連線健康，必要時觸發重連。"""
        while not self._shutdown.wait(timeout=HEALTH_CHECK_INTERVAL):
            try:
                self.check_once()
            except Exception as exc:
                logger.debug("[ReconnectMonitor] 健康檢查異常: %s", exc)

    def check_once(self, now: Optional[datetime] = None) -> bool:
        """檢查一次；盤中超過 STALE_THRESHOLD_SECONDS 沒有成交就觸發重連，回傳有沒有觸發。

        盤外不判斷。盤中的「沒成交秒數」從今天 09:00 起算（昨天收盤到今天開盤那一段不算），
        所以開盤後 2 分鐘還收不到任何成交才會重連。只看主連線：共享連線的成交不算（它有自己的重建流程）。
        """
        from quote_service import get_quote_service

        svc = get_quote_service()
        now = (now or datetime.now(TW_TZ)).astimezone(TW_TZ)
        session_start = tick_session_start(now)
        if session_start is None:
            self._silent_since = None
            return False
        with svc.state._lock:
            last = svc.state.last_quote_timestamp
            connected = svc.state.quote_connected
        if last is None:
            return self._check_never_ticked(svc, now, session_start)
        self._silent_since = None
        if not connected:
            return False
        age = now.timestamp() - max(last, session_start)
        if age <= STALE_THRESHOLD_SECONDS:
            return False
        self.log_event("shioaji", "stale_detected", f"盤中行情已 {age:.0f} 秒未更新，觸發重連")
        svc.state.quote_connected = False
        svc._trigger_reconnect()
        return True

    def _check_never_ticked(self, svc: Any, now: datetime, session_start: float) -> bool:
        """啟動後主連線一筆成交都沒收過（2026-12-27）。

        週末部署後主連線的 Session 斷掉、第二條共享連線還活著：共享連線一直有成交，候選名單那邊的看門狗看不出來；
        這裡原本又是「沒收過就不判斷」，主連線那 190 檔會整天沒有逐筆。已登入、有訂閱，開盤（盤中才啟動的，從第一次看到訂閱）
        超過 STALE_THRESHOLD_SECONDS 還是一筆都沒有就重連。一天只觸發一次：一次就是原本那套退避、最多 MAX_RECONNECT_ATTEMPTS 次的重連，
        不能做完又從頭來。
        """
        main = svc.main_connection_status()
        if not main["logged_in"] or main["subscriptions"] <= 0 or main["reconnecting"]:
            self._silent_since = None
            return False
        if self._silent_since is None:
            self._silent_since = now.timestamp()
        today = now.strftime("%Y-%m-%d")
        age = now.timestamp() - max(session_start, self._silent_since)
        if self._silent_day == today or age <= STALE_THRESHOLD_SECONDS:
            return False
        self._silent_day = today
        self.log_event("shioaji", "stale_detected", f"主連線啟動後一筆成交都沒收過（訂閱 {main['subscriptions']} 檔），觸發重連")
        svc.state.quote_connected = False
        svc._trigger_reconnect()
        return True


# 全域單例
_monitor: Optional[ReconnectMonitor] = None


def get_reconnect_monitor() -> ReconnectMonitor:
    global _monitor
    if _monitor is None:
        _monitor = ReconnectMonitor()
    return _monitor
