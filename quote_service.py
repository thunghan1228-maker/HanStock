"""HanStock 即時行情服務模組。

負責 Shioaji 登入、台股即時行情訂閱、行情快取，以及斷線重連邏輯。
"""

from __future__ import annotations

import logging
import os
from shioaji_contracts import resolve_stock_contract
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import shioaji as sj

from market_data_hub import get_market_data_hub

logger = logging.getLogger("hanstock.quote_service")
TW_TZ = timezone(timedelta(hours=8))
MAX_RECONNECT_ATTEMPTS = 10
RECONNECT_BASE_INTERVAL = 5
RECONNECT_MAX_INTERVAL = 300
DEFAULT_STALE_SECONDS = 60.0
DEFAULT_STOCK_SUBSCRIPTION_LIMIT = 190
DEFAULT_RAILWAY_STARTUP_DELAY_SECONDS = 15.0
DEFAULT_PRIMARY_RAILWAY_PROJECT_ID = "4b2403bb-cd2d-4917-bd8f-80dffe894d00"


def shared_stock_pool_enabled() -> bool:
    """主連線 190 檔滿了之後，其餘台股改訂在共享連線上（2026-10-13 使用者：盤中 499 檔都要有逐筆）。
    SHIOAJI_SHARED_STOCK_POOL_ENABLED=false 可以關掉，回到只用主連線、滿了就回「台股訂閱上限」。"""
    return os.getenv("SHIOAJI_SHARED_STOCK_POOL_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def _shared_pool_service(create: bool = False) -> Any:
    """共享連線池（stock_futures_service）；create=False 時沒建立過就回 None，不為了查狀態去登入。"""
    try:
        import stock_futures_service
    except Exception:  # noqa: BLE001
        return None
    if create:
        return stock_futures_service.get_stock_futures_quote_service()
    return stock_futures_service._service


_CAPACITY_ERRORS = ("共享即時行情連線容量已滿", "台股訂閱上限")


def _is_capacity_error(error: Any) -> bool:
    text = str(error or "")
    return any(marker in text for marker in _CAPACITY_ERRORS)


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try: value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError): value = default
    return max(minimum, min(maximum, value))


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    try: value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError): value = default
    return max(minimum, min(maximum, value))


def quote_deployment_role() -> str:
    current = os.getenv("RAILWAY_PROJECT_ID", "").strip()
    primary = os.getenv("HANSTOCK_PRIMARY_RAILWAY_PROJECT_ID", DEFAULT_PRIMARY_RAILWAY_PROJECT_ID).strip()
    return "standby" if current and primary and current != primary else "primary"


def quote_startup_delay_seconds() -> float:
    if quote_deployment_role() != "primary" or not os.getenv("RAILWAY_PROJECT_ID", "").strip(): return 0.0
    return _env_float("SHIOAJI_RAILWAY_STARTUP_DELAY_SECONDS", DEFAULT_RAILWAY_STARTUP_DELAY_SECONDS, 5.0, 120.0)


def _safe_float(value: Any) -> Optional[float]:
    if value is None: return None
    try: return float(value)
    except (TypeError, ValueError): return None


def _safe_int(value: Any) -> Optional[int]:
    if value is None: return None
    try: return int(value)
    except (TypeError, ValueError): return None


def _format_tick_datetime(value: Any, fallback: str) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None: value = value.replace(tzinfo=TW_TZ)
        return value.astimezone(TW_TZ).isoformat()
    if isinstance(value, (tuple, list)) and len(value) >= 6:
        try:
            us = int(value[6]) if len(value) > 6 else 0
            return datetime(int(value[0]), int(value[1]), int(value[2]), int(value[3]), int(value[4]), int(value[5]), us, tzinfo=TW_TZ).isoformat()
        except (TypeError, ValueError): pass
    return str(value) if value else fallback


@dataclass
class QuoteState:
    initialized: bool = False
    logged_in: bool = False
    certificate_active: bool = False
    quote_connected: bool = False
    subscribed: bool = False
    last_quote_time: Optional[str] = None
    last_quote_timestamp: Optional[float] = None
    last_tick_data: Optional[dict[str, Any]] = None
    last_event: Optional[str] = None
    error_message: Optional[str] = None
    data_source: str = "none"
    reconnect_count: int = 0
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def to_dict(self, stale_seconds: float = DEFAULT_STALE_SECONDS) -> dict[str, Any]:
        with self._lock:
            age = round(time.time() - self.last_quote_timestamp, 1) if self.last_quote_timestamp is not None else None
            return {"shioaji_initialized": self.initialized, "shioaji_logged_in": self.logged_in, "certificate_active": self.certificate_active, "quote_connected": self.quote_connected, "subscribed": self.subscribed, "last_quote_time": self.last_quote_time, "quote_age_seconds": age, "quote_stale": age is not None and age > stale_seconds, "current_contract": None, "last_event": self.last_event, "data_source": self.data_source, "reconnect_count": self.reconnect_count, "error_message": self.error_message}

    def update_tick(self, tick_time: str, tick_data: dict[str, Any]) -> None:
        with self._lock:
            self.last_quote_time = tick_time; self.last_quote_timestamp = time.time(); self.last_tick_data = dict(tick_data); self.quote_connected = True; self.subscribed = True

    def set_event(self, event_str: str) -> None:
        with self._lock: self.last_event = event_str


class QuoteService:
    """Shioaji 即時行情長駐服務，只處理台股。"""

    def __init__(self) -> None:
        self.api: Optional[sj.Shioaji] = None
        self.state = QuoteState()
        self._shutdown_event = threading.Event()
        self._reconnect_thread: Optional[threading.Thread] = None
        self._reconnect_lock = threading.RLock()
        self._startup_lock = threading.Lock()
        self._last_p2p_recovery_at = float("-inf")
        self._stale_seconds = _env_float("SHIOAJI_QUOTE_STALE_SECONDS", DEFAULT_STALE_SECONDS, 5.0, 3600.0)
        self._callbacks_api_id: Optional[int] = None
        self._stock_lock = threading.RLock()
        self._stock_main_subscription_lock = threading.Lock()
        self._stock_ticks: dict[str, dict[str, Any]] = {}
        self._stock_tick_timestamps: dict[str, float] = {}
        # 一次性診斷：確認Shioaji tick本身有沒有真的帶total_amount（大戶力%
        # 分母）。只記錄前幾檔避免洗log，用完即可拿掉。
        self._total_amount_diag_logged: set[str] = set()
        self._stock_contracts: dict[str, Any] = {}
        self._stock_subscriptions: OrderedDict[str, float] = OrderedDict()
        self._stock_assignments: dict[str, str] = {}
        self._stock_errors: dict[str, str] = {}
        # 檢查上限到真的訂閱之間會放開鎖（訂閱要打 Shioaji），先在鎖內佔位，並行的請求才不會一起衝過上限。
        self._stock_pending: set[str] = set()
        legacy = _env_int("SHIOAJI_STOCK_MAX_SUBSCRIPTIONS", DEFAULT_STOCK_SUBSCRIPTION_LIMIT, 1, 190)
        self._stock_subscription_limit = _env_int("SHIOAJI_MAIN_STOCK_MAX_SUBSCRIPTIONS", max(DEFAULT_STOCK_SUBSCRIPTION_LIMIT, legacy), 1, 190)

    def startup(self) -> None:
        with self._startup_lock:
            if self.state.logged_in or self._shutdown_event.is_set(): return
            self._startup_once()

    def _startup_once(self) -> None:
        if quote_deployment_role() != "primary":
            self.state.data_source = "standby_no_shioaji_login"; logger.info("[Shioaji] Railway 備援專案不登入行情。"); return
        try:
            self._initialize(); self._login()
            if not self.state.logged_in: logger.warning("[Shioaji] 啟動登入未成功，交由背景重連流程恢復。"); self._trigger_reconnect(); return
            self._activate_ca(); self._setup_callbacks(); self._subscribe_bootstrap_stocks()
        except Exception as exc:
            logger.error("即時行情啟動流程發生未預期錯誤: %s", exc); self.state.error_message = str(exc)

    def shutdown(self) -> None:
        self._shutdown_event.set()
        if self._reconnect_thread and self._reconnect_thread.is_alive(): self._reconnect_thread.join(timeout=5)
        if self.api and self.state.logged_in:
            try: self.api.logout(); logger.info("Shioaji 已安全登出。")
            except Exception as exc: logger.warning("登出時發生錯誤: %s", exc)
        self.state.logged_in = False; self.state.quote_connected = False; self.state.subscribed = False
        try:  # 共享連線也一起登出，重新部署時新舊兩台不會同時佔太多條連線
            from stock_futures_service import shutdown_stock_futures_quote_service
            shutdown_stock_futures_quote_service()
        except Exception as exc:  # noqa: BLE001
            logger.warning("共享行情連線登出時發生錯誤: %s", exc)

    def get_health(self) -> dict[str, Any]:
        health = self.state.to_dict(self._stale_seconds); health["quote_role"] = quote_deployment_role(); health["futures_enabled"] = False; return health

    def get_latest_tick(self) -> Optional[dict[str, Any]]:
        with self.state._lock: return dict(self.state.last_tick_data) if self.state.last_tick_data else None

    def recover_transient_p2p_session(self, reason: str = "P2P SessionNotEstablished") -> bool:
        if quote_deployment_role() != "primary": return False
        with self._reconnect_lock:
            now = time.monotonic()
            if now - self._last_p2p_recovery_at < 60.0: return False
            with self.state._lock:
                last_tick = self.state.last_quote_timestamp
                if self.state.logged_in and last_tick is not None and 0 <= time.time() - last_tick <= 120.0: return False
                self.state.quote_connected = False; self.state.subscribed = False; self.state.error_message = reason
            self._last_p2p_recovery_at = now; self._trigger_reconnect(); return True

    def _shared_stock_codes(self) -> list[str]:
        pool = _shared_pool_service()
        if pool is None: return []
        try: return pool.active_stock_codes()
        except Exception: return []  # noqa: BLE001

    def _on_shared(self, code: str) -> bool:
        pool = _shared_pool_service()
        if pool is None: return False
        try: return pool.has_stock_subscription(code)
        except Exception: return False  # noqa: BLE001

    def main_connection_status(self) -> dict[str, Any]:
        """只看主連線自己（2026-12-27）：get_stock_health 的「多久沒成交」是主連線、共享連線裡最新的那一筆，
        共享連線活著的時候，看不出主連線從啟動到現在一筆都沒收過（never_ticked）。reconnecting＝重連正在跑。"""
        with self._stock_lock: count = sum(1 for v in self._stock_assignments.values() if v == "main")
        thread = self._reconnect_thread
        with self.state._lock: return {"logged_in": self.state.logged_in, "subscriptions": count, "never_ticked": self.state.last_quote_timestamp is None, "reconnecting": bool(thread and thread.is_alive())}

    def get_stock_health(self) -> dict[str, Any]:
        pool = _shared_pool_service()
        try: shared = pool.stock_pool_status() if pool is not None else None
        except Exception: shared = None  # noqa: BLE001
        shared_codes = self._shared_stock_codes()
        with self._stock_lock:
            ts = list(self._stock_tick_timestamps.values()); latest = max(ts) if ts else None; age = round(time.time() - latest, 1) if latest else None
            main_count = sum(1 for v in self._stock_assignments.values() if v == "main")
            main_codes = list(self._stock_subscriptions.keys())
            shared_capacity = shared["capacity"] if shared else 0
            return {"enabled": self.state.logged_in, "active_subscription_count": len(main_codes) + len(shared_codes), "subscription_limit": self._stock_subscription_limit + shared_capacity, "main_connection_limit": self._stock_subscription_limit, "main_connection_active_count": main_count, "main_connection_never_ticked": main_count > 0 and self.state.last_quote_timestamp is None, "shared_pool_active_count": len(shared_codes), "shared_pool_capacity": shared_capacity, "shared_pool_enabled": shared_stock_pool_enabled(), "shared_pool": shared, "eviction_policy": "group_stocks_first", "cached_quote_count": len(self._stock_ticks), "last_stock_quote_time": datetime.fromtimestamp(latest, TW_TZ).isoformat() if latest else None, "stock_quote_age_seconds": age, "stock_quote_stale": age is not None and age > self._stale_seconds, "active_codes": main_codes + shared_codes, "errors": dict(self._stock_errors)}

    def get_active_stock_codes(self) -> list[str]:
        # 主力副圖收集器用這份名單落盤：共享連線上的股票也要算進來
        shared_codes = self._shared_stock_codes()
        with self._stock_lock: main_codes = list(self._stock_subscriptions.keys())
        return main_codes + [code for code in shared_codes if code not in self._stock_subscriptions]

    def get_stock_quote(self, stock_code: str) -> Optional[dict[str, Any]]:
        code = str(stock_code).strip().upper()
        with self._stock_lock:
            tick = self._stock_ticks.get(code)
            if tick is None: return None
            result = dict(tick); timestamp = self._stock_tick_timestamps.get(code); age = round(time.time() - timestamp, 1) if timestamp else None
            result["quote_age_seconds"] = age; result["quote_stale"] = age is not None and age > self._stale_seconds; result["subscribed"] = code in self._stock_subscriptions or self._on_shared(code); return result

    def get_stock_quotes(self, stock_codes: Iterable[str]) -> dict[str, Optional[dict[str, Any]]]: return {str(code).strip().upper(): self.get_stock_quote(str(code)) for code in stock_codes}

    def ensure_stock_subscriptions(self, stock_codes: Iterable[str], priority: bool = False) -> dict[str, Any]:
        """訂閱台股逐筆。priority=True（族群股，stock_universe_subscriber）：名額滿了訂不進去的，
        先讓出「不是族群股」的訂閱（自選股、開過的圖、選股名單；最久沒人要的先讓）再訂一次（2026-12-11 使用者）。
        一般請求名額滿了就照舊回失敗，不會擠掉族群股。"""
        result = self._ensure_stock_subscriptions_once(stock_codes)
        if not priority or not result.get("failed"):
            return result
        full = [code for code, err in result["failed"].items() if _is_capacity_error(err)]
        if not full:
            return result
        evicted = self._evict_non_priority_stocks(len(full))
        if not evicted:
            return result
        retry = self._ensure_stock_subscriptions_once(full)
        for code in retry.get("newly_subscribed", []) + retry.get("already_subscribed", []):
            result["failed"].pop(code, None)
        result["newly_subscribed"].extend(retry.get("newly_subscribed", []))
        result["already_subscribed"].extend(retry.get("already_subscribed", []))
        result["failed"].update(retry.get("failed", {}))
        result["evicted"] = evicted
        for key in ("main_active_count", "active_count", "capacity", "shared_capacity"):
            if key in retry: result[key] = retry[key]
        logger.info("[Shioaji] 族群股名額不夠：讓出 %d 檔非族群股訂閱（%s），補訂 %d 檔", len(evicted), ",".join(evicted[:10]), len(retry.get("newly_subscribed", [])))
        return result

    def _evict_non_priority_stocks(self, need: int) -> list[str]:
        """讓出 need 檔不是族群股（tick_scan_codes）的訂閱：最久沒人要的先讓。主連線、共享連線都算。"""
        try:
            from stock_groups import tick_scan_codes
            keep = set(tick_scan_codes())
        except Exception:  # noqa: BLE001 — 族群表讀不到就不讓，免得誤砍
            return []
        with self._stock_lock:
            candidates = {code: ts for code, ts in self._stock_subscriptions.items() if code not in keep}
        pool = _shared_pool_service()
        if pool is not None:
            try: candidates.update({code: ts for code, ts in pool.stock_subscription_times().items() if code not in keep})
            except Exception: pass  # noqa: BLE001
        return self._release_stocks([code for code, _ts in sorted(candidates.items(), key=lambda item: item[1])[:max(0, need)]], pool)

    def release_stocks(self, stock_codes: Iterable[str]) -> list[str]:
        """把這幾檔的逐筆退掉（昨天的熱門股今天不用了）；族群股（tick_scan_codes）不退。"""
        from stock_groups import tick_scan_codes
        keep = tick_scan_codes()
        return self._release_stocks([code for code in stock_codes if code not in keep], _shared_pool_service())

    def _release_stocks(self, codes: Iterable[str], pool: Any) -> list[str]:
        evicted: list[str] = []
        for code in codes:
            with self._stock_lock:
                on_main = self._stock_assignments.get(code) == "main"
            if on_main:
                self._unsubscribe_stock(code); evicted.append(code)
            elif pool is not None:
                try:
                    if pool.unsubscribe_stock(code): evicted.append(code)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[Shioaji] 讓出 %s 訂閱失敗: %s", code, exc)
        return evicted

    def _ensure_stock_subscriptions_once(self, stock_codes: Iterable[str]) -> dict[str, Any]:
        codes=[]; seen=set()
        for raw in stock_codes:
            code=str(raw).strip().upper()
            if code and code not in seen: seen.add(code); codes.append(code)
        result={"requested":codes,"newly_subscribed":[],"already_subscribed":[],"evicted":[],"failed":{},"active_count":0,"capacity":self._stock_subscription_limit,"main_capacity":self._stock_subscription_limit,"shared_capacity":0}
        if not self.state.logged_in or self.api is None:
            result["failed"]={code:"Shioaji 尚未登入" for code in codes}; return result
        overflow: list[str] = []
        on_shared = set(self._shared_stock_codes())  # 已經在共享連線上的不要再訂到主連線（同一檔訂兩條，Tick 會重複算）
        for code in codes:
            if code in on_shared:
                overflow.append(code); continue  # 交給共享連線回「已訂閱」
            with self._stock_lock:
                if code in self._stock_subscriptions:
                    self._stock_subscriptions[code]=time.time(); self._stock_subscriptions.move_to_end(code); result["already_subscribed"].append(code); continue
                if code in self._stock_pending:
                    result["already_subscribed"].append(code); continue
                main_count=sum(1 for v in self._stock_assignments.values() if v=="main")
                if main_count+len(self._stock_pending) >= self._stock_subscription_limit:
                    overflow.append(code); continue
                self._stock_pending.add(code)
            try: ok=self._subscribe_stock(code)
            finally:
                with self._stock_lock: self._stock_pending.discard(code)
            if ok: result["newly_subscribed"].append(code)
            else:
                with self._stock_lock: result["failed"][code]=self._stock_errors.get(code,"訂閱失敗")
        if overflow:
            # 主連線滿了：其餘的訂在共享連線上（2026-10-13 使用者：盤中 67 個族群 576 檔都要有逐筆）
            if not shared_stock_pool_enabled():
                result["failed"].update({code: "台股訂閱上限" for code in overflow})
            else:
                try:
                    # 共享連線出錯只重建共享連線，不連帶讓主連線重連（quote_service=None）
                    shared = _shared_pool_service(create=True).ensure_stock_subscriptions(overflow, self._handle_shared_stock_tick, quote_service=None)
                except Exception as exc:  # noqa: BLE001
                    shared = {"failed": {code: f"共享連線無法使用：{exc}" for code in overflow}}
                result["newly_subscribed"].extend(shared.get("newly_subscribed", []))
                result["already_subscribed"].extend(shared.get("already_subscribed", []))
                result["failed"].update(shared.get("failed", {}))
                result["shared_capacity"] = shared.get("capacity", 0)
                result["capacity"] = self._stock_subscription_limit + result["shared_capacity"]
        # 2026-12-11 例行檢查：已經在主連線上的股票也要回共享連線的容量（之前只有溢出時才填，同一時間 2374 回 190、2330 回 784）
        if shared_stock_pool_enabled():
            pool = _shared_pool_service()   # 不建立、不登入，只看已經開好的共享連線
            if pool is not None:
                try: result["shared_capacity"] = int(pool.shared_capacity())
                except Exception: pass  # noqa: BLE001
            result["capacity"] = self._stock_subscription_limit + result["shared_capacity"]
        with self._stock_lock: result["main_active_count"]=len(self._stock_subscriptions)
        result["active_count"]=result["main_active_count"]+len(self._shared_stock_codes())
        return result

    def _handle_shared_stock_tick(self, exchange: Any, tick: Any) -> None:
        """共享連線送來的台股 Tick：跟主連線同一條處理（快取＋Hub），但不拿來判斷主連線健康。"""
        self._handle_stock_tick(exchange, tick, primary_connection=False)

    def _initialize(self) -> None:
        simulation=os.getenv("SHIOAJI_SIMULATION","false").lower()=="true"; self.api=sj.Shioaji(simulation=simulation); self._callbacks_api_id=None; self.state.initialized=True; logger.info("[Shioaji] 初始化成功（%s）。", "模擬模式" if simulation else "正式模式")

    def _login(self) -> None:
        if not self.state.initialized or self.api is None: return
        api_key=os.getenv("SHIOAJI_API_KEY",""); secret_key=os.getenv("SHIOAJI_SECRET_KEY","")
        if not api_key or not secret_key: self.state.error_message="缺少 SHIOAJI_API_KEY 或 SHIOAJI_SECRET_KEY 環境變數。"; logger.error("[Shioaji] %s",self.state.error_message); return
        try:
            self.api.login(api_key=api_key,secret_key=secret_key,subscribe_trade=False); self.state.logged_in=True; self.state.error_message=None; logger.info("[Shioaji] 登入成功。")
        except Exception as exc: self.state.error_message=f"登入失敗: {exc}"; self.state.logged_in=False; logger.error("[Shioaji] 登入失敗: %s",exc)

    def _activate_ca(self) -> None:
        if not self.state.logged_in or self.api is None: return
        ca_path=os.getenv("SHIOAJI_CA_PATH",""); ca_passwd=os.getenv("SHIOAJI_CA_PASSWD",""); person_id=os.getenv("SHIOAJI_PERSON_ID","")
        if not ca_path or not ca_passwd or not person_id: return
        try:
            result=self.api.activate_ca(ca_path=ca_path,ca_passwd=ca_passwd,person_id=person_id); self.state.certificate_active=bool(result)
        except Exception as exc: logger.error("[Shioaji] 憑證啟用失敗: %s",exc)

    def _setup_callbacks(self) -> None:
        if self.api is None: return
        if self._callbacks_api_id == id(self.api): return
        @self.api.on_tick_stk_v1()
        def _stock_tick_callback(exchange: sj.Exchange, tick: sj.TickSTKv1): self._handle_stock_tick(exchange,tick,primary_connection=True)
        self._callbacks_api_id=id(self.api)

    @staticmethod
    def _stock_tick_to_dict(exchange: Any, tick: Any) -> dict[str, Any]:
        now=datetime.now(TW_TZ).isoformat(); raw_pct=_safe_float(getattr(tick,"pct_chg",None)); pct_chg=round(raw_pct/100.0,4) if raw_pct is not None else None; exchange_value=getattr(exchange,"value",None) or str(exchange).split(".")[-1]
        return {"code":str(getattr(tick,"code","")).upper(),"exchange":str(exchange_value),"close":_safe_float(getattr(tick,"close",None)),"open":_safe_float(getattr(tick,"open",None)),"high":_safe_float(getattr(tick,"high",None)),"low":_safe_float(getattr(tick,"low",None)),"avg_price":_safe_float(getattr(tick,"avg_price",None)),"price_chg":_safe_float(getattr(tick,"price_chg",None)),"pct_chg":pct_chg,"volume":_safe_int(getattr(tick,"volume",None)),"total_volume":_safe_int(getattr(tick,"total_volume",None)),"amount":_safe_float(getattr(tick,"amount",None)),"total_amount":_safe_float(getattr(tick,"total_amount",None)),"tick_type":_safe_int(getattr(tick,"tick_type",None)),"chg_type":_safe_int(getattr(tick,"chg_type",None)),"bid_side_total_vol":_safe_int(getattr(tick,"bid_side_total_vol",None)),"ask_side_total_vol":_safe_int(getattr(tick,"ask_side_total_vol",None)),"bid_side_total_cnt":_safe_int(getattr(tick,"bid_side_total_cnt",None)),"ask_side_total_cnt":_safe_int(getattr(tick,"ask_side_total_cnt",None)),"suspend":bool(getattr(tick,"suspend",False)),"simtrade":bool(getattr(tick,"simtrade",False)),"intraday_odd":bool(getattr(tick,"intraday_odd",False)),"tick_time":_format_tick_datetime(getattr(tick,"datetime",None),now),"received_at":now,"data_source":"shioaji_realtime_stock"}

    def _handle_stock_tick(self, exchange: Any, tick: Any, *, primary_connection: bool=False) -> None:
        data=self._stock_tick_to_dict(exchange,tick); code=data["code"]
        if not code: return
        if code not in self._total_amount_diag_logged and len(self._total_amount_diag_logged) < 5:
            self._total_amount_diag_logged.add(code)
            logger.info(
                "[total_amount診斷] code=%s total_amount=%r amount=%r close=%r volume=%r total_volume=%r",
                code, data.get("total_amount"), data.get("amount"), data.get("close"),
                data.get("volume"), data.get("total_volume"),
            )
        if primary_connection:
            with self.state._lock: self.state.last_quote_timestamp=time.time(); self.state.quote_connected=True
        with self._stock_lock:
            self._stock_ticks[code]=data; self._stock_tick_timestamps[code]=time.time(); self._stock_errors.pop(code,None)
            if code in self._stock_subscriptions: self._stock_subscriptions[code]=time.time()
        try: get_market_data_hub().on_stock_tick(data)
        except Exception as exc: logger.debug("[Hub] stock tick 推送失敗: %s",exc)

    def _subscribe_bootstrap_stocks(self) -> None:
        raw=os.getenv("SHIOAJI_STOCK_BOOTSTRAP_CODES",""); codes=[x.strip() for x in raw.split(",") if x.strip()]
        if codes: self.ensure_stock_subscriptions(codes)

    def _resolve_stock_contract(self, code: str) -> Any:
        if self.api is None: return None
        # 完整的 Stock 合約（有 day_trade／融資券餘額欄位）優先；api.contracts.get 只回 BaseContract，
        # 合約清單還沒下載完時才退回用它（訂閱行情兩種都能用）。
        contract=resolve_stock_contract(self.api, code)
        if contract is None: return None
        security_type=str(getattr(contract,"security_type","")).upper()
        if security_type and "STK" not in security_type and "STOCK" not in security_type: return None
        return contract

    def _subscribe_stock(self, code: str) -> bool:
        if self.api is None: return False
        try:
            contract=self._resolve_stock_contract(code)
            if contract is None: raise ValueError(f"找不到股票合約：{code}")
            self.api.subscribe(contract,quote_type=sj.QuoteType.Tick)
            with self._stock_lock:
                self._stock_contracts[code]=contract; self._stock_subscriptions[code]=time.time(); self._stock_subscriptions.move_to_end(code); self._stock_assignments[code]="main"; self._stock_errors.pop(code,None)
            return True
        except Exception as exc:
            with self._stock_lock: self._stock_errors[code]=str(exc)
            logger.warning("[Shioaji] 台股 %s 訂閱失敗: %s",code,exc); return False

    def _unsubscribe_stock(self, code: str) -> None:
        with self._stock_lock: contract=self._stock_contracts.pop(code,None); assignment=self._stock_assignments.pop(code,None); self._stock_subscriptions.pop(code,None)
        if assignment=="main" and self.api is not None and contract is not None:
            try: self.api.unsubscribe(contract,quote_type=sj.QuoteType.Tick)
            except Exception as exc: logger.warning("[Shioaji] 取消 %s 訂閱失敗: %s",code,exc)

    def _resubscribe_stocks(self) -> None:
        with self._stock_lock:
            codes=[code for code,assignment in self._stock_assignments.items() if assignment=="main"]
            for code in codes: self._stock_contracts.pop(code,None)
        for code in codes: self._subscribe_stock(code)

    def _trigger_reconnect(self) -> None:
        with self._reconnect_lock:
            if self._shutdown_event.is_set() or quote_deployment_role()!="primary": return
            if self._reconnect_thread and self._reconnect_thread.is_alive(): return
            self._reconnect_thread=threading.Thread(target=self._reconnect_serialized,name="shioaji-reconnect",daemon=True); self._reconnect_thread.start()

    def _reconnect_serialized(self) -> None:
        with self._startup_lock: self._reconnect_loop()

    def _reconnect_loop(self) -> None:
        attempt=0
        while attempt<MAX_RECONNECT_ATTEMPTS and not self._shutdown_event.is_set():
            attempt+=1
            with self.state._lock: self.state.reconnect_count+=1
            interval=min(RECONNECT_BASE_INTERVAL*(2**(attempt-1)),RECONNECT_MAX_INTERVAL)
            if "503" in str(self.state.error_message) or "1分鐘" in str(self.state.error_message): interval=max(interval,60)
            if self._shutdown_event.wait(timeout=interval): return
            if self.state.quote_connected: return
            try:
                if self.api:
                    try: self.api.logout()
                    except Exception: pass
                self.state.logged_in=False; self.state.quote_connected=False; self.state.subscribed=False
                with self._stock_lock:
                    for code,assignment in list(self._stock_assignments.items()):
                        if assignment=="main": self._stock_contracts.pop(code,None)
                self._initialize(); self._login()
                if not self.state.logged_in: continue
                self._activate_ca(); self._setup_callbacks(); self._resubscribe_stocks(); time.sleep(10)
                if self.state.quote_connected or self.state.subscribed: return
                # 盤外（收盤後、週末、休市日）本來就不會有成交：登入、重新訂閱完就算連上，
                # 不要因為等不到成交一直重登到 MAX_RECONNECT_ATTEMPTS 次（2026-12-20 例行檢查）
                # 標成已連上：隔天開盤 reconnect_monitor 才會照「09:00 起 2 分鐘沒成交」判斷這條連線（它只看 quote_connected=True 的）
                if not _ticks_expected_now():
                    with self.state._lock: self.state.quote_connected=True
                    return
            except Exception as exc:
                self.state.error_message=f"重連失敗 ({attempt}/{MAX_RECONNECT_ATTEMPTS}): {exc}"; logger.error("[Shioaji] 重連嘗試 %d 失敗: %s",attempt,exc)
        if attempt>=MAX_RECONNECT_ATTEMPTS: self.state.error_message=f"已達重連上限 ({MAX_RECONNECT_ATTEMPTS} 次)，停止重連。"


def _ticks_expected_now() -> bool:
    """盤中（交易日 09:00～13:25）才應該一直有成交；判斷不了就當盤中（照原本要等到成交才算連上）。"""
    try:
        from reconnect_monitor import ticks_expected_now
        return ticks_expected_now()
    except Exception:  # noqa: BLE001
        return True


_service: Optional[QuoteService] = None

def get_quote_service() -> QuoteService:
    global _service
    if _service is None: _service=QuoteService()
    return _service
