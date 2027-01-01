"""個股可交易條件（融資／融券／可現股當沖／有股期／處置等級）查詢。

資料來源（成本由低到高；2～4 只在背景暖機執行緒裡查，請求路徑只讀快取）：
1. 服務解析出來的合約物件本身：Shioaji 1.7 的 api.contracts.get 只回 BaseContract（沒有欄位），
   舊版 SDK 或測試替身給的是完整合約（有 day_trade／融資券餘額）就直接讀。
2. api.contracts.info(base)：合約清單下載完後的個股資訊列（day_trade、margin_loan_ratio、
   short_margin_ratio、trading_suspended、short_selling_suspended、disposition_level…）。
3. api.Contracts.Stocks[code]：完整 Stock 合約（day_trade、margin_trading_balance、short_selling_balance）。
4. api.credit_enquires：券商信用額度（融資成數／融券保證金成數），每 30 分鐘一輪、每批 50 檔，
   有查到就以它為準。

2 與 3 在這個 SDK 版本的成本沒辦法離線驗證（正式環境 2026-09-22 端點在請求路徑查合約就回 502），
所以每一輪都計時：單次超過 SLOW_CALL_SECONDS 或連續失敗 PATH_MAX_ERRORS 次就停用到下一輪，
狀態放在 warmer 的 paths 裡，正式環境看一眼就知道哪條路能走、哪條路慢。

「有股期」純靜態比對 stock_groups.py 的「股期標的」族群，查詢成本趨近於零。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

from shioaji_contracts import contracts_fetch_status, contracts_info, full_stock_contract, is_full_contract
from stock_bar_bootstrap import _resolve_stock_contract
from stock_groups import FUTURES_GONE, STOCK_GROUPS

_FUTURES_UNDERLYING_CODES = frozenset(
    str(code).strip().upper() for code, _name in STOCK_GROUPS.get("股期標的", [])
) - frozenset(FUTURES_GONE)

logger = logging.getLogger("hanstock.trading_eligibility")
_cache_lock = threading.Lock()
_cache: dict[str, dict[str, Any]] = {}
_cache_day = ""
_warmer_started = False
_warmer_status: dict[str, Any] = {"lastRunAt": None, "resolved": 0, "unknown": 0, "rounds": 0, "credit": None, "paths": None}
_debug_cache: Optional[dict[str, Any]] = None
WARM_INTERVAL_SECONDS = max(30, int(os.getenv("HANSTOCK_ELIGIBILITY_WARM_SECONDS", "60")))
# 2026-12-08 正式環境：582 檔只有 126 檔知道能不能當沖（每日名單預告的旺矽標「當沖？」）。重開機後合約清單還沒好的那一輪，
# 只有融資券（信用額度查詢）有答案就被快取一整天，之後每一輪暖機都直接回快取、不再查 contracts.info。
# 改成：快取裡當沖還不知道的，背景暖機（deep）隔這麼久再查一次；請求路徑照舊只讀快取。contracts.info 讀的是登入時下載好的資料
# （正式環境計時 0 毫秒），而且還是有 SLOW_CALL_SECONDS／PATH_MAX_ERRORS 的停用機制。
DEEP_RETRY_SECONDS = max(60, int(os.getenv("HANSTOCK_ELIGIBILITY_DEEP_RETRY_SECONDS", "300")))
_deep_tried: dict[str, float] = {}   # 代號 → 上一次背景補查 contracts.info 的時間（monotonic）
# 背景查詢的單次耗時上限：超過就停用那條路到下一輪，避免一條慢路把整輪暖機拖住。
SLOW_CALL_SECONDS = max(0.5, float(os.getenv("HANSTOCK_ELIGIBILITY_SLOW_SECONDS", "5")))
PATH_MAX_ERRORS = 3
PATH_NAMES = ("info", "stocks")
DEBUG_CODE = os.getenv("HANSTOCK_ELIGIBILITY_DEBUG_CODE", "2330").strip().upper()
# 融資／融券以永豐「信用額度查詢」為準：credit_enquires 直接回每檔的融資成數（margin_loan_ratio）
# 與融券保證金成數（short_margin_ratio），成數大於 0 就是可融資／可融券，是券商本身的資料，
# 跟合約清單有沒有下載完、合約物件帶不帶餘額欄位都無關。每 30 分鐘查一輪、每次 50 檔。
CREDIT_REFRESH_SECONDS = max(300, int(os.getenv("HANSTOCK_CREDIT_ENQUIRE_SECONDS", "1800")))
CREDIT_BATCH_SIZE = 50
# 2026-12-26 例行檢查：沒開盤的日子（週末、假日）融資融券不會變，以前照樣每 30 分鐘查 12 批（一天 576 次永豐查詢）。
# 已經查到東西之後，沒開盤的日子改 6 小時一輪；開盤日（含開盤前、收盤後）照舊 30 分鐘，重新啟動後的第一輪也照舊馬上查。
CREDIT_REFRESH_CLOSED_SECONDS = max(CREDIT_REFRESH_SECONDS, int(os.getenv("HANSTOCK_CREDIT_ENQUIRE_CLOSED_SECONDS", "21600")))
_credit_cache: dict[str, dict[str, Any]] = {}
_credit_status: dict[str, Any] = {"lastRunAt": None, "resolved": 0, "batches": 0, "missing": 0, "error": None}
# None = 還沒查過；不能用 0.0，time.monotonic() 在剛開機的容器裡可能小於 30 分鐘，第一輪會被冷卻時間擋掉。
_credit_last_run: Optional[float] = None
_paths: dict[str, dict[str, Any]] = {}
TW_TZ = timezone(timedelta(hours=8))
# 合約清單是登入後在背景下載的，還沒下載完時 Contract 物件拿得到但欄位全是空白（day_trade 是空字串、
# 餘額是 0）。day_trade 有真的值（Yes／OnlyBuy／No）才算查到。
_POPULATED_DAY_TRADE = {"yes", "onlybuy", "no"}
_DAY_TRADE_ELIGIBLE = {"yes", "onlybuy"}
INFO_FIELDS = (
    "day_trade", "margin_loan_ratio", "short_margin_ratio", "margin_trading_balance", "short_selling_balance",
    "trading_suspended", "short_selling_suspended", "margin_shortable", "disposition_level", "attention_flag", "update_date",
)


def _enum_text(value: Any) -> str:
    raw = getattr(value, "value", value)
    return str(raw or "").strip().lower()


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    inner = getattr(value, "value", None)
    if inner is not None and inner is not value:
        return _jsonable(inner)
    return str(value)


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return int(value) if isinstance(value, bool) else None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _float_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return None
        return text in {"1", "true", "yes", "y", "t"}
    return bool(value)


_INFO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})")


def _date_text(value: Any) -> Optional[str]:
    """合約資料日期（update_date）→ 'YYYY-MM-DD'。新版 SDK 給 date、舊版給 '2026/12/04' 這種字串；看不懂回 None。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    match = _INFO_DATE_RE.match(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
    except ValueError:
        return None


def has_stock_futures(code: str) -> bool:
    return str(code).strip().upper() in _FUTURES_UNDERLYING_CODES


# ---------------------------------------------------------------------------
# 股票期貨種類（2026-10-16 使用者：K 線圖要標「有股期」「有小型股期」）
# 掃一遍永豐期貨合約，記下每檔標的有沒有標準型股期、小型股期；合約一天才變一次，幾小時掃一次就好。
# 2026-12-11：期貨不走永豐了 → 改看期交所股票期貨標的清單（每口股數分標準型／小型），永豐期貨合約只在總開關打開時當備援。
# ---------------------------------------------------------------------------
FUTURES_KIND_REFRESH_SECONDS = max(600, int(os.getenv("HANSTOCK_FUTURES_KIND_SECONDS", "21600")))
_futures_kinds: dict[str, dict[str, bool]] = {}
_futures_kinds_status: dict[str, Any] = {"lastRunAt": None, "underlyings": 0, "mini": 0, "error": None}
_futures_kinds_last_run: Optional[float] = None
_futures_kinds_taifex_failed_at: float = float("-inf")
FUTURES_KIND_TAIFEX_RETRY_SECONDS = 600


def _is_mini_futures(contract: Any) -> bool:
    """小型股票期貨：名稱有「小型」，或契約單位 100 股（標準型 2000 股）。跟 stock_futures_service 同一套判斷。"""
    if "小型" in str(getattr(contract, "name", "") or ""):
        return True
    for attr in ("unit", "contract_size", "multiplier"):
        value = _float_or_none(getattr(contract, attr, None))
        if value is not None and abs(value - 100.0) < 1e-9:
            return True
    return False


def _iter_futures_contracts(futures: Any) -> Iterable[Any]:
    """api.Contracts.Futures 是「商品類別 → 各月合約」兩層；兩層都用迭代取，取不到就略過。"""
    try:
        categories = list(futures)
    except Exception:  # noqa: BLE001
        return []
    out: list[Any] = []
    for category in categories:
        try:
            out.extend(list(category))
        except TypeError:
            out.append(category)
    return out


def _kinds_from_taifex(mapping: dict[str, dict[str, Any]]) -> dict[str, dict[str, bool]]:
    """期交所股票期貨標的清單 {股期代號: {code, name, shares}}：每口 2000 股（ETF 10000 單位）＝標準型，100 股（小型 ETF 1000 單位）＝小型。"""
    kinds: dict[str, dict[str, bool]] = {}
    for info in (mapping or {}).values():
        underlying = str((info or {}).get("code") or "").strip().upper()
        shares = _int_or_none((info or {}).get("shares")) or 0
        if not underlying or shares <= 0:
            continue
        entry = kinds.setdefault(underlying, {"regular": False, "mini": False})
        entry["regular" if shares >= 2000 else "mini"] = True
    return kinds


def _kinds_from_shioaji(service: Any) -> tuple[dict[str, dict[str, bool]], Optional[str]]:
    resolved_service = service if service is not None else _default_service()
    api = getattr(resolved_service, "api", None)
    futures = getattr(getattr(api, "Contracts", None), "Futures", None)
    if futures is None:
        return {}, "api 未登入或期貨合約還沒下載"
    kinds: dict[str, dict[str, bool]] = {}
    for contract in _iter_futures_contracts(futures):
        underlying = str(getattr(contract, "underlying_code", "") or "").strip().upper()
        if not underlying or not underlying[:4].isdigit():
            continue   # 指數、商品期貨沒有股票標的
        entry = kinds.setdefault(underlying, {"regular": False, "mini": False})
        entry["mini" if _is_mini_futures(contract) else "regular"] = True
    return kinds, (None if kinds else "期貨合約裡找不到股票期貨")


STORED_FUTURES_DAYS = 5


def _stored_futures_contracts() -> dict[str, dict[str, Any]]:
    """資料庫裡最近幾個交易日的股票期貨（stock_futures_daily，每晚收的那份），整理成跟期交所標的清單一樣的樣子。
    那張表只存有成交或有未平倉的合約，所以把最近 5 天併起來，少漏掉剛好某一天沒交易的。"""
    from database import get_connection
    from stock_futures_rank import stored_dates

    dates = stored_dates(STORED_FUTURES_DAYS)
    if not dates:
        return {}
    marks = ",".join("?" for _ in dates)
    with get_connection() as connection:
        rows = connection.execute(
            f"SELECT contract, stock_code, stock_name, MAX(shares) AS shares FROM stock_futures_daily "
            f"WHERE trade_date IN ({marks}) GROUP BY contract, stock_code",
            dates,
        ).fetchall()
    return {str(row["contract"]): {"code": row["stock_code"], "name": row["stock_name"], "shares": row["shares"]} for row in rows}


def refresh_futures_kinds(*, service: Any = None, force: bool = False,
                          taifex_contracts: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
                          stored_contracts: Optional[Callable[[], dict[str, dict[str, Any]]]] = None) -> dict[str, Any]:
    """2026-12-11：期貨不走永豐了 → 「有股期／有小型股期」改看期交所股票期貨標的清單（stock_futures_rank.contracts，12 小時快取）；
    永豐期貨合約（api.Contracts.Futures）只在期交所讀不到、而且永豐期貨總開關打開（SHIOAJI_FUTURES_ENABLED）時才用。"""
    global _futures_kinds_last_run, _futures_kinds_taifex_failed_at
    now = time.monotonic()
    # 資料庫那份備援：正式跑（兩個來源都沒有另外給）才用內建的；測試另外給了期交所的替身，就要連這個一起給才會用
    if stored_contracts is None and taifex_contracts is None:
        stored_contracts = _stored_futures_contracts
    if not force and _futures_kinds_last_run is not None and now - _futures_kinds_last_run < FUTURES_KIND_REFRESH_SECONDS:
        with _cache_lock:
            return dict(_futures_kinds_status)
    status: dict[str, Any] = {"lastRunAt": datetime.now(TW_TZ).isoformat(timespec="seconds"), "underlyings": 0, "mini": 0, "error": None,
                              "source": None}
    kinds: dict[str, dict[str, bool]] = {}
    if not force and taifex_contracts is None and now - _futures_kinds_taifex_failed_at < FUTURES_KIND_TAIFEX_RETRY_SECONDS:
        # 背景每分鐘跑一次；期交所那個網頁逾時 30 秒，抓不到 10 分鐘內不再試
        status["error"] = "期交所股票期貨標的剛剛抓不到，稍後再試"
    else:
        try:
            if taifex_contracts is None:
                from stock_futures_rank import contracts as taifex_contracts  # noqa: N813
            kinds = _kinds_from_taifex(taifex_contracts())
            status["source"] = "taifex"
            if not kinds:
                status["error"] = "期交所股票期貨標的清單是空的"
        except Exception as exc:  # noqa: BLE001
            _futures_kinds_taifex_failed_at = now
            status["error"] = f"期交所股票期貨標的抓不到：{type(exc).__name__}: {exc}"[:200]
            logger.warning("[Eligibility] 期交所股票期貨標的抓不到: %s", exc)
    if not kinds:
        from quote_features import shioaji_futures_enabled

        if shioaji_futures_enabled():
            try:
                kinds, error = _kinds_from_shioaji(service)
                status.update({"error": error, "source": "shioaji"})
            except Exception as exc:  # noqa: BLE001
                status["error"] = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("[Eligibility] 股票期貨種類查詢失敗: %s", exc)
    if kinds:
        _futures_kinds_last_run = now
        status.update({"underlyings": len(kinds), "mini": sum(1 for entry in kinds.values() if entry["mini"]), "error": None})
        with _cache_lock:
            _futures_kinds.clear()
            _futures_kinds.update(kinds)
    elif stored_contracts is not None:
        # 2026-12-26 例行檢查：重新啟動後期交所一直抓不到 → 全部股票「有沒有股期／小型股期」都是不知道（頁面上小型期的標籤整個不見）。
        # 手上還是空的才用資料庫那份頂著（已經有期交所給的就留著）；不記「查過了」，期交所照原本的步調繼續試，抓到就換掉。
        # error 照舊留著期交所的錯誤訊息，source 寫 stored：一看就知道現在是頂著用的。
        with _cache_lock:
            empty = not _futures_kinds
        if empty:
            try:
                stored = _kinds_from_taifex(stored_contracts())
            except Exception as exc:  # noqa: BLE001
                stored = {}
                logger.warning("[Eligibility] 資料庫的股票期貨清單讀不到: %s", exc)
            if stored:
                with _cache_lock:
                    _futures_kinds.clear()
                    _futures_kinds.update(stored)
                    _futures_kinds_status["source"] = "stored"
        with _cache_lock:
            if _futures_kinds and _futures_kinds_status.get("source") == "stored":
                status.update({"underlyings": len(_futures_kinds), "mini": sum(1 for entry in _futures_kinds.values() if entry["mini"]),
                               "source": "stored"})
    with _cache_lock:
        _futures_kinds_status.update(status)
        return dict(_futures_kinds_status)


def stock_futures_kinds(code: str) -> Optional[dict[str, bool]]:
    """{"regular": 有標準型股期, "mini": 有小型股期}；期貨合約還沒掃過回 None（不知道）。"""
    with _cache_lock:
        if not _futures_kinds:
            return None
        return dict(_futures_kinds.get(str(code).strip().upper(), {"regular": False, "mini": False}))


def futures_kinds_status() -> dict[str, Any]:
    with _cache_lock:
        return dict(_futures_kinds_status)


def _today() -> str:
    return datetime.now(TW_TZ).strftime("%Y-%m-%d")


def _default_service() -> Any:
    from quote_service import get_quote_service

    return get_quote_service()


# ---------------------------------------------------------------------------
# 背景查詢路徑的計時／停用
# ---------------------------------------------------------------------------
def _new_path() -> dict[str, Any]:
    return {"enabled": True, "calls": 0, "errors": 0, "maxMs": 0, "error": None, "disabledReason": None}


def _reset_paths() -> None:
    with _cache_lock:
        for name in PATH_NAMES:
            _paths[name] = _new_path()


def _path(name: str) -> dict[str, Any]:
    with _cache_lock:
        if name not in _paths:
            _paths[name] = _new_path()
        return _paths[name]


def _paths_snapshot() -> dict[str, Any]:
    with _cache_lock:
        return {name: dict(path) for name, path in _paths.items()}


def _timed(name: str, call: Callable[[], Any]) -> tuple[Any, bool]:
    """跑一次 call() 並記錄耗時／錯誤；太慢或連續失敗就停用這條路到下一輪。回 (結果, 是否成功)。"""
    path = _path(name)
    if not path["enabled"]:
        return None, False
    started = time.perf_counter()
    ok, result = True, None
    try:
        result = call()
    except Exception as exc:  # noqa: BLE001
        ok = False
        path["error"] = f"{type(exc).__name__}: {exc}"[:160]
    elapsed = time.perf_counter() - started
    path["calls"] += 1
    path["maxMs"] = max(int(path["maxMs"]), int(round(elapsed * 1000)))
    if elapsed > SLOW_CALL_SECONDS:
        path["enabled"] = False
        path["disabledReason"] = f"單次 {elapsed:.1f} 秒超過 {SLOW_CALL_SECONDS:g} 秒上限，這一輪停用"
    elif not ok:
        path["errors"] += 1
        if path["errors"] >= PATH_MAX_ERRORS:
            path["enabled"] = False
            path["disabledReason"] = f"連續失敗 {PATH_MAX_ERRORS} 次（{path['error']}），這一輪停用"
    else:
        path["errors"] = 0
    return result, ok


# ---------------------------------------------------------------------------
# 各來源的欄位解讀
# ---------------------------------------------------------------------------
def _read(obj: Any, name: str, mapping: Optional[dict[str, Any]] = None) -> Any:
    try:
        value = getattr(obj, name, None)
    except Exception:  # noqa: BLE001
        value = None
    if value is None and mapping:
        value = mapping.get(name)
    return value


def _as_mapping(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    method = getattr(obj, "dict", None)
    if callable(method):
        try:
            data = method()
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass
    return {}


def _fields_from_contract(contract: Any) -> dict[str, Any]:
    """完整合約（舊版 Contract／Stock）：day_trade 有值才算查到，餘額欄位照 0=不適用、非 0=適用解讀。"""
    if not is_full_contract(contract):
        return {}
    day_trade = _enum_text(getattr(contract, "day_trade", None))
    if day_trade not in _POPULATED_DAY_TRADE:
        return {}
    fields = {
        "marginable": bool(_int_or_none(getattr(contract, "margin_trading_balance", 0)) or 0),
        "shortable": bool(_int_or_none(getattr(contract, "short_selling_balance", 0)) or 0),
        "dayTradeEligible": day_trade in _DAY_TRADE_ELIGIBLE,
        "dayTrade": day_trade,
    }
    info_date = _date_text(getattr(contract, "update_date", None))
    if info_date:
        fields["infoDate"] = info_date
    return fields


def _fields_from_info(info: Any) -> dict[str, Any]:
    """contracts.info 的個股資訊列：成數欄位優先（融資成數／融券保證金成數 > 0 就是可；正式環境
    2026-09-22 看到的是小數 0.6／0.9，不是 60／90，所以用浮點數比較），沒有成數才看餘額；
    另外帶出處置等級、注意股、暫停交易。"""
    if info is None:
        return {}
    mapping = _as_mapping(info)
    fields: dict[str, Any] = {}
    day_trade = _enum_text(_read(info, "day_trade", mapping))
    if day_trade in _POPULATED_DAY_TRADE:
        fields["dayTradeEligible"] = day_trade in _DAY_TRADE_ELIGIBLE
        # 2026-12-04 每日名單：做空名單是現股當沖先賣，要分清楚 yes（可先賣）跟 onlybuy（只能先買後賣），所以原始值也留著
        fields["dayTrade"] = day_trade
    info_date = _date_text(_read(info, "update_date", mapping))
    if info_date:
        fields["infoDate"] = info_date   # 這一列是券商哪一天的資料（隔天開盤前可能還是前一個交易日的）
    loan_ratio = _float_or_none(_read(info, "margin_loan_ratio", mapping))
    short_ratio = _float_or_none(_read(info, "short_margin_ratio", mapping))
    if loan_ratio is not None:
        fields["marginable"] = loan_ratio > 0
    elif "dayTradeEligible" in fields:
        balance = _int_or_none(_read(info, "margin_trading_balance", mapping))
        if balance is not None:
            fields["marginable"] = balance != 0
    if short_ratio is not None:
        fields["shortable"] = short_ratio > 0 and not bool(_bool_or_none(_read(info, "short_selling_suspended", mapping)))
    elif "dayTradeEligible" in fields:
        balance = _int_or_none(_read(info, "short_selling_balance", mapping))
        if balance is not None:
            fields["shortable"] = balance != 0
    level = _int_or_none(_read(info, "disposition_level", mapping))
    if level is not None:
        fields["dispositionLevel"] = level
    attention = _bool_or_none(_read(info, "attention_flag", mapping))
    if attention is not None:
        fields["attention"] = attention
    suspended = _bool_or_none(_read(info, "trading_suspended", mapping))
    if suspended is not None:
        fields["tradingSuspended"] = suspended
    # 2026-12-05 每日名單複查：暫停融券（停券）的時候現股當沖不能先賣，做空名單的「可當沖」不能只看 day_trade，這個也留著
    short_suspended = _bool_or_none(_read(info, "short_selling_suspended", mapping))
    if short_suspended is not None:
        fields["shortSellingSuspended"] = short_suspended
    # 2026-12-26 複查：正式環境的個股資訊列沒有 short_selling_suspended（讀到的是空的），券商給的是 margin_shortable（能不能融券賣出）。
    # 先原樣留著，要不要拿它判停券由 market_short_rule() 對過信用額度查詢的結果再決定（見那裡的說明）。
    margin_shortable = _bool_or_none(_read(info, "margin_shortable", mapping))
    if margin_shortable is not None:
        fields["marginShortable"] = margin_shortable
    return fields


def _merge_missing(target: dict[str, Any], fields: dict[str, Any]) -> None:
    for key, value in fields.items():
        if target.get(key) is None:
            target[key] = value


# ---------------------------------------------------------------------------
# 信用額度查詢（融資券）
# ---------------------------------------------------------------------------
def _credit_flags(row: Any) -> tuple[bool, bool]:
    mapping = _as_mapping(row)

    def _num(name: str) -> float:
        return _float_or_none(_read(row, name, mapping)) or 0.0

    # 成數可能是 60／90 也可能是 0.6／0.9（個股資訊列就是小數），一律用浮點數比較；
    # 額度單位（margin_unit／short_unit）當天用完會是 0，所以成數與單位任一個 > 0 就算可。
    marginable = _num("margin_loan_ratio") > 0 or _num("margin_unit") > 0
    shortable = _num("short_margin_ratio") > 0 or _num("short_unit") > 0
    return marginable, shortable


def _credit_refresh_seconds(now_tw: Optional[datetime] = None) -> float:
    """信用額度多久查一輪：沒開盤的日子、而且上一輪完整查到 → 6 小時；其他（開盤日、還沒查到、上一輪出錯或有哪一批整批沒回、日曆讀不到）→ 30 分鐘。"""
    with _cache_lock:
        clean = bool(_credit_cache) and _credit_status.get("error") is None and not _credit_status.get("emptyBatches")
    if not clean:   # 重新啟動後第一輪只回一半的話，沒回的那些要照 30 分鐘再問，不能等 6 小時
        return CREDIT_REFRESH_SECONDS
    try:
        from trading_days import is_trading_day

        return CREDIT_REFRESH_SECONDS if is_trading_day((now_tw or datetime.now(TW_TZ)).date()) else CREDIT_REFRESH_CLOSED_SECONDS
    except Exception:  # noqa: BLE001
        return CREDIT_REFRESH_SECONDS


def refresh_credit_flags(codes: Iterable[str], *, service: Any = None, force: bool = False) -> dict[str, Any]:
    """用 credit_enquires 批次查融資券可否，填進 _credit_cache；未登入或 API 沒這個方法就略過。"""
    global _credit_last_run
    now = time.monotonic()
    if not force and _credit_last_run is not None and now - _credit_last_run < _credit_refresh_seconds():
        with _cache_lock:
            return dict(_credit_status)
    _credit_last_run = now
    status: dict[str, Any] = {
        "lastRunAt": datetime.now(TW_TZ).isoformat(timespec="seconds"), "resolved": 0, "batches": 0, "missing": 0,
        "missingSample": [], "emptyBatches": 0, "error": None,
    }
    try:
        resolved_service = service if service is not None else _default_service()
        api = getattr(resolved_service, "api", None)
        enquire = getattr(api, "credit_enquires", None)
        if api is None or not callable(enquire):
            status["error"] = "api 未登入或沒有 credit_enquires"
        else:
            contracts = []
            requested: list[str] = []
            for code in codes:
                code = str(code).strip().upper()
                contract = _resolve_stock_contract(resolved_service, code)
                if contract is not None:
                    contracts.append(contract)
                    requested.append(code)
            found: dict[str, dict[str, Any]] = {}
            for start in range(0, len(contracts), CREDIT_BATCH_SIZE):
                batch = contracts[start:start + CREDIT_BATCH_SIZE]
                try:
                    rows = enquire(batch, timeout=30000)
                except TypeError:
                    rows = enquire(batch)
                status["batches"] += 1
                if not rows:
                    status["emptyBatches"] += 1     # 整批沒回（不是「這檔券商信用表沒有」）：這一輪不算完整
                for row in rows or []:
                    code = str(_read(row, "stock_id", _as_mapping(row)) or "").strip().upper()
                    if not code:
                        continue
                    marginable, shortable = _credit_flags(row)
                    found[code] = {"marginable": marginable, "shortable": shortable, "updatedAt": status["lastRunAt"]}
            status["resolved"] = len(found)
            # 查成功但沒回這檔：可能是券商信用表沒有這檔（不可融資券），先維持原判讀，把代號列出來對照。
            missing = [code for code in requested if code not in found] if found else []
            status["missing"] = len(missing)
            status["missingSample"] = missing[:10]
            if found:
                with _cache_lock:
                    # 2026-12-26 複查：這一輪沒問的代號（前幾天上過名單、今天不在了）不能留著幾天前的結果——
                    # 全市場那一輪現在每天都會查到它，舊的信用資料會蓋掉當天的個股資訊。這一輪有問、只是沒回的照舊留著。
                    asked = set(requested)
                    for stale in [code for code in _credit_cache if code not in asked]:
                        _credit_cache.pop(stale, None)
                    _credit_cache.update(found)
    except Exception as exc:  # noqa: BLE001
        status["error"] = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("[Eligibility] 信用額度查詢失敗: %s", exc)
    with _cache_lock:
        _credit_status.update(status)
        return dict(_credit_status)


def _apply_credit_to_cache() -> None:
    """信用額度剛更新過：已快取的每檔直接覆蓋融資券旗標，不用重新查合約。"""
    with _cache_lock:
        for code, entry in _cache.items():
            credit = _credit_cache.get(code)
            if credit:
                entry["marginable"] = credit["marginable"]
                entry["shortable"] = credit["shortable"]


# ---------------------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------------------
def _empty_result(code: str) -> dict[str, Any]:
    return {
        "marginable": None, "shortable": None, "dayTradeEligible": None, "hasStockFutures": has_stock_futures(code),
        "dispositionLevel": None, "source": None,
        "dayTrade": None,   # yes＝可先買也可先賣、onlybuy＝只能先買後賣、no＝不能現股當沖；None＝還不知道
        "infoDate": None,   # 上面那些是券商哪一天的資料（'YYYY-MM-DD'）
    }


def get_trading_eligibility(code: str, *, service: Any = None, deep: bool = False, refresh: bool = False) -> dict[str, Any]:
    """回傳 {marginable, shortable, dayTradeEligible, hasStockFutures, dispositionLevel, source, dayTrade, infoDate}。

    同一個交易日內不會變動，查到就快取供高頻呼叫重複使用。dayTradeEligible 對 Yes（可雙向）跟
    OnlyBuy（限先買後賣）都視為可當沖；需要嚴格區分的呼叫端讀 dayTrade（yes／onlybuy／no），
    infoDate 是券商那份資料的日期。

    deep=False（請求路徑、訊號標註）只讀合約物件本身，成本趨近零；deep=True（背景暖機）才會走
    contracts.info 與 Contracts.Stocks 這兩條成本未知、有計時／停用機制的路。
    refresh=True（只給背景暖機、要配 deep=True）：已經查到的也重讀一次個股資訊（券商隔天早上才換成新的一天）；
    這一次沒讀到個股資訊就留著原本那一份，不會被比較差的來源蓋掉。"""
    global _cache_day
    code = str(code).strip().upper()
    today = _today()
    with _cache_lock:
        if _cache_day != today:  # 每個交易日重新查一次，融資券狀態每天都可能變
            _cache.clear()
            _deep_tried.clear()
            _cache_day = today
        cached = _cache.get(code)
        # 2026-12-08：只有融資券、當沖還不知道的快取，背景暖機隔 DEEP_RETRY_SECONDS 再補查一次（不然整天都是「不知道」）
        recheck = (deep and cached is not None and cached.get("dayTradeEligible") is None
                   and time.monotonic() - _deep_tried.get(code, float("-inf")) >= DEEP_RETRY_SECONDS)
    if cached is not None and not recheck and not (refresh and deep):
        return dict(cached)

    result = _empty_result(code)
    sources: list[str] = []
    try:
        resolved_service = service if service is not None else _default_service()
        api = getattr(resolved_service, "api", None)
        contract = _resolve_stock_contract(resolved_service, code)
        fields = _fields_from_contract(contract)
        if fields:
            result.update(fields)
            sources.append("contract")
        if deep and contract is not None and api is not None and result["dayTradeEligible"] is None:
            with _cache_lock:
                _deep_tried[code] = time.monotonic()
            info, ok = _timed("info", lambda: contracts_info(api, contract))
            fields = _fields_from_info(info) if ok else {}
            if fields:
                _merge_missing(result, fields)
                sources.append("info")
            if result["dayTradeEligible"] is None:
                full, ok = _timed("stocks", lambda: full_stock_contract(api, code))
                fields = _fields_from_contract(full) if ok else {}
                if fields:
                    _merge_missing(result, fields)
                    sources.append("stocks")
    except Exception:  # noqa: BLE001
        pass

    # 融資／融券以信用額度查詢為準（券商資料），合約欄位只是備援。
    with _cache_lock:
        credit = _credit_cache.get(code)
    if credit:
        result["marginable"] = credit["marginable"]
        result["shortable"] = credit["shortable"]
        sources.append("credit")
    result["source"] = "+".join(sources) or None
    if refresh and cached is not None and "info" in str(cached.get("source") or "") and "info" not in sources:
        return dict(cached)   # 重讀沒讀到個股資訊（這條路暫時停用、券商沒回）：原本那一份比較準，留著

    # 沒查到（未登入、合約清單還沒下載完、欄位空白）就不快取：回 None 代表「還不知道」，下次再查。
    if result["dayTradeEligible"] is not None or result["marginable"] is not None:
        with _cache_lock:
            _cache[code] = dict(result)
    return result


def clear_trading_eligibility_cache() -> None:
    global _credit_last_run, _debug_cache
    with _cache_lock:
        _cache.clear()
        _deep_tried.clear()
        _market_reread.clear()
        _credit_cache.clear()
        _credit_status.update({"lastRunAt": None, "resolved": 0, "batches": 0, "missing": 0, "error": None})
        _debug_cache = None
    _credit_last_run = None
    _reset_paths()


def peek_trading_eligibility(code: str) -> Optional[dict[str, Any]]:
    """只讀快取、不查合約：給要一次回幾百檔的端點用，請求路徑不能卡在合約清單下載上。"""
    code = str(code).strip().upper()
    with _cache_lock:
        if _cache_day != _today():
            return None
        cached = _cache.get(code)
    return dict(cached) if cached is not None else None


# ---------------------------------------------------------------------------
# 診斷
# ---------------------------------------------------------------------------
def inspect_contract(code: str, *, service: Any = None) -> dict[str, Any]:
    """真的去問 Shioaji：這檔合約原始欄位長什麼樣、contracts.info 回什麼、Contracts.Stocks 有沒有。
    只給背景暖機（結果放進 contract_debug 的快取）跟測試用，不要在請求路徑呼叫。"""
    code = str(code).strip().upper()
    info: dict[str, Any] = {
        "code": code, "contractsStatus": None, "contract": None, "info": None, "fullContract": None, "credit": None,
        "cached": None, "inspectedAt": datetime.now(TW_TZ).isoformat(timespec="seconds"),
    }
    try:
        resolved_service = service if service is not None else _default_service()
        api = getattr(resolved_service, "api", None)
        info["contractsStatus"] = contracts_fetch_status(api)
        contract = _resolve_stock_contract(resolved_service, code)
        if contract is not None:
            info["contract"] = {
                "type": type(contract).__name__,
                "full": is_full_contract(contract),
                "day_trade": _enum_text(getattr(contract, "day_trade", None)),
                "margin_trading_balance": _jsonable(getattr(contract, "margin_trading_balance", None)),
                "short_selling_balance": _jsonable(getattr(contract, "short_selling_balance", None)),
                "update_date": _jsonable(getattr(contract, "update_date", None)),
            }
            if api is not None:
                row, ok = _timed("info", lambda: contracts_info(api, contract))
                if ok and row is not None:
                    mapping = _as_mapping(row)
                    info["info"] = {"type": type(row).__name__}
                    info["info"].update({name: _jsonable(_read(row, name, mapping)) for name in INFO_FIELDS})
                elif not ok:
                    info["info"] = {"error": _path("info").get("disabledReason") or _path("info").get("error")}
                full, ok = _timed("stocks", lambda: full_stock_contract(api, code))
                info["fullContract"] = type(full).__name__ if full is not None else None
                if not ok:
                    info["fullContractError"] = _path("stocks").get("disabledReason") or _path("stocks").get("error")
        with _cache_lock:
            info["credit"] = dict(_credit_cache.get(code) or {}) or None
            info["cached"] = dict(_cache.get(code) or {}) or None
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"[:200]
    return info


def contract_debug(code: str = "") -> dict[str, Any]:
    """給 /api/hub/stock-flags 的診斷用：回背景暖機上一輪 inspect_contract 的結果，不碰 Shioaji。"""
    with _cache_lock:
        snapshot = dict(_debug_cache) if _debug_cache else None
    if snapshot:
        return snapshot
    return {"code": str(code or DEBUG_CODE).strip().upper(), "pending": True, "note": "背景暖機第一輪還沒跑完，稍後再看"}


# ---------------------------------------------------------------------------
# 背景暖機
# ---------------------------------------------------------------------------
def warm_trading_eligibility(codes: Iterable[str], *, service: Any = None) -> dict[str, Any]:
    """把一批代號查過、填進快取；查不到（合約清單還沒下載完）的下一輪再試。"""
    global _debug_cache
    codes = [str(code).strip().upper() for code in codes if str(code).strip()]
    _reset_paths()
    credit_status = refresh_credit_flags(codes, service=service)
    _apply_credit_to_cache()
    refresh_futures_kinds(service=service)
    resolved = unknown = 0
    for code in codes:
        try:
            info = get_trading_eligibility(code, service=service, deep=True)
        except Exception:  # noqa: BLE001
            info = {"marginable": None, "dayTradeEligible": None}
        if info.get("marginable") is None and info.get("dayTradeEligible") is None:
            unknown += 1
        else:
            resolved += 1
    debug_code = DEBUG_CODE if DEBUG_CODE in codes else (codes[0] if codes else "")
    debug = inspect_contract(debug_code, service=service) if debug_code else None
    status = {
        "lastRunAt": datetime.now(TW_TZ).isoformat(timespec="seconds"), "resolved": resolved, "unknown": unknown,
        "credit": credit_status, "paths": _paths_snapshot(),
    }
    with _cache_lock:
        _warmer_status.update(status)
        _warmer_status["rounds"] = int(_warmer_status.get("rounds") or 0) + 1
        _debug_cache = debug
    return status


# 2026-12-26 使用者：選股頁的 K 線圖也要標這一檔能不能融資、融券、現股當沖（選股是全市場選的，大多數不在 67 個族群裡，
# 原本只有族群那五百多檔查得到）。全市場剩下的那一千多檔只讀登入時下載好的個股資訊（contracts.info，正式環境計時 0 毫秒），
# **不查信用額度**（credit_enquires 是要問券商的，不為了這個多問）；一輪最多查 MARKET_BATCH 檔，沒查完的下一輪接著查，
# 查到的跟族群那些放同一份快取（一天一份）。
MARKET_BATCH = max(50, int(os.getenv("HANSTOCK_ELIGIBILITY_MARKET_BATCH", "400")))
_market_status: dict[str, Any] = {"lastRunAt": None, "total": 0, "known": 0, "tried": 0, "resolved": 0, "refreshed": 0, "error": None}
_market_provider: Optional[Callable[[], Iterable[str]]] = None
# 2026-12-26 複查：過了半夜快取清掉、幾分鐘內就用券商「前一個交易日」的個股資訊重新填滿，之後整天不再讀——券商早上換成當天的
# 資料（停資、停券、處置、注意、能不能當沖都可能變）就看不到。資料日期不是今天的，每隔這麼久重讀一次（個股資訊是本機的、不花額度）。
MARKET_REFRESH_SECONDS = max(300, int(os.getenv("HANSTOCK_ELIGIBILITY_MARKET_REFRESH_SECONDS", "1800")))
_market_reread: dict[str, float] = {}
SHORT_RULE_MIN_SAMPLES = 50


def warm_market_eligibility(codes: Iterable[str], *, service: Any = None, limit: Optional[int] = None) -> dict[str, Any]:
    """全市場（族群以外）的可交易條件：今天還沒查到的，一輪最多查 limit 檔；已經查到的不重查——
    除非那一份是前一個交易日的（見 MARKET_REFRESH_SECONDS），用這一輪剩下的名額重讀。"""
    wanted = sorted({str(code).strip().upper() for code in codes if str(code).strip()})
    cap = MARKET_BATCH if limit is None else max(0, int(limit))
    status: dict[str, Any] = {
        "lastRunAt": datetime.now(TW_TZ).isoformat(timespec="seconds"), "total": len(wanted), "known": 0, "tried": 0,
        "resolved": 0, "refreshed": 0, "error": None,
    }
    try:
        today, now = _today(), time.monotonic()
        pending: list[str] = []
        stale: list[str] = []
        for code in wanted:
            cached = peek_trading_eligibility(code)
            if cached is None:
                pending.append(code)
            elif cached.get("infoDate") != today and now - _market_reread.get(code, float("-inf")) >= MARKET_REFRESH_SECONDS:
                stale.append(code)
        status["known"] = len(wanted) - len(pending)
        work = [(code, False) for code in pending[:cap]]
        work += [(code, True) for code in stale[:max(0, cap - len(work))]]
        for code, again in work:
            # 只讀個股資訊這一條。它這一輪被停用（太慢或連續出錯）就整輪停：另一條（完整合約）的融資融券是用餘額猜的，
            # 族群那些有信用額度查詢蓋過去，全市場這些沒有，猜錯會整天標成停資／停券。
            if not _path("info").get("enabled", True):
                status["error"] = "合約資訊這一輪被停用（太慢或連續出錯），下一輪再查"
                break
            status["tried"] += 1
            if again:
                _market_reread[code] = now
            try:
                info = get_trading_eligibility(code, service=service, deep=True, refresh=again)
            except Exception:  # noqa: BLE001
                continue
            if again:
                status["refreshed"] += 1
            elif info.get("marginable") is not None or info.get("dayTradeEligible") is not None:
                status["resolved"] += 1
        status["known"] += status["resolved"]
    except Exception as exc:  # noqa: BLE001
        status["error"] = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("[Eligibility] 全市場可交易條件查詢失敗: %s", exc)
    with _cache_lock:
        _market_status.update(status)
        return dict(_market_status)


def market_short_rule() -> dict[str, Any]:
    """個股資訊的 margin_shortable（能不能融券賣出）可不可以拿來判全市場那些股票的停券。

    它在券商的型別裡是一定有值的 bool，沒填的時候可能就是 False，不能直接信；族群那些股票同時有信用額度查詢的結果
    （券商說了算），拿兩邊對：對得上的夠多（至少 MIN 檔、九成五以上一樣）才用，不然只看融券成數（原本的做法）。"""
    with _cache_lock:
        pairs = [(bool(entry.get("shortable")), bool(entry.get("marginShortable"))) for entry in _cache.values()
                 if "credit" in str(entry.get("source") or "") and entry.get("marginShortable") is not None
                 and entry.get("shortable") is not None]
    total = len(pairs)
    agree = sum(1 for credit, flag in pairs if credit == flag)
    return {"samples": total, "agree": agree, "use": total >= SHORT_RULE_MIN_SAMPLES and agree >= total * 0.95}


def market_eligibility_status() -> dict[str, Any]:
    with _cache_lock:
        return dict(_market_status)


def trading_eligibility_warmer_status() -> dict[str, Any]:
    with _cache_lock:
        return dict(_warmer_status)


def start_trading_eligibility_warmer(codes_provider: Callable[[], Iterable[str]],
                                     market_provider: Optional[Callable[[], Iterable[str]]] = None) -> bool:
    """背景每分鐘把全部族群代號查一輪：登入後合約清單下載完成前查到的是空白（不快取），
    之後幾輪內就會填滿；端點只讀快取，不會因為合約清單還在下載而卡住回 502。
    market_provider 有給的話，族群那一輪查完接著補全市場其他股票（只讀合約資訊、不查信用額度，見 warm_market_eligibility）。"""
    global _warmer_started, _market_provider
    with _cache_lock:
        if market_provider is not None:
            _market_provider = market_provider   # 背景已經在跑也照樣記下來（先被只給族群的那個呼叫啟動時，全市場才補得上）
        if _warmer_started:
            return False
        _warmer_started = True

    def _loop() -> None:
        while True:
            try:
                warm_trading_eligibility(list(codes_provider()))
            except Exception:  # noqa: BLE001
                logger.exception("[Eligibility] 背景更新失敗")
            provider = _market_provider
            if provider is not None:
                try:
                    warm_market_eligibility(list(provider()))
                except Exception:  # noqa: BLE001
                    logger.exception("[Eligibility] 全市場背景更新失敗")
            time.sleep(WARM_INTERVAL_SECONDS)

    threading.Thread(target=_loop, name="hanstock-eligibility-warmer", daemon=True).start()
    return True
