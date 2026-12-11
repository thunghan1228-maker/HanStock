"""股期近月報價（永豐 Snapshot）：2026-12-03 使用者的自選股放了幾十檔股票期貨／小型股期近月（照 XQ：FIPJF*1 台光電期近月），要有即時報價。

期交所 MIS 擋後端、Worker 也打不進去，所以這裡用永豐 Snapshot：每個商品取近月連續合約（<商品代號>R1，例 PJFR1、QFFR1），
一次一批抓成交價／漲跌／量／開高低；不佔即時訂閱名額（跟股票期貨價格板同一條共享連線）。同一組代號 15 秒內共用。
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

TW_TZ = timezone(timedelta(hours=8))
CACHE_SECONDS = 15
CONTRACT_RECHECK_SECONDS = 1800   # R1 會跟著換月：半小時重查一次合約
SNAPSHOT_CHUNK = 200
MAX_CIDS = 300
_CID = re.compile(r"^[A-Z]{2}F$")

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_contracts: dict[str, tuple[Any, float]] = {}


def normalize_cids(cids: Iterable[str]) -> list[str]:
    out = sorted({str(c or "").strip().upper() for c in cids if _CID.match(str(c or "").strip().upper())})
    return out[:MAX_CIDS]


def _contract_of(api: Any, cid: str, lookup: Callable[[Any, str], Any], now: float) -> Any:
    hit = _contracts.get(cid)
    if hit and now - hit[1] < CONTRACT_RECHECK_SECONDS:
        return hit[0]
    try:
        contract = lookup(api, cid + "R1")
    except Exception:  # noqa: BLE001
        contract = None
    if contract is not None:
        _contracts[cid] = (contract, now)
        return contract
    return hit[0] if hit else None


def compute_snapshots(api: Any, cids: Iterable[str], *, lookup: Optional[Callable[[Any, str], Any]] = None, now: Optional[float] = None) -> dict[str, Any]:
    from stock_futures_board import _num, _quote_from_snapshot

    if lookup is None:
        from futures_bar_bootstrap import _lookup_api_contract as lookup  # noqa: N813
    now = time.time() if now is None else now
    wanted = normalize_cids(cids)
    pairs = [(cid, c) for cid in wanted for c in [_contract_of(api, cid, lookup, now)] if c is not None]
    quotes: dict[str, Any] = {}
    failed = 0
    for start in range(0, len(pairs), SNAPSHOT_CHUNK):
        chunk = pairs[start:start + SNAPSHOT_CHUNK]
        try:
            snaps = list(api.snapshots([contract for _cid, contract in chunk]) or [])
        except Exception:  # noqa: BLE001
            failed += 1
            continue
        by_code = {str(getattr(s, "code", "") or "").strip().upper(): s for s in snaps}
        for index, (cid, contract) in enumerate(chunk):
            snap = (by_code.get(str(getattr(contract, "code", "") or "").strip().upper())
                    or by_code.get(str(getattr(contract, "target_code", "") or "").strip().upper()))
            if snap is None and len(snaps) == len(chunk):
                snap = snaps[index]
            quote = _quote_from_snapshot(snap) if snap is not None else None
            if quote is None:
                continue
            quote.update({
                "open": _num(getattr(snap, "open", None)), "high": _num(getattr(snap, "high", None)), "low": _num(getattr(snap, "low", None)),
                "futuresCode": str(getattr(contract, "target_code", "") or getattr(contract, "code", "") or ""),
            })
            quotes[cid] = quote
    if pairs and failed * SNAPSHOT_CHUNK >= len(pairs):
        raise RuntimeError("股期 Snapshot 全部失敗")
    return {"status": "ok", "requested": len(wanted), "resolved": len(pairs), "count": len(quotes), "quotes": quotes,
            "generatedAt": datetime.now(TW_TZ).isoformat(timespec="seconds")}


def get_sf_snapshots(cids: Iterable[str]) -> dict[str, Any]:
    wanted = normalize_cids(cids)
    if not wanted:
        raise ValueError("要給股期商品代號（兩個英文字母＋F，例 PJF、QFF）")
    from quote_features import SHIOAJI_FUTURES_DISABLED_MESSAGE, shioaji_futures_enabled

    if not shioaji_futures_enabled():
        # 2026-12-11：期貨不走永豐了；端點那層已經先回 410，這裡再擋一次（不拿共享連線、不打 Snapshot）
        return {"status": "disabled", "enabled": False, "reason": SHIOAJI_FUTURES_DISABLED_MESSAGE, "quotes": {}}
    key = ",".join(wanted)
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
    from stock_futures_service import get_stock_futures_quote_service

    value = compute_snapshots(get_stock_futures_quote_service().snapshot_api(), wanted)
    with _lock:
        if len(_cache) > 64:
            _cache.clear()
        _cache[key] = (time.monotonic(), value)
    return value
