"""最小阻力線（2026-12-06 使用者：Trading Mind 影片的方法做成指標）。

方法（影片的三層＋四條鐵律）：
  一、方向：看一百日指數移動平均線（EMA100）的斜率。向上傾斜且價格穩穩在線上＝多頭；向下傾斜且價格壓在線下＝空頭；走平＝盤整，什麼都不做。
  二、進場：只有「關鍵點」被收盤價明確突破才進場。多頭的關鍵點＝現價上方最近的一個波段高點（區間上緣）；空頭的關鍵點＝現價下方最近的一個波段低點。
     波段點用之字波段：從高點回落 ≥ 2 個 ATR 才確認那個高點是一波（低點反之），關鍵點至少離現價 1 個 ATR（2026-12-06 回測 75 種組合挑出來的）。
  三、出場：進場後把出場權交給均線——收盤價明確跌破均線（空單：站上），或斜率轉平翻轉，就出場。
  停損（2026-12-06 使用者：「空單的停損改近一點，站回關鍵點」「做多也要防守停損線」，多空一樣）：跌破關鍵點進場後，收盤又站回那個關鍵點（再多 0.75 個 ATR，避免來回洗）＝假跌破，馬上回補，
  不用等遠遠的均線（一年回測空單原本平均 −10%，進場時價格離均線很遠、反彈一次就大賠）。
  日線停損（2026-12-06 使用者＋回測）改成「最近 15 天（含當天）的最低點（空單＝最高點）」：隔天盤中跌破（站上）就出場，每天跟著移、也當停利；分K 照舊用關鍵點。
  三問濾網（顯示用）：1 斜率是否朝著要操作的方向？2 價格是否已用日線收盤突破關鍵點？3 持有中，收盤有沒有實質跌破均線？

這個檔案只有演算法（純函式、不碰資料庫），後端選股模型（stock_models）、回測、單元測試共用；
前端 K 線圖用的是同一套演算法的 JS 版（tw-groups build/client_body.html 的 mrlAnalyze），兩邊用同一組測試向量對照，結果必須一樣。
日線、5 分K 共用同一套（用 K 棒根數算，不用天數）。
5 分K 的均線改用 20 根 EMA（2026-12-06 使用者：「五分鐘的弄二十 EMA，不要弄一百；日線的周期是一百 EMA」）；其他分K、週線、月線也用比較短的均線，不然圖上的歷史不夠算；只有日線是 100 根；見 TF_PARAMS。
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
STOP_KEY_LONG = 1    # 多單：收盤跌回進場時被突破的關鍵點（再少 STOP_BUF_ATR 個 ATR）＝停損出場（2026-12-06 使用者：做多也要防守停損線，跟空單一樣）
KEY_NEAR = 1         # 關鍵點取「現價上方最近的波段高點／下方最近的波段低點」（1），不是回看範圍內最極端的那個（0）——2026-12-06 使用者：轉多頭後還要等到最高的波段點，已經漲一大段了
TRAIL_STOP = 1       # 持有中停損跟著走：多單停損往上跟到「現價下方最近的波段低點」、空單往下跟到「現價上方最近的波段高點」，只往有利的方向移、不會往回退（2026-12-06 使用者：日線停損離現價太遠）
SWING = "zz"         # 波段點怎麼找："zz"＝之字波段（回落／反彈 ≥ ZZ_ATR 個 ATR 才算一波），"pivot"＝左右各 PIVOT_L 根
ZZ_ATR = 2.0         # 之字波段：回落／反彈至少 2 個 ATR 才算一個波段點
KEY_GAP_ATR = 1.0    # 關鍵點至少離現價 1 個 ATR（太近的不算，2355 那種貼著收盤價的關鍵點就會跳過）
STOP_BUF_ATR = 0.75  # 停損要收盤站回（跌破）關鍵點再多 0.75 個 ATR 才算（2026-12-06：0.25 → 0.75，回測 75 種組合挑出來的；避免來回洗）
UP_FALLBACK = 1      # 上方找不到波段高點（創新高）時，用往回看範圍內的最高價（前高）當突破價：收盤站上前高＝再創新高就做多；下方找不到波段低點（創新低）不補，不追空
                     # （2026-12-06 使用者：空手時上下都要有價位；回測：補前高做多日線總報酬 7920 → 9263、5 分K −128 → +82，補前低追空反而變差）
KEY_LOOKBACK = {"daily": 60, "weekly": 52, "monthly": 36, "m1": 240, "m5": 108, "m10": 80, "m15": 60, "m30": 60, "m60": 60}   # 關鍵點往回看幾根（日線約 3 個月、5 分K 約 2 個交易日）

# 各週期自己的參數：日線 100 根 EMA（影片原版）；分K 都用 20 根 EMA（5 分K 是使用者指定的；1／10／15／30／60 分用 100 根，圖上的歷史根本不夠算——
# 例如 60 分K 要 100 根＝約 22 個交易日，會一直顯示「資料不足」，停損、關鍵點都畫不出來；2026-12-06 使用者：每個週期都要有）；週線 20 根（約 5 個月，跟日線 100 根差不多長）；月線 12 根（資料只有約 3 年＝36 根）
# 日線停損＝最近 15 天（含當天）的最低點（空單＝最高點），隔天盤中跌破（站上）就出場、出場價＝停損價（開盤就跳過去＝開盤價）；每天跟著移，也當停利。
# 2026-12-06 使用者＋回測（日線 850 檔一年，10／15／20／30 天比較）：15 天總獲利 1156 萬 → 1312 萬、本金報酬 30.2% → 35.5%、最大回落 15.1% → 10.8%。分K 不變（關鍵點 ∓ stopBuf 個 ATR，看收盤）。
# 2026-12-07 使用者（Trading Mind「價格＋成交量＋均線」影片，用成交量確認）＋回測（日線 698 檔約一年）：
# 做多加量的條件沒幫助（不看量 1470 筆平均 +9.08%、量 ≥ 1.5 倍 +9.31%，無量突破反而最好）→ 不加；
# 做空要「跌破那根的量 ≥ 前 20 根平均量 2 倍」：259 筆勝率 41%／平均 +1.20% → 67 筆勝率 52%／平均 +2.96%，前後兩半都變好 → 日線空單加上。分K 沒回測，不加。
VOL_N = 20
TF_PARAMS: dict[str, dict[str, Any]] = {
    "daily": {"stopDays": 15, "volShort": 2.0},
    "m1": {"emaN": 25}, "m5": {"emaN": 20}, "m10": {"emaN": 20}, "m15": {"emaN": 20}, "m30": {"emaN": 20}, "m60": {"emaN": 20},   # 1 分K 25 根（2026-12-08 使用者）
    "weekly": {"emaN": 20}, "monthly": {"emaN": 12},
}

PARAMS = {
    "emaN": EMA_N, "slopeN": SLOPE_N, "atrN": ATR_N, "slopeThr": SLOPE_THR, "slopeExit": SLOPE_EXIT,
    "confirm": CONFIRM_BARS, "pivotL": PIVOT_L, "exitBuf": EXIT_BUF_ATR, "stopKeyShort": STOP_KEY_SHORT, "stopKeyLong": STOP_KEY_LONG, "stopBuf": STOP_BUF_ATR, "keyNear": KEY_NEAR, "trail": TRAIL_STOP, "swing": SWING, "zzATR": ZZ_ATR, "keyGap": KEY_GAP_ATR, "upFallback": UP_FALLBACK,
    "stopDays": 0,   # >0：停損改「最近 N 天的最低／最高點、盤中破就出場」（日線 15，見 TF_PARAMS）；0：關鍵點 ∓ stopBuf 個 ATR、看收盤
    "volShort": 0,   # >0：空單進場那根的量要 ≥ 前 VOL_N 根平均量的幾倍（日線 2，見 TF_PARAMS）；沒給量（volumes=None）就不看
}


def vol_ratio(volumes: list[float] | None, i: int, n: int = VOL_N) -> float | None:
    """第 i 根的量是前 n 根平均量的幾倍；資料不夠或平均是 0（指數沒有量）回傳 None。"""
    if not volumes or i < n or i >= len(volumes):
        return None
    avg = _sum([float(v or 0) for v in volumes[i - n:i]]) / n
    return float(volumes[i] or 0) / avg if avg > 0 else None


def _vol_ok(volumes: list[float] | None, i: int, k: float) -> bool:
    """空單進場的量夠不夠：k＝0 或沒給量、或算不出平均（指數）都當夠。"""
    if not k or not volumes:
        return True
    r = vol_ratio(volumes, i)
    return r is None or r >= k


def _sum(values: list[float]) -> float:
    """照順序一個一個加（跟 JS 版一模一樣；Python 3.12 以後內建 sum 對小數用補償加法，結果會差在小數點後很多位）。"""
    total = 0.0
    for v in values:
        total += v
    return total


SIZE_RISK = 0.10   # 部位大小：停損越遠買越少，被停損時大約只賠「平常一筆」的 1 成（2026-12-06 使用者＋回測：本金報酬幾乎一樣，最慘一筆從賠 1.4 筆變 0.3 筆）


def size_tenths(price: float | None, stop: float | None, long_side: bool = True) -> tuple[int, float | None]:
    """建議買平常的幾成（1～10）＝1 成 ÷ 停損距離（最多 10 成），和停損距離（%）。停損距離＝現價跌（空單：漲）多少 % 會碰到停損。"""
    if not price or stop is None or price <= 0:
        return 10, None
    dist = (price - stop) / price if long_side else (stop - price) / price
    if dist <= 0:
        return 10, round(dist * 100, 1)
    return max(1, min(10, int(min(1.0, SIZE_RISK / dist) * 10 + 0.5))), round(dist * 100, 1)   # 四捨五入（跟 JS 的 Math.round 一樣，不用 Python 的銀行家進位）


def key_lookback(tf: str) -> int:
    return KEY_LOOKBACK.get(tf, 60)


def analyze(opens: list[float], highs: list[float], lows: list[float], closes: list[float], tf: str = "daily", params: dict[str, Any] | None = None,
            volumes: list[float] | None = None) -> dict[str, Any]:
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
    exit_px: list[float | None] = [None] * n   # 盤中停損出場那一根的出場價（日線 N 天停損；其他出場＝收盤價，這裡是 None）
    EN, SN, AN, L = P["emaN"], P["slopeN"], P["atrN"], P["pivotL"]
    if n < EN:
        return {"ema": ema, "atr": atr, "slope": slope, "dir": direction, "state": state, "keyUp": key_up, "keyDn": key_dn, "pos": pos, "stop": stop, "stopAt": stop_at, "events": events, "exitPx": exit_px, "params": P}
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
    # 波段高低點（2026-12-06 使用者：關鍵點要是「前一波」的高低點，不能貼著現價；回測 75 種組合挑出來的）：
    #   swing="zz"（預設）＝之字波段：從最高點回落 ≥ zzATR 個 ATR 才確認那個高點是一個波段高點（低點反之），跟網站「高低點價位」同一種概念；
    #   swing="pivot"＝舊的：左右各 L 根都沒有更高（低），第 j+L 根收盤才確認。
    lookback = key_lookback(tf)
    pos_now = 0
    entry_key: float | None = None   # 進場時被突破／跌破的關鍵點（停損基準，持有中會跟著最近的波段點走）
    sw_hi: list[tuple[int, float]] = []   # (極值那根, 價位)；確認了才放進來
    sw_lo: list[tuple[int, float]] = []
    zt, hi_i, lo_i, ext = 0, 0, 0, 0
    for i in range(n):
        if P["swing"] == "pivot":
            j = i - L
            if j - L >= 0:
                if highs[j] > max(highs[j - L:j]) and highs[j] >= max(highs[j + 1:j + L + 1]):
                    sw_hi.append((j, highs[j]))
                if lows[j] < min(lows[j - L:j]) and lows[j] <= min(lows[j + 1:j + L + 1]):
                    sw_lo.append((j, lows[j]))
        elif i >= 1:
            th = P["zzATR"] * atr[i] if atr[i] else None
            if zt == 0:
                if highs[i] > highs[hi_i]:
                    hi_i = i
                if lows[i] < lows[lo_i]:
                    lo_i = i
                if th is not None and hi_i > lo_i and highs[hi_i] - lows[lo_i] >= th:
                    sw_lo.append((lo_i, lows[lo_i])); zt = 1; ext = hi_i
                elif th is not None and lo_i > hi_i and highs[hi_i] - lows[lo_i] >= th:
                    sw_hi.append((hi_i, highs[hi_i])); zt = -1; ext = lo_i
            elif zt > 0:
                if highs[i] >= highs[ext]:
                    ext = i
                elif th is not None and highs[ext] - lows[i] >= th:
                    sw_hi.append((ext, highs[ext])); zt = -1; ext = i
            else:
                if lows[i] <= lows[ext]:
                    ext = i
                elif th is not None and highs[i] - lows[ext] >= th:
                    sw_lo.append((ext, lows[ext])); zt = 1; ext = i
        # 關鍵點：到這一根為止已確認、在往回看範圍內的波段點裡，離這一根收盤最近、而且至少隔 keyGap 個 ATR 的那一個（不會貼著現價）
        gap = P["keyGap"] * (atr[i] or 0)
        hs = [v for (k, v) in sw_hi if k >= i - lookback]
        ls = [v for (k, v) in sw_lo if k >= i - lookback]
        if P["keyNear"]:
            above = [h for h in hs if h > closes[i] + gap]
            below = [x for x in ls if x < closes[i] - gap]
            key_up[i] = min(above) if above else None
            key_dn[i] = max(below) if below else None
        else:
            key_up[i] = max(hs) if hs else None
            key_dn[i] = min(ls) if ls else None
        if P["upFallback"] and key_up[i] is None and i >= 1:   # 創新高：上方沒有波段高點 → 前高
            key_up[i] = max(highs[max(0, i - lookback + 1):i + 1])
        if ema[i] is None or slope[i] is None:
            pos[i] = pos_now
            stop[i] = entry_key if pos_now else None
            stop_at[i] = entry_key if pos_now else None
            continue
        # 出場（先處理，進場要等下一根）
        nd = P["stopDays"]
        if pos_now != 0 and nd and i >= nd:   # 日線：最近 N 天（到昨天）的最低／最高點，今天盤中跌破／站上就出場（先看這個）
            if pos_now == 1:
                s_px = min(lows[i - nd:i])
                px = opens[i] if opens[i] < s_px else s_px if lows[i] < s_px else None
            else:
                s_px = max(highs[i - nd:i])
                px = opens[i] if opens[i] > s_px else s_px if highs[i] > s_px else None
            if px is not None:
                events.append((i, "LX" if pos_now == 1 else "SX"))
                exit_px[i] = px
                pos_now = 0
        if pos_now == 1:
            buf = P["exitBuf"] * (atr[i] or 0)
            if closes[i] < ema[i] - buf or slope[i] <= P["slopeExit"] or (not nd and P["stopKeyLong"] and entry_key is not None and closes[i] < entry_key - P["stopBuf"] * (atr[i] or 0)):
                events.append((i, "LX"))
                pos_now = 0
        elif pos_now == -1:
            buf = P["exitBuf"] * (atr[i] or 0)
            if closes[i] > ema[i] + buf or slope[i] >= -P["slopeExit"] or (not nd and P["stopKeyShort"] and entry_key is not None and closes[i] > entry_key + P["stopBuf"] * (atr[i] or 0)):
                events.append((i, "SX"))
                pos_now = 0
        # 進場：用「前一根為止」的關鍵點（key_up[i-1]），這一根收盤才第一次站上／跌破
        if pos_now == 0 and i >= 1:
            ku, kd = key_up[i - 1], key_dn[i - 1]
            if state[i] == "bull" and ku is not None and closes[i] > ku and closes[i - 1] <= ku:
                events.append((i, "LE"))
                pos_now = 1
                entry_key = ku
            elif state[i] == "bear" and kd is not None and closes[i] < kd and closes[i - 1] >= kd and _vol_ok(volumes, i, P["volShort"]):
                events.append((i, "SE"))
                pos_now = -1
                entry_key = kd
        if P["trail"] and entry_key is not None:   # 停損跟著最近的波段點走（只往有利的方向）
            if pos_now == 1 and key_dn[i] is not None and key_dn[i] < closes[i]:
                entry_key = max(entry_key, key_dn[i])
            elif pos_now == -1 and key_up[i] is not None and key_up[i] > closes[i]:
                entry_key = min(entry_key, key_up[i])
        pos[i] = pos_now
        if pos_now and nd:   # 日線：停損＝最近 N 天（含今天）的最低／最高點＝明天盤中要守的價
            stop[i] = stop_at[i] = min(lows[max(0, i - nd + 1):i + 1]) if pos_now == 1 else max(highs[max(0, i - nd + 1):i + 1])
        else:
            stop[i] = entry_key if pos_now else None
            stop_at[i] = (entry_key + P["stopBuf"] * (atr[i] or 0) * (1 if pos_now == -1 else -1)) if pos_now and entry_key is not None else None
    return {"ema": ema, "atr": atr, "slope": slope, "dir": direction, "state": state, "keyUp": key_up, "keyDn": key_dn, "pos": pos, "stop": stop, "stopAt": stop_at, "events": events, "exitPx": exit_px, "params": P}


FALSE_WIN = 12   # 突破／跌破提醒線之後幾根內收盤又收回去，算假突破／假跌破


def watch(res: dict[str, Any], highs: list[float], lows: list[float], closes: list[float]) -> dict[str, Any]:
    """提醒線（2026-12-07 使用者：台指期夜盤價格明明碰到、穿過關鍵點，K 棒卻沒閃）。
    關鍵點規定離收盤至少 KEY_GAP_ATR 個 ATR，價格一靠近就跳到更遠的下一個波段點，所以幾乎碰不到。進出場規則不動；
    只有提醒改看「提醒線」：一條關鍵點出現後，價格靠近也不換，要等收盤穿過它（或出現更近的新關鍵點）才換。
    回傳 up／dn（每一根的提醒線）和 ev（每一根的事件，只在前一根空手時）：
      LE／SE＝進場；KU／KD＝收盤突破上方／跌破下方提醒線；FU／FD＝突破／跌破之後 FALSE_WIN 根內收盤又收回去（假突破／假跌破）；
      HU／HD＝影線碰到提醒線、收盤沒穿過。ev[i]＝(kind, 價位) 或 None。跟前端 mrlWatch 一樣。"""
    key_up, key_dn, pos = res["keyUp"], res["keyDn"], res["pos"]
    n = len(key_up)
    up: list[float | None] = [None] * n
    dn: list[float | None] = [None] * n
    ev: list[tuple[str, float] | None] = [None] * n
    ent = {i: k for i, k in res["events"] if k in ("LE", "SE")}
    bu: tuple[float, int] | None = None
    bd: tuple[float, int] | None = None
    for i in range(n):
        if i >= 1 and pos[i - 1] == 0:
            wu, wd, c, c0 = up[i - 1], dn[i - 1], closes[i], closes[i - 1]
            e: tuple[str, float] | None = None
            if ent.get(i) == "LE" and key_up[i - 1] is not None:
                e = ("LE", key_up[i - 1])
            elif ent.get(i) == "SE" and key_dn[i - 1] is not None:
                e = ("SE", key_dn[i - 1])
            elif wu is not None and c >= wu and c0 < wu:   # 收盤剛好等於提醒線也算站上／跌破（2026-12-08 使用者：台灣大收 125.5＝提醒線）
                e = ("KU", wu)
            elif wd is not None and c <= wd and c0 > wd:
                e = ("KD", wd)
            elif bu and i - bu[1] <= FALSE_WIN and c < bu[0] and c0 >= bu[0]:
                e = ("FU", bu[0])
            elif bd and i - bd[1] <= FALSE_WIN and c > bd[0] and c0 <= bd[0]:
                e = ("FD", bd[0])
            elif wu is not None and highs[i] >= wu:
                e = ("HU", wu)
            elif wd is not None and lows[i] <= wd:
                e = ("HD", wd)
            ev[i] = e
            if e:
                if e[0] == "KU":
                    bu = (e[1], i)
                elif e[0] == "KD":
                    bd = (e[1], i)
                elif e[0] == "FU":
                    bu = None
                elif e[0] == "FD":
                    bd = None
        if pos[i] != 0:
            bu = bd = None
        u, d = key_up[i], key_dn[i]
        if i >= 1:
            pu, pd = up[i - 1], dn[i - 1]
            if pu is not None and closes[i] < pu and (u is None or u > pu):   # 還沒收盤站上（等於也算站上）、新算的關鍵點又比較遠 → 繼續盯原來那條
                u = pu
            if pd is not None and closes[i] > pd and (d is None or d < pd):
                d = pd
        up[i], dn[i] = u, d
    return {"up": up, "dn": dn, "ev": ev}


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
    return {"bull": "目前偏多（等關鍵點突破）", "bear": "目前偏空（等關鍵點跌破）", "flat": "盤整：什麼都不做", "wait": "斜率有方向，價格還沒站穩均線"}.get(st, st)
