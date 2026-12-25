"""一次把整批列拿回來（SQLite 在裡面先打包成 JSON），代替一列一列讀。

sqlite3 每讀一列就放開一次執行權（GIL）；背景有一條執行緒一直在算的時候，每一列都要等滿一個切換間隔（0.5 毫秒，見 run_api.py）
才拿得回來。全市場三年日K 170 萬列，光排隊就十幾分鐘（2026-12-25 例行檢查：重新啟動後有 19 分鐘整個後端都很慢，
各條執行緒全部停在讀日K那一行）。打包以後一檔只排一次隊：本機實測背景忙的時候讀 30 檔 6.29 秒 → 0.15 秒，內容完全一樣。

用在一次要讀幾百列以上的地方；只拿幾列的照舊用 execute 就好。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Sequence

_FRACTION = 2 ** 62


def _cell(c: str) -> str:
    """打包時這一格怎麼寫。JSON 裡的小數只有 15 位有效數字：四位小數以內的（價格、漲跌幅）剛好，直接寫；
    算出來的長小數（1/3）拆成「整數部分、小數部分 × 2^62」兩個整數，讀回來一個位元都不差；拆不了的（極小、極大、無限大）標 2。"""
    return (f"CASE WHEN abs({c}) < 1e10 AND CAST({c} * 10000 + ({c} > 0) - 0.5 AS INTEGER) / 10000.0 = {c} OR typeof({c}) <> 'real' THEN {c}"
            f" WHEN abs({c}) BETWEEN 0.0009765625 AND 9007199254740991.0"
            f" THEN char(1) || CAST({c} AS INTEGER) || ' ' || CAST(({c} - CAST({c} AS INTEGER)) * {float(_FRACTION)!r} AS INTEGER)"
            f" ELSE char(2) END")


def _restore(value: Any) -> Any:
    if type(value) is str and value[:1] == "\x01":
        whole, fraction = value[1:].split(" ")
        return int(whole) + int(fraction) / _FRACTION
    return value


def fetch_rows(connection: sqlite3.Connection, sql: str, params: Sequence[Any] = (), *, by: str | None = None) -> list[Any]:
    """跟 connection.execute(sql, params).fetchall() 一樣的列、一樣的內容（row_factory 是 sqlite3.Row 的話也一樣用欄名拿）。
    by＝照哪一欄分包（通常 "stock_code"）：一個值一包，解 JSON 的時候才不會一次佔住執行權太久；回來的列照這一欄由小到大，
    同一個值裡面照 sql 原本的順序。一次超過一兩千列就要給 by。"""
    head = connection.execute(f"SELECT * FROM ({sql}) LIMIT 0", params)      # 只問欄名
    cells = ", ".join(_cell('"' + d[0].replace('"', '""') + '"') for d in head.description)
    packed = f"SELECT json_group_array(json_array({cells})) FROM ({sql})" + (f" GROUP BY {by} ORDER BY {by}" if by else "")
    named = connection.row_factory is sqlite3.Row
    out: list[Any] = []
    for (text,) in connection.execute(packed, params):
        if "\\u0002" in text:                                                # 有拆不了的數字：這次照舊一列一列讀
            return connection.execute(f"SELECT * FROM ({sql}) ORDER BY {by}" if by else sql, params).fetchall()
        rows = json.loads(text)
        if "\\u0001" in text:
            rows = [[_restore(v) for v in row] for row in rows]
        out.extend([sqlite3.Row(head, tuple(row)) for row in rows] if named else map(tuple, rows))
    return out
