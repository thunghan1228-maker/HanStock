"""全市場盤中K棒：永豐 Snapshot（2026-12-07 第一次正式的 13:10 尾盤預告沒算成）。

那天中午證交所 MIS 從 Railway 這台問不太到，請 tw-groups Worker 代問也一樣（Worker 那邊的 MIS 也被擋，
退回後端報價中心又只有族群那 570 檔、沒有最高最低）：12:00 只拿到 724 檔、13:10 預告重試三次最後只有 188 檔
（該有 1937 檔上下）、13:20 飆股雷達 923 檔。預告要九成五的股票都有報價才準，只好放棄。
永豐是後端本來就連著的券商行情：Snapshot 一次問一批、全市場十來批就問完，不佔即時訂閱名額，
用的是股期價格板那條給一次性 Snapshot 的共享連線（stock_futures_service.snapshot_api）。

回的K棒跟 grail_radar.fetch_live_bars 同一個格式：{代號: {date, time, open, high, low, close, volume(張), prevClose, via='shioaji'}}，
另外回「沒問到的代號」（找不到合約、那一批出錯、那一批沒回這檔）讓呼叫端拿去問證交所；
問到了但今天還沒成交過（開盤價 0）的不回K棒、也不算沒問到（證交所那邊一樣沒有）。
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger("hanstock.snapshot_live_bars")
BATCH = 200            # 一次問幾檔（跟股期 Snapshot 一樣；永豐一次上限 500）
PAUSE_SECONDS = 0.2    # 兩批之間停一下，別一口氣把永豐的查詢次數用光（5 秒內有次數上限）


def _contract(api: Any, code: str) -> Any:
    """登入時已經載入的本機商品檔（api.Contracts.Stocks），找不到回 None。"""
    try:
        return api.Contracts.Stocks[code]
    except Exception:  # noqa: BLE001  # 找不到會丟 KeyError，編譯版的容器還可能丟別的
        return None


def _bar(snapshot: Any) -> dict[str, Any] | None:
    from stock_futures_board import _num, _snap_dt

    at = _snap_dt(snapshot)
    numbers = [_num(getattr(snapshot, key, None)) for key in ("open", "high", "low", "close")]
    if at is None or any(n is None or n <= 0 for n in numbers):
        return None
    opening, high, low, close = numbers
    change = _num(getattr(snapshot, "change_price", None))
    reference = close - change if change is not None and close - change > 0 else None
    volume = _num(getattr(snapshot, "total_volume", None))
    return {
        "date": at.date().isoformat(), "time": at.strftime("%H:%M:%S"),
        "open": opening, "high": high, "low": low, "close": min(max(close, low), high),
        "volume": volume if volume is not None and volume > 0 else 0.0, "prevClose": reference, "via": "shioaji",
    }


def fetch(universe: dict[str, dict[str, str]], *, api: Any = None) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """universe 的每一檔問永豐 Snapshot：回（{代號: 今天到現在的K棒}, 沒問到的代號）。
    api 沒給就用股期價格板的共享連線（連線還沒好會丟例外，呼叫端改問證交所）。"""
    if api is None:
        from stock_futures_service import get_stock_futures_quote_service

        api = get_stock_futures_quote_service().snapshot_api()
    pairs: list[tuple[str, Any]] = []
    unanswered: set[str] = set()
    for code in sorted(universe):
        contract = _contract(api, code)
        if contract is None:
            unanswered.add(code)
        else:
            pairs.append((code, contract))
    bars: dict[str, dict[str, Any]] = {}
    failed = 0
    for start in range(0, len(pairs), BATCH):
        chunk = pairs[start:start + BATCH]
        if start and PAUSE_SECONDS:
            time.sleep(PAUSE_SECONDS)
        try:
            snapshots = list(api.snapshots([contract for _code, contract in chunk]) or [])
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logger.warning("永豐 Snapshot 第 %d 批（%d 檔）出錯：%s", start // BATCH + 1, len(chunk), exc)
            unanswered.update(code for code, _unused in chunk)
            continue
        by_code = {str(getattr(s, "code", "") or "").strip().upper(): s for s in snapshots}
        for code, _unused in chunk:
            snapshot = by_code.get(code)
            if snapshot is None:
                unanswered.add(code)
                continue
            bar = _bar(snapshot)
            if bar is not None:
                bars[code] = bar
    if failed or unanswered:
        logger.info("永豐 Snapshot：%d 檔有K棒、%d 檔沒問到（%d 批出錯）", len(bars), len(unanswered), failed)
    return bars, unanswered
