"""證交所即時報價的備援：從 tw-groups Worker 的 /api/ic-quotes 拿（2026-12-03 使用者：首頁「週轉率觀察」盤中拿到的是昨天的資料）。

Railway 這台直接問證交所 MIS（mis.twse.com.tw）常常整批問不到（週轉率排行抓不到 300 檔就退回昨天的官方日K），
Cloudflare Worker 那邊問得到：Worker 一次接 400 檔、自己問證交所，結果在 Cloudflare 邊緣快取 30 秒（批次切法固定就大家共用）。
回的格式跟 grail_radar.fetch_live_bars 一樣：{代號: {date, time, open, high, low, close, volume(張), prevClose, via}}，價格是委買委賣取中間的多一個 mid；
今天還沒成交過（沒有開盤價）的不回。
"""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable

logger = logging.getLogger("hanstock.worker_quotes")
WORKER_BASE = os.getenv("TW_GROUPS_BASE_URL", "https://tw-groups.judystock.workers.dev").rstrip("/")
BATCH = 400          # Worker /api/ic-quotes 一次最多 400 檔
WORKERS = 3
TIMEOUT_SECONDS = 30


def _default_fetcher(url: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "HanStock/1.0 (+https://tw-groups.judystock.workers.dev)",   # Worker 擋 Python 預設的 User-Agent
    })
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
        return json.load(response)


def _pos(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def fetch_live_bars(codes: Iterable[str], *, fetcher: Callable[[str], Any] | None = None) -> dict[str, dict[str, Any]]:
    call = fetcher or _default_fetcher
    wanted = sorted({str(c).strip().upper() for c in codes if str(c).strip()})
    batches = [wanted[k:k + BATCH] for k in range(0, len(wanted), BATCH)]

    def one(batch: list[str]) -> Any:
        return call(f"{WORKER_BASE}/api/ic-quotes?{urllib.parse.urlencode({'codes': ','.join(batch)}, safe=',')}")

    out: dict[str, dict[str, Any]] = {}
    errors = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for future in [pool.submit(one, b) for b in batches]:
            try:
                payload = future.result()
            except Exception:  # noqa: BLE001
                errors += 1
                continue
            if not isinstance(payload, dict):
                continue
            day, at = payload.get("quoteDate") or None, payload.get("quoteTime") or None
            for code, q in (payload.get("quotes") or {}).items():
                if not isinstance(q, dict):
                    continue
                opening, high, low, price = _pos(q.get("open")), _pos(q.get("high")), _pos(q.get("low")), _pos(q.get("price"))
                if opening is None or high is None or low is None or price is None:
                    continue
                mid = q.get("mid") if isinstance(q.get("mid"), list) and len(q["mid"]) == 2 else None
                out[str(code).upper()] = {
                    "date": day, "time": at, "open": opening, "high": high, "low": low, "close": min(max(price, low), high),
                    "volume": float(_pos(q.get("volume")) or 0), "prevClose": _pos(q.get("prevClose")), "via": "worker",
                    **({"mid": mid} if mid and all(map(_pos, mid)) else {}),
                }
    if errors:
        logger.warning("Worker 即時報價 %d/%d 批抓不到", errors, len(batches))
    return out
