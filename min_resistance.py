"""最小阻力線（2026-12-06 使用者：Trading Mind 影片的方法做成指標）。

方法（影片的三層＋四條鐵律）：
  一、方向：看一百日指數移動平均線（EMA100）的斜率。向上傾斜且價格穩穩在線上＝多頭；向下傾斜且價格壓在線下＝空頭；走平＝盤整，什麼都不做。
  二、進場：只有「關鍵點」被收盤價明確突破才進場。多頭的關鍵點＝現價上方最近的一個波段高點（區間上緣）；空頭的關鍵點＝現價下方最近的一個波段低點。
  三、出場：進場後把出場權交給均線——收盤價明確跌破均線（空單：站上），或斜率轉平翻轉，就出場。
  停損（2026-12-06 使用者：「空單的停損改近一點，站回關鍵點」「做多也要防守停損線」，多空一樣）：跌破關鍵點進場後，收盤又站回那個關鍵點（再多 0.25 個 ATR，避免來回洗）＝假跌破，馬上回補，
  不用等遠遠的均線（一年回測空單原本平均 −10%，進場時價格離均線很遠、反彈一次就大賠）。
  三問濾網（顯示用）：1 斜率是否朝著要操作的方向？2 價格是否已用日線收盤突破關鍵點？3 持有中，收盤有沒有實質跌破均線？

這個檔案只有演算法（純函式、不碰資料庫），後端選股模型（stock_models）、回測、單元測試共用；
前端 K 線圖用的是同一套演算法的 JS 版（tw-groups build/client_body.html 的 mrlAnalyze），兩邊用同一組測試向量對照，結果必須一樣。
日線、5 分K 共用同一套（用 K 棒根數算，不用天數）。
5 分K 的均線改用 20 根 EMA（2026-12-06 使用者：「五分鐘的弄二十 EMA，不要弄一百；日線的周期是一百 EMA」），其他週期（日、週、月、1／10／15／30／60 分）照舊 100 根；見 TF_PARAMS。
"""

from __future__ import annotations

from typing import Any

EMA_N = 100          # 均線
SLOPE_N = 5          # 斜率＝均線這 5 根的變化
ATR_N = 20           # 斜率、出場緩衝用的波動單位（20 根平均真實波幅）
SLOPE_THR = 0.10     # 斜率（單位：ATR）超過這個才算向上／向下，否則走平
SLOPE_EXIT = 0.05    # 持有中斜率掉到這個以下（單位：ATR）才算「轉平」，比進場門檻低，避免在門檻附近來回洗
CONFIRM_BARS = 3     # 價格要連續幾根收在均線同一邊，才算多頭／空頭確認
PIVOT_L = 5          # 波段高低點：左右各 5 根都沒有更高（低）
EXIT_BUF_ATR = 0.25  # 收盤跌破均線要超過 0.25 個 ATR 才算「明確」
STOP_KEY_SHORT = 1   # 空單：收盤站回進場時被跌破的關鍵點＝停損回補（1 開、0 關）
STOP_KEY_LONG = 1    # 多單：收盤跌回進場時被突破的關鍵點（再少 0.25 個 ATR）＝停損出場（2026-12-06 使用者：做多也要防守停損線，跟空單一樣）
KEY_NEAR = 1         # 關鍵點取「現價上方最近的波段高點／下方最近的波段低點」（1），不是回看範圍內最極端的那個（0）——2026-12-06 使用者：轉多頭後還要等到最高的波段點，已經漲一大段了
TRAIL_STOP = 1       # 持有中停損跟著走：多單停損往上跟到「現價下方最近的波段低點」、空單往下跟到「現價上方最近的波段高點」，只往有利的方向移、不會往回退（2026-12-06 使用者：日線停損離現價太遠）
STOP_BUF_ATR = 0.25  # 停損要收盤站回關鍵點「再多 0.25 個 ATR」才算（2026-12-06 使用者：避免 5 分K 空了又補、補了又空來回洗）
KEY_LOOKBACK = {"daily": 60, "weekly": 52, "monthly": 36, "m1": 240, "m5": 108, "m10": 80, "m15": 60, "m30": 60, "m60": 60}   # 關鍵點往回看幾根（日線約 3 個月、5 分K 約 2 個交易日）

TF_PARAMS: dict[str, dict[str, Any]] = {"m5": {"emaN": 20}}   # 各週期自己的參數（只有 5 分K 的均線改 20 根 EMA），沒列的週期用 PARAMS

PARAMS = {
    "emaN": EMA_N, "slopeN": SLOPE_N, "atrN": ATR_N, "slopeThr": SLOPE_THR, "slopeExit": SLOPE_EXIT,
    "confirm": CONFIRM_BARS, "pivotL": PIVOT_L, "exitBuf": EXIT_BUF_ATR, "stopKeyShort": STOP_KEY_SHORT, "stopKeyLong": STOP_KEY_LONG, "stopBuf": STOP_BUF_ATR, "keyNear": KEY_NEAR, "trail": TRAIL_STOP,
}


def _sum(values: list[float]) -> float:
    """照順序一個一個加（跟 JS 版一模一樣；Python 3.12 以後內建 sum 對小數用補償加法，結果會差在小數點後很多位）。"""
    total = 0.0
    for v in values:
        total += v
    return total


def key_lookback(tf: str) -> int:
    return KEY_LOOKBACK.get(tf, 60)


def analyze(opens: list[float], highs: list[float], lows: list[float], closes: list[float], tf: str = "daily", params: dict[str, Any] | None = None) -> dict[str, Any]:
    """回傳每一根的：ema、atr、slope（單位 ATR）、dir（+1／0／−1）、state、keyUp／keyDn（關鍵點，只用「前一根為止」已確認的高低點）、
    pos（持有中：+1 多單／−1 空單／0）、stop（持有中的停損基準＝進場時被突破／跌破的關鍵點；沒持有是 None）、
    stopAt（停損真正的觸發價＝停損基準 ± stopBuf 個 ATR：空單收盤站上它才回補；停損基準持有中會跟著最近的波段低（高）點往有利的方向移）以及事件列表 events＝[(i, 'LE'|'LX'|'SE'|'SX')]（多單進／出、空單進／出，都在 i 這一根收盤確認）。
    沒有足夠 K 棒的欄位是 None。"""
    P = {**PARAMS, **TF_PARAMS.get(tf, {}), **(params or {})}
    n = len(closes)
    ema: list[float | None] = [None] * n
    atr: list[float | None] = [None] * n
    slope: list[float | None] = [None] * n
    direction = [0] * n
    state = ["na"] * n
    key_up: list[float | None] = [None] * n
    key_dn: list[float | None] = [None] * n
    pos = [0] * n
    stop: list[float | None] = [None] * n
    stop_at: list[float | None] = [None] * n
    events: list[tuple[int, str]] = []
    EN, SN, AN, L = P["emaN"], P["slopeN"], P["atrN"], P["pivotL"]
    if n < EN:
        return {"ema": ema, "atr": atr, "slope": slope, "dir": direction, "state": state, "keyUp": key_up, "keyDn": key_dn, "pos": pos, "stop": stop, "stopAt": stop_at, "events": events, "params": P}
    alpha = 2.0 / (EN + 1)
    ema[EN - 1] = _sum(closes[:EN]) / EN
    for i in range(EN, n):
        ema[i] = ema[i - 1] + alpha * (closes[i] - ema[i - 1])
    tr = [0.0] * n
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
    for i in range(AN, n):
        atr[i] = _sum(tr[i - AN + 1:i + 1]) / AN
    for i in range(n):
        e, e0, a = ema[i], (ema[i - SN] if i >= SN else None), atr[i]
        if e is not None and e0 is not None and a:
            slope[i] = (e - e0) / a
            direction[i] = 1 if slope[i] > P["slopeThr"] else -1 if slope[i] < -P["slopeThr"] else 0
    # 價格連續收在均線上／下幾根
    above = [0] * n
    below = [0] * n
    for i in range(n):
        if ema[i] is None:
            continue
        above[i] = (above[i - 1] if i and ema[i - 1] is not None else 0) + 1 if closes[i] > ema[i] else 0
        below[i] = (below[i - 1] if i and ema[i - 1] is not None else 0) + 1 if closes[i] < ema[i] else 0
    for i in range(n):
        if ema[i] is None or slope[i] is None:
            continue
        if direction[i] == 1:
            state[i] = "bull" if above[i] >= P["confirm"] else "wait"
        elif direction[i] == -1:
            state[i] = "bear" if below[i] >= P["confirm"] else "wait"
        else:
            state[i] = "flat"
    # 波段高低點：j 的前 L 根都比它低（高）、後 L 根不高於（不低於）它；要到 j+L 那根收盤才確認
    piv_hi: list[int] = []
    piv_lo: list[int] = []
    lookback = key_lookback(tf)
    # 逐根往前掃：pos_now 是持有方向
    pos_now = 0
    entry_key: float | None = None   # 進場時被突破／跌破的關鍵點（停損價）
    hi_known: list[int] = []
    lo_known: list[int] = []
    for i in range(n):
        j = i - L   # 這一根收盤才確認 j 是不是波段點
        if j - L >= 0:
            if highs[j] > max(highs[j - L:j]) and highs[j] >= max(highs[j + 1:j + L + 1]):
                hi_known.append(j)
            if lows[j] < min(lows[j - L:j]) and lows[j] <= min(lows[j + 1:j + L + 1]):
                lo_known.append(j)
        # 關鍵點（供畫圖／三問）：到這一根為止已確認、而且在往回看範圍內的最高波段高點、最低波段低點
        hs = [highs[k] for k in hi_known if k >= i - lookback]
        ls = [lows[k] for k in lo_known if k >= i - lookback]
        if P["keyNear"]:   # 現價上方最近的波段高點、下方最近的波段低點（用這一根收盤當現價）
            above = [h for h in hs if h > closes[i]]
            below = [x for x in ls if x < closes[i]]
            key_up[i] = min(above) if above else None
            key_dn[i] = max(below) if below else None
        else:
            key_up[i] = max(hs) if hs else None
            key_dn[i] = min(ls) if ls else None
        if ema[i] is None or slope[i] is None:
            pos[i] = pos_now
            stop[i] = entry_key if pos_now else None
            stop_at[i] = entry_key if pos_now else None
            continue
        # 出場（先處理，進場要等下一根）
        if pos_now == 1:
            buf = P["exitBuf"] * (atr[i] or 0)
            if closes[i] < ema[i] - buf or slope[i] <= P["slopeExit"] or (P["stopKeyLong"] and entry_key is not None and closes[i] < entry_key - P["stopBuf"] * (atr[i] or 0)):
                events.append((i, "LX"))
                pos_now = 0
        elif pos_now == -1:
            buf = P["exitBuf"] * (atr[i] or 0)
            if closes[i] > ema[i] + buf or slope[i] >= -P["slopeExit"] or (P["stopKeyShort"] and entry_key is not None and closes[i] > entry_key + P["stopBuf"] * (atr[i] or 0)):
                events.append((i, "SX"))
                pos_now = 0
        # 進場：用「前一根為止」的關鍵點（key_up[i-1]），這一根收盤才第一次站上／跌破
        if pos_now == 0 and i >= 1:
            ku, kd = key_up[i - 1], key_dn[i - 1]
            if state[i] == "bull" and ku is not None and closes[i] > ku and closes[i - 1] <= ku:
                events.append((i, "LE"))
                pos_now = 1
                entry_key = ku
            elif state[i] == "bear" and kd is not None and closes[i] < kd and closes[i - 1] >= kd:
                events.append((i, "SE"))
                pos_now = -1
                entry_key = kd
        if P["trail"] and entry_key is not None:   # 停損跟著最近的波段點走（只往有利的方向）
            if pos_now == 1 and key_dn[i] is not None and key_dn[i] < closes[i]:
                entry_key = max(entry_key, key_dn[i])
            elif pos_now == -1 and key_up[i] is not None and key_up[i] > closes[i]:
                entry_key = min(entry_key, key_up[i])
        pos[i] = pos_now
        stop[i] = entry_key if pos_now else None
        stop_at[i] = (entry_key + P["stopBuf"] * (atr[i] or 0) * (1 if pos_now == -1 else -1)) if pos_now and entry_key is not None else None
    return {"ema": ema, "atr": atr, "slope": slope, "dir": direction, "state": state, "keyUp": key_up, "keyDn": key_dn, "pos": pos, "stop": stop, "stopAt": stop_at, "events": events, "params": P}


def three_questions(res: dict[str, Any], closes: list[float], i: int | None = None) -> dict[str, Any]:
    """三問濾網（最新一根）：回傳 {side: 'long'|'short'|None, q1, q2, q3}（True／False／None＝不適用）。"""
    n = len(closes)
    if n == 0:
        return {"side": None, "q1": None, "q2": None, "q3": None}
    i = n - 1 if i is None else i
    st, pos = res["state"][i], res["pos"][i]
    side = "long" if pos == 1 or st == "bull" else "short" if pos == -1 or st == "bear" else None
    if side is None:
        return {"side": None, "q1": False, "q2": None, "q3": None}
    ku, kd = (res["keyUp"][i - 1] if i else None), (res["keyDn"][i - 1] if i else None)
    q1 = res["dir"][i] == (1 if side == "long" else -1)
    if side == "long":
        q2 = pos == 1 or (ku is not None and closes[i] > ku)   # 已經持有＝已經用收盤突破過了
        q3 = None if pos == 0 else closes[i] >= (res["ema"][i] or 0)
    else:
        q2 = pos == -1 or (kd is not None and closes[i] < kd)
        q3 = None if pos == 0 else closes[i] <= (res["ema"][i] or 0)
    return {"side": side, "q1": bool(q1), "q2": bool(q2), "q3": q3}


def status_text(res: dict[str, Any], i: int | None = None) -> str:
    """最新一根的一句話：多頭確認／空頭確認／盤整（不做）／斜率向上但價格還沒站穩…；持有中標出來。"""
    n = len(res["state"])
    if not n:
        return "資料不足"
    i = n - 1 if i is None else i
    st, pos = res["state"][i], res["pos"][i]
    if st == "na":
        return f"資料不足（要 {res.get('params', PARAMS)['emaN']} 根以上）"
    if pos == 1:
        return "多單持有中（跌回關鍵點或跌破均線就出場）"
    if pos == -1:
        return "空單持有中（站回關鍵點或站上均線就回補）"
    return {"bull": "多頭確認（等關鍵點突破）", "bear": "空頭確認（等關鍵點跌破）", "flat": "盤整：什麼都不做", "wait": "斜率有方向，價格還沒站穩均線"}.get(st, st)
