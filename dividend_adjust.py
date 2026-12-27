"""除權息還原（2026-10-24 使用者：只用在均線分數，其他功能不動）。

背景：2026-10-24 拿老師均線分數排行頁前 60 名逐檔對，伊雲谷、日友、佰鴻這類除過息的上市股，分數都比老師的少 1～4 分——
老師用的日線是除權息還原價（除息那天跳空下跌不算跌），我們原本的還原只有分割／減資（price_adjust），除權息不還原。
這裡另外記「除權息日、除權息前收盤價、除權息參考價」，因子＝參考價 ÷ 前收盤價；除權息日以前的價格都乘上因子
（之後所有事件的因子連乘，跟 price_adjust 同一套算法，直接用 price_adjust.adjust_bars）。

**均線分數只還原現金股利（純除息）**：含股票股利的事件（除權、除權息）不還原（2026-12-03 起除權事件也存，但 load_events 預設濾掉，只有 K 線圖蔡老師版的還原日線用）。2026-10-24 拿老師 10/22 前 60 名 60 檔逐檔試過三種規則——
不還原（5 檔不對）、全部還原（倍力 6874 的 9/3 除權息、永光 1711 的 10/20 除權會多算 3 檔不對）、只還原純除息（伊雲谷、日友都對上，沒有多錯的）——
老師的還原價看起來只還原現金股利，所以照這個做。

只有均線分數（站上均線、創新高、多頭排列）用還原後的價格；創高黑龍的持有報酬、漲跌幅、乖離、月營收的收盤價等
全部還是原本的價格（原始日K bars_1d 也不改）。呼叫端：heilong_backtest 算分數、ma_rank 盤中即時分數。

事件來源：
- twse：證交所「除權除息計算結果表」TWT49U（正式站主機直接抓，一個月一份）。
- tpex：櫃買「除權息計算結果表」exDailyQ（櫃買擋正式站主機，走 tw-groups data 分支的鏡像 tpex/actions/exdiv-YYYY.json）。

**算均線分數時只用證交所（上市）的除息事件，櫃買（上櫃）的不還原**（2026-11-09 老師均線分數排行頁 11/06 前 60 名）：
上市股老師都有還原（零壹 3/19、華航、資通、凌群、佰鴻、伊雲谷、日友、海悅都要還原才對得上），但上櫃的力新（8/27 除息）、東友（6/29 除息）
兩檔還原後都多 1 分（力新 60 日線 vs 120 日線 −0.07% → +0.61%、排列多 1 分；東友收盤 vs 240 日線 −2.6% → +0.01%、站上均線多 1 格），老師的分數等於沒還原
（力新 12、東友 10）；10/22、11/04 兩份老師名單裡上櫃股的除息事件都不影響分數，沒有反例。老師的還原價看起來只涵蓋上市股，所以上櫃的除息先不還原。
事件還是照樣存進 dividend_events（來源 tpex），要改回來只要把 SCORE_SKIP_SOURCES 清空。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from database import get_connection, initialize_database
from price_adjust import adjust_bars

TW_TZ = timezone(timedelta(hours=8))
MIN_FACTOR = 0.4           # 一次除權息價格掉超過六成不合理（配股最多也才到 0.67）：資料怪就不套
MAX_FACTOR = 1.6
DEEP_MIN_FACTOR = 0.1      # 2026-12-26：上櫃真的有一檔配股配到只剩兩成四；低於 0.4 的，要交易所的開盤基準價也對得上（差 2% 以內）才算數
DEEP_BASE_TOLERANCE = 0.02
RULE_VERSION = "2026-12-27"   # 收哪些事件、存哪些欄位的規則有改就換一個字：bars_history 會整段重抓一次，舊的日子才會照新規則補進來
SCORE_SKIP_SOURCES = ("tpex",)   # 均線分數不用的事件來源（上櫃除息老師沒還原，見檔頭說明）
TWSE_DIVIDEND_URL = "https://www.twse.com.tw/rwd/zh/exRight/TWT49U"
# 要的檔數在這以下就只讀那幾檔（主鍵以代號開頭）。每讀一筆都要跟背景執行緒搶一次執行權（GIL），
# 開一檔日K 卻整張讀，背景忙的時候光這張表就要好幾秒（2026-12-23）。
CODES_IN_QUERY = 500


def _schema(connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS dividend_events (
            stock_code TEXT NOT NULL, ex_date TEXT NOT NULL,
            prev_close REAL NOT NULL, ref_price REAL NOT NULL, factor REAL NOT NULL,
            source TEXT NOT NULL, note TEXT, updated_at TEXT NOT NULL, base_price REAL, share_ratio REAL,
            PRIMARY KEY (stock_code, ex_date)
        )"""
    )
    have = {r[1] for r in connection.execute("PRAGMA table_info(dividend_events)")}
    for column in ("base_price", "share_ratio"):           # 2026-12-24、2026-12-27 以前的資料庫沒有這兩欄
        if column in have:
            continue
        try:
            connection.execute(f"ALTER TABLE dividend_events ADD COLUMN {column} REAL")
        except sqlite3.OperationalError as exc:            # 另一個執行緒剛好先加了
            if "duplicate column" not in str(exc):
                raise


def _now() -> str:
    return datetime.now(TW_TZ).isoformat(timespec="seconds")


def _date(text: Any) -> str | None:
    """'114年10月21日'、'114/10/21'、'1141021'、'20251021'、'2025-10-21' 都轉成 YYYY-MM-DD。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    m = re.match(r"^(\d{2,4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?$", raw)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    elif "-" in raw and len(raw) >= 10:
        return raw[:10]
    else:
        digits = raw.replace("/", "").replace(".", "")
        if not digits.isdigit() or len(digits) < 6:
            return None
        year, month, day = int(digits[:-4]), int(digits[-4:-2]), int(digits[-2:])
    if year < 1911:
        year += 1911
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _price(text: Any) -> float | None:
    try:
        value = float(str(text or "").replace(",", "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def parse_table(payload: Any, *, source: str) -> list[dict[str, Any]]:
    """證交所 TWT49U（fields＋data）、櫃買 exDailyQ（tables[0] 或鏡像存的 fields＋data）→ 事件列。
    欄位用名稱找：資料日期／除權息日期、股票代號／代號、除權息前收盤價、除權息參考價（兩邊名稱一樣）；
    basePrice＝交易所那天的開盤基準價（證交所「開盤競價基準」、櫃買「開始交易基準價」，漲跌幅從這個價位算），沒有這欄＝None；
    shareRatio＝一股變成幾股（只算股票股利，櫃買「每仟股無償配股」），證交所的表沒有這一欄＝None。"""
    if not isinstance(payload, dict):
        return []
    fields, data = payload.get("fields"), payload.get("data")
    if not fields and payload.get("tables"):
        table = (payload.get("tables") or [{}])[0] or {}
        fields, data = table.get("fields"), table.get("data")
    if not isinstance(fields, list) or not isinstance(data, list):
        return []
    names = [str(f).strip() for f in fields]

    def find(*keys: str) -> int | None:
        for i, name in enumerate(names):
            if any(k in name for k in keys):
                return i
        return None

    i_date = find("資料日期", "除權息日期")
    i_code = find("股票代號", "代號")
    i_prev = find("除權息前收盤價")
    i_ref = find("除權息參考價")
    i_kind = find("權/息")
    i_base = find("開盤競價基準", "開始交易基準價")
    i_free = find("每仟股無償配股")
    if None in (i_date, i_code, i_prev, i_ref):
        return []
    out = []
    for row in data:
        if not isinstance(row, list):
            continue
        try:
            day = _date(row[i_date])
            code = str(row[i_code]).strip().upper()
            prev, ref = _price(row[i_prev]), _price(row[i_ref])
        except IndexError:
            continue
        if not day or not code or not prev or not ref:
            continue
        factor = ref / prev
        base = _price(row[i_base]) if i_base is not None and i_base < len(row) else None
        deep = DEEP_MIN_FACTOR <= factor < MIN_FACTOR and bool(base) and abs(base / ref - 1) <= DEEP_BASE_TOLERANCE
        if factor == 1.0 or not (deep or MIN_FACTOR <= factor <= MAX_FACTOR):
            continue
        note = str(row[i_kind]).strip() if i_kind is not None and i_kind < len(row) else None
        if not note or ("息" not in note and "權" not in note):   # 2026-12-03：除權、除權息也存（K 線圖蔡老師版照 XQ 還原日線要用）；均線分數照舊只用純除息（load_events 預設濾掉）
            continue
        if base and not deep and not MIN_FACTOR <= base / prev <= MAX_FACTOR:      # 欄位跑掉、打錯：當作沒有
            base = None
        out.append({"code": code, "date": day, "prevClose": prev, "refPrice": ref, "factor": factor, "source": source, "note": note,
                    "basePrice": base, "shareRatio": _share_ratio(row[i_free]) if i_free is not None and i_free < len(row) else None})
    return out


def _share_ratio(per_thousand: Any) -> float | None:
    """每仟股無償配幾股 → 一股變成幾股（沒有配股＝1）；欄位跑掉、不是數字＝None。"""
    try:
        extra = float(str(per_thousand).replace(",", "").strip())
    except ValueError:
        return None
    return round(1 + extra / 1000, 8) if 0 <= extra <= 9000 else None


def save_events(events: Iterable[dict[str, Any]]) -> int:
    """寫入事件；回「新增或內容有變」的筆數（沒變的不算，呼叫端用它判斷要不要重算黑龍表；只補上開盤基準價、配股率的不算，還原價沒有變）。"""
    rows = [e for e in events if e.get("prevClose") and e.get("refPrice")]
    if not rows:
        return 0
    initialize_database()
    changed = 0
    with get_connection() as connection:
        _schema(connection)
        existing, extras = {}, {}
        for r in connection.execute("SELECT stock_code, ex_date, prev_close, ref_price, base_price, share_ratio FROM dividend_events").fetchall():
            key = (str(r["stock_code"]), str(r["ex_date"]))
            existing[key], extras[key] = (float(r["prev_close"]), float(r["ref_price"])), (r["base_price"], r["share_ratio"])
        for e in rows:
            key = (str(e["code"]).strip().upper(), str(e["date"])[:10])
            base, shares = e.get("basePrice"), e.get("shareRatio")
            if existing.get(key) == (float(e["prevClose"]), float(e["refPrice"])):
                old = extras[key]
                new = (base or old[0], shares or old[1])   # 這次沒抓到的：留著原來的
                if new != old:
                    connection.execute("UPDATE dividend_events SET base_price = ?, share_ratio = ?, updated_at = ? WHERE stock_code = ? AND ex_date = ?",
                                       (*new, _now(), *key))
                    extras[key] = new
                continue
            connection.execute(
                """INSERT INTO dividend_events (stock_code, ex_date, prev_close, ref_price, factor, source, note, updated_at, base_price, share_ratio)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(stock_code, ex_date) DO UPDATE SET prev_close=excluded.prev_close, ref_price=excluded.ref_price,
                     factor=excluded.factor, source=excluded.source, note=excluded.note, updated_at=excluded.updated_at, base_price=excluded.base_price,
                     share_ratio=excluded.share_ratio""",
                (key[0], key[1], float(e["prevClose"]), float(e["refPrice"]), round(float(e["refPrice"]) / float(e["prevClose"]), 8),
                 e["source"], e.get("note"), _now(), base, shares),
            )
            existing[key], extras[key] = (float(e["prevClose"]), float(e["refPrice"])), (base, shares)
            changed += 1
    return changed


def is_rights(note: Any) -> bool:
    """除權、除權息（含股票股利、現增）；純除息回 False。"""
    return bool(note) and "權" in str(note)


def load_events(codes: Iterable[str] | None = None, *, skip_sources: Iterable[str] = (), include_rights: bool = False) -> dict[str, list[tuple[str, float]]]:
    """{代號: [(除權息日, 因子), ...舊到新]}。skip_sources＝不要的事件來源（twse／tpex）。
    include_rights＝連除權、除權息一起（K 線圖蔡老師版的還原日線，照 XQ）；預設只有純除息（均線分數、細產業指數等原本的用法，老師的分數只還原現金股利）。"""
    initialize_database()
    skip = {str(x) for x in skip_sources}
    wanted = {str(c).strip().upper() for c in codes} if codes is not None else None
    few = sorted(wanted) if wanted is not None and len(wanted) <= CODES_IN_QUERY else None
    where = f" WHERE stock_code IN ({','.join('?' * len(few))})" if few is not None else ""
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute(f"SELECT stock_code, ex_date, factor, source, note FROM dividend_events{where} ORDER BY ex_date", few or ()).fetchall()
    rows = [r for r in rows if str(r["source"]) not in skip and (include_rights or not is_rights(r["note"]))]
    out: dict[str, list[tuple[str, float]]] = {}
    for r in rows:
        code, factor = str(r["stock_code"]), float(r["factor"])
        if (wanted is not None and code not in wanted) or not (DEEP_MIN_FACTOR <= factor <= MAX_FACTOR):   # 低於 MIN_FACTOR 的，存進來的時候已經對過開盤基準價
            continue
        out.setdefault(code, []).append((str(r["ex_date"]), factor))
    return out


def prepare() -> None:
    """開機、背景工作還沒開始寫資料庫的時候先把表和欄位弄好（加欄位要等別人寫完，不要留給第一個看 K 線的人等）。"""
    with get_connection() as connection:
        _schema(connection)


def recent_events(day: str, days: int = 14) -> dict[str, list[tuple[str, float, float, float | None]]]:
    """day 以前（含）最近幾個日曆天除權息的：{代號: [(除權息日, 前一天收盤, 還原因子, 交易所的開盤基準價), ...舊到新]}。
    開盤基準價平常＝除權息參考價（照升降單位進位）；現金增資的部分交易所不扣，所以增資除權那天會比參考價高（櫃買 2026 年 43 次）。"""
    since = (date.fromisoformat(day) - timedelta(days=days)).isoformat()
    out: dict[str, list[tuple[str, float, float, float | None]]] = {}
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT stock_code, ex_date, prev_close, factor, base_price FROM dividend_events WHERE ex_date > ? AND ex_date <= ? ORDER BY ex_date",
                                  (since, day)).fetchall()
    for r in rows:
        out.setdefault(str(r["stock_code"]), []).append(
            (str(r["ex_date"]), float(r["prev_close"]), float(r["factor"]), float(r["base_price"]) if r["base_price"] else None))
    return out


def cash_reduction_undo(codes: Iterable[str] | None = None) -> dict[str, list[tuple[str, float]]]:
    """{代號: [(事件日, 1÷因子)]}：現金減資（含證交所的「退還股款」）的反向因子。價格已經套過 price_adjust 的減資還原時，再乘上這個就等於「現金減資不還原」。
    2026-10-24 老師均線分數排行頁 10/22：信昌電 10/19 現金減資（前收 284、參考價 301.49），老師的分數（9／6／3）等於沒還原，
    我們還原了（7／4／3）。
    2026-11-04 老師均線分數排行頁：巧新 1563 9/07 退還股款（前收 66、參考價 84.66），老師的分數（6／3／3、月乖離 −9.6%、季乖離 +1.0%）等於沒還原，
    我們還原了（4／1／3）。退還股款＝證交所對現金減資的稱呼（櫃買叫現金減資），一樣不還原。彌補虧損等其他減資、變更面額都照常還原。"""
    initialize_database()
    from price_adjust import _schema as _pa_schema

    with get_connection() as connection:
        _pa_schema(connection)
        rows = connection.execute("SELECT stock_code, ex_date, factor FROM price_adjust_events WHERE note LIKE '%現金減資%' OR note LIKE '%退還股款%' ORDER BY ex_date").fetchall()
    wanted = {str(c).strip().upper() for c in codes} if codes is not None else None
    out: dict[str, list[tuple[str, float]]] = {}
    for r in rows:
        code, factor = str(r["stock_code"]), float(r["factor"])
        if factor > 0 and (wanted is None or code in wanted):
            out.setdefault(code, []).append((str(r["ex_date"]), 1.0 / factor))
    return out


def score_events(codes: Iterable[str] | None = None) -> dict[str, list[tuple[str, float]]]:
    """算均線分數時，要在「已套分割減資還原」的日K上再乘的事件：上市現金股利（除息）因子（上櫃的不用，見 SCORE_SKIP_SOURCES）＋現金減資的反向因子。"""
    codes = list(codes) if codes is not None else None
    out: dict[str, list[tuple[str, float]]] = {c: list(v) for c, v in load_events(codes, skip_sources=SCORE_SKIP_SOURCES).items()}
    for code, events in cash_reduction_undo(codes).items():
        out.setdefault(code, []).extend(events)
    return {c: sorted(v) for c, v in out.items()}


def has_rights_events() -> bool:
    """資料庫裡有沒有除權事件（2026-12-03 以前只存純除息；沒有就要整段重抓一次）。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT 1 FROM dividend_events WHERE note LIKE '%權%' LIMIT 1").fetchone()
    return row is not None


def events_version() -> str:
    """事件表有沒有變（筆數＋最後更新時間）。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT COUNT(*) AS n, MAX(updated_at) AS t FROM dividend_events").fetchone()
    return f"{int(row['n'] or 0)}:{row['t'] or ''}"


def last_event_date() -> str | None:
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT MAX(ex_date) AS d FROM dividend_events").fetchone()
    return str(row["d"]) if row and row["d"] else None


def event_counts() -> dict[str, Any]:
    """診斷：各來源筆數、最早／最晚除權息日、有開盤基準價的幾筆。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT source, COUNT(*) AS n, MIN(ex_date) AS a, MAX(ex_date) AS b, COUNT(base_price) AS p FROM dividend_events GROUP BY source").fetchall()
    return {str(r["source"]): {"n": int(r["n"]), "from": r["a"], "to": r["b"], "base": int(r["p"])} for r in rows}


def adjust(bars: list[tuple], events: list[tuple[str, float]] | None) -> list[tuple]:
    """bars＝[(日期, 開, 高, 低, 收, 量), ...]（已經套過分割減資還原的也可以）→ 再乘上除權息因子。沒有事件原樣回。"""
    return adjust_bars(bars, events)


def adjust_closes(closes_by_code: dict[str, list[float]], dates_by_code: dict[str, list[str]]) -> dict[str, list[float]]:
    """只有收盤價序列時用：{代號: 收盤} 配 {代號: 日期}，回還原後的收盤（沒有事件的代號原樣）。"""
    events = load_events(closes_by_code.keys())
    out: dict[str, list[float]] = {}
    for code, closes in closes_by_code.items():
        ev = events.get(code)
        if not ev:
            out[code] = closes
            continue
        bars = [(d, c, c, c, c, 0) for d, c in zip(dates_by_code[code], closes)]
        out[code] = [b[4] for b in adjust_bars(bars, ev)]
    return out


# ------------------------------------------------------------------ 抓資料

def month_ranges(start: date, end: date) -> list[tuple[date, date]]:
    """[(月初, 月底)]，從 start 所在月到 end 所在月；最後一個月只到 end。"""
    out = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        out.append((cur, min(nxt - timedelta(days=1), end)))
        cur = nxt
    return out


def refresh(start: date, end: date, *, fetcher: Callable[..., Any], mirror: Callable[[int], Any],
            sleep: Callable[[float], None], delay: float = 2.0, current_year: int | None = None) -> dict[str, Any]:
    """證交所一個月一份（TWT49U，直接抓）＋櫃買每年一份（鏡像）。fetcher(url, params)→dict、mirror(year)→dict。
    current_year：明年的櫃買檔案還沒出（HTTP 404）＝還沒公布，記在 notPublished，不算錯誤（2026-12-11 例行檢查）。"""
    out: dict[str, Any] = {"twse": 0, "tpex": 0, "changed": 0, "errors": []}
    events: list[dict[str, Any]] = []
    for first, last in month_ranges(start, end):
        params = {"startDate": first.strftime("%Y%m%d"), "endDate": last.strftime("%Y%m%d"), "response": "json"}
        try:
            rows = parse_table(fetcher(TWSE_DIVIDEND_URL, params), source="twse")
            events.extend(rows)
            out["twse"] += len(rows)
            if not rows:
                out.setdefault("twseEmpty", []).append(f"{first:%Y-%m}")
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"TWSE 除權息 {first:%Y-%m}: {type(exc).__name__}: {exc}"[:200])
        sleep(delay)
    for year in range(start.year, end.year + 1):
        try:
            rows = parse_table(mirror(year), source="tpex")
            events.extend(rows)
            out["tpex"] += len(rows)
        except Exception as exc:  # noqa: BLE001
            if current_year is not None and year > current_year and getattr(exc, "code", None) == 404:
                out.setdefault("notPublished", []).append(year)   # 2026-12-11 例行檢查：12 月問明年的檔案 404 是正常的
                continue
            out["errors"].append(f"TPEx 除權息 {year}: {type(exc).__name__}: {exc}"[:200])
    out["changed"] = save_events(events)
    return out
