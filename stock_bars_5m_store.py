"""個股 5 分 K 本機持久化：讓五分鐘K訊號的 MA20 跨日接續。

五分鐘K訊號監視器（intraday_kline_signals）的 state.closes 原本每天從零開始累積：
5 分 K MA20 要 20 根、MA20 斜率再多 1 根，也就是 10:45 之後才算得出來。當時的12空（一二空，
已移除）第③步破位要「20MA 正在下彎」，這類靠 20MA 斜率的訊號 10:45 前根本不可能成立，跟一般看盤軟體的 5 分 K MA20
（跨日連續，09:10 就有值、有斜率）不一樣；2026-09-23 盤中一二空整天是 0 就是這個原因。

這裡把每根走完的個股 5 分 K 存進既有的 bars_5m 表（跟櫃買指數 OTC_INDEX 共用同一張表、
同一種 bar_time 格式），隔天開盤前把昨天最後幾根種進 state，MA20／斜率從當天第一根起
就跟看盤軟體一致。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from database import get_connection, initialize_database, save_bars
from packed_rows import fetch_rows
from otc_index import OTC_INDEX_HUB_CODE, TW_TZ, is_regular_otc_session
from trading_days import previous_trading_day

# 只留最近幾個日曆天：660 檔 × 每天 54 根，留太久資料庫會一直長；種子只要昨天那幾根。
# 2026-12-08 15 → 25：RSI 共振 15 分K 的 200 根均線要 600 根 5 分K（約 11～12 個交易日），15 個日曆天不夠
KEEP_CALENDAR_DAYS = 25


def _bar_row(bar: dict[str, Any]) -> dict[str, Any] | None:
    try:
        ts = int(bar["ts"])
        row = {
            "time": datetime.fromtimestamp(ts / 1000, TW_TZ),
            "open": float(bar["open"]),
            "high": float(bar["high"]),
            "low": float(bar["low"]),
            "close": float(bar["close"]),
            "volume": max(0, int(bar.get("volume", 0) or 0)),
        }
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not is_regular_otc_session(ts) or min(row["open"], row["high"], row["low"], row["close"]) <= 0:
        return None
    return row


def save_stock_bars_5m(code: str, bars: list[dict[str, Any]]) -> int:
    """存一檔股票的 5 分 K（bar 用 ts 毫秒＋OHLCV，跟 hub / kbars 同格式）；回傳存了幾根。"""
    code = str(code).strip().upper()
    if not code or code == OTC_INDEX_HUB_CODE:
        return 0
    rows = [row for row in (_bar_row(bar) for bar in bars) if row is not None]
    if not rows:
        return 0
    initialize_database()
    return save_bars("bars_5m", code, rows)


def save_stock_bars_5m_many(bars_by_code: dict[str, list[dict[str, Any]]]) -> int:
    """多檔股票一次寫進同一個交易：即時路徑每 5 分鐘一百多檔同時走完一根 K，
    不要在 tick 執行緒上每檔各開一次交易。"""
    rows: list[tuple[Any, ...]] = []
    for code, bars in bars_by_code.items():
        code = str(code).strip().upper()
        if not code or code == OTC_INDEX_HUB_CODE:
            continue
        for bar in bars:
            row = _bar_row(bar)
            if row is None:
                continue
            rows.append((
                code, row["time"].isoformat(), row["open"], row["high"], row["low"], row["close"], row["volume"],
            ))
    if not rows:
        return 0
    initialize_database()
    with get_connection() as connection:
        connection.executemany(
            """
            INSERT INTO bars_5m (stock_code, bar_time, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stock_code, bar_time) DO UPDATE SET
                open = excluded.open,
                high = excluded.high,
                low = excluded.low,
                close = excluded.close,
                volume = excluded.volume
            """,
            rows,
        )
    return len(rows)


def load_stock_bars_5m_before(code: str, trade_date: str, limit: int) -> list[dict[str, Any]]:
    """回傳 trade_date 之前、最後 limit 根已存的 5 分 K（bar-start ts 由小到大）。"""
    code = str(code).strip().upper()
    if not code or int(limit) <= 0:
        return []
    initialize_database()
    with get_connection() as connection:
        rows = fetch_rows(
            connection,
            """SELECT bar_time, open, high, low, close, volume
               FROM bars_5m
               WHERE stock_code = ? AND bar_time < ?
               ORDER BY bar_time DESC
               LIMIT ?""",
            (code, str(trade_date)[:10], int(limit)),
        )
    bars: list[dict[str, Any]] = []
    for row in rows:
        try:
            moment = datetime.fromisoformat(str(row["bar_time"]))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=TW_TZ)
        bars.append({
            "ts": int(moment.timestamp() * 1000),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": int(row["volume"]),
        })
    bars.reverse()
    return bars


def load_stock_bars_5m_on(code: str, trade_date: str) -> list[dict[str, Any]]:
    """回傳 trade_date 當天（含）已存的 5 分 K（bar-start ts 由小到大）。跟 load_stock_bars_5m_before
    （撈 trade_date 之前）互補，用於診斷／回放某一天已經走完的即時路徑（例如 5 分 K 訊號狀態機追蹤）。"""
    code = str(code).strip().upper()
    if not code:
        return []
    initialize_database()
    with get_connection() as connection:
        rows = fetch_rows(
            connection,
            """SELECT bar_time, open, high, low, close, volume
               FROM bars_5m
               WHERE stock_code = ? AND bar_time >= ? AND bar_time < ? || 'z'
               ORDER BY bar_time""",
            (code, str(trade_date)[:10], str(trade_date)[:10]),
        )
    bars: list[dict[str, Any]] = []
    for row in rows:
        try:
            moment = datetime.fromisoformat(str(row["bar_time"]))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=TW_TZ)
        bars.append({
            "ts": int(moment.timestamp() * 1000),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": int(row["volume"]),
        })
    return bars


SESSION_OPEN = (9, 0)
LAST_BAR_START = (13, 25)  # 最後一根5分K是13:25~13:30，收盤前最後一根的「起始」時間
FULL_SESSION_BAR_SECONDS = 5 * 60


FULL_SESSION_BAR_COUNT = 54   # 09:00～13:25 起始，每 5 分鐘一根


def tick_size(price: float) -> float:
    """台股個股升降單位（ETF 更細，用這個只會比較寬鬆）。"""
    price = abs(float(price))
    if price < 10:
        return 0.01
    if price < 50:
        return 0.05
    if price < 100:
        return 0.1
    if price < 500:
        return 0.5
    if price < 1000:
        return 1.0
    return 5.0


def prices_match(value: float, official: float) -> bool:
    """差在一個升降單位或 0.1% 以內就算一樣（浮點雜訊、Yahoo float32 都吃得下）。"""
    tolerance = max(tick_size(official), abs(float(official)) * 0.001)
    return abs(float(value) - float(official)) <= tolerance + 1e-9


def _official_prices(row: Any) -> dict[str, float] | None:
    try:
        prices = {key: float(row[key]) for key in ("open", "high", "low", "close")}
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    # 當天沒成交（官方給 0）就沒得比
    return prices if min(prices.values()) > 0 else None


def load_official_daily_prices(code: str, start_date: str, end_date: str) -> dict[str, dict[str, float]]:
    """官方日K（bars_1d）的開高低收，{交易日: {...}}；只讀價格，不看成交量。"""
    code = str(code).strip().upper()
    if not code:
        return {}
    initialize_database()
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT bar_time, open, high, low, close FROM bars_1d
               WHERE stock_code = ? AND bar_time >= ? AND bar_time < ? || 'z'""",
            (code, str(start_date)[:10], str(end_date)[:10]),
        ).fetchall()
    out: dict[str, dict[str, float]] = {}
    for row in rows:
        prices = _official_prices(row)
        if prices is not None:
            out[str(row["bar_time"])[:10]] = prices
    return out


def check_day_bars_5m(bars: list[dict[str, Any]], official: dict[str, float] | None = None) -> dict[str, Any]:
    """一檔股票「一天」的 5 分K 夠不夠完整（純函式，不碰資料庫）。

    2026-12-11 例行檢查：原本只看根數和第一根／最後一根的時間，12/11 09:00 重新部署漏掉開盤那幾分鐘的股票
    （09:00 那根開 303、官方開 306）也算完整，收盤後校正就整檔跳過不重抓。現在多跟官方日K對價格：
    09:00 那根的開盤、當天最高／最低、13:25 那根的收盤，差超過一個升降單位（或 0.1%）就算不完整。
    不看成交量：官方日K的量含盤後定價、鉅額交易，5 分K加總本來就會比較少。

    structureOk：09:00～13:25 每一根都在。pricesOk：True／False，沒有官方日K可比時 None。
    只拿「在的那幾根」比價格（缺 09:00 就不比開盤、缺 13:25 就不比收盤、根數不齊不比高低），
    所以 pricesOk=False 代表「有的那幾根本身就錯」，跟「少幾根」分得開。"""
    rows: dict[int, dict[str, Any]] = {}
    for bar in bars or []:
        try:
            rows[int(bar["ts"])] = bar
        except (KeyError, TypeError, ValueError):
            continue
    problems: list[str] = []
    if not rows:
        return {"barCount": 0, "structureOk": False, "pricesOk": None, "complete": False, "problems": ["當天沒有 5 分K"],
                "missing": FULL_SESSION_BAR_COUNT}
    first_ts = min(rows)
    day = datetime.fromtimestamp(first_ts / 1000, TW_TZ)
    open_ts = int(day.replace(hour=SESSION_OPEN[0], minute=SESSION_OPEN[1], second=0, microsecond=0).timestamp() * 1000)
    last_ts = int(day.replace(hour=LAST_BAR_START[0], minute=LAST_BAR_START[1], second=0, microsecond=0).timestamp() * 1000)
    expected = range(open_ts, last_ts + 1, FULL_SESSION_BAR_SECONDS * 1000)
    missing = [ts for ts in expected if ts not in rows]
    structure_ok = not missing
    if missing:
        labels = [datetime.fromtimestamp(ts / 1000, TW_TZ).strftime("%H:%M") for ts in missing[:4]]
        problems.append(f"少 {len(missing)} 根（{'、'.join(labels)}{'…' if len(missing) > 4 else ''}）")

    # 13:25 那根量是 0：Yahoo 13:30 收盤撮合那分鐘只有收盤價、量一律 0，備援補的就會這樣（價格對、收盤撮合的量沒了）。
    # 只是標記、不算「不完整」（收盤後校正照舊跳過，Yahoo 也補不了），給週一永豐重建工具挑出來重抓（2026-12-11 例行檢查）。
    close_volume = rows[last_ts].get("volume") if last_ts in rows else None
    try:
        close_volume_zero = close_volume is not None and float(close_volume) <= 0
    except (TypeError, ValueError):
        close_volume_zero = False

    prices_ok: bool | None = None
    if official:
        prices_ok = True
        checks: list[tuple[str, float, float]] = []
        if open_ts in rows:
            checks.append(("09:00 開盤", float(rows[open_ts]["open"]), official["open"]))
        if last_ts in rows:
            checks.append(("13:25 收盤", float(rows[last_ts]["close"]), official["close"]))
        if structure_ok:
            checks.append(("最高", max(float(bar["high"]) for bar in rows.values()), official["high"]))
            checks.append(("最低", min(float(bar["low"]) for bar in rows.values()), official["low"]))
        for label, value, expected_value in checks:
            if not prices_match(value, expected_value):
                prices_ok = False
                problems.append(f"{label} {round(value, 2):g}，官方 {round(expected_value, 2):g}")
    return {
        "barCount": len(rows), "structureOk": structure_ok, "pricesOk": prices_ok,
        "complete": structure_ok and prices_ok is not False, "problems": problems, "missing": len(missing),
        "closeVolumeZero": close_volume_zero,
    }


def merge_fallback_bar(base: dict[str, Any] | None, fallback: dict[str, Any]) -> dict[str, Any]:
    """資料庫那天價格跟官方對不上、改用備援（Yahoo）那份時，同一根 5 分K 怎麼合（2026-12-11 例行檢查）。

    兩份都只是「少收到一些成交」的版本（資料庫漏的是重新部署前那幾分鐘），量比較多的那根看到的成交比較完整，用它；
    一樣多就用備援（它那天的價格已經跟官方對過）。備援這根量是 0、資料庫那根有量：那是 Yahoo 13:30 收盤撮合那分鐘
    （只有收盤價、量一律 0），資料庫那根留著（收盤撮合的量在這裡，2408 12/11 是 1965 張），只把收盤價換成備援的、
    高低價把它包進來。不然整根換成 Yahoo 的，13:25 的量就變 0。"""
    if base is None:
        return dict(fallback)
    try:
        base_volume = float(base.get("volume") or 0)
        fallback_volume = float(fallback.get("volume") or 0)
    except (TypeError, ValueError):
        return dict(fallback)
    if fallback_volume <= 0 < base_volume:
        close = float(fallback["close"])
        return {**base, "high": max(float(base["high"]), close), "low": min(float(base["low"]), close), "close": close}
    if fallback_volume >= base_volume:
        return dict(fallback)
    return dict(base)


def bars_5m_coverage_report(code: str, trade_date: str) -> dict[str, Any]:
    """資料庫裡這檔 trade_date 的 5 分K 跟官方日K 比一次（見 check_day_bars_5m）。"""
    code = str(code).strip().upper()
    day = str(trade_date)[:10]
    if not code:
        return {"code": code, "tradeDate": day, **check_day_bars_5m([])}
    bars = load_stock_bars_5m_on(code, day)
    try:
        official = load_official_daily_prices(code, day, day).get(day)
    except Exception:  # noqa: BLE001 — 日K讀不到就只看根數，跟以前一樣
        official = None
    return {"code": code, "tradeDate": day, "officialAvailable": official is not None, **check_day_bars_5m(bars, official)}


def bars_5m_coverage_complete(code: str, trade_date: str) -> bool:
    """trade_date 當天這檔股票的 5 分 K 是不是從開盤（09:00）到收盤前最後一根（13:25）都有、
    中間沒有缺根，而且（官方日K已經有的話）開高低收對得上官方。完整代表即時路徑當天全程都有正常追蹤到、
    基準沒有算錯（沒有晚訂閱），收盤後校正可以直接信任即時算出的訊號、跳過這檔的歷史 kbars 重抓——全市場逐檔重抓
    很吃永豐的歷史流量額度，大多數股票即時路徑其實整天都追得到，值得先看有沒有必要再抓。
    """
    return bool(bars_5m_coverage_report(code, trade_date)["complete"])


def coverage_reports_for_day(trade_date: str, codes: Any = None) -> dict[str, dict[str, Any]]:
    """一天、很多檔一次對：整天的 5 分K、官方日K 各查一次（重建工具的試算用，不用一檔查兩次）。"""
    day = str(trade_date)[:10]
    wanted = {str(code).strip().upper() for code in codes} if codes is not None else None
    initialize_database()
    by_code: dict[str, list[dict[str, Any]]] = {}
    official: dict[str, dict[str, float]] = {}
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT stock_code, bar_time, open, high, low, close, volume FROM bars_5m
               WHERE bar_time >= ? AND bar_time < ? || 'z' AND stock_code != ?""",
            (day, day, OTC_INDEX_HUB_CODE),
        ).fetchall()
        daily_rows = connection.execute(
            "SELECT stock_code, open, high, low, close, volume FROM bars_1d WHERE bar_time >= ? AND bar_time < ? || 'z'",
            (day, day),
        ).fetchall()
    for row in rows:
        code = str(row["stock_code"]).strip().upper()
        if wanted is not None and code not in wanted:
            continue
        try:
            moment = datetime.fromisoformat(str(row["bar_time"]))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=TW_TZ)
        by_code.setdefault(code, []).append({
            "ts": int(moment.timestamp() * 1000), "open": float(row["open"]), "high": float(row["high"]),
            "low": float(row["low"]), "close": float(row["close"]), "volume": int(row["volume"] or 0),
        })
    official_volume: dict[str, float] = {}
    for row in daily_rows:
        prices = _official_prices(row)
        if prices is not None:
            official[str(row["stock_code"]).strip().upper()] = prices
            official_volume[str(row["stock_code"]).strip().upper()] = float(row["volume"] or 0)
    targets = wanted if wanted is not None else set(by_code)
    return {
        code: {"code": code, "tradeDate": day, "officialAvailable": code in official,
               "volumeSum": sum(bar["volume"] for bar in by_code.get(code, [])), "officialVolume": official_volume.get(code),
               **check_day_bars_5m(by_code.get(code, []), official.get(code))}
        for code in sorted(targets)
    }


DAY_BATCH_MAX_CODES = 200
DAY_BATCH_PREV_DAYS = 5        # 那天以前帶幾根日K（首頁 905／1+2 看昨高、昨低、昨收）
DAY_BATCH_LOOKBACK_DAYS = 30   # 日K 往前找多遠（春節連假也夠；停牌更久的不給，前端改問單檔的）


def _day_problem(bars: list[dict[str, Any]], official: dict[str, float], volume: float) -> str:
    """這天的 5 分K 可不可以直接用（bars 由早到晚）：可以回空字串，不行回原因。54 根都在：開高低收對得上官方就好。
    冷門股某 5 分鐘沒成交就沒有那一根，不是漏收：第一根的開盤、最後一根的收盤、最高、最低都對得上，
    而且加起來的量有官方的 98%（官方還多算盤後定價，本來就會多一點）才算；差更多的是真的漏收，讓單檔那支去補。"""
    report = check_day_bars_5m(bars, official)
    if report["structureOk"]:
        if report["complete"]:
            return ""
        quiet = sum(1 for b in bars if not b["volume"])      # 補出來的（沒成交）有幾根、09:00 那根有沒有成交：查原因用
        return "、".join(report["problems"]) + f"（量 0 的 {quiet} 根，09:00 量 {bars[0]['volume']}）"
    pairs = ((bars[0]["open"], "open"), (bars[-1]["close"], "close"), (max(b["high"] for b in bars), "high"), (min(b["low"] for b in bars), "low"))
    wrong = [key for value, key in pairs if not prices_match(value, official[key])]
    traded = sum(b["volume"] for b in bars)
    if wrong or volume <= 0 or traded < volume * 0.98:
        return f"{len(bars)} 根，量 {traded}／官方 {volume:g}" + (f"，{'、'.join(wrong)} 不符" if wrong else "")
    return ""


def day_bars_batch(trade_date: str, codes: Any, skipped: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """一天、很多檔一次給（只讀資料庫：不訂閱、不抓永豐）：那天 54 根 5 分K＋那天以前最後 5 根日K。

    2026-12-26 例行檢查：首頁 905／1+2 突破、跌破四欄開網頁要一檔一檔問 124 檔 × 2 次，23 秒才列完；
    而且單檔那支（/api/hub/history5m）每問一次就去訂閱那檔、背景抓永豐的歷史 kbars。
    日K：前一個交易日的那根在才給（昨高、昨低、昨收靠它），不在的整檔不列，前端改問單檔。
    5 分K：只給不會再變的——官方日K 已經出來、對得上（見 _day_problem）；其他的（盤中、剛收盤、漏收）m5 是 null，前端只問單檔的 5 分K。
    有給 skipped 就把少給的原因寫進去。
    回 {代號: {"m5": [[開, 高, 低, 收] 或 null（那 5 分鐘沒成交） × 54（09:00 起每 5 分鐘）], "d1": [[日期, 開, 高, 低, 收], …舊到新]}}（m5 整個是 null＝沒得給）。"""
    day = date.fromisoformat(str(trade_date)[:10])
    wanted = list(dict.fromkeys(str(code).strip().upper() for code in codes))
    wanted = [code for code in wanted if code and code != OTC_INDEX_HUB_CODE][:DAY_BATCH_MAX_CODES]
    if not wanted:
        return {}
    initialize_database()
    marks = ",".join("?" * len(wanted))
    day_text, since = day.isoformat(), (day - timedelta(days=DAY_BATCH_LOOKBACK_DAYS)).isoformat()
    with get_connection() as connection:
        rows = fetch_rows(
            connection,
            f"""SELECT stock_code, bar_time, open, high, low, close, volume FROM bars_5m
                WHERE stock_code IN ({marks}) AND bar_time >= ? AND bar_time < ? || 'z' ORDER BY stock_code, bar_time""",
            (*wanted, day_text, day_text), by="stock_code",
        )
        daily_rows = fetch_rows(
            connection,
            f"""SELECT stock_code, bar_time, open, high, low, close, volume FROM bars_1d
                WHERE stock_code IN ({marks}) AND bar_time >= ? AND bar_time < ? || 'z' ORDER BY stock_code, bar_time""",
            (*wanted, since, day_text), by="stock_code",
        )
    bars: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        try:
            moment = datetime.fromisoformat(str(row["bar_time"]))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=TW_TZ)
        bars.setdefault(row["stock_code"], []).append({
            "ts": int(moment.timestamp() * 1000), "open": float(row["open"]), "high": float(row["high"]),
            "low": float(row["low"]), "close": float(row["close"]), "volume": int(row["volume"] or 0),
        })
    official: dict[str, tuple[dict[str, float], float]] = {}
    before: dict[str, list[list[Any]]] = {}
    for row in daily_rows:
        code, when = row["stock_code"], str(row["bar_time"])[:10]
        if when == day_text:
            prices = _official_prices(row)
            if prices is not None:
                official[code] = (prices, float(row["volume"] or 0))
        else:
            before.setdefault(code, []).append([when, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])])
    yesterday = previous_trading_day(day_text).isoformat()
    open_ts = int(datetime(day.year, day.month, day.day, *SESSION_OPEN, tzinfo=TW_TZ).timestamp() * 1000)
    out: dict[str, dict[str, Any]] = {}
    for code in wanted:
        mine, prev = bars.get(code), before.get(code)
        if not prev or prev[-1][0] != yesterday:
            if skipped is not None:
                skipped[code] = "前一天沒有日K"
            continue
        why = "沒有 5 分K" if not mine else "官方日K 還沒有" if code not in official else _day_problem(mine, *official[code])
        slots: list[Any] | None = None
        if why:
            if skipped is not None:
                skipped[code] = why
        else:
            slots = [None] * FULL_SESSION_BAR_COUNT
            for bar in mine or []:
                slot, rest = divmod(bar["ts"] - open_ts, FULL_SESSION_BAR_SECONDS * 1000)
                if rest == 0 and 0 <= slot < FULL_SESSION_BAR_COUNT:
                    slots[slot] = [bar["open"], bar["high"], bar["low"], bar["close"]]
        out[code] = {"m5": slots, "d1": prev[-DAY_BATCH_PREV_DAYS:]}
    return out


def prune_stock_bars_5m(keep_calendar_days: int = KEEP_CALENDAR_DAYS, today: str | None = None) -> int:
    """刪掉個股太舊的 5 分 K；櫃買指數 OTC_INDEX 那些由 otc_index_store 自己管，不動。"""
    today_date = date.fromisoformat(str(today)[:10]) if today else datetime.now(TW_TZ).date()
    cutoff = (today_date - timedelta(days=max(1, int(keep_calendar_days)))).isoformat()
    initialize_database()
    with get_connection() as connection:
        cursor = connection.execute(
            "DELETE FROM bars_5m WHERE stock_code != ? AND bar_time < ?",
            (OTC_INDEX_HUB_CODE, cutoff),
        )
        return int(cursor.rowcount or 0)
