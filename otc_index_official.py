"""櫃買指數的官方收盤（2027-01-01）。

即時 Hub 的 K 棒只到 13:30 以前，收盤集合競價（13:30）撮出來的最後一筆指數不在裡面：
2026-12-31 最後一根 5 分 K 收 302.66，官方收盤是 302.22；隔天的昨收也跟著偏，漲跌幅一整天差 0.1～0.15 個百分點。
這裡問櫃買中心的「櫃買指數（月查詢）」，把每天最後一根 K 棒的收盤換成官方收盤。
問不到、或官方還沒公布：照舊用最後一根 K 棒，不影響原本的功能。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Optional

from otc_index import TW_TZ, taipei_minute_of_day, taipei_trade_date

logger = logging.getLogger("hanstock.otc_index_official")

OFFICIAL_URL = "https://www.tpex.org.tw/www/zh-tw/indexInfo/inx?date={slash}&response=json"
RETRY_SECONDS = 600          # 官方還沒公布、或問失敗：隔 10 分鐘再問
LAST_BAR_MINUTE = 13 * 60 + 25   # 當天最後一根 5 分 K（13:25～13:30）；1 分 K 是 13:25～13:29 其中最後一根
CLOSE_PUBLISHED_MINUTE = 13 * 60 + 31
MAX_GAP = 0.03               # 跟最後一根 K 棒差超過 3% 就當成資料有問題，不採用

_lock = threading.Lock()
_closes: dict[str, float] = {}
_asked: dict[str, float] = {}     # 月份（YYYY-MM）→ 上次問的時間（monotonic）
_thread: Optional[threading.Thread] = None


def _iso_day(value: Any) -> Optional[str]:
    """2026/12/31、115/12/31 → 2026-12-31。"""
    parts = str(value or "").strip().replace("-", "/").split("/")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    year, month, day = (int(p) for p in parts)
    try:
        return date(year + 1911 if year < 1000 else year, month, day).isoformat()
    except ValueError:
        return None


def parse_month(payload: Any) -> dict[str, float]:
    """月查詢 → {交易日: 收市}。欄位用名稱找，不靠順序。"""
    out: dict[str, float] = {}
    for table in (payload.get("tables") if isinstance(payload, dict) else None) or []:
        fields = [str(f).strip() for f in table.get("fields") or []]
        if "日期" not in fields or "收市" not in fields:
            continue
        i_day, i_close = fields.index("日期"), fields.index("收市")
        for row in table.get("data") or []:
            try:
                day, close = _iso_day(row[i_day]), float(str(row[i_close]).replace(",", ""))
            except (IndexError, TypeError, ValueError):
                continue
            if day and close > 0:
                out[day] = close
    return out


def _fetch(url: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json, text/plain, */*", "Accept-Language": "zh-TW,zh;q=0.9",
        "User-Agent": "Mozilla/5.0 (compatible; HanStock/1.0)", "Referer": "https://www.tpex.org.tw/",
    })
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def refresh(months: Iterable[str], fetcher: Callable[[str], Any] | None = None) -> int:
    """問這幾個月的官方收盤；回傳新知道的天數。一個月失敗不影響別的月。"""
    added = 0
    for month in months:
        try:
            got = parse_month((fetcher or _fetch)(OFFICIAL_URL.format(slash=month.replace("-", "/") + "/01")))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[OTC Index] 官方收盤 %s 沒問到: %s", month, exc)
            continue
        with _lock:
            added += sum(1 for day in got if day not in _closes)
            _closes.update(got)
    return added


def _expected(day: str, now: datetime) -> bool:
    """這一天的官方收盤應該有了嗎（今天的要等 13:31 以後）。"""
    today = now.strftime("%Y-%m-%d")
    return day < today or (day == today and now.hour * 60 + now.minute >= CLOSE_PUBLISHED_MINUTE)


def ensure(days: Iterable[str], now: datetime | None = None) -> list[str]:
    """缺哪幾天就在背景問那幾個月，不擋住請求；回傳這次有去問的月份。"""
    global _thread
    now = now or datetime.now(TW_TZ)
    with _lock:
        missing = sorted({d[:7] for d in days if d not in _closes and _expected(d, now)})
        clock = time.monotonic()
        months = [m for m in missing if clock - _asked.get(m, float("-inf")) >= RETRY_SECONDS]
        if not months or (_thread is not None and _thread.is_alive()):
            return []
        for month in months:
            _asked[month] = clock
        _thread = threading.Thread(target=refresh, args=(months,), name="hanstock-otc-official-close", daemon=True)
        _thread.start()
    return months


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
