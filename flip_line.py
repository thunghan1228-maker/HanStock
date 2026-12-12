"""翻轉直線（K 線圖蔡老師版／綜合版日K上那幾根紅、綠直線）的 Python 版，給「自選股翻轉直線盤中提醒」用（2026-12-12 使用者）。

一個字一個字照抄 tw-groups build/client_body.html 的 chartKitCompute：
  - tdWaveCalc（主圖 td1＝tdMainCalc，ver 'wen'；副圖 tdSub＝tdWaveCalc({h55, fixN, …, main: td1})），常數照 KIT_TDM。
  - 畫直線的規則照 drawKitOverlay 的 kp.flip：副圖 step === 2 或 first !== 0 那根畫直線；
    first > 0（首次天燈）或 step === 2 且 dir > 0（長線翻轉燈翻多）＝紅，first < 0（首次地燈）或 step === 2 且 dir < 0（長線翻轉燈翻空）＝綠。
  - 只看日線（tf 'daily'：副圖翻色要創 55 根新高／新低超過 0.5%、收盤穿線 1%）。

JS 是整段陣列一次算完；這裡改成「一根一根往前走」，每檔只留走完最後一根的狀態（State），
所以收盤後用最近 365 根還原日K（跟圖一樣：Worker /api/bars1d?adj=1 → 後端 limit=365＆adjusted=1）走一遍存起來，
盤中拿今天的即時 K 棒接在後面算一根（peek）就好，不用每次整段重算。
走法跟 JS 一模一樣（同一段 365 根、同樣的起點），結果逐根相同：scratchpad 對過全部股票、每一天；tests/test_flip_line.py 有 JS 產生的測試向量。
改 chartKitCompute 的這一段（tdWaveCalc、KIT_TDM、kp.flip）要兩邊一起改，tw-groups 的 scripts/flip_line_parity_check.js 要全綠。
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field, replace
from itertools import islice
from typing import Any, Iterable

NEG, POS = -math.inf, math.inf
FAR = -1e9                      # JS：lastUp = lastDn = -1e9、mainFlip = { 1: -1e9, '-1': -1e9 }
START_I = 20                    # JS：for (let i = 20; i < n; i++)
TAIL = 55                       # 最長要往前看幾根（副圖 55 根新高／新低）
WINDOW = 365                    # 圖上的日K根數（Worker /api/bars1d?adj=1 → 後端 limit=365）

# KIT_TDM（client_body.html）：{ ch: 13, wave: 13, waveDn: 13, subWave: 20, kUp: 4, kDn: 5, kLamp: 5, subN: 55, subMainWave: 0, subFixN: 28, subGap: 35, near: 0, subBrk: 0.005 }
# tdMainCalc：tdWaveCalc({ flip: ch, wave, waveDn, kFlipUp: kUp, kFlipDn: kDn, kLamp, near })；near＝0 不作用、沒有 gap（主圖沒有首次燈）、亮燈不看量
MAIN = {"flip": 13, "wave": 13, "wave_dn": 13, "k_up": 4, "k_dn": 5, "k_lamp": 5}
# tdSub：tdWaveCalc({ h55: subN, mainWave: subMainWave(0＝不用), fixN: subFixN, wave: subWave, kFlipUp: kLamp, kFlipDn: kLamp, kLamp, gap: subGap, lampVol: true, main: td1 })
# 日線（kitDayTf）：brk＝KIT_TDM.subBrk、cross＝0.01
SUB = {"h55": 55, "fix_n": 28, "wave": 20, "k_up": 5, "k_dn": 5, "k_lamp": 5, "gap": 35, "brk": 0.005, "cross": 0.01}

KINDS = ("flipUp", "firstUp", "flipDn", "firstDn")
RED_KINDS = frozenset({"flipUp", "firstUp"})
GREEN_KINDS = frozenset({"flipDn", "firstDn"})
LABELS = {"flipUp": "長線翻轉燈翻多", "firstUp": "首次天燈", "flipDn": "長線翻轉燈翻空", "firstDn": "首次地燈"}


def color(kind: str) -> str:
    """紅（翻多、首次天燈）／綠（翻空、首次地燈）；不是直線回空字串。"""
    return "red" if kind in RED_KINDS else "green" if kind in GREEN_KINDS else ""


@dataclass
class Wave:
    """一個 tdWaveCalc 走完最後一根之後留下來的變數。"""
    dir: int = 0                 # JS dir
    stop: float | None = None    # JS stop（線）
    f: int = 0                   # JS f：最近一次翻色那根
    last_up: float = FAR         # JS lastUp
    last_dn: float = FAR         # JS lastDn
    since_hi: float = NEG        # f 那根到最後一根的最高價（JS hi(Math.min(f, i - wave), i - 1) 在 f ≤ i − wave 時就是這個）
    since_lo: float = POS        # f 那根到最後一根的最低價
    flip_up_at: float = FAR      # 只有副圖用：JS mainFlip[1]（主圖最近一次翻紅那根）
    flip_dn_at: float = FAR      # 只有副圖用：JS mainFlip[-1]


@dataclass
class State:
    """接著算下一根需要的全部東西（等於 JS 整段重算到這一根）。"""
    i: int = 0                                                   # 下一根在這段裡的位置（JS i）
    H: deque = field(default_factory=lambda: deque(maxlen=TAIL))  # 最近 55 根最高價（JS H，已照 chartKitCompute 正規化）
    L: deque = field(default_factory=lambda: deque(maxlen=TAIL))
    V: deque = field(default_factory=lambda: deque(maxlen=5))     # 最近 5 根量（vuStrong 用）
    last_close: float = 0.0
    main: Wave = field(default_factory=Wave)                     # td1
    sub: Wave = field(default_factory=Wave)                      # tdSub


def _num(x: Any) -> float | None:
    """JS num：有限的數字才算。"""
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def has_volume(bars: Iterable[dict[str, Any]]) -> bool:
    """JS hasVol = V.some((v) => v > 0)。"""
    return any((_num(b.get("volume")) or 0) > 0 for b in bars)


def _norm(bar: dict[str, Any], prev_close: float, first: bool) -> tuple[float, float, float, float]:
    """chartKitCompute 開頭那段：收盤沒有用前一根、開盤沒有用收盤，最高＝max(高, 開, 收)、最低＝min(低, 開, 收)，量沒有或 ≤ 0 當 0。"""
    c = _num(bar.get("close"))
    c = c if c is not None else (0.0 if first else prev_close)
    o = _num(bar.get("open"))
    o = o if o is not None else c
    h, lo = _num(bar.get("high")), _num(bar.get("low"))
    H = max(h if h is not None else NEG, o, c)
    L = min(lo if lo is not None else POS, o, c)
    v = _num(bar.get("volume"))
    return H, L, c, (v if v is not None and v > 0 else 0)


def _tail_max(d: deque, k: int) -> float:
    """JS hi(i - k, i - 1)：前 k 根（不含這根，段頭以前的不算）的最高價。"""
    n = len(d)
    if not n:
        return NEG
    return max(d) if k >= n else max(islice(d, n - k, n))


def _tail_min(d: deque, k: int) -> float:
    """JS lo(i - k, i - 1)。"""
    n = len(d)
    if not n:
        return POS
    return min(d) if k >= n else min(islice(d, n - k, n))


def _step_main(w: Wave, s: State, i: int, Hi: float, Li: float, Ci: float) -> tuple[int, int]:
    """主圖 td1（tdMainCalc）第 i 根；回 (step, dir)，w 會被改。"""
    o = MAIN
    up = Ci > _tail_max(s.H, o["flip"])                    # JS up = C[i] > hi(i - o.flip, i - 1)
    dn = Ci < _tail_min(s.L, o["flip"])                    # JS dn = C[i] < lo(i - o.flip, i - 1)
    # JS a = Math.min(f, i - o.wave)；lampDn 看 lo(Math.min(f, i - (o.waveDn || o.wave)), i - 1)
    hi_a = w.since_hi if w.f <= i - o["wave"] else _tail_max(s.H, o["wave"])
    lo_a = w.since_lo if w.f <= i - o["wave_dn"] else _tail_min(s.L, o["wave_dn"])
    lamp_up, lamp_dn = Ci > hi_a, Ci < lo_a                # 主圖亮燈不看量（沒有 o.lampVol）
    step = 0
    if w.dir <= 0 and up:                                  # JS stop = lo(i - o.kFlipUp + 1, i)
        w.dir, w.stop, step, w.f, w.last_up = 1, min(_tail_min(s.L, o["k_up"] - 1), Li), 2, i, i
    elif w.dir >= 0 and dn:                                # JS stop = hi(i - o.kFlipDn + 1, i)
        w.dir, w.stop, step, w.f, w.last_dn = -1, max(_tail_max(s.H, o["k_dn"] - 1), Hi), 2, i, i
    elif w.dir > 0 and lamp_up:                            # 主圖沒有 o.gap：不會有首次燈
        w.stop, step, w.last_up = min(_tail_min(s.L, o["k_lamp"] - 1), Li), 1, i
    elif w.dir < 0 and lamp_dn:
        w.stop, step, w.last_dn = max(_tail_max(s.H, o["k_lamp"] - 1), Hi), 1, i
    return step, w.dir


def _step_sub(w: Wave, s: State, i: int, Hi: float, Li: float, Ci: float, Vi: float, has_vol: bool,
              main_step: int, main_dir: int) -> tuple[int, int, int, float | None, float | None]:
    """副圖 tdSub 第 i 根；回 (step, first, dir, line, level)，w 會被改。level＝這根穿過的那條價位（翻多：55 根新高 × 1.005、
    翻空：55 根新低 × 0.995、多方亮燈：前 28 根最高、空方亮燈：這一波最低），沒亮燈／翻色回 None。"""
    o = SUB
    brk, cross = o["brk"], o["cross"]
    h55, l55 = _tail_max(s.H, o["h55"]), _tail_min(s.L, o["h55"])
    # JS：up = H[i] > hi(i - o.h55, i - 1) * (1 + brk) && (dir >= 0 || C[i] > stop * (1 + cross))
    up = Hi > h55 * (1 + brk) and (w.dir >= 0 or Ci > w.stop * (1 + cross))
    dn = Li < l55 * (1 - brk) and (w.dir <= 0 or Ci < w.stop * (1 - cross))
    if main_step == 2:                                     # JS if (o.main && o.main.step[i] === 2) mainFlip[o.main.dir[i]] = i
        if main_dir > 0:
            w.flip_up_at = i
        else:
            w.flip_dn_at = i
    # JS a = o.fixN && dir > 0 ? i - o.fixN : …（mainWave＝0 不用）… : Math.min(f, i - o.wave)
    if w.dir > 0:
        hi_a = _tail_max(s.H, o["fix_n"])
    else:
        hi_a = w.since_hi if w.f <= i - o["wave"] else _tail_max(s.H, o["wave"])
    lo_a = w.since_lo if w.f <= i - o["wave"] else _tail_min(s.L, o["wave"])   # 副圖沒有 waveDn → o.wave
    V = s.V
    vu = (Vi > V[-1]) if has_vol else True                 # JS vu = hasVol ? V[i] > V[i - 1] : true
    # JS vuStrong = hasVol && i >= 5 && C[i] >= H[i] * 0.999 && V[i] > (V[i - 1] + … + V[i - 5]) / 5
    vu_strong = has_vol and i >= 5 and Ci >= Hi * 0.999 and Vi > (V[-1] + V[-2] + V[-3] + V[-4] + V[-5]) / 5
    lamp_up = Ci > hi_a and (vu or vu_strong)              # o.lampVol
    lamp_dn = Ci < lo_a

    def is_first(d: int, last: float) -> bool:             # JS isFirst = (d, last) => o.gap && ((main.dir[i] === d && last < mainFlip[d]) || i - last > o.gap)
        flip_at = w.flip_up_at if d > 0 else w.flip_dn_at
        return (main_dir == d and last < flip_at) or i - last > o["gap"]

    step = first = 0
    level = None
    if w.dir <= 0 and up:                                  # 翻多：JS stop = lo(i - o.kFlipUp + 1, i)
        w.dir, w.stop, step, w.f, w.last_up = 1, min(_tail_min(s.L, o["k_up"] - 1), Li), 2, i, i
        level = h55 * (1 + brk)
    elif w.dir >= 0 and dn:                                # 翻空：JS stop = hi(i - o.kFlipDn + 1, i)
        w.dir, w.stop, step, w.f, w.last_dn = -1, max(_tail_max(s.H, o["k_dn"] - 1), Hi), 2, i, i
        level = l55 * (1 - brk)
    elif w.dir > 0 and lamp_up:                            # 多方亮燈（天燈）
        w.stop, step = min(_tail_min(s.L, o["k_lamp"] - 1), Li), 1
        if is_first(1, w.last_up):
            first = 1
        w.last_up = i
        level = hi_a
    elif w.dir < 0 and lamp_dn:                            # 空方亮燈（地燈）
        w.stop, step = max(_tail_max(s.H, o["k_lamp"] - 1), Hi), 1
        if is_first(-1, w.last_dn):
            first = -1
        w.last_dn = i
        level = lo_a
    return step, first, w.dir, (w.stop if w.dir else None), level   # JS line[i] = dir ? stop : null


def kind_of(step: int, first: int, d: int) -> str:
    """drawKitOverlay kp.flip：st !== 2 && !fst 不畫；有 first 看 first 的正負，不然看副圖 dir。"""
    if first:
        return "firstUp" if first > 0 else "firstDn"
    if step == 2:
        return "flipUp" if d > 0 else "flipDn"
    return ""


_EMPTY = {"kind": "", "dir": 0, "line": None, "mainDir": 0, "level": None}


def advance(s: State, bar: dict[str, Any], has_vol: bool) -> dict[str, Any]:
    """往前走一根（s 會被改）；回這一根的 {kind, dir（副圖）, line（副圖線）, mainDir（主圖）, level}。
    has_vol＝整段（JS 整個陣列）有沒有量，要由呼叫端先算好（run／prepare 會算）。"""
    i = s.i
    Hi, Li, Ci, Vi = _norm(bar, s.last_close, i == 0)
    out = _EMPTY
    if i >= START_I:
        m_step, m_dir = _step_main(s.main, s, i, Hi, Li, Ci)
        st, fst, d, line, level = _step_sub(s.sub, s, i, Hi, Li, Ci, Vi, has_vol, m_step, m_dir)
        kind = kind_of(st, fst, d)
        out = {"kind": kind, "dir": d, "line": line, "mainDir": m_dir, "level": level if kind else None}
    for w in (s.main, s.sub):                              # f 那根到這根的最高／最低
        if w.f == i:
            w.since_hi, w.since_lo = Hi, Li
        else:
            if Hi > w.since_hi:
                w.since_hi = Hi
            if Li < w.since_lo:
                w.since_lo = Li
    s.H.append(Hi)
    s.L.append(Li)
    s.V.append(Vi)
    s.last_close = Ci
    s.i = i + 1
    return dict(out)


def run(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """整段一次（等於 JS chartKitCompute 拿這幾根算）：每根一筆 {kind, dir, line, mainDir, level}。"""
    hv = has_volume(bars)
    s = State()
    return [advance(s, b, hv) for b in bars]


def prepare(bars: list[dict[str, Any]]) -> tuple[State, bool, dict[str, Any]]:
    """收盤後：最近 365 根（舊到新）走完 → (狀態, 這段有沒有量, 最後一根的結果)。最後一根的 kind 就是圖上那天畫不畫直線。"""
    hv = has_volume(bars)
    s = State()
    last = dict(_EMPTY)
    for b in bars:
        last = advance(s, b, hv)
    return s, hv, last


def peek(state: State, has_vol_hist: bool, bar: dict[str, Any]) -> dict[str, Any] | None:
    """盤中：今天的 K 棒（{open, high, low, close, volume}）接在 state 後面算一根，state 不動（只複製兩個 Wave）。
    等於 JS 拿「365 根＋今天」366 根整段重算的最後一根。回 {kind, color, dir, line, mainDir, level, prevDir, prevLine}；
    歷史整段沒有量、今天卻有量（JS hasVol 會變、前面每根都要重算）回 None。"""
    v = _num(bar.get("volume")) or 0
    if not has_vol_hist and v > 0:
        return None
    prev_dir, prev_line = state.sub.dir, (state.sub.stop if state.sub.dir else None)
    i = state.i
    if i < START_I:
        return {**_EMPTY, "color": "", "prevDir": prev_dir, "prevLine": prev_line}
    Hi, Li, Ci, Vi = _norm(bar, state.last_close, i == 0)
    m, sw = replace(state.main), replace(state.sub)
    m_step, m_dir = _step_main(m, state, i, Hi, Li, Ci)
    st, fst, d, line, level = _step_sub(sw, state, i, Hi, Li, Ci, Vi, has_vol_hist or v > 0, m_step, m_dir)
    kind = kind_of(st, fst, d)
    return {"kind": kind, "color": color(kind), "dir": d, "line": line, "mainDir": m_dir, "level": level if kind else None,
            "prevDir": prev_dir, "prevLine": prev_line}
