"""哪一天的資料有沒有被動過（2026-12-24 選股頁：形態、融資斷頭線每次都從頭算）。

寫資料的人寫完（交易已經送出）叫 touched(哪幾天)；算名單的人在查資料「之前」拿 between(起日, 迄日)，
下次拿到一樣的＝這段日子沒有寫進新的，可以用上次算好的。只看用得到的那段日子：新的一天進來，前一天的名單不用重算。
只記在這個行程裡（重開機就從零開始，記著的名單也一起沒了）。
"""

from __future__ import annotations

import threading
from typing import Any, Iterable

import database


class DayVersions:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0
        self._last: dict[tuple[str, str], int] = {}        # (資料庫, 日期) → 最後一次是第幾次寫入

    def touched(self, days: Iterable[Any]) -> None:
        """寫完、交易已經送出才叫：先叫的話，別人會用新版本記住舊資料。"""
        path = str(database.DATABASE_PATH)
        wanted = {str(d)[:10] for d in days if d}
        if not wanted:
            return
        with self._lock:
            self._count += 1
            for day in wanted:
                self._last[(path, day)] = self._count

    def between(self, since: str, upto: str) -> tuple[str, int]:
        """since～upto（都含）這段日子的版本。"""
        path = str(database.DATABASE_PATH)
        with self._lock:
            return path, max((n for (p, day), n in self._last.items() if p == path and since <= day <= upto), default=0)


bars_1d = DayVersions()        # 日K表 bars_1d：每一個寫它的地方都要叫 bars_1d.touched（tests/test_day_versions.py 會檢查）
margin_daily = DayVersions()   # 個股融資餘額 margin_daily
