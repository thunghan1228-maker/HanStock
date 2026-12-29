"""Persist explicitly requested date repairs, including partially collected days.

Only the existing repair worker processes jobs. Empty/quota-limited attempts retain
the request and the original bars; a restart or a new trading day cannot lose it.
"""
import json
import time
from datetime import datetime, timedelta, timezone

from database import get_connection
from trading_days import is_trading_day

TW_TZ = timezone(timedelta(hours=8))
REDO_DAYS = 7   # 幾天內、用舊版補完的日子可以再補一次（見 request_main_force_backfill）


def _in_official_groups(code: str) -> bool:
    """這檔股票是不是在 stock_groups.py 的 67 個官方族群裡。使用者 2026-09-23 要求主力歷史
    每日回補只補這個範圍：逐檔打 Shioaji 歷史 kbars／逐筆是額度最大消耗者之一，67 個族群
    以外的股票（例如使用者搜尋、任意打開的個股）不在我們固定追蹤的範圍，不需要每天背景回補。
    即時開圖當下的資料（get_resilient_stock_bars）不受影響，這裡只管背景排程這條路徑。"""
    import stock_groups
    code = str(code).strip().upper()
    return any(  # 股期標的是特殊清單不是族群，不算（2026-09-24 使用者：只掃 67 個族群）
        code == str(member_code).strip().upper()
        for name, members in stock_groups.STOCK_GROUPS.items() if name not in stock_groups.SPECIAL_GROUP_NAMES
        for member_code, _name in members
    )


def _schema(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS main_force_backfill_jobs (
        stock_code TEXT NOT NULL, trade_date TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', next_attempt REAL NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, result_json TEXT,
        PRIMARY KEY(stock_code, trade_date)
    )""")


def request_main_force_backfill(code, trade_date, *, now=None):
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, TW_TZ).date()
    requested_date = datetime.strptime(trade_date, "%Y-%m-%d").date()
    if not today - timedelta(days=400) <= requested_date <= today:
        raise ValueError("主力回補日期須在過去 400 天內，且不可為未來日期")
    if not _in_official_groups(code):
        # 不建工作、不碰資料庫：這檔不在我們固定追蹤的55個族群，背景回補不管它。
        return {"queued": False, "status": "not_in_official_groups", "attempts": 0,
                "nextAttemptAt": None, "result": None}
    # The API validates the ticker before entering this function.
    with get_connection() as connection:
        _schema(connection)
        # next_attempt=0讓這裡明確要求的(code,date)搶在背景批次排程前面
        # (queue_backfill_for_codes用真實時間戳記，見該函式)。如果這組合
        # 已經被批次排過、但還沒真的嘗試過(attempts=0)，一樣promote到
        # 最前面；已經真的跑過、正在退避重試中的(attempts>0，例如額度
        # 用完或「盤後才能真正確認完成」)不去動它，尊重既有的重試/延後
        # 邏輯，不然使用者重複查看同一支股票會一直打斷正常的backoff。
        connection.execute("""INSERT INTO main_force_backfill_jobs
            (stock_code, trade_date, next_attempt) VALUES (?, ?, 0)
            ON CONFLICT(stock_code, trade_date) DO UPDATE SET next_attempt = 0
            WHERE status = 'pending' AND attempts = 0""", (code, trade_date))
        # 2026-12-29：以前補完的不含 5 分K 13:25 那根（收盤撮合），最近幾天的可以再補一次；補過新版的（結果裡有 closing_bar）不會重跑
        if requested_date >= today - timedelta(days=REDO_DAYS):
            connection.execute("""UPDATE main_force_backfill_jobs SET status = 'pending', attempts = 0, next_attempt = 0
                WHERE stock_code = ? AND trade_date = ? AND status = 'complete' AND COALESCE(result_json, '') NOT LIKE '%"closing_bar"%'""",
                (code, trade_date))
        row = connection.execute("""SELECT status, attempts, next_attempt, result_json
            FROM main_force_backfill_jobs WHERE stock_code=? AND trade_date=?""", (code, trade_date)).fetchone()
    return {"queued": row["status"] == "pending", "status": row["status"],
            "attempts": row["attempts"], "nextAttemptAt": row["next_attempt"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None}


def list_main_force_backfill_jobs(code):
    """查詢指定股票所有已排入的主力副圖回補工作狀態；用來診斷「為什麼歷史
    主力買賣力還沒補回來」——是根本沒排到、卡在pending重試、還是已經跑過
    但失敗了(result裡會有錯誤訊息)。"""
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute(
            """SELECT trade_date, status, attempts, next_attempt, result_json
               FROM main_force_backfill_jobs WHERE stock_code=?
               ORDER BY trade_date DESC""",
            (code,),
        ).fetchall()
    return [
        {
            "tradeDate": row["trade_date"],
            "status": row["status"],
            "attempts": row["attempts"],
            "nextAttemptAt": row["next_attempt"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
        }
        for row in rows
    ]


def queue_backfill_for_codes(codes, dates, *, now=None):
    """一次性把多檔股票 x 多個交易日排進回補佇列，用單一連線+executemany，
    比逐一呼叫request_main_force_backfill快很多(避免成百上千次個別連線)。
    不驗證日期範圍——呼叫端(queue_backfill_for_all_group_stocks)自己產生的
    日期一定合法，這裡只負責快速批次寫入。重複排(已經pending/complete的
    組合)用INSERT OR IGNORE，安全、不會重置重試進度。"""
    now = time.time() if now is None else now
    rows = [(code, date, now) for code in codes for date in dates]
    if not rows:
        return 0
    with get_connection() as connection:
        _schema(connection)
        connection.executemany(
            """INSERT OR IGNORE INTO main_force_backfill_jobs
               (stock_code, trade_date, next_attempt) VALUES (?, ?, ?)""",
            rows,
        )
    return len(rows)


def _recent_trading_days(days, now):
    today = datetime.fromtimestamp(now, TW_TZ).date()
    dates: list[str] = []
    cursor = today - timedelta(days=1)
    while len(dates) < days:
        if is_trading_day(cursor):
            dates.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return dates


def queue_backfill_for_all_group_stocks(days=3, *, now=None):
    """把stock_groups.py所有族群的股票(去重)過去days個平日(不含今天)排進
    主力副圖回補佇列；讓即使沒被使用者手動點開過的股票，之後打開圖表時
    主力買賣力也補得回來，不用每支股票各自等第一次被瀏覽才開始回補。
    呼叫成本低(純SQLite寫入，不含任何Shioaji連線)，重複呼叫(例如每次
    重新部署)對已經排過的組合是安全的no-op，可以放心在啟動時執行。
    預設只排最近3個平日：使用者明確說主力副圖補3天就夠，不用30天，逐筆
    回補是Shioaji歷史額度的最大消耗者，之後的日子由每天的即時落盤自然累積。"""
    import stock_groups
    now = time.time() if now is None else now
    codes = sorted({
        code for name, members in stock_groups.STOCK_GROUPS.items() if name not in stock_groups.SPECIAL_GROUP_NAMES
        for code, _name in members
    })
    dates = _recent_trading_days(days, now)
    attempted = queue_backfill_for_codes(codes, dates, now=now)
    return {"stockCount": len(codes), "dates": dates, "attempted": attempted}


def prune_pending_backfill_jobs(days=3, *, now=None):
    """刪掉比最近days個平日還舊、還沒完成的回補工作（之前排的30天批次留下一萬多筆
    pending，每天都會繼續吃Shioaji逐筆額度）；已完成的紀錄不動。回傳刪除筆數。"""
    now = time.time() if now is None else now
    cutoff = min(_recent_trading_days(days, now))
    with get_connection() as connection:
        _schema(connection)
        cursor = connection.execute(
            "DELETE FROM main_force_backfill_jobs WHERE status = 'pending' AND trade_date < ?",
            (cutoff,),
        )
        return max(0, int(cursor.rowcount or 0))


def process_main_force_backfill_job(*, service=None, now=None, backfill=None):
    now = time.time() if now is None else now
    # Lease one job without holding a SQLite write transaction during broker I/O.
    with get_connection() as connection:
        _schema(connection)
        connection.execute("BEGIN IMMEDIATE")
        # 使用者明確要求的(next_attempt=0)先做；其餘批次工作「最近的交易日優先」：
        # Shioaji一天500MB的歷史額度撐不完全族群x30天，照原本插入順序(逐檔把30天
        # 跑完)會變成少數幾檔補滿30天、其他幾百檔什麼都沒有；最近日期優先則是
        # 每一檔都先有最近幾天的主力副圖，日線圖上最常看的區間最先補齊。
        row = connection.execute("""SELECT stock_code, trade_date FROM main_force_backfill_jobs
            WHERE status='pending' AND next_attempt<=?
            ORDER BY CASE WHEN next_attempt = 0 THEN 0 ELSE 1 END, trade_date DESC, next_attempt
            LIMIT 1""", (now,)).fetchone()
        if row is None:
            return None
        code, date = row["stock_code"], row["trade_date"]
        connection.execute("""UPDATE main_force_backfill_jobs SET next_attempt=?, attempts=attempts+1
            WHERE stock_code=? AND trade_date=?""", (now + 900, code, date))
    if not _in_official_groups(code):
        # 舊的（改版前排進去的，或使用者當時開圖排的）非族群工作：標記成終止狀態、不再被撈到，
        # 完全不打 Shioaji，讓殘留的 pending 工作自然清掉。
        skip_result = {"skipped": "not_in_official_groups"}
        with get_connection() as connection:
            connection.execute("""UPDATE main_force_backfill_jobs SET status=?, result_json=?
                WHERE stock_code=? AND trade_date=?""",
                ("skipped_not_in_group", json.dumps(skip_result, ensure_ascii=False), code, date))
        return {"code": code, "tradeDate": date, "status": "skipped_not_in_group", **skip_result}
    if backfill is None:
        from stock_bar_bootstrap import backfill_main_force_date
        backfill = backfill_main_force_date
    try:
        result = backfill(code, date, service=service, now_ms=int(now * 1000))
    except Exception as error:
        result = {"error": type(error).__name__, "main_force_ok": False}
    # A morning response is not a completed whole-day repair. Recheck after close.
    closed_at = datetime.fromisoformat(date).replace(hour=13, minute=35, tzinfo=TW_TZ).timestamp()
    complete = (now >= closed_at and result.get("history_ok") is True
                and result.get("main_force_ok") is True
                and result.get("saved_1m", 0) > 0 and result.get("saved_5m", 0) > 0)
    delay = 300 if "history_quota_exhausted" in str(result.get("error", "")) else 900
    next_attempt = max(now + delay, closed_at) if result.get("main_force_ok") else now + delay
    with get_connection() as connection:
        connection.execute("""UPDATE main_force_backfill_jobs SET status=?, next_attempt=?, result_json=?
            WHERE stock_code=? AND trade_date=?""",
            ("complete" if complete else "pending", next_attempt, json.dumps(result, ensure_ascii=False), code, date))
    return {"code": code, "tradeDate": date, "status": "complete" if complete else "pending", **result}
