"""櫃買指數的官方收盤（2027-01-01）。

即時 Hub 的 K 棒只到 13:30 以前，收盤集合競價（13:30）撮出來的最後一筆指數不在裡面：
2026-12-31 最後一根 5 分 K 收 302.66，官方收盤是 302.22；隔天的昨收也跟著偏，漲跌幅一整天差 0.1～0.15 個百分點。
這裡問前端網站的櫃買日 K（來源是 FinMind 的官方開高低收），把每天最後一根 K 棒的收盤換成官方收盤。
不直接問櫃買中心：從 Railway 出去會被擋（403，disposition_stocks.py 同一個情形）。
問不到、或當天的還沒來（傍晚以後才有）：照舊用最後一根 K 棒，不影響原本的功能。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from otc_index import TW_TZ, taipei_minute_of_day, taipei_trade_date

logger = logging.getLogger("hanstock.otc_index_official")

DAILY_URL = os.getenv("TW_GROUPS_BASE_URL", "https://tw-groups.judystock.workers.dev").rstrip("/") + "/api/idx-bars/otc?tf=1d"
RETRY_SECONDS = 600          # 當天的還沒來、或問失敗：隔 10 分鐘再問
LAST_BAR_MINUTE = 13 * 60 + 25   # 當天最後一根 5 分 K（13:25～13:30）；1 分 K 是 13:25～13:29 其中最後一根
CLOSE_PUBLISHED_MINUTE = 13 * 60 + 31
MAX_GAP = 0.03               # 跟最後一根 K 棒差超過 3% 就當成資料有問題，不採用

_lock = threading.Lock()
_closes: dict[str, float] = {}
_asked: dict[str, float] = {}     # {"at": 上次問的時間（monotonic）}
_thread: Optional[threading.Thread] = None


def parse_daily(payload: Any) -> dict[str, float]:
    """日 K → {交易日: 收盤}。標著 live 的那根是用即時 K 棒拼的，還不是官方收盤，不收。"""
    out: dict[str, float] = {}
    for row in (payload.get("bars") if isinstance(payload, dict) else None) or []:
        try:
            day, close = str(row["ts"])[:10], float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if not row.get("live") and len(day) == 10 and close > 0:
            out[day] = close
    return out


def _fetch(url: str) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})   # 網站擋 Python 預設的 User-Agent
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def refresh(fetcher: Callable[[str], Any] | None = None) -> int:
    """問一次日 K；回傳新知道的天數。失敗就下次再問。"""
    try:
        got = parse_daily((fetcher or _fetch)(DAILY_URL))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[OTC Index] 官方收盤沒問到: %s", exc)
        return 0
    with _lock:
        added = sum(1 for day in got if day not in _closes)
        _closes.update(got)
    return added


def _expected(day: str, now: datetime) -> bool:
    """這一天的官方收盤應該有了嗎（今天的要等 13:31 以後）。"""
    today = now.strftime("%Y-%m-%d")
    return day < today or (day == today and now.hour * 60 + now.minute >= CLOSE_PUBLISHED_MINUTE)


def ensure(days: Iterable[str], now: datetime | None = None) -> bool:
    """有哪一天還沒有官方收盤就在背景問一次，不擋住請求；回傳這次有沒有去問。"""
    global _thread
    now = now or datetime.now(TW_TZ)
    with _lock:
        clock = time.monotonic()
        if all(d in _closes or not _expected(d, now) for d in days) or clock - _asked.get("at", float("-inf")) < RETRY_SECONDS:
            return False
        if _thread is not None and _thread.is_alive():
            return False
        _asked["at"] = clock
        _thread = threading.Thread(target=refresh, name="hanstock-otc-official-close", daemon=True)
        _thread.start()
    return True


def close_of(day: str, now: datetime | None = None) -> Optional[float]:
    """已經知道的官方收盤；今天 13:31 以前一律沒有。"""
    if not _expected(day, now or datetime.now(TW_TZ)):
        return None
    with _lock:
        return _closes.get(day)


def with_official_close(bars: list[dict[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    """每天最後一根（13:25 以後的）收盤換成官方收盤，高低跟著撐開；其他欄位、沒有官方收盤的日子都不動。不改傳進來的那份。"""
    now = now or datetime.now(TW_TZ)
    out = list(bars)
    last: dict[str, int] = {}
    for i, bar in enumerate(out):
        last[taipei_trade_date(int(bar["ts"]))] = i
    ensure(last, now)
    for day, i in last.items():
        bar = out[i]
        if taipei_minute_of_day(int(bar["ts"])) < LAST_BAR_MINUTE:
            continue        # 那天的 K 棒沒收到尾盤（斷線）：最後一根不是收盤那根，不能換
        close = close_of(day, now)
        if close is None or abs(close / float(bar["close"]) - 1) > MAX_GAP:
            continue
        out[i] = {**bar, "close": close, "high": max(float(bar["high"]), close), "low": min(float(bar["low"]), close)}
    return out
