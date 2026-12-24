"""收盤後才會變的大名單（形態選股、融資斷頭線）：算一次就記著（2026-12-24 使用者：選股頁形態那幾組要等 6～7 秒）。

這兩份每次都要讀五百多檔、一年多的日K，單獨算 1 秒多，跟選股頁其他名單擠在一起要 4～6 秒。日K、融資沒有新的就用上次算好的；
有新的（day_versions）下一次就重算，不會拿舊的充數。背景另外看著：資料進來、停下來以後先算好最近兩個交易日的，第一個打開的人也不用等。
拿到的回應大家共用同一份，不可以改它。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Hashable

from single_flight import single_flight

logger = logging.getLogger(__name__)

MAX_ENTRIES = 12
MAX_SECONDS = 24 * 3600        # 萬一有別的程式直接改資料庫（版本不會變）：最晚這麼久也會重算。每個交易日收盤後本來就會重算，一天才不會剛好在盤中到期
WARM_START_SECONDS = 90        # 剛開機先讓別的工作起來
WARM_EVERY_SECONDS = 30
WARM_RETRY_SECONDS = 600       # 算失敗的（或缺了東西、沒有記的）：資料沒變就隔這麼久再試，不要每 30 秒重算
WARM_LIMIT = 1000              # 網頁問融資斷頭線用的檔數上限

_lock = threading.Lock()
_entries: "OrderedDict[Hashable, tuple[Any, float, dict[str, Any]]]" = OrderedDict()   # 哪一份 → (版本, 算好的時間, 回應)
_started = False


def fresh(key: Hashable, version: Hashable) -> bool:
    with _lock:
        hit = _entries.get(key)
    return hit is not None and hit[0] == version and time.monotonic() - hit[1] < MAX_SECONDS


def cached(key: Hashable, version: Hashable, build: Callable[[], dict[str, Any]], keep: Callable[[dict[str, Any]], bool] = lambda out: True) -> dict[str, Any]:
    """version 要在這之前（查資料以前）就拿好。算失敗、或 keep 說缺了東西的不記（照樣回給這次問的人，下次重算）。
    同一份同時只算一個：正在算的時候又有新資料進來，後到的人也等同一個，拿到的可能少那幾秒進來的；它記在算之前的版本，下一次問就會重算。
    （收盤後上櫃一檔一檔補進來，版本一直變：每個版本各算一次的話，幾個人同時開就疊在一起，每個人等更久。）"""
    with _lock:
        hit = _entries.get(key)
        if hit is not None and hit[0] == version and time.monotonic() - hit[1] < MAX_SECONDS:
            _entries.move_to_end(key)
            return hit[2]

    def run() -> dict[str, Any]:
        with _lock:
            hit = _entries.get(key)
            if hit is not None and hit[0] == version and time.monotonic() - hit[1] < MAX_SECONDS:      # 前一個人剛好算完
                return hit[2]
        out = build()
        if not keep(out):
            return out
        with _lock:
            _entries[key] = (version, time.monotonic(), out)
            _entries.move_to_end(key)
            while len(_entries) > MAX_ENTRIES:
                _entries.popitem(last=False)
        return out

    return single_flight(("list_cache", key), run)


def clear() -> None:
    with _lock:
        _entries.clear()


# ------------------------------------------------------------------ 先在背景算好

def _jobs() -> list[tuple[Hashable, Hashable, Callable[[], Any]]]:
    """選股頁會問的：最近兩個交易日各一份形態、一份融資斷頭線。[(哪一份, 現在的版本, 怎麼算)]"""
    import chart_patterns
    import margin_call_lines
    from daily_bars_store import recent_bar_dates

    out: list[tuple[Hashable, Hashable, Callable[[], Any]]] = []
    for day in recent_bar_dates(2):
        out.append((*chart_patterns.cache_key(day), lambda d=day: chart_patterns.payload(d)))
        out.append((*margin_call_lines.cache_key(day, WARM_LIMIT), lambda d=day: margin_call_lines.payload(d, ["all"], None, WARM_LIMIT)))
    return out


def warm_once(seen: dict[Hashable, tuple[Hashable, float]]) -> int:
    """缺的、過期的各算一次；資料還一批一批在進來的（版本跟上次看的不一樣）先不算，等它停。一份算失敗不擋後面的。回這次算了幾份。
    seen 由呼叫端留著：哪一份 → (上次看到的版本, 這個時間以前先不算)。"""
    done = 0
    for key, version, build in _jobs():
        if fresh(key, version):
            seen.pop(key, None)
            continue
        last, not_before = seen.get(key, (None, 0.0))
        if last != version:
            seen[key] = (version, 0.0)
            continue
        if time.monotonic() < not_before:
            continue
        seen[key] = (version, time.monotonic() + WARM_RETRY_SECONDS)
        with _lock:
            before = _entries.get(key)
        try:
            build()
            done += 1
            with _lock:
                after = _entries.get(key)
            if after is not before and after is not None and after[0] != version:      # 等到的是別人用舊資料在算的那份：下一輪再算
                seen[key] = (version, 0.0)
        except Exception:  # noqa: BLE001 - 等有人問、或過一陣子再算
            logger.warning("名單先算好：%s 算不出來", key, exc_info=True)
    return done


def _loop() -> None:
    seen: dict[Hashable, tuple[Hashable, float]] = {}
    time.sleep(WARM_START_SECONDS)
    while True:
        try:
            warm_once(seen)
        except Exception:  # noqa: BLE001 - 資料庫剛好讀不到：下一輪再看
            logger.warning("名單先算好：這一輪失敗", exc_info=True)
        time.sleep(WARM_EVERY_SECONDS)


def start_list_cache_warmer() -> bool:
    global _started
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, name="list-cache-warmer", daemon=True).start()
    return True
