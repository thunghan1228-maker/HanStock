"""證交所五檔代抓（2026-12-17 使用者：看盤版面 2355 敬鵬的五檔整片「—」）。

tw-groups 的 Worker（Cloudflare）向證交所要五檔，盤中常被擋：回 520／525、幾秒不回、JSON 回一半，
有時四到六成失敗、有時整段全部失敗；同一時間從 Railway 這台問證交所照樣問得到。
Worker 自己問不到時改問這裡：一次一檔、格式跟 Worker 的 /api/quote-book 一樣（成交、昨收、開高低、量、五檔）。
同一檔 3 秒內共用一份；這次問不到、2 分鐘內有上一份就給上一份（stale＋age 秒）。
只問證交所公開的即時報價，不用永豐的額度。
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
CODE_RE = re.compile(r"^[0-9A-Z]{4,6}$")
FRESH_SECONDS = 3
LAST_GOOD_SECONDS = 120
FETCH_TIMEOUT_SECONDS = 6
MAX_CACHED = 3000

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_lock = threading.Lock()


def _reset_quote_book() -> None:
    with _lock:
        _cache.clear()


def _default_fetcher(url: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "Referer": "https://mis.twse.com.tw/stock/index.jsp",
        "User-Agent": "Mozilla/5.0 (compatible; HanStock/1.0)",
    })
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:  # noqa: S310
        return json.load(response)


def _num(value: Any) -> float | None:
    text = str(value if value is not None else "").strip()
    if not text or text == "-":
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _nums(value: Any) -> list[float]:
    out: list[float] = []
    for part in str(value or "").split("_"):
        number = _num(part)
        if number is not None:
            out.append(number)
    return out


def _side(prices: Any, volumes: Any) -> list[dict[str, Any]]:
    vols = _nums(volumes)
    return [{"p": p, "v": vols[i] if i < len(vols) else None} for i, p in enumerate(_nums(prices)[:5])]


def parse_book(code: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """證交所 msgArray → Worker /api/quote-book 的格式（上市、上櫃都問時，挑有成交或有委買委賣的那一列）。"""
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return None
    row = next((r for r in rows if (r.get("z") and r.get("z") != "-") or r.get("b") or r.get("a")), rows[0])
    return {
        "status": "ok", "code": code, "name": str(row.get("n") or ""), "market": str(row.get("ex") or ""),
        "price": _num(row.get("z")), "prevClose": _num(row.get("y")), "open": _num(row.get("o")),
        "high": _num(row.get("h")), "low": _num(row.get("l")), "volume": _num(row.get("v")), "tickVol": _num(row.get("tv")),
        "time": str(row.get("t") or ""), "date": str(row.get("d") or ""),
        "limitUp": _num(row.get("u")), "limitDown": _num(row.get("w")),
        "asks": _side(row.get("a"), row.get("f")), "bids": _side(row.get("b"), row.get("g")),
    }


def quote_book_payload(raw_code: Any, *, fetcher: Callable[[str], Any] | None = None,
                       clock: Callable[[], float] = time.time) -> dict[str, Any]:
    code = str(raw_code or "").strip().upper()
    if not CODE_RE.match(code):
        raise ValueError("代號不對")
    now = clock()
    with _lock:
        hit = _cache.get(code)
    if hit and now - hit[0] < FRESH_SECONDS:
        return dict(hit[1], source="backend")
    params = urllib.parse.urlencode({"ex_ch": f"tse_{code}.tw|otc_{code}.tw", "json": "1", "delay": "0", "_": str(int(now * 1000))})
    rows: list[dict[str, Any]] | None = None
    error: Exception | None = None
    try:
        payload = (fetcher or _default_fetcher)(f"{MIS_URL}?{params}")
        rows = list(payload.get("msgArray") or []) if isinstance(payload, dict) else []
    except Exception as err:  # noqa: BLE001
        error = err
    data = parse_book(code, rows) if rows else None
    if data:
        with _lock:
            _cache[code] = (now, data)
            if len(_cache) > MAX_CACHED:   # 很久沒人問的先丟
                for old in [k for k, (at, _) in _cache.items() if now - at > LAST_GOOD_SECONDS]:
                    _cache.pop(old, None)
        return dict(data, source="backend")
    if hit and now - hit[0] < LAST_GOOD_SECONDS:
        return dict(hit[1], stale=True, age=round(now - hit[0]), source="backend")
    if rows is not None:
        return {"status": "empty", "code": code}
    raise RuntimeError(f"證交所報價抓不到：{error}")
