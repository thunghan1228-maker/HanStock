"""營收卡／營收獵股的算法（2026-12-17 使用者：照「先探 VIP 營收獵股班｜④ 個股營收圖」做個股營收卡，再加營收排行、選股）。

這裡只放純函式（不碰資料庫）：全市場的營收獵股（revenue_hunt）跟個股營收卡（revenue_chart 的 card）都用這一套，兩邊數字一樣。

月營收序列 {YYYY-MM: 那個月}，金額一律千元：
- 觀測站營收彙總表（revenue_month，千元）最準，有的月份照它，連同那列的「去年同月」「上月」「累計」「備註」；
- 觀測站沒有的月份才用 FinMind（model_revenue 回補、個股營收圖抓過的，元 ÷ 1000）補；
- 還是沒有的，用觀測站某個月那列的「去年同月營收」補那個去年的月份。

名詞（以這家公司最新一個已公布月份 ym 為準）：
- 年增＝(當月 ÷ 去年同月 − 1) × 100；去年同月用同一列觀測站的「去年同月」，沒有才用序列裡 12 個月前那個月；去年同月 ≤ 0 → null。
- 連續成長＝從 ym 往回數，連續「當月營收 > 去年同月營收」的月數（照字面直接比，去年同月 ≤ 0 也照比——年增是 null，但前端自己補算
  也是這樣比，兩邊才一樣；中間缺月就斷）；轉正月份＝那段的第一個月。
- 下月低標＝去年下個月的營收（億）：下個月營收超過它，連續成長才不會斷（去年 ≤ 0 也照給；沒有資料才 null）。
- 營收分數（我們的算法，0～5）：年增幅度、持續、累計、加速、獲利 5 項各 0～1 分（四捨五入兩位），加總 ÷ 有算的項數 × 5，取一位小數；
  加速要前 3 個月的年增都有才算（缺任何一個月就不算這項；近 3 月不滿 3 個月照規格用有的月份平均）。
"""

from __future__ import annotations

import math
import re
from statistics import median
from typing import Any, Iterable, Mapping

YM_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
Y3_MONTHS = 3                 # 近 3 個月年增
YOY_FULL = 60.0               # 年增幅度：近 3 月平均年增 60% 拿滿分
STREAK_FULL = 12              # 持續：連續成長 12 個月拿滿分
CUM_FULL = 40.0               # 累計：今年累計年增 40% 拿滿分
ACCEL_SPAN = 40.0             # 加速：近 3 月平均年增比前 3 個月多 20 個百分點拿滿分、少 20 個百分點 0 分
MARGIN_SPAN = 6.0             # 獲利：營益率（沒有就毛利率）比去年同季多 3 個百分點拿滿分、少 3 個百分點 0 分
EMPTY_MARGINS = {"season": None, "seasonLY": None, "gm": None, "gmLY": None, "om": None, "omLY": None}


def ym_add(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - 1 + n
    return f"{y + m // 12}-{m % 12 + 1:02d}"


def _num(value: Any) -> float | None:
    """數字（NaN、無限大、不是數字都當沒有：回應 JSON 不能有 NaN）。"""
    try:
        got = None if value is None else float(value)
    except (TypeError, ValueError):
        return None
    return got if got is not None and math.isfinite(got) else None


def _r1(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _avg(values: Iterable[float | None]) -> float | None:
    got = [v for v in values if v is not None]
    return sum(got) / len(got) if got else None


# ------------------------------------------------------------------ 序列

def build_series(mops_rows: Iterable[Mapping[str, Any]], *fills: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """{YYYY-MM: {rev, ly, prev, cum, cumLast, note, src}}（千元）。
    mops_rows：revenue_month 的列（ym, rev, last_year_rev, prev_rev, cum_rev, cum_last, note；千元）；
    fills：{YYYY-MM: 營收元} 依優先順序（model_revenue、個股營收圖抓過的 FinMind），只補觀測站沒有的月份；
    最後用觀測站的「去年同月」補還沒有的去年月份。"""
    rows = [r for r in mops_rows if YM_RE.match(str(r.get("ym") or "")) and _num(r.get("rev")) is not None]
    series: dict[str, dict[str, Any]] = {}
    for r in rows:
        series[str(r["ym"])] = {
            "rev": _num(r.get("rev")), "ly": _num(r.get("last_year_rev")), "prev": _num(r.get("prev_rev")),
            "cum": _num(r.get("cum_rev")), "cumLast": _num(r.get("cum_last")), "note": r.get("note") or None, "src": "mops",
        }
    for fill in fills:
        for ym, yuan in (fill or {}).items():
            value = _num(yuan)
            if value is not None and ym not in series and YM_RE.match(str(ym)):
                series[str(ym)] = {"rev": value / 1000, "ly": None, "prev": None, "cum": None, "cumLast": None, "note": None, "src": "finmind"}
    for r in rows:
        last_year, ym = _num(r.get("last_year_rev")), ym_add(str(r["ym"]), -12)
        if last_year is not None and ym not in series:
            series[ym] = {"rev": last_year, "ly": None, "prev": None, "cum": None, "cumLast": None, "note": None, "src": "lastYear"}
    return series


def _rev(series: Mapping[str, Mapping[str, Any]], ym: str) -> float | None:
    m = series.get(ym)
    return m["rev"] if m else None


def base_of(series: Mapping[str, Mapping[str, Any]], ym: str) -> float | None:
    """去年同月營收：同一列觀測站的「去年同月」優先，沒有才用 12 個月前那個月。"""
    m = series.get(ym)
    if m and m.get("ly") is not None:
        return m["ly"]
    return _rev(series, ym_add(ym, -12))


def yoy_of(series: Mapping[str, Mapping[str, Any]], ym: str) -> float | None:
    rev, base = _rev(series, ym), base_of(series, ym)
    if rev is None or base is None or base <= 0:
        return None
    return round((rev / base - 1) * 100, 1)


def grew(series: Mapping[str, Mapping[str, Any]], ym: str) -> bool:
    """當月營收 > 去年同月營收（缺月不算）。
    2026-12-17 使用者（規格 §1「當月營收 > 去年同月營收」）：照字面直接比，去年同月 ≤ 0 也照比（年增照樣是 null），
    跟前端沒有 card 時自己用 months 補算的一樣，卡片跟補算才不會對不上。"""
    rev, base = _rev(series, ym), base_of(series, ym)
    return rev is not None and base is not None and rev > base


def mom_of(series: Mapping[str, Mapping[str, Any]], ym: str) -> float | None:
    m = series.get(ym)
    if not m:
        return None
    prev = m.get("prev") if m.get("prev") is not None else _rev(series, ym_add(ym, -1))
    if m["rev"] is None or prev is None or prev <= 0:
        return None
    return round((m["rev"] / prev - 1) * 100, 1)


def cum_yoy_of(series: Mapping[str, Mapping[str, Any]], ym: str) -> float | None:
    """今年累計年增：觀測站那列的累計營收／去年累計優先；沒有就把今年 1 月～ym 加總比去年同期（缺任何一個月 → null）。"""
    m = series.get(ym)
    if not m:
        return None
    if m.get("cum") is not None and m.get("cumLast") is not None:
        cur, last = m["cum"], m["cumLast"]
    else:
        cur = last = 0.0
        for k in range(1, int(ym[5:7]) + 1):
            month = f"{ym[:4]}-{k:02d}"
            rev, base = _rev(series, month), base_of(series, month)
            if rev is None or base is None:
                return None
            cur, last = cur + rev, last + base
    if last <= 0:
        return None
    return round((cur / last - 1) * 100, 1)


def streak_of(series: Mapping[str, Mapping[str, Any]], ym: str) -> tuple[int, str | None]:
    """(連續成長月數, 轉正月份)。"""
    n, cur = 0, ym
    while n <= len(series) and grew(series, cur):
        n += 1
        cur = ym_add(cur, -1)
    return n, (ym_add(ym, -(n - 1)) if n else None)


def next_low(series: Mapping[str, Mapping[str, Any]], ym: str) -> dict[str, Any] | None:
    """下月低標：{ym: 下個月, yi: 去年下個月的營收（億）}；沒有資料 → None。
    跟連續成長同一個比法（下個月營收 > 它就不會斷），去年 ≤ 0 也照給。"""
    base = _rev(series, ym_add(ym, -11))
    if base is None:
        return None
    return {"ym": ym_add(ym, 1), "yi": round(base / 100_000, 2)}


def latest_ym(series: Mapping[str, Mapping[str, Any]]) -> str | None:
    return max(series) if series else None


def revenue_metrics(series: Mapping[str, Mapping[str, Any]], ym: str | None = None) -> dict[str, Any] | None:
    """最新一個月（或指定 ym）的營收面：ym, revYi, yoy, y3[{ym,yoy}], prev3（再前 3 個月年增）, mom, cumYoy, streak, turnYm, nextLow, note。"""
    ym = ym or latest_ym(series)
    if not ym or ym not in series:
        return None
    rev = series[ym]["rev"]
    y3 = [{"ym": m, "yoy": yoy_of(series, m)} for m in (ym_add(ym, -k) for k in range(Y3_MONTHS - 1, -1, -1)) if m in series]
    prev3 = [yoy_of(series, ym_add(ym, -k)) for k in range(2 * Y3_MONTHS - 1, Y3_MONTHS - 1, -1)]
    streak, turn = streak_of(series, ym)
    return {
        "ym": ym, "revYi": round(rev / 100_000, 2) if rev is not None else None, "yoy": yoy_of(series, ym), "y3": y3,
        "prev3": prev3, "mom": mom_of(series, ym), "cumYoy": cum_yoy_of(series, ym), "streak": streak, "turnYm": turn,
        "nextLow": next_low(series, ym), "note": series[ym].get("note"),
    }


# ------------------------------------------------------------------ 單季利益率、均線、分數

def quarter_margins(singles: list[Mapping[str, Any]] | None) -> dict[str, Any]:
    """financials.all_singles() 的一檔（新到舊）：最新一季有營益率（或毛利率）的那季，跟去年同季。金融業／沒有 → 全 None。"""
    now = next((s for s in singles or [] if s.get("margin") is not None or s.get("gm") is not None), None)
    if not now:
        return dict(EMPTY_MARGINS)
    season = str(now["season"])
    season_ly = f"{int(season[:4]) - 1}{season[4:]}"
    ly = next((s for s in singles or [] if s.get("season") == season_ly), None) or {}
    return {"season": season, "seasonLY": season_ly, "gm": now.get("gm"), "gmLY": ly.get("gm"), "om": now.get("margin"), "omLY": ly.get("margin")}


def ma_pct(close: float | None, ma: float | None) -> float | None:
    """收盤離均線 %（一位小數）。"""
    if close is None or ma is None or ma <= 0:
        return None
    return round((close / ma - 1) * 100, 1)


def rev_score(metrics: Mapping[str, Any] | None, margins: Mapping[str, Any] | None) -> tuple[float | None, dict[str, float | None]]:
    """營收分數（0～5，一位小數）＋各項 {yoy, streak, cum, accel, margin}（0～1，兩位小數；沒算的 None）。
    近 3 月不滿 3 個月用有的月份平均；前 3 個月的年增缺任何一個 → 加速不算；完全沒有年增 → 分數 None。"""
    parts: dict[str, float | None] = {"yoy": None, "streak": None, "cum": None, "accel": None, "margin": None}
    if not metrics:
        return None, parts
    avg3 = _avg(x["yoy"] for x in metrics.get("y3") or [])
    # 2026-12-17 規格「前 3 個月缺 → 不算這項」：前 3 個月的年增要 3 個都有才算加速（只有 1、2 個月的平均太偏）
    prev3 = list(metrics.get("prev3") or [])
    prev = _avg(prev3) if len(prev3) == Y3_MONTHS and all(v is not None for v in prev3) else None
    if avg3 is not None:
        parts["yoy"] = round(_clamp(avg3 / YOY_FULL), 2)
        if prev is not None:
            parts["accel"] = round(_clamp(0.5 + (avg3 - prev) / ACCEL_SPAN), 2)
    parts["streak"] = round(_clamp((metrics.get("streak") or 0) / STREAK_FULL), 2)
    if metrics.get("cumYoy") is not None:
        parts["cum"] = round(_clamp(metrics["cumYoy"] / CUM_FULL), 2)
    m = margins or {}
    for now, ly in (("om", "omLY"), ("gm", "gmLY")):
        if m.get(now) is not None and m.get(ly) is not None:
            parts["margin"] = round(_clamp(0.5 + (m[now] - m[ly]) / MARGIN_SPAN), 2)
            break
    if parts["yoy"] is None:
        return None, parts
    got = [v for v in parts.values() if v is not None]
    return round(sum(got) / len(got) * 5, 1), parts


def group_key(group: str | None, industry: str | None) -> tuple[str, str] | None:
    """同族群（沒有族群就用同產業別）。"""
    if group:
        return ("g", group)
    if industry:
        return ("i", industry)
    return None


def group_medians(items: Iterable[tuple[str, str | None, str | None, str | None, float | None]]) -> dict[str, tuple[float | None, int]]:
    """items：(代號, 族群, 產業別, ym, 年增)。回 {代號: (同族群當月年增中位數, 檔數)}：
    同族群＝族群一樣（沒有族群就用產業別一樣的全部公司），而且最新月份 ym 跟這檔一樣、有年增的。"""
    items = list(items)
    buckets: dict[tuple[str, str, str], list[float]] = {}
    for _code, group, industry, ym, yoy in items:
        if yoy is None or not ym:
            continue
        if group:
            buckets.setdefault(("g", group, ym), []).append(yoy)
        if industry:
            buckets.setdefault(("i", industry, ym), []).append(yoy)
    out: dict[str, tuple[float | None, int]] = {}
    for code, group, industry, ym, _yoy in items:
        key = group_key(group, industry)
        values = buckets.get((key[0], key[1], ym)) if key and ym else None
        out[code] = (round(median(values), 1), len(values)) if values else (None, 0)
    return out
