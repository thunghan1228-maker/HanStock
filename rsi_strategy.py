"""RSI 三套策略（2026-12-08 使用者看 RSI 影片）：日線盤後選股用到的部分。

- 第二套「五十中軸」：單邊多頭（收盤在 200 日均線上、50 日均線往上）裡，RSI 拉回 40～55 又轉上＝進多；空頭反過來。
- 第三套「多時間週期匯流」：週線 RSI 定方向（50 上只做多、50 下只做空）、日線不能跟週線矛盾、小週期轉強（轉弱）才進場。
  日線圖的小週期是 60 分 K，後端沒有一年的 60 分 K，先用日線代替（2026-12-08 回測就是這樣算的）。

規則跟網頁 K 線圖「RSI版」的 rsiCompute／rsiVerdict 一樣（tw-groups build/client_body.html），改一邊要改另一邊。
週線 RSI 用「當天看得到的」值：已經收完的週＋這週到當天為止的收盤（不偷看這週後面幾天）。
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable

N = 14   # RSI 天數（Wilder）


class Wilder:
    """逐根算 Wilder RSI：push＝這根收完；peek＝還沒收完那根先用現價算（大週期當天看得到的 RSI）。"""

    def __init__(self, n: int = N):
        self.n = n
        self.closes: list[float] = []
        self.g = self.l = 0.0        # 平均漲幅／跌幅（第 n 根以後）
        self.sg = self.sl = 0.0      # 前 n 根的漲跌合計
        self.hist: list[float | None] = []   # 每一根收完時的 RSI

    def _step(self, d: float) -> tuple[float, float, float, float, float | None]:
        k = len(self.closes)   # 加上這個差之後一共幾個差
        up, dn = max(d, 0.0), max(-d, 0.0)
        if k < self.n:
            return self.g, self.l, self.sg + up, self.sl + dn, None
        if k == self.n:
            g, l = (self.sg + up) / self.n, (self.sl + dn) / self.n
        else:
            g, l = (self.g * (self.n - 1) + up) / self.n, (self.l * (self.n - 1) + dn) / self.n
        return g, l, self.sg, self.sl, (100.0 if l == 0 else 100 - 100 / (1 + g / l))

    def push(self, c: float) -> None:
        if self.closes:
            self.g, self.l, self.sg, self.sl, r = self._step(c - self.closes[-1])
            self.hist.append(r)
        else:
            self.hist.append(None)
        self.closes.append(c)

    def peek(self, c: float) -> tuple[float | None, float]:
        """還沒收完那根收盤先用 c：回傳 (RSI, 跟 3 根前比的變化)。"""
        if not self.closes:
            return None, 0.0
        r = self._step(c - self.closes[-1])[4]
        back = self.hist[-3] if len(self.hist) >= 3 else None
        return r, (r - back if r is not None and back is not None else 0.0)


def rsi(closes: list[float], n: int = N) -> list[float | None]:
    w = Wilder(n)
    for c in closes:
        w.push(c)
    return w.hist


def sma(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def _max(a: list[float | None], lo: int, hi: int) -> float:
    vals = [x for x in a[max(0, lo):hi + 1] if x is not None]
    return max(vals) if vals else float("-inf")


def _min(a: list[float | None], lo: int, hi: int) -> float:
    vals = [x for x in a[max(0, lo):hi + 1] if x is not None]
    return min(vals) if vals else float("inf")


def week_key(day: str) -> str:
    d = date.fromisoformat(day)
    return (d - timedelta(days=d.weekday())).isoformat()   # 週一開始


def htf_rsi(dates: list[str], closes: list[float], key: Callable[[str], str]) -> tuple[list[float | None], list[float]]:
    """大週期（週／月）當天看得到的 RSI 和方向：已收完的週（月）＋這週（月）到當天為止的收盤。"""
    w = Wilder()
    r_out: list[float | None] = []
    d_out: list[float] = []
    cur_key, cur_close = None, None
    for day, c in zip(dates, closes):
        k = key(day)
        if cur_key is not None and k != cur_key:
            w.push(cur_close)   # type: ignore[arg-type]
        cur_key, cur_close = k, c
        r, d = w.peek(c)
        r_out.append(r)
        d_out.append(d)
    return r_out, d_out


def axis_events(o: list[float], h: list[float], l: list[float], c: list[float], v: list[float] | None = None, *, swing: bool = False) -> dict[int, tuple[str, float]]:
    """第二套「五十中軸」：{第幾根: (種類, 停損)}。
    'L' 進多／'S' 進空：停損＝最近 10 根（含當根）最低／最高。
    swing=True 再加失敗擺盪：RSI 短暫跌破 50（最多 3 根、沒掉到 40 以下）又站回＝'FL' 可加碼（停損＝前 3 根＋當根最低）；那幾根有帶量（≥ 20 根均量 1.5 倍）跌破前 20 根低點＝'WL' 警告；空方 'FS'／'WS'。"""
    n = len(c)
    r = rsi(c)
    ma50, ma200 = sma(c, 50), sma(c, 200)
    vv = [float(x or 0) for x in (v if v is not None else [0.0] * n)]
    v_avg = sma(vv, 20)
    out: dict[int, tuple[str, float]] = {}
    last_l = last_s = -99
    for i in range(20, n):
        cur, prev = r[i], r[i - 1]
        if cur is None or prev is None or ma200[i] is None or ma50[i] is None or ma50[i - 5] is None:
            continue
        up = c[i] > ma200[i] and ma50[i] > ma50[i - 5]     # 單邊多頭：價格在 200 均線上、50 均線往上
        dn = c[i] < ma200[i] and ma50[i] < ma50[i - 5]
        if up:
            if 40 <= prev <= 55 and cur > prev + 0.5 and c[i] > c[i - 1] and _max(r, i - 15, i - 2) >= 62 and i - last_l > 5:
                out[i] = ("L", _min(l, i - 10, i))
                last_l = i
                continue
            if swing and cur >= 50 > prev:
                k = i - 1
                while k > i - 5 and r[k] is not None and r[k] < 50:
                    k -= 1
                if i - 1 - k <= 3 and r[k] is not None and r[k] >= 50 and _min(r, k + 1, i - 1) >= 40:
                    sup = _min(l, k - 20, k)
                    warn = any(c[j] < sup and v_avg[j] and vv[j] >= 1.5 * v_avg[j] for j in range(k + 1, i))
                    out[i] = ("WL" if warn else "FL", _min(l, i - 3, i))   # 2026-12-08 使用者：加碼停損＝前一個波段低點（前 3 根＋這根的最低）
        if dn:
            if 45 <= prev <= 60 and cur < prev - 0.5 and c[i] < c[i - 1] and _min(r, i - 15, i - 2) <= 38 and i - last_s > 5:
                out[i] = ("S", _max(h, i - 10, i))
                last_s = i
                continue
            if swing and cur <= 50 < prev:
                k = i - 1
                while k > i - 5 and r[k] is not None and r[k] > 50:
                    k -= 1
                if i - 1 - k <= 3 and r[k] is not None and r[k] <= 50 and _max(r, k + 1, i - 1) <= 60:
                    res = _max(h, k - 20, k)
                    warn = any(c[j] > res and v_avg[j] and vv[j] >= 1.5 * v_avg[j] for j in range(k + 1, i))
                    out[i] = ("WS" if warn else "FS", _max(h, i - 3, i))   # 2026-12-08 使用者：加碼停損＝前一個波段高點（前 3 根＋這根的最高）
    return out


def verdict(big: tuple[float | None, float], mid: tuple[float | None, float], small: tuple[float | None, float]) -> dict[str, Any]:
    """三週期結論（跟網頁 rsiVerdict 一樣）：大週期定方向；大小週期矛盾、大週期反方向在動就觀望；小週期轉強（轉弱）＝go。
    每個參數是 (RSI, 跟 3 根前比的變化)。"""
    br, bd = big
    if br is None:
        return {"side": 0, "go": False, "why": "大週期資料不夠"}
    bull = br >= 50
    mr, _md = mid
    if mr is not None and (mr < 50 if bull else mr >= 50):
        return {"side": 0, "go": False, "why": "大小週期矛盾"}
    if (bd < -1) if bull else (bd > 1):
        return {"side": 0, "go": False, "why": "大週期反方向在動"}
    sr, sd = small
    go = sr is not None and ((sr >= 50 and sd > 0) if bull else (sr < 50 and sd < 0))
    return {"side": 1 if bull else -1, "go": go, "why": ""}


def analyze(dates: list[str], o: list[float], h: list[float], l: list[float], c: list[float]) -> dict[str, Any]:
    """一檔日K：日線 RSI、週線（當天看得到的）RSI、第二套進場事件。"""
    r = rsi(c)
    wr, wd = htf_rsi(dates, c, week_key)
    return {"rsi": r, "weekRsi": wr, "weekDir": wd, "events": axis_events(o, h, l, c)}


def signal_at(a: dict[str, Any], c: list[float], i: int, side: int) -> dict[str, Any] | None:
    """第 i 天是不是「50中軸進多（進空）＋三週期同意＋小週期轉強（轉弱）」；是的話回傳理由。"""
    ev = a["events"].get(i)
    if not ev or ev[0] != ("L" if side > 0 else "S"):
        return None
    r = a["rsi"]
    if i < 3 or r[i] is None:
        return None
    dd = r[i] - r[i - 3] if r[i - 3] is not None else 0.0
    v = verdict((a["weekRsi"][i], a["weekDir"][i]), (r[i], dd), (r[i], dd))   # 小週期（60 分）先用日線代替
    if v["side"] != side or not v["go"]:
        return None
    stop = ev[1]
    return {"rsi": round(r[i], 1), "weekRsi": round(a["weekRsi"][i], 1), "stopAt": round(stop, 2),
            "stopDist": round(abs(c[i] - stop) / c[i] * 100, 1) if c[i] else None}
