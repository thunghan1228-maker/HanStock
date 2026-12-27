"""選股頁條件分頁：一檔 K 棒（日線、週線、月線都可以）→ 每一條技術條件在某一根成不成立（2026-12-27）。

只有規則，不碰資料庫、不看時間；全市場怎麼跑、怎麼存在 pick_conds.py，籌碼那幾條在 pick_cond_chips.py。
  - 每一條都有多空兩邊，規則反過來；回傳用兩個位元記：1＝多方成立、2＝空方成立、3＝兩邊都放（不分多空的）、0＝都沒有。
  - 前面的 K 棒不夠算＝None（need 那個數字），不是「不成立」。
  - 價格用還原價。還原價是乘出來的小數，相差不到十億分之一當成一樣（EPS），「站上」「大於」不會被小數尾巴騙到。
  - 天燈那五條直接用 lamp4.py 的函式；九尾狐、萬紫千紅照網頁 client_body.html 的 subpFoxCalc、chartKitCompute 翻過來（tests 裡有拿 JS 算好的答案）。
這些只是名單，不是買賣訊號。
"""

from __future__ import annotations

import math
from itertools import accumulate
from typing import Any, Callable, Sequence

import lamp4

EPS = 1e-9
FULL = len(lamp4.WINDOWS)
MA_ORDER = (5, 10, 20, 60)
MA_ALL = (5, 10, 20, 60, 120, 240)
FOX_LENS = (20, 50, 100)
SQUEEZE_DAYS, SQUEEZE_PART = 120, 0.2
BOOM_DAYS, BOOM_TIMES = 20, 2.0
FLIP_LOOKBACK, FLIP_RECENT = 60, 10


def gt(a: float, b: float) -> bool:
    return a - b > EPS * abs(b)


def ge(a: float, b: float) -> bool:
    return a - b >= -EPS * abs(b)


def both(ok: bool) -> int:
    return 3 if ok else 0


def pair(up: bool, down: bool) -> int:
    return (1 if up else 0) | (2 if down else 0)


def side(s: int) -> int:
    return 1 if s > 0 else 2 if s < 0 else 0


class Series:
    """一檔的 K 棒（舊到新）。指標都是「只看前面」的，第 i 根的值不會被後面的 K 棒影響，所以前一天、前兩天直接看前面那一根就好；用到才算、算過就記著。"""

    __slots__ = ("O", "H", "L", "C", "V", "n", "_memo")

    def __init__(self, o: Sequence[float], h: Sequence[float], l: Sequence[float], c: Sequence[float], v: Sequence[float]) -> None:  # noqa: E741
        self.O, self.C = list(o), list(c)
        self.H = [max(a, b, x) for a, b, x in zip(h, self.O, self.C)]      # 跟網頁一樣：最高、最低至少包住開盤和收盤
        self.L = [min(a, b, x) for a, b, x in zip(l, self.O, self.C)]
        self.V = [x if x and x > 0 else 0 for x in v]
        self.n = len(self.C)
        self._memo: dict[Any, Any] = {}

    @classmethod
    def of(cls, bars: Sequence[dict[str, Any]]) -> "Series":
        return cls([b["open"] for b in bars], [b["high"] for b in bars], [b["low"] for b in bars], [b["close"] for b in bars], [b["volume"] for b in bars])

    def _once(self, key: Any, build: Callable[[], Any]) -> Any:
        hit = self._memo.get(key)
        if hit is None:
            hit = self._memo[key] = build()
        return hit

    # -------------------------------------------------------------- 均線、布林

    def ma(self, n: int, i: int) -> float:
        key = (n, i)
        hit = self._memo.get(key)
        if hit is None:
            hit = self._memo[key] = sum(self.C[i - n + 1:i + 1]) / n
        return hit

    def slope(self, n: int, i: int) -> int:
        """n 根均線比前一根高（1）、低（−1）、一樣（0）：差就是「今天收盤 − n 根前的收盤」÷ n。"""
        a, b = self.C[i], self.C[i - n]
        return 1 if gt(a, b) else -1 if gt(b, a) else 0

    def sd(self, n: int, i: int) -> float:
        """收盤的標準差（母體，跟網頁的布林一樣）。"""
        key = ("sd", n, i)
        hit = self._memo.get(key)
        if hit is None:
            hit = self._memo[key] = math.dist(self.C[i - n + 1:i + 1], (self.ma(n, i),) * n) / math.sqrt(n)
        return hit

    def widening(self, n: int, i: int) -> bool:
        """n 根布林（2 倍標準差）張開：上軌比前一根高，而且下軌比前一根低。"""
        m, p, s, q = self.ma(n, i), self.ma(n, i - 1), 2 * self.sd(n, i), 2 * self.sd(n, i - 1)
        return gt(m + s, p + q) and gt(p - q, m - s)

    def bands_open(self, lens: Sequence[int], i: int) -> int:
        """這幾組布林同時張開：收盤在每一條中軌上＝1、都在下面＝−1、其他＝0。"""
        c = self.C[i]
        s = 1 if all(gt(c, self.ma(n, i)) for n in lens) else -1 if all(gt(self.ma(n, i), c) for n in lens) else 0
        return s if s and all(self.widening(n, i) for n in lens) else 0

    def squeezed(self, i: int) -> bool:
        """帶寬（標準差 ÷ 中軌）排在最近 120 根（含這根）最窄的 20%。"""
        width = [self.sd(20, j) / self.ma(20, j) if self.ma(20, j) > 0 else 0.0 for j in range(i - SQUEEZE_DAYS + 1, i + 1)]
        now = width[-1]
        return sum(1 for w in width if gt(now, w)) < SQUEEZE_DAYS * SQUEEZE_PART

    def order(self, lens: Sequence[int], i: int, *, rising: bool) -> int:
        """均線由短到長排好：多頭 1、空頭 −1；rising＝每一條還要跟著方向走。"""
        m = [self.ma(n, i) for n in lens]
        s = 1 if all(gt(a, b) for a, b in zip(m, m[1:])) else -1 if all(gt(b, a) for a, b in zip(m, m[1:])) else 0
        return s if s and (not rising or all(self.slope(n, i) == s for n in lens)) else 0

    def tight(self, i: int) -> bool:
        m = [self.ma(n, i) for n in MA_ORDER]
        return ge(min(m) * 1.03, max(m))

    # -------------------------------------------------------------- 指標（整排算好）

    def kd(self) -> tuple[list[float], list[float]]:
        """KD(9,3,3)，跟網頁 computeKDSeries 一樣：從 50 開始，前面不滿 9 根就用有的。"""
        def build() -> tuple[list[float], list[float]]:
            k, d, ks, ds = 50.0, 50.0, [], []
            for i, c in enumerate(self.C):
                a = max(0, i - 8)
                hi, lo = max(self.H[a:i + 1]), min(self.L[a:i + 1])
                rsv = (c - lo) / (hi - lo) * 100 if hi > lo else 50.0
                k = k * (2 / 3) + rsv / 3
                d = d * (2 / 3) + k / 3
                ks.append(k)
                ds.append(d)
            return ks, ds
        return self._once("kd", build)

    def rsi(self, n: int) -> list[float]:
        """RSI（前 n 根先取簡單平均、之後 Wilder），跟網頁 rsiW 一樣；不滿 n 根、完全沒漲跌＝50。"""
        def build() -> list[float]:
            out, up, down, C = [50.0] * self.n, 0.0, 0.0, self.C
            for i in range(1, self.n):
                x = C[i] - C[i - 1]
                u, w = (x, 0.0) if x > 0 else (0.0, -x)
                if i <= n:
                    up += u / n
                    down += w / n
                else:
                    up = (up * (n - 1) + u) / n
                    down = (down * (n - 1) + w) / n
                if i >= n and up + down > 0:
                    out[i] = 100 * up / (up + down)
            return out
        return self._once(("rsi", n), build)

    def macd(self) -> tuple[list[float], list[float]]:
        """MACD(12,26,9)：(DIF, 柱)，跟網頁 computeMACD 一樣（EMA 從第一根的值開始）。"""
        def build() -> tuple[list[float], list[float]]:
            a = b = self.C[0]
            s, dif, hist = 0.0, [], []
            for i, c in enumerate(self.C):
                if i:
                    a += (c - a) * 2 / 13
                    b += (c - b) * 2 / 27
                x = a - b
                s = x if not i else s + (x - s) * 0.2
                dif.append(x)
                hist.append(x - s)
            return dif, hist
        return self._once("macd", build)

    def _moves(self) -> tuple[list[float], list[float], list[float]]:
        """每一根的 (真實波幅, 往上的動向, 往下的動向)；第一根是 0。"""
        def build() -> tuple[list[float], list[float], list[float]]:
            H, L, C = self.H, self.L, self.C
            tr, pd, md = [0.0], [0.0], [0.0]
            for i in range(1, self.n):
                pc, up, dw = C[i - 1], H[i] - H[i - 1], L[i - 1] - L[i]
                tr.append(max(H[i] - L[i], abs(H[i] - pc), abs(L[i] - pc)))
                pd.append(up if up > dw and up > 0 else 0.0)
                md.append(dw if dw > up and dw > 0 else 0.0)
            return tr, pd, md
        return self._once("moves", build)

    def dmi(self, n: int) -> tuple[list[float | None], list[float | None]]:
        """DMI(n)：(＋DI 減 −DI, ADX)，跟網頁 subpFoxCalc 一樣：Wilder 平滑，ADX 從 n/2 根開始先取平均，滿 n 根才有值。"""
        def build() -> tuple[list[float | None], list[float | None]]:
            diff: list[float | None] = [None] * self.n
            adx: list[float | None] = [None] * self.n
            keep, t, p, m, a, k = 1 - 1 / n, 0.0, 0.0, 0.0, 0.0, 0
            for i, (tr, up, dw) in enumerate(zip(*self._moves())):
                if not i:
                    continue
                t, p, m = t * keep + tr, p * keep + up, m * keep + dw
                if i < n / 2:
                    continue
                k += 1
                a += ((100 * abs(p - m) / (p + m) if p + m > 0 else 0.0) - a) / min(k, n)
                if i >= n:
                    diff[i] = 100 * (p - m) / t if t > 0 else 0.0
                    adx[i] = a
            return diff, adx
        return self._once(("dmi", n), build)

    def fox(self, i: int) -> int:
        """九尾狐：20、50、100 三組 DMI 在同一邊，而且三條 ADX 都比前一根高（網頁副圖的 rows[3]）。"""
        groups = [self.dmi(n) for n in FOX_LENS]
        d = [x[0][i] for x in groups]
        if None in d or any(x[1][i - 1] is None for x in groups):
            return 0
        s = 1 if all(x > 0 for x in d) else -1 if all(x < 0 for x in d) else 0
        return s if s and all(x[1][i] > x[1][i - 1] for x in groups) else 0

    # -------------------------------------------------------------- 天燈（lamp4.py 的規則）

    def reach(self) -> list[int]:
        return self._once("reach", lambda: lamp4.reach_of(self.H, self.L, self.C))

    def lamp(self, i: int) -> dict[str, Any]:
        """第 i 根當成最後一根：{n, prev, run, c5}，跟 /api/hub/lamp4 的欄位一樣。"""
        cnt = self._once("lamp", lambda: [lamp4._count(x) for x in self.reach()])
        return self._once(("lamp", i), lambda: lamp4._tail(cnt[:i + 1]))

    def stair(self, i: int) -> int:
        """四樓梯：13／21／34／55 四組最近一次亮的都是天燈＝1、都是地燈＝−1、其他＝0。"""
        def build() -> tuple[int]:
            lengths, total = self.reach(), 0
            for w in lamp4.WINDOWS:
                last = next((x for x in (lengths[j] for j in range(i, -1, -1)) if x >= w or -x >= w), 0)
                total += 1 if last > 0 else -1 if last < 0 else 0
            return (total,)
        total = self._once(("stair", i), build)[0]
        return 1 if total == FULL else -1 if total == -FULL else 0

    # -------------------------------------------------------------- 萬紫千紅、量

    def power(self) -> list[float]:
        """買賣力道：漲跌幅 × 量（張）；整檔都沒有量＝漲跌幅 × 1000（跟網頁一樣）。"""
        def build() -> list[float]:
            C, V, out = self.C, self.V if any(self.V) else [1000] * self.n, []
            for i, c in enumerate(C):
                pc = C[i - 1] if i else self.O[0]
                out.append((c - pc) / pc * V[i] if pc > 0 else 0.0)
            return out
        return self._once("power", build)

    def burst(self, i: int) -> int:
        """爆量力道：比前 20 根的平均大 2.5 倍（含剛好），紅的 1、綠的 −1。"""
        p = self.power()
        before = p[max(0, i - 20):i]
        avg = sum(map(abs, before)) / len(before)
        return (1 if p[i] > 0 else -1) if avg > 0 and abs(p[i]) >= avg * 2.5 else 0

    def ring(self, i: int) -> int:
        """下排圈：創 40 根新高（新低）＋量不低於前 5 根均量的 0.8 倍＋RSI6 ≥ 70（≤ 30）。"""
        V, r = self.V, self.rsi(6)[i]
        if any(V) and V[i] < sum(V[i - 5:i]) / 5 * 0.8:
            return 0
        if r >= 70 and self.H[i] > max(self.H[i - 40:i]):
            return 1
        return -1 if r <= 30 and self.L[i] < min(self.L[i - 40:i]) else 0

    def vol_avg(self, n: int, i: int) -> float:
        """第 i 根（含）往回 n 根的平均量。"""
        total = self._once("vsum", lambda: [0, *accumulate(self.V)])
        return (total[i + 1] - total[i + 1 - n]) / n

    def boom(self, i: int) -> int:
        """爆量：量 ≥ 前 20 根均量（不含當根）2 倍；收紅又上漲＝1、收黑又下跌＝−1。前面不滿 20 根＝0。"""
        if i < BOOM_DAYS:
            return 0
        key = ("boom", i)
        hit = self._memo.get(key)
        if hit is None:
            avg, o, c, pc = self.vol_avg(BOOM_DAYS, i - 1), self.O[i], self.C[i], self.C[i - 1]
            hit = 0
            if avg > 0 and ge(self.V[i], avg * BOOM_TIMES):
                hit = 1 if gt(c, o) and gt(c, pc) else -1 if gt(o, c) and gt(pc, c) else 0
            self._memo[key] = hit
        return hit


# ------------------------------------------------------------------ 規則表

Rule = Callable[[Series, int], int]
RULES: list[tuple[str, int, Rule]] = []        # (名字, 至少要幾根, 怎麼算)
TECH_PREFIXES = ("ma_", "bias", "k_", "hi", "near240", "up3", "up5", "limit", "kd_", "rsi_", "macd_", "dmi_", "bb_", "bl", "fox", "lamp", "pw_")


def rule(key: str, need: int) -> Callable[[Rule], Rule]:
    def add(fn: Rule) -> Rule:
        RULES.append((key, need, fn))
        return fn
    return add


def on_long_tf(key: str) -> bool:
    """週線、月線也有的：均線、K線、指標、天燈、萬紫千紅（網頁那幾頁有日／週／月可以切）。"""
    return key.startswith(TECH_PREFIXES)


def _cross(a0: float, b0: float, a1: float, b1: float) -> int:
    """前一根 a0、b0，這一根 a1、b1：a 從下面（含一樣）穿到上面＝多方，反過來＝空方。"""
    return pair(ge(b0, a0) and gt(a1, b1), ge(a0, b0) and gt(b1, a1))


def _cross_zero(x0: float, x1: float, scale: float) -> int:
    e = EPS * scale
    return pair(x0 <= e and x1 > e, x0 >= -e and x1 < -e)


# 均線

def _families() -> None:
    for n in MA_ALL:
        rule(f"ma_on{n}", n)(lambda t, i, n=n: pair(gt(t.C[i], t.ma(n, i)), gt(t.ma(n, i), t.C[i])))
        rule(f"ma_up{n}", n + 1)(lambda t, i, n=n: _cross(t.C[i - 1], t.ma(n, i - 1), t.C[i], t.ma(n, i)))
    for n in (20, 60):
        rule(f"ma_slope{n}", n + 1)(lambda t, i, n=n: side(t.slope(n, i)))
        rule(f"ma_turn{n}", n + 2)(lambda t, i, n=n: pair(t.slope(n, i - 1) <= 0 < t.slope(n, i), t.slope(n, i - 1) >= 0 > t.slope(n, i)))
    for a, b in ((5, 10), (5, 20), (10, 20), (20, 60)):
        rule(f"ma_x{a}_{b}", b + 1)(lambda t, i, a=a, b=b: _cross(t.ma(a, i - 1), t.ma(b, i - 1), t.ma(a, i), t.ma(b, i)))
    for n in (20, 60, 120, 240):        # 收盤比前面 n−1 根的收盤都高（含今天一共 n 根）
        rule(f"hi{n}", n)(lambda t, i, n=n: pair(gt(t.C[i], max(t.C[i - n + 1:i])), gt(min(t.C[i - n + 1:i]), t.C[i])))
    for n in (3, 5):
        rule(f"up{n}", n + 1)(lambda t, i, n=n: pair(all(gt(t.C[j], t.C[j - 1]) for j in range(i - n + 1, i + 1)),
                                                      all(gt(t.C[j - 1], t.C[j]) for j in range(i - n + 1, i + 1))))
    for n in (5, 10, 20, 60):           # 均量含今天
        rule(f"v_ma{n}", n)(lambda t, i, n=n: both(gt(t.V[i], t.vol_avg(n, i))))


_families()


@rule("ma_order", 61)
def _ma_order(t: Series, i: int) -> int:
    return side(t.order(MA_ORDER, i, rising=True))


@rule("ma_order_new", 62)
def _ma_order_new(t: Series, i: int) -> int:
    s = t.order(MA_ORDER, i, rising=True)
    return side(s) if s and t.order(MA_ORDER, i - 1, rising=True) != s else 0


@rule("ma_order3", 21)
def _ma_order3(t: Series, i: int) -> int:
    return side(t.order(MA_ORDER[:3], i, rising=True))


@rule("ma_order6", 240)
def _ma_order6(t: Series, i: int) -> int:
    return side(t.order(MA_ALL, i, rising=False))


@rule("ma_onall", 240)
def _ma_onall(t: Series, i: int) -> int:
    c = t.C[i]
    return pair(all(gt(c, t.ma(n, i)) for n in MA_ALL), all(gt(t.ma(n, i), c) for n in MA_ALL))


@rule("ma_tight", 60)
def _ma_tight(t: Series, i: int) -> int:
    return both(t.tight(i))


@rule("ma_tight_go", 61)
def _ma_tight_go(t: Series, i: int) -> int:
    if not t.tight(i - 1):
        return 0
    c, pc, m = t.C[i], t.C[i - 1], [t.ma(n, i) for n in MA_ORDER]
    return pair(gt(c, max(m)) and ge(c, pc * 1.02), gt(min(m), c) and ge(pc * 0.98, c))


@rule("ma_back20", 21)
def _ma_back20(t: Series, i: int) -> int:
    m, c, s = t.ma(20, i), t.C[i], t.slope(20, i)
    return pair(s > 0 and gt(c, m) and ge(m * 1.01, t.L[i]), s < 0 and gt(m, c) and ge(t.H[i], m * 0.99))


@rule("bias20_10", 20)
def _bias20_10(t: Series, i: int) -> int:
    return pair(ge(t.C[i], t.ma(20, i) * 1.1), ge(t.ma(20, i) * 0.9, t.C[i]))


@rule("bias20_5", 20)
def _bias20_5(t: Series, i: int) -> int:
    return both(ge(t.ma(20, i) * 1.05, t.C[i]) and ge(t.C[i], t.ma(20, i) * 0.95))


@rule("bias60_20", 60)
def _bias60_20(t: Series, i: int) -> int:
    return pair(ge(t.C[i], t.ma(60, i) * 1.2), ge(t.ma(60, i) * 0.8, t.C[i]))


# K線

def _long(t: Series, i: int) -> int:
    """長紅 1／長黑 −1：實體 ≥ 前收 4%，收盤離最高（最低）≤ 全長 25%。"""
    o, c, h, l, pc = t.O[i], t.C[i], t.H[i], t.L[i], t.C[i - 1]  # noqa: E741
    if not ge(abs(c - o), pc * 0.04) or c == o:
        return 0
    reach = (h - l) * 0.25
    return 1 if c > o and ge(reach, h - c) else -1 if c < o and ge(reach, c - l) else 0


rule("k_long", 2)(lambda t, i: side(_long(t, i)))


@rule("k_engulf", 2)
def _k_engulf(t: Series, i: int) -> int:
    o, c, po, pc = t.O[i], t.C[i], t.O[i - 1], t.C[i - 1]
    up = gt(po, pc) and gt(c, o) and ge(pc, o) and ge(c, po) and (gt(pc, o) or gt(c, po))
    return pair(up, gt(pc, po) and gt(o, c) and ge(o, pc) and ge(po, c) and (gt(o, pc) or gt(po, c)))


@rule("k_gap", 2)
def _k_gap(t: Series, i: int) -> int:
    return pair(gt(t.L[i], t.H[i - 1]), gt(t.L[i - 1], t.H[i]))


@rule("k_gap_hold", 6)
def _k_gap_hold(t: Series, i: int) -> int:
    """最近 5 根裡有一根跳空，之後（含那根）到今天的最低都還在缺口下緣上面；有一次碰到就算補了。"""
    hi, lo, up, down = -math.inf, math.inf, False, False
    for j in range(i, i - 5, -1):
        lo, hi = min(lo, t.L[j]), max(hi, t.H[j])
        up, down = up or gt(lo, t.H[j - 1]), down or gt(t.L[j - 1], hi)
    return pair(up, down)


@rule("k_shadow", 2)
def _k_shadow(t: Series, i: int) -> int:
    o, c, pc = t.O[i], t.C[i], t.C[i - 1]
    body, top, bottom = abs(c - o), t.H[i] - max(o, c), min(o, c) - t.L[i]
    return pair(ge(bottom, body * 2) and ge(bottom, pc * 0.02) and ge(bottom / 2, top), ge(top, body * 2) and ge(top, pc * 0.02) and ge(top / 2, bottom))


@rule("k_doji", 2)
def _k_doji(t: Series, i: int) -> int:
    pc = t.C[i - 1]
    return both(ge(pc * 0.005, abs(t.C[i] - t.O[i])) and ge(t.H[i] - t.L[i], pc * 0.015))


@rule("k_three", 3)
def _k_three(t: Series, i: int) -> int:
    O, C, days = t.O, t.C, range(i - 2, i + 1)
    return pair(all(gt(C[j], O[j]) for j in days) and gt(C[i], C[i - 1]) and gt(C[i - 1], C[i - 2]),
                all(gt(O[j], C[j]) for j in days) and gt(C[i - 1], C[i]) and gt(C[i - 2], C[i - 1]))


@rule("k_star", 4)
def _k_star(t: Series, i: int) -> int:
    """前天長黑；昨天實體不到前天的三分之一，而且實體中間不高於前天收盤；今天紅 K 收過前天實體一半。夜星反過來。"""
    s = -_long(t, i - 2)
    if not s:
        return 0
    o2, c2, o1, c1, o, c = t.O[i - 2], t.C[i - 2], t.O[i - 1], t.C[i - 1], t.O[i], t.C[i]
    small, mid = ge(abs(o2 - c2) / 3, abs(c1 - o1)), (o1 + c1) / 2
    if s > 0:
        return pair(small and ge(c2, mid) and gt(c, o) and gt(c, (o2 + c2) / 2), False)
    return pair(False, small and ge(mid, c2) and gt(o, c) and gt((o2 + c2) / 2, c))


@rule("k_pierce", 3)
def _k_pierce(t: Series, i: int) -> int:
    """昨天黑 K（實體 ≥ 前收 2%）；今天開在昨收下面、收過昨天實體一半、還沒收過昨天開盤（收過去就是吞噬）。烏雲罩頂反過來。"""
    o1, c1, o, c = t.O[i - 1], t.C[i - 1], t.O[i], t.C[i]
    if not ge(abs(c1 - o1), t.C[i - 2] * 0.02):
        return 0
    mid = (o1 + c1) / 2
    return pair(gt(o1, c1) and gt(c1, o) and gt(c, mid) and gt(o1, c), gt(c1, o1) and gt(o, c1) and gt(mid, c) and gt(c, o1))


@rule("k_inside", 2)
def _k_inside(t: Series, i: int) -> int:
    return both(gt(t.H[i - 1], t.H[i]) and gt(t.L[i], t.L[i - 1]))


@rule("k_rev", 2)
def _k_rev(t: Series, i: int) -> int:
    o, c, pc = t.O[i], t.C[i], t.C[i - 1]
    return pair(gt(pc, o) and gt(c, pc), gt(o, pc) and gt(pc, c))


@rule("near240", 240)
def _near240(t: Series, i: int) -> int:
    return pair(ge(t.C[i], max(t.H[i - 239:i + 1]) * 0.95), ge(min(t.L[i - 239:i + 1]) * 1.05, t.C[i]))


# 指標

@rule("kd_x", 10)
def _kd_x(t: Series, i: int) -> int:
    k, d = t.kd()
    return _cross(k[i - 1], d[i - 1], k[i], d[i])


@rule("kd_lowx", 10)
def _kd_lowx(t: Series, i: int) -> int:
    k, x = t.kd()[0][i], _kd_x(t, i)
    return pair(x == 1 and gt(30, k), x == 2 and gt(k, 70))


@rule("kd_hot", 11)
def _kd_hot(t: Series, i: int) -> int:
    k = t.kd()[0][i - 2:i + 1]
    return pair(gt(min(k), 80), gt(20, max(k)))


@rule("rsi_x", 14)
def _rsi_x(t: Series, i: int) -> int:
    a, b = t.rsi(6), t.rsi(12)
    return _cross(a[i - 1], b[i - 1], a[i], b[i])


@rule("rsi_50", 16)
def _rsi_50(t: Series, i: int) -> int:
    r = t.rsi(14)
    return _cross(r[i - 1], 50, r[i], 50)


@rule("rsi_hot", 15)
def _rsi_hot(t: Series, i: int) -> int:
    r = t.rsi(14)[i]
    return pair(ge(r, 70), ge(30, r))


@rule("macd_bar", 35)
def _macd_bar(t: Series, i: int) -> int:
    h = t.macd()[1]
    return _cross_zero(h[i - 1], h[i], t.C[i])


@rule("macd_x", 35)
def _macd_x(t: Series, i: int) -> int:
    """0 軸上的黃金交叉：柱由負翻正、而且 DIF 在 0 上面；空方＝0 軸下的死亡交叉。"""
    x, dif, e = _macd_bar(t, i), t.macd()[0][i], EPS * t.C[i]
    return pair(x == 1 and dif > e, x == 2 and dif < -e)


@rule("macd_zero", 35)
def _macd_zero(t: Series, i: int) -> int:
    d = t.macd()[0]
    return _cross_zero(d[i - 1], d[i], t.C[i])


@rule("dmi_x", 16)
def _dmi_x(t: Series, i: int) -> int:
    d = t.dmi(14)[0]
    return _cross_zero(d[i - 1], d[i], 1)


@rule("dmi_trend", 29)
def _dmi_trend(t: Series, i: int) -> int:
    d, a = t.dmi(14)
    ok = ge(a[i], 25) and gt(a[i], a[i - 1])
    return pair(ok and d[i] > EPS, ok and d[i] < -EPS)


@rule("bb_out", 20)
def _bb_out(t: Series, i: int) -> int:
    m, s, c = t.ma(20, i), 2 * t.sd(20, i), t.C[i]
    return pair(ge(c, m + s), ge(m - s, c)) if s > EPS * m else 0        # 20 根收盤都一樣：上下軌黏在一起，不算


rule("bb_squeeze", 19 + SQUEEZE_DAYS)(lambda t, i: both(t.squeezed(i)))


@rule("bb_go", 20 + SQUEEZE_DAYS)
def _bb_go(t: Series, i: int) -> int:
    m, s, c = t.ma(20, i), 2 * t.sd(20, i), t.C[i]
    out = pair(gt(c, m + s), gt(m - s, c))
    return out if out and t.squeezed(i - 1) else 0


rule("bl_open", 21)(lambda t, i: side(t.bands_open((20,), i)))
rule("bl3_open", 241)(lambda t, i: side(t.bands_open((20, 60, 240), i)))


def _bl3_age(t: Series, i: int, most: int) -> int:
    """三布林開花已經連續幾根（正＝多方、負＝空方），數到 most 根為止；今天沒有＝0。"""
    s = t.bands_open((20, 60, 240), i)
    age = 1
    while s and age < most and t.bands_open((20, 60, 240), i - age) == s:
        age += 1
    return s * age


rule("bl3_new", 242)(lambda t, i: side({1: 1, -1: -1}.get(_bl3_age(t, i, 2), 0)))


@rule("bl3_new3", 244)
def _bl3_new3(t: Series, i: int) -> int:
    age = _bl3_age(t, i, 4)
    return side(age) if abs(age) <= 3 else 0


rule("fox", 102)(lambda t, i: side(t.fox(i)))


@rule("fox_new", 103)
def _fox_new(t: Series, i: int) -> int:
    s = t.fox(i)
    return side(s) if s and t.fox(i - 1) != s else 0


rule("fox_bl", 102)(lambda t, i: side(t.fox(i)) & side(t.bands_open((20,), i)))
rule("fox_or_bl", 21)(lambda t, i: side(t.fox(i)) | side(t.bands_open((20,), i)))


# 天燈

@rule("lamp_first", 56)
def _lamp_first(t: Series, i: int) -> int:
    s = t.lamp(i)
    return side(s["n"]) if lamp4.is_first(s) else 0


rule("lamp4", 56)(lambda t, i: side(t.lamp(i)["n"]) if abs(t.lamp(i)["n"]) == FULL else 0)
rule("lamp4_run", 59)(lambda t, i: side(t.lamp(i)["n"]) if t.lamp(i)["run"] >= 4 else 0)
rule("lamp4_dense", 58)(lambda t, i: pair(t.lamp(i)["c5"].count(FULL) >= 3, t.lamp(i)["c5"].count(-FULL) >= 3))
rule("lamp_stair", 56)(lambda t, i: side(t.stair(i)))


# 萬紫千紅

@rule("pw_on", 2)
def _pw_on(t: Series, i: int) -> int:
    p = t.power()[i]
    return pair(p > 0, p < 0)


@rule("pw_turn", 3)
def _pw_turn(t: Series, i: int) -> int:
    a, b = t.power()[i - 1:i + 1]
    return pair(a < 0 < b, a > 0 > b)


@rule("pw_run3", 4)
def _pw_run3(t: Series, i: int) -> int:
    p = t.power()[i - 2:i + 1]
    return pair(min(p) > 0, max(p) < 0)


rule("pw_burst", 11)(lambda t, i: side(t.burst(i)))
rule("pw_hi40", 41)(lambda t, i: side(t.ring(i)))


@rule("pw_rsi24", 25)
def _pw_rsi24(t: Series, i: int) -> int:
    r = t.rsi(24)[i]
    return pair(r >= 65, r <= 25)          # 個股過冷的門檻是 25（指數才是 35）


# 量

rule("v_boom", 21)(lambda t, i: side(t.boom(i)))
rule("v_boom2", 22)(lambda t, i: side(t.boom(i)) & side(t.boom(i - 1)))


@rule("v_flip", 22)
def _v_flip(t: Series, i: int) -> int:
    s = t.boom(i)
    if not s:
        return 0
    before = next((b for b in (t.boom(j) for j in range(i - 1, max(i - FLIP_LOOKBACK, 0) - 1, -1)) if b), 0)
    return side(s) if before == -s else 0


@rule("v_flip2", 23)
def _v_flip2(t: Series, i: int) -> int:
    """從今天往回找：一連串同一邊的爆量（2 次以上、最早那次在最近 10 根裡），再往前 60 根內緊接著是另一邊的爆量。"""
    s, count, first = 0, 0, i
    for j in range(i, -1, -1):
        b = t.boom(j)
        if b and b == -s:
            return side(s) if count >= 2 and first - j <= FLIP_LOOKBACK else 0
        if b:
            s, count, first = b, count + 1, j
        if (s and first <= i - FLIP_RECENT) or (not s and j <= i - FLIP_RECENT) or first - j > FLIP_LOOKBACK:
            return 0
    return 0


@rule("sup_turn", 57)
def _sup_turn(t: Series, i: int) -> int:
    s = t.stair(i)
    if not s or t.stair(i - 1) == s:
        return 0
    return side(s) if (gt(t.C[i], t.ma(20, i)) if s > 0 else gt(t.ma(20, i), t.C[i])) else 0


NEED = {key: need for key, need, _fn in RULES}


def evaluate(t: Series, i: int) -> list[int | None]:
    """第 i 根每一條的結果，順序跟 RULES 一樣。"""
    have = i + 1
    return [fn(t, i) if have >= need else None for _key, need, fn in RULES]
