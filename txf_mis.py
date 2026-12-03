"""期交所 MIS（mis.taifex.com.tw）臺指期報價代打。

2026-10-30 09:13 使用者截圖：首頁「台指期近月」一直讀取中。tw-groups 的 Cloudflare Worker 直接打期交所 MIS 從日盤開盤後一直被回 HTTP 520
（同一時間從別的主機打都正常），所以 Worker 打不通時改走這裡：後端（Railway）代打 getQuoteList，原樣回 MIS 的 JSON，Worker 用同一套解析。
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from typing import Any

MIS_URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"
CHART_URL = "https://mis.taifex.com.tw/futures/api/getChartData1M"
CACHE_SECONDS = 4          # 首頁每 20 秒問一次；多人同時開也只打期交所一次
CHART_CACHE_SECONDS = 10
TIMEOUT_SECONDS = 8
# 2026-11-30 使用者：首頁加台積電期、聯電期、台灣50ETF期（日盤＋夜盤）三格。只代打這幾個商品（商品代號 → 期交所的 KindID）
KINDS = {"TXF": "1", "CDF": "4", "CCF": "4", "NYF": "5"}
# 2026-12-03 使用者：自選股的「股票期貨」「小型股票期貨」要放真的期貨近月（照 XQ：FIPJF*1 台光電期近月、FISFF*1 小型台光電期近月）→
# 其他股期也代打：商品代號是兩個英文字母＋F，KindID 由呼叫端給（4 股票期貨、5 ETF 期貨、8 小型股票期貨、9 小型 ETF 期貨）
STOCK_FUT_KINDS = {"4", "5", "8", "9"}
_STOCK_CID = re.compile(r"^[A-Z]{2}F$")
_SYMBOL = re.compile(r"^(TXF|[A-Z]{2}F)[A-L][0-9]-[FM]$")
_CONTRACT = re.compile(r"^([A-Z]{2}F)[A-L][0-9]-([FM])$")
ALL_CACHE_SECONDS = 8      # 整類（例：全部股票期貨 1500 多列、約 1 MB）抓一次久一點，自選股每 20 秒問一次
_HEADERS = {"content-type": "application/json", "origin": "https://mis.taifex.com.tw", "referer": "https://mis.taifex.com.tw/futures/", "user-agent": "Mozilla/5.0"}

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST", headers=_HEADERS)
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def quote_list(market: str, cid: str = "TXF", kind: str | None = None) -> dict[str, Any]:
    """market＝'0' 日盤（…-F）、'1' 夜盤（…-M）；其他一律當日盤。cid＝TXF／CDF／CCF／NYF，或其他股期（兩個英文字母＋F，要給 kind）。回期交所原樣的 JSON。"""
    market = "1" if str(market).strip() == "1" else "0"
    cid = str(cid or "TXF").strip().upper()
    kind = str(kind or "").strip()
    if cid == "ALL":
        return _near_all(market, kind)
    if cid in KINDS:
        kind = KINDS[cid]
    elif not (_STOCK_CID.match(cid) and kind in STOCK_FUT_KINDS):
        raise ValueError(f"不代打這個商品：{cid}（kind={kind or '沒給'}）")
    key = market if cid == "TXF" else f"{cid}:{kind}:{market}"
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    payload = {"MarketType": market, "SymbolType": "F", "KindID": kind, "CID": cid, "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}
    data = _post(MIS_URL, payload)
    with _lock:
        _cache[key] = (time.time(), data)
    return data


def _near_all(market: str, kind: str) -> dict[str, Any]:
    """cid＝ALL：一次拿某一類（kind 4／5／8／9）全部股期，只留每個商品的近月那一列（期交所照到期月排，第一個 …-F／…-M 就是近月）。
    2026-12-03 自選股放了幾十檔股期近月，一檔一檔問太多次；整類一次問、Worker 再挑自選股要的。回的格式跟期交所一樣（RtData.QuoteList）。"""
    if kind not in STOCK_FUT_KINDS:
        raise ValueError(f"整類代打要給 kind（4／5／8／9）：{kind or '沒給'}")
    key = f"ALL:{kind}:{market}"
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ALL_CACHE_SECONDS:
            return hit[1]
    payload = {"MarketType": market, "SymbolType": "F", "KindID": kind, "CID": "", "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}
    data = _post(MIS_URL, payload)
    want = "M" if market == "1" else "F"
    seen: set[str] = set()
    near: list[dict[str, Any]] = []
    for row in ((data.get("RtData") or {}).get("QuoteList") or []):
        match = _CONTRACT.match(str(row.get("SymbolID") or ""))
        if not match or match.group(2) != want or match.group(1) in seen:
            continue
        seen.add(match.group(1))
        near.append(row)
    out = {"RtCode": data.get("RtCode"), "RtMsg": data.get("RtMsg"), "RtData": {"QuoteList": near}}
    with _lock:
        _cache[key] = (time.time(), out)
    return out


def chart_1m(symbol_id: str) -> dict[str, Any]:
    """單一合約今天這一盤的 1 分K（期交所 getChartData1M 原樣 JSON），例如 CDFL6-F（日盤）、CDFL6-M（夜盤）。"""
    symbol_id = str(symbol_id or "").strip().upper()
    if not _SYMBOL.match(symbol_id):
        raise ValueError(f"合約代號格式不對：{symbol_id}")
    key = "chart:" + symbol_id
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CHART_CACHE_SECONDS:
            return hit[1]
    data = _post(CHART_URL, {"SymbolID": symbol_id})
    with _lock:
        _cache[key] = (time.time(), data)
    return data
