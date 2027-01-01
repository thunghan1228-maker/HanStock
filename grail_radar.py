"""飆股雷達（2026-10-07 使用者：照老師 App 的「飆股雷達」做一個，條件我們自己算）。

老師的飆股雷達是在固定時間跑嗨投資「紫殺」學院的四個選股聖杯（穿山鱷龍／黑龍短沖／小資利器之黑飛舞／飛龍戰法），
共 15 個邏輯，把名單貼上網站。聖杯只給結果、不公開條件，這裡的條件是用使用者截圖的嗨投資一個月名單
（9/7～10/6，每檔顯示最早符合那天）加上老師網站的全天名單，對全市場日K反推出來的近似條件。
第四版（RULES_VERSION 4，2026-10-12 晚上）再用老師 10/12 全名單微調幾個門檻（見 LOGICS 上面的說明）。
第五版（RULES_VERSION 5，2026-10-13 晚上）用老師 10/13 全名單（使用者截圖）再調七個門檻（同上）。
第八版（RULES_VERSION 8，2026-10-19 晚上）用老師 10/19 全名單（使用者截圖）再調（見 LOGICS 上面第八版說明）。
第二版（RULES_VERSION 2，2026-10-07 晚上）：使用者給了老師 10/07 的名單對答案，加上 10/01～10/06 四天一起重新校準
（CALIBRATION＝一個月名單＋五天全名單：嗨投資選的我們抓到幾成、我們選的有幾成在他們名單裡）。
主力籌碼（嗨投資的「主力買賣超」「1日σ／10日σ」）我們沒有全市場的資料，所以有幾個邏輯準度比較低。

時間點跟老師網站一樣（2026-10-13 使用者；10/08～10/13 曾經每個提早 10 分鐘）：
波段（穿山鱷龍、飛龍戰法）13:00、15:00＋收盤；
隔日沖（黑龍短沖 4 個含 R劍、黑飛舞家族）12:00、13:20、13:45。
- 盤中時間點：證交所 MIS 即時報價（跟首頁同一個來源）組出全市場今天到那一刻的K棒（開、高、低、現價、累積張數），
  接在官方日K後面算條件；那個時間點過了 SLOT_GRACE_MINUTES 分鐘還沒算到（例如剛好重新部署）就不補，留空。
  13:30 收盤以後的時間點（13:45、15:00）用的是收盤後的最後報價，晚一點算也一樣，所以當天都可以補。
- 收盤：官方日K（上市證交所、上櫃鏡像／Yahoo）到齊以後再用整根日K算一次「收盤」，往日名單也是這樣回推的。
名單上的均線分數跟老師一樣用「前一交易日收盤」的官網式 15 分（heilong_daily.score2，籌碼暴增雷達也是這套）。
條件改版（RULES_VERSION 變了）重新啟動時，存著的「收盤」名單全部用新條件重算。
全部是條件篩選，不是買賣建議。
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import urllib.parse
import urllib.request
from array import array
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Sequence

import ma20_retest
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from stock_groups import FUTURES_GONE, SPECIAL_GROUP_NAMES, STOCK_GROUPS
from trading_days import is_trading_day, previous_trading_day

logger = logging.getLogger("hanstock.grail_radar")
TW_TZ = timezone(timedelta(hours=8))
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
MIS_CHUNK = 80
MIS_WORKERS = 4
POLL_SECONDS = 15
SLOT_GRACE_MINUTES = 8          # 盤中時間點過了幾分鐘還沒算就不補（報價已經是後來的了）
AFTER_CLOSE_SLOT = "13:30"      # 這之後的時間點用收盤後報價，當天都能補
CLOSE_SLOT = "收盤"
CLOSE_FROM = (14, 30)           # 每天 14:30 起每 CLOSE_RETRY_SECONDS 試一次「收盤」（官方日K到齊才算）
CLOSE_RETRY_SECONDS = 15 * 60
CLOSE_FINAL_AFTER = (18, 0)     # 18:00 以後再算最後一次（上櫃 Yahoo 補的晚到）
HISTORY_CALENDAR_DAYS = 420     # MA240 要 240 根，日曆天抓寬一點
MIN_BARS = 131
BACKFILL_DAYS = max(0, int(os.getenv("HANSTOCK_GRAIL_RADAR_BACKFILL_DAYS", "20")))
TSE_DAY_MIN = 500
OTC_DAY_RATIO = 0.9
MA_PERIODS = (5, 10, 20, 60, 120, 240)
RULES_VERSION = 14              # 條件改了就加一：重新啟動時存著的「收盤」名單全部重算
# 2026-10-13 使用者：時間點改成跟老師一樣（10/08 起原本每個提早 10 分鐘：11:50／12:50／13:10／13:35／14:50）
SWING_TIMES = ["13:00", "15:00"]               # 波段：13:00、15:00（15:00 用收盤後的最後報價），另有官方日K的「收盤」
OVERNIGHT_TIMES = ["12:00", "13:20", "13:45"]  # 隔日沖：12:00、13:20、13:45（13:45 用收盤後的最後報價）

SAINTS = [
    {"id": 57, "name": "穿山鱷龍"},
    {"id": 32, "name": "黑龍短沖"},
    {"id": 24, "name": "小資利器之黑飛舞"},
    {"id": 30, "name": "飛龍戰法"},
    {"id": 901, "name": "自選・月線攻防（我們自己的條件，不是老師的）"},   # 2026-12-18 使用者：日線回測月線長紅站回（多）／反彈月線長黑跌回（空）
]


def _cross2022(f: dict[str, Any]) -> bool:
    return (f["pc_ma20"] <= 0 and f["c_ma20"] > 0 and f["c_ma5"] >= 0.58 and f["c_ma120"] >= 8.4 and f["dd60"] >= -15.5
            and f["run60"] >= 27.5 and f["ma60_slope5"] >= -0.8 and f["vol"] >= 1340 and f["h_ma20"] >= 0.96 and f["hiago60"] <= 35
            and f["c_ma240"] <= 100 and f["range"] >= 2.86 and f["v_v5"] <= 9.2 and f["ma60_slope"] >= 0 and f["bw"] <= 40.2
            and f["c_ma60"] >= 4.18)


def _breakred(f: dict[str, Any]) -> bool:
    return (f["body"] >= 0.2 and f["l_pl"] <= -0.1 and f["l_ma20"] <= 0 and f["h_ma20"] >= -1.8 and f["c_ma20"] <= 2.97
            and f["ma20_ma60"] >= 0.8 and f["c_m5_prev"] <= 0.4 and f["c_ma240"] >= 8 and f["dd60"] >= -19.4
            and f["vma5"] >= 262.5 and f["l_ma5"] <= -2.5 and f["chg"] >= -0.55 and f["close_pos"] >= 0.55
            and f["below_cnt20"] <= 12 and f["chg_3"] <= 3.4 and f["ma5_slope"] >= -1.7 and f["lshadow"] <= 4.98)


def _crossconv(f: dict[str, Any]) -> bool:
    common = -9 <= f["c_ma20"] <= -0.4 and f["h_ma20"] >= -2.5 and f["v_v5"] <= 1.1 and f["vma5"] >= 280 and f["ret3"] <= 0.55
    if not common:
        return False
    # 第一型（第三版）：整理很久的股（60 天高低差 31% 以內）在月線下量縮收斂
    if (f["ma20_ma60"] >= 1.8 and f["m5_m10"] <= -0.5 and f["ma10_slope"] <= -0.1 and f["v_pv"] <= 0.8 and f["v_v20"] <= 0.405
            and f["dd120"] >= -15.5 and f["run60"] <= 31 and f["ma20_slope5"] <= 1):
        return True
    # 第二型（第四版，2026-10-12 老師名單：運錩、李洲、創威、天虹都是漲過一段的強勢股）：
    # 月線比季線高 5% 以上、收盤還在季線上 3.5%，跌回月線下、5 日線掉到 10 日線下 1.7% 以上、量縮到 20 日均量 45% 以下
    return (f["ma20_ma60"] >= 5 and f["c_ma60"] >= 3.5 and f["m5_m10"] <= -1.7 and f["ma10_slope"] <= -0.05 and f["v_pv"] <= 1.0
            and f["v_v20"] <= 0.45 and f["dd120"] >= -35 and f["run60"] <= 80 and f["ma20_slope5"] <= 3.5)


def _rsword(f: dict[str, Any]) -> bool:
    return (f["hiago20"] == 0 and f["ushadow"] >= 2.062 and f["body"] >= 0.1 and f["chg"] <= 5 and f["c_ma20"] >= 5
            and f["ma20_slope5"] >= -2.1 and f["vol"] >= 1000)


def _xdragon(f: dict[str, Any]) -> bool:
    # 跌幅 7% 以內，或跌停鎖死（收在最低）也算（第七版：老師 10/15 收了國喬、雷笛克光學、中探針三檔跌停）
    # 第九版（老師 10/20：新鉅科、瀧澤科 5 日線只比昨天高 0.6～0.7%）：收黑跌 4% 以上、收在最低（沒有下影線）的，5 日線往上 0.59% 以上就算
    return (f["chg"] < 0 and (f["chg"] >= -7 or (f["chg"] <= -9.5 and f["close_pos"] <= 0.05)) and f["black"] and f["c_m5_prev"] >= 4.5
            and (f["ma5_slope"] >= 0.95 or (f["ma5_slope"] >= 0.59 and f["chg"] <= -4 and f["lshadow"] <= 0)) and f["l_ma5"] >= -0.2
            and f["hiago20"] <= 1 and f["range"] >= 4.2 and f["lshadow"] <= 2.9 and f["ma20_ma60"] >= -0.2
            and f["ma20_slope5"] >= -0.45 and f["c_ma60"] >= 2.7 and f["vol"] >= 2421)


def _panther(f: dict[str, Any]) -> bool:
    return (f["hiago120"] == 0 and f["body"] <= -0.5 and f["chg"] >= -10 and f["h_ph"] >= 3.9 and f["c_m5_prev"] >= 7.3 and f["ma5_ma20"] <= 29.7
            and f["vol"] >= 7000 and f["c_ma20"] <= 29.435 and f["newhi_cnt3"] >= 2)


def _shadow(f: dict[str, Any]) -> bool:
    return (f["lshadow"] >= 2.6 and not f["l_ge_pl"] and f["body"] <= 2.6 and f["chg"] >= -3 and f["c_ma5"] <= 0.66
            and f["z_min5"] >= 0.47 and f["c_ma60"] >= 8.6 and f["vol"] >= 950 and f["chg_max4"] >= 0 and f["v_v20"] >= 0.45
            and f["ma20_ma60"] <= 27.1 and f["ma5_slope"] <= 3 and f["chg_3"] <= 5.5)


def _bfw2021(f: dict[str, Any]) -> bool:
    return (f["prev_black"] and f["c_m5_prev"] >= 0.4 and f["hiago60"] <= 1 and f["newhi_cnt3"] >= 2 and not f["h_gt_ph"]
            and f["v_pv"] <= 1.1 and -9.5 <= f["body"] <= 6 and f["vol_prev"] >= 5000 and f["ret3"] >= -0.3 and f["run20"] >= 10
            and f["l_ma10"] <= 18 and f["hup_max20"] <= 16.3 and f["bw"] <= 62.605 and f["bw_min10"] >= 4.3
            and f["h_ma20"] >= 9.1 and f["above5_cnt3"] >= 3 and f["dd120"] >= -18.7)


def _bfw905(f: dict[str, Any]) -> bool:
    return (f["prev_black"] and f["hiago120"] <= 1 and f["vol_prev"] >= 5548 and f["hup_max20"] >= 7.8 and f["ma60_ma120"] >= -0.2
            and f["l_ma5"] >= -3.1 and f["below_cnt20"] <= 1 and f["vol"] <= 8810 and f["bw_min10"] <= 77.5 and f["body"] <= 6.5)


def _swordfw(f: dict[str, Any]) -> bool:
    return (f["pc_ma20"] >= 9.9 and f["v_pv"] <= 0.352 and not f["l_ge_pl"] and f["above5_cnt3"] == 3 and f["bw"] <= 71.8
            and f["vol"] >= 900 and f["body"] <= 2.8 and f["chg_2"] >= 4.9)


def _bfwfut(f: dict[str, Any]) -> bool:
    return (f["futures"] and f["newhi_cnt3"] >= 2 and f["h_ph"] <= -0.2 and f["bigred_cnt3"] >= 1 and f["v_v5"] <= 0.973
            and f["v_v20"] >= 0.3 and f["ret3_min"] >= -5 and f["chg_prev"] <= 3.7 and f["run60"] >= 18.8
            and f["hup_max20"] >= 3.3 and f["below_cnt10"] <= 2 and f["vma5"] >= 1748.8 and f["c_ma60"] >= 4.5)


def _fly3(f: dict[str, Any]) -> bool:
    return (f["nh60_2"] and f["launch_chg"] >= 4.5 and f["chg_prev"] <= 3.3 and f["ret3"] <= 12 and f["above5_cnt3"] == 3
            and f["vma5"] >= 297 and f["chg_3"] >= -0.78 and f["ma60_slope5"] >= 0 and f["h_ph"] <= 5.13 and f["l_ma20"] >= 2.9 and f["vol"] >= 203)


def _flyburst(f: dict[str, Any]) -> bool:
    return (f["hiago120"] == 0 and f["chg"] >= 7.0 and f["v_v5"] >= 2.5 and f["hup_max20"] <= 11.4 and f["bw_min10"] <= 24.2
            and f["vol"] >= 2200 and f["ma20_ma60"] >= 1.09 and f["c_m5_prev"] >= 1.5 and f["c_ma120"] <= 47.81)


def _flybreak(f: dict[str, Any]) -> bool:
    return (f["hiago60"] == 0 and f["chg"] >= 5.7 and f["close_pos"] >= 0.4 and f["chg_prev"] <= 3.5 and f["bw"] <= 25
            and f["c_ma120"] >= 7.2 and f["c_ma240"] >= 11.7 and f["ma60_slope"] >= 0.1 and f["vol"] >= 1180
            and f["range"] <= 12.5 and f["chg_2"] >= -2.5 and f["hiago120"] <= 118 and f["c_m5_prev"] <= 7.3)


def _red3(f: dict[str, Any]) -> bool:
    return (f["consec_red"] >= 3 and f["c_ma5"] >= 1.2 and f["c_ma20"] >= 5 and f["spread3"] <= 6.1
            and 0.47 <= f["close_pos"] <= 0.98 and f["chg_prev"] <= 12.6 and f["chg_max4"] <= 8.5 and f["dd60"] <= -1.6
            and f["c_ma240"] >= -1 and f["ma60_ma120"] >= -8.4 and f["vol"] >= 900 and f["z_min5"] <= 0.4 and f["ushadow"] <= 3.85
            and f["run20"] >= 11)


def _ma20pbred(f: dict[str, Any]) -> bool:
    """月線攻防（多）：條件的算式在 ma20_retest.py（跟回測同一份）；rt 是那邊算的特徵，不夠資料或成交值太小就是 None。"""
    rt = f.get("rt")
    return bool(rt) and ma20_retest.long_hit(rt)


def _ma20bkblack(f: dict[str, Any]) -> bool:
    rt = f.get("rt")
    return bool(rt) and ma20_retest.short_hit(rt)


# 名稱照老師網站；時間點跟老師一樣（波段 13:00、15:00＋收盤，隔日沖 12:00／13:20／13:45；R劍照他現在的頁面算隔日沖）；
# desc 是我們反推的條件（給頁面「條件說明」用）；calibration＝第三版對答案（一個月嗨投資名單＋老師 10/01～10/08 六天全名單）。
# 第三版（2026-10-08）：從第二版出發重調，門檻往寬的方向留邊（分數幾乎不掉就放寬，不卡在某一天剛好的邊上）；
# 輪流拿掉一天調、用那天驗：六天平均抓到老師 79%、我們名單 79% 跟他一樣（第二版在沒看過的 10/08 是 73%／60%）。
# 第四版（2026-10-12 晚上，使用者給老師 10/12 全名單）：第三版在 10/12 抓到 56/76（74%）、我們 80 檔裡 56 檔跟他一樣（70%）；
# 只改「10/12 漏掉、又不會把 9/14～10/08 往日名單改亂」的門檻：穿惡（航運股 60 日高點在 31～32 天前、量 7～8 倍 → 放寬到 35 天、9 倍；
# 60 天高低差 27.5% 以上，排掉華南金／國泰金這種漲幅小的）、突破惡紅（月線比季線 0.8%）、即將穿惡加第二型（強勢股回月線下）、
# 黑飛舞 2021 不收長紅、黑飛舞股期單日跌幅 5%、飛龍突破振幅 12.5%。改完 10/12 抓到 68/76（89%）、準 68/90（76%），
# 往日 17 天 912 檔只多 14 檔、少 1 檔。calibration 數字還是第三版六天的（10/12 一天太少，不重算）。
# 第五版（2026-10-13 晚上，使用者給老師 10/13 全名單截圖、時間點改成跟老師一樣）：第四版在 10/13 抓到 49/61（80%）、準 49/70（70%）；
# 一樣只改「10/13 漏掉或多出來、又不會把 10/12 和往日名單改亂」的門檻：穿惡（天鈺：半年線上 8.4%、最高過月線 1.6%）、突破惡紅（收在振幅 55%）、
# 極限黑龍不收跌超過 7% 的、超黑豹不收跌超過 3% 的（老師 10/13 沒有全友、台表科）、神下影近 4 天有一天沒跌就算（南電）、
# 黑飛舞 2021 最窄帶寬 6.3%（松瑞藥）、飛龍紅爆量 2850 張（敦陽科）。改完 10/13 抓到 54/61（89%）、準 54/71（76%），10/12 不變（68/76），
# 往日 17 天 925 檔多 13 檔、少 14 檔。三日飛龍、極限黑龍、劍飛舞還有幾檔對不起來，但再調會把往日名單改亂，先不動。
# 第六版（2026-10-14 晚上，使用者給老師 10/14 全名單截圖）：第五版在 10/14 抓到 51/67（76%）、準 51/78（65%）；R劍 21/21 全中。
# 這次 10/12、10/13、10/14 三天一起調（每個條件只在「三天加起來比較好、往日名單不大亂」才改）：突破惡紅低點跌破 5 日線 2.5%、
# 極限黑龍振幅 4.2%／下影 2.9%、超黑豹昨收在 5 日線上 11.9%、神下影收盤最多在 5 日線上 0.66%／月線上 0.47 個標準差（台嘉碩）、
# 黑飛舞 2021 離 120 日高點 15.9% 以內、三日飛龍季線 5 天內沒往下彎、三天前跌 0.56% 以內（泰鼎）、飛龍紅爆超出布林上緣 11.4%（國喬）、
# 飛龍突破半年線上 7.2%（台玻）、三紅劍收在振幅 47% 以上。改完 10/14 抓到 55/67（82%）、準 55/74（74%）；10/13 54/61、準 54/65（原 54/71）；
# 10/12 67/76（少 1 檔）、準 67/74（原 68/89）；往日 17 天 909 檔變動 64 檔。三日飛龍 10/14 還有 6 檔（昨天大漲的台亞、海德威、鈺鎧等）
# 對不起來——放寬「昨天漲 3.3% 以內」會讓 10/12、10/13 多出更多不是老師的，先不動。
# 第七版（2026-10-15 晚上，使用者給老師 10/15 全名單截圖、飆股雷達版面改回老師樣式）：第六版在 10/15 抓到 31/48（65%）、準 31/44（70%）；
# 10/12～10/15 四天一起調（每條只在「四天加起來比較好、往日名單不大亂」才改）：穿惡收在 5 日線上 0.58%（驊宏資）、突破惡紅離 60 日高點 13.1% 以內、
# 極限黑龍跌停鎖死也算（國喬、雷笛克光學、中探針；10/13 的全友跌 7.03% 但沒鎖死，照樣不收）、黑飛舞 2021 布林上緣 16.3%（晉泰）、
# 黑飛舞 905 布林上緣 7.8%（天品）而且近 20 天都在月線上、三日飛龍今天最高沒比昨天高超過 5.13%、飛龍紅爆漲 7.1% 以上、
# 飛龍突破量 1180 張以上（拿掉「昨天有量」那條）。改完 10/15 抓到 37/48（77%）、準 37/46（80%）；10/12 67/76、準 67/72（原 67/74）；
# 10/13 54/61、準 54/63（原 54/65）；10/14 54/67（少 1 檔）、準 54/68（原 55/73）；往日 17 天 866 檔變動 33 檔。
# 還對不起來的：三日飛龍華南金（發動那天漲 4.04%）、玉晶光／意藍（近 3 天有一天收在 5 日線下）、超黑豹競國（不是長黑），再調會把往日改亂，先不動。
# 第八版（2026-10-19 晚上，使用者給老師 10/19 全名單截圖）：第七版在 10/19 只抓到 22/48（46%）、準 22/40（55%）；
# 10/12～10/15＋10/19 五天一起調（每條只在「五天加起來比較好、往日 18 天名單不大亂」才改）：突破惡紅離 60 日高點放到 19.4%
# （長興、光鼎、雷科、金居、高力都回檔 15～19%）並補兩條擋掉多出來的（三天前漲不到 3.4%、5 日線一天最多彎 1.7%）、
# 飛龍紅爆量 2200 張／月線比季線高 1.2%（威鋒電子）、飛龍突破比年線高 11.7%（瀧澤科）、黑飛舞 2021 近 3 天漲幅不低於 -0.3%（台表科）、
# 三日飛龍加「最低離月線 2.9% 以上」（少兩檔不是老師的）。改完 10/19 抓到 30/48（62%）、準 30/44（68%）；
# 10/12 68/76、10/13 54/61、10/14 56/67、10/15 37/48 都沒有變差；往日 18 天 893 檔變動 19 檔。
# 還對不起來的：即將穿惡(收斂) 三檔全漏（榮星、台嘉碩、聯合再生，月線 5 天漲幅都超過 2%）、三日飛龍昨天大漲的（競國、鏵友益；放寬會多出一堆）、
# 神下影（騰輝跌 4.9%、澤米跌 3.3%）、超黑豹華經（跌 3.5%、昨收只在 5 日線上 8.8%）、三紅劍（聯詠、威潤）、黑飛舞股期中環，再調會把往日改亂，先不動。
# 第九版（2026-10-20 晚上，使用者給老師 10/20 全名單截圖）：第八版在 10/20 抓到 27/43、多 5 檔（飆股雷達隔日沖 13:45、波段 15:00 對老師）；
# 10/12～10/15＋10/19＋10/20 六天一起調，只改「老師名單多抓到、往日 18 天名單不亂」的：極限黑龍收黑跌 4% 以上又收在最低的，5 日線往上放寬到 0.59%
# （新鉅科、瀧澤科、10/13 創控；一樣條件下多出來的國光生、擎邦、澤米都不是跌 4% 以上收最低）、飛龍紅爆月線比季線高 1.09%（宏正 1.097%）、
# 超黑豹收長黑放寬到 1.28%（富喬）、神下影加「近 3 天漲幅 5.5% 以內」（6 天裡少 3 檔不是老師的、沒有少老師的）。
# 還對不起來的：即將穿惡(收斂) 13:00 老師 10 檔（永擎、台嘉碩、千興、福邦證、榮星、漢磊、新鋼、東鹼、彩晶、新唐）我們一檔都沒中——這 10 檔大多是
# 「漲過一段回到月線下」的強勢股，離 120 日高點、60 日漲幅、月線斜率都超過第二型的門檻，15:00 又因量放大而消失，盤中量縮的算法還沒對上；
# 即將突破惡(紅) 光頡（4 條不合）、波段穿惡營邦（收在 5 日線上只有 0.17%）、三日飛龍視陽（發動日只漲 3.4%）、黑飛舞聯光通、神下影天品、
# 極限黑龍保勝光學（昨收只在 5 日線上 2.3%），再調會把往日改亂，先不動。
# 第十版（2026-10-22 晚上，使用者給老師 10/22 全名單截圖）：第九版在 10/22 只抓到 23/37（62%）、多 11 檔（波段 15:00、隔日沖 13:45 對老師）；
# 10/12～10/15＋10/19＋10/20＋10/22 七天一起調，只改「老師名單多抓到、往日 18 天名單不亂」的：穿惡量比 5 日均量放寬到 9.1 倍（麗臺 9.009）、
# 極限黑龍跌停鎖死放寬成「收在最低 5% 內」（詠昇跌 9.81%、收在最低 0.5%）＋收盤比季線高放寬到 2.7%（緯創 2.79%）、
# 黑飛舞 2021 離 120 日高點放寬到 18.7%（力致 18.59%；往日多 3 檔）、突破惡紅收盤比年線高 8% 以上（老師歷來名單都在 10.6% 以上，擋掉 10/22 的 2607，往日不變）。
# 還對不起來的：超黑豹 10/22 三檔全漏（濱川昨收在 5 日線上只有 8.2%、騰輝跌 7.3%、意藍跌停 9.8%，放寬就多一倍以上不是老師的，應該是主力籌碼條件）、
# 三日飛龍漏 4 檔（力致三天前跌 3.4%、競國發動日只漲 3.8%、訊映昨天漲 6.5%、騰雲 5 日均量只有 245 張）每條放寬都會多出一堆、
# 三紅劍小波段漏神基、大立、即將穿惡(收斂) 漏宏遠證（離 120 日高點 28.5%、量比 20 日均量 52%）、極限黑龍多臻鼎-KY、威鋒電子，先不動。
# 第十一版（2026-11-04 晚上，使用者給老師 11/04 全名單截圖：波段 15:00 20 筆、隔日沖 13:45 5 筆）：第十版在 11/04 抓到 10/20（50%）、準 10/19（53%）、隔日沖 1/5。
# 10/12～10/15＋10/19＋10/20＋10/22＋11/04 八天一起調（自動試過每條的每個門檻，只留「老師名單一檔不少、多出來的減少、往日 25 天名單變動很少」的）：
# 穿惡量放寬到 1462 張（11/04 上品 1114 張、10/22 一檔，都不是老師的）、突破惡紅加「下影線 4.98% 以內」（11/04 多的 3 檔，往日只動 1 檔）、
# 極限黑龍量 2421 張（10/13、10/22 各多 1 檔不是老師的）、三日飛龍今天量 203 張以上（四天各多 1 檔不是老師的）＋三天前跌 0.78% 以內（10/14 的 6548）。
# 改完八天合計抓到 310/394（78.7%）、準 310/363（85.4%）（原 309/394、準 309/373＝82.8%）；往日 25 天名單共變動 30 檔（穿惡 9、極限黑龍 11、三日飛龍 9、突破惡紅 1）。
# 11/04 還對不起來的：即將突破惡(紅) 老師 11 檔我們中 6（漏東和鋼鐵、春源、敬鵬、立端、裕慶-KY，每檔各卡 1～2 條，放寬任何一條都會多出一堆）、
# 波段穿惡漏廣宇（半年線上 7.03%、門檻 8.4%）、邁達特（三條都差一點）、三日飛龍漏訊達、明遠精密、高僑（近 3 天有一天收在 5 日線下）、
# 超黑豹強新（跌 5.56%，門檻 3%）、神下影濱川（月線比季線高 36%）、黑飛舞 2021／905 華經（今天收紅 7.6%、量 23820 張）——都是單檔，再調會把往日改亂，先不動。
# 第十二版（2026-11-05 晚上，使用者給老師 11/05 全名單截圖：波段 15:00、隔日沖 13:45）：第十一版（11/04 校準的，11/05 是沒看過的一天）在 11/05 對 15 個邏輯 14 個完全一樣，
# 只剩三處不同：超黑豹老師 3 檔（佳大 -3.11%、麗臺 -4.40%、力新 -6.98%）我們一檔都沒中、波段穿惡漏玉山金（收在 5 日線下 0.4%，不在條件裡）、極限黑龍多華經。
# 超黑豹本來就是最不準的一個（九個對照日老師 13 檔我們只中 4 檔）：13 檔老師名單的共同點是創 120 日新高、收黑、最高比昨天高 4% 以上、量 7000 張以上、收盤離月線 29.4% 以內、
# 近 3 天至少 2 天創 20 日新高；原本「跌幅 3% 以內」「昨天離 5 日線 11.9% 以上」兩條把 11/05 三檔全擋掉（老師的跌 3.1～9.8%、昨天離 5 日線 7.4～17%）。
# 放寬成跌幅 10% 以內、昨天離 5 日線 7.3% 以上、黑K只要收比開低 0.5%（富邦、世芯這類小黑K也算）、最高比昨天高 3.9%（麗臺 4.0%）、量 7000 張（誠品類最小 7370 張），
# 再自動試出多兩條才留得住準度：近 3 天 ≥2 天創 20 日新高、收盤離月線 29.4% 以內。九個對照日老師 13 檔全中（原本 4 檔）、多出 3 檔（原本多 1 檔）；往日 25 天名單共 19 檔（原 12 檔）。
# 還對不起來的：玉山金（穿惡，今天平盤、收在 5 日線下 0.4%、振幅 2.73%，兩條都差一點，放寬會多出一堆）、極限黑龍多華經（老師 11/05 沒有）——單檔，先不動。
# 第十三版（2026-11-11 晚上，使用者給老師 11/11 全名單截圖：波段 15:00、隔日沖 13:45）：11/11 是沒看過的一天，第十二版在 15 個邏輯裡 8 個完全一樣，
# 對不起來的幾個都是「老師名單裡某檔只差一條」，直接對全市場 1990 檔日K一條一條看：穿惡老師 10 檔我們只中 3 檔，漏的 7 檔每檔各只卡一條——
# 最高超過月線只有 1.0%（台化 1.02%、富邦金 1.13%，門檻 1.6%）、布林帶寬 30.0%／36.1%／40.2%（創意、漢達、營邦，門檻 29.3%）、量 1384 張（天鈺，門檻 1462）、
# 量比 5 日均量 9.13 倍（精材，門檻 9.1）。這些門檻本來就是「當時老師名單裡看到的極端值」，現在看到更極端的老師名單，就放寬到剛好含進去：
# 最高超過月線 1.0%、帶寬 40.2%、量 1380 張、量比 9.2 倍；11/11 穿惡變成老師 10 檔全中、多 1 檔（建榮，本來就多）。
# 往日 16 天名單多出 16 檔（10/20～11/10，約每天 1 檔，沒有老師名單可對，只能先這樣）。
# 即將突破惡(紅) 老師只有台灣大（最高比月線低 1.79%，門檻 −1.6%）→ 放寬到 −1.8%（往日只多 1 檔）；老師沒有的四檔金融股（富邦金、國泰金、玉山金、中信金）還是在我們名單裡，
# 試過下影線、漲幅上限都分不開、會把往日名單砍掉三分之一以上，先不動。
# 黑飛舞 905 老師的廣寰科今天量 8805 張（門檻 8420）→ 8810；三紅劍小波段晉泰 5/10/20 日線糾結 6.02%（門檻 5.8）→ 6.1，兩條往日名單都不變。
# 還對不起來的：三日飛龍智捷（三條都差：3 天漲 16.6%、5 日均量 189 張、最高比昨天高 6.6%）、三紅劍長榮航（離 60 日高點只差 0.2%、收盤離月線標準差 0.83，兩條都不合）、
# 隔日沖 12:00 時間點的台灣虎航（R劍）、欣陸（極限黑龍）、強新（黑飛舞 905）是盤中那一刻的價，收盤後回頭算不出來。
# 第十四版（2026-11-13，使用者給老師 11/13 名單截圖：波段 13:00、隔日沖 12:00／13:20／13:45）：11/13 是沒看過的一天，第十三版用收盤價重算
# 15 個邏輯 8 個跟老師一樣（R劍、超黑豹、飛龍突破、神下影、劍飛舞、飛龍紅爆、突破惡紅、收斂），對不起來的一樣是「老師名單某檔只差一條」：
# 黑飛舞 2021 老師 5 檔我們中 2（濱川今天跌 9.5% 長黑、華航昨收只在 5 日線上 1.74%／近 10 天最窄帶寬 4.35%、邁達特昨收在 5 日線上 0.44%）
# → 昨收在 5 日線上 0.4%、長黑放到 9.5%、最窄帶寬 4.3%，5 檔全中、多 1 檔（旺玖，三日飛龍老師有、黑飛舞沒有）；往日 21 天多 2 檔。
# 黑飛舞 905 達航科技近 20 天有 1 天收在月線下 → 放寬到 1 天（往日多 2 檔：同一檔 6148 兩天）；撼訊（8 天在月線下）、濱川（三條不合）不硬放。
# 黑飛舞(股期) 華航 60 天高低差只有 18.9%（門檻 40.5%）→ 18.8%（往日多 3 檔）；極限黑龍大眾控、泰鼎-KY 月線 5 天內是平的／小彎 0.43%
# （門檻要往上 0.1%）→ 最多下彎 0.45%（往日多 1 檔），8 檔全中；穿惡上海商銀最高只過月線 0.968%、達發量 1346 張（老師 13:00 那時的量）
# → 0.96%、1340 張（往日不變），老師 5 檔中 4（旺旺保 13:00 量只有 1013 張，放到這麼低 11/04 上品這類老師沒有的會跑進來，不放）。
# 還對不起來的：三日飛龍多東台、6870（月線 5 天漲 11～14%、上影線 5～9%，比老師那 11 檔都大，但加條件會把往日名單砍掉 6～35 檔，先不動）、
# 三紅劍誠美材（收盤價是 13:00 那一刻的，收盤後回頭算收在振幅 36%、上影 6%）、多旺旺保；隔日沖 12:00／13:20 時間點盤中那一刻的價收盤後算不出來。
LOGICS: list[dict[str, Any]] = [
    {"key": "cross2022", "saintId": 57, "name": "波段穿惡2022版本", "kind": "波段", "rule": _cross2022, "times": SWING_TIMES,
     "desc": "穿惡：昨天收在月線（20日線）下、今天收盤站回月線，收在 5 日線上 0.58% 以上、最高超過月線 0.96%、振幅 2.86% 以上；"
             "60 日高點在最近 35 天內、前 60 天高低差 27.5% 以上（第一波）、離 60 日高點回檔 15.5% 以內；"
             "收盤比季線高 4.18%、比半年線高 8.4% 以上、但沒超過年線一倍；季線沒有往下彎；布林帶寬 40.2% 以內；"
             "量 1340 張以上、不到 5 日均量 9.2 倍。",
     "calibration": {"recall": 86, "precision": 90}},
    {"key": "breakred", "saintId": 57, "name": "即將突破惡(紅)", "kind": "波段", "rule": _breakred, "times": SWING_TIMES,
     "desc": "回測月線收紅：今天收紅K（收比開高 0.2% 以上）、跌幅 0.55% 以內、收在當天振幅 55% 以上；"
             "低點跌破昨天低點、跌破 5 日線 2.5% 以上、碰到月線，最高不低於月線 −1.8%、收盤在月線 +2.97% 以內；"
             "昨天收盤在 5 日線 +0.4% 以內、下影線 4.98% 以內；"
             "月線比季線高 0.8% 以上、收盤比年線高 8% 以上、離 60 日高點 19.4% 以內、近 20 天收在月線下最多 12 天；"
             "三天前漲不到 3.4%、5 日線一天最多往下彎 1.7%；5 日均量 262.5 張以上。",
     "calibration": {"recall": 75, "precision": 73}},
    {"key": "crossconv", "saintId": 57, "name": "即將穿惡(收斂)", "kind": "波段", "rule": _crossconv, "times": SWING_TIMES,
     "desc": "月線下量縮收斂：收在月線下 0.4%～9%、最高離月線不到 2.5%、不到 5 日均量 1.1 倍（5 日均量 280 張以上）、近 3 天漲不到 0.55%，再符合下面其中一型——"
             "第一型（整理很久的）：5 日線在 10 日線下 0.5% 以上、10 日線往下彎、月線 5 天內漲不到 1%；"
             "量比昨天縮到 8 成以下、不到 20 日均量 40.5%；月線比季線高 1.8% 以上、離 120 日高點 15.5% 以內、60 天高低差 31% 以內。"
             "第二型（漲過一段的強勢股回到月線下）：月線比季線高 5% 以上、收盤還在季線上 3.5%、5 日線在 10 日線下 1.7% 以上、10 日線往下彎；"
             "量沒比昨天多、不到 20 日均量 45%；月線 5 天內漲不到 3.5%、離 120 日高點 35% 以內、60 天高低差 80% 以內。",
     "calibration": {"recall": 62, "precision": 100}},
    {"key": "rsword", "saintId": 32, "name": "隔日沖-R劍", "kind": "隔日沖", "rule": _rsword, "times": OVERNIGHT_TIMES,
     "desc": "創 20 日新高的紅K長上影（R劍）：今天最高是 20 日新高、上影線 2.06% 以上、收紅、漲幅 5% 以內；"
             "收盤比月線高 5% 以上、月線 5 天內下彎不到 2.1%；量 1000 張以上。",
     "calibration": {"recall": 100, "precision": 97}},
    {"key": "xdragon", "saintId": 32, "name": "隔日沖-極限黑龍", "kind": "隔日沖", "rule": _xdragon, "times": OVERNIGHT_TIMES,
     "desc": "強勢股換手收黑：今天收黑K而且下跌（跌幅 7% 以內，或跌停鎖死／收在最低 5% 內）、低點最多跌破 5 日線 0.2%、振幅 4.2% 以上、下影線 2.9% 以內；"
             "昨天收盤在 5 日線上 4.5% 以上、5 日線還在往上（比昨天高 0.95% 以上；收黑跌 4% 以上又收在最低的，0.59% 以上就算）、20 日新高在今天或昨天；"
             "月線最多比季線低 0.2%、5 天內最多往下彎 0.45%、收盤比季線高 2.7% 以上；量 2421 張以上。",
     "calibration": {"recall": 97, "precision": 88}},
    {"key": "panther", "saintId": 32, "name": "超黑豹2023版", "kind": "隔日沖", "rule": _panther, "times": OVERNIGHT_TIMES,
     "desc": "創 120 日新高的黑K：今天最高是 120 日新高、比昨天最高再高 3.9% 以上，但收黑（收比開低 0.5% 以上）、跌幅 10% 以內；"
             "昨天收盤在 5 日線上 7.3% 以上、5 日線離月線 29.7% 以內、收盤離月線 29.4% 以內；近 3 天至少 2 天創 20 日新高；"
             "量 7000 張以上。",
     "calibration": {"recall": 100, "precision": 81}},
    {"key": "shadow", "saintId": 32, "name": "隔日沖-神下影", "kind": "隔日沖", "rule": _shadow, "times": OVERNIGHT_TIMES,
     "desc": "強勢股長下影：下影線 2.6% 以上、低點跌破昨天低點、實體 2.6% 以內、跌幅 3% 以內、收盤最多在 5 日線上 0.66%、5 日線一天漲不到 3%；"
             "近 5 天收盤都在月線上方（至少 0.47 個標準差）、近 4 天有一天沒跌、收盤比季線高 8.6% 以上、月線離季線 27.1% 以內；"
             "量 950 張以上、有 20 日均量 45%、近 3 天漲幅 5.5% 以內。",
     "calibration": {"recall": 89, "precision": 89}},
    {"key": "bfw2021", "saintId": 24, "name": "黑飛舞小波段2021版", "kind": "隔日沖", "rule": _bfw2021, "times": OVERNIGHT_TIMES,
     "desc": "黑飛舞：昨天收黑K而且大量（5000 張以上），但收盤還在 5 日線上 0.4% 以上；"
             "今天最高沒超過昨天、量最多是昨天 1.1 倍、不是長黑（收比開低 9.5% 以內）也不是長紅（收比開高 6% 以內）；"
             "60 日新高在今天或昨天、近 3 天有 2 天創 20 日新高、近 3 天都收在 5 日線上、3 天漲幅不低於 -0.3%；"
             "最高比月線高 9.1% 以上、低點離 10 日線 18% 以內、離 120 日高點 18.7% 以內；"
             "20 天高低差 10% 以上、近 20 天最多超出布林上緣 16.3%、布林帶寬 62.6% 以內、近 10 天最窄帶寬 4.3% 以上。",
     "calibration": {"recall": 91, "precision": 100}},
    {"key": "bfw905", "saintId": 24, "name": "黑飛舞905", "kind": "隔日沖", "rule": _bfw905, "times": OVERNIGHT_TIMES,
     "desc": "黑飛舞 905：昨天收黑K而且大量（5548 張以上）、120 日新高在今天或昨天；"
             "今天量 8810 張以內、實體紅K 6.5% 以內；"
             "近 20 天曾超出布林上緣 7.8% 以上、近 10 天最窄帶寬 77.5% 以內；季線最多比半年線低 0.2%；"
             "今天低點離 5 日線 3.1% 以內；近 20 天最多 1 天收在月線下。",
     "calibration": {"recall": 80, "precision": 100}},
    {"key": "swordfw", "saintId": 24, "name": "隔日沖-劍飛舞", "kind": "隔日沖", "rule": _swordfw, "times": OVERNIGHT_TIMES,
     "desc": "劍飛舞：兩天前漲 4.9% 以上、昨天收盤比月線高 9.9% 以上（很強）；"
             "今天量急縮到昨天 35.2% 以下、低點跌破昨天低點、實體 2.8% 以內，但近 3 天都收在 5 日線上；"
             "布林帶寬 71.8% 以內；量 900 張以上。",
     "calibration": {"recall": 97, "precision": 100}},
    {"key": "bfwfut", "saintId": 24, "name": "黑飛舞(股期)", "kind": "隔日沖", "rule": _bfwfut, "times": OVERNIGHT_TIMES,
     "desc": "有股票期貨的股票：近 3 天有 2 天創 20 日新高、今天最高比昨天低 0.2% 以上（不再創高）、近 3 天有一根 3% 以上的紅K；"
             "量不到 5 日均量 97.3% 但有 20 日均量 3 成、5 日均量 1748.8 張以上；"
             "近 3 天單日跌幅都在 5% 以內、昨天漲 3.7% 以內；"
             "收盤比季線高 4.5% 以上、60 天高低差 18.8% 以上、近 20 天曾衝出布林上緣 3.3% 以上、近 10 天最多 2 天收在月線下。",
     "calibration": {"recall": 85, "precision": 100}},
    {"key": "fly3", "saintId": 30, "name": "三日飛龍", "kind": "波段", "rule": _fly3, "times": SWING_TIMES,
     "desc": "三日飛龍：兩天前創 60 日新高，而且兩、三天前有一天漲 4.5% 以上（發動）、三天前沒跌超過 0.56%、季線 5 天內沒往下彎；"
             "之後整理：昨天漲 3.3% 以內、今天最高沒比昨天高超過 5.13%、今天最低離月線 2.9% 以上、3 天漲幅 12% 以內、近 3 天都收在 5 日線上；5 日均量 297 張以上、今天量 203 張以上。",
     "calibration": {"recall": 84, "precision": 79}},
    {"key": "flyburst", "saintId": 30, "name": "飛龍紅爆2022版", "kind": "波段", "rule": _flyburst, "times": SWING_TIMES,
     "desc": "飛龍紅爆：今天最高是 120 日新高、漲 7% 以上、爆量（5 日均量 2.5 倍以上、2200 張以上）；"
             "昨天收盤在 5 日線上 1.5% 以上、月線比季線高 1.09% 以上、收盤離半年線 47.81% 以內；"
             "近 10 天布林帶寬曾縮到 24.2% 以內（從整理區噴出）、近 20 天最多超出布林上緣 11.4%。",
     "calibration": {"recall": 100, "precision": 100}},
    {"key": "flybreak", "saintId": 30, "name": "飛龍突破2023版", "kind": "波段", "rule": _flybreak, "times": SWING_TIMES,
     "desc": "飛龍突破：今天最高是 60 日新高、漲 5.7% 以上（漲停也算）、振幅 12.5% 以內、收在當天振幅 4 成以上；"
             "昨天漲 3.5% 以內、昨收離 5 日線 7.3% 以內、兩天前跌幅 2.5% 以內；"
             "布林帶寬 25% 以內（從整理區突破）；"
             "收盤比半年線高 7.2%、比年線高 11.7% 以上、季線往上；量 1180 張以上（另有一條很寬的條件：120 日高點不在最舊那一天）。",
     "calibration": {"recall": 100, "precision": 96}},
    {"key": "red3", "saintId": 30, "name": "三紅劍小波段", "kind": "波段", "rule": _red3, "times": SWING_TIMES,
     "desc": "三紅劍：連續 3 天以上收紅K、收在 5 日線上 1.2%、月線上 5% 以上；"
             "5/10/20 日線糾結在 6.1% 以內、近 5 天有一天收盤離月線不到 0.4 個標準差（剛從月線附近上來）；"
             "收在當天振幅 47%～98%、上影線 3.85% 以內、昨天漲 12.6% 以內、近 4 天沒有單日漲 8.5% 以上；"
             "20 天高低差 11% 以上、離 60 日高點至少回 1.6%、收盤最多低於年線 1%、季線沒有比半年線低超過 8.4%；"
             "量 900 張以上。",
     "calibration": {"recall": 88, "precision": 91}},
    # ── 我們自己的條件（2026-12-18 使用者：日線 20MA 往上時回測月線、一根長紅站回；空方正好相反）。不是老師的名單、沒有「對答案」，
    #    calibration 放 None，改用 bt 寫回測結果（近 3 年全市場，scripts/ma20_retest_backtest.py）。盤中用現價當暫定收盤、收盤才算數。
    {"key": "ma20pbred", "saintId": 901, "name": "月線回測長紅站回（多）", "kind": "波段", "rule": _ma20pbred, "times": SWING_TIMES,
     "own": True, "side": "long",
     "desc": "日線 20MA 往上（5 天漲 0.3% 以上、今天也比昨天高）；近 10 天收盤曾離月線 3% 以上（先在月線上面）、近 3 天最低價碰到月線或離月線不到 1.5%、"
             "昨收離月線不超過 2%（昨天還在回檔裡）；今天收紅 K、實體 2% 以上、收盤站上月線 0.3% 以上、而且是回檔後第一根紅 K。"
             "不管盤中有沒有跌破月線、影線多長，只看收盤。近 20 日均成交值 3,000 萬以上、股價 10 元以上。盤中用現價當暫定收盤（未定版，收盤才算數）。",
     "bt": "回測（近 3 年全市場、6,127 次訊號、隔天開盤進、扣成本）：抱 1／3／5／10 天平均 −0.7／−0.8／−0.6／−0.2%，"
           "跟同一天全市場平均比差 −0.1／−0.1／−0.1／+0.1 個百分點＝沒有優勢（量比 1.5 倍以上的更差，5 天落後約 0.4 個百分點）。是型態清單，不是勝率條件。",
     "calibration": None},
    {"key": "ma20bkblack", "saintId": 901, "name": "月線反彈長黑跌回（空）", "kind": "波段", "rule": _ma20bkblack, "times": SWING_TIMES,
     "own": True, "side": "short",
     "desc": "上面的鏡像：日線 20MA 往下（5 天跌 0.3% 以上、今天也比昨天低）；近 10 天收盤曾低於月線 3% 以上、近 3 天最高價碰到月線或離月線不到 1.5%、"
             "昨收不比月線低超過 2%（昨天還在反彈裡）；今天收黑 K、實體 2% 以上、收盤跌破月線 0.3% 以上、而且是反彈後第一根黑 K。"
             "近 20 日均成交值 3,000 萬以上、股價 10 元以上。盤中用現價當暫定收盤（未定版，收盤才算數）。這份是「避開／減碼」的警示清單，均線分數篩選不套用。",
     "bt": "回測（近 3 年全市場、4,698 次訊號、隔天開盤進放空、扣成本、沒算借券費）：抱 5／10 天平均 +0.3／+0.1%，"
           "比同一天全市場平均少漲 0.2／0.5 個百分點（10 天 t≈2.6、前後半段方向一樣）＝小優勢；月線斜率 −1% 以下且量比 1.2 倍以上的子集 10 天少漲 0.9 個百分點。"
           "當避開／減碼警示，不是放空建議。",
     "calibration": None},
]
OWN_KEYS = [logic["key"] for logic in LOGICS if logic.get("own")]
OWN_RULES_VERSION = 1           # 自選條件改了就加一：只重算這幾個邏輯存著的「收盤」名單（不動老師那 15 個）
LOGIC_BY_KEY = {logic["key"]: logic for logic in LOGICS}
ALL_SLOTS = sorted({t for logic in LOGICS for t in logic["times"]})


def _enabled() -> bool:
    return os.getenv("HANSTOCK_GRAIL_RADAR_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def _now() -> datetime:
    return datetime.now(TW_TZ)


# ------------------------------------------------------------------ 特徵

def _ma_series(c: Sequence[float], n: int) -> list[float]:
    out = [math.nan] * len(c)
    total = 0.0
    for i, value in enumerate(c):
        total += value
        if i >= n:
            total -= c[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def _std_series(c: Sequence[float], ma20: list[float], start: int) -> list[float]:
    out = [math.nan] * len(c)
    for i in range(max(19, start), len(c)):
        m = ma20[i]
        out[i] = math.sqrt(sum((y - m) ** 2 for y in c[i - 19:i + 1]) / 20)
    return out


def compute_features(o: Sequence[float], h: Sequence[float], l: Sequence[float], c: Sequence[float], v: Sequence[float]) -> dict[str, Any] | None:
    """最後一根（i = 最後）是「今天」（盤中就是到那一刻的K棒）；不夠 131 根或均線算不出來回 None。"""
    n = len(c)
    i = n - 1
    if n < MIN_BARS or c[i - 1] <= 0 or c[i - 2] <= 0 or o[i] <= 0 or h[i - 1] <= 0 or l[i - 1] <= 0 or v[i - 1] < 0:
        return None
    ma = {k: _ma_series(c, k) for k in MA_PERIODS}
    m5, m10, m20, m60, m120, m240 = (ma[k][i] for k in MA_PERIODS)
    if not (m20 > 0 and m60 > 0):
        return None
    sd = _std_series(c, ma[20], i - 25)
    for j in range(i - 20, i + 1):
        if not sd[j] == sd[j]:
            return None
    f: dict[str, Any] = {}
    f["chg"] = (c[i] / c[i - 1] - 1) * 100
    f["chg_prev"] = (c[i - 1] / c[i - 2] - 1) * 100
    f["body"] = (c[i] / o[i] - 1) * 100
    f["ushadow"] = (h[i] - max(o[i], c[i])) / c[i - 1] * 100
    f["lshadow"] = (min(o[i], c[i]) - l[i]) / c[i - 1] * 100
    f["range"] = (h[i] - l[i]) / c[i - 1] * 100
    for k, m in ((5, m5), (20, m20), (60, m60), (120, m120), (240, m240)):
        f[f"c_ma{k}"] = (c[i] / m - 1) * 100 if m == m else 0.0
    f["l_ma20"] = (l[i] / m20 - 1) * 100
    f["h_ma20"] = (h[i] / m20 - 1) * 100
    f["l_ma5"] = (l[i] / m5 - 1) * 100
    f["l_ma10"] = (l[i] / m10 - 1) * 100
    f["pc_ma20"] = (c[i - 1] / ma[20][i - 1] - 1) * 100
    f["c_m5_prev"] = (c[i - 1] / ma[5][i - 1] - 1) * 100
    f["ma10_slope"] = (m10 / ma[10][i - 1] - 1) * 100
    f["ma20_slope5"] = (m20 / ma[20][i - 5] - 1) * 100
    f["ma60_slope5"] = (m60 / ma[60][i - 5] - 1) * 100
    f["ma20_ma60"] = (m20 / m60 - 1) * 100
    f["ma5_ma20"] = (m5 / m20 - 1) * 100
    f["ma60_ma120"] = (m60 / m120 - 1) * 100 if m120 == m120 else 0.0
    f["m5_m10"] = (m5 / m10 - 1) * 100
    f["spread3"] = (max(m5, m10, m20) - min(m5, m10, m20)) / m20 * 100
    f["z"] = (c[i] - m20) / sd[i] if sd[i] else 0.0
    f["bw"] = 4 * sd[i] / m20 * 100
    f["bw_min10"] = min(4 * sd[j] / ma[20][j] * 100 for j in range(i - 9, i + 1))
    z5 = [(c[j] - ma[20][j]) / sd[j] for j in range(i - 4, i + 1) if sd[j]]
    f["z_min5"] = min(z5) if z5 else 0.0
    f["hup_max20"] = max((h[j] - (ma[20][j] + 2 * sd[j])) / ma[20][j] * 100 for j in range(i - 19, i + 1))
    f["below_cnt20"] = sum(1 for j in range(i - 19, i + 1) if c[j] <= ma[20][j])
    for window in (20, 60, 120):
        lo_index = i - window + 1
        hi = max(h[lo_index:i + 1])
        f[f"hiago{window}"] = i - next(k for k in range(lo_index, i + 1) if h[k] == hi)   # 平手算最早那天（跟對答案時一樣）
        if window in (20, 60):
            f[f"run{window}"] = (hi / min(l[lo_index:i + 1]) - 1) * 100
        if window in (60, 120):
            f[f"dd{window}"] = (c[i] / hi - 1) * 100
    f["ret3"] = (c[i] / c[i - 3] - 1) * 100
    f["vol"] = float(v[i])
    f["vol_prev"] = float(v[i - 1])
    v5 = sum(v[i - 5:i]) / 5
    v20 = sum(v[i - 20:i]) / 20
    f["v_v5"] = v[i] / v5 if v5 else 0.0
    f["v_v20"] = v[i] / v20 if v20 else 0.0
    f["v_pv"] = v[i] / v[i - 1] if v[i - 1] else 0.0
    f["vma5"] = sum(v[i - 4:i + 1]) / 5
    f["prev_black"] = c[i - 1] < o[i - 1]
    f["newhi_cnt3"] = sum(1 for j in range(i - 2, i + 1) if h[j] >= max(h[j - 19:j + 1]))
    f["h_gt_ph"] = h[i] > h[i - 1]
    f["h_ph"] = (h[i] / h[i - 1] - 1) * 100
    f["l_ge_pl"] = l[i] >= l[i - 1]
    f["l_pl"] = (l[i] / l[i - 1] - 1) * 100
    f["above5_cnt3"] = sum(1 for j in range(i - 2, i + 1) if c[j] > ma[5][j])
    f["ret3_min"] = min((c[j] / c[j - 1] - 1) * 100 for j in range(i - 2, i + 1))
    red = 0
    j = i
    while j > 0 and c[j] > o[j]:
        red += 1
        j -= 1
    f["consec_red"] = red
    f["close_pos"] = (c[i] - l[i]) / (h[i] - l[i]) if h[i] > l[i] else 0.5
    # 第二版加的：收黑、5 日線／季線一天的斜率、前兩三天的漲幅（三日飛龍的發動日）、近 3 天 3% 以上紅K、近 10 天收在月線下幾天
    f["black"] = c[i] < o[i]
    f["ma5_slope"] = (m5 / ma[5][i - 1] - 1) * 100
    f["ma60_slope"] = (m60 / ma[60][i - 1] - 1) * 100
    f["chg_2"] = (c[i - 2] / c[i - 3] - 1) * 100
    f["chg_3"] = (c[i - 3] / c[i - 4] - 1) * 100
    f["launch_chg"] = max(f["chg_2"], f["chg_3"])
    f["chg_max4"] = max(f["chg"], f["chg_prev"], f["chg_2"], f["chg_3"])
    f["nh60_2"] = h[i - 2] >= max(h[i - 61:i - 1])     # 兩天前那根創 60 日新高
    f["bigred_cnt3"] = sum(1 for j in range(i - 2, i + 1) if o[j] > 0 and (c[j] / o[j] - 1) * 100 >= 3)
    f["below_cnt10"] = sum(1 for j in range(i - 9, i + 1) if c[j] <= ma[20][j])
    # 自選條件（月線攻防）的特徵放在 rt 底下，不動上面老師那 15 個邏輯用的特徵
    rt = ma20_retest.features_at(o, h, l, c, v, ma[20], i)
    f["rt"] = rt if rt is not None and ma20_retest.liquid(c, v, i) else None
    return f


def evaluate(f: dict[str, Any], logic_keys: list[str] | None = None) -> list[str]:
    keys = [logic["key"] for logic in LOGICS] if logic_keys is None else logic_keys   # 空清單＝一個都不算（不是全部）
    hits = []
    for key in keys:
        try:
            if LOGIC_BY_KEY[key]["rule"](f):
                hits.append(key)
        except (KeyError, TypeError, ZeroDivisionError):
            continue
    return hits


# ------------------------------------------------------------------ 資料

def _schema(connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS grail_radar_runs (
            trade_date TEXT NOT NULL,
            logic TEXT NOT NULL,
            slot TEXT NOT NULL,
            computed_at TEXT NOT NULL,
            source TEXT,
            stocks_json TEXT NOT NULL,
            PRIMARY KEY (trade_date, logic, slot)
        )"""
    )
    connection.execute("CREATE TABLE IF NOT EXISTS grail_radar_meta (key TEXT PRIMARY KEY, value TEXT)")


def _meta_get(key: str) -> str | None:
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT value FROM grail_radar_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def _meta_set(key: str, value: str) -> None:
    with get_connection() as connection:
        _schema(connection)
        connection.execute("INSERT INTO grail_radar_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                           (key, value))


def _prev_scores(day: str) -> dict[str, int]:
    """{代號: 均線分數}：day 之前最近一個交易日收盤的官網式 15 分（heilong_daily.score2）。
    跟老師一樣盤中、收盤、往日都看前一天收盤那一版；黑龍表還沒建（或還沒有那天）就回空，名單上顯示「—」。"""
    try:
        with get_connection() as connection:
            row = connection.execute("SELECT MAX(trade_date) AS d FROM heilong_daily WHERE trade_date < ?", (day,)).fetchone()
            prev = row["d"] if row else None
            if not prev:
                return {}
            rows = connection.execute("SELECT stock_code, score2 FROM heilong_daily WHERE trade_date = ?", (prev,)).fetchall()
    except Exception:  # noqa: BLE001  （黑龍表不存在）
        return {}
    return {str(r["stock_code"]).strip().upper(): int(r["score2"]) for r in rows if r["score2"] is not None}


def _futures_codes() -> set[str]:
    return {str(code).strip().upper() for code, _name in STOCK_GROUPS.get("股期標的", [])} - set(FUTURES_GONE)


_group_by_code: dict[str, str] = {}


def _group_of(code: str) -> str:
    if not _group_by_code:
        for name, members in STOCK_GROUPS.items():
            if name in SPECIAL_GROUP_NAMES:
                continue
            for member_code, _stock_name in members:
                _group_by_code.setdefault(str(member_code).strip().upper(), name)
    return _group_by_code.get(code, "")


def _universe() -> dict[str, dict[str, str]]:
    """全市場個股（4 位數代號、不含 00 開頭的 ETF）：{代號: {name, market}}。"""
    with get_connection() as connection:
        rows = connection.execute("SELECT stock_code, stock_name, market FROM stocks").fetchall()
    out: dict[str, dict[str, str]] = {}
    for row in rows:
        code = str(row["stock_code"] or "").strip().upper()
        market = str(row["market"] or "").strip().upper()
        if len(code) == 4 and code.isdigit() and not code.startswith("00") and market in ("TSE", "OTC"):
            out[code] = {"name": str(row["stock_name"] or code).strip() or code, "market": market}
    return out


def _load_bars(codes: list[str], *, until: str, include_until: bool) -> dict[str, dict[str, Any]]:
    """{代號: {last（最後一根的日期）, o, h, l, c, v}}，舊到新；until 那天要不要算進去看 include_until。
    全市場一年多的日K放在 array('d')（一個數 8 bytes），盤中整天留在記憶體裡也只要三十 MB 上下。"""
    since = (date.fromisoformat(until) - timedelta(days=HISTORY_CALENDAR_DAYS)).isoformat()
    upper = f"{until}z" if include_until else until   # bar_time 以日期開頭：< 'Dz' 就是 <= D 那天
    wanted = sorted(set(codes))
    out: dict[str, dict[str, Any]] = {}
    with get_connection() as connection:
        for start in range(0, len(wanted), 200):
            batch = wanted[start:start + 200]
            rows = fetch_rows(
                connection,
                f"""SELECT stock_code, substr(bar_time, 1, 10) AS d, open, high, low, close, volume FROM bars_1d
                    WHERE stock_code IN ({','.join('?' for _ in batch)}) AND bar_time >= ? AND bar_time < ?
                    ORDER BY stock_code, bar_time""",
                (*batch, since, upper),
                by="stock_code",
            )
            for row in rows:
                code = str(row["stock_code"])
                series = out.get(code)
                if series is None:
                    series = out[code] = {"last": None, "o": array("d"), "h": array("d"), "l": array("d"), "c": array("d"), "v": array("d")}
                day = str(row["d"])
                if series["last"] == day:
                    continue
                series["last"] = day
                series["o"].append(float(row["open"]))
                series["h"].append(float(row["high"]))
                series["l"].append(float(row["low"]))
                series["c"].append(float(row["close"]))
                series["v"].append(float(row["volume"] or 0))
    return out


def _shares(codes: list[str], before: str) -> dict[str, float]:
    """{代號: 發行股數}，用 before 之前最近一筆市值÷那天收盤（處置股預測收集的市值）；表不存在就回空。"""
    since = (date.fromisoformat(before) - timedelta(days=30)).isoformat()
    try:
        with get_connection() as connection:
            rows = connection.execute(
                """SELECT f.stock_code AS code, f.trade_date AS d, f.market_value AS mv, b.close AS c
                   FROM stock_fundamentals_daily f
                   JOIN bars_1d b ON b.stock_code = f.stock_code AND b.bar_time >= f.trade_date AND b.bar_time < f.trade_date || 'z'
                   WHERE f.trade_date >= ? AND f.trade_date <= ? AND f.market_value > 0""",
                (since, before),
            ).fetchall()
    except Exception:  # noqa: BLE001
        return {}
    latest: dict[str, tuple[str, float]] = {}
    for row in rows:
        code = str(row["code"]).strip().upper()
        if row["c"] and (code not in latest or str(row["d"]) > latest[code][0]):
            latest[code] = (str(row["d"]), float(row["mv"]) / float(row["c"]))
    wanted = set(codes)
    return {code: shares for code, (_d, shares) in latest.items() if code in wanted}


def _day_complete(day: str) -> bool:
    """官方日K那天到齊了沒：上市 500 檔以上、上櫃有前一個交易日的九成。"""
    prev = previous_trading_day(day).isoformat()
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT substr(b.bar_time, 1, 10) AS d, s.market AS m, COUNT(*) AS n FROM bars_1d b
               JOIN stocks s ON s.stock_code = b.stock_code
               WHERE (b.bar_time >= ? AND b.bar_time < ? || 'z') OR (b.bar_time >= ? AND b.bar_time < ? || 'z') GROUP BY d, m""",
            (day, day, prev, prev),
        ).fetchall()
    counts = {(str(r["d"]), str(r["m"]).upper()): int(r["n"]) for r in rows}
    return counts.get((day, "TSE"), 0) >= TSE_DAY_MIN and counts.get((day, "OTC"), 0) >= max(100, counts.get((prev, "OTC"), 0) * OTC_DAY_RATIO)


# ------------------------------------------------------------------ 證交所 MIS 即時報價

def _num(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if number == number and number > 0 else None


def _book(value: Any) -> float | None:
    return _num(str(value or "").split("_")[0])


def _default_fetcher(url: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "Referer": "https://mis.twse.com.tw/stock/index.jsp",
        "User-Agent": "Mozilla/5.0 (compatible; HanStock/1.0)",
    })
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
        return json.load(response)


# 2026-12-03 使用者（首頁「週轉率觀察」盤中拿到昨天的資料）：Railway 這台問證交所 MIS 常整批問不到，
# 抓到的不到 WORKER_FALLBACK_RATIO 就用 tw-groups Worker（Cloudflare 問證交所）補沒抓到的；MIS 前幾段全失敗就先停 MIS_DOWN_SECONDS 秒，直接走 Worker。
WORKER_FALLBACK_RATIO = 0.8
MIS_DOWN_SECONDS = 600
_mis_down_until = 0.0


def fetch_live_bars(universe: dict[str, dict[str, str]], *, fetcher: Callable[[str], Any] | None = None,
                    worker_fetcher: Callable[[str], Any] | None = None) -> dict[str, dict[str, Any]]:
    """{代號: {date, time, open, high, low, close, volume(張), prevClose}}：今天到現在的K棒。
    沒成交過（沒有開盤價）的不回；這一盤沒成交（z 是 "-"）用委買／委賣補：兩邊都有取中間，這時多一個 mid=[委買, 委賣]（是估的，不是成交價）；
    兩邊都沒有、今天最低就是跌停價（或最高就是漲停價）＝鎖死了，用跌停／漲停價（Worker 的 lockedPrice 同一套）。
    正式環境（沒給 fetcher）或給了 worker_fetcher 時，MIS 抓不到八成就用 Worker 補（那幾檔多一個 via='worker'）。"""
    global _mis_down_until
    call = fetcher or _default_fetcher
    codes = sorted(universe)
    use_worker = fetcher is None or worker_fetcher is not None
    skip_mis = fetcher is None and time.monotonic() < _mis_down_until
    chunks = [] if skip_mis else [codes[k:k + MIS_CHUNK] for k in range(0, len(codes), MIS_CHUNK)]

    def one(chunk: list[str]) -> list[dict[str, Any]]:
        channels = [f"{'tse' if universe[code]['market'] == 'TSE' else 'otc'}_{code}.tw" for code in chunk]
        params = urllib.parse.urlencode({"ex_ch": "|".join(channels), "json": "1", "delay": "0", "_": str(int(time.time() * 1000))})
        for attempt in range(2):
            try:
                payload = call(f"{MIS_URL}?{params}")
                return list((payload or {}).get("msgArray") or []) if isinstance(payload, dict) else []
            except Exception:  # noqa: BLE001
                if attempt:
                    raise
                time.sleep(1.5)
        return []

    out: dict[str, dict[str, Any]] = {}
    errors = ok = 0
    with ThreadPoolExecutor(max_workers=MIS_WORKERS) as pool:
        futures = [pool.submit(one, chunk) for chunk in chunks]
        for future in futures:
            if future.cancelled():
                errors += 1
                continue
            try:
                items = future.result()
            except Exception:  # noqa: BLE001
                errors += 1
                if not ok and errors >= MIS_WORKERS and use_worker:   # 前面幾段全失敗：MIS 這時候問不到，剩下的不等了
                    for rest in futures:
                        rest.cancel()
                    _mis_down_until = time.monotonic() + MIS_DOWN_SECONDS
                continue
            ok += 1
            for item in items:
                code = str(item.get("c") or "").strip().upper()
                opening = _num(item.get("o"))
                high, low = _num(item.get("h")), _num(item.get("l"))
                if not code or opening is None or high is None or low is None:
                    continue
                price, mid = _num(item.get("z")), None
                if price is None:
                    bid, ask = _book(item.get("b")), _book(item.get("a"))
                    if bid and ask:
                        price, mid = round((bid + ask) / 2, 4), [bid, ask]
                    else:
                        price = bid or ask or next((limit for limit, reached in ((_num(item.get("w")), low), (_num(item.get("u")), high))
                                                    if limit and abs(limit - reached) < 1e-6), None)
                if price is None:
                    continue
                price = min(max(price, low), high)
                day = str(item.get("d") or "")
                out[code] = {
                    "date": f"{day[:4]}-{day[4:6]}-{day[6:8]}" if len(day) == 8 else None,
                    "time": str(item.get("t") or "") or None,
                    "open": opening, "high": high, "low": low, "close": price,
                    "volume": float(_num(item.get("v")) or 0), "prevClose": _num(item.get("y")),
                    **({"mid": mid} if mid else {}),
                }
    if errors:
        logger.warning("飆股雷達 MIS 報價 %d/%d 段抓不到", errors, len(chunks))
    if use_worker and codes and len(out) < len(codes) * WORKER_FALLBACK_RATIO:
        import worker_quotes

        try:
            extra = worker_quotes.fetch_live_bars([c for c in codes if c not in out], fetcher=worker_fetcher)
        except Exception:  # noqa: BLE001
            logger.exception("Worker 即時報價也抓不到")
            extra = {}
        for code, bar in extra.items():
            out.setdefault(code, bar)
        if extra:
            logger.info("即時報價：MIS %d 檔、Worker 補 %d 檔%s", len(out) - len(extra), len(extra), "（MIS 暫停中）" if skip_mis else "")
    return out


# ------------------------------------------------------------------ 計算

_history_cache: dict[str, Any] = {"key": None, "bars": None, "universe": None, "shares": None, "scores": None}
_history_lock = threading.Lock()


def _intraday_history(day: str) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]], dict[str, float], dict[str, int]]:
    """盤中用：今天以前的官方日K、股數、前一天的均線分數（一天只讀一次；均線分數還沒有就下一輪再讀）。"""
    with _history_lock:
        if _history_cache["key"] != day:
            universe = _universe()
            bars = _load_bars(sorted(universe), until=day, include_until=False)
            _history_cache.update({"key": day, "universe": universe, "bars": bars, "shares": _shares(sorted(universe), day),
                                   "scores": None})
        if not _history_cache["scores"]:
            _history_cache["scores"] = _prev_scores(day)
        return _history_cache["universe"], _history_cache["bars"], _history_cache["shares"], _history_cache["scores"]


def _stock_row(code: str, name: str, f: dict[str, Any], price: float, volume: float, shares: dict[str, float],
               scores: dict[str, int]) -> dict[str, Any]:
    share_count = shares.get(code)
    return {
        "c": code, "n": name, "g": _group_of(code),
        "px": round(price, 2), "chg": round(f["chg"], 2), "vol": int(round(volume)),
        "m": scores.get(code),     # 前一交易日收盤的均線分數（跟老師一樣）
        "mcap": round(share_count * price / 1e8, 1) if share_count else None,
    }


def _evaluate_all(universe: dict[str, dict[str, str]], bars: dict[str, dict[str, Any]], logic_keys: list[str],
                  today: dict[str, dict[str, Any]] | None, shares: dict[str, float],
                  scores: dict[str, int] | None = None) -> dict[str, list[dict[str, Any]]]:
    """today＝盤中K棒（接在 bars 後面）；None 表示 bars 最後一根就是要算的那天。"""
    futures = _futures_codes()
    result: dict[str, list[dict[str, Any]]] = {key: [] for key in logic_keys}
    for code, info in universe.items():
        series = bars.get(code)
        if not series or len(series["c"]) < MIN_BARS - (1 if today is not None else 0):
            continue
        o, h, l, c, v = series["o"], series["h"], series["l"], series["c"], series["v"]
        if today is not None:
            live = today.get(code)
            if not live:
                continue
            o, h, l, c, v = (o + array("d", [live["open"]]), h + array("d", [live["high"]]), l + array("d", [live["low"]]),
                             c + array("d", [live["close"]]), v + array("d", [live["volume"]]))
        f = compute_features(o, h, l, c, v)
        if f is None:
            continue
        f["futures"] = code in futures
        for key in evaluate(f, logic_keys):
            result[key].append(_stock_row(code, info["name"], f, c[-1], v[-1], shares, scores or {}))
    for rows in result.values():
        rows.sort(key=lambda row: row["c"])
    return result


def _save(day: str, slot: str, results: dict[str, list[dict[str, Any]]], source: str) -> None:
    computed_at = _now().isoformat(timespec="seconds")
    with get_connection() as connection:
        _schema(connection)
        connection.executemany(
            """INSERT INTO grail_radar_runs (trade_date, logic, slot, computed_at, source, stocks_json) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(trade_date, logic, slot) DO UPDATE SET computed_at = excluded.computed_at, source = excluded.source,
               stocks_json = excluded.stocks_json""",
            [(day, key, slot, computed_at, source, json.dumps(rows, ensure_ascii=False, separators=(",", ":"))) for key, rows in results.items()],
        )


def run_slot(slot: str, *, now: datetime | None = None, fetcher: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """盤中某個時間點：用 MIS 報價組今天的K棒，算這個時間點有排的邏輯。"""
    now = now or _now()
    day = now.date().isoformat()
    logic_keys = [logic["key"] for logic in LOGICS if slot in logic["times"]]
    if not logic_keys:
        return {"slot": slot, "skipped": "這個時間點沒有邏輯"}
    universe, bars, shares, scores = _intraday_history(day)
    live = fetch_live_bars(universe, fetcher=fetcher)
    live = {code: bar for code, bar in live.items() if bar.get("date") == day}
    if len(live) < min(300, max(1, len(universe) // 2)):
        return {"slot": slot, "skipped": f"今天的即時報價只有 {len(live)} 檔，不算"}
    results = _evaluate_all(universe, bars, logic_keys, live, shares, scores)
    _save(day, slot, results, "mis")
    return {"slot": slot, "date": day, "quotes": len(live), "counts": {key: len(rows) for key, rows in results.items()}}


def run_close(day: str, *, force: bool = False, logic_keys: list[str] | None = None) -> dict[str, Any]:
    """收盤：官方日K到齊後用整根日K算全部邏輯（往日回推也是這個）。logic_keys＝只算（也只存）這幾個邏輯，
    自選條件改版時只重算自己的、不碰老師那 15 個。"""
    if not force and not _day_complete(day):
        return {"date": day, "skipped": "官方日K還沒到齊"}
    keys = [key for key in (logic_keys or [logic["key"] for logic in LOGICS]) if key in LOGIC_BY_KEY]
    universe = _universe()
    bars = _load_bars(sorted(universe), until=day, include_until=True)
    bars = {code: series for code, series in bars.items() if series["last"] == day}   # 那天沒交易（停牌）的不算
    results = _evaluate_all(universe, bars, keys, None, _shares(sorted(universe), day), _prev_scores(day))
    _save(day, CLOSE_SLOT, results, "official")
    return {"date": day, "stocks": len(bars), "counts": {key: len(rows) for key, rows in results.items()}}


def _saved_close_dates() -> set[str]:
    with get_connection() as connection:
        _schema(connection)
        rows = connection.execute("SELECT DISTINCT trade_date FROM grail_radar_runs WHERE slot = ?", (CLOSE_SLOT,)).fetchall()
    return {str(row["trade_date"]) for row in rows}


def _recent_days(days: int, today: date | None = None) -> list[str]:
    cursor = today or _now().date()
    wanted: list[str] = []
    while len(wanted) < days:
        cursor = previous_trading_day(cursor)
        wanted.append(cursor.isoformat())
    return sorted(wanted)


def backfill_own(days: int = BACKFILL_DAYS, *, today: date | None = None) -> dict[str, Any]:
    """自選條件（月線攻防）第一次上線或改版：只替這幾個邏輯補最近幾個交易日的「收盤」名單，
    老師那 15 個存著的名單一個字都不動（RULES_VERSION 一加，全部重算，會把照老師校正過的名單改掉）。"""
    done = []
    for day in _recent_days(days, today):
        result = run_close(day, logic_keys=OWN_KEYS)
        if not result.get("skipped"):
            done.append(day)
    return {"filled": done, "logics": OWN_KEYS}


def backfill_close(days: int = BACKFILL_DAYS, *, today: date | None = None, recompute: bool = False) -> dict[str, Any]:
    """最近幾個交易日的「收盤」名單：還沒有的補算（剛上線、或重新部署前漏掉的）；recompute＝全部重算
    （日K修正後用，例如上櫃日K拿鏡像修過；條件改版時連更早存著的「收盤」也一起重算）。"""
    saved = _saved_close_dates()
    targets = set(_recent_days(days, today))
    if recompute:
        targets |= saved
    have = set() if recompute else saved
    done = []
    for day in sorted(targets):
        if day in have:
            continue
        result = run_close(day)
        if not result.get("skipped"):
            done.append(day)
    return {"filled": done, "recompute": recompute}


# ------------------------------------------------------------------ 給頁面

def day_payload(day: str | None = None) -> dict[str, Any]:
    initialize_database()
    now = _now()
    today = now.date().isoformat()
    with get_connection() as connection:
        _schema(connection)
        dates = [str(r["trade_date"]) for r in connection.execute(
            "SELECT DISTINCT trade_date FROM grail_radar_runs ORDER BY trade_date DESC LIMIT 60").fetchall()]
        # 2026-10-08 使用者：今天第一輪 12:00 才算，早上打開卻停在昨天。交易日一律預設看今天（還沒有名單就是空的），
        # 頁面另外寫下一輪幾點；往日照樣可以從日期選。
        if is_trading_day(now) and today not in dates:
            dates.insert(0, today)
        day = day or (dates[0] if dates else today)
        rows = connection.execute(
            "SELECT logic, slot, computed_at, source, stocks_json FROM grail_radar_runs WHERE trade_date = ?", (day,)
        ).fetchall()
    runs: dict[str, dict[str, Any]] = {}
    updated = None
    for row in rows:
        logic = LOGIC_BY_KEY.get(str(row["logic"]))
        if logic is None or (str(row["slot"]) != CLOSE_SLOT and str(row["slot"]) not in logic["times"]):
            continue   # 改時間點以前留下的盤中輪次（例如 10/07 舊時間點）不給頁面
        stocks = json.loads(row["stocks_json"] or "[]")
        at = str(row["computed_at"])
        runs.setdefault(str(row["logic"]), {})[str(row["slot"])] = {
            "slot": str(row["slot"]), "at": at[11:19], "source": row["source"], "n": len(stocks), "stocks": stocks,
        }
        updated = max(updated or at, at)
    return {
        "status": "ok", "date": day, "dates": dates, "updated": updated, "saints": SAINTS,
        "logics": [{**{k: logic[k] for k in ("key", "saintId", "name", "kind", "times", "desc", "calibration")},
                    **({k: logic[k] for k in ("own", "side", "bt")} if logic.get("own") else {})} for logic in LOGICS],
        "closeSlot": CLOSE_SLOT, "runs": runs,
        "nextSlot": _next_slot(now) if day == today and is_trading_day(now) else None,
        "note": "條件是用嗨投資名單反推的近似條件，跟嗨投資不會完全一樣；不是買賣建議。",
    }


def _next_slot(now: datetime) -> str | None:
    """今天還沒到的下一個時間點（都過了就是「收盤」，14:30 後官方日K到齊才算）。"""
    minutes = now.hour * 60 + now.minute
    upcoming = [slot for slot in ALL_SLOTS if _slot_minutes(slot) > minutes]
    return upcoming[0] if upcoming else (CLOSE_SLOT if (now.hour, now.minute) < CLOSE_FINAL_AFTER else None)


# ------------------------------------------------------------------ 排程

_state: dict[str, Any] = {"lastSlot": None, "lastSlotAt": None, "lastClose": None, "lastError": None, "backfill": None}
_done_slots: dict[str, set[str]] = {}
_close_state: dict[str, Any] = {"date": None, "lastTry": 0.0, "done": False, "final": False}
_lock = threading.Lock()
_started = False


def _slot_minutes(slot: str) -> int:
    hour, minute = slot.split(":")
    return int(hour) * 60 + int(minute)


def due_slots(now: datetime, done: set[str]) -> list[str]:
    """現在該算的時間點：到了而且還沒算；盤中時間點過了 SLOT_GRACE_MINUTES 就不補，收盤後的時間點當天都補。"""
    seconds = now.hour * 3600 + now.minute * 60 + now.second
    out = []
    for slot in ALL_SLOTS:
        if slot in done:
            continue
        start = _slot_minutes(slot) * 60
        if seconds < start:
            continue
        if _slot_minutes(slot) <= _slot_minutes(AFTER_CLOSE_SLOT) and seconds > start + SLOT_GRACE_MINUTES * 60:
            continue
        out.append(slot)
    return out


def _tick(now: datetime) -> None:
    day = now.date().isoformat()
    if not is_trading_day(now):
        return
    done = _done_slots.setdefault(day, set())
    if not done:
        with get_connection() as connection:
            _schema(connection)
            done.update(str(r["slot"]) for r in connection.execute(
                "SELECT DISTINCT slot FROM grail_radar_runs WHERE trade_date = ? AND source = 'mis'", (day,)).fetchall())
    for slot in due_slots(now, done):
        try:
            result = run_slot(slot, now=now)
            _state.update({"lastSlot": result, "lastSlotAt": _now().isoformat(timespec="seconds"), "lastError": None})
            if not result.get("skipped"):
                done.add(slot)
        except Exception as error:  # noqa: BLE001
            _state["lastError"] = f"{slot}: {type(error).__name__}: {error}"[:300]
            logger.exception("飆股雷達 %s 失敗", slot)
    if (now.hour, now.minute) >= CLOSE_FROM:
        if _close_state["date"] != day:
            _close_state.update({"date": day, "lastTry": 0.0, "done": False, "final": False})
        final_due = (now.hour, now.minute) >= CLOSE_FINAL_AFTER and not _close_state["final"]
        if (not _close_state["done"] or final_due) and time.monotonic() - _close_state["lastTry"] >= CLOSE_RETRY_SECONDS:
            _close_state["lastTry"] = time.monotonic()
            result = run_close(day)
            _state["lastClose"] = result
            if not result.get("skipped"):
                _close_state["done"] = True
                if final_due:
                    _close_state["final"] = True


STARTUP_DELAY_SECONDS = 300   # 先讓日K收集器、上櫃鏡像核對跑一輪再回推往日名單


def _loop() -> None:
    time.sleep(STARTUP_DELAY_SECONDS)
    try:
        outdated = _meta_get("rules_version") != str(RULES_VERSION)   # 條件改版：存著的「收盤」名單全部重算
        _state["backfill"] = backfill_close(recompute=outdated)
        if outdated:
            _meta_set("rules_version", str(RULES_VERSION))
        own_outdated = _meta_get("own_rules_version") != str(OWN_RULES_VERSION)
        if own_outdated:   # 自選條件第一次上線／改版：只補自己的，過去 20 天的名單才有得看
            _state["backfillOwn"] = backfill_own()
            _meta_set("own_rules_version", str(OWN_RULES_VERSION))
    except Exception as error:  # noqa: BLE001
        _state["backfill"] = {"error": f"{type(error).__name__}: {error}"[:300]}
        logger.exception("飆股雷達回推失敗")
    while True:
        try:
            _tick(_now())
        except Exception as error:  # noqa: BLE001
            _state["lastError"] = f"{type(error).__name__}: {error}"[:300]
            logger.exception("飆股雷達排程失敗")
        time.sleep(POLL_SECONDS)


def collector_status() -> dict[str, Any]:
    day = _now().date().isoformat()
    return {"enabled": _enabled(), "slots": ALL_SLOTS, "doneToday": sorted(_done_slots.get(day, set())),
            "closeState": {k: v for k, v in _close_state.items() if k != "lastTry"}, **_state}


def start_grail_radar_collector() -> bool:
    global _started
    with _lock:
        if _started or not _enabled():
            return False
        initialize_database()
        threading.Thread(target=_loop, name="hanstock-grail-radar", daemon=True).start()
        _started = True
        return True
