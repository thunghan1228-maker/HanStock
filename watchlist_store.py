"""自選股（2026-10-05 使用者）：清單存在後端，兩台電腦＋手機輸入同一個「同步碼」就看到同一份。

沒有帳號登入，同步碼就像密碼：資料表只存它的 SHA-256，資料庫裡看不到原本的同步碼；
同步碼放在 POST 內容裡，不放網址（網址會留在各種紀錄裡）。
每份清單有版本號：存檔要帶「讀到的版本」，別台電腦已經先存過（版本不同）就回 conflict 跟最新的一份，
前端換成最新的再做一次，不會互相蓋掉。

清單格式（存之前一律重新整理過，不認得的欄位丟掉）：
  {"groups": [{"id", "name", "items": [{"code", "name", "note", "addedAt", "above", "below", "ma", "cost", "lots"}]}],
   "settings": {...},
   "conds": [{"n", "side", "c": [條件名稱], "at"}]}      # 選股頁「我的條件」（2026-12-27 使用者：每台裝置都要一樣、最後改的為準）
  above／below／ma＝到價提醒與跌破均線提醒（個股訊號追蹤用）、cost／lots＝持股成本與張數，先留著欄位。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from database import get_connection, initialize_database

TW_TZ = timezone(timedelta(hours=8))
KEY_RE = re.compile(r"^[\w-]{6,40}$")          # 英數字、中文、底線、減號，6～40 個字
CODE_RE = re.compile(r"^(?:[0-9A-Z]{4,6}|IDX_[0-9A-Z]{2,12})$")   # 2026-12-03 使用者：台指期近月（IDX_TXF）等指數／期貨也要能加自選股
GROUP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
SETTING_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")
# 2026-12-27 自動同步：兩台原本各存各的，合起來會比以前多 → 上限放寬，超過會被切掉、使用者就少了股票
MAX_GROUPS = 60
MAX_ITEMS = 400
MAX_SETTINGS = 80
MAX_SETTING_LIST = 2000         # 設定值是一串代號的（關閉訊號的股票、分析範圍勾的分組）；200 不夠：「全部關閉」會連股票期貨一起放進來，多的被切掉、又響
MAX_BYTES = 256 * 1024
MA_CHOICES = (0, 5, 10, 20)
MAX_CONDS = 60          # 一組最多 8 個條件（跟選股頁一樣）；60 組＝兩台原本各存 30 組，合起來也放得下
MAX_COND_NAMES = 8

_lock = threading.Lock()


class WatchlistError(ValueError):
    """同步碼或清單格式不對（回 400）。"""


def normalize_key(raw: Any) -> str:
    key = str(raw or "").strip().lower()
    if not KEY_RE.match(key):
        raise WatchlistError("同步碼要 6～40 個字（英文、數字、中文、底線、減號）")
    return key


def _key_hash(key: str) -> str:
    return hashlib.sha256(("tw-groups-watchlist:" + key).encode("utf-8")).hexdigest()


def _schema(connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS watchlists ("
        "key_hash TEXT PRIMARY KEY, data_json TEXT NOT NULL, version INTEGER NOT NULL, updated_at TEXT NOT NULL)"
    )


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and 0 < number < 1e7 else None


def _item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    code = _text(raw.get("code"), 16).upper()
    if not CODE_RE.match(code):
        return None
    item: dict[str, Any] = {"code": code}
    name = _text(raw.get("name"), 20)
    if name:
        item["name"] = name          # 族群表外的股票，其他電腦不用再查一次股名
    note = _text(raw.get("note"), 200)
    if note:
        item["note"] = note
    added = _text(raw.get("addedAt"), 25)
    if added:
        item["addedAt"] = added
    for key in ("above", "below", "cost", "lots"):
        number = _positive(raw.get(key))
        if number is not None:
            item[key] = number
    try:
        ma = int(raw.get("ma") or 0)
    except (TypeError, ValueError):
        ma = 0
    if ma in MA_CHOICES and ma:
        item["ma"] = ma
    return item


def _conds(raw: Any) -> list[dict[str, Any]]:
    """選股頁「我的條件」。同一邊（多方 b／空方 s）同名的只留第一組；沒有條件、沒有名字的丟掉。"""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw if isinstance(raw, list) else []:
        if len(out) >= MAX_CONDS:
            break
        if not isinstance(item, dict) or not isinstance(item.get("c"), list):
            continue
        name = _text(item.get("n"), 30)
        side = "s" if item.get("side") == "s" else "b"
        names: list[str] = []
        for value in item["c"]:
            text = _text(value, 40) if isinstance(value, str) else ""
            if text and text not in names and len(names) < MAX_COND_NAMES:
                names.append(text)
        if not name or not names or (side, name) in seen:
            continue
        seen.add((side, name))
        cond: dict[str, Any] = {"n": name, "side": side, "c": names}
        at = item.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool) and 0 < at < 1e14:
            cond["at"] = int(at)
        out.append(cond)
    return out


def sanitize(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("groups", []), list):
        raise WatchlistError("清單格式不對")
    groups: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for index, raw in enumerate(data.get("groups") or []):
        if len(groups) >= MAX_GROUPS:
            break
        if not isinstance(raw, dict):
            continue
        gid = _text(raw.get("id"), 24)
        if not GROUP_ID_RE.match(gid) or gid in used_ids:
            gid = f"g{index + 1}"
            while gid in used_ids:
                gid += "x"
        used_ids.add(gid)
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_item in raw.get("items") or []:
            item = _item(raw_item)
            if item and item["code"] not in seen and len(items) < MAX_ITEMS:
                seen.add(item["code"])
                items.append(item)
        groups.append({"id": gid, "name": _text(raw.get("name"), 20) or "自選", "items": items})
    settings: dict[str, Any] = {}
    raw_settings = data.get("settings")
    if isinstance(raw_settings, dict):
        for key, value in raw_settings.items():
            if len(settings) >= MAX_SETTINGS or not SETTING_KEY_RE.match(str(key)):
                continue
            if isinstance(value, bool) or (isinstance(value, (int, float)) and value == value):
                settings[str(key)] = value
            elif isinstance(value, str):
                settings[str(key)] = value[:50]
            elif isinstance(value, list):        # 以前整串丟掉：有同步的裝置「關閉訊號」「分析範圍」一存就跳回原樣
                texts = [_text(x, 24) for x in value[:MAX_SETTING_LIST] if isinstance(x, (str, int)) and not isinstance(x, bool)]
                settings[str(key)] = [x for x in dict.fromkeys(texts) if x]
    out = {"groups": groups, "settings": settings}
    if isinstance(data.get("conds"), list):      # 沒帶＝那台還是舊版網頁、或還沒把「我的條件」搬進來：不要寫成空的，不然會被當成「使用者刪光了」
        out["conds"] = _conds(data["conds"])
    if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) > MAX_BYTES:
        raise WatchlistError("清單太大了（最多 256KB）")
    return out


def _row(connection, key_hash: str):
    return connection.execute(
        "SELECT data_json, version, updated_at FROM watchlists WHERE key_hash = ?", (key_hash,)
    ).fetchone()


def _payload(row) -> dict[str, Any]:
    if not row:
        return {"data": {"groups": [], "settings": {}}, "version": 0, "updatedAt": None}
    return {"data": json.loads(row["data_json"]), "version": int(row["version"]), "updatedAt": row["updated_at"]}


def load(raw_key: Any, have: Any = None) -> dict[str, Any]:
    """have＝前端手上那份的版本：一樣就只回 same，不用整份再送一次（網頁開著時每 30 秒對一次）。"""
    key_hash = _key_hash(normalize_key(raw_key))
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        payload = _payload(_row(connection, key_hash))
    if isinstance(have, int) and not isinstance(have, bool) and have > 0 and have == payload["version"]:
        return {"status": "ok", "same": True, "version": payload["version"], "updatedAt": payload["updatedAt"]}
    return {"status": "ok", **payload}


def save(raw_key: Any, data: Any, base_version: Any) -> dict[str, Any]:
    """base_version＝前端讀到的版本（第一次存是 0）；跟資料庫裡的不一樣就回 conflict＋最新的一份，不存。"""
    key_hash = _key_hash(normalize_key(raw_key))
    clean = sanitize(data)
    try:
        base = int(base_version)
    except (TypeError, ValueError) as exc:
        raise WatchlistError("baseVersion 要是數字") from exc
    now = datetime.now(TW_TZ).isoformat(timespec="seconds")
    body = json.dumps(clean, ensure_ascii=False)
    initialize_database()
    with _lock, get_connection() as connection:
        _schema(connection)
        if base == 0:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO watchlists (key_hash, data_json, version, updated_at) VALUES (?, ?, 1, ?)",
                (key_hash, body, now),
            )
        else:
            cursor = connection.execute(
                "UPDATE watchlists SET data_json = ?, version = version + 1, updated_at = ? WHERE key_hash = ? AND version = ?",
                (body, now, key_hash, base),
            )
        if cursor.rowcount != 1:
            return {"status": "conflict", **_payload(_row(connection, key_hash))}
        return {"status": "ok", "data": clean, "version": base + 1, "updatedAt": now}


# ---- 6 個數字連一次（2026-12-27 使用者：不要再弄同步碼，太麻煩；手機、iPad、另一台電腦都要自動一樣，別人的不能混進來）----
# 已經有清單的那台要 6 個數字（10 分鐘內有效），新的那台打這 6 個數字就拿到同一個同步碼，之後都自動同步，使用者不用看到、不用記同步碼。
# 同步碼原文只在記憶體裡放這 10 分鐘，不寫資料庫；後端重開就沒了，再要一次就好。
# 6 個數字猜得到：全部加起來 10 分鐘內最多打錯 PAIR_MAX_FAILS 次，超過就先不收，已經發出去的數字也作廢。
PAIR_TTL = 600
PAIR_MAX_CODES = 200
PAIR_MAX_FAILS = 30
_pair_lock = threading.Lock()
_pairs: dict[str, tuple[str, float]] = {}      # 6 個數字 → (同步碼, 到期時間)
_pair_fails: list[float] = []


class PairBusy(WatchlistError):
    """打錯太多次，先不收（回 429）。"""


def _pair_clean(now: float) -> None:
    for code in [c for c, (_, until) in _pairs.items() if until <= now]:
        del _pairs[code]
    _pair_fails[:] = [t for t in _pair_fails if now - t < PAIR_TTL]


def pair_create(raw_key: Any, now: float | None = None) -> dict[str, Any]:
    key = normalize_key(raw_key)
    now = time.time() if now is None else now
    with _pair_lock:
        _pair_clean(now)
        if len(_pair_fails) >= PAIR_MAX_FAILS:
            raise PairBusy("打錯的人太多，先停 10 分鐘，等一下再試")
        for code in [c for c, (old, _) in _pairs.items() if old == key]:      # 同一份清單只留最新的一組
            del _pairs[code]
        if len(_pairs) >= PAIR_MAX_CODES:
            raise PairBusy("現在太多人在連，等幾分鐘再試")
        while True:
            code = f"{secrets.randbelow(1_000_000):06d}"
            if code not in _pairs:
                break
        _pairs[code] = (key, now + PAIR_TTL)
    return {"status": "ok", "code": code, "seconds": PAIR_TTL}


def pair_join(raw_code: Any, now: float | None = None) -> dict[str, Any]:
    """10 分鐘內可以重複用：手機、iPad、另一台電腦打同一組就好。"""
    code = re.sub(r"\s", "", str(raw_code or ""))
    if not re.fullmatch(r"[0-9]{6}", code):
        raise WatchlistError("要打 6 個數字")
    now = time.time() if now is None else now
    with _pair_lock:
        _pair_clean(now)
        if len(_pair_fails) >= PAIR_MAX_FAILS:
            raise PairBusy("打錯的人太多，先停 10 分鐘，等一下再試")
        hit = _pairs.get(code)
        if not hit:
            _pair_fails.append(now)
            if len(_pair_fails) >= PAIR_MAX_FAILS:
                _pairs.clear()
            raise WatchlistError("沒有這組數字：可能打錯，或超過 10 分鐘了，請在原本那台重新拿一組")
    return {"status": "ok", "key": hit[0]}
