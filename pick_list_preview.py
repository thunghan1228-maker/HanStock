"""每日名單的 13:10 尾盤預告。2026-12-04 使用者：「要加 13:10 的尾盤預告名單」。

每日名單（pick_lists）是收盤後選的；使用者想在收盤前先看到「照現在的價量，今天收盤後大概會選到誰」。
做法：交易日 13:10 抓全市場即時報價，把今天到現在的 K 棒接在官方日K（到前一個交易日）後面，
跑收盤名單同一套函式（pick_lists.run_backtest／market_light），結果存成當天的一份預告。
即時報價（live_quotes）：2026-12-07 起先問永豐 Snapshot、沒問到的才問證交所 MIS——那天是第一次正式預告，
證交所整個中午只問得到一部分（13:10 重試三次最後只有 188 檔，該有 1937 檔上下），預告沒算成。

跟收盤後那份差在哪（都寫在網頁上）：
- 成交量只到 13:10：乘 VOLUME_SCALE 估成全天量（量縮條件看的是全天量）。
- 大盤燈號用 13:10 的加權指數；離月線很近（NEAR_LINE_PCT 以內）收盤可能翻邊，預告會標出來，另一邊的候選也先列。
- 券資比用前一天的（今天的融資融券晚上才公布）；前一天的表也還沒到齊的話（上市、上櫃分開進來），照收盤名單同一條規則
  不判斷、不當成 0%，並且在結果裡標明這次沒有用券資比篩過（short.ratioChecked，2026-12-05 複查）。
- 今天減資／分割恢復買賣的（參考價跟昨天收盤差很多）不算：還原後的日K 收盤後才有。
拿 59 個交易日的 5 分 K 重播過（2026-09-08～12-04，用這裡同一套規則函式）：大盤燈號 59 天都跟收盤一樣；
做多預告 23 檔、22 檔最後在正式名單上（正式 24 檔），做空預告 77 檔、70 檔在（正式 79 檔）——大約九成，不是全部。

絕對不能做的事：這裡不呼叫 pick_lists.build()／record()，不碰實盤紀錄、不碰名單快取——預告只是預告，不列入實盤成績。
盤中跑的東西要輕：先只讀有族群的股票（做多只會從這裡選）；大盤在月線下（或離月線很近）才讀其他股票挑做空的。
每一檔的 StockSeries 只建一次（讀日K 的時候就把今天那一根接上去）；一批只讀 LOAD_CHUNK 檔、每批之前停一下讓出 CPU
（2026-12-05 複查：原本每檔建兩次、一次讀幾百檔，月線下那種日子要連續佔 CPU 四五秒，是 12:00 午盤那種排程的兩倍）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

import pick_list_flags
import pick_lists as PL
import stock_models as SM
from database import get_connection, initialize_database
from trading_days import is_trading_day, previous_trading_day

logger = logging.getLogger(__name__)
TW_TZ = SM.TW_TZ

PREVIEW_AT = (13, 10)          # 幾點算
PREVIEW_UNTIL = (13, 25)       # 這之後不補算：13:25 起是收盤前的集合競價，報價不再是「盤中現在的價」
AT_TEXT = f"{PREVIEW_AT[0]:02d}:{PREVIEW_AT[1]:02d}"
UNTIL_TEXT = f"{PREVIEW_UNTIL[0]:02d}:{PREVIEW_UNTIL[1]:02d}"
POLL_SECONDS = 20
# 沒算成（報價太少、指數讀不到）隔多久再試：45、90、135、180 秒。2026-12-05：原本是 20 秒起跳、最多 8 次，
# 可是每試一次都要重抓全市場的即時報價（證交所問不到時還會改走 tw-groups 的 Worker），盤中不能為了一份預告一直重抓；
# 幾十秒內連續失敗通常是同一個原因，隔久一點再試才有用。5 次全部試完大約到 13:18，在飆股雷達 13:20 那一輪之前。
# 2026-12-05 複查：等待要從上一次「結束」起算（證交所慢的時候一次就要一兩分鐘，從開始起算等於連著重抓）；
# 而且重試最晚 RETRY_UNTIL 前開始，再晚就不試了——不然慢的時候會一路拖過 13:20，跟飆股雷達同時抓全市場報價。
RETRY_SECONDS = 45
RETRY_MAX_SECONDS = 180
MAX_TRIES = 5                  # 一天最多試幾次
RETRY_UNTIL = (13, 18)         # 沒算成的重試最晚這個時間前開始（第一次不受限：13:18 以後才開機照樣算一次）
VOLUME_SCALE = 1.2             # 13:10 的累計量 × 這個 ≈ 全天量（59 天的 5 分 K：全天量 ÷ 13:10 累計量的中位數 1.20；1.1 會多報、1.3 會漏報）
NEAR_LINE_PCT = 0.7            # 13:10 的加權指數離月線這麼近（%）以內＝收盤可能翻邊（59 天裡 13:10 到收盤最多差 0.62 個百分點）
REF_JUMP = 0.11                # 今天的參考價跟日K 最後一根收盤差超過這個比例＝今天有減資／分割，日K 還沒還原，不算
MIN_QUOTES = 300               # 今天的即時報價至少要這麼多檔
MIN_QUOTE_SHARE = 0.85         # 而且要到該有的這個比例（平常 95% 以上；不到＝有一整段沒抓到，晚點再試）
MIN_DAYS = SM.WARMUP_DAYS + 20 # 日K 至少要有這麼多個交易日（跟 stock_models.prepare_inputs 一樣）
LOAD_CHUNK = 40                # 日K 一批讀這麼多檔（一次讀幾百檔，資料庫那一下會佔住 CPU 幾十毫秒，盤中的請求只能等）
PAUSE_SECONDS = 0.02           # 每讀一批之前停一下，讓盤中報價的執行緒先跑
MARGIN_LOOKBACK = 6            # 融資融券表連前幾個交易日一起讀：要分得出「前一天的還沒到」跟「本來就不能融資融券」
INDEX_MAX_AGE_SECONDS = 300    # 加權指數的報價超過這麼久就不用（國際版 Yahoo 會慢 20 分鐘）

_tick = time.monotonic         # 量「經過多久」用的（測試會換掉）
_state: dict[str, Any] = {"running": False, "lastRun": None, "lastError": None}
_lock = threading.Lock()
_run_lock = threading.Lock()


def enabled() -> bool:
    """總開關：正式站設 HANSTOCK_PICK_PREVIEW=0 就不算、也不顯示。"""
    return os.getenv("HANSTOCK_PICK_PREVIEW", "1").strip().lower() not in ("0", "false", "off", "no")


def _now() -> datetime:
    return datetime.now(TW_TZ)


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number < float("inf") else None


# ------------------------------------------------------------------ 算法（純函式）

def _today_series(code: str, bars: list[tuple], quote: Any, day: str, until: str, scale: float,
                  margin: dict[str, int], margin_days: set[str], short: dict[str, int], short_days: set[str],
                  like: SM.StockSeries | None = None) -> SM.StockSeries | str:
    """一檔：到 until 的日K（bars，不會被改）接上今天 day 的即時 K 棒 → StockSeries（只建這一次）。
    不算的回原因：halted（最後一根日K 不是 until，停牌）、noQuote（今天沒有報價或報價不完整）、refJump（參考價跳很大，今天減資／分割）。
    like＝原本那一檔（with_today 用）：法人、集保、營收、當沖、股數照搬。"""
    if not bars or bars[-1][0] != until:
        return "halted"
    numbers = [_positive(quote.get(k)) for k in ("open", "high", "low", "close", "volume")] if isinstance(quote, dict) and quote.get("date") == day else [None]
    if None in numbers:
        return "noQuote"
    opening, high, low, close, volume = numbers
    reference = _positive(quote.get("prevClose"))
    last_close = float(bars[-1][4])
    if reference is not None and last_close > 0 and abs(reference / last_close - 1) > REF_JUMP:
        return "refJump"
    full = list(bars)
    full.append((day, opening, max(high, opening, close), min(low, opening, close), close, volume * scale))
    if like is None:
        today = SM.StockSeries(code, full, {}, set(), [], {}, margin, margin_days)
    else:
        today = SM.StockSeries(code, full, like.inst, like.inst_days, like.tdcc, like.revenue, margin, margin_days, like.daytrade, like.daytrade_days)
        today.shares = like.shares
    today.short, today.short_days = short, short_days
    # 券資比：今天的融資融券晚上才公布，先沿用前一天（until）的。可是前一天的表也可能還沒到齊——照收盤名單同一條規則
    # （PL.short_ratio_at：別檔有、這檔前一根日K 那天也有、偏偏這天沒有＝還沒到）看前一天的判不判斷得出來；
    # 判斷不出來的就不沿用，今天也是「不判斷」，不能當成 0%（2026-12-05 複查）。
    if PL.short_ratio_at(today, len(full) - 2) is not None:
        today.margin_days, today.short_days = set(margin_days) | {day}, set(short_days) | {day}
        if until in margin:
            today.margin = {**margin, day: margin[until]}
        if until in short:
            today.short = {**short, day: short[until]}
    return today


def with_today(series: dict[str, SM.StockSeries], live: dict[str, Any], day: str, until: str, *,
               scale: float = VOLUME_SCALE) -> tuple[dict[str, SM.StockSeries], dict[str, int]]:
    """日K（最後一根是 until＝前一個交易日）＋今天 day 到現在的即時 K 棒 → 新的一份日K（不動傳進來的），和沒算進去的檔數。
    不算的：最後一根日K 不是 until 的（halted，停牌）、今天沒有報價或報價不完整（noQuote）、參考價跳很大的（refJump，今天減資／分割）。
    量乘 scale 估成全天量；前一天的融資、融券餘額沿用到今天（今天的晚上才公布），所以做空的券資比看的是前一天的。"""
    if until >= day:
        raise ValueError(f"日K 已經到 {until}，不能再接 {day} 的盤中 K 棒")
    out: dict[str, SM.StockSeries] = {}
    skipped = {"noQuote": 0, "halted": 0, "refJump": 0}
    for code, s in series.items():
        bars = list(zip(s.dates, s.open, s.high, s.low, s.close, s.vol))
        got = _today_series(code, bars, live.get(code), day, until, scale, s.margin, s.margin_days, s.short, s.short_days, like=s)
        if isinstance(got, str):
            skipped[got] += 1
        else:
            out[code] = got
    return out, skipped


def preview_lists(series: dict[str, SM.StockSeries], live: dict[str, Any], day: str, until: str, index_rows: list[tuple[str, float]],
                  taiex_now: float, *, names: dict[str, str], groups: dict[str, list[str]], held: set[str] | None = None,
                  days: list[str] | None = None, scale: float = VOLUME_SCALE, at: str = AT_TEXT,
                  more: Iterable[dict[str, SM.StockSeries]] | None = None) -> dict[str, Any]:
    """預告名單。series＝日K 到 until 的股票（做多只會從有族群的選，所以有族群的一定要在這裡）；
    more＝其他股票，一批一批給（要看做空的時候才會去拿，每批挑完就丟，只留進得了前幾名的）。
    index_rows＝加權指數每天收盤（day 那天如果已經有，換成 taiex_now）；held＝實盤紀錄裡還抱著的做多（不重複選）；
    days＝回測的交易日（day 以前，舊到新）——做多跟收盤名單一樣整段重播，回測裡還抱著的不重複選。
    回 {"status": "ok", date, at, quotes, skipped, volumeScale, market{…, near}, long{enabled, picks, watch}, short{enabled, picks, alt, ratioChecked}}；
    加權指數不夠算月線回 {"status": "pending", …}。"""
    today, skipped = with_today(series, live, day, until, scale=scale)
    batches = (with_today(batch, live, day, until, scale=scale) for batch in more or ())
    return _lists(today, skipped, batches, live, day, until, index_rows, taiex_now, names=names, groups=groups, held=held, days=days, scale=scale, at=at)


def _lists(today: dict[str, SM.StockSeries], skipped: dict[str, int], more: Iterable[tuple[dict[str, SM.StockSeries], dict[str, int]]],
           live: dict[str, Any], day: str, until: str, index_rows: list[tuple[str, float]], taiex_now: float, *,
           names: dict[str, str], groups: dict[str, list[str]], held: set[str] | None, days: list[str] | None,
           scale: float, at: str) -> dict[str, Any]:
    """preview_lists 的本體：today＝已經接上今天那一根的（有族群的）股票、skipped＝它們當中沒算進去的檔數；
    more＝其他股票，一批給（已經接好的, 沒算進去的檔數），要看做空才會去拿。"""
    SM.attach_hot_groups(today, groups)
    rows = [(str(d), v) for d, v in index_rows if str(d) < day] + [(day, float(taiex_now))]
    light = PL.market_light(rows, day)
    if light["status"] != "ok":
        return {"status": "pending", "date": day, "reason": "加權指數的資料不夠算月線"}
    market = PL.market_map(rows)
    above = light["above"]
    near = abs(light["gapPct"]) <= NEAR_LINE_PCT
    skipped = dict(skipped)
    had, have = PL.margin_counts(today, until)             # 前一天的融資融券表到齊了沒（做空的券資比有沒有真的篩過）

    def views(picks: list[dict[str, Any]], pool: dict[str, SM.StockSeries]) -> list[dict[str, Any]]:
        return [PL._pick_view(p["code"], names.get(p["code"]) or p["code"], p["rank"], p["why"], pool) for p in picks]

    long_picks: list[dict[str, Any]] = []
    watch: list[dict[str, Any]] = []
    if above:
        before = list(days) if days is not None else sorted({d for s in today.values() for d in s.dates if d < day})[-(SM.BACKTEST_DAYS - 1):]
        long_picks = views(PL.run_backtest(today, [d for d in before if d < day] + [day], market, side="long", hold_out=held)["picks"].get(day, []), today)
    else:                                                  # 月線下不出做多名單；條件都符合、只差大盤的照收盤名單的做法放觀察名單
        watch = views(PL.run_backtest(today, [day], market, side="long", hold_out=held, need_market=False)["picks"].get(day, []), today)

    short_picks: list[dict[str, Any]] = []
    alt: list[dict[str, Any]] = []
    if not above or near:                                  # 月線上、但離月線很近：收盤可能翻到線下，做空的候選先列出來（alt，不看大盤）
        short_market = market if not above else None
        pool = dict(today)
        for got, extra in more:
            for key, count in extra.items():
                skipped[key] += count
            more_had, more_have = PL.margin_counts(got, until)
            had, have = had + more_had, have + more_have
            for p in PL.run_backtest(got, [day], short_market, side="short")["picks"].get(day, []):
                pool[p["code"]] = got[p["code"]]            # 這一批的前幾名才留下來，最後跟其他批一起再排一次
        rows_out = views(PL.run_backtest(pool, [day], short_market, side="short")["picks"].get(day, []), pool)
        if above:
            alt = rows_out
        else:
            short_picks = rows_out
    quotes = sum(1 for q in live.values() if isinstance(q, dict) and q.get("date") == day)     # 今天收到幾檔報價（skipped 只數真的看過的那幾檔）
    return {"status": "ok", "date": day, "at": at, "quotes": quotes, "skipped": skipped, "volumeScale": scale,
            "market": {**light, "near": near},
            "long": {"enabled": above, "picks": long_picks, "watch": watch},
            "short": {"enabled": not above, "picks": short_picks, "alt": alt, "ratioChecked": PL.margin_enough(had, have)}}


# ------------------------------------------------------------------ 加權指數現在的點數

def _age_ok(at: datetime | None, now: datetime | None) -> bool:
    """now 有給才檢查：報價時間要在 INDEX_MAX_AGE_SECONDS 以內（讀不出時間也不用）。"""
    if now is None:
        return True
    return at is not None and abs((now - at).total_seconds()) <= INDEX_MAX_AGE_SECONDS


def _taiex_from_worker(call: Callable[[str], Any], day: str, now: datetime | None) -> float | None:
    import worker_quotes

    payload = call(f"{worker_quotes.WORKER_BASE}/api/taiex-live")
    if not isinstance(payload, dict) or payload.get("status") != "ok" or payload.get("date") != day:
        return None
    price = _positive(payload.get("price"))
    try:
        at = datetime.fromisoformat(str(payload.get("time")).replace("Z", "+00:00"))
        at = at if at.tzinfo is not None else at.replace(tzinfo=TW_TZ)
    except ValueError:
        at = None
    return price if price is not None and _age_ok(at, now) else None


def _taiex_from_mis(call: Callable[[str], Any], day: str, now: datetime | None) -> float | None:
    import grail_radar

    params = urllib.parse.urlencode({"ex_ch": "tse_t00.tw", "json": "1", "delay": "0", "_": str(int(time.time() * 1000))})
    payload = call(f"{grail_radar.MIS_URL}?{params}")
    for item in (payload.get("msgArray") or []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict) or str(item.get("d") or "") != day.replace("-", ""):
            continue
        price = _positive(item.get("z"))
        try:
            at = datetime.fromisoformat(f"{day}T{item.get('t')}").replace(tzinfo=TW_TZ)
        except ValueError:
            at = None
        if price is not None and _age_ok(at, now):
            return price
    return None


def fetch_taiex_now(day: str, *, now: datetime | None = None, fetcher: Callable[[str], Any] | None = None) -> float | None:
    """加權指數現在的點數。先問 tw-groups Worker（台灣版 Yahoo 的 1 分 K，跟著盤走），不行再直接問證交所 MIS。
    不是 day 那天的、讀不到的回 None；now 有給還會檢查報價夠不夠新。fetcher 是給測試換掉連線用的。"""
    import grail_radar
    import worker_quotes

    for source, default in ((_taiex_from_worker, worker_quotes._default_fetcher), (_taiex_from_mis, grail_radar._default_fetcher)):
        try:
            price = source(fetcher or default, day, now)
        except Exception:  # noqa: BLE001  一個來源壞了就問下一個
            logger.warning("尾盤預告：加權指數報價 %s 讀不到", source.__name__, exc_info=True)
            price = None
        if price is not None:
            return price
    return None


def live_quotes(universe: dict[str, dict[str, str]], *, day: str | None = None, snapshot: Callable[..., Any] | None = None,
                mis: Callable[..., Any] | None = None) -> dict[str, dict[str, Any]]:
    """預告用的全市場即時報價（2026-12-07 第一次正式預告沒算成：證交所 MIS 整個中午只問得到一部分，13:10 重試三次最後只有 188 檔，
    tw-groups Worker 代問也一樣）。先問永豐 Snapshot（snapshot_live_bars，後端本來就連著的券商行情），
    沒問到的（找不到合約、那一批出錯）才照原本的問證交所（grail_radar.fetch_live_bars，問不到再找 Worker）；永豐整個問不到就全部問證交所。
    問到了但今天還沒成交過的不再問（證交所那邊一樣沒有）。可是永豐回來的今天K棒（day 那天的；沒給 day 就不看日期）不到該有的
    MIN_QUOTE_SHARE，就當永豐這次不可靠：沒有今天K棒的全部問證交所，證交所今天的取代永豐舊的——最差也跟原本只問證交所一樣。
    snapshot／mis 是給測試換掉連線用的。"""
    import grail_radar
    import snapshot_live_bars

    try:
        quotes, unanswered = (snapshot or snapshot_live_bars.fetch)(universe)
    except Exception as exc:  # noqa: BLE001
        logger.warning("尾盤預告：永豐 Snapshot 問不到（%s），全部改問證交所", exc)
        quotes, unanswered = {}, set(universe)
    fresh = {code for code, bar in quotes.items() if isinstance(bar, dict) and (day is None or bar.get("date") == day)}
    if len(fresh) < len(universe) * MIN_QUOTE_SHARE:
        unanswered = set(universe) - fresh
    if unanswered:
        try:
            extra = (mis or grail_radar.fetch_live_bars)({code: universe[code] for code in sorted(unanswered) if code in universe})
        except Exception:  # noqa: BLE001
            logger.warning("尾盤預告：證交所補問也失敗", exc_info=True)
            extra = {}
        for code, bar in (extra or {}).items():
            if code not in fresh:
                quotes[code] = bar
    return quotes


# ------------------------------------------------------------------ 讀資料、算、存

def _schema(connection: Any) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS pick_list_preview (trade_date TEXT PRIMARY KEY, computed_at TEXT NOT NULL, payload TEXT NOT NULL)"
    )


def _load_today(codes: list[str], since: str, until: str, day: str, live: dict[str, Any], scale: float,
                margin: tuple[dict, set], short: tuple[dict, set]) -> Iterable[tuple[dict[str, SM.StockSeries], dict[str, int]]]:
    """codes 這幾檔 since～until 的日K（還原過）接上今天 day 的即時 K 棒，配上前幾天的融資、融券餘額。
    一批 LOAD_CHUNK 檔、每批之前停一下；一批回（{代號: StockSeries}, 沒算進去的檔數）。要用到才會去讀（產生器）。
    跟 prepare_inputs 一樣：不到 30 根、最後一根不是 until 的不要（不算在「沒算進去」裡）。"""
    from heilong_backtest import _load_bars

    for k in range(0, len(codes), LOAD_CHUNK):
        time.sleep(PAUSE_SECONDS)
        out: dict[str, SM.StockSeries] = {}
        skipped = {"noQuote": 0, "halted": 0, "refJump": 0}
        for code, bars in _load_bars(codes[k:k + LOAD_CHUNK], since=since, until=until, adjusted=True).items():
            if len(bars) < 30 or bars[-1][0] != until:
                continue
            got = _today_series(code, bars, live.get(code), day, until, scale, margin[0].get(code, {}), margin[1], short[0].get(code, {}), short[1])
            if isinstance(got, str):
                skipped[got] += 1
            else:
                out[code] = got
        yield out, skipped


def _held() -> set[str]:
    """實盤紀錄裡還抱著的做多（收盤名單不重複選，預告也一樣）。"""
    return {r["code"] for r in PL.log_rows(limit=None) if r["side"] == "long" and r["status"] == "open"}


def _skip(day: str, reason: str) -> dict[str, Any]:
    return {"date": day, "skipped": reason}


def run_preview(*, now: datetime | None = None, day: str | None = None, scale: float = VOLUME_SCALE, store: bool = True,
                live: Callable[[dict[str, dict[str, str]]], dict[str, Any]] | None = None,
                taiex: Callable[[str], float | None] | None = None, min_quotes: int = MIN_QUOTES) -> dict[str, Any]:
    """抓報價、算預告、存起來。沒算成回 {"date", "skipped": 原因}（什麼都不存）。
    store=False＝只算不存（回的東西多一個 preview）：收盤後可以拿收盤報價試跑（day＝那一天、scale=1，量已經是全天量），看跟正式名單一不一樣。
    live(universe)／taiex(day) 是給測試換掉連線用的。"""
    from daily_bars_store import recent_bar_dates
    from heilong_backtest import _market_codes
    from stock_groups import STOCK_GROUPS, UNRANKED_GROUP_NAMES

    started = _tick()
    now = now or _now()
    today_text = now.astimezone(TW_TZ).date().isoformat() if now.tzinfo is not None else now.date().isoformat()
    day = day or today_text
    if not _run_lock.acquire(blocking=False):
        return _skip(day, "上一次還在算")
    try:
        initialize_database()
        clock = now.astimezone(TW_TZ) if now.tzinfo is not None else now
        if store:
            if day != today_text:
                return _skip(day, "只能存今天的預告")
            # 2026-12-05：原本是看「日K 表裡有沒有今天」來擋收盤後的補存。可是 2026-11-24 出過收盤前就有一根今天的日K 被寫進去的事
            # （量只有一小段），那樣 13:10 會被誤擋。改成看時間：只有 13:10～13:25 還在盤中的這一段才存；
            # 今天那一根反正只用即時報價（日K 只讀到前一個交易日）。
            if not _in_window(clock):
                return _skip(day, f"只在 {AT_TEXT}～{UNTIL_TEXT} 之間存預告（現在 {clock:%H:%M}）")
        history = list(reversed(recent_bar_dates(SM.BACKTEST_DAYS + SM.WARMUP_DAYS + SM.MRL_EXTRA_DAYS + 4, before=day)))    # 加上今天剛好跟收盤名單讀的一樣多天
        if len(history) < MIN_DAYS:
            return _skip(day, "日K 不夠")
        since, until = history[0], history[-1]
        expected = previous_trading_day(day).isoformat()
        if until != expected:
            return _skip(day, f"前一個交易日（{expected}）的日K 還沒進來，最新只到 {until}")
        import grail_radar

        codes = _market_codes(until)                       # 前一個交易日有日K 的才會用到
        listed = grail_radar._universe()
        universe = {code: listed[code] for code in codes if code in listed}
        quotes = live(universe) if live else live_quotes(universe, day=day)   # 2026-12-07：永豐 Snapshot 先、證交所補（原本只問證交所）
        quotes = {code: q for code, q in (quotes or {}).items() if isinstance(q, dict) and q.get("date") == day}
        sources = {"shioaji": sum(1 for q in quotes.values() if q.get("via") == "shioaji")}   # 給排程狀態看報價從哪裡來
        sources["twse"] = len(quotes) - sources["shioaji"]
        # 2026-12-05 複查：證交所慢的時候抓報價就要一兩分鐘。卡片上寫的「用幾點幾分的報價」要寫讀到的時間，不是開始抓的時間；
        # 而且讀到的時候如果已經過了 13:25（收盤前的集合競價），那就不是「盤中現在的價」了，不存。
        read_at = clock + timedelta(seconds=max(0.0, _tick() - started))
        if store and not _in_window(read_at):
            return _skip(day, f"報價讀到的時候已經 {read_at:%H:%M}，過了 {UNTIL_TEXT}（收盤前的集合競價），不存")
        if len(quotes) < min_quotes or len(quotes) < len(universe) * MIN_QUOTE_SHARE:
            return {**_skip(day, f"今天的即時報價只有 {len(quotes)} 檔（應該要有 {len(universe)} 檔上下），不夠算"), "sources": sources}
        index_now = (taiex or (lambda d: fetch_taiex_now(d, now=_now() if store else None)))(day)
        if not index_now or index_now <= 0:
            return _skip(day, "加權指數現在的點數讀不到")
        groups = {name: [str(c).strip().upper() for c, _ in members] for name, members in STOCK_GROUPS.items() if name not in UNRANKED_GROUP_NAMES}
        grouped = {code for members in groups.values() for code in members}
        margin_since = history[-MARGIN_LOOKBACK] if len(history) >= MARGIN_LOOKBACK else since
        margin = SM._load_daily_map("model_margin_daily", "balance", margin_since, until, ("margin_daily", "margin_balance", 1.0))
        short = SM._load_daily_map("model_short_daily", "balance", margin_since, until, ("margin_daily", "short_balance", 1.0))
        today: dict[str, SM.StockSeries] = {}
        skipped = {"noQuote": 0, "halted": 0, "refJump": 0}
        for got, extra in _load_today([c for c in codes if c in grouped], since, until, day, quotes, scale, margin, short):
            today.update(got)
            for key, count in extra.items():
                skipped[key] += count
        more = _load_today([c for c in codes if c not in grouped], since, until, day, quotes, scale, margin, short)   # 要看做空才會真的去讀
        index_rows = PL.taiex_rows({"index": SM._load_index(since), "since": since})
        preview = _lists(today, skipped, more, quotes, day, until, index_rows, float(index_now), names=SM._names(), groups=groups, held=_held(),
                         days=history[-(SM.BACKTEST_DAYS - 1):], scale=scale, at=read_at.strftime("%H:%M"))
        if preview["status"] != "ok":
            return _skip(day, preview.get("reason") or "算不出來")
        preview["computedAt"] = read_at.isoformat(timespec="seconds")
        if store:
            with get_connection() as connection:
                _schema(connection)
                connection.execute(
                    "INSERT INTO pick_list_preview (trade_date, computed_at, payload) VALUES (?, ?, ?) "
                    "ON CONFLICT(trade_date) DO UPDATE SET computed_at = excluded.computed_at, payload = excluded.payload",
                    (day, preview["computedAt"], json.dumps(preview, ensure_ascii=False, separators=(",", ":"))),
                )
        result = {"date": day, "at": preview["at"], **_counts(preview), "seconds": round(_tick() - started, 1), "stored": store, "sources": sources}
        if not store:
            result["preview"] = preview
        return result
    finally:
        _run_lock.release()


def _counts(preview: dict[str, Any]) -> dict[str, Any]:
    return {"quotes": preview["quotes"], "above": preview["market"]["above"], "near": preview["market"]["near"],
            "long": len(preview["long"]["picks"]), "watch": len(preview["long"]["watch"]),
            "short": len(preview["short"]["picks"]), "alt": len(preview["short"]["alt"])}


def load_preview(day: str | None = None) -> dict[str, Any] | None:
    """存起來的預告；day 沒給就拿最新一份。沒有、讀不懂回 None。"""
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        if day:
            row = connection.execute("SELECT payload FROM pick_list_preview WHERE trade_date = ?", (day,)).fetchone()
        else:
            row = connection.execute("SELECT payload FROM pick_list_preview ORDER BY trade_date DESC LIMIT 1").fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload"])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


# ------------------------------------------------------------------ 給網站（接在 /api/hub/pick-lists 的回應上）

def _rows(value: Any) -> list[dict[str, Any]]:
    return [r for r in value if isinstance(r, dict) and isinstance(r.get("code"), str)] if isinstance(value, list) else []


def _usable(preview: Any) -> bool:
    return (isinstance(preview, dict) and preview.get("status") == "ok" and isinstance(preview.get("date"), str)
            and isinstance(preview.get("market"), dict) and isinstance(preview.get("long"), dict) and isinstance(preview.get("short"), dict))


def _compare(previewed: list[dict[str, Any]], final: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """預告的名單對照正式名單：previewed＝預告的，kept＝也在正式名單上的，dropped＝後來沒選到的，added＝預告沒有、正式名單才有的。"""
    brief = lambda rows: [{"code": r["code"], "name": r.get("name") or r["code"]} for r in rows]
    before, after = {r["code"] for r in previewed}, {r["code"] for r in final}
    return {"previewed": brief(previewed), "kept": brief([r for r in previewed if r["code"] in after]),
            "dropped": brief([r for r in previewed if r["code"] not in after]), "added": brief([r for r in final if r["code"] not in before])}


def preview_view(payload: Any, preview: Any, now: datetime) -> dict[str, Any] | None:
    """名單那包資料（payload）回應時要帶的預告；沒有要帶的回 None。
    - 預告那天的正式名單還沒出來（名單還是前一天的、或還在等加權指數）：整份預告（state="ahead"），外加這幾檔的注意／處置／當沖標示；
      做空和做空候選裡確定不能當沖的拿掉，放在 short.removed／short.altRemoved（2026-12-05 使用者）。
      過了那份名單本來該定案的時間（下一個平日 08:30）就不再拿出來。
    - 正式名單出來了（同一天）：只給對照（state="settled"）：預告的幾檔後來在不在正式名單上、大盤燈號有沒有翻邊。
    - 正式名單比預告新：不帶。"""
    if not _usable(preview):
        return None
    payload = payload if isinstance(payload, dict) else {}
    day = preview["date"]
    as_of = payload.get("asOf") if isinstance(payload.get("asOf"), str) else None
    listed = payload.get("status") == "ok" and as_of is not None
    if as_of is not None and as_of > day:
        return None
    long_side, short_side = preview["long"], preview["short"]
    if listed and as_of == day:
        final_long = payload.get("long") if isinstance(payload.get("long"), dict) else {}
        final_short = payload.get("short") if isinstance(payload.get("short"), dict) else {}
        final_market = payload.get("market") if isinstance(payload.get("market"), dict) else {}
        gone = {r["code"] for r in _rows(final_short.get("removed"))}          # 正式名單因為不能當沖拿掉的：不算「後來沒選到」
        return {"state": "settled", "date": day, "at": preview.get("at") or AT_TEXT,
                "marketSame": final_market.get("above") == preview["market"].get("above"),
                "long": _compare(_rows(long_side.get("picks")), _rows(final_long.get("picks"))),
                "short": _compare([r for r in _rows(short_side.get("picks")) if r["code"] not in gone], _rows(final_short.get("picks")))}
    try:
        if PL._taipei(now) >= PL.freeze_time(day):
            return None
    except ValueError:
        return None
    try:
        flags = pick_list_flags.build({"asOf": day, "long": {"picks": _rows(long_side.get("picks")) + _rows(long_side.get("watch"))},
                                       "short": {"picks": _rows(short_side.get("picks")) + _rows(short_side.get("alt"))}})
    except Exception:  # noqa: BLE001  標示算不出來不能害預告出不來
        logger.exception("尾盤預告：注意／處置／當沖的標示算不出來")
        flags = {"status": "error"}
    short = dict(short_side)
    if flags.get("status") == "ok":                    # 2026-12-05 使用者：做空裡確定不能當沖的拿掉（預告的做空、離月線很近時的候選都是）
        for key, out in (("picks", "removed"), ("alt", "altRemoved")):
            if isinstance(short.get(key), list):
                short[key], short[out] = pick_list_flags.drop_blocked(short[key], flags)
    return {"state": "ahead", **preview, "short": short, "flags": flags}


def notice_view(payload: Any, now: datetime) -> dict[str, Any] | None:
    """今天還沒有預告可以給的時候，告訴網站現在是哪一種情況（沒有要講的回 None）：
    waiting＝還沒到 13:10；computing＝到時間了、正在算；missing＝今天沒算出來（reason 是最後一次沒算成的原因）。
    只有交易日、這一台有在跑預告的排程、今天的正式名單也還沒出來才講。"""
    with _lock:
        running, last = _state["running"], _state["lastRun"]
    clock = PL._taipei(now)
    day = clock.date().isoformat()
    if not running or not is_trading_day(clock):
        return None
    payload = payload if isinstance(payload, dict) else {}
    if payload.get("status") == "ok" and isinstance(payload.get("asOf"), str) and payload["asOf"] >= day:
        return None
    minutes = clock.hour * 60 + clock.minute
    base = {"date": day, "at": AT_TEXT}
    if minutes < PREVIEW_AT[0] * 60 + PREVIEW_AT[1]:
        return {"state": "waiting", **base}
    reason = last.get("skipped") if isinstance(last, dict) and last.get("date") == day else None
    if minutes < PREVIEW_UNTIL[0] * 60 + PREVIEW_UNTIL[1] and not (isinstance(last, dict) and last.get("gaveUp") and last.get("date") == day):
        return {"state": "computing", **base}
    return {"state": "missing", **base, "reason": reason}


def attach(payload: Any, now: datetime | None = None) -> Any:
    """把預告接到名單的回應上，回同一個 payload（沒有要給的就不放）。出任何錯都不能害名單出不來。
    payload["preview"]＝存著的那份預告（整份，或跟正式名單的對照）；payload["previewNotice"]＝今天的預告還沒有的時候現在是哪一種情況。
    兩個可以同時有：週一早上看到的是上週五的名單和它的對照，同時要知道今天 13:10 才會有新的預告。"""
    if not isinstance(payload, dict) or not enabled():
        return payload
    try:
        now = now or _now()
        latest = load_preview()
        view = preview_view(payload, latest, now)
        notice = None if _usable(latest) and latest["date"] == PL._taipei(now).date().isoformat() else notice_view(payload, now)
        if view:
            payload["preview"] = view
        if notice:
            payload["previewNotice"] = notice
    except Exception:  # noqa: BLE001
        logger.exception("尾盤預告：接到名單回應上的時候出錯")       # 兩個欄位都是最後才放上去的，出錯的時候一定都還沒放
    return payload


def short_codes() -> set[str]:
    """最新一份預告裡做空的那幾檔（含離月線很近時先列的候選）：可交易條件的背景暖機要把它們也查一查，預告上才標得出能不能現股當沖。"""
    preview = load_preview()
    if not _usable(preview):
        return set()
    return {r["code"] for r in _rows(preview["short"].get("picks")) + _rows(preview["short"].get("alt"))}


def status() -> dict[str, Any]:
    with _lock:
        collector = dict(_state)
    latest = load_preview()
    return {"enabled": enabled(), "collector": collector,
            "latest": {"date": latest["date"], "at": latest.get("at"), "computedAt": latest.get("computedAt"), "skipped": latest.get("skipped"),
                       "volumeScale": latest.get("volumeScale"), "market": latest["market"], **_counts(latest)} if _usable(latest) else None}


# ------------------------------------------------------------------ 排程

def _in_window(clock: datetime) -> bool:
    """13:10（含）～13:25（不含）：還在盤中、量也估得準的那一段。clock 是台北時間。"""
    minutes = clock.hour * 60 + clock.minute
    return PREVIEW_AT[0] * 60 + PREVIEW_AT[1] <= minutes < PREVIEW_UNTIL[0] * 60 + PREVIEW_UNTIL[1]


def due(now: datetime, done_day: str | None) -> bool:
    """交易日 13:10～13:25 之間、今天還沒算過、沒被關掉。"""
    if not enabled() or not is_trading_day(now) or done_day == now.date().isoformat():
        return False
    return _in_window(now)


def retry_wait(tries: int) -> int:
    """第 tries 次沒算成之後，隔幾秒再試。"""
    return min(RETRY_MAX_SECONDS, RETRY_SECONDS * max(1, tries))


def _retries_over(clock: datetime) -> bool:
    """clock（台北時間）已經到了不再重試的時間（RETRY_UNTIL）。"""
    return clock.hour * 60 + clock.minute >= RETRY_UNTIL[0] * 60 + RETRY_UNTIL[1]


def step(now: datetime, memo: dict[str, Any]) -> None:
    """排程的一步（背景執行緒每 POLL_SECONDS 秒叫一次）。memo 記今天做到哪：done＝哪一天算好了、
    day／tries／nextAt／over＝今天試了幾次、下次什麼時候再試、是不是不再試了。"""
    day = now.date().isoformat()
    if memo.get("done") is None:
        existing = load_preview(day)
        memo["done"] = existing["date"] if existing and existing.get("date") == day else previous_trading_day(now.date()).isoformat()
    if memo.get("day") != day:
        memo.update({"day": day, "tries": 0, "nextAt": None, "over": False})
    if not due(now, memo["done"]) or memo.get("over") or (memo["nextAt"] is not None and now < memo["nextAt"]):
        return
    memo["tries"] += 1
    started = _tick()
    try:
        result = run_preview(now=now)
        error = None
    except Exception as exc:  # noqa: BLE001
        logger.exception("尾盤預告算不出來")
        result, error = {"date": day, "skipped": "程式出錯"}, f"{type(exc).__name__}: {exc}"[:300]
    if result.get("skipped"):
        # 等待從這一次「結束」起算；下一次如果要到 RETRY_UNTIL 以後才能開始，就不試了（馬上講，網頁不用空等到 13:25）
        memo["nextAt"] = now + timedelta(seconds=max(0.0, _tick() - started) + retry_wait(memo["tries"]))
        memo["over"] = memo["tries"] >= MAX_TRIES or _retries_over(memo["nextAt"])
        result = {**result, "tries": memo["tries"], "gaveUp": memo["over"]}
        logger.warning("尾盤預告第 %d 次沒算成%s：%s", memo["tries"], "（今天不再試）" if memo["over"] else "", result["skipped"])
    else:
        memo["done"] = result["date"]
    with _lock:
        _state.update({"lastRun": result, "lastError": error})


def _loop() -> None:
    memo: dict[str, Any] = {}
    while True:
        try:
            step(_now(), memo)
        except Exception as exc:  # noqa: BLE001
            logger.exception("尾盤預告的排程出錯")
            with _lock:
                _state["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        time.sleep(POLL_SECONDS)


def start_pick_list_preview_collector() -> bool:
    with _lock:
        if _state["running"]:
            return False
        _state["running"] = True
    threading.Thread(target=_loop, name="pick-list-preview", daemon=True).start()
    return True
