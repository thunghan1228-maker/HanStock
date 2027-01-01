"""選股頁條件分頁：一檔 K 棒（日線、週線、月線都可以）→ 每一條技術條件在某一根成不成立（2026-12-27）。

只有規則，不碰資料庫、不看時間；全市場怎麼跑、怎麼存在 pick_conds.py，籌碼那幾條在 pick_cond_chips.py。
  - 每一條都有多空兩邊，規則反過來；回傳用兩個位元記：1＝多方成立、2＝空方成立、3＝兩邊都放（不分多空的）、0＝都沒有。
  - 前面的 K 棒不夠算＝None（need 那個數字），不是「不成立」。
  - 價格用還原價。還原價是乘出來的小數，相差不到十億分之一當成一樣（EPS），「站上」「大於」不會被小數尾巴騙到。
  - 天燈那五條直接用 lamp4.py 的函式；九尾狐、大龍門、萬紫千紅照網頁 client_body.html 的 subpFoxCalc、kitGateCalc、chartKitCompute 翻過來（tests 裡有拿 JS 算好的答案）。
  - 均線分頁換參數用的原料（ma_row）也在這裡算：每檔一列數字，網頁自己照下拉選的天數比大小。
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
BOOM_LENS, BOOM_TIMES = (5, 10, 20), 2      # 爆量：看 5、10、20 根的指數均線和均量；量是前一根的幾倍
BUY_LENS = (5, 21)                 # 前 4 天燈起買點看這兩組（幾根的最高、最低）
SUP_LEN, GOD_LEN = 21, 5           # 壓力轉支撐看 21 根那一組、5 財神看 5 根那一組
VOL_TIMES = (("1", 1), ("15", 1.5), ("2", 2), ("3", 3), ("5", 5))      # 量比（量 ÷ 前 20 根平均，不含這一根）大於幾倍
DRY_PART = 0.5                     # 量縮：量不到前 20 根平均的一半
GATE_LENS, GATE_TIMES, GATE_EMA = (50, 120, 240), 1.5, 5      # 大龍門，跟網頁的 KIT_GATE 一樣
OPEN_TIMES = 3                     # 黃布林、三布林：看 3 倍標準差的上下軌有沒有張開
CLOUD = (9, 26, 52)                # 一目均衡表：轉換線、樞紐線、第二條雲帶
DUAL_LENS = (20, 50)               # 均線雙助漲：月線、季線各用幾根
QUAD_BITS = ("黃布林", "九尾狐", "二線貼合", "均線雙助漲")      # 乖離／均線四項，依序是 1、2、4、8
ROW_EMAS, ROW_BANDS = (5, 10, 20, 50, 60, 120, 240), (20, 50, 60, 120, 240)


def gt(a: float, b: float) -> bool:
    return a - b > EPS * abs(b)


def ge(a: float, b: float) -> bool:
    return a - b >= -EPS * abs(b)


def same(a: float, b: float) -> bool:
    return ge(a, b) and ge(b, a)


def both(ok: bool) -> int:
    return 3 if ok else 0


def pair(up: bool, down: bool) -> int:
    return (1 if up else 0) | (2 if down else 0)


def side(s: int) -> int:
    return 1 if s > 0 else 2 if s < 0 else 0


def _streak(ok: Callable[[int], bool], i: int) -> int:
    """從第 i 根往回數，連續幾根成立。"""
    n = 0
    while i - n >= 0 and ok(i - n):
        n += 1
    return n


class Series:
    """一檔的 K 棒（舊到新）。指標都是「只看前面」的，第 i 根的值不會被後面的 K 棒影響，所以前一天、前兩天直接看前面那一根就好；用到才算、算過就記著。"""

    __slots__ = ("O", "H", "L", "C", "V", "n", "_memo", "_longer", "_skip")

    def __init__(self, o: Sequence[float], h: Sequence[float], l: Sequence[float], c: Sequence[float], v: Sequence[float]) -> None:  # noqa: E741
        self.O, self.C = list(o), list(c)
        self.H = [max(a, b, x) for a, b, x in zip(h, self.O, self.C)]      # 跟網頁一樣：最高、最低至少包住開盤和收盤
        self.L = [min(a, b, x) for a, b, x in zip(l, self.O, self.C)]
        self.V = [x if x and x > 0 else 0 for x in v]
        self.n = len(self.C)
        self._memo: dict[Any, Any] = {}
        self._longer: Series | None = None      # 從哪一段切下來的（沒切過＝None；不要放自己，不然自己指著自己，要等 GC 才收得掉）
        self._skip = 0

    @classmethod
    def of(cls, bars: Sequence[dict[str, Any]]) -> "Series":
        return cls([b["open"] for b in bars], [b["high"] for b in bars], [b["low"] for b in bars], [b["close"] for b in bars], [b["volume"] for b in bars])

    def tail(self, size: int) -> "Series":
        """只留最近 size 根。九尾狐的 ADX 要從資料最前面開始累加（起頭不一樣，要兩三百根以後才會一樣），照舊用整段的。"""
        cut = self.n - size
        if cut <= 0:
            return self
        out = Series(self.O[cut:], self.H[cut:], self.L[cut:], self.C[cut:], self.V[cut:])
        out._longer, out._skip = self, cut
        return out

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

    def ema(self, n: int) -> list[float]:
        """n 根指數均線（從第一根收盤開始），跟網頁 kitGateCalc 裡的寫法一樣。"""
        a = 2 / (n + 1)
        return self._once(("ema", n), lambda: list(accumulate(self.C, lambda e, c: e + (c - e) * a)))

    def widening(self, n: int, i: int, times: float = 2) -> bool:
        """n 根布林（times 倍標準差）張開：上軌比前一根高，而且下軌比前一根低。"""
        m, p, s, q = self.ma(n, i), self.ma(n, i - 1), times * self.sd(n, i), times * self.sd(n, i - 1)
        return gt(m + s, p + q) and gt(p - q, m - s)

    def beyond(self, x: float, n: int, times: float, i: int) -> int:
        """x 在 n 根布林 times 倍標準差的上軌上面（含剛好）＝1、下軌下面＝−1、中間＝0；收盤都一樣、上下軌黏在一起＝0。"""
        m, s = self.ma(n, i), times * self.sd(n, i)
        return 0 if s <= EPS * m else 1 if ge(x, m + s) else -1 if ge(m - s, x) else 0

    def bands_open(self, i: int) -> int:
        """20 根布林張開：收盤在中軌上＝1、在下面＝−1、其他＝0。"""
        c, m = self.C[i], self.ma(20, i)
        s = 1 if gt(c, m) else -1 if gt(m, c) else 0
        return s if s and self.widening(20, i) else 0

    def yellow(self, i: int) -> int:
        """黃布林：3 根指數均線在 50 根布林 2 倍標準差的外面，而且 50 根的通道張開。"""
        return self._mark("yellow", i, lambda: self.beyond(self.ema(3)[i], 50, 2, i) if self.widening(50, i, OPEN_TIMES) else 0)

    def three(self, i: int) -> int:
        """三布林：黃布林成立，而且 120 根、240 根的通道也都張開。"""
        return self._mark("three", i, lambda: self.yellow(i) if self.yellow(i) and all(self.widening(n, i, OPEN_TIMES) for n in (120, 240)) else 0)

    def rising(self, i: int) -> int:
        """均線雙助漲：月線（20 根）、季線（50 根）的「指數均線減簡單均線」都比前一根大（兩個一起往上張開）。都比前一根小＝雙助跌。"""
        def opening(n: int) -> int:
            e, gap = self.ema(n), EPS * abs(self.C[i])
            d = (e[i] - self.ma(n, i)) - (e[i - 1] - self.ma(n, i - 1))
            return 1 if d > gap else -1 if d < -gap else 0

        def build() -> int:
            s = opening(DUAL_LENS[0])
            return s if s and s == opening(DUAL_LENS[1]) else 0
        return self._mark("rising", i, build)

    def _mark(self, name: str, i: int, build: Callable[[], int]) -> int:
        return self._once((name, i), build)

    def gate(self) -> list[int]:
        """每一根的大龍門（多方 1、空方 −1）：照網頁 kitGateCalc 一步一步翻（先減掉第一根收盤再加總，連小數尾巴都一樣）。
        5 根指數均線和收盤在 50 根布林 1.5 倍標準差外面，收盤也在 120、240 根的 1.5 倍外面；前面不滿 240 根＝0。"""
        def build() -> list[int]:
            C, out, first = self.C, [0] * self.n, GATE_LENS[-1] - 1
            if self.n <= first:
                return out
            base, short, bands = C[0], self.ema(GATE_EMA), []
            for n in GATE_LENS:
                a = b = 0.0
                band = []
                for i, c in enumerate(C):
                    x = c - base
                    a += x
                    b += x * x
                    if i >= n:
                        o = C[i - n] - base
                        a -= o
                        b -= o * o
                    if i >= first:
                        m = a / n
                        s = GATE_TIMES * math.sqrt(max(0.0, b / n - m * m))
                        band.append((base + m + s, base + m - s))
                bands.append(band)
            for i, rows in enumerate(zip(*bands), first):
                c, e, (top, bottom) = C[i], short[i], rows[0]
                if top > bottom:
                    out[i] = 1 if e >= top and all(c >= r[0] for r in rows) else -1 if e <= bottom and all(c <= r[1] for r in rows) else 0
            return out
        return self._once("gate", build)

    # -------------------------------------------------------------- 一目均衡表

    def mid(self, n: int, i: int) -> float:
        """最近 n 根的（最高＋最低）÷ 2：9＝轉換線、26＝樞紐線、52＝第二條雲帶（不往前移）。"""
        return self._once(("mid", n, i), lambda: (max(self.H[i - n + 1:i + 1]) + min(self.L[i - n + 1:i + 1])) / 2)

    def cloud(self, i: int) -> int:
        """2 雲帶一起往上彎＝1、一起往下彎＝−1：第一條＝（轉換線＋樞紐線）÷ 2，第二條＝52 根中間值，都跟前一根比。"""
        def build() -> int:
            t, k, b = CLOUD
            now, before = [(self.mid(t, j) + self.mid(k, j), self.mid(b, j)) for j in (i, i - 1)]
            return 1 if all(map(gt, now, before)) else -1 if all(map(gt, before, now)) else 0
        return self._mark("cloud", i, build)

    def touch(self, i: int) -> int:
        """二線貼合：2 雲帶一起彎，而且樞紐線貼在 52 根中間值上、或轉換線貼在樞紐線上（一樣高）。"""
        return self.cloud(i) if self.stuck(i) else 0

    def stuck(self, i: int) -> bool:
        """樞紐線貼在 52 根中間值上，或轉換線貼在樞紐線上（一樣高）；不看往哪邊彎。"""
        t, k, b = (self.mid(n, i) for n in CLOUD)
        return same(k, b) or same(t, k)

    def touch_loose(self, i: int) -> int:
        """K 線圖標題列的「二線貼合」：跟 touch 一樣，只是 2 雲帶有一條往這一邊動、另一條沒往反方向就算（網頁 kitMaRules 的 glue）。"""
        if not self.stuck(i):
            return 0
        t, k, b = CLOUD
        now, before = [(self.mid(t, j) + self.mid(k, j), self.mid(b, j)) for j in (i, i - 1)]
        up, down = any(map(gt, now, before)), any(map(gt, before, now))
        return up - down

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
        if self._longer is not None:
            return self._longer.fox(i + self._skip)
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
        return self._once(("lamp", i), lambda: lamp4._tail(self.lights()[:i + 1]))

    def lights(self) -> list[int]:
        """每一根亮幾盞（＋天燈、−地燈）。"""
        return self._once("lights", lambda: [lamp4._count(x) for x in self.reach()])

    def first_four(self, i: int) -> int:
        """首次 4 天燈＝1、首次 4 地燈＝−1。"""
        s = self.lamp(i)
        return (1 if s["n"] > 0 else -1) if lamp4.is_first(s) else 0

    def lit_run(self, i: int) -> int:
        """到第 i 根為止連續幾根都亮同一邊的燈（正＝天燈、負＝地燈，幾盞都算）；翻到這一邊的那一根（上一次亮的是另一邊、或前面都沒亮過）不算。"""
        cnt = self.lights()
        s = 1 if cnt[i] > 0 else -1 if cnt[i] < 0 else 0
        if not s:
            return 0
        j = i
        while j >= 0 and cnt[j] * s > 0:
            j -= 1
        before = next((x for x in reversed(cnt[:j + 1]) if x), 0)
        return s * (i - j - (before * s <= 0))

    def sides(self, i: int) -> list[int]:
        """四樓梯的四組（13／21／34／55）各在哪一邊：最近一次亮的是天燈＝1、地燈＝−1、還沒亮過＝0。"""
        return self._once(("sides", i), lambda: [self.side_of(w, i) for w in lamp4.WINDOWS])

    def side_of(self, w: int, i: int) -> int:
        """w 根那一組在哪一邊：最近一次收盤站上前 w 根最高＝1、跌破前 w 根最低＝−1、都還沒有過＝0。"""
        lengths = self.reach()
        last = next((x for x in (lengths[j] for j in range(i, -1, -1)) if x >= w or -x >= w), 0)
        return 1 if last > 0 else -1 if last < 0 else 0

    def buy_point(self, i: int) -> int:
        """4 天燈還沒來之前的起買點：5 根或 21 根那一組這一根剛由空翻多，而且上一次出現的 4 盞是地燈。起賣點反過來（−1）。"""
        s = next((b for a, b in ((self.side_of(w, i - 1), self.side_of(w, i)) for w in BUY_LENS) if a == -b and b), 0)
        cnt = self.lights()
        return s if s and next((x for x in (cnt[j] for j in range(i, -1, -1)) if abs(x) == FULL), 0) == -s * FULL else 0

    def climbed(self, i: int) -> int:
        """這一根有幾組剛翻過來（正＝剛上樓梯、負＝剛下樓梯）；同一根不會有上有下。"""
        return sum(a for a, b in zip(self.sides(i), self.sides(i - 1)) if a != b)

    def mixed(self, i: int) -> int:
        """多空混合（偏多）＝1：13 那一組在多方，其他至少一組也在多方、至少一組在空方，而且這一根沒有地燈；偏空＝−1。"""
        sides = self.sides(i)
        s = sides[0]
        return s if s and s in sides[1:] and -s in sides and self.lights()[i] * s >= 0 else 0

    def stair(self, i: int) -> int:
        """四樓梯：13／21／34／55 四組最近一次亮的都是天燈＝1、都是地燈＝−1、其他＝0。"""
        total = sum(self.sides(i))
        return 1 if total == FULL else -1 if total == -FULL else 0

    def leaning(self, i: int) -> int:
        """四樓梯偏哪一邊：13 那一組在那一邊，其他三組至少也有一組（四組同一邊、混合偏那一邊都算）。"""
        first, *rest = self.sides(i)
        return first if first in rest else 0

    def dual(self, i: int) -> int:
        """雙助漲（K 線圖九尾狐副圖最下面的箭頭）：均線雙助漲，而且四樓梯也偏多（四組都多方、或混合偏多）；雙助跌反過來。跟網頁 kitMaRules 的 dual2 同一條。"""
        s = self.rising(i)
        return s if s and self.leaning(i) == s else 0

    def dual_short(self, i: int) -> int:
        """根數不夠算 50 根那一條時用的雙助漲：只看 20 根的「指數均線減簡單均線」這一根比前一根大，而且四樓梯偏多（還沒出現過訊號的那幾組不算）；雙助跌反過來。"""
        n = DUAL_LENS[0]
        now, last = (self.ema(n)[j] - self.ma(n, j) for j in (i, i - 1))
        gap = EPS * abs(self.C[i])
        s = 1 if now - last > gap else -1 if last - now > gap else 0
        return s if s and self.leaning(i) == s else 0

    def dual_far(self, i: int) -> int:
        """雙助漲，而且月線、季線的「指數均線減簡單均線」都是正的；雙助跌＝都是負的。"""
        s, gap = self.dual(i), EPS * abs(self.C[i])
        return s if s and all((self.ema(n)[i] - self.ma(n, i)) * s > gap for n in DUAL_LENS) else 0

    def stepped(self, w: int, i: int) -> int:
        """w 根那一組剛翻到哪一邊：這一根和前一根不一樣才算（前面都還沒亮過的也算）。"""
        s = self.side_of(w, i)
        return s if s and i and self.side_of(w, i - 1) != s else 0

    # -------------------------------------------------------------- 平均K線（Heikin-Ashi）

    def avg_bars(self) -> tuple[list[float], list[float], list[float], list[float]]:
        """平均K線的 (開, 高, 低, 收)，跟網頁 K 線圖的「平均K」一樣：收＝(開＋高＋低＋收)÷4，開＝前一根平均K（開＋收）÷2，
        第一根的開＝(開＋收)÷2，高低要包住平均的開和收。"""
        def build() -> tuple[list[float], list[float], list[float], list[float]]:
            O, H, L, C = [], [], [], []
            for o, h, l, c in zip(self.O, self.H, self.L, self.C):  # noqa: E741
                close = (o + h + l + c) / 4
                start = (O[-1] + C[-1]) / 2 if O else (o + c) / 2
                O.append(start)
                C.append(close)
                H.append(max(h, start, close))
                L.append(min(l, start, close))
            return O, H, L, C
        return self._once("avg_bars", build)

    def tone(self, i: int) -> int:
        """平均K線的顏色：紅 1、綠 −1、開收一樣 0。"""
        O, _H, _L, C = self.avg_bars()
        return 1 if gt(C[i], O[i]) else -1 if gt(O[i], C[i]) else 0

    def tone_run(self, i: int) -> int:
        """平均K線到第 i 根連續幾根同色（紅＋、綠−；開收一樣＝0）。"""
        s = self.tone(i)
        return s * _streak(lambda j: self.tone(j) == s, i) if s else 0

    def tone_before(self, i: int) -> int:
        """今天剛翻色時，前面連續幾根不是今天這個顏色；今天不是剛翻＝0。"""
        s = self.tone(i)
        return _streak(lambda j: self.tone(j) != s, i - 1) if s and i and self.tone(i - 1) != s else 0

    # -------------------------------------------------------------- 寶塔線

    def towers(self) -> list[int]:
        """每一根寶塔線的顏色（紅 1、綠 −1）：收盤站上前 20 根收盤的最高翻紅、跌破前 20 根收盤的最低翻綠，沒翻就跟前一根一樣（跟網頁副圖「K線對照（寶塔線 20）」同一條）。"""
        def build() -> list[int]:
            C, out = self.C, [1 if self.C[0] >= self.O[0] else -1] if self.n else []
            for i in range(1, self.n):
                w, s = C[max(0, i - TOWER_DAYS):i], out[-1]
                out.append(-1 if s > 0 and gt(min(w), C[i]) else 1 if s < 0 and gt(C[i], max(w)) else s)
            return out
        return self._once("towers", build)

    def tower_run(self, i: int) -> int:
        """寶塔線到第 i 根連續幾根同色（紅＋、綠−）。"""
        T = self.towers()
        return T[i] * _streak(lambda j: T[j] == T[i], i)

    def three_kinds(self, i: int) -> int:
        """傳統K線、平均K線、寶塔線三種都是紅的＝1、都是綠的＝−1（傳統K線開收一樣的不算）。"""
        s = self.towers()[i]
        return s if self.tone(i) == s and (gt(self.C[i], self.O[i]) if s > 0 else gt(self.O[i], self.C[i])) else 0

    def climb(self, i: int) -> int:
        """收盤連續幾根比前一根高（＋）、低（−）；跟前一根一樣＝0。"""
        C = self.C
        if not i or same(C[i], C[i - 1]):
            return 0
        if C[i] > C[i - 1]:
            return _streak(lambda j: j > 0 and gt(C[j], C[j - 1]), i)
        return -_streak(lambda j: j > 0 and gt(C[j - 1], C[j]), i)

    def body(self, i: int) -> float:
        return abs(self.C[i] - self.O[i])

    def red(self, i: int) -> bool:
        """紅K：收盤比開盤高；開收一樣的，收盤比前一根高才算（一開盤就漲停鎖住的那種）。"""
        return gt(self.C[i], self.O[i]) or (i > 0 and same(self.C[i], self.O[i]) and gt(self.C[i], self.C[i - 1]))

    def black(self, i: int) -> bool:
        """黑K：收盤比開盤低。開收一樣又沒漲的不算黑也不算紅。"""
        return gt(self.O[i], self.C[i])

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
        """爆量：紅K，而且 5 > 10 > 20 根指數均線排好，再加量放大＝1；黑K、5 < 10 < 20＝−1。前面不滿 20 根＝0。
        量放大（三選一）：是前一根的 2 倍以上；從均量下面（含剛好）穿到上面，5、10、20 根均量任一條都算；同時大於 5、10、20 根均量。均量都含當根。"""
        def build() -> int:
            v, before = self.V[i], self.V[i - 1]
            s = 1 if gt(self.C[i], self.O[i]) else -1 if gt(self.O[i], self.C[i]) else 0
            if not s or not v:
                return 0
            a, b, c = (self.ema(n)[i] for n in BOOM_LENS)
            if not (gt(a, b) and gt(b, c) if s > 0 else gt(b, a) and gt(c, b)):
                return 0
            over = [gt(v, self.vol_avg(n, i)) for n in BOOM_LENS]
            crossed = any(up and ge(self.vol_avg(n, i - 1), before) for up, n in zip(over, BOOM_LENS))
            return s if all(over) or crossed or ge(v, before * BOOM_TIMES) else 0
        return self._mark("boom", i, build) if i >= BOOM_LENS[-1] else 0

    def boom_turn(self, i: int) -> int:
        """空轉多爆量＝1：這一根多方爆量，往前找到的上一次爆量（不限隔幾根）是空方的；多轉空＝−1。"""
        s = self.boom(i)
        before = next((b for b in (self.boom(j) for j in range(i - 1, -1, -1)) if b), 0) if s else 0
        return s if before == -s else 0

    def vol_ratio(self, i: int) -> float:
        """量比：這一根的量 ÷ 前 20 根的平均（不含這一根），四捨五入到小數兩位：跟名單上「均量比」那一欄（band_board.py）同一個數字。前 20 根都沒有量＝0。"""
        avg = self.vol_avg(20, i - 1)
        return round(self.V[i] / avg, 2) if avg > 0 else 0.0


# ------------------------------------------------------------------ 規則表

Rule = Callable[[Series, int], int]
RULES: list[tuple[str, int, Rule]] = []        # (名字, 至少要幾根, 怎麼算)
TECH_PREFIXES = ("ma_", "bias", "k_", "k3_", "tw_", "hi", "near240", "up3", "up5", "limit", "kd_", "rsi_", "macd_", "dmi_", "bb_", "bl", "yb_", "yy_", "fish_", "gate_", "fox",
                 "cloud2_", "conv_", "lamp", "purple", "stair4_", "quad", "pw_",
                 "v_", "near20_", "near_top", "up2", "up4", "dual", "god5_")


def rule(key: str, need: int) -> Callable[[Rule], Rule]:
    def add(fn: Rule) -> Rule:
        RULES.append((key, need, fn))
        return fn
    return add


def on_long_tf(key: str) -> bool:
    """週線、月線也有的：均線、K線、指標、天燈、大龍門、一目、萬紫千紅（網頁那幾頁有日／週／月可以切）。"""
    return key.startswith(TECH_PREFIXES)


def _cross(a0: float, b0: float, a1: float, b1: float) -> int:
    """前一根 a0、b0，這一根 a1、b1：a 從下面（含一樣）穿到上面＝多方，反過來＝空方。"""
    return pair(ge(b0, a0) and gt(a1, b1), ge(a0, b0) and gt(b1, a1))


def _cross_zero(x0: float, x1: float, scale: float) -> int:
    e = EPS * scale
    return pair(x0 <= e and x1 > e, x0 >= -e and x1 < -e)


State = Callable[[int], int]          # 第幾根 → 多方 1、空方 −1、都不是 0


def _new(state: State, i: int) -> int:
    """剛剛：這一根成立、前一根不是（同一邊的）。"""
    s = state(i)
    return side(s) if s and state(i - 1) != s else 0


def _age(state: State, i: int, most: int) -> int:
    """到這一根連續成立幾根（正＝多方、負＝空方），數到 most 根為止；這一根沒有＝0。"""
    s, age = state(i), 1
    while s and age < most and state(i - age) == s:
        age += 1
    return s * age


def _new3(state: State, i: int) -> int:
    """剛剛（3 根內）：還成立著，而且是最近 3 根（含這根）裡才開始的。"""
    age = _age(state, i, 4)
    return side(age) if abs(age) <= 3 else 0


def _gone(state: State, i: int, span: int) -> int:
    """剛剛消失：最近 span 根裡有一根，前一根還在、那一根不在了，到這一根也沒有再出現。空方的消失＝多方這邊的條件，多方的消失＝空方那邊的。"""
    def left(s: int) -> bool:
        return state(i) != s and any(state(j - 1) == s != state(j) for j in range(i - span + 1, i + 1))
    return pair(left(-1), left(1))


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
    for n in (2, 3, 4, 5):
        rule(f"up{n}", n + 1)(lambda t, i, n=n: pair(all(gt(t.C[j], t.C[j - 1]) for j in range(i - n + 1, i + 1)),
                                                      all(gt(t.C[j - 1], t.C[j]) for j in range(i - n + 1, i + 1))))
    for n in (5, 10, 20, 60):           # 均量含今天
        rule(f"v_ma{n}", n)(lambda t, i, n=n: both(gt(t.V[i], t.vol_avg(n, i))))
    for name, times in VOL_TIMES:
        rule(f"v_x{name}", 21)(lambda t, i, times=times: both(gt(t.vol_ratio(i), times)))
    for n in (1, 3, 5):                 # 離月線 n% 內：多方在月線上面、空方在下面（剛好在月線上＝兩邊都算）
        rule(f"near20_{n}", 20)(lambda t, i, n=n: pair(ge(t.C[i], t.ma(20, i)) and ge(t.ma(20, i) * (1 + n / 100), t.C[i]),
                                                       ge(t.ma(20, i), t.C[i]) and ge(t.C[i], t.ma(20, i) * (1 - n / 100))))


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


# K線分頁「傳統K線」那一排（紅K、黑K 照 Series.red、Series.black；跟上面的長紅、吞噬、紅三兵是另外一套定義，名字分開）

BIG_PCT, EAT_PCT, EAT_BODY, LOW_DAYS = 0.05, 0.02, 0.5, 20


@rule("k_big5", 2)
def _k_big5(t: Series, i: int) -> int:
    """長紅（漲 5% 以上）：比前一根收盤漲 5% 以上，收盤不低於開盤。"""
    o, c, pc = t.O[i], t.C[i], t.C[i - 1]
    return pair(ge(c, pc * (1 + BIG_PCT)) and ge(c, o), ge(pc * (1 - BIG_PCT), c) and ge(o, c))


@rule("k_top", 2)
def _k_top(t: Series, i: int) -> int:
    """紅K收最高：收盤就是當天最高。黑K收最低：收盤就是當天最低（一開盤就鎖在跌停的也算）。"""
    c, pc = t.C[i], t.C[i - 1]
    return pair(t.red(i) and ge(c, t.H[i]), ge(t.L[i], c) and (t.black(i) or (same(c, t.O[i]) and gt(pc, c))))


@rule("k_eat", 6)
def _k_eat(t: Series, i: int) -> int:
    """紅吃黑K：昨天黑K、今天紅K 漲 2% 以上，收盤不低於昨天開盤；昨天那根實體不能太小（至少是到昨天為止 5 根平均的一半）。"""
    o1, c, c1 = t.O[i - 1], t.C[i], t.C[i - 1]
    if not ge(t.body(i - 1) * 5, sum(map(t.body, range(i - 5, i))) * EAT_BODY):
        return 0
    return pair(t.black(i - 1) and t.red(i) and ge(c, o1) and ge(c, c1 * (1 + EAT_PCT)),
                t.red(i - 1) and t.black(i) and ge(o1, c) and ge(c1 * (1 - EAT_PCT), c))


@rule("k_eat2", 4)
def _k_eat2(t: Series, i: int) -> int:
    """首連續紅吃紅：黑K之後剛連兩根紅K，今天收得比昨天高。"""
    c, c1 = t.C[i], t.C[i - 1]
    return pair(t.black(i - 2) and t.red(i - 1) and t.red(i) and gt(c, c1), t.red(i - 2) and t.black(i - 1) and t.black(i) and gt(c1, c))


@rule("k_run3", 4)
def _k_run3(t: Series, i: int) -> int:
    """K線連3紅：連三根紅K，今天收得比昨天高。"""
    days = (i - 2, i - 1, i)
    return pair(all(map(t.red, days)) and gt(t.C[i], t.C[i - 1]), all(map(t.black, days)) and gt(t.C[i - 1], t.C[i]))


# K線分頁「平均K線」那一排

TOWER_DAYS = 20                    # 寶塔線：跟前 20 根的收盤比
PIVOT_DAYS, PIVOT_BODY, PIVOT_RANGE, PIVOT_RANGE_DAYS = 5, 2 / 3, 0.55, 20


def _pivot(t: Series, i: int) -> int:
    """變盤紅K：平均K線是紅的，但是縮得很小——實體不到近 5 根（含今天）平均的三分之二，或整根高低差不到近 20 根平均波動（含跳空）的 0.55 倍。綠的一樣算。
    參考版面沒有寫定義，這是我們自己推出來的，還沒有完全對上。"""
    O, H, L, C = t.avg_bars()
    body = abs(C[i] - O[i])
    if not ge(sum(abs(C[j] - O[j]) for j in range(i - PIVOT_DAYS + 1, i + 1)) / PIVOT_DAYS * PIVOT_BODY, body):
        wave = sum(max(t.H[j], t.C[j - 1]) - min(t.L[j], t.C[j - 1]) for j in range(i - PIVOT_RANGE_DAYS + 1, i + 1)) / PIVOT_RANGE_DAYS
        if not ge(wave * PIVOT_RANGE, H[i] - L[i]):
            return 0
    return t.tone(i)


def _k_ha_eat2(t: Series, i: int) -> int:
    """平均K連首紅吃紅：平均K線今天剛翻紅，而且 K 線連兩根紅K、今天這根把昨天那根整個包住（開盤不高於昨天開盤、收盤不低於昨天收盤）。綠的反過來。"""
    o, c, o1, c1 = t.O[i], t.C[i], t.O[i - 1], t.C[i - 1]
    return _k_ha_turn(t, i) & pair(t.red(i - 1) and t.red(i) and ge(o1, o) and ge(c, c1), t.black(i - 1) and t.black(i) and ge(o, o1) and ge(c1, c))


@rule("k_ha_run3", 4)
def _k_ha_run3(t: Series, i: int) -> int:
    """平均K線連3紅：連三根平均K紅，今天的平均收比昨天的平均收高。"""
    C, run = t.avg_bars()[3], t.tone_run(i)
    return pair(run >= 3 and gt(C[i], C[i - 1]), run <= -3 and gt(C[i - 1], C[i]))


def _k_ha_turn(t: Series, i: int) -> int:
    """平均K線翻紅：今天紅、前一根不是。"""
    return side(t.tone(i)) if t.tone_before(i) else 0


rule("k_ha_on", 2)(lambda t, i: side(t.tone(i)))
rule("k_ha_turn", 2)(_k_ha_turn)
rule("k_ha_eat2", 3)(_k_ha_eat2)
rule("k_ha_pivot", PIVOT_RANGE_DAYS + 1)(lambda t, i: side(_pivot(t, i)))
rule("k_ha_ma20", 20)(lambda t, i: _k_ha_turn(t, i) & pair(gt(t.C[i], t.ma(20, i)), gt(t.ma(20, i), t.C[i])))
rule("k_ha_stair", 56)(lambda t, i: _k_ha_turn(t, i) & side(t.stair(i)))


# 寶塔線：一根畫「前一根收盤到這一根收盤」，顏色看 Series.towers

def _tower_edge(t: Series, i: int, pick: Callable[..., float]) -> bool:
    """寶塔線這一根的低點（pick＝min）或高點（max）跟前一根一樣高。"""
    C = t.C
    return same(pick(C[i], C[i - 1]), pick(C[i - 1], C[i - 2]))


def _tower_flat(t: Series, i: int, red: Callable[..., float], green: Callable[..., float]) -> int:
    run = t.tower_run(i)                                                 # 今天才翻色的不算（那一根是從翻的價位切開的）
    return pair(run >= 2 and _tower_edge(t, i, red), run <= -2 and _tower_edge(t, i, green))


def _with_price(t: Series, i: int, s: int) -> int:
    """方向是 s，而且今天收盤也往那一邊。"""
    return side(s) & pair(gt(t.C[i], t.C[i - 1]), gt(t.C[i - 1], t.C[i]))


rule("tw_on", 22)(lambda t, i: side(t.towers()[i]))
rule("tw_turn", 22)(lambda t, i: side(t.towers()[i]) if t.towers()[i] != t.towers()[i - 1] else 0)
rule("tw_high", 2)(lambda t, i: _with_price(t, i, 1) | _with_price(t, i, -1))
rule("tw_eat2", 23)(lambda t, i: _with_price(t, i, t.tower_run(i)) if abs(t.tower_run(i)) == 2 else 0)
rule("tw_run3", 24)(lambda t, i: _with_price(t, i, t.tower_run(i)) if abs(t.tower_run(i)) >= 3 else 0)
rule("tw_low", 23)(lambda t, i: _tower_flat(t, i, min, max))              # 紅寶塔低走平；空方＝綠寶塔高走平
rule("tw_top", 23)(lambda t, i: _tower_flat(t, i, max, min))              # 紅寶塔高走平；空方＝綠寶塔低走平


# 三種K線（傳統K線、平均K線、寶塔線）一起看

rule("k3_on", 22)(lambda t, i: side(t.three_kinds(i)))
rule("k3_run", 23)(lambda t, i: side(t.three_kinds(i)) if t.three_kinds(i) == t.three_kinds(i - 1) else 0)
rule("k3_lean", 57)(lambda t, i: side(t.three_kinds(i)) & side(t.mixed(i)))
rule("k3_against", 57)(lambda t, i: side(t.mixed(i)) & side(-t.three_kinds(i)))      # 混合偏多可是三種都是綠的；空方反過來


# K線分頁「我們加的」那一排

@rule("k_gap3", 5)
def _k_gap3(t: Series, i: int) -> int:
    """跳空後三天沒補：三天前跳空，那天和後面三天的最低都還在缺口下緣上面。"""
    j = i - 3
    return pair(gt(min(t.L[j:i + 1]), t.H[j - 1]), gt(t.L[j - 1], max(t.H[j:i + 1])))


@rule("k_trap", LOW_DAYS + 1)
def _k_trap(t: Series, i: int) -> int:
    """跌破前低又收回：今天最低跌破前 20 根的最低，收盤又回到那個低點上面，而且是紅K。"""
    lo, hi = min(t.L[i - LOW_DAYS:i]), max(t.H[i - LOW_DAYS:i])
    return pair(gt(lo, t.L[i]) and gt(t.C[i], lo) and t.red(i), gt(t.H[i], hi) and gt(hi, t.C[i]) and t.black(i))


@rule("k_spring", LOW_DAYS + 6)
def _k_spring(t: Series, i: int) -> int:
    """破底翻：最近 5 根裡有一根收盤跌破它前面 20 根的最低，之後一直收在那個低點下面，今天收盤才站回來。"""
    C = t.C
    up = down = False
    for j in range(i - 1, i - 6, -1):
        lo, hi = min(t.L[j - LOW_DAYS:j]), max(t.H[j - LOW_DAYS:j])
        up = up or (gt(C[i], lo) and all(gt(lo, x) for x in C[j:i]))
        down = down or (gt(hi, C[i]) and all(gt(x, hi) for x in C[j:i]))
    return pair(up, down)


@rule("k_wrap2", 3)
def _k_wrap2(t: Series, i: int) -> int:
    """紅K包住前兩根：今天紅K的實體把前兩根的實體都包在裡面。"""
    before = [t.O[i - 2], t.C[i - 2], t.O[i - 1], t.C[i - 1]]
    lo, hi, o, c = min(before), max(before), t.O[i], t.C[i]
    return pair(gt(c, o) and ge(lo, o) and ge(c, hi) and gt(hi, lo), gt(o, c) and ge(o, hi) and ge(lo, c) and gt(hi, lo))


@rule("k_tail20", 20)
def _k_tail20(t: Series, i: int) -> int:
    """長下影線踩月線：長下影（同 k_shadow），最低碰到月線（差 1% 以內也算），收盤在月線上面。"""
    m, c = t.ma(20, i), t.C[i]
    return _k_shadow(t, i) & pair(ge(m * 1.01, t.L[i]) and gt(c, m), ge(t.H[i], m * 0.99) and gt(m, c))


@rule("k_doji_dry", 20)
def _k_doji_dry(t: Series, i: int) -> int:
    """量縮十字：十字線（同 k_doji），量在前 5 根均量的 7 成以下；收盤在月線上面算多方（拉回休息）、下面算空方（反彈沒力）。"""
    if not _k_doji(t, i) or not t.vol_avg(5, i - 1) or not ge(t.vol_avg(5, i - 1) * 0.7, t.V[i]):
        return 0
    return pair(gt(t.C[i], t.ma(20, i)), gt(t.ma(20, i), t.C[i]))


@rule("k_big5_hold", 3)
def _k_big5_hold(t: Series, i: int) -> int:
    """長紅後沒跌破一半：昨天長紅（漲 5% 以上），今天最低還在昨天「前天收盤到昨天收盤」這一段的一半上面。"""
    big, half = _k_big5(t, i - 1), (t.C[i - 2] + t.C[i - 1]) / 2
    return big & pair(ge(t.L[i], half), ge(half, t.H[i]))


@rule("k_big5_hi20", 20)
def _k_big5_hi20(t: Series, i: int) -> int:
    """創 20 日新高的長紅：漲 5% 以上的長紅，收盤比前面 19 根的收盤都高。"""
    rest = t.C[i - 19:i]
    return _k_big5(t, i) & pair(gt(t.C[i], max(rest)), gt(min(rest), t.C[i]))


# 網頁那幾顆「幾根以內／以上」的下拉用的原料：每檔一個數字，網頁自己比
RUNS = {"ha": (2, Series.tone_run), "hb": (2, Series.tone_before), "up": (2, Series.climb)}      # 名字 → (至少要幾根, 怎麼算)


def runs(t: Series, i: int) -> list[int]:
    """順序跟 RUNS 一樣；K 棒不夠＝0。"""
    return [fn(t, i) if i + 1 >= need else 0 for need, fn in RUNS.values()]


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


rule("bl_open", 21)(lambda t, i: side(t.bands_open(i)))
rule("yb_on", 51)(lambda t, i: side(t.yellow(i)))                       # 黃布林
rule("yb_new", 52)(lambda t, i: _new(t.yellow, i))
rule("bl3_open", 241)(lambda t, i: side(t.three(i)))                    # 三布林
rule("bl3_new", 242)(lambda t, i: _new(t.three, i))
rule("bl3_new3", 244)(lambda t, i: _new3(t.three, i))
rule("yy_on", 50)(lambda t, i: side(t.beyond(t.ema(3)[i], 50, 3, i)))   # 黃妖：3 根指數均線在 50 根布林 3 倍標準差外面


@rule("fish_on", 120)
def _fish_on(t: Series, i: int) -> int:
    """魚魚：收盤在 50 根、120 根布林 3 倍標準差的外面。"""
    s = t.beyond(t.C[i], 50, 3, i)
    return side(s) if s and t.beyond(t.C[i], 120, 3, i) == s else 0


rule("gate_on", 240)(lambda t, i: side(t.gate()[i]))                    # 大龍門
rule("gate_new", 241)(lambda t, i: _new(t.gate().__getitem__, i))
rule("gate_new3", 243)(lambda t, i: _new3(t.gate().__getitem__, i))
rule("gate_gone", 241)(lambda t, i: _gone(t.gate().__getitem__, i, 1))
rule("gate_gone3", 243)(lambda t, i: _gone(t.gate().__getitem__, i, 3))


def _gate_lamp(t: Series, i: int, apart: int) -> int:
    """首 4 天燈接大龍門：大龍門開始的那一根和首次 4 天燈的那一根相差 apart 根以內，誰先都可以；晚的那一個就是今天（今天才湊齊），大龍門今天還在。"""
    gate = t.gate()
    s, age = gate[i], abs(_age(gate.__getitem__, i, apart + 2))
    if not s or age > apart + 1:
        return 0
    days = range(i - apart, i + 1) if age == 1 else (i,)
    return side(s) if any(t.first_four(j) == s for j in days) else 0


rule("gate_lamp", 241)(lambda t, i: _gate_lamp(t, i, 0))
rule("gate_lamp3", 244)(lambda t, i: _gate_lamp(t, i, 3))

rule("fox", 102)(lambda t, i: side(t.fox(i)))
rule("fox_new", 103)(lambda t, i: _new(t.fox, i))
rule("fox_bl", 102)(lambda t, i: side(t.fox(i)) & side(t.yellow(i)))    # 九尾狐＋黃布林
rule("fox_or_bl", 51)(lambda t, i: side(t.fox(i)) | side(t.yellow(i)))


# 一目均衡表

rule("cloud2_on", 53)(lambda t, i: side(t.cloud(i)))
rule("cloud2_new", 54)(lambda t, i: _new(t.cloud, i))
rule("cloud2_touch", 53)(lambda t, i: side(t.touch(i)))
rule("cloud2_glue", 53)(lambda t, i: side(t.touch_loose(i)))          # K 線圖標題列的「二線貼合」


@rule("conv_on", 26)
def _conv_on(t: Series, i: int) -> int:
    a, b = t.mid(9, i), t.mid(26, i)
    return pair(gt(a, b), gt(b, a))


rule("conv_new", 27)(lambda t, i: _cross(t.mid(9, i - 1), t.mid(26, i - 1), t.mid(9, i), t.mid(26, i)))


# 乖離／均線四項

QUAD = ((1, 51, Series.yellow), (2, 102, Series.fox), (4, 53, Series.touch), (8, 51, Series.rising))      # 依序是 QUAD_BITS 那四項：(記號, 至少要幾根, 怎麼算)


def quad(t: Series, i: int) -> tuple[int, int]:
    """四項裡亮哪幾項：(多方, 空方)，照 QUAD_BITS 的順序加 1、2、4、8；K 棒不夠的那一項當沒亮。"""
    def build() -> tuple[int, int]:
        marks = [(bit, fn(t, i)) for bit, need, fn in QUAD if i + 1 >= need]
        return sum(bit for bit, s in marks if s > 0), sum(bit for bit, s in marks if s < 0)
    return t._once(("quad", i), build)


def _quad_rule(least: int, need: int) -> None:
    rule(f"quad{least}", need)(lambda t, i: pair(*(bits.bit_count() >= least for bits in quad(t, i))))


for _least, _need in ((2, 51), (3, 53), (4, 102)):      # K 棒要夠算出那麼多項
    _quad_rule(_least, _need)


# 天燈

@rule("lamp_first", 56)
def _lamp_first(t: Series, i: int) -> int:
    return side(t.first_four(i))


rule("lamp4", 56)(lambda t, i: side(t.lamp(i)["n"]) if abs(t.lamp(i)["n"]) == FULL else 0)
for _n in (2, 3, 4, 5):                                                # 連續幾根都是 4 盞；4 根那一條最早就有，名字沒有數字
    rule("lamp4_run" + ("" if _n == 4 else str(_n)), 55 + _n)(lambda t, i, n=_n: side(t.lamp(i)["n"]) if t.lamp(i)["run"] >= n else 0)
for _n in (1, 2, 3, 4):                                                # 剛剛上樓梯：這一根有 n 組以上剛翻過來
    rule(f"lamp_up{_n}", 56)(lambda t, i, n=_n: side(t.climbed(i)) if abs(t.climbed(i)) >= n else 0)
for _n in (1, 2, 3):
    rule(f"lamp_{_n}", 56)(lambda t, i, n=_n: side(t.lights()[i]) if abs(t.lights()[i]) == n else 0)
rule("lamp_13", 56)(lambda t, i: side(t.lights()[i]) if 1 <= abs(t.lights()[i]) <= 3 else 0)
rule("lamp_flat", 56)(lambda t, i: 0 if t.lights()[i] else side(t.stair(i)))      # 四組同一邊，但這一根沒有亮
rule("lamp_mix", 56)(lambda t, i: side(t.mixed(i)))
rule("lamp_rise", 56)(lambda t, i: side(t.stair(i)) & side(t.rising(i)))      # 四組同一邊，而且也是雙助漲（樓梯已經同一邊，所以只要再看均線）
rule("lamp_lean", 56)(lambda t, i: side(t.leaning(i)))     # 四組同一邊、或混合偏這一邊


@rule("lamp4_dense", 58)
def _lamp4_dense(t: Series, i: int) -> int:
    """密集：這一根是 4 盞，而且最近 5 根裡（含這一根）有 3 根以上是同一邊的 4 盞。"""
    s = t.lamp(i)
    return side(s["n"]) if abs(s["n"]) == FULL and s["c5"].count(s["n"]) >= 3 else 0


rule("lamp4_buy", 57)(lambda t, i: side(t.buy_point(i)))              # 前 4 天燈起買點
rule("lamp_stair", 56)(lambda t, i: side(t.stair(i)))                   # 4 樓梯呈多：四組方向一致
rule("stair4_new", 57)(lambda t, i: _new(t.stair, i))
for _n in (2, 3):                                                      # K 線圖標題列的「連2天燈」「連3天燈」；連 4 根以上就是下面的 purple
    rule(f"lamp_run{_n}", 14 + _n)(lambda t, i, n=_n: side(t.lit_run(i)) if abs(t.lit_run(i)) >= n else 0)
rule("purple", 18)(lambda t, i: side(t.lit_run(i)) if abs(t.lit_run(i)) >= 4 else 0)      # 連續 4 根以上都亮燈（幾盞都算、翻過來的那一根不算）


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


rule("v_flip", 22)(lambda t, i: side(t.boom_turn(i)))
rule("v_flip2", 23)(lambda t, i: side(t.boom(i)) & side(t.boom_turn(i - 1)))      # 昨天翻過來、今天又一次
rule("v_dry", 21)(lambda t, i: both(t.vol_avg(20, i - 1) > 0 and gt(DRY_PART, t.vol_ratio(i))))


def _move(t: Series, i: int) -> int:
    """比前一根漲＝多方、跌＝空方。"""
    return pair(gt(t.C[i], t.C[i - 1]), gt(t.C[i - 1], t.C[i]))


rule("v_rise", 2)(lambda t, i: _move(t, i) if gt(t.V[i], t.V[i - 1]) else 0)      # 量增價漲／量增價跌


@rule("near_top", 2)
def _near_top(t: Series, i: int) -> int:
    """收在這一根的最高附近：收紅、上漲，收盤離最高不超過整根的一成；空方收在最低附近。"""
    o, c, h, l = t.O[i], t.C[i], t.H[i], t.L[i]  # noqa: E741
    reach, m = (h - l) * 0.1, _move(t, i)
    return pair(m == 1 and gt(c, o) and ge(reach, h - c), m == 2 and gt(o, c) and ge(reach, c - l))


rule("sup_turn", 57)(lambda t, i: side(t.stepped(SUP_LEN, i)))      # 壓力轉支撐：21 根那一組今天剛翻到多方
for _n in (1, 2, 3, 5):                                               # 5 財神：5 根那一組最近 n 根內剛翻過來，現在還在那一邊
    rule(f"god5_{_n}", 6 + _n)(lambda t, i, n=_n: side(t.side_of(GOD_LEN, i)) if any(t.stepped(GOD_LEN, j) for j in range(i - n + 1, i + 1)) else 0)
rule("dual_on", 56)(lambda t, i: side(t.dual(i)))
rule("dual_new", 57)(lambda t, i: _new(t.dual, i))
rule("dual20", 35)(lambda t, i: side(t.dual_short(i)))      # 月線還沒有 56 根，雙助漲算不出來：網頁「日週月共振」的月線那一份先用這一條
rule("dual_pos", 56)(lambda t, i: side(t.dual_far(i)))
rule("dual_pos_new", 57)(lambda t, i: _new(t.dual_far, i))
rule("cloud2_dual", 56)(lambda t, i: side(t.touch(i)) & side(t.dual(i)))
rule("cloud2_or_dual", 56)(lambda t, i: side(t.touch(i)) | side(t.dual(i)))
rule("k3_flat", 56)(lambda t, i: side(t.three_kinds(i)) & side(t.stair(i)) if not t.lights()[i] else 0)      # 四樓梯同一邊但今天沒亮，三種K線都是那個顏色


NEED = {key: need for key, need, _fn in RULES}


def evaluate(t: Series, i: int) -> list[int | None]:
    """第 i 根每一條的結果，順序跟 RULES 一樣。"""
    have = i + 1
    return [fn(t, i) if have >= need else None for _key, need, fn in RULES]


# ------------------------------------------------------------------ 均線分頁換參數用的原料

ROW_FIELDS = ["c", "c1", *(f"e{n}{x}" for n in ROW_EMAS for x in ("", "_1")), *(f"{k}{n}{x}" for n in ROW_BANDS for k in "ms" for x in ("", "_1")),
              "t9", "t9_1", "k26", "k26_1"]


def ma_row(t: Series, i: int) -> list[float | None]:
    """第 i 根的原料，順序跟 ROW_FIELDS 一樣（_1＝前一根）；K 棒不夠的放 None。"""
    def pairs(need: int, value: Callable[[int], float]) -> list[float | None]:
        return [value(j) if j + 1 >= need else None for j in (i, i - 1)]
    out = pairs(1, t.C.__getitem__)
    for n in ROW_EMAS:
        out += pairs(n, t.ema(n).__getitem__) if i + 1 >= n else (None, None)
    for n in ROW_BANDS:
        out += pairs(n, lambda j, n=n: t.ma(n, j)) + pairs(n, lambda j, n=n: t.sd(n, j))
    for n in CLOUD[:2]:
        out += pairs(n, lambda j, n=n: t.mid(n, j))
    return out
