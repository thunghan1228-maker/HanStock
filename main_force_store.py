"""個股 1 分／5 分主力進出副圖的 Railway SQLite 永久保存層。"""

from __future__ import annotations

from datetime import datetime
import threading
import time
from typing import Any, Iterable

import database
from packed_rows import fetch_rows
from otc_index import is_regular_otc_session, taipei_trade_date

_table_lock = threading.Lock()
_table_ready_path: str | None = None

# 2026-12-21 使用者（後端存內外盤）：K 棒帶這個鍵＝這根的逐筆只收到一部分（重新部署後、盤中才訂閱的第一根，
# 開始時還沒在收這檔的逐筆），內外盤會少算。存成 io_available=-1：蓋掉先前存的（可能是重啟前那半根），
# 讀的時候不給內外盤、那天日彙總也不給；之後歷史逐筆（整根完整）再寫一次才會變回 1。只用在落盤那份，不會給前端。
IO_PARTIAL_KEY = "io_partial"
# 一天完整的根數：1 分K 09:00～13:29、5 分K 09:00～13:25 起始（跟 stock_bars_5m_store.FULL_SESSION_BAR_COUNT 一樣）；
# 13:30 收盤撮合在 5 分K 併進 13:25 那根，1 分K 的 13:30 那根不存（不在 is_regular_otc_session 裡）。
FULL_SESSION_BARS = {"1m": 270, "5m": 54}

# 2026-12-24：哪一天的 5 分K 有沒有被動過。盤後籌碼每次都要把 30 天的主力重新加總（正式站 1.7～5 秒），
# 其實過去的日子不會變——照這個版本決定要不要重算：每寫一次那天就加一，刪資料時全部換版。
_version_lock = threading.Lock()
LATEST_DATE_MEMO_SECONDS = 6 * 3600.0
_latest_date_memo: dict[tuple[str, str], tuple[Any, float, str | None]] = {}   # (哪一天以前, 週期) → (版本, 記的時間, 答案)
_day_versions: dict[tuple[str, str], int] = {}   # (資料庫, 日期) → 寫過幾次
_epoch = 0


def day_version(trade_date: str) -> tuple[Any, ...]:
    """這一天的 5 分K 版本；跟上次拿到的一樣＝這段時間沒有寫進新的。要在查資料「之前」拿。"""
    with _version_lock:
        path = str(database.DATABASE_PATH)
        return (path, _epoch, _day_versions.get((path, trade_date), 0))


def dates_version() -> tuple[Any, ...]:
    """有哪些日子的版本：出現這次開機以來沒寫過的日子、或刪過資料才會變。"""
    with _version_lock:
        path = str(database.DATABASE_PATH)
        return (path, _epoch, sum(1 for key in _day_versions if key[0] == path))


def _touched(dates: Iterable[str] = (), *, removed: bool = False) -> None:
    """寫完（交易已經送出）才叫：先叫的話，別人會用新版本記住舊資料。"""
    global _epoch
    path = str(database.DATABASE_PATH)
    with _version_lock:
        for day in dates:
            _day_versions[(path, day)] = _day_versions.get((path, day), 0) + 1
        if removed:
            _epoch += 1


def _ensure_table() -> None:
    global _table_ready_path
    database_path = str(database.DATABASE_PATH.resolve())
    if _table_ready_path == database_path:
        return
    with _table_lock:
        if _table_ready_path == database_path:
            return
        with database.get_connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS main_force_bars (
                    stock_code TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    bar_ts INTEGER NOT NULL,
                    main_buy_volume INTEGER NOT NULL DEFAULT 0,
                    main_sell_volume INTEGER NOT NULL DEFAULT 0,
                    main_net_volume INTEGER NOT NULL DEFAULT 0,
                    main_buy_amount REAL NOT NULL DEFAULT 0,
                    main_sell_amount REAL NOT NULL DEFAULT 0,
                    main_net_amount REAL NOT NULL DEFAULT 0,
                    main_tick_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (stock_code, interval, bar_ts)
                );
                CREATE INDEX IF NOT EXISTS idx_main_force_code_interval_date
                ON main_force_bars (stock_code, interval, trade_date, bar_ts);
                """
            )
            row_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(main_force_bars)").fetchall()
            }
            if "total_amount" not in row_columns:
                # 當日累計成交金額（來自Shioaji tick本身，不是這根bar自己的
                # 成交額），給大戶力等需要「淨額佔當日總成交額比例」的指標
                # 當分母用。舊資料沒有這個欄位，補上後預設0（代表資料缺失，
                # 不是真的成交額0）。
                connection.execute(
                    "ALTER TABLE main_force_bars ADD COLUMN total_amount REAL NOT NULL DEFAULT 0"
                )
            # 老師版大戶（同秒同方向併單 ≥7 張、開盤第一筆算賣）；big_available=0 是這欄位上線前的舊資料，不是真的 0
            for column in ("big_buy_amount", "big_sell_amount"):
                if column not in row_columns:
                    connection.execute(f"ALTER TABLE main_force_bars ADD COLUMN {column} REAL NOT NULL DEFAULT 0")
            if "big_available" not in row_columns:
                connection.execute("ALTER TABLE main_force_bars ADD COLUMN big_available INTEGER NOT NULL DEFAULT 0")
            # 2026-12-21 使用者：後端存內外盤（要跟 XQ 萬紫千紅對數字）。每根 K 棒的全部外盤（成交在賣價＝buy_volume）、
            # 內盤（成交在買價＝sell_volume）、中性量（neutral_volume），單位張；資料來源是即時 tick／歷史逐筆本來就算好的欄位，
            # 不多花永豐額度。io_available：1＝這根的內外盤是完整的；0＝這欄位上線前的舊資料（或那根沒有內外盤欄位），
            # 代表「沒有資料」，不是真的 0；-1＝已知只收到一部分（見 IO_PARTIAL_KEY）。
            for column in ("buy_volume", "sell_volume", "neutral_volume", "io_available"):
                if column not in row_columns:
                    connection.execute(f"ALTER TABLE main_force_bars ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        _table_ready_path = database_path


def _rows_for_bars(
    stock_code: str,
    interval: str,
    bars: Iterable[dict[str, Any]],
    now: str,
) -> list[tuple[Any, ...]]:
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    code = str(stock_code).strip().upper()
    rows: list[tuple[Any, ...]] = []
    for bar in bars:
        if not isinstance(bar, dict) or not bar.get("main_force_available"):
            continue
        try:
            ts = int(bar["ts"])
            buy_volume = max(0, int(bar.get("main_buy_volume", 0) or 0))
            sell_volume = max(0, int(bar.get("main_sell_volume", 0) or 0))
            buy_amount = max(0.0, float(bar.get("main_buy_amount", 0) or 0))
            sell_amount = max(0.0, float(bar.get("main_sell_amount", 0) or 0))
            tick_count = max(0, int(bar.get("main_tick_count", 0) or 0))
            total_amount = max(0.0, float(bar.get("total_amount", 0) or 0))
            big_available = 1 if "big_buy_amount" in bar else 0
            big_buy = max(0.0, float(bar.get("big_buy_amount", 0) or 0))
            big_sell = max(0.0, float(bar.get("big_sell_amount", 0) or 0))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        # 全部外盤／內盤（不分大小單）：外盤、內盤兩個鍵都有才算有資料，少一個就當沒有，不拿 0 補；
        # 數字壞掉也只當這根沒有內外盤，主力欄位照常存（不因為新欄位讓原本會存的 K 棒被丟掉）；
        # 標了 IO_PARTIAL_KEY 的（只收到一部分）存成 -1
        io_available = 1 if "buy_volume" in bar and "sell_volume" in bar else 0
        io_buy = io_sell = io_neutral = 0
        if bar.get(IO_PARTIAL_KEY):
            io_available = -1
        elif io_available:
            try:
                io_buy = max(0, int(bar.get("buy_volume", 0) or 0))
                io_sell = max(0, int(bar.get("sell_volume", 0) or 0))
                io_neutral = max(0, int(bar.get("neutral_volume", 0) or 0))
            except (TypeError, ValueError, OverflowError):
                io_buy = io_sell = io_neutral = io_available = 0
        if ts <= 0:
            continue
        if not is_regular_otc_session(ts):
            # main_force_bars 只代表盤中連續交易（09:00-13:30）逐筆主力統計；
            # 盤後定價撮合（14:00-14:30）若被上游誤判成一根新K棒，不能混進來，
            # 否則MAX(bar_ts)會被撮合時間蓋掉，看起來像「只有盤後那筆資料」。
            continue
        rows.append((
            code, taipei_trade_date(ts), interval, ts,
            buy_volume, sell_volume, buy_volume - sell_volume,
            buy_amount, sell_amount, buy_amount - sell_amount,
            tick_count, total_amount, big_buy, big_sell, big_available,
            io_buy, io_sell, io_neutral, io_available, now,
        ))
    return rows


def _write_rows(rows: list[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    _ensure_table()
    # 內外盤：這次有完整資料（1）就換新的；這次標「只收到一部分」（-1）就把這根改成不完整（數字留著但不給）；
    # 這次沒有內外盤欄位（0）就保留先前存的。big_* 照舊只升不降。
    with database.get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO main_force_bars (
                stock_code, trade_date, interval, bar_ts,
                main_buy_volume, main_sell_volume, main_net_volume,
                main_buy_amount, main_sell_amount, main_net_amount,
                main_tick_count, total_amount, big_buy_amount, big_sell_amount, big_available,
                buy_volume, sell_volume, neutral_volume, io_available, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stock_code, interval, bar_ts) DO UPDATE SET
                trade_date=excluded.trade_date,
                main_buy_volume=excluded.main_buy_volume,
                main_sell_volume=excluded.main_sell_volume,
                main_net_volume=excluded.main_net_volume,
                main_buy_amount=excluded.main_buy_amount,
                main_sell_amount=excluded.main_sell_amount,
                main_net_amount=excluded.main_net_amount,
                main_tick_count=excluded.main_tick_count,
                total_amount=excluded.total_amount,
                big_buy_amount=CASE WHEN excluded.big_available = 1 THEN excluded.big_buy_amount ELSE main_force_bars.big_buy_amount END,
                big_sell_amount=CASE WHEN excluded.big_available = 1 THEN excluded.big_sell_amount ELSE main_force_bars.big_sell_amount END,
                big_available=MAX(excluded.big_available, main_force_bars.big_available),
                buy_volume=CASE WHEN excluded.io_available = 1 THEN excluded.buy_volume ELSE main_force_bars.buy_volume END,
                sell_volume=CASE WHEN excluded.io_available = 1 THEN excluded.sell_volume ELSE main_force_bars.sell_volume END,
                neutral_volume=CASE WHEN excluded.io_available = 1 THEN excluded.neutral_volume ELSE main_force_bars.neutral_volume END,
                io_available=CASE WHEN excluded.io_available = 0 THEN main_force_bars.io_available ELSE excluded.io_available END,
                updated_at=excluded.updated_at
            """,
            rows,
        )
    _touched({row[1] for row in rows if row[2] == "5m"})
    return len(rows)


def mark_io_partial(bars: Iterable[dict[str, Any]], partial_ts: Any) -> list[dict[str, Any]]:
    """落盤用的那份：起點是 partial_ts 的那根標成「內外盤只收到一部分」（IO_PARTIAL_KEY），其餘原樣；
    不改傳進來的 dict（即時 K 棒還要給圖表）。partial_ts 不是整數（None、測試替身）就整份原樣回去。"""
    if not isinstance(partial_ts, int) or isinstance(partial_ts, bool):
        return list(bars)
    return [
        {**bar, IO_PARTIAL_KEY: True} if isinstance(bar, dict) and bar.get("ts") == partial_ts else bar
        for bar in bars
    ]


def save_main_force_bars(stock_code: str, interval: str, bars: Iterable[dict[str, Any]]) -> int:
    """只保存真正含有主力逐筆統計的 K 棒；不以零值偽造缺漏資料。"""
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    return _write_rows(_rows_for_bars(stock_code, interval, bars, now))


def save_main_force_batches(
    entries: Iterable[tuple[str, str, Iterable[dict[str, Any]]]],
) -> int:
    """在單一交易中批次保存多檔股票，避免每分鐘建立上千個 SQLite 寫入交易。"""
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    rows: list[tuple[Any, ...]] = []
    for stock_code, interval, bars in entries:
        rows.extend(_rows_for_bars(stock_code, interval, bars, now))
    return _write_rows(rows)


def load_main_force_bars(
    stock_code: str,
    interval: str,
    *,
    trade_date: str | None = None,
    days: int = 31,
    limit: int = 20000,
) -> list[dict[str, Any]]:
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    code = str(stock_code).strip().upper()
    params: list[Any] = [code, interval]
    if trade_date:
        date_filter = "AND trade_date = ?"
        params.append(trade_date)
    else:
        date_filter = ""
    with database.get_connection() as connection:
        if not trade_date:
            recent_dates = connection.execute(
                """
                SELECT trade_date
                FROM main_force_bars
                WHERE stock_code = ? AND interval = ?
                GROUP BY trade_date
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (code, interval, max(1, min(days, 400))),
            ).fetchall()
            if not recent_dates:
                return []
            date_filter = "AND trade_date >= ?"
            params = [code, interval, recent_dates[-1]["trade_date"]]
        row_limit = max(1, min(limit, 100000))
        params.append(row_limit)
        rows = fetch_rows(
            connection,
            f"""
            SELECT trade_date, bar_ts, main_buy_volume, main_sell_volume,
                   main_net_volume, main_buy_amount, main_sell_amount,
                   main_net_amount, main_tick_count, total_amount,
                   big_buy_amount, big_sell_amount, big_available,
                   buy_volume, sell_volume, neutral_volume, io_available
            FROM main_force_bars
            WHERE stock_code = ? AND interval = ? {date_filter}
            ORDER BY bar_ts DESC LIMIT ?
            """,
            params,
        )
    rows = list(reversed(rows))
    return [_load_row(row) for row in rows]


def _load_row(row: Any) -> dict[str, Any]:
    bar = {
        "trade_date": row["trade_date"], "ts": int(row["bar_ts"]),
        "main_buy_volume": int(row["main_buy_volume"]),
        "main_sell_volume": int(row["main_sell_volume"]),
        "main_net_volume": int(row["main_net_volume"]),
        "main_buy_amount": round(float(row["main_buy_amount"])),
        "main_sell_amount": round(float(row["main_sell_amount"])),
        "main_net_amount": round(float(row["main_net_amount"])),
        "main_tick_count": int(row["main_tick_count"]),
        # 當日累計成交金額；0可能是真的0，也可能是這個欄位上線前的舊資料。
        "total_amount": round(float(row["total_amount"] or 0)),
        "main_force_available": True,
    }
    if int(row["big_available"] or 0):
        bar["big_buy_amount"] = round(float(row["big_buy_amount"] or 0))
        bar["big_sell_amount"] = round(float(row["big_sell_amount"] or 0))
    # 全部外盤／內盤（張）：io_available=0 的舊資料、-1 只收到一部分的都不給這三個鍵（跟 big_* 一樣），不能讓人以為內外盤真的是 0
    if int(row["io_available"] or 0) == 1:
        bar["buy_volume"] = int(row["buy_volume"] or 0)
        bar["sell_volume"] = int(row["sell_volume"] or 0)
        bar["neutral_volume"] = int(row["neutral_volume"] or 0)
    return bar


def list_main_force_codes_for_date(trade_date: str, interval: str = "1m") -> list[str]:
    """trade_date 當天有主力副圖 K 棒落盤的股票代號（＝當天曾被訂閱到、有 tick 的股票）。"""
    _ensure_table()
    with database.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT DISTINCT stock_code FROM main_force_bars
            WHERE interval = ? AND trade_date = ?
            ORDER BY stock_code
            """,
            (interval, trade_date),
        ).fetchall()
    return [str(row["stock_code"]) for row in rows]


HOLDER_STRENGTH_MIN_TURNOVER = 100_000_000  # 累計成交額至少1億元才有正式門檻資格
HOLDER_STRENGTH_MIN_NET_AMOUNT = 30_000_000  # 大戶淨額絕對值至少3,000萬元
HOLDER_STRENGTH_SIGNAL_PCT = 12.0  # 正式訊號門檻：多方≥+12%；空方≤-12%
HOLDER_STRENGTH_STRONG_PCT = 28.0  # 強力標籤門檻：絕對值28%


def compute_holder_strength_pct(buy_amount: float, sell_amount: float, total_amount: float) -> float | None:
    """大戶力% =（累計大單買進金額－累計大單賣出金額）÷累計成交額×100%。
    total_amount<=0（還沒有今日累計成交額資料，例如total_amount欄位上線前
    的舊資料）時回None，代表無法計算，不能當成0%。"""
    if total_amount <= 0:
        return None
    return (buy_amount - sell_amount) / total_amount * 100


def classify_holder_strength(
    buy_amount: float, sell_amount: float, total_amount: float
) -> tuple[float | None, str | None]:
    """回傳（大戶力%, 標籤）。標籤只在通過正式門檻（累計成交額≥1億、大戶
    淨額絕對值≥3,000萬、且百分比達±12%）時才有值；沒通過門檻時百分比仍會
    算出來，但標籤是None（代表還沒到正式訊號，不是沒有數字）。"""
    pct = compute_holder_strength_pct(buy_amount, sell_amount, total_amount)
    if pct is None:
        return None, None
    net_amount = buy_amount - sell_amount
    eligible = total_amount >= HOLDER_STRENGTH_MIN_TURNOVER and abs(net_amount) >= HOLDER_STRENGTH_MIN_NET_AMOUNT
    if not eligible:
        return round(pct, 2), None
    if pct >= HOLDER_STRENGTH_STRONG_PCT:
        label = "盤中大戶強力買進"
    elif pct >= HOLDER_STRENGTH_SIGNAL_PCT:
        label = "盤中大戶偏買"
    elif pct <= -HOLDER_STRENGTH_STRONG_PCT:
        label = "盤中大戶強力賣出"
    elif pct <= -HOLDER_STRENGTH_SIGNAL_PCT:
        label = "盤中大戶偏賣"
    else:
        label = None
    return round(pct, 2), label


# 2026-10-18 使用者選「全部改成老師版」：大戶力改用老師算法（big_holder.py：同秒同方向併單 ≥7 張大戶買減賣、
# 開盤第一筆算賣，÷ 近 5 日平均成交值）。那天的 K 棒都有老師版欄位才用新算法，這功能上線前的舊日子沿用上面的舊算法。
# 門檻照老師：≥ +5 偏買（老師「大戶 + ≥+5 深黃＝警訊」）、≥ +10 強力買進；≤ -5 偏賣、≤ -10 強力賣出（老師「≤-10 深紫＝倒貨重點股」）。
BIG_HOLDER_SIGNAL_PCT = 5.0
BIG_HOLDER_STRONG_PCT = 10.0


def classify_big_holder(net_amount: float, avg_amount: float | None, total_amount: float) -> tuple[float | None, str | None]:
    """老師版大戶力（%, 標籤）；近 5 日均成交值算不出來（日K不足）時回 (None, None)。正式門檻（當日成交額 ≥ 1 億、
    淨額絕對值 ≥ 3,000 萬）沿用舊的，沒過門檻時百分比照算、標籤是 None。"""
    if not avg_amount or avg_amount <= 0:
        return None, None
    pct = net_amount / avg_amount * 100
    if total_amount < HOLDER_STRENGTH_MIN_TURNOVER or abs(net_amount) < HOLDER_STRENGTH_MIN_NET_AMOUNT:
        return round(pct, 2), None
    if pct >= BIG_HOLDER_STRONG_PCT:
        label = "盤中大戶強力買進"
    elif pct >= BIG_HOLDER_SIGNAL_PCT:
        label = "盤中大戶偏買"
    elif pct <= -BIG_HOLDER_STRONG_PCT:
        label = "盤中大戶強力賣出"
    elif pct <= -BIG_HOLDER_SIGNAL_PCT:
        label = "盤中大戶偏賣"
    else:
        label = None
    return round(pct, 2), label


def load_main_force_ranking(
    trade_date: str,
    interval: str = "5m",
    limit: int = 30,
    codes: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """依交易日彙總主力累計買賣超排行；只讀取既有已收集資料，不新增任何即時訂閱。

    strengthPct/holderLabel 是官方大戶力公式（大單淨額÷累計成交額×100%，
    見classify_holder_strength）；total_amount欄位上線前的舊資料兩者都會
    是None，代表當時沒有累計成交額資料可以算，不是0%。

    codes 有給就只排這些代號：主力副圖收集器會追蹤任何開過圖的股票（含 ETF），對外的
    排行端點要限縮在 stock_groups 的官方族群範圍。limit 上限 1000（不是 200）：族群大戶力
    要一次拿到全市場排行，夾在 200 會漏掉排名較後面的族群成員。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    limit = max(1, min(int(limit), 1000))
    code_clause = ""
    code_params: list[str] = []
    if codes is not None:
        code_params = sorted({str(code).strip().upper() for code in codes if str(code).strip()})
        if not code_params:
            return []
        code_clause = f" AND b.stock_code IN ({', '.join('?' for _ in code_params)})"
    with database.get_connection() as connection:
        rows = connection.execute(
            f"""
            SELECT b.stock_code,
                   SUM(b.main_net_volume) AS net_volume,
                   SUM(b.main_buy_volume) AS buy_volume,
                   SUM(b.main_sell_volume) AS sell_volume,
                   SUM(b.main_buy_amount) AS buy_amount,
                   SUM(b.main_sell_amount) AS sell_amount,
                   MAX(b.total_amount) AS total_amount,
                   MAX(b.bar_ts) AS last_ts,
                   SUM(b.big_buy_amount) AS big_buy,
                   SUM(b.big_sell_amount) AS big_sell,
                   MIN(b.big_available) AS big_all,
                   s.stock_name AS stock_name
            FROM main_force_bars b
            LEFT JOIN stocks s ON s.stock_code = b.stock_code
            WHERE b.trade_date = ? AND b.interval = ?{code_clause}
            GROUP BY b.stock_code
            ORDER BY ABS(SUM(b.big_buy_amount) - SUM(b.big_sell_amount)) DESC, ABS(SUM(b.main_net_volume)) DESC
            LIMIT ?
            """,
            (trade_date, interval, *code_params, limit),
        ).fetchall()
    from big_holder import avg_turnover
    from stock_trading_eligibility import get_trading_eligibility

    results = []
    for row in rows:
        buy_amount = float(row["buy_amount"] or 0)
        sell_amount = float(row["sell_amount"] or 0)
        total_amount = float(row["total_amount"] or 0)
        code = row["stock_code"]
        avg_amount = None
        if int(row["big_all"] or 0):
            algo = "teacher"
            net_amount = float(row["big_buy"] or 0) - float(row["big_sell"] or 0)
            avg_amount = avg_turnover(code, trade_date)
            strength_pct, holder_label = classify_big_holder(net_amount, avg_amount, total_amount)
        else:
            algo = "single20"
            net_amount = buy_amount - sell_amount
            strength_pct, holder_label = classify_holder_strength(buy_amount, sell_amount, total_amount)
        # 融資/融券/可現股當沖/有股期跟大戶力本身無關，抓不到(Shioaji未登入等)
        # 就是這幾個欄位維持None，不影響大戶力排行本身。
        try:
            eligibility = get_trading_eligibility(code)
        except Exception:  # noqa: BLE001
            eligibility = {"marginable": None, "shortable": None, "dayTradeEligible": None, "hasStockFutures": None}
        results.append({
            "code": code,
            "name": row["stock_name"] or code,
            "netVolume": int(row["net_volume"] or 0),
            "buyVolume": int(row["buy_volume"] or 0),
            "sellVolume": int(row["sell_volume"] or 0),
            "netAmount": round(net_amount),  # 大戶買賣超金額(元)，正=買超；老師版＝同秒併單 ≥7 張的大戶淨額
            "lastTs": int(row["last_ts"]),
            "side": "buy" if (row["net_volume"] or 0) >= 0 else "sell",
            "strengthPct": strength_pct,
            "holderLabel": holder_label,
            "holderAlgo": algo,
            "avgAmount": round(avg_amount) if avg_amount else None,
            "marginable": eligibility["marginable"],
            "shortable": eligibility["shortable"],
            "dayTradeEligible": eligibility["dayTradeEligible"],
            "hasStockFutures": eligibility["hasStockFutures"],
        })
    return results


HOLDER_TIMELINE_MIN_NET_VOLUME = 500  # 盤中大戶力分頁的門檻：累計大單淨量 ≥ 500 張（前端 BIG_HOLDER_THRESHOLD）
HOLDER_HOT_PCT = 10.0  # 今日強勢股／弱勢股的大戶力門檻：≥ +10%／≤ −10%（前端 ST_HF_MIN）
HOLDER_TIMELINE_PCT = 10.0  # 老師版：盤中大戶力分頁的進榜門檻改成大戶力 ≥ +10%／≤ −10%（老師「≤-10 倒貨重點」；舊算法是淨量 ≥ 500 張）


def load_holder_timeline(
    trade_date: str,
    interval: str = "5m",
    codes: Iterable[str] | None = None,
    min_net_volume: int = HOLDER_TIMELINE_MIN_NET_VOLUME,
) -> dict[str, dict[str, Any]]:
    """盤中大戶力每檔的「什麼時候進名單」：一根一根累加主力副圖 K 棒，累計大單淨量第一次 ≥ +min_net_volume（多）
    ／≤ −min_net_volume（空）的那根就是進名單時間，再記那一邊的最高（最低）大戶力%、最後一根還在不在。
    2026-10-13 使用者：盤中大戶力多／空只看得到收盤那一刻（13:20）的名單，早上進過、後來掉出去的都不見了。
    回 {代號: {"bull": {firstTs, firstPct, peakPct, peakTs, still}, "bear": {...}}}，沒進過名單的代號不回。
    2026-10-13 使用者（今日強勢股要有發生時間）：另外每檔記大戶力 ≥ +10%／≤ −10% 的時間（不管張數門檻）：
    "hot": {"upFirst", "upSince", "downFirst", "downSince"}——First＝今天第一次到、Since＝最後一根還在的話，這一次是從哪根開始
    （中間跌回去又站回來就從站回來那根算；最後一根已經不在就是 None）。有過 hot 的代號也會回（可能沒有 bull／bear）。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    code_clause = ""
    code_params: list[str] = []
    if codes is not None:
        code_params = sorted({str(code).strip().upper() for code in codes if str(code).strip()})
        if not code_params:
            return {}
        code_clause = f" AND stock_code IN ({', '.join('?' for _ in code_params)})"
    with database.get_connection() as connection:
        rows = fetch_rows(
            connection,
            f"""
            SELECT stock_code, bar_ts, main_net_volume, main_buy_amount, main_sell_amount, total_amount,
                   big_buy_amount, big_sell_amount, big_available
            FROM main_force_bars
            WHERE trade_date = ? AND interval = ?{code_clause}
            ORDER BY stock_code, bar_ts
            """,
            (trade_date, interval, *code_params),
            by="stock_code",
        )
    from big_holder import avg_turnover

    out: dict[str, dict[str, Any]] = {}
    state: dict[str, Any] = {}
    by_code: dict[str, list[Any]] = {}
    for row in rows:
        by_code.setdefault(str(row["stock_code"]), []).append(row)
    # 老師版：那天每根 K 都有老師版欄位、算得出近 5 日均成交值的代號，進榜／站上 ±10% 都改看老師版大戶力
    teacher_avg = {}
    for code, code_rows in by_code.items():
        if code_rows and all(int(r["big_available"] or 0) for r in code_rows):
            avg = avg_turnover(code, trade_date)
            if avg:
                teacher_avg[code] = avg

    def finish(code: str) -> None:
        sides = state.get("sides") or {}
        hot = state.get("hot") or {}
        if not sides and not hot.get("upFirst") and not hot.get("downFirst"):
            return
        net = state["net"]
        if code in teacher_avg:
            last_pct = state.get("lastPct")
            for side, info in sides.items():
                info["still"] = last_pct is not None and (last_pct >= HOLDER_TIMELINE_PCT if side == "bull" else last_pct <= -HOLDER_TIMELINE_PCT)
        else:
            for side, info in sides.items():
                info["still"] = net >= min_net_volume if side == "bull" else net <= -min_net_volume
        result: dict[str, Any] = dict(sides)
        if hot.get("upFirst") or hot.get("downFirst"):
            result["hot"] = hot
        out[code] = result

    current = None
    for row in rows:
        code = str(row["stock_code"])
        if code != current:
            if current is not None:
                finish(current)
            current = code
            state = {"net": 0, "buy": 0.0, "sell": 0.0, "total": 0.0, "big": 0.0, "lastPct": None, "sides": {},
                     "hot": {"upFirst": None, "upSince": None, "downFirst": None, "downSince": None}}
        state["net"] += int(row["main_net_volume"] or 0)
        state["buy"] += float(row["main_buy_amount"] or 0)
        state["sell"] += float(row["main_sell_amount"] or 0)
        state["total"] = max(state["total"], float(row["total_amount"] or 0))
        state["big"] += float(row["big_buy_amount"] or 0) - float(row["big_sell_amount"] or 0)
        net = state["net"]
        teacher = code in teacher_avg
        bar_pct = state["big"] / teacher_avg[code] * 100 if teacher else compute_holder_strength_pct(state["buy"], state["sell"], state["total"])
        state["lastPct"] = bar_pct
        if bar_pct is not None:
            ts_hot, hot = int(row["bar_ts"]), state["hot"]
            for key, on in (("up", bar_pct >= HOLDER_HOT_PCT), ("down", bar_pct <= -HOLDER_HOT_PCT)):
                if on:
                    hot[key + "First"] = hot[key + "First"] or ts_hot
                    hot[key + "Since"] = hot[key + "Since"] or ts_hot
                else:
                    hot[key + "Since"] = None
        if teacher:
            side = "bull" if bar_pct >= HOLDER_TIMELINE_PCT else "bear" if bar_pct <= -HOLDER_TIMELINE_PCT else None
        else:
            side = "bull" if net >= min_net_volume else "bear" if net <= -min_net_volume else None
        if side is None:
            continue
        pct = round(bar_pct, 2) if bar_pct is not None else None
        ts = int(row["bar_ts"])
        info = state["sides"].get(side)
        if info is None:
            state["sides"][side] = {"firstTs": ts, "firstPct": pct, "peakPct": pct, "peakTs": ts}
        elif pct is not None and (info["peakPct"] is None or (pct > info["peakPct"] if side == "bull" else pct < info["peakPct"])):
            info["peakPct"], info["peakTs"] = pct, ts
    if current is not None:
        finish(current)
    return out


def load_daily_main_force_net(stock_code: str, interval: str = "5m") -> dict[str, int]:
    """單一股票依交易日彙總主力淨量，給日線圖副圖用。只涵蓋目前保留天數內
    （prune_old_bars 預設30個交易日）的資料，比這個範圍舊的交易日不會有值，
    是資料保留政策造成的預期限制，不是bug。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    with database.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT trade_date, SUM(main_net_volume) AS net_volume
            FROM main_force_bars
            WHERE stock_code = ? AND interval = ?
            GROUP BY trade_date
            """,
            (stock_code, interval),
        ).fetchall()
    return {row["trade_date"]: int(row["net_volume"] or 0) for row in rows}


def load_daily_main_force_net_map(trade_date: str, interval: str = "5m", codes: Iterable[str] | None = None) -> dict[str, int]:
    """某一天全市場每檔的主力累計淨量（張，正＝買超）：{代號: 淨量}（系統選股「大單淨買」條件用，2026-11-04 使用者）。
    只涵蓋資料保留天數內（prune_old_bars 預設 30 個交易日）、而且有被收集器追蹤到的股票；沒資料的代號不在裡面。
    codes＝只要這些代號：不給的話要掃整張表（索引都是代號開頭，沒有日期開頭的），給了就一批一批用索引查，結果一樣、快幾十倍。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    with database.get_connection() as connection:
        if codes is None:
            rows = connection.execute(
                "SELECT stock_code, SUM(main_net_volume) AS net_volume FROM main_force_bars WHERE trade_date = ? AND interval = ? GROUP BY stock_code",
                (trade_date, interval),
            ).fetchall()
        else:
            wanted = sorted({str(code).strip().upper() for code in codes if str(code).strip()})
            rows = []
            for start in range(0, len(wanted), 400):
                chunk = wanted[start:start + 400]
                rows.extend(connection.execute(
                    f"SELECT stock_code, SUM(main_net_volume) AS net_volume FROM main_force_bars "
                    f"WHERE stock_code IN ({','.join('?' for _ in chunk)}) AND interval = ? AND trade_date = ? GROUP BY stock_code",
                    (*chunk, interval, trade_date),
                ).fetchall())
    return {str(row["stock_code"]).upper(): int(row["net_volume"] or 0) for row in rows}


def load_daily_big_amounts(stock_code: str, interval: str = "5m") -> dict[str, tuple[float, float]]:
    """老師版大戶（同秒同方向併單 ≥7 張）依交易日彙總的買、賣金額（元），給日線圖副圖「老師版」用。
    那天只要有一根 5 分K 沒有老師版資料（還沒開始存、或只存了半天）就不給，避免畫出少算的半天；
    老師版從 2026-10-19 才開始存，更早的日子要切「單筆 20 張」。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    with database.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT trade_date, SUM(big_buy_amount) AS buy, SUM(big_sell_amount) AS sell
            FROM main_force_bars
            WHERE stock_code = ? AND interval = ?
            GROUP BY trade_date
            HAVING MIN(big_available) = 1
            """,
            (stock_code, interval),
        ).fetchall()
    return {row["trade_date"]: (float(row["buy"] or 0), float(row["sell"] or 0)) for row in rows}


def load_daily_io_volumes(stock_code: str, interval: str = "5m") -> dict[str, tuple[int, int]]:
    """全部外盤（buy_volume）、內盤（sell_volume）依交易日彙總的張數：{交易日: (外盤, 內盤)}，給日線 ioBuy／ioSell／ioNet 用
    （2026-12-21 使用者：後端存內外盤，要跟 XQ 萬紫千紅對數字）。寧可不給，也不給少算的數字，下面這些日子都不給：
    - 有一根 K 沒有內外盤資料（這欄位上線前的舊資料）或標了只收到一部分（重新部署後、盤中才訂閱的第一根，見 IO_PARTIAL_KEY）；
    - 根數不滿一整天（FULL_SESSION_BARS，5 分K 54 根）：重新部署停掉的那幾根、盤中才訂閱以前的那幾根根本沒有列，
      只看「有的那幾根」抓不到。冷門股某 5 分鐘整根沒成交、處置股分盤交易的日子也會因此不給。
    抓不到的：被擠掉訂閱又訂回來（中間沒有整根空掉）、行情漏送的逐筆。不拿官方日K的量比：那個量含盤後定價、鉅額交易，本來就比較大。
    5 分K 的 13:25 那根含 13:30 收盤撮合（即時、歷史逐筆兩條路徑都一樣），所以日彙總含收盤撮合；1 分K 的 13:30 那根不存、不含。
    跟主力副圖一樣只涵蓋資料保留天數內（prune_old_bars 預設 30 個交易日）。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    with database.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT trade_date, SUM(buy_volume) AS buy, SUM(sell_volume) AS sell
            FROM main_force_bars
            WHERE stock_code = ? AND interval = ?
            GROUP BY trade_date
            HAVING MIN(io_available) = 1 AND COUNT(*) >= ?
            """,
            (stock_code, interval, FULL_SESSION_BARS[interval]),
        ).fetchall()
    return {row["trade_date"]: (int(row["buy"] or 0), int(row["sell"] or 0)) for row in rows}


def load_daily_main_force_net_amount(stock_code: str, interval: str = "5m") -> dict[str, float]:
    """跟 load_daily_main_force_net 一樣依交易日彙總，但回傳金額（元）
    而不是張數；供需要金額門檻（例如「前日大單淨額 > 1 億元」）的訊號
    使用。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    with database.get_connection() as connection:
        rows = connection.execute(
            """
            SELECT trade_date, SUM(main_net_amount) AS net_amount
            FROM main_force_bars
            WHERE stock_code = ? AND interval = ?
            GROUP BY trade_date
            """,
            (stock_code, interval),
        ).fetchall()
    return {row["trade_date"]: float(row["net_amount"] or 0) for row in rows}


def previous_trade_date_with_data(stock_code: str, before_date: str, interval: str = "5m") -> str | None:
    """回傳這檔股票在 before_date 之前，最近一個有主力副圖資料的交易日；
    沒有更早資料時回 None。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    with database.get_connection() as connection:
        row = connection.execute(
            """
            SELECT trade_date FROM main_force_bars
            WHERE stock_code = ? AND interval = ? AND trade_date < ?
            ORDER BY trade_date DESC LIMIT 1
            """,
            (stock_code, interval, before_date),
        ).fetchone()
    return row["trade_date"] if row else None


def latest_trade_date_with_data(before_date: str, interval: str = "5m") -> str | None:
    """before_date 之前（不含）最近一個有任何主力副圖資料的交易日；沒有就 None。
    排行端點在今天還沒有資料時（午夜過後到下一個交易日開盤前）拿來沿用上一個交易日。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    # 這一句要掃整張表（沒有哪個索引是日期開頭的，正式站 0.15 秒、冷的時候更久），週末、假日、開盤前每個排行／大戶力請求都會跑一次。
    # 答案只有「多出一個以前沒有的日子」或「刪過資料」才會變——dates_version() 正好就是這兩件事，所以照版本記著。
    # 只記 5 分K：版本只跟著 5 分K 的寫入走（_touched）。
    memo_key = (before_date, interval) if interval == "5m" else None
    version = dates_version() if memo_key else None   # 查之前先拿
    if memo_key:
        with _version_lock:
            entry = _latest_date_memo.get(memo_key)
        if entry and entry[0] == version and time.monotonic() - entry[1] < LATEST_DATE_MEMO_SECONDS:
            return entry[2]
    with database.get_connection() as connection:
        row = connection.execute(
            "SELECT MAX(trade_date) AS trade_date FROM main_force_bars WHERE interval = ? AND trade_date < ?",
            (interval, before_date),
        ).fetchone()
    found = row["trade_date"] if row and row["trade_date"] else None
    if memo_key:
        with _version_lock:
            if len(_latest_date_memo) >= 8:
                _latest_date_memo.clear()
            _latest_date_memo[memo_key] = (version, time.monotonic(), found)
    return found


def list_tracked_stock_codes(trade_date: str, interval: str = "1m") -> list[str]:
    """今日已有主力副圖資料的股票代號；用來找「目前實際在追蹤」的股票，
    不需要另外掃描或訂閱。"""
    if interval not in {"1m", "5m"}:
        raise ValueError(f"不支援 interval: {interval}")
    _ensure_table()
    with database.get_connection() as connection:
        rows = connection.execute(
            "SELECT DISTINCT stock_code FROM main_force_bars WHERE trade_date = ? AND interval = ?",
            (trade_date, interval),
        ).fetchall()
    return sorted(str(row["stock_code"]) for row in rows)


def prune_old_bars(keep_days: int = 30) -> int:
    """只保留最近 keep_days 個「有資料的交易日」，刪掉更早的1分/5分主力副圖，
    避免資料庫無限長大。用實際存在的 trade_date 決定，不是單純的日曆天數，
    所以會自動跳過假日。"""
    _ensure_table()
    keep_days = max(1, int(keep_days))
    with database.get_connection() as connection:
        rows = connection.execute(
            "SELECT DISTINCT trade_date FROM main_force_bars ORDER BY trade_date DESC LIMIT ?",
            (keep_days,),
        ).fetchall()
        if len(rows) < keep_days:
            return 0  # 資料還不滿 keep_days 天，還不用清
        cutoff_date = rows[-1]["trade_date"]
        cursor = connection.execute(
            "DELETE FROM main_force_bars WHERE trade_date < ?",
            (cutoff_date,),
        )
        removed = int(cursor.rowcount or 0)
    if removed:
        _touched(removed=True)
    return removed


def purge_out_of_session_bars() -> int:
    """一次性清理：收集器過去沒有限制09:00-13:30盤中連續交易時段，若上游把
    盤後定價撮合（14:00-14:30）誤判成一根K棒，就會被存進來，讓排行的
    MAX(bar_ts)顯示成盤後時間，蓋掉真正的盤中最後一筆。_rows_for_bars
    已經擋掉新資料，這裡是清掉舊資料庫裡已經寫進去的髒資料，不用等
    30天保留期自然淘汰。之後每次應該都刪0筆（冪等）。"""
    _ensure_table()
    with database.get_connection() as connection:
        rows = connection.execute("SELECT DISTINCT bar_ts FROM main_force_bars").fetchall()
        bad_ts = [int(row["bar_ts"]) for row in rows if not is_regular_otc_session(row["bar_ts"])]
        if not bad_ts:
            return 0
        placeholders = ",".join("?" for _ in bad_ts)
        cursor = connection.execute(
            f"DELETE FROM main_force_bars WHERE bar_ts IN ({placeholders})", bad_ts
        )
        removed = int(cursor.rowcount or 0)
    if removed:
        _touched(removed=True)
    return removed


def main_force_storage_status() -> dict[str, Any]:
    _ensure_table()
    with database.get_connection() as connection:
        row = connection.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT stock_code) AS codes, COUNT(DISTINCT trade_date) AS dates, MIN(trade_date) AS first_date, MAX(trade_date) AS last_date FROM main_force_bars"
        ).fetchone()
    return {
        "barCount": int(row["n"]), "stockCount": int(row["codes"]),
        "tradeDateCount": int(row["dates"]), "firstTradeDate": row["first_date"],
        "lastTradeDate": row["last_date"],
    }
