"""同一份資料同時只算一次（single-flight）。

2026-12-11 例行檢查：收盤後日K整理好、各個快取同時失效，16:54 選股（screener）7 個請求同時各算一次、每個 90 秒，
創高黑、熱門趨勢、動能節奏、均線排行、形態選股也一起重算，記憶體 1290 → 1600 MB。
用法：`single_flight(key, build)`：同一個 key 正在算的時候，後來的請求等第一個算完、拿同一份結果；
第一個算失敗（例外）就每個在等的都收到同一個例外，而且不留下來（下一次請求重算）。只有記帳時短暫上鎖，算的時候不鎖別的 key。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Hashable, TypeVar

T = TypeVar("T")

_lock = threading.Lock()
_calls: dict[Hashable, "_Call"] = {}


class _Call:
    __slots__ = ("done", "value", "error", "waiters")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None
        self.waiters = 0


def single_flight(key: Hashable, build: Callable[[], T]) -> T:
    """同一個 key 同時只跑一次 build()；一起來的等它、拿同一份結果（或同一個例外）。結果不快取（快取由呼叫端自己管）。"""
    with _lock:
        call = _calls.get(key)
        leader = call is None
        if leader:
            call = _Call()
            _calls[key] = call
        else:
            call.waiters += 1
    if not leader:
        call.done.wait()
        if call.error is not None:
            raise call.error
        return call.value
    try:
        call.value = build()
    except BaseException as error:  # noqa: BLE001 — 等的人也要收到同一個例外
        call.error = error
        raise
    finally:
        with _lock:
            _calls.pop(key, None)
        call.done.set()
    return call.value


def in_flight() -> dict[str, int]:
    """正在算的 key → 在等的請求數（診斷用）。"""
    with _lock:
        return {str(key): call.waiters for key, call in _calls.items()}
