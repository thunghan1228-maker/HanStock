"""選股模型＋一年回測（2026-11-26 使用者：做跟別家「十大選股模型」類似的東西，十個都做，自己分類，放首頁一欄，回測一年）。

十個模型的名字我們自己取、條件寫在下面的 MODELS（首頁照這份說明列出來），分四類：大戶籌碼、法人、營收成長、綜合。
共同條件：一般股票（4 位數、不含 ETF）、收盤 ≥ 10 元、20 日均成交值 ≥ 3000 萬；條件「剛成立」那天才算訊號（前一天沒成立）。

回測（近 BACKTEST_DAYS 個交易日）：訊號隔天開盤買（開盤就漲停 9.5% 以上買不到，跳過），持有 HOLD_DAYS 個交易日收盤賣，
中途收盤跌破月線就當天收盤賣；同一檔持有中不重複買。每筆 10 萬元，扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%。
報酬率用「最大資金需求」（同時持有最多幾檔 × 10 萬）當本金——別家的 321% 是用固定 1 億當本金算的，實際要 3.87 億，
用實際需要的錢算才不會誇大。同期大盤用 FinMind 的加權指數（TAIEX）與櫃買指數（TPEx）收盤。

資料：日K（bars_1d，還原分割減資）、集保（tdcc_weekly，含總股東人數）、法人（官方 institutional_daily 只有 2026-09 以後，
一年份用 FinMind 依日期整個市場補到 model_inst_daily）、融資餘額與現股當沖量（FinMind 依日期補，散戶熱度用）、月營收（FinMind，用 create_time＝實際公布日，回測不會偷看還沒公布的營收）、
指數（FinMind）。FinMind 跟券商分點收集器共用同一個每小時限流。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from bisect import bisect_left
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterator

import min_resistance
import rsi_strategy
from database import get_connection, initialize_database
from packed_rows import fetch_rows
from fundamentals_daily import BIG_HOLDER_LEVELS, _schema as _fundamentals_schema

logger = logging.getLogger("hanstock.stock_models")
TW_TZ = timezone(timedelta(hours=8))

BACKTEST_DAYS = 250            # 回測一年
WARMUP_DAYS = 70               # 60 日均線、20 日新高要先有的交易日
MRL_EXTRA_DAYS = 65            # 實際多讀幾天日K（暖身 70＋65＝135）：最小阻力線的 100 日均線要 100 根才開始算（2026-12-06）；資料庫不夠長也沒關係，只是回測前面幾天沒有最小阻力線訊號
RSI_EXTRA_DAYS = 65            # 再多讀 65 天（暖身共 200）：RSI 第二套要 200 日均線（2026-12-08）；資料庫不夠長也沒關係，只是回測前面幾天沒有 RSI 訊號
RSI_TRAIL_N = 10               # RSI 模型停損：最近 10 天最低（最高），每天跟著移
RSI_MAX_HOLD = 60              # RSI 模型最多抱 60 個交易日
HOLD_DAYS = 10
PAST_DAYS = 2                      # 往回留幾個交易日選到的股票（收盤後價格類先到今天、籌碼還是昨天的，那時候選股頁的「前一天」是兩個交易日前）
POSITION_NTD = 100_000
FEE_DISCOUNT = 0.28            # 2026-11-28 使用者：手續費 0.1425% 打 2.8 折
FEE_PCT = 0.1425 * FEE_DISCOUNT
TAX_PCT = 0.3
COST_PCT = FEE_PCT * 2 + TAX_PCT
DAYTRADE_TAX_PCT = 0.15        # 現股當沖證交稅減半
DAYTRADE_COST_PCT = FEE_PCT * 2 + DAYTRADE_TAX_PCT
MIN_PRICE = 10.0
MIN_VALUE_NTD = 30_000_000     # 20 日均成交值
LIMIT_UP_GAP_PCT = 9.5
THOUSAND_LEVEL = 15            # 集保第 15 級＝1000 張以上
REVENUE_MONTHS = 27            # 回測一年要算年增、還要比上個月：一年＋一年＋幾個月
INST_RETRY_RECENT_SECONDS = 3 * 3600
POLL_SECONDS = 30 * 60
FINMIND_DATA_URL = "https://api.finmindtrade.com/api/v4/data"

CATEGORIES = [
    {"key": "chip", "name": "大戶籌碼"},
    {"key": "inst", "name": "法人"},
    {"key": "growth", "name": "營收成長"},
    {"key": "combo", "name": "綜合"},
    {"key": "short", "name": "短線"},
    {"key": "trend", "name": "趨勢（最小阻力線）"},
    {"key": "rsi", "name": "RSI 三週期"},
    {"key": "boll", "name": "布林通道"},
]
MODELS: list[dict[str, Any]] = [
    {
        "key": "bigInst", "cat": "chip", "name": "大戶法人同步", "ref": 4,
        "idea": "集保大戶和外資投信同一段時間一起買，籌碼往大戶、法人集中。",
        "rules": [
            "集保 400 張以上大戶持股比，這週比上週多 ≥ 0.5 個百分點",
            "近 5 個交易日外資＋投信合計買超，至少 3 天是買超",
            "收盤站上月線（20 日均線）",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "kiloBull", "cat": "chip", "name": "千張大戶連增多頭", "ref": 8,
        "idea": "千張大戶連續加碼，量能放大、均線多頭、股價創 20 日新高。",
        "rules": [
            "集保 1000 張以上大戶持股比連 2 週增加，兩週合計 ≥ 0.3 個百分點",
            "5 日均量 ≥ 20 日均量 1.3 倍",
            "收盤 > 5 日 > 20 日 > 60 日均線，20 日均線比 5 天前高",
            "收盤創 20 日新高",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "mainVsRetail", "cat": "chip", "name": "大戶進散戶退", "ref": 2,
        "idea": "大戶在買、小股東在走（集保總人數變少），營收同時轉強。",
        "rules": [
            "集保 400 張以上大戶持股比這週比上週多 ≥ 0.3 個百分點",
            "集保總股東人數這週比上週少 ≥ 1%",
            "最新公布的月營收年增 > 0，而且比上個月的年增高",
            "收盤站上月線",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "whaleHot", "cat": "chip", "name": "大戶吸籌當沖熱", "ref": 6,
        "idea": "千張大戶默默加碼，同時散戶當沖很熱（大戶跟散戶對做）。",
        "rules": [
            "集保 1000 張以上大戶持股比這週比上週多 ≥ 0.5 個百分點",
            "近 5 個交易日平均當沖比（現股當沖量 ÷ 成交量）≥ 30%",
            "收盤站上月線",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "trustGrowth", "cat": "inst", "name": "投信卡位營收成長", "ref": 1,
        "idea": "投信連續買進、量能放大，而且月營收年增在加速。",
        "rules": [
            "近 10 個交易日投信至少 5 天買超，累計 ≥ 200 張且 ≥ 這 10 天成交量 3%",
            "5 日均量 ≥ 20 日均量 1.2 倍",
            "最新公布的月營收年增 ≥ 10%，而且比上個月的年增高",
            "收盤站上月線（20 日均線）",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "bigInstFire", "cat": "inst", "name": "大戶法人合買點火", "ref": 5,
        "idea": "大戶加碼的那週，外資投信同一天一起買，價量同步點火。",
        "rules": [
            "集保 400 張以上大戶持股比這週比上週多 ≥ 0.3 個百分點",
            "當天外資、投信同時買超",
            "當天漲幅 ≥ 2%，成交量 ≥ 20 日均量 1.5 倍",
            "收盤站上月線",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "instThenRetail", "cat": "inst", "name": "法人先買散戶跟進", "ref": 7,
        "idea": "法人先進場定方向，之後融資（散戶）跟著加碼追價。",
        "rules": [
            "10～6 個交易日前這 5 天，外資＋投信至少 4 天買超",
            "近 5 個交易日融資餘額增加 ≥ 5%（5 天前融資 ≥ 100 張）",
            "近 5 個交易日股價上漲，收盤站上月線",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "instFirst", "cat": "inst", "name": "法人首次進場", "ref": 9,
        "idea": "外資或投信第一次大買，散戶熱度還沒起來時先卡位。",
        "rules": [
            "當天外資或投信買超 ≥ 當天成交量 5%",
            "前 20 個交易日同一個法人買超不超過 2 天、累計沒有買超",
            "近 5 個交易日平均當沖比 < 20%（熱度還沒起來）",
            "收盤站上月線",
        ],
    },
    {
        "key": "revBoom", "cat": "growth", "name": "營收起飛爆量", "ref": 3,
        "idea": "月營收創一年新高、年增大增，股價帶量突破。",
        "rules": [
            "最新公布的月營收年增 ≥ 20%，而且是近 12 個月最高",
            "當天成交量 ≥ 20 日均量 2 倍，漲幅 ≥ 3%",
            "收盤創 20 日新高",
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
        ],
    },
    {
        "key": "multiCombo", "cat": "combo", "name": "多模型共振", "ref": 10,
        "idea": "近 5 個交易日內被兩個以上模型選到，再加上均線多頭。",
        "rules": [
            "近 5 個交易日內，前面九個模型裡至少兩個發出訊號",
            "收盤 > 20 日 > 60 日均線",
        ],
    },
    {
        "key": "groupPullback", "cat": "short", "name": "強勢族群拉回", "ref": 11,
        "idea": "2026-11-28 使用者的操作方式：短打幾天、停損 8～10%、中小型強勢股、等拉回再買、大盤弱就空手。"
                "大盤站上月線時，挑最強族群裡營收成長、法人在買、多頭排列的中小型股，等它拉回到 5 日線附近、量縮，隔天突破拉回那天的高點才買。",
        "rules": [
            "加權指數收盤在月線（20 日均線）之上（大盤濾網）",
            "屬於當天最強的 5 個族群（近 5 日、近 20 日平均漲幅都排前面）",
            "中小型：股本 ≤ 50 億；20 日平均成交值 ≥ 5000 萬",
            "最新公布的月營收年增 ≥ 20%，或創 12 個月新高",
            "近 10 個交易日外資＋投信合計買超，至少 3 天在買",
            "5 日 > 20 日 > 60 日均線，近 20 天內創過 60 日新高",
            "拉回：比近 5 天最高價低 3% 以上，最低價碰到 5 日線上方 2% 以內，收盤沒跌破 10 日線 2% 以上，量比 5 日均量小，沒破近 10 天低點",
        ],
        "backtestRules": [
            "隔天股價突破拉回那天的最高價才買（開盤就高過的照開盤價，開盤就漲停的跳過）；沒突破就不買",
            "停損：跌 8% 或跌破拉回那天的最低價，取比較近的那個（盤中碰到就賣）",
            "停利：漲 12% 先賣一半；剩下的從買進隔天起收盤跌破 5 日線就賣，最多抱 5 個交易日",
            "買進當天只看收盤（盤中不知道先碰到停損還是先突破，用收盤判斷）；同一天先碰停損又碰停利，當作先停損",
            "每筆 10 萬元，已扣手續費和證交稅；報酬率的本金＝最大資金需求",
        ],
    },
    {
        "key": "dtShort", "cat": "short", "name": "弱勢族群當沖空", "ref": 12, "side": "short",
        "idea": "2026-11-28 使用者：做空主要用現股當沖、停損 4%、券資比上限 30%、不看大盤、不限大小。"
                "前一天盤後挑最弱族群裡營收轉差、法人在賣、空頭排列的股票，隔天盤中反彈到昨收或 5 日線附近、過不去才空，當天回補。",
        "rules": [
            "屬於當天最弱的 5 個族群（近 5 日、近 20 日平均漲幅都排最後面）",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 5000 萬（當沖進出得了）",
            "券資比（融券餘額 ÷ 融資餘額）≤ 30%（避免軋空；沒有融資融券資料的日子不看這條）",
            "最新公布的月營收年減，或創 12 個月新低",
            "近 10 個交易日外資＋投信合計賣超，至少 3 天在賣",
            "5 日 < 20 日 < 60 日均線，近 20 天內創過 60 日新低",
            "不看大盤；每天符合就列進隔天的名單（不是剛成立那天才算）",
        ],
        "backtestRules": [
            "隔天盤中反彈到昨收或 5 日線（取比較低的）才空；開盤就在這價位上面的不空（站上去了）；沒反彈到就不空；開盤就跌停的跳過",
            "停損：漲到空的價格 +4% 就回補；其他收盤回補",
            "實際操作：盤中跌勢停了、站回 5 分 K 均線就回補；回測沒有一年的 5 分 K，用收盤回補代替",
            "盤中先後順序不知道：當天碰到停損價就當作停損",
            "每筆 10 萬元；成本：手續費買賣各 0.1425% × 2.8 折＋當沖證交稅減半 0.15%",
            "不是每檔都能現股當沖先賣（要在可先賣後買的名單上），下單前要確認",
        ],
    },
    {
        "key": "mrlLong", "cat": "trend", "name": "最小阻力線多", "ref": 13, "side": "long",
        "idea": "2026-12-06 使用者（Trading Mind 影片）：只看日線一百日指數均線的斜率定方向，多頭確認後，等收盤突破「關鍵點」（區間上緣的波段高點）才進場，進場後有兩道出場：跌回關鍵點的停損，和均線。",
        "rules": [
            "一百日指數移動平均線（EMA100）向上傾斜：5 根的變化超過 0.10 個 ATR（20 日平均真實波幅）",
            "價格連續 3 天以上收在均線上方（多頭確認）",
            "關鍵點＝前面 60 根 K 棒裡、現價上方最近的一個波段高點：從那個高點回落超過 2 個 ATR 才算確認的一波（小抖動不算），而且至少離現價 1 個 ATR（太近的跳過）；上方沒有波段高點（創新高）時用前 60 根的最高價（前高）；當天收盤第一次站上它（前一天收盤還在它下面）",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤買（開盤就漲停 9.5% 以上買不到，跳過）",
            "出場（任一個先到）：盤中跌破最近 15 天（含前一天）的最低點（停損，每天跟著移，也當停利；出場價＝停損價，開盤就跌破＝開盤價）、收盤跌破均線超過 0.25 個 ATR、均線斜率轉平（5 根變化掉到 0.05 個 ATR 以下）；沒有固定持有天數",
            "部位：停損越遠買越少——建議買平常的幾成＝1 成 ÷ 停損距離（最多 10 成；平常一筆＝10 萬），被停損時大約只賠平常一筆的 1 成",
            "同一檔持有中不重複買；已扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%",
            "報酬率的本金＝最大資金需求；還沒出場的算「持有中」，照最新收盤算",
        ],
    },
    {
        "key": "mrlShort", "cat": "trend", "name": "最小阻力線空", "ref": 14, "side": "short",
        "idea": "最小阻力線的空方：均線向下、價格壓在線下，等收盤跌破關鍵點（區間下緣的波段低點）才放空，進場後出場權交給均線。",
        "rules": [
            "一百日指數移動平均線（EMA100）向下傾斜：5 根的變化低於 −0.10 個 ATR",
            "價格連續 3 天以上收在均線下方（空頭確認）",
            "關鍵點＝前面 60 根 K 棒裡、現價下方最近的一個波段低點：從那個低點反彈超過 2 個 ATR 才算確認的一波，而且至少離現價 1 個 ATR；下方沒有波段低點（創新低）時不追空，等反彈出現波段低點；當天收盤第一次跌破它（前一天收盤還在它上面）",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤空（開盤就跌停 9.5% 以上空不到，跳過）",
            "出場（任一個先到）：盤中站上最近 15 天（含前一天）的最高點（停損，每天跟著移，也當停利；出場價＝停損價，開盤就站上＝開盤價）、收盤站上均線超過 0.25 個 ATR、均線斜率轉平；沒有固定持有天數",
            "這是粗略的回測：沒有扣融券費用、借券費，也沒看這檔能不能融券，下單前要確認",
            "部位：停損越遠買越少（跟多方一樣，被停損時大約只賠平常一筆的 1 成）；扣手續費＋證交稅 0.3%；報酬率的本金＝最大資金需求",
        ],
    },
]
MODELS += [
    {
        "key": "rsiLong", "cat": "rsi", "name": "RSI 共振進多", "ref": 15, "side": "long",
        "idea": "2026-12-08 使用者（RSI 影片）：第二套「五十中軸」＋第三套「多時間週期匯流」。單邊多頭裡 RSI 拉回 50 附近又轉上才進場，而且週線 RSI 在 50 上（大週期定方向）、日線沒有跟它矛盾、小週期轉強。跟 K 線圖「RSI版」同一套規則。",
        "rules": [
            "單邊多頭：收盤在 200 日均線上，而且 50 日均線往上（跟 5 天前比）",
            "50中軸進多：前一天 RSI(14) 在 40～55，今天往上超過 0.5、收盤上漲，而且前 15 天內 RSI 到過 62 以上（強勢拉回，不是一路弱）；同一檔 5 天內只算一次",
            "三週期同意：週線 RSI（這週到今天為止）≥ 50、而且沒有往下掉（跟 3 週前比沒少超過 1）；日線 RSI ≥ 50",
            "小週期轉強：日線 RSI ≥ 50 而且比 3 天前高（K 線圖上小週期是 60 分 K，後端沒有一年的 60 分 K，先用日線代替）",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤買（開盤就漲停 9.5% 以上買不到的跳過；開盤就跌破停損的不買）",
            "停損：訊號那天往前 10 天（含當天）的最低點；之後每天往上移到最近 10 天的最低點（影片說的「最新抬高的波段低點」移動停損，讓獲利跑）；盤中碰到就出場，出場價＝停損價（開盤就跌破＝開盤價）",
            "最多抱 60 個交易日，到期收盤賣；同一檔持有中不重複買",
            "每筆 10 萬元；已扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%",
        ],
    },
    {
        "key": "rsiShort", "cat": "rsi", "name": "RSI 共振進空", "ref": 16, "side": "short",
        "idea": "RSI 共振進多的空方：單邊空頭裡 RSI 反彈到 50 附近又轉下，週線 RSI 在 50 下、日線沒有矛盾、小週期轉弱才放空。",
        "rules": [
            "單邊空頭：收盤在 200 日均線下，而且 50 日均線往下",
            "50中軸進空：前一天 RSI 在 45～60，今天往下超過 0.5、收盤下跌，而且前 15 天內 RSI 到過 38 以下；同一檔 5 天內只算一次",
            "三週期同意：週線 RSI < 50、而且沒有往上彈（跟 3 週前比沒多超過 1）；日線 RSI < 50；小週期轉弱＝日線 RSI 比 3 天前低",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤空（開盤就跌停 9.5% 以上空不到的跳過；開盤就站上停損的不空）",
            "停損：訊號那天往前 10 天的最高點，之後每天往下移到最近 10 天的最高點；盤中碰到就回補；最多 60 個交易日",
            "這是粗略的回測：沒有扣融券費用、借券費，也沒看這檔能不能融券，下單前要確認",
            "每筆 10 萬元；已扣手續費＋證交稅 0.3%",
        ],
    },
]
MODELS += [
    {
        "key": "bbWalk", "cat": "boll", "name": "布林沿上軌走", "ref": 17, "side": "long",
        "idea": "2026-12-10 使用者（布林帶影片「90% 的人用反」）：族群股回測 11 種布林用法，最好的是「沿上軌走」——連 3 天收盤在 20 日布林上軌之上、"
                "而且大趨勢向上（每筆平均 2024／前一年／近一年 +2.7%／+4.5%／+5.5%，隨便買 +1.0%／+1.9%／+2.2%）；碰下軌抄底三段都輸。"
                "出場照影片改成「收盤跌破中軌、連 3 天站不回才賣」（隔天開盤進的回測：+2.2%／+4.0%／+8.5%，原本 10 天低點移動停損 +1.4%／+3.2%／+4.6%；"
                "代價是多抱約 4 天、虧的那幾筆每筆多虧約 1 個百分點）。",
        "rules": [
            "20 日布林上軌＝20 日均線＋2 倍標準差（20 根收盤）",
            "連 3 天收盤在上軌之上，第 3 天才算（前一天還沒連 3 天）",
            "大趨勢向上：收盤在 50 日均線上，而且 50 日均線比 10 天前高",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤買（開盤就漲停 9.5% 以上買不到的跳過；開盤就跌破停損的不買）",
            "出場：收盤跌破中軌（20 日線），而且連 3 天站不回，第 3 天收盤賣（影片：中軌才是分水嶺，碰上軌不是賣點）",
            "停損：訊號那天往前 10 天（含當天）的最低點，固定不移，盤中碰到就出",
            "最多抱 60 個交易日，到期收盤賣；同一檔持有中不重複買",
            "每筆 10 萬元；已扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%",
        ],
    },
    {
        "key": "bbWalkShort", "cat": "boll", "name": "布林沿下軌走（空）", "ref": 18, "side": "short",
        "idea": "2026-12-10 使用者：布林沿上軌走的空方——連 3 天收盤在 20 日布林下軌之下、大趨勢向下。注意：族群股回測三段時間放空都賠"
                "（每筆 −2.9%／−4.9%／−4.3%，比隨便空 −1.3%／−1.2%／−2.3% 還差：多頭年跌出下軌後常強力反彈軋空），當弱勢、避開名單看，不建議照著放空。",
        "rules": [
            "20 日布林下軌＝20 日均線－2 倍標準差（20 根收盤）",
            "連 3 天收盤在下軌之下，第 3 天才算（前一天還沒連 3 天）",
            "大趨勢向下：收盤在 50 日均線下，而且 50 日均線比 10 天前低",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤空（開盤就跌停 9.5% 以上空不到的跳過；開盤就站上停損的不空）",
            "停損：訊號那天往前 10 天的最高點，之後每天往下移到最近 10 天的最高點；盤中碰到就回補；最多 60 個交易日",
            "這是粗略的回測：沒有扣融券費用、借券費，也沒看這檔能不能融券，下單前要確認",
            "每筆 10 萬元；已扣手續費＋證交稅 0.3%",
        ],
    },
]
MODELS += [
    {
        "key": "bbSqueeze", "cat": "boll", "name": "布林擠壓突破", "ref": 19, "side": "long",
        "idea": "2026-12-10 使用者的核心操作：帶子擠壓（收縮）之後第一根碰上軌，上軌往上、下軌往下「同時張開」才算數，沒有一起張開是假突破。"
                "族群股回測（收盤進）：兩軌一起張開每筆 −0.4%／+3.2%／+4.4%，沒一起張開 −1.1%／+2.0%／+2.3%（三段都比較差，觀念成立）；"
                "再要求收盤站上上軌 −0.3%／+4.2%／+5.2%，其中多頭趨勢盤（均線 5>10>20>60＋DIF 在零軸上）+2.8%／+5.1%／+8.9%。"
                "2024 那年整體偏弱；名單裡會寫這檔現在是什麼盤，多頭趨勢盤的優先。",
        "rules": [
            "帶寬＝（上軌－下軌）÷中軌；擠壓＝帶寬排在近 125 天最窄的 2 成，前 5 天內出現過",
            "第一根碰上軌：今天最高 ≥ 上軌，而且前 5 天都沒碰過上軌",
            "兩軌一起張開：今天上軌比昨天高、下軌比昨天低",
            "收盤站上上軌（只有盤中碰到、收盤沒站上的不算）",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤買（開盤就漲停 9.5% 以上買不到的跳過；開盤就跌破停損的不買）",
            "出場：收盤跌破中軌（20 日線），而且連 3 天站不回，第 3 天收盤賣",
            "停損：訊號那天往前 10 天（含當天）的最低點，固定不移，盤中碰到就出",
            "最多抱 60 個交易日，到期收盤賣；同一檔持有中不重複買",
            "每筆 10 萬元；已扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%",
        ],
    },
    {
        "key": "bbSqueezeShort", "cat": "boll", "name": "布林擠壓跌破（空）", "ref": 20, "side": "short",
        "idea": "2026-12-10 使用者：擠壓突破的空方——擠壓之後第一根碰下軌、兩軌同時張開、收盤跌破下軌。"
                "族群股回測放空：當根就空 −0.3%／+0.5%／+4.6%；等 1～2 天兩軌持續張開再空、而且是震盪盤 +1.3%／+0.3%／+7.0%（唯一三段都賺的放空法）；"
                "已經是空頭趨勢盤才空就太晚（−0.6%／−1.5%／+2.9%）。手上有多單的當警訊；要空等隔天、後天兩軌還在張開再說。",
        "rules": [
            "帶寬＝（上軌－下軌）÷中軌；擠壓＝帶寬排在近 125 天最窄的 2 成，前 5 天內出現過",
            "第一根碰下軌：今天最低 ≤ 下軌，而且前 5 天都沒碰過下軌",
            "兩軌一起張開：今天上軌比昨天高、下軌比昨天低",
            "收盤跌破下軌",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤空（開盤就跌停 9.5% 以上空不到的跳過；開盤就站上停損的不空）",
            "停損：訊號那天往前 10 天的最高點，之後每天往下移到最近 10 天的最高點；盤中碰到就回補；最多 60 個交易日",
            "這是粗略的回測：沒有扣融券費用、借券費，也沒看這檔能不能融券，下單前要確認",
            "每筆 10 萬元；已扣手續費＋證交稅 0.3%",
        ],
    },
    {
        "key": "mrlKeyUp", "cat": "trend", "name": "日線站上關鍵點", "ref": 22, "side": "long",
        "idea": "2026-12-10 使用者：盤後選股再加一個「日線圖站上關鍵點」，盤中站上日線關鍵點也要看得到。"
                "「最小阻力線多」要趨勢已經偏多才算；這一個是趨勢還沒確認偏多、但收盤已經站上上方關鍵點（K 線圖上那條黑色虛線）的，早一步看到。"
                "族群股回測（收盤進、停損最近 15 天最低每天跟著移、最多 60 天，每筆，2024／前一年／近一年）："
                "這一個 +1.1%／+3.3%／+6.6%（勝率 32～35%），已經偏多又突破的（最小阻力線多）+1.6%／+5.4%／+10.3%，隨便買 −0.2%／+3.1%／+3.7%。"
                "收盤還在百日線下面的站上關鍵點沒有優勢（+0.1%／+1.7%／−0.6%，另一套出場）、偏空狀態的也是，所以不列。"
                "趨勢還沒確認，贏面比「最小阻力線多」小，停損要照做。",
        "rules": [
            "最小阻力線空手（那套規則現在沒有部位）",
            "今天收盤第一次站上「上方關鍵點」（K 線圖上的黑色虛線，也就是提醒線；前一天收盤還在它下面，收盤剛好等於也算）",
            "趨勢還沒確認偏多（已經偏多又突破的是「最小阻力線多」，兩個不會重複）",
            "收盤在一百日指數均線（EMA100）上方，而且不是偏空狀態（回測：在百日線下的沒有優勢）",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤買（開盤就漲停 9.5% 以上買不到的跳過；開盤就在停損下面的不買）",
            "停損：最近 15 天（到前一天為止）的最低點，每天跟著往上移（也當停利），盤中碰到就出（開盤就跌破＝開盤價）",
            "最多抱 60 個交易日，到期收盤賣；同一檔持有中不重複買",
            "每筆 10 萬元；已扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%",
        ],
    },
    {
        "key": "bbOpen", "cat": "boll", "name": "布林開口突破", "ref": 21, "side": "long",
        "idea": "2026-12-10 使用者問：擠壓要「近半年最窄 2 成」會不會太嚴（定穎投控 12/1 站上上軌卻沒被選到）。回測結果：日線上有沒有先擠壓不是重點，"
                "有用的是「前 5 天沒碰過上軌、今天第一次碰到，而且上下軌一起張開」。族群股回測（收盤進、同一套出場，每筆）："
                "有擠壓 −0.4%／+3.2%／+4.4%；沒擠壓的 +2.2%／+2.9%／+6.5%，其中收盤站上上軌 +2.7%／+2.8%／+7.5%（勝率 36～39%）；隨便買約 +0.3%／+2.0%／+2.6%。"
                "所以沒擠壓的另外算這一個模型（有擠壓的還是「布林擠壓突破」，兩個不會重複）。K 線圖上寫「開口突破↑」，後面三天一樣追蹤開／縮。",
        "rules": [
            "之前沒有擠壓：前 5 天內帶寬（（上軌－下軌）÷中軌）都不是近 125 天最窄的 2 成（有擠壓的歸「布林擠壓突破」）",
            "第一根碰上軌：今天最高 ≥ 上軌，而且前 5 天都沒碰過上軌",
            "兩軌一起張開：今天上軌比昨天高、下軌比昨天低",
            "收盤站上上軌（只有盤中碰到、收盤沒站上的不算）",
            "收盤 ≥ 10 元、20 日平均成交值 ≥ 3000 萬；不看大盤",
        ],
        "backtestRules": [
            "訊號隔天開盤買（開盤就漲停 9.5% 以上買不到的跳過；開盤就跌破停損的不買）",
            "出場：收盤跌破中軌（20 日線），而且連 3 天站不回，第 3 天收盤賣",
            "停損：訊號那天往前 10 天（含當天）的最低點，固定不移，盤中碰到就出",
            "最多抱 60 個交易日，到期收盤賣；同一檔持有中不重複買",
            "每筆 10 萬元；已扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%",
        ],
    },
]
COMMON_RULES = [
    "一般股票（不含 ETF）、收盤 ≥ 10 元、20 日均成交值 ≥ 3000 萬",
    "條件剛成立那天才算訊號（前一天沒成立）",
]
BACKTEST_RULES = [
    "訊號隔天開盤買（開盤就漲停買不到的跳過），持有 10 個交易日收盤賣；中途收盤跌破月線就當天收盤賣",
    "同一檔持有中不重複買；每筆 10 萬元，已扣手續費（買賣各 0.1425% × 2.8 折）＋證交稅 0.3%",
    "報酬率的本金＝最大資金需求（同時持有最多幾檔 × 10 萬），不是固定本金",
]

_state: dict[str, Any] = {"running": False, "lastRunAt": None, "lastError": None, "backfill": {}, "computedKey": None, "computeSeconds": None}
PICK_LISTS_MAX_TRIES = 3       # 同一份資料算每日名單連續失敗這麼多次就先不試（資料有變再算）：壞掉的時候不要每 30 分鐘白讀一次全部日K
_lock = threading.Lock()
_started = False


# ------------------------------------------------------------------ 資料表

def _schema(connection: Any) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS model_inst_daily (
            trade_date TEXT NOT NULL, stock_code TEXT NOT NULL,
            foreign_net INTEGER NOT NULL, trust_net INTEGER NOT NULL, dealer_net INTEGER NOT NULL,
            PRIMARY KEY (trade_date, stock_code)
        );
        CREATE TABLE IF NOT EXISTS model_margin_daily (
            trade_date TEXT NOT NULL, stock_code TEXT NOT NULL, balance INTEGER NOT NULL,
            PRIMARY KEY (trade_date, stock_code)
        );
        CREATE TABLE IF NOT EXISTS model_short_daily (
            trade_date TEXT NOT NULL, stock_code TEXT NOT NULL, balance INTEGER NOT NULL,
            PRIMARY KEY (trade_date, stock_code)
        );
        -- 主鍵以日期開頭，開 K 線圖是按代號查（daily_extras）：沒有這三個索引，每開一檔就把三張幾十萬筆的表整張掃過
        CREATE INDEX IF NOT EXISTS idx_model_inst_code ON model_inst_daily (stock_code, trade_date, foreign_net, trust_net, dealer_net);
        CREATE INDEX IF NOT EXISTS idx_model_margin_code ON model_margin_daily (stock_code, trade_date, balance);
        CREATE INDEX IF NOT EXISTS idx_model_short_code ON model_short_daily (stock_code, trade_date, balance);
        CREATE TABLE IF NOT EXISTS model_daytrade_daily (
            trade_date TEXT NOT NULL, stock_code TEXT NOT NULL, lots INTEGER NOT NULL,
            PRIMARY KEY (trade_date, stock_code)
        );
        CREATE TABLE IF NOT EXISTS model_revenue (
            stock_code TEXT NOT NULL, ym TEXT NOT NULL, revenue INTEGER NOT NULL, announced TEXT,
            PRIMARY KEY (stock_code, ym)
        );
        CREATE TABLE IF NOT EXISTS model_index_daily (
            index_id TEXT NOT NULL, trade_date TEXT NOT NULL, close REAL NOT NULL,
            PRIMARY KEY (index_id, trade_date)
        );
        CREATE TABLE IF NOT EXISTS model_fetch_log (
            kind TEXT NOT NULL, key TEXT NOT NULL, rows INTEGER NOT NULL, at TEXT NOT NULL,
            PRIMARY KEY (kind, key)
        );
        CREATE TABLE IF NOT EXISTS stock_models_cache (
            key TEXT PRIMARY KEY, input_key TEXT NOT NULL, payload TEXT NOT NULL, at TEXT NOT NULL
        );
        """
    )


def _now() -> datetime:
    return datetime.now(TW_TZ)


# ------------------------------------------------------------------ FinMind 解析（純函式，測試用）

def parse_institutional(payload: Any) -> dict[str, dict[str, tuple[int, int, int]]]:
    """FinMind TaiwanStockInstitutionalInvestorsBuySell（一天整個市場）→ {日期: {代號: (外資淨, 投信淨, 自營淨)}}，單位股。"""
    out: dict[str, dict[str, list[int]]] = {}
    rows = payload.get("data") if isinstance(payload, dict) else None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("stock_id") or "").strip().upper()
        day = str(row.get("date") or "")[:10]
        if not code or len(day) != 10:
            continue
        try:
            net = int(row.get("buy") or 0) - int(row.get("sell") or 0)
        except (TypeError, ValueError):
            continue
        name = str(row.get("name") or "")
        slot = out.setdefault(day, {}).setdefault(code, [0, 0, 0])
        if name in ("Foreign_Investor", "Foreign_Dealer_Self"):
            slot[0] += net
        elif name == "Investment_Trust":
            slot[1] += net
        elif name in ("Dealer_self", "Dealer_Hedging", "Dealer"):
            slot[2] += net
    return {d: {c: (v[0], v[1], v[2]) for c, v in m.items()} for d, m in out.items()}


def parse_margin(payload: Any) -> dict[str, dict[str, int]]:
    """FinMind TaiwanStockMarginPurchaseShortSale → {日期: {代號: 融資餘額（張）}}。"""
    out: dict[str, dict[str, int]] = {}
    for row in (payload.get("data") if isinstance(payload, dict) else None) or []:
        try:
            out.setdefault(str(row["date"])[:10], {})[str(row["stock_id"]).strip().upper()] = int(row.get("MarginPurchaseTodayBalance") or 0)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out


def parse_short(payload: Any) -> dict[str, dict[str, int]]:
    """FinMind TaiwanStockMarginPurchaseShortSale → {日期: {代號: 融券餘額（張）}}（券資比用，2026-11-28 做空模型）。"""
    out: dict[str, dict[str, int]] = {}
    for row in (payload.get("data") if isinstance(payload, dict) else None) or []:
        try:
            out.setdefault(str(row["date"])[:10], {})[str(row["stock_id"]).strip().upper()] = int(row.get("ShortSaleTodayBalance") or 0)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out


def parse_daytrade(payload: Any) -> dict[str, dict[str, int]]:
    """FinMind TaiwanStockDayTrading → {日期: {代號: 現股當沖量（張）}}（Volume 是股）。"""
    out: dict[str, dict[str, int]] = {}
    for row in (payload.get("data") if isinstance(payload, dict) else None) or []:
        try:
            out.setdefault(str(row["date"])[:10], {})[str(row["stock_id"]).strip().upper()] = int(round(float(row.get("Volume") or 0) / 1000))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out


def parse_revenue(payload: Any) -> list[tuple[str, str, int, str | None]]:
    """FinMind TaiwanStockMonthRevenue → [(代號, 營收月份 YYYY-MM, 營收, 公布日)]。"""
    out = []
    rows = payload.get("data") if isinstance(payload, dict) else None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("stock_id") or "").strip().upper()
        try:
            y, m, rev = int(row.get("revenue_year")), int(row.get("revenue_month")), int(row.get("revenue") or 0)
        except (TypeError, ValueError):
            continue
        if not code or not (1 <= m <= 12) or rev <= 0:
            continue
        announced = str(row.get("create_time") or "")[:10] or None
        out.append((code, f"{y:04d}-{m:02d}", rev, announced if announced and len(announced) == 10 else None))
    return out


def parse_index(payload: Any) -> dict[str, float]:
    out = {}
    rows = payload.get("data") if isinstance(payload, dict) else None
    for row in rows or []:
        try:
            out[str(row["date"])[:10]] = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


# ------------------------------------------------------------------ 回補

FINMIND_MAX_BYTES = 30 * 1024 * 1024   # 一天整個市場約 1MB；超過就是 FinMind 回了一大段日期，不要把記憶體吃光


def _finmind(params: dict[str, str]) -> Any:
    """FinMind v4（共用券商分點收集器的每小時限流與 token）。失敗時把 FinMind 回的訊息帶出來（2026-11-27 第一次上線
    整個市場依日期的查詢都回 400，看不到原因）。"""
    import urllib.error
    import urllib.parse
    import urllib.request

    from finmind_broker_branch_collector import _hourly_limiter, _token

    token = _token()
    if not token:
        raise RuntimeError("FINMIND_TOKEN 尚未設定")
    _hourly_limiter.acquire()
    request = urllib.request.Request(FINMIND_DATA_URL + "?" + urllib.parse.urlencode(params),
                                     headers={"Accept": "application/json", "Authorization": f"Bearer {token}", "User-Agent": "HanStock-StockModels/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            raw = response.read(FINMIND_MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        try:
            body = error.read(400).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        raise RuntimeError(f"HTTP {error.code}: {body}"[:300]) from None
    if len(raw) > FINMIND_MAX_BYTES:
        raise RuntimeError("回傳太大（可能是一段日期而不是一天），不收")
    payload = json.loads(raw)
    status = payload.get("status") if isinstance(payload, dict) else None
    if status not in (None, 200, "200"):
        raise RuntimeError(f"FinMind status={status}: {payload.get('msg')}"[:300])
    return payload


def _fetch_day(fetch: Callable[[dict[str, str]], Any], dataset: str, day: str) -> Any:
    """整個市場某一天：FinMind 文件寫的是只給 start_date（給了 end_date 會回 400）；不行再試 start＝end。"""
    try:
        return fetch({"dataset": dataset, "start_date": day})
    except Exception as first:  # noqa: BLE001
        try:
            return fetch({"dataset": dataset, "start_date": day, "end_date": day})
        except Exception as second:  # noqa: BLE001
            raise RuntimeError(f"{first} ／ {second}"[:400]) from None


def _logged(connection: Any, kind: str) -> dict[str, tuple[int, str]]:
    return {str(r["key"]): (int(r["rows"]), str(r["at"])) for r in connection.execute("SELECT key, rows, at FROM model_fetch_log WHERE kind = ?", (kind,))}


def _log(connection: Any, kind: str, key: str, rows: int) -> None:
    connection.execute("INSERT OR REPLACE INTO model_fetch_log (kind, key, rows, at) VALUES (?, ?, ?, ?)", (kind, key, int(rows), _now().isoformat(timespec="seconds")))


def _retry_ok(entry: tuple[int, str] | None, recent: bool) -> bool:
    """抓過但空的：最近幾天的隔 3 小時再試，舊的一天試一次。抓到資料的不再抓。"""
    if entry is None:
        return True
    rows, at = entry
    if rows > 0:
        return False
    try:
        age = (_now() - datetime.fromisoformat(at)).total_seconds()
    except ValueError:
        return True
    return age >= (INST_RETRY_RECENT_SECONDS if recent else 86400)


# 2026-11-27：正式站的 FinMind 是免費註冊帳號（"Your level is register"），「整個市場一天」只有付費會員能用。使用者選「免費帳號慢慢補」：
# 改成一檔一檔抓（帶 data_id，一次拿那檔一年多），只抓成交值夠大的（才可能入選），每輪最多 PER_STOCK_CALLS 次（免費每小時約 600 次，每 30 分鐘一輪）。
# 回補完以後每天的新資料用我們自己收的官方表（法人 institutional_daily、融資 margin_daily、當沖 daytrade_daily、月營收 revenue_month）。
PER_STOCK_CALLS = max(0, int(os.getenv("HANSTOCK_STOCK_MODELS_PER_STOCK_CALLS", "280")))
PER_STOCK_KINDS: list[tuple[str, str, int]] = [   # (種類, FinMind dataset, 往回抓幾天)
    ("inst", "TaiwanStockInstitutionalInvestorsBuySell", 400),
    ("margin", "TaiwanStockMarginPurchaseShortSale", 400),
    ("daytrade", "TaiwanStockDayTrading", 400),
    ("revenue", "TaiwanStockMonthRevenue", 840),
    ("short", "TaiwanStockMarginPurchaseShortSale", 400),   # 融券餘額（券資比，2026-11-28 做空模型）：融資那份當初只存了融資
]
PER_STOCK_MIN_AVG_VALUE = 15_000_000   # 近一年平均每天成交值（元）至少這麼多才補


def _is_level_error(exc: Exception) -> bool:
    return "level is" in str(exc)


def _is_quota_error(exc: Exception) -> bool:
    msg = str(exc)
    return "upper limit" in msg or "HTTP 402" in msg or "HTTP 429" in msg


def _level_blocked() -> bool:
    """這一天內 FinMind 說過等級不夠（整個市場一天的查法不能用）。"""
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT at FROM model_fetch_log WHERE kind = 'meta' AND key = 'level'").fetchone()
    if not row:
        return False
    try:
        return (_now() - datetime.fromisoformat(str(row["at"]))).total_seconds() < 86400
    except ValueError:
        return False


def _liquid_codes(days: int = 260) -> list[str]:
    """近一年平均成交值夠大的一般股票，成交值大的在前（先補）。"""
    from daily_bars_store import recent_bar_dates

    dates = recent_bar_dates(days)
    if not dates:
        return []
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT stock_code, AVG(close * volume) AS v FROM bars_1d WHERE bar_time >= ? GROUP BY stock_code HAVING v * 1000 >= ? ORDER BY v DESC",
            (dates[-1], PER_STOCK_MIN_AVG_VALUE),
        ).fetchall()
    out = []
    for row in rows:
        code = str(row["stock_code"]).strip().upper()
        if len(code) == 4 and code.isdigit() and not code.startswith("00"):
            out.append(code)
    return out


def per_stock_progress(codes: list[str] | None = None) -> dict[str, int]:
    codes = codes if codes is not None else _liquid_codes()
    with get_connection() as connection:
        _schema(connection)
        logs = {kind: _logged(connection, "stk:" + kind) for kind, _, _ in PER_STOCK_KINDS}
    done = sum(1 for c in codes if all(c in logs[k] for k, _, _ in PER_STOCK_KINDS))
    return {"codes": len(codes), "done": done}


def backfill_per_stock(fetch: Callable[[dict[str, str]], Any], budget: int) -> dict[str, Any]:
    """一檔一檔補一年（免費帳號）。每檔四種都抓完才換下一檔；抓到的不再抓，空的隔一天再試；額度用完就停，下一輪接著補。"""
    codes = _liquid_codes()
    with get_connection() as connection:
        _schema(connection)
        logs = {kind: _logged(connection, "stk:" + kind) for kind, _, _ in PER_STOCK_KINDS}
    calls = 0
    out: dict[str, Any] = {"codes": len(codes), "calls": 0, "saved": 0, "errors": []}
    now = _now()
    for code in codes:
        if calls >= budget:
            break
        for kind, dataset, back in PER_STOCK_KINDS:
            entry = logs[kind].get(code)
            if entry and not _retry_ok(entry, recent=False):
                continue
            if calls >= budget:
                break
            params = {"dataset": dataset, "data_id": code, "start_date": (now - timedelta(days=back)).strftime("%Y-%m-%d")}
            try:
                calls += 1
                payload = fetch(params)
            except Exception as exc:  # noqa: BLE001
                out["errors"].append(f"{kind} {code}: {exc}"[:200])
                if _is_quota_error(exc):
                    out["stopped"] = "quota"
                    out["calls"] = calls
                    out.update(per_stock_progress(codes))
                    return out
                continue
            with get_connection() as connection:
                _schema(connection)
                if kind == "revenue":
                    rows = parse_revenue(payload)
                    connection.executemany("INSERT OR REPLACE INTO model_revenue (stock_code, ym, revenue, announced) VALUES (?, ?, ?, ?)", rows)
                    n = len(rows)
                else:
                    parsed = {"inst": parse_institutional, "margin": parse_margin, "daytrade": parse_daytrade, "short": parse_short}[kind](payload)
                    table, cols = {"inst": ("model_inst_daily", "foreign_net, trust_net, dealer_net"), "margin": ("model_margin_daily", "balance"),
                                   "daytrade": ("model_daytrade_daily", "lots"), "short": ("model_short_daily", "balance")}[kind]
                    values = [(day, c, *(v if isinstance(v, tuple) else (v,))) for day, m in parsed.items() for c, v in m.items() if c == code]
                    connection.executemany(f"INSERT OR REPLACE INTO {table} (trade_date, stock_code, {cols}) VALUES (?, ?, {','.join('?' for _ in cols.split(','))})", values)
                    n = len(values)
                _log(connection, "stk:" + kind, code, n)
            out["saved"] += n
    out["calls"] = calls
    out.update(per_stock_progress(codes))
    return out


DAILY_DATASETS: dict[str, tuple[str, Callable[[Any], dict[str, dict[str, Any]]], str, str]] = {
    "inst": ("TaiwanStockInstitutionalInvestorsBuySell", parse_institutional, "model_inst_daily", "foreign_net, trust_net, dealer_net"),
    "margin": ("TaiwanStockMarginPurchaseShortSale", parse_margin, "model_margin_daily", "balance"),
    "daytrade": ("TaiwanStockDayTrading", parse_daytrade, "model_daytrade_daily", "lots"),
}


def backfill(trade_dates: list[str], *, fetch: Callable[[dict[str, str]], Any] | None = None, max_calls: int = 1000) -> dict[str, Any]:
    """補法人、融資、當沖（每個交易日一次、整個市場）、月營收（每月一次）、指數。trade_dates 新到舊。"""
    fetch = fetch or _finmind
    initialize_database()
    calls = 0
    result: dict[str, Any] = {"inst": 0, "margin": 0, "daytrade": 0, "revenue": 0, "index": 0, "errors": []}
    today = _now().strftime("%Y-%m-%d")
    level_blocked = _level_blocked()

    def mark_level() -> None:
        nonlocal level_blocked
        level_blocked = True
        with get_connection() as connection:
            _schema(connection)
            _log(connection, "meta", "level", 0)

    for kind, (dataset, parse, table, cols) in DAILY_DATASETS.items():
        if level_blocked:
            break
        with get_connection() as connection:
            _schema(connection)
            done = _logged(connection, kind)
        fails = 0
        for i, day in enumerate(trade_dates):
            if calls >= max_calls or fails >= 5:
                break
            if day == today and _now().strftime("%H:%M") < "16:30":   # 今天的盤後才有
                continue
            if not _retry_ok(done.get(day), recent=i < 3):
                continue
            try:
                calls += 1
                parsed = parse(_fetch_day(fetch, dataset, day)).get(day, {})
            except Exception as exc:  # noqa: BLE001
                fails += 1
                result["errors"].append(f"{kind} {day}: {type(exc).__name__}: {exc}"[:200])
                if _is_level_error(exc):
                    mark_level()
                    break
                continue
            values = [(day, code, *(v if isinstance(v, tuple) else (v,))) for code, v in parsed.items()]
            with get_connection() as connection:
                _schema(connection)
                connection.executemany(f"INSERT OR REPLACE INTO {table} (trade_date, stock_code, {cols}) VALUES (?, ?, {','.join('?' for _ in cols.split(','))})", values)
                _log(connection, kind, day, len(parsed))
            result[kind] = result.get(kind, 0) + 1
    # 月營收：FinMind 的 date＝營收月份的下個月 1 號；每個 date 抓一次
    now = _now()
    with get_connection() as connection:
        _schema(connection)
        done_rev = _logged(connection, "revenue")
    y, m = now.year, now.month
    for back in range(REVENUE_MONTHS):
        if calls >= max_calls or level_blocked:
            break
        yy, mm = y, m - back
        while mm <= 0:
            yy, mm = yy - 1, mm + 12
        key = f"{yy:04d}-{mm:02d}-01"
        if not _retry_ok(done_rev.get(key), recent=back < 2):
            continue
        try:
            calls += 1
            rows = parse_revenue(_fetch_day(fetch, "TaiwanStockMonthRevenue", key))
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"revenue {key}: {type(exc).__name__}: {exc}"[:200])
            if _is_level_error(exc):
                mark_level()
            continue
        with get_connection() as connection:
            _schema(connection)
            connection.executemany("INSERT OR REPLACE INTO model_revenue (stock_code, ym, revenue, announced) VALUES (?, ?, ?, ?)", rows)
            _log(connection, "revenue", key, len(rows))
        result["revenue"] += 1
    # 指數：每次補最近一年多（2 次呼叫），一天一次就好
    with get_connection() as connection:
        _schema(connection)
        done_idx = _logged(connection, "index")
    stamp = now.strftime("%Y-%m-%d") + ("pm" if now.strftime("%H:%M") >= "15:00" else "am")
    if trade_dates and done_idx.get("all", (0, ""))[1][:10] + ("pm" if done_idx.get("all", (0, "T00:00"))[1][11:16] >= "15:00" else "am") != stamp:
        start = (date.fromisoformat(trade_dates[-1]) - timedelta(days=10)).isoformat()
        total = 0
        for index_id in ("TAIEX", "TPEx"):
            try:
                calls += 1
                closes = parse_index(fetch({"dataset": "TaiwanStockPrice", "data_id": index_id, "start_date": start}))
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"index {index_id}: {type(exc).__name__}: {exc}"[:200])
                continue
            with get_connection() as connection:
                _schema(connection)
                connection.executemany("INSERT OR REPLACE INTO model_index_daily (index_id, trade_date, close) VALUES (?, ?, ?)", [(index_id, d, c) for d, c in closes.items()])
            total += len(closes)
        with get_connection() as connection:
            _schema(connection)
            _log(connection, "index", "all", total)
        result["index"] = total
    if level_blocked:   # 免費帳號：一檔一檔補
        result["levelBlocked"] = True
        result["perStock"] = backfill_per_stock(fetch, PER_STOCK_CALLS)
        calls += result["perStock"]["calls"]
    result["calls"] = calls
    return result


# ------------------------------------------------------------------ 載入

def load_days() -> int:
    """收盤名單和盤中預告都讀這麼多天日K（兩邊要一樣，算出來才對得上）：回測一年＋暖身＋最小阻力線、RSI 要的均線天數。"""
    return BACKTEST_DAYS + WARMUP_DAYS + MRL_EXTRA_DAYS + RSI_EXTRA_DAYS


def _trade_dates(limit: int) -> list[str]:
    from daily_bars_store import recent_bar_dates

    return recent_bar_dates(limit)


def _rows_by_day(connection: Any, columns: str, table: str, since: str, until: str) -> Iterator[Any]:
    """整張表 since～until 的列（日期舊到新），一天讀一包：一年幾十萬列，一次全拿會多佔一百多 MB。"""
    for (day,) in connection.execute(f"SELECT DISTINCT trade_date FROM {table} WHERE trade_date >= ? AND trade_date <= ? ORDER BY trade_date", (since, until)).fetchall():
        yield from fetch_rows(connection, f"SELECT trade_date, stock_code, {columns} FROM {table} WHERE trade_date = ?", (day,))


def _load_inst(since: str, until: str) -> dict[str, dict[str, tuple[int, int]]]:
    """{代號: {日期: (外資淨, 投信淨)}}（股）。FinMind 回補的為主，沒有的那天用官方 institutional_daily。"""
    from chips_daily import _schema as chips_schema

    out: dict[str, dict[str, tuple[int, int]]] = {}
    with get_connection() as connection:
        _schema(connection)
        chips_schema(connection)
        for row in _rows_by_day(connection, "foreign_net, trust_net", "institutional_daily", since, until):
            out.setdefault(str(row["stock_code"]).upper(), {})[str(row["trade_date"])] = (int(row["foreign_net"]), int(row["trust_net"]))
        for row in _rows_by_day(connection, "foreign_net, trust_net", "model_inst_daily", since, until):
            out.setdefault(str(row["stock_code"]).upper(), {})[str(row["trade_date"])] = (int(row["foreign_net"]), int(row["trust_net"]))
    return out


def _inst_dates(since: str, until: str) -> set[str]:
    with get_connection() as connection:
        _schema(connection)
        a = {str(r["trade_date"]) for r in connection.execute("SELECT DISTINCT trade_date FROM model_inst_daily WHERE trade_date >= ? AND trade_date <= ?", (since, until))}
        try:
            b = {str(r["trade_date"]) for r in connection.execute("SELECT DISTINCT trade_date FROM institutional_daily WHERE trade_date >= ? AND trade_date <= ?", (since, until))}
        except Exception:  # noqa: BLE001
            b = set()
    return a | b


def _load_tdcc(codes: list[str]) -> dict[str, list[tuple[str, float, float, int]]]:
    """{代號: [(集保結算日, 400 張以上持股比%, 1000 張以上持股比%, 總股東人數)] 舊到新}。"""
    out: dict[str, dict[str, list[float]]] = {}
    levels = ",".join(str(x) for x in (*BIG_HOLDER_LEVELS, 17))
    with get_connection() as connection:
        _fundamentals_schema(connection)
        for start in range(0, len(codes), 400):
            batch = codes[start:start + 400]
            rows = fetch_rows(
                connection,
                f"SELECT data_date, stock_code, level, holders, pct FROM tdcc_weekly WHERE stock_code IN ({','.join('?' for _ in batch)}) AND level IN ({levels})",
                tuple(batch),
                by="stock_code",
            )
            for row in rows:
                slot = out.setdefault(str(row["stock_code"]).upper(), {}).setdefault(str(row["data_date"]), [0.0, 0.0, 0])
                level = int(row["level"])
                if level == 17:
                    slot[2] = int(row["holders"])
                    continue
                slot[0] += float(row["pct"])
                if level == THOUSAND_LEVEL:
                    slot[1] += float(row["pct"])
    return {c: sorted((d, v[0], v[1], int(v[2])) for d, v in m.items()) for c, m in out.items()}


def _load_daily_map(table: str, col: str, since: str, until: str, official: tuple[str, str, float] | None = None) -> tuple[dict[str, dict[str, int]], set[str]]:
    """融資／當沖：{代號: {日期: 值}}、有資料的日期。official＝(官方表, 欄位, 倍數)：有的日子用官方的（2026-11-27 免費帳號只補一年，之後靠官方表）。"""
    out: dict[str, dict[str, int]] = {}
    days: set[str] = set()
    with get_connection() as connection:
        _schema(connection)
        for row in _rows_by_day(connection, f"{col} AS v", table, since, until):
            d = str(row["trade_date"])
            days.add(d)
            out.setdefault(str(row["stock_code"]).upper(), {})[d] = int(row["v"])
        if official:
            otable, ocol, scale = official
            try:
                rows = list(_rows_by_day(connection, f"{ocol} AS v", otable, since, until))
            except Exception:  # noqa: BLE001
                rows = []
            for row in rows:
                if row["v"] is None:
                    continue
                d = str(row["trade_date"])
                days.add(d)
                out.setdefault(str(row["stock_code"]).upper(), {})[d] = int(round(float(row["v"]) * scale))
    return out, days


def _load_revenue() -> dict[str, dict[str, tuple[int, str | None]]]:
    """{代號: {月份: (營收元, 公布日)}}。官方 revenue_month（千元，含去年同月）先放，FinMind 回補的蓋過去（單位一致：元）。"""
    out: dict[str, dict[str, tuple[int, str | None]]] = {}
    with get_connection() as connection:
        _schema(connection)
        try:
            off = fetch_rows(connection, "SELECT code, ym, rev, last_year_rev, first_seen FROM revenue_month", by="ym")
        except Exception:  # noqa: BLE001
            off = []
        for row in off:
            code, ym = str(row["code"]).upper(), str(row["ym"])
            m = out.setdefault(code, {})
            if row["rev"] is not None and row["rev"] > 0:
                m[ym] = (int(round(float(row["rev"]) * 1000)), (str(row["first_seen"])[:10] if row["first_seen"] else None))
            prev = _ym_minus(ym, 12)
            if row["last_year_rev"] is not None and row["last_year_rev"] > 0 and prev not in m:
                m[prev] = (int(round(float(row["last_year_rev"]) * 1000)), None)
        for row in fetch_rows(connection, "SELECT stock_code, ym, revenue, announced FROM model_revenue", by="stock_code"):
            out.setdefault(str(row["stock_code"]).upper(), {})[str(row["ym"])] = (int(row["revenue"]), row["announced"])
    return out


def _load_index(since: str) -> dict[str, list[tuple[str, float]]]:
    out: dict[str, list[tuple[str, float]]] = {}
    with get_connection() as connection:
        _schema(connection)
        for row in connection.execute("SELECT index_id, trade_date, close FROM model_index_daily WHERE trade_date >= ? ORDER BY trade_date", (since,)):
            out.setdefault(str(row["index_id"]), []).append((str(row["trade_date"]), float(row["close"])))
    return out


def _names() -> dict[str, str]:
    with get_connection() as connection:
        return {str(r["stock_code"]).upper(): str(r["stock_name"]) for r in connection.execute("SELECT stock_code, stock_name FROM stocks")}


# ------------------------------------------------------------------ 特徵與訊號（純函式）

def _ma(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    acc = 0.0
    for i, v in enumerate(values):
        acc += v
        if i >= n:
            acc -= values[i - n]
        if i >= n - 1:
            out[i] = acc / n
    return out


def _ym_minus(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - n
    while m <= 0:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}"


def revenue_yoy_at(revenue: dict[str, tuple[int, str | None]], day: str) -> tuple[str, float, float | None] | None:
    """day 那天看得到的最新一個月營收的 (月份, 年增%, 上個月年增%)。公布日用 FinMind create_time，沒有就當營收月份隔月 10 號。"""
    best = None
    for ym, (_, announced) in revenue.items():
        ann = announced or (_ym_minus(ym, -1) + "-10")
        if ann <= day and (best is None or ym > best):
            best = ym
    if best is None:
        return None

    def yoy(ym: str) -> float | None:
        cur, base = revenue.get(ym), revenue.get(_ym_minus(ym, 12))
        return (cur[0] / base[0] - 1) * 100 if cur and base and base[0] > 0 else None

    now_yoy = yoy(best)
    if now_yoy is None:
        return None
    return best, now_yoy, yoy(_ym_minus(best, 1))


class StockSeries:
    """一檔股票的日K（還原後）與對齊到同一串日期的特徵。"""

    def __init__(self, code: str, bars: list[tuple], inst: dict[str, tuple[int, int]], inst_days: set[str],
                 tdcc: list[tuple[str, float, float, int]], revenue: dict[str, tuple[int, str | None]],
                 margin: dict[str, int] | None = None, margin_days: set[str] | None = None,
                 daytrade: dict[str, int] | None = None, daytrade_days: set[str] | None = None):
        self.code = code
        self.dates = [b[0] for b in bars]
        self.open = [float(b[1]) for b in bars]
        self.high = [float(b[2]) for b in bars]
        self.low = [float(b[3]) for b in bars]
        self.close = [float(b[4]) for b in bars]
        self.vol = [float(b[5]) for b in bars]   # 張
        self.ma5, self.ma10, self.ma20, self.ma60 = _ma(self.close, 5), _ma(self.close, 10), _ma(self.close, 20), _ma(self.close, 60)
        self.v5, self.v20 = _ma(self.vol, 5), _ma(self.vol, 20)
        self.value20 = _ma([c * v * 1000 for c, v in zip(self.close, self.vol)], 20)
        self.inst = inst
        self.inst_days = inst_days
        self.tdcc = tdcc
        self.tdcc_dates = [w[0] for w in tdcc]
        self.revenue = revenue
        self.margin, self.margin_days = margin or {}, margin_days or set()
        self.daytrade, self.daytrade_days = daytrade or {}, daytrade_days or set()
        self.hits: dict[str, set[int]] = {}    # 其他模型發訊號的那幾天（多模型共振用）
        self.market_up: dict[str, bool] | None = None   # 加權指數那天收盤在月線之上（prepare_inputs 給；None＝不判斷）
        self.shares: int | None = None                  # 已發行股數（強勢族群拉回看中小型用）
        self.hot_group: dict[str, str] = {}             # {日期: 當天最強族群裡、這檔所屬排最前面的族群}（attach_hot_groups 給）
        self.cold_group: dict[str, str] = {}            # {日期: 當天最弱族群裡、這檔所屬最弱的族群}（做空模型）
        self.hot_rank: dict[str, int] = {}              # {日期: 這檔所屬最強族群的名次（0＝第 1 名）}
        self.cold_rank: dict[str, int] = {}             # {日期: 這檔所屬最弱族群的名次（0＝最弱）}
        self.short: dict[str, int] = {}                 # 融券餘額（張）
        self.short_days: set[str] = set()

    def short_ratio(self, i: int) -> float | None:
        """券資比（%）＝融券餘額 ÷ 融資餘額。那天融資或融券沒有資料就回 None（不判斷）。"""
        d = self.dates[i]
        if d not in self.short_days or d not in self.margin_days:
            return None
        m, sh = self.margin.get(d, 0), self.short.get(d, 0)
        if m <= 0:
            return 0.0 if sh <= 0 else 999.0
        return sh / m * 100

    def market_ok(self, i: int) -> bool:
        """大盤濾網（2026-11-27 使用者看完調整比較後選的）：加權指數那天收盤在月線之上。沒給大盤資料（單元測試）就不判斷。"""
        return True if self.market_up is None else self.market_up.get(self.dates[i], False)

    def dt_ratio(self, i: int, n: int) -> float | None:
        """近 n 天平均當沖比（%）；那幾天有一天整個市場沒有當沖資料就不判斷。"""
        if i < n - 1:
            return None
        vals = []
        for j in range(i - n + 1, i + 1):
            d = self.dates[j]
            if d not in self.daytrade_days or self.vol[j] <= 0:
                return None
            vals.append(min(100.0, self.daytrade.get(d, 0) / self.vol[j] * 100))
        return sum(vals) / n

    def margin_change(self, i: int, n: int) -> tuple[float, int] | None:
        """近 n 天融資餘額變化（%）與 n 天前的餘額（張）。"""
        if i < n:
            return None
        a, b = self.dates[i - n], self.dates[i]
        if a not in self.margin_days or b not in self.margin_days:
            return None
        base = self.margin.get(a, 0)
        if base <= 0:
            return None
        return (self.margin.get(b, 0) / base - 1) * 100, base

    def revenue_low12(self, ym: str) -> bool:
        cur = self.revenue.get(ym)
        if not cur:
            return False
        prev = [self.revenue.get(_ym_minus(ym, k)) for k in range(1, 12)]
        prev = [p[0] for p in prev if p]
        return len(prev) >= 9 and cur[0] < min(prev)

    def revenue_high12(self, ym: str) -> bool:
        cur = self.revenue.get(ym)
        if not cur:
            return False
        prev = [self.revenue.get(_ym_minus(ym, k)) for k in range(1, 12)]
        prev = [p[0] for p in prev if p]
        return len(prev) >= 9 and cur[0] > max(prev)

    def basic_ok(self, i: int) -> bool:
        v = self.value20[i]
        return self.close[i] >= MIN_PRICE and v is not None and v >= MIN_VALUE_NTD and self.ma20[i] is not None

    def weeks_before(self, i: int, n: int) -> list[tuple[str, float, float, int]] | None:
        """當天以前已經結算的最近 n 週集保（結算日 < 當天，週五結算、週末公布，當天開盤前看得到），舊到新。"""
        k = bisect_left(self.tdcc_dates, self.dates[i])
        if k < n:
            return None
        weeks = self.tdcc[k - n:k]
        # 週跟週之間差太多天（缺一週）就不比
        for a, b in zip(weeks, weeks[1:]):
            if (date.fromisoformat(b[0]) - date.fromisoformat(a[0])).days > 10:
                return None
        return weeks

    def inst_window(self, i: int, n: int) -> list[tuple[int, int]] | None:
        if i < n - 1:
            return None
        days = self.dates[i - n + 1:i + 1]
        if any(d not in self.inst_days for d in days):
            return None   # 那幾天整個市場都沒有法人資料（還沒回補）就不判斷
        return [self.inst.get(d, (0, 0)) for d in days]


def cond_big_inst(s: StockSeries, i: int) -> dict[str, Any] | None:
    if not s.basic_ok(i) or s.close[i] <= s.ma20[i] or not s.market_ok(i):
        return None
    weeks = s.weeks_before(i, 2)
    if not weeks:
        return None
    big_up = weeks[1][1] - weeks[0][1]
    if big_up < 0.5:
        return None
    win = s.inst_window(i, 5)
    if not win:
        return None
    nets = [f + t for f, t in win]
    if sum(nets) <= 0 or sum(1 for x in nets if x > 0) < 3:
        return None
    return {"bigUp": round(big_up, 2), "week": weeks[1][0], "inst5": round(sum(nets) / 1000), "buyDays": sum(1 for x in nets if x > 0)}


def cond_kilo_bull(s: StockSeries, i: int) -> dict[str, Any] | None:
    if not s.basic_ok(i) or i < 25 or not s.market_ok(i):
        return None
    ma5, ma20, ma60 = s.ma5[i], s.ma20[i], s.ma60[i]
    if ma60 is None or not (s.close[i] > ma5 > ma20 > ma60) or s.ma20[i - 5] is None or ma20 <= s.ma20[i - 5]:
        return None
    if s.close[i] < max(s.close[i - 20:i]):
        return None
    if s.v5[i] is None or s.v20[i] is None or s.v20[i] <= 0 or s.v5[i] < 1.3 * s.v20[i]:
        return None
    weeks = s.weeks_before(i, 3)
    if not weeks:
        return None
    d1, d2 = weeks[1][2] - weeks[0][2], weeks[2][2] - weeks[1][2]
    if d1 <= 0 or d2 <= 0 or d1 + d2 < 0.3:
        return None
    return {"kiloUp": round(d1 + d2, 2), "week": weeks[2][0], "volX": round(s.v5[i] / s.v20[i], 2)}


def trust_growth_core(s: StockSeries, i: int) -> dict[str, Any] | None:
    """投信卡位營收成長不含大盤濾網的部分（回測比較用）。"""
    if not s.basic_ok(i) or s.close[i] <= s.ma20[i]:
        return None
    if s.v5[i] is None or s.v20[i] is None or s.v20[i] <= 0 or s.v5[i] < 1.2 * s.v20[i]:
        return None
    win = s.inst_window(i, 10)
    if not win:
        return None
    trust = [t for _, t in win]
    total_lots = sum(trust) / 1000
    vol10 = sum(s.vol[i - 9:i + 1])
    if sum(1 for x in trust if x > 0) < 5 or total_lots < 200 or vol10 <= 0 or total_lots < 0.03 * vol10:
        return None
    rev = revenue_yoy_at(s.revenue, s.dates[i])
    if not rev or rev[1] < 10 or rev[2] is None or rev[1] <= rev[2]:
        return None
    return {"trust10": round(total_lots), "trustDays": sum(1 for x in trust if x > 0), "revMonth": rev[0], "yoy": round(rev[1], 1), "prevYoy": round(rev[2], 1), "volX": round(s.v5[i] / s.v20[i], 2)}


def cond_main_vs_retail(s: StockSeries, i: int) -> dict[str, Any] | None:
    if not s.basic_ok(i) or s.close[i] <= s.ma20[i] or not s.market_ok(i):
        return None
    weeks = s.weeks_before(i, 2)
    if not weeks or weeks[0][3] <= 0 or weeks[1][3] <= 0:
        return None
    big_up = weeks[1][1] - weeks[0][1]
    holders = (weeks[1][3] / weeks[0][3] - 1) * 100
    if big_up < 0.3 or holders > -1:
        return None
    rev = revenue_yoy_at(s.revenue, s.dates[i])
    if not rev or rev[1] <= 0 or rev[2] is None or rev[1] <= rev[2]:
        return None
    return {"bigUp": round(big_up, 2), "holdersChg": round(holders, 2), "week": weeks[1][0], "revMonth": rev[0], "yoy": round(rev[1], 1)}


def cond_whale_hot(s: StockSeries, i: int) -> dict[str, Any] | None:
    if not s.basic_ok(i) or s.close[i] <= s.ma20[i] or not s.market_ok(i):
        return None
    weeks = s.weeks_before(i, 2)
    if not weeks:
        return None
    kilo_up = weeks[1][2] - weeks[0][2]
    if kilo_up < 0.5:
        return None
    dt = s.dt_ratio(i, 5)
    if dt is None or dt < 30:
        return None
    return {"kiloUp": round(kilo_up, 2), "week": weeks[1][0], "dayTrade": round(dt, 1)}


def cond_big_inst_fire(s: StockSeries, i: int) -> dict[str, Any] | None:
    if not s.basic_ok(i) or s.close[i] <= s.ma20[i] or i < 1 or not s.market_ok(i):
        return None
    pct = (s.close[i] / s.close[i - 1] - 1) * 100 if s.close[i - 1] else 0
    if pct < 2 or s.v20[i] is None or s.v20[i] <= 0 or s.vol[i] < 1.5 * s.v20[i]:
        return None
    weeks = s.weeks_before(i, 2)
    if not weeks:
        return None
    big_up = weeks[1][1] - weeks[0][1]
    if big_up < 0.3:
        return None
    win = s.inst_window(i, 1)
    if not win or win[0][0] <= 0 or win[0][1] <= 0:
        return None
    return {"bigUp": round(big_up, 2), "week": weeks[1][0], "foreign": round(win[0][0] / 1000), "trust": round(win[0][1] / 1000), "volX": round(s.vol[i] / s.v20[i], 2)}


def inst_then_retail_core(s: StockSeries, i: int) -> dict[str, Any] | None:
    """法人先買散戶跟進不含大盤濾網的部分（回測比較用）。"""
    if not s.basic_ok(i) or s.close[i] <= s.ma20[i] or i < 10:
        return None
    if s.close[i] <= s.close[i - 5]:
        return None
    win = s.inst_window(i - 5, 5)
    if not win or sum(1 for f, t in win if f + t > 0) < 4:
        return None
    mc = s.margin_change(i, 5)
    if not mc or mc[1] < 100 or mc[0] < 5:
        return None
    return {"instDays": sum(1 for f, t in win if f + t > 0), "marginChg": round(mc[0], 1)}


def cond_inst_first(s: StockSeries, i: int) -> dict[str, Any] | None:
    if not s.basic_ok(i) or s.close[i] <= s.ma20[i] or s.vol[i] <= 0:
        return None
    win = s.inst_window(i, 21)
    if not win:
        return None
    today, before = win[-1], win[:-1]
    who = None
    for k, label in ((0, "外資"), (1, "投信")):
        if today[k] / 1000 >= 0.05 * s.vol[i]:
            prior = [x[k] for x in before]
            if sum(1 for x in prior if x > 0) <= 2 and sum(prior) <= 0:
                who = (k, label)
                break
    if not who:
        return None
    dt = s.dt_ratio(i, 5)
    if dt is None or dt >= 20:
        return None
    return {"who": who[1], "lots": round(today[who[0]] / 1000), "pctOfVol": round(today[who[0]] / 1000 / s.vol[i] * 100, 1), "dayTrade": round(dt, 1)}


def rev_boom_core(s: StockSeries, i: int) -> dict[str, Any] | None:
    """營收起飛爆量不含大盤濾網的部分（回測比較用，見 stock_models_tuning）。"""
    if not s.basic_ok(i) or i < 21:
        return None
    pct = (s.close[i] / s.close[i - 1] - 1) * 100 if s.close[i - 1] else 0
    if pct < 3 or s.v20[i] is None or s.v20[i] <= 0 or s.vol[i] < 2 * s.v20[i] or s.close[i] < max(s.close[i - 20:i]):
        return None
    rev = revenue_yoy_at(s.revenue, s.dates[i])
    if not rev or rev[1] < 20 or not s.revenue_high12(rev[0]):
        return None
    return {"revMonth": rev[0], "yoy": round(rev[1], 1), "pct": round(pct, 2), "volX": round(s.vol[i] / s.v20[i], 2)}


def cond_rev_boom(s: StockSeries, i: int) -> dict[str, Any] | None:
    """2026-11-27 使用者看完「營收起飛爆量＋籌碼」比較後選的：加上大盤濾網（每筆 −1.93% → −0.07%，前後兩半都變好）。
    整年再比一次：每筆 +1.33% → +2.27%、整年報酬 16.9% → 24.2%、最大回檔 8.6% → 5.4%。"""
    if not s.market_ok(i):
        return None
    return rev_boom_core(s, i)


def cond_trust_growth(s: StockSeries, i: int) -> dict[str, Any] | None:
    """2026-11-27 使用者選的：加上大盤濾網（整年比較每筆 +0.38% → +1.22%，前後兩半都變好；整年報酬 5.4% → 14.1%）。"""
    if not s.market_ok(i):
        return None
    return trust_growth_core(s, i)


def cond_inst_then_retail(s: StockSeries, i: int) -> dict[str, Any] | None:
    """2026-11-27 使用者選的：加上大盤濾網（整年比較每筆 +0.40% → +0.75%，前半幾乎一樣、後半少賠；整年報酬 6.5% → 9.9%）。"""
    if not s.market_ok(i):
        return None
    return inst_then_retail_core(s, i)


# 加了大盤濾網的模型，加之前的原條件（回測比較用，見 stock_models_tuning）
CORE_CONDITIONS: dict[str, Callable[[StockSeries, int], dict[str, Any] | None]] = {
    "revBoom": rev_boom_core, "trustGrowth": trust_growth_core, "instThenRetail": inst_then_retail_core,
}


def cond_multi_combo(s: StockSeries, i: int) -> dict[str, Any] | None:
    if not s.basic_ok(i) or s.ma60[i] is None or not (s.close[i] > s.ma20[i] > s.ma60[i]):
        return None
    which = sorted(k for k, idx in s.hits.items() if any(i - 4 <= j <= i for j in idx))
    if len(which) < 2:
        return None
    return {"models": which}


# ------------------------------------------------------------------ 強勢族群拉回（第 11 個模型，2026-11-28 使用者）

# 2026-11-28 使用者：等拉回名單 0 檔，試過放寬「最強 5 個族群 → 8 個」「股本 50 億 → 100 億」（#422）；
# 回測前後兩半都變差（每筆 +2.17% → +1.31%、最大回檔 7.1% → 12%），使用者：「改回去」。放寬的版本留在比較裡觀察。
HOT_GROUP_TOP = 5
HOT_GROUP_TRACK = 10                   # 族群名次記到前 10 名（比較放寬前後用）
SMALL_MID_MAX_SHARES = 500_000_000     # 股本 50 億（面額 10 元）
PULLBACK_MIN_VALUE = 50_000_000        # 20 日平均成交值 5000 萬：短線進出得了
PULLBACK_STOP_PCT = 8.0
PULLBACK_TARGET_PCT = 12.0
PULLBACK_HOLD_DAYS = 5


def attach_hot_groups(series: dict[str, StockSeries], groups: dict[str, list[str]], top: int = HOT_GROUP_TRACK) -> None:
    """每天算各族群近 5 日、近 20 日平均漲幅（成員至少 3 檔有資料），兩個排名相加最小的前 top 名是「最強族群」、最大的前 top 名是「最弱族群」；
    每檔股票記下當天它所屬、排最前面的最強族群和名次（s.hot_group／s.hot_rank），最弱的也一樣（s.cold_group／s.cold_rank）。"""
    sums: dict[str, dict[str, list[float]]] = {}     # 日期 → 族群 → [5 日漲幅合計, 20 日漲幅合計, 檔數]
    for name, codes in groups.items():
        for code in codes:
            s = series.get(code)
            if not s:
                continue
            for i in range(20, len(s.dates)):
                c5, c20 = s.close[i - 5], s.close[i - 20]
                if c5 <= 0 or c20 <= 0:
                    continue
                acc = sums.setdefault(s.dates[i], {}).setdefault(name, [0.0, 0.0, 0])
                acc[0] += s.close[i] / c5 - 1
                acc[1] += s.close[i] / c20 - 1
                acc[2] += 1
    best: dict[str, dict[str, int]] = {}               # 日期 → 族群 → 名次（0 最強）
    worst: dict[str, dict[str, int]] = {}              # 日期 → 族群 → 名次（0 最弱；做空模型用）
    for day, by_group in sums.items():
        rows = [(name, a[0] / a[2], a[1] / a[2]) for name, a in by_group.items() if a[2] >= 3]
        r5 = {name: k for k, (name, _, _) in enumerate(sorted(rows, key=lambda r: -r[1]))}
        r20 = {name: k for k, (name, _, _) in enumerate(sorted(rows, key=lambda r: -r[2]))}
        ranked = sorted(rows, key=lambda r: (r5[r[0]] + r20[r[0]], r5[r[0]]))
        best[day] = {name: k for k, (name, _, _) in enumerate(ranked[:top])}
        worst[day] = {name: k for k, (name, _, _) in enumerate(list(reversed(ranked))[:top])}
    member_of: dict[str, list[str]] = {}
    for name, codes in groups.items():
        for code in codes:
            member_of.setdefault(code, []).append(name)
    for code, s in series.items():
        names = member_of.get(code)
        s.hot_group, s.cold_group, s.hot_rank, s.cold_rank = {}, {}, {}, {}
        if not names:
            continue
        for d in s.dates:
            for ranks_by_day, target, rank_of in ((best, s.hot_group, s.hot_rank), (worst, s.cold_group, s.cold_rank)):
                ranks = ranks_by_day.get(d)
                if not ranks:
                    continue
                hit = [(ranks[n], n) for n in names if n in ranks]
                if hit:
                    rank_of[d], target[d] = min(hit)


def pullback_base(s: StockSeries, i: int, *, need_group: bool = True, group_top: int = HOT_GROUP_TOP,
                  max_shares: int = SMALL_MID_MAX_SHARES, pure: bool = False) -> dict[str, Any] | None:
    """強勢族群拉回的選股條件（不含大盤濾網、不含拉回／突破那一天的型態）。
    pure＝True（2026-12-12 使用者：影片量價，影片版「量價回踩」比較用）：不看族群、股本、營收、法人，只留價量那幾條。
    影片版從第 59 根起就能算（60 日最高收盤用 close[i-59..i]，60 日線第 59 根就有）；跟本機三年回測同一個定義，所以不套正式版的 i < 60。"""
    if pure:
        return _pure_trend(s, i) if i >= 59 and s.basic_ok(i) else None
    if not s.basic_ok(i) or i < 60:
        return None
    rank = s.hot_rank.get(s.dates[i])
    group = s.hot_group.get(s.dates[i]) if rank is not None and rank < group_top else None
    if need_group and not group:
        return None
    if s.shares is None or s.shares > max_shares or s.value20[i] < PULLBACK_MIN_VALUE:
        return None
    ma5, ma20, ma60 = s.ma5[i], s.ma20[i], s.ma60[i]
    if ma60 is None or not (ma5 > ma20 > ma60):
        return None
    if max(s.close[i - 19:i + 1]) < max(s.close[i - 59:i + 1]):
        return None                       # 60 日最高收盤不在最近 20 天內
    rev = revenue_yoy_at(s.revenue, s.dates[i])
    if not rev or not (rev[1] >= 20 or s.revenue_high12(rev[0])):
        return None
    win = s.inst_window(i, 10)
    if not win:
        return None
    nets = [f + t for f, t in win]
    if sum(nets) <= 0 or sum(1 for x in nets if x > 0) < 3:
        return None
    return {"group": group or "", "yoy": round(rev[1], 1), "revMonth": rev[0], "inst10": round(sum(nets) / 1000),
            "instDays": sum(1 for x in nets if x > 0), "capital": round(s.shares * 10 / 1e8, 1)}


def _pure_trend(s: StockSeries, i: int) -> dict[str, Any] | None:
    """影片版「量價回踩」的選股條件（2026-12-12 使用者：影片量價）：20 日均成交值 ≥ 5000 萬、5 日 > 20 日 > 60 日均線、
    近 20 天內創過 60 日新高（收盤）。呼叫的人先看過 basic_ok 和 i ≥ 59。"""
    if s.value20[i] < PULLBACK_MIN_VALUE:
        return None
    ma5, ma20, ma60 = s.ma5[i], s.ma20[i], s.ma60[i]
    if ma60 is None or not (ma5 > ma20 > ma60):
        return None
    if max(s.close[i - 19:i + 1]) < max(s.close[i - 59:i + 1]):
        return None
    return {"group": "", "pure": 1}


def pullback_setup(s: StockSeries, i: int) -> bool:
    """拉回：比近 5 天最高價低 3% 以上；最低價碰到 5 日線上方 2% 以內；收盤沒跌破 10 日線 2% 以上；量縮；沒破近 10 天低點。"""
    if i < 10 or s.ma5[i] is None or s.ma10[i] is None or s.v5[i] is None:
        return False
    return (s.close[i] <= max(s.high[i - 5:i]) * 0.97 and s.low[i] <= s.ma5[i] * 1.02
            and s.close[i] >= s.ma10[i] * 0.98 and s.vol[i] < s.v5[i] and s.low[i] >= min(s.low[i - 10:i]))


def breakout_setup(s: StockSeries, i: int) -> bool:
    """突破（比較用）：收盤創 20 日新高、漲 ≥ 2%、量 ≥ 20 日均量 1.5 倍。"""
    if i < 21 or s.v20[i] is None or s.v20[i] <= 0 or not s.close[i - 1]:
        return False
    return s.close[i] >= max(s.close[i - 20:i]) and s.close[i] / s.close[i - 1] >= 1.02 and s.vol[i] >= 1.5 * s.v20[i]


# ------------------------------------------------------------------ 量價（2026-12-12 使用者：影片量價）
# 只給回測比較用（stock_models_tuning）：強勢族群拉回加「上漲段溫和放量」、影片版「量價回踩」、天量和頂背離當排除條件。
# 第 i 天只看 i 以前（含 i）的 K 棒，不偷看後面；需要的位置小於 0 或值是 None 的一律當不成立。正式模型的條件不受影響。

RUNUP_PEAK_DAYS = 5          # 拉回前的高點：近 5 天（不含當天）
RUNUP_TROUGH_DAYS = 20       # 起漲點：高點前 20 根
RUNUP_MIN_BARS = 3           # 上漲段至少 3 根
WARM_VOL_X = 1.2             # 放量：上漲段平均量 ≥ 起漲那天 20 日均量 1.2 倍
SPIKE_VOL_X = 3.0            # 爆量／天量：量 ≥ 前一天 20 日均量 3 倍
SHRINK_RATIO = 0.7           # 縮量更明顯：拉回這幾天平均量 ≤ 上漲段平均量 7 成
CLIMAX_LOOKBACK = 120        # 天量：近 120 根最大量
CLIMAX_HIGH_DAYS = 60        # 高檔：收盤 ≥ 近 60 根最高收盤 97%
CLIMAX_HIGH_PCT = 0.97
CLIMAX_WITHIN = 3            # 訊號那天往前 3 根（i−2～i）內出現過天量
DIVERGENCE_FROM, DIVERGENCE_TO = 60, 10   # 頂背離：跟 i−60～i−10 那段的最高收盤比
DIVERGENCE_VOL_RATIO = 0.8   # 5 日均量比當時少 2 成以上
VOL_RULES = (None, "warm", "warmShrink", "noSpike")


def runup_leg(s: StockSeries, i: int) -> tuple[int, int] | None:
    """拉回那天（i）前面的上漲段（2026-12-12 使用者：影片量價）。
    p＝i−5～i−1 最高價那根（同價取後面的）＝拉回開始的高點；t＝p−20～p−1 最低價那根（同價取後面的）＝起漲點。
    上漲段＝t+1～p，至少 3 根（p−t ≥ 3），不然回 None。"""
    if i < RUNUP_PEAK_DAYS or i >= len(s.dates):
        return None
    p = max(range(i - RUNUP_PEAK_DAYS, i), key=lambda k: (s.high[k], k))
    lo = max(0, p - RUNUP_TROUGH_DAYS)
    if p - 1 < lo:
        return None
    t = min(range(lo, p), key=lambda k: (s.low[k], -k))
    if p - t < RUNUP_MIN_BARS:
        return None
    return t, p


def warm_volume(s: StockSeries, i: int) -> dict[str, Any]:
    """上漲段溫和放量（2026-12-12 使用者：影片量價）。上漲段 R＝runup_leg 的 t+1～p，基準量＝起漲那天（t）的 20 日均量。
    w1 放量：R 的平均量 ≥ 基準量 1.2 倍；w2 溫和、不是爆量：R 裡沒有一天量 ≥ 前一天 20 日均量 3 倍；
    w3 量價配合：R 裡上漲日（收盤比前一天高）的平均量 > 下跌日的平均量（沒有下跌日算成立、沒有上漲日不成立）；
    warm＝三個都成立；shrink 縮量更明顯：從高點拉回這幾天（p+1～i）的平均量 ≤ R 平均量 7 成。
    上漲段不成立（不到 3 根）或資料不夠：五個都是 False。另外帶算的數字（四捨五入，名單上顯示用）。"""
    out: dict[str, Any] = {"w1": False, "w2": False, "w3": False, "warm": False, "shrink": False}
    leg = runup_leg(s, i)
    if leg is None:
        return out
    t, p = leg
    run = range(t + 1, p + 1)
    base = s.v20[t]
    prior = [s.v20[k - 1] for k in run]
    if base is None or any(v is None for v in prior):
        return out
    run_vol = sum(s.vol[k] for k in run) / len(run)
    up = [s.vol[k] for k in run if s.close[k] > s.close[k - 1]]
    down = [s.vol[k] for k in run if s.close[k] < s.close[k - 1]]
    up_vol = sum(up) / len(up) if up else None
    down_vol = sum(down) / len(down) if down else None
    pull_vol = sum(s.vol[p + 1:i + 1]) / (i - p)
    w1 = run_vol >= WARM_VOL_X * base
    w2 = not any(s.vol[k] >= SPIKE_VOL_X * v for k, v in zip(run, prior))
    w3 = up_vol is not None and (down_vol is None or up_vol > down_vol)
    spikes = [s.vol[k] / v for k, v in zip(run, prior) if v > 0]
    out.update({
        "w1": w1, "w2": w2, "w3": w3, "warm": w1 and w2 and w3, "shrink": pull_vol <= SHRINK_RATIO * run_vol,
        "runFrom": s.dates[t], "peak": s.dates[p], "runBars": p - t, "baseVol": round(base),
        "runVolX": round(run_vol / base, 2) if base > 0 else None, "maxSpikeX": round(max(spikes), 2) if spikes else None,
        "upVol": None if up_vol is None else round(up_vol), "downVol": None if down_vol is None else round(down_vol),
        "pullVolX": round(pull_vol / run_vol, 2) if run_vol > 0 else None,
    })
    return out


def _vol_rule_ok(vol: dict[str, Any], rule: str) -> bool:
    if rule == "warm":
        return vol["warm"]
    if rule == "warmShrink":
        return vol["warm"] and vol["shrink"]
    return vol["w2"]                       # noSpike：只排除上漲段爆量


def _rolling_argmax(values: list[float], w: int) -> list[int | None]:
    """每個 k：values[k−w+1..k] 最大的那一根（同值取後面的）；前面不到 w 根是 None。單調佇列，O(n)。"""
    out: list[int | None] = [None] * len(values)
    q: deque[int] = deque()
    for k, v in enumerate(values):
        while q and values[q[-1]] <= v:
            q.pop()
        q.append(k)
        if q[0] <= k - w:
            q.popleft()
        if k >= w - 1:
            out[k] = q[0]
    return out


def volume_risk_flags(s: StockSeries) -> dict[str, list[bool]]:
    """每一天的量價風險（2026-12-12 使用者：影片量價），整串算一次存在 s 上（O(n)），各模型共用；第 i 個只用到 i 以前的 K 棒。
    climax 天量：i−2～i 有一根 k 量 ≥ 前一天 20 日均量 3 倍、是近 120 根（k−119～k）最大量、收盤 ≥ 近 60 根（k−59～k）最高收盤 97%（高檔）。
    climaxBad 天量收低／長上影：上面那根天量收盤比開盤低，或上影線（最高－開收較高者）≥ 整根（最高－最低）一半。
    divergence 頂背離：q＝i−60～i−10 收盤最高那根（同價取後面的）；近 3 天（i−2～i）最高收盤 > q 的收盤，
    但近 3 天 5 日均量最大的也 < q 那天 5 日均量 8 成（價創高、量沒跟上）。"""
    f = getattr(s, "_vrisk", None)
    if f is not None:
        return f
    n = len(s.dates)
    vol_top = _rolling_argmax(s.vol, CLIMAX_LOOKBACK)
    close_top = _rolling_argmax(s.close, CLIMAX_HIGH_DAYS)
    span = DIVERGENCE_FROM - DIVERGENCE_TO + 1
    div_top = _rolling_argmax(s.close, span)        # 在 k＝i−10 那根結束的 51 根＝i−60～i−10
    climax, climax_bad, divergence = [False] * n, [False] * n, [False] * n
    last_climax = last_bad = -n - CLIMAX_WITHIN     # 最近一根天量（收低／長上影的天量）在哪
    for i in range(n):
        v20 = s.v20[i - 1] if i >= 1 else None
        if (vol_top[i] is not None and close_top[i] is not None and v20 is not None and s.vol[i] >= SPIKE_VOL_X * v20
                and s.vol[i] >= s.vol[vol_top[i]] and s.close[i] >= CLIMAX_HIGH_PCT * s.close[close_top[i]]):
            last_climax = i
            rng = s.high[i] - s.low[i]
            if s.close[i] < s.open[i] or (rng > 0 and s.high[i] - max(s.open[i], s.close[i]) >= 0.5 * rng):
                last_bad = i
        climax[i] = last_climax > i - CLIMAX_WITHIN
        climax_bad[i] = last_bad > i - CLIMAX_WITHIN
        if i < DIVERGENCE_FROM:
            continue
        q = div_top[i - DIVERGENCE_TO]
        recent_v5 = s.v5[i - 2:i + 1]
        if q is None or s.v5[q] is None or any(v is None for v in recent_v5):
            continue
        divergence[i] = max(s.close[i - 2:i + 1]) > s.close[q] and max(recent_v5) < DIVERGENCE_VOL_RATIO * s.v5[q]
    f = {"climax": climax, "climaxBad": climax_bad, "divergence": divergence}
    s._vrisk = f   # type: ignore[attr-defined]
    return f


def _risk_flag(s: StockSeries, i: int, kind: str) -> bool:
    return 0 <= i < len(s.dates) and volume_risk_flags(s)[kind][i]


def climax_flag(s: StockSeries, i: int) -> bool:
    """天量（2026-12-12 使用者：影片量價）：i−2～i 出現過高檔、近 120 根最大、≥ 前一天 20 日均量 3 倍的量。定義見 volume_risk_flags。"""
    return _risk_flag(s, i, "climax")


def climax_bad_flag(s: StockSeries, i: int) -> bool:
    """天量收低／長上影（2026-12-12 使用者：影片量價）：天量那根收盤比開盤低，或上影線 ≥ 整根一半。"""
    return _risk_flag(s, i, "climaxBad")


def divergence_flag(s: StockSeries, i: int) -> bool:
    """頂背離（2026-12-12 使用者：影片量價）：近 3 天收盤創 i−60～i−10 那段的新高，但 5 日均量比那時候少 2 成以上。"""
    return _risk_flag(s, i, "divergence")


def group_pullback_signal(s: StockSeries, i: int, *, setup: str = "pullback", need_group: bool = True, market: bool = True,
                          group_top: int = HOT_GROUP_TOP, max_shares: int = SMALL_MID_MAX_SHARES,
                          vol_rule: str | None = None, pure: bool = False) -> dict[str, Any] | None:
    """強勢族群拉回的訊號。vol_rule／pure 是回測比較用的（2026-12-12 使用者：影片量價；預設跟正式版一模一樣）：
    vol_rule＝"warm" 上漲段溫和放量、"warmShrink" 溫和放量＋縮量更明顯、"noSpike" 只排除上漲段爆量；pure＝不看族群／股本／營收／法人。"""
    if vol_rule not in VOL_RULES:
        raise ValueError(f"vol_rule 不認得：{vol_rule!r}")
    if market and not s.market_ok(i):
        return None
    if not (pullback_setup(s, i) if setup == "pullback" else breakout_setup(s, i)):
        return None
    why = pullback_base(s, i, need_group=need_group, group_top=group_top, max_shares=max_shares, pure=pure)
    if not why:
        return None
    vol = None
    if vol_rule is not None:              # 最後才看量（其他條件都過了才算，比較快）
        vol = warm_volume(s, i)
        if not _vol_rule_ok(vol, vol_rule):
            return None
    stop = max(s.high[i] * (1 - PULLBACK_STOP_PCT / 100), s.low[i])
    out = {**why, "buyAbove": round(s.high[i], 2), "stopAt": round(stop, 2), "setup": setup}
    if vol is not None:
        out["vol"] = vol
    return out


def cond_group_pullback(s: StockSeries, i: int) -> dict[str, Any] | None:
    return group_pullback_signal(s, i)


# ------------------------------------------------------------------ 弱勢族群當沖空（第 12 個模型，2026-11-28 使用者）

SHORT_MIN_VALUE = 50_000_000
SHORT_MAX_RATIO = 30.0
SHORT_STOP_PCT = 4.0
SHORT_GROUP_TOP = 5


def short_signal(s: StockSeries, i: int, *, need_group: bool = True, max_ratio: float | None = SHORT_MAX_RATIO) -> dict[str, Any] | None:
    """前一天盤後：最弱族群、營收轉差、法人在賣、空頭排列、券資比不高（隔天當沖空的名單）。"""
    if not s.basic_ok(i) or i < 60 or s.value20[i] < SHORT_MIN_VALUE:
        return None
    rank = s.cold_rank.get(s.dates[i])
    group = s.cold_group.get(s.dates[i]) if rank is not None and rank < SHORT_GROUP_TOP else None
    if need_group and not group:
        return None
    ma5, ma20, ma60 = s.ma5[i], s.ma20[i], s.ma60[i]
    if ma60 is None or not (ma5 < ma20 < ma60):
        return None
    if min(s.close[i - 19:i + 1]) > min(s.close[i - 59:i + 1]):
        return None                       # 60 日最低收盤不在最近 20 天內
    rev = revenue_yoy_at(s.revenue, s.dates[i])
    if not rev or not (rev[1] < 0 or s.revenue_low12(rev[0])):
        return None
    win = s.inst_window(i, 10)
    if not win:
        return None
    nets = [f + t for f, t in win]
    if sum(nets) >= 0 or sum(1 for x in nets if x < 0) < 3:
        return None
    ratio = s.short_ratio(i)
    if max_ratio is not None and ratio is not None and ratio > max_ratio:
        return None
    rebound = min(s.close[i], ma5)
    return {"group": group or "", "yoy": round(rev[1], 1), "revMonth": rev[0], "inst10": round(sum(nets) / 1000),
            "sellDays": sum(1 for x in nets if x < 0), "shortRatio": None if ratio is None else round(ratio, 1),
            "shortBelow": round(s.low[i], 2), "reboundAt": round(rebound, 2)}


def cond_dt_short(s: StockSeries, i: int) -> dict[str, Any] | None:
    return short_signal(s, i)


def level_signals(s: StockSeries, cond: Callable[[StockSeries, int], dict[str, Any] | None], start: int) -> list[tuple[int, dict[str, Any]]]:
    """每天符合就算（當沖：每天的名單都要做，不是剛成立那天才算）。"""
    out = []
    for i in range(start, len(s.dates)):
        why = cond(s, i)
        if why:
            out.append((i, why))
    return out


# ------------------------------------------------------------------ 最小阻力線（2026-12-06 使用者：Trading Mind 影片的方法；演算法在 min_resistance.py）

def _mrl(s: StockSeries) -> dict[str, Any]:
    r = getattr(s, "_mrl", None)
    if r is None:
        r = min_resistance.analyze(s.open, s.high, s.low, s.close, "daily", volumes=s.vol)   # 2026-12-07：日線空單要放量（跌破那根 ≥ 前 20 根均量 2 倍）
        r["ev"] = {i: k for i, k in r["events"]}
        s._mrl = r   # type: ignore[attr-defined]
    return r


def _mrl_cond(kind: str) -> Callable[[StockSeries, int], dict[str, Any] | None]:
    def cond(s: StockSeries, i: int) -> dict[str, Any] | None:
        r = _mrl(s)
        if r["ev"].get(i) != kind or i < 1 or not s.basic_ok(i):
            return None
        key = (r["keyUp"] if kind == "LE" else r["keyDn"])[i - 1]
        buf = min_resistance.EXIT_BUF_ATR * (r["atr"][i] or 0)
        out_at = r["ema"][i] - buf if kind == "LE" else r["ema"][i] + buf
        out = {"mrl": "long" if kind == "LE" else "short", "key": round(key, 2) if key else None, "ema": round(r["ema"][i], 2),
               "slope": round(r["slope"][i], 2), "outAt": round(out_at, 2)}
        if (kind == "SE" and min_resistance.PARAMS["stopKeyShort"]) or (kind == "LE" and min_resistance.PARAMS["stopKeyLong"]):
            out["stopAt"] = round(r["stopAt"][i], 2) if r["stopAt"][i] else out["key"]   # 停損：日線＝最近 15 天最低（多）／最高（空）點，盤中破就出場（2026-12-06 使用者）
        out["size"], out["stopDist"] = min_resistance.size_tenths(s.close[i], r["stopAt"][i], kind == "LE")   # 建議買平常的幾成（停損越遠買越少）、停損要跌（漲）幾 % 才碰到
        return out
    return cond


def simulate_mrl(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], *, side: str = "long", **_ignored: Any) -> list[dict[str, Any]]:
    """最小阻力線：訊號隔天開盤進；出場＝演算法的出場事件（收盤明確跌破／站上均線，或斜率轉平）那天收盤；沒出場就是持有中。"""
    r = _mrl(s)
    exit_kind = "LX" if side == "long" else "SX"
    exits = sorted(i for i, k in r["events"] if k == exit_kind)
    trades = []
    busy_until = -1
    n = len(s.dates)
    for i, why in signals:
        if i <= busy_until or i + 1 >= n:
            continue
        e = i + 1
        entry = s.open[e]
        if entry <= 0:
            continue
        if side == "long" and entry >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100):
            continue
        if side == "short" and entry <= s.close[i] * (1 - LIMIT_UP_GAP_PCT / 100):
            continue
        x = next((j for j in exits if j >= e), None)
        is_open = x is None
        if x is None:
            x = n - 1
        exit_px = r["exitPx"][x] if not is_open and r["exitPx"][x] is not None else s.close[x]   # 日線 15 天停損是盤中出場：出場價＝停損價（開盤就跳過去＝開盤價）
        gross = (exit_px / entry - 1) if side == "long" else (1 - exit_px / entry)
        tenths, _dist = min_resistance.size_tenths(entry, r["stopAt"][i], side == "long")   # 停損越遠買越少（建議買平常的幾成）
        trades.append({"code": s.code, "signal": s.dates[i], "entryDate": s.dates[e], "entry": round(entry, 2), "exitDate": s.dates[x], "exit": round(exit_px, 2),
                       "ret": round(gross * 100 - COST_PCT, 2), "reason": "hold" if is_open else "mrlExit", "open": is_open, "side": side, "entryIdx": e, "exitIdx": x,
                       "size": tenths / 10})
        busy_until = x
    return trades


# ------------------------------------------------------------------ 週線的布林位置（2026-12-11 使用者：布林多週期共振）
# 回測（族群股日線往上突破的訊號，每筆，2024／前一年／近一年）：不管週線 +1.5%／+3.5%／+6.6%；
#   週線在中軌上而且週線中軌往上 +2.8%／+4.3%／+8.9%；週線在中軌下 −0.9%／+0.8%／−0.4%（沒有優勢；隨便買也是在中軌下那種最差）。
#   好幾個週期同時站上中軌「當進場訊號」沒有用（5 分K 扣成本每種組合都賠），所以只當濾網：多方的價格型模型在名單上標出當時的週線位置。

def _week_state(s: StockSeries, i: int) -> str:
    """第 i 天當時的週線位置：bull＝收盤在週線中軌（20 週均線）上、而且週線中軌往上；mid＝在中軌上、中軌沒往上；bear＝在中軌下；資料不夠回空字串。
    那一週還沒收完，收盤先用當天的（當時看得到的，不偷看後面）。跟 K 線圖 bbwModel 的 wk 同一套。"""
    w = getattr(s, "_wk", None)
    if w is None:
        n = len(s.dates)
        w = [""] * n
        done: list[float] = []
        pm: float | None = None
        cur = ""
        for k in range(n):
            d = date.fromisoformat(str(s.dates[k])[:10])
            wk = (d - timedelta(days=d.weekday())).isoformat()   # 那一週的週一
            if k and wk != cur:   # 換週：上一週收完
                done.append(s.close[k - 1])
                if len(done) >= 20:
                    pm = sum(done[-20:]) / 20
            cur = wk
            if len(done) >= 19:
                mid = (sum(done[-19:]) + s.close[k]) / 20
                w[k] = ("bull" if pm is not None and mid > pm else "mid") if s.close[k] > mid else "bear"
        s._wk = w   # type: ignore[attr-defined]
    return w[i] if 0 <= i < len(w) else ""


def _with_week(cond: Callable[[StockSeries, int], dict[str, Any] | None]) -> Callable[[StockSeries, int], dict[str, Any] | None]:
    """多方的價格型模型：選到的那一檔多帶一個 week（當時的週線位置），名單上標「週線偏多／中性／偏空」。不改選股條件。"""
    def cond2(s: StockSeries, i: int) -> dict[str, Any] | None:
        why = cond(s, i)
        if why is not None:
            why["week"] = _week_state(s, i)
        return why
    return cond2


def _mrl_watch(s: StockSeries) -> dict[str, Any]:
    w = getattr(s, "_mrlw", None)
    if w is None:
        w = min_resistance.watch(_mrl(s), s.high, s.low, s.close)
        s._mrlw = w   # type: ignore[attr-defined]
    return w


MRL_KEY_STOP_DAYS = 15   # 日線站上關鍵點：停損＝最近幾天的最低點（跟最小阻力線日線的停損同一個天數）


def cond_mrl_key_up(s: StockSeries, i: int) -> dict[str, Any] | None:
    """日線站上關鍵點（2026-12-10 使用者）：空手、今天收盤第一次站上上方提醒線（watch 的 KU 事件＝趨勢還沒偏多；已偏多的是 LE，歸最小阻力線多），
    收盤在百日線上、不是偏空狀態。"""
    if i < 1 or not s.basic_ok(i):
        return None
    r = _mrl(s)
    e = _mrl_watch(s)["ev"][i]
    if not e or e[0] != "KU":
        return None
    ema = r["ema"][i]
    if ema is None or s.close[i] <= ema or r["state"][i] == "bear":
        return None
    stop = min(s.low[max(0, i - MRL_KEY_STOP_DAYS + 1):i + 1])
    size, dist = min_resistance.size_tenths(s.close[i], stop, True)
    return {"mrlKey": 1, "key": round(e[1], 2), "ema": round(ema, 2), "slope": round(r["slope"][i], 2) if r["slope"][i] is not None else None,
            "state": r["state"][i], "stopAt": round(stop, 2), "size": size, "stopDist": dist}


def simulate_key_up(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], **_ignored: Any) -> list[dict[str, Any]]:
    """日線站上關鍵點：隔天開盤買；停損＝最近 15 天（到前一天）的最低點，每天跟著移，盤中碰到就出（開盤就跌破＝開盤價）；最多抱 60 個交易日。
    族群股回測三種出場裡這個最好（再加「跌回關鍵點就出」反而變差）。"""
    trades = []
    busy_until = -1
    n = len(s.dates)
    for i, _why in signals:
        if i <= busy_until or i + 1 >= n:
            continue
        e = i + 1
        entry = s.open[e]
        if entry <= 0 or entry >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100) or entry <= min(s.low[max(0, e - MRL_KEY_STOP_DAYS):e]):
            continue
        x, exit_px, reason = None, None, "hold"
        for j in range(e, n):
            stop = min(s.low[max(0, j - MRL_KEY_STOP_DAYS):j])
            if s.low[j] <= stop:
                x, exit_px, reason = j, min(s.open[j], stop), "stop"
                break
            if j - e + 1 >= RSI_MAX_HOLD:
                x, exit_px, reason = j, s.close[j], "maxHold"
                break
        is_open = x is None
        if is_open:
            x, exit_px = n - 1, s.close[n - 1]
        trades.append({"code": s.code, "signal": s.dates[i], "entryDate": s.dates[e], "entry": round(entry, 2), "exitDate": s.dates[x], "exit": round(exit_px, 2),
                       "ret": round((exit_px / entry - 1) * 100 - COST_PCT, 2), "reason": reason, "open": is_open, "side": "long", "entryIdx": e, "exitIdx": x})
        busy_until = x
    return trades


def _simulate_mrl_long(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], **kw: Any) -> list[dict[str, Any]]:
    return simulate_mrl(s, signals, side="long")


def _simulate_mrl_short(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], **kw: Any) -> list[dict[str, Any]]:
    return simulate_mrl(s, signals, side="short")


# ------------------------------------------------------------------ RSI 共振（2026-12-08 使用者：RSI 影片的第二套＋第三套；演算法在 rsi_strategy.py，跟 K 線圖「RSI版」一樣）

def _rsi(s: StockSeries) -> dict[str, Any]:
    r = getattr(s, "_rsi", None)
    if r is None:
        r = rsi_strategy.analyze(s.dates, s.open, s.high, s.low, s.close)
        s._rsi = r   # type: ignore[attr-defined]
    return r


def _rsi_cond(side: int) -> Callable[[StockSeries, int], dict[str, Any] | None]:
    def cond(s: StockSeries, i: int) -> dict[str, Any] | None:
        if i < 1 or not s.basic_ok(i):
            return None
        return rsi_strategy.signal_at(_rsi(s), s.close, i, side)
    return cond


def simulate_rsi(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], *, side: str = "long", **_ignored: Any) -> list[dict[str, Any]]:
    """RSI 共振：隔天開盤進；停損＝最近 10 天最低（空單最高），每天跟著移（移動停損），盤中碰到就出；最多抱 60 天。"""
    long = side == "long"
    trades = []
    busy_until = -1
    n = len(s.dates)
    for i, why in signals:
        if i <= busy_until or i + 1 >= n:
            continue
        e = i + 1
        entry = s.open[e]
        stop = why.get("stopAt")
        if entry <= 0 or stop is None:
            continue
        if long and (entry >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100) or entry <= stop):
            continue
        if not long and (entry <= s.close[i] * (1 - LIMIT_UP_GAP_PCT / 100) or entry >= stop):
            continue
        x, exit_px, reason = None, None, "hold"
        for j in range(e, n):
            if long and s.low[j] <= stop:
                x, exit_px, reason = j, min(s.open[j], stop), "stop"
                break
            if not long and s.high[j] >= stop:
                x, exit_px, reason = j, max(s.open[j], stop), "stop"
                break
            if j - e + 1 >= RSI_MAX_HOLD:
                x, exit_px, reason = j, s.close[j], "maxHold"
                break
            lo = max(0, j - RSI_TRAIL_N + 1)
            stop = max(stop, min(s.low[lo:j + 1])) if long else min(stop, max(s.high[lo:j + 1]))
        is_open = x is None
        if is_open:
            x, exit_px = n - 1, s.close[n - 1]
        gross = (exit_px / entry - 1) if long else (1 - exit_px / entry)
        trades.append({"code": s.code, "signal": s.dates[i], "entryDate": s.dates[e], "entry": round(entry, 2), "exitDate": s.dates[x], "exit": round(exit_px, 2),
                       "ret": round(gross * 100 - COST_PCT, 2), "reason": reason, "open": is_open, "side": side, "entryIdx": e, "exitIdx": x})
        busy_until = x
    return trades


def _simulate_rsi_long(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], **kw: Any) -> list[dict[str, Any]]:
    return simulate_rsi(s, signals, side="long")


def _simulate_rsi_short(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], **kw: Any) -> list[dict[str, Any]]:
    return simulate_rsi(s, signals, side="short")


BB_MID_DAYS = 3                # 布林沿上軌走出場：收盤跌破中軌（20 日線）連 3 天站不回才賣


def simulate_bb_mid(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], **_ignored: Any) -> list[dict[str, Any]]:
    """布林沿上軌走（2026-12-10 使用者：照布林帶影片「中軌是分水嶺」改）：隔天開盤買；
    收盤跌破中軌（20 日線）而且連 3 天站不回，第 3 天收盤賣；停損固定在訊號那天往前 10 天的最低點（不移，盤中碰到就出）；最多抱 60 天。
    族群股回測（隔天開盤進）比原本的 10 天低點移動停損好：2024／前一年／近一年每筆 +2.2%／+4.0%／+8.5%（原本 +1.4%／+3.2%／+4.6%），
    代價是平均多抱 4 天、虧的那幾筆每筆多虧約 1 個百分點。"""
    trades = []
    busy_until = -1
    n = len(s.dates)
    for i, why in signals:
        if i <= busy_until or i + 1 >= n:
            continue
        e = i + 1
        entry = s.open[e]
        stop = why.get("stopAt")
        if entry <= 0 or stop is None or entry >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100) or entry <= stop:
            continue
        x, exit_px, reason, below = None, None, "hold", 0
        for j in range(e, n):
            if s.low[j] <= stop:
                x, exit_px, reason = j, min(s.open[j], stop), "stop"
                break
            below = below + 1 if s.ma20[j] is not None and s.close[j] < s.ma20[j] else 0
            if below >= BB_MID_DAYS:
                x, exit_px, reason = j, s.close[j], "mid3"
                break
            if j - e + 1 >= RSI_MAX_HOLD:
                x, exit_px, reason = j, s.close[j], "maxHold"
                break
        is_open = x is None
        if is_open:
            x, exit_px = n - 1, s.close[n - 1]
        trades.append({"code": s.code, "signal": s.dates[i], "entryDate": s.dates[e], "entry": round(entry, 2), "exitDate": s.dates[x], "exit": round(exit_px, 2),
                       "ret": round((exit_px / entry - 1) * 100 - COST_PCT, 2), "reason": reason, "open": is_open, "side": "long", "entryIdx": e, "exitIdx": x})
        busy_until = x
    return trades


# ------------------------------------------------------------------ 布林沿上軌走（2026-12-10 使用者：布林帶影片＋族群股回測 11 種用法，這個最好）

BB_N, BB_K = 20, 2.0


def _bb_upper(s: StockSeries) -> list[float | None]:
    """20 日布林上軌（20 根收盤的平均＋2 倍母體標準差，跟 K 線圖「急漲區」同一條）。"""
    u = getattr(s, "_bbu", None)
    if u is None:
        n = len(s.close)
        u = [None] * n
        for i in range(BB_N - 1, n):
            w = s.close[i - BB_N + 1:i + 1]
            m = sum(w) / BB_N
            u[i] = m + BB_K * (sum((x - m) ** 2 for x in w) / BB_N) ** 0.5
        s._bbu = u   # type: ignore[attr-defined]
    return u


def _ma50(s: StockSeries) -> list[float | None]:
    m = getattr(s, "_ma50", None)
    if m is None:
        m = _ma(s.close, 50)
        s._ma50 = m   # type: ignore[attr-defined]
    return m


def _bb_lower(s: StockSeries) -> list[float | None]:
    """20 日布林下軌（20 根收盤的平均－2 倍母體標準差）＝中軌×2－上軌。"""
    lo = getattr(s, "_bbl", None)
    if lo is None:
        u = _bb_upper(s)
        lo = []
        for i, up in enumerate(u):
            if up is None:
                lo.append(None)
                continue
            m = sum(s.close[i - BB_N + 1:i + 1]) / BB_N
            lo.append(2 * m - up)
        s._bbl = lo   # type: ignore[attr-defined]
    return lo


def cond_bb_walk_short(s: StockSeries, i: int) -> dict[str, Any] | None:
    """空方：連 3 天收盤在 20 日布林下軌下（第 3 天）＋收盤在 50 日均線下、50 日均線比 10 天前低。"""
    if i < 13 or not s.basic_ok(i):
        return None
    lo, m50 = _bb_lower(s), _ma50(s)
    if any(lo[k] is None for k in (i, i - 1, i - 2, i - 3)) or m50[i] is None or m50[i - 10] is None:
        return None
    if not (s.close[i] < lo[i] and s.close[i - 1] < lo[i - 1] and s.close[i - 2] < lo[i - 2]) or s.close[i - 3] < lo[i - 3]:
        return None
    if not (s.close[i] < m50[i] and m50[i] < m50[i - 10]):
        return None
    return {"bbWalk": -3, "lower": round(lo[i], 2), "belowLower": round((s.close[i] / lo[i] - 1) * 100, 1), "ma20": round(s.ma20[i], 2),
            "ma50": round(m50[i], 2), "stopAt": round(max(s.high[max(0, i - 9):i + 1]), 2)}


def cond_bb_walk(s: StockSeries, i: int) -> dict[str, Any] | None:
    """連 3 天收盤在 20 日布林上軌上（第 3 天，前一天還沒連 3 天）＋收盤在 50 日均線上、50 日均線比 10 天前高。"""
    if i < 13 or not s.basic_ok(i):
        return None
    u, m50 = _bb_upper(s), _ma50(s)
    if any(u[k] is None for k in (i, i - 1, i - 2, i - 3)) or m50[i] is None or m50[i - 10] is None:
        return None
    if not (s.close[i] > u[i] and s.close[i - 1] > u[i - 1] and s.close[i - 2] > u[i - 2]) or s.close[i - 3] > u[i - 3]:
        return None
    if not (s.close[i] > m50[i] and m50[i] > m50[i - 10]):
        return None
    return {"bbWalk": 3, "upper": round(u[i], 2), "aboveUpper": round((s.close[i] / u[i] - 1) * 100, 1), "ma20": round(s.ma20[i], 2),
            "ma50": round(m50[i], 2), "stopAt": round(min(s.low[max(0, i - 9):i + 1]), 2)}


# ------------------------------------------------------------------ 布林擠壓突破（2026-12-10 使用者的核心操作；定義在 bb_squeeze.py，跟 K 線圖、盤中偵測同一套）


def _bb_width(s: StockSeries) -> list[float | None]:
    w = getattr(s, "_bbw", None)
    if w is None:
        import bb_squeeze

        w = bb_squeeze.bandwidth(s.ma20, _bb_upper(s), _bb_lower(s))
        s._bbw = w   # type: ignore[attr-defined]
    return w


def _dif(s: StockSeries) -> list[float]:
    d = getattr(s, "_dif", None)
    if d is None:
        import bb_squeeze

        d = bb_squeeze.ema_diff(s.close)
        s._dif = d   # type: ignore[attr-defined]
    return d


def _bb_squeeze_cond(side: int) -> Callable[[StockSeries, int], dict[str, Any] | None]:
    def cond(s: StockSeries, i: int) -> dict[str, Any] | None:
        """擠壓後第一根碰上軌（side=1）／下軌（side=−1）＋兩軌一起張開＋收盤站到軌道外。"""
        import bb_squeeze

        if i < bb_squeeze.MIN_BARS or not s.basic_ok(i):
            return None
        u, lo = _bb_upper(s), _bb_lower(s)
        ev = bb_squeeze.squeeze_touch(s.high, s.low, s.close, u, lo, _bb_width(s), i, side)
        if not ev or not ev["real"] or not ev["out"]:
            return None
        v20 = s.v20[i - 1]
        why: dict[str, Any] = {"bbSq": side, "ma20": round(s.ma20[i], 2), "volX": round(s.vol[i] / v20, 1) if v20 else None,
                               "regime": bb_squeeze.regime(s.ma5[i], s.ma10[i], s.ma20[i], s.ma60[i], _dif(s)[i])}
        if side > 0:
            why.update({"upper": round(u[i], 2), "stopAt": round(min(s.low[max(0, i - 9):i + 1]), 2)})
        else:
            why.update({"lower": round(lo[i], 2), "stopAt": round(max(s.high[max(0, i - 9):i + 1]), 2)})
        return why
    return cond


def cond_bb_open(s: StockSeries, i: int) -> dict[str, Any] | None:
    """布林開口突破（2026-12-10）：沒擠壓、前 5 天沒碰過上軌、今天第一次碰到＋兩軌一起張開＋收盤站上上軌。定義在 bb_squeeze.open_touch。"""
    import bb_squeeze

    if i < bb_squeeze.MIN_BARS or not s.basic_ok(i):
        return None
    u, lo = _bb_upper(s), _bb_lower(s)
    ev = bb_squeeze.open_touch(s.high, s.low, s.close, u, lo, _bb_width(s), i)
    if not ev or not ev["out"]:
        return None
    v20 = s.v20[i - 1]
    return {"bbOpen": 1, "ma20": round(s.ma20[i], 2), "volX": round(s.vol[i] / v20, 1) if v20 else None,
            "regime": bb_squeeze.regime(s.ma5[i], s.ma10[i], s.ma20[i], s.ma60[i], _dif(s)[i]),
            "upper": round(u[i], 2), "stopAt": round(min(s.low[max(0, i - 9):i + 1]), 2)}


def _mrl_run(closes: list[float], ema: list[float | None], i: int, side: int) -> int:
    """到第 i 根為止，連續幾根收盤在均線上面（side=1）／下面（side=−1）。"""
    k = 0
    while i - k >= 0 and ema[i - k] is not None and ((closes[i - k] > ema[i - k]) if side == 1 else (closes[i - k] < ema[i - k])):
        k += 1
    return k


def mrl_snapshot(series: dict[str, StockSeries], names: dict[str, str], until: str) -> dict[str, Any]:
    """最新一天的最小阻力線總覽：各狀態有幾檔、多頭確認／空頭確認名單、今天出場的，以及盤中即時比對用的每檔關鍵點／均線（前端拿即時報價去比）。"""
    counts = {"bull": 0, "bear": 0, "flat": 0, "wait": 0, "longPos": 0, "shortPos": 0}
    bull, bear, exit_long, exit_short = [], [], [], []
    live: dict[str, list[Any]] = {}
    for code, s in series.items():
        i = len(s.dates) - 1
        if i < 1 or s.dates[i] != until:
            continue
        r = _mrl(s)
        st = r["state"][i]
        if st == "na":
            continue
        counts[st] += 1
        pos = r["pos"][i]
        counts["longPos"] += 1 if pos == 1 else 0
        counts["shortPos"] += 1 if pos == -1 else 0
        if not s.basic_ok(i):
            continue
        pct = round((s.close[i] / s.close[i - 1] - 1) * 100, 2) if s.close[i - 1] else None
        item = {"code": code, "name": names.get(code, ""), "close": round(s.close[i], 2), "pct": pct}
        nd = r["params"]["stopDays"] or 15
        if st == "bull" and pos == 0:
            ku = r["keyUp"][i]
            sz = min_resistance.size_tenths(ku, min(s.low[max(0, i - nd + 1):i + 1]), True) if ku else (None, None)   # 突破進場的話：建議買幾成（停損＝最近 15 天最低點）
            bull.append({**item, "key": round(ku, 2) if ku else None, "size": sz[0], "stopDist": sz[1]})
        elif st == "bear" and pos == 0:
            kd = r["keyDn"][i]
            sz = min_resistance.size_tenths(kd, max(s.high[max(0, i - nd + 1):i + 1]), False) if kd else (None, None)
            bear.append({**item, "key": round(kd, 2) if kd else None, "size": sz[0], "stopDist": sz[1]})
        ev = r["ev"].get(i)
        if ev == "LX":
            exit_long.append(item)
        elif ev == "SX":
            exit_short.append(item)
        # 每一檔都給前端即時比（2026-12-06 使用者：空手時不管偏多、偏空、盤整，突破上方／跌破下方關鍵點都要盤中提醒）
        # [持有方向, 狀態(b 多頭／d 空頭／x 其他), 昨收, 關鍵點(多), 關鍵點(空), 百日線, ATR, 斜率, 停損價]；盤中拿即時價比：站上／跌破關鍵點、跌破／站上百日線、空單站回停損價
        live[code] = [pos, {"bull": "b", "bear": "d"}.get(st, "x"), round(s.close[i], 2),
                      round(r["keyUp"][i], 2) if r["keyUp"][i] else None, round(r["keyDn"][i], 2) if r["keyDn"][i] else None,
                      round(r["ema"][i], 2), round(r["atr"][i], 3) if r["atr"][i] else None, round(r["slope"][i], 2),
                      round(r["stopAt"][i], 2) if r["stopAt"][i] and ((pos == -1 and min_resistance.PARAMS["stopKeyShort"]) or (pos == 1 and min_resistance.PARAMS["stopKeyLong"])) else None,
                      # 盤中算「今天收盤會不會翻成偏多／偏空」用（2026-12-06 使用者：日線也要趨勢剛翻轉提醒）：今天的斜率＝(今天 EMA − 4 根前 EMA) ÷ ATR、到昨天為止連續收在均線上／下幾根
                      round(r["ema"][i - min_resistance.SLOPE_N + 1], 3) if i - min_resistance.SLOPE_N + 1 >= 0 and r["ema"][i - min_resistance.SLOPE_N + 1] is not None else None,
                      _mrl_run(s.close, r["ema"], i, 1), _mrl_run(s.close, r["ema"], i, -1)]
        # 提醒線（2026-12-07 使用者：關鍵點離收盤至少 1 個 ATR，價格一靠近就跳走 → 盤中「空手時突破／跌破先注意」改看提醒線：價格靠近也不換，收盤穿過才換；進場照舊看關鍵點）
        w = min_resistance.watch(r, s.high, s.low, s.close)
        live[code] += [round(w["up"][i], 2) if w["up"][i] else None, round(w["dn"][i], 2) if w["dn"][i] else None]
        # 前 20 根（到今天為止，盤中要比的是「今天的量」對「最近 20 天平均」）平均量（張）：盤中空單進場要今天的量 ≥ 這個的 2 倍（2026-12-07）
        va = sum(s.vol[i - min_resistance.VOL_N + 1:i + 1]) / min_resistance.VOL_N if i + 1 >= min_resistance.VOL_N else None
        live[code].append(round(va, 1) if va else None)
    return {"asOf": until, "params": min_resistance.PARAMS, "counts": counts,
            "bull": sorted(bull, key=lambda x: -(x["pct"] or 0)), "bear": sorted(bear, key=lambda x: (x["pct"] or 0)),
            "exitLong": sorted(exit_long, key=lambda x: (x["pct"] or 0)), "exitShort": sorted(exit_short, key=lambda x: -(x["pct"] or 0)), "live": live,
            "liveCols": ["pos", "state", "prevClose", "keyUp", "keyDn", "ema", "atr", "slope", "stop", "emaBack", "above", "below", "watchUp", "watchDn", "volAvg20"]}


def mrl_day_lists(series: dict[str, StockSeries], names: dict[str, str], day: str) -> dict[str, list[dict[str, Any]]]:
    """day 那天收盤後的四張最小阻力線名單（偏多、偏空、多單破線出場、空單回補），條件跟 mrl_snapshot 一樣，只留代號、名稱、收盤、漲跌。"""
    out: dict[str, list[dict[str, Any]]] = {"bull": [], "bear": [], "exitLong": [], "exitShort": []}
    for code, s in series.items():
        i = bisect_left(s.dates, day)
        if i < 1 or i >= len(s.dates) or s.dates[i] != day:
            continue
        r = _mrl(s)
        state = r["state"][i]
        if state == "na" or not s.basic_ok(i):
            continue
        kinds = [state] if state in ("bull", "bear") and r["pos"][i] == 0 else []
        kinds += [{"LX": "exitLong", "SX": "exitShort"}[r["ev"][i]]] if r["ev"].get(i) in ("LX", "SX") else []
        for kind in kinds:
            out[kind].append({"code": code, "name": names.get(code, ""), "close": round(s.close[i], 2),
                              "pct": round((s.close[i] / s.close[i - 1] - 1) * 100, 2) if s.close[i - 1] else None})
    return out


MRL_WEEK_DAYS = 5
MRL_WEEK_ROWS = 300   # 每一種訊號最多列幾檔（依日期新到舊）


def mrl_week_review(series: dict[str, StockSeries], names: dict[str, str], until: str, days: list[str], span: int = MRL_WEEK_DAYS) -> dict[str, Any]:
    """上週（最近 5 個交易日）日線的四種訊號各自回測（2026-12-06 使用者：「回顧上一週的進場做多、出場、進場做空、出場，分別回測，列清單」）。

    LE 多單進場／LX 多單出場／SE 空單進場／SX 空單回補，都是在那天收盤確認。每一檔給：
      ret ＝ 這一筆交易的報酬（進場＝訊號隔天開盤，出場＝出場訊號那天收盤，扣手續費證交稅；還沒出場的算到最新收盤、未實現）
      fwd ＝ 訊號後到最新收盤，往「訊號對的方向」走了幾 %（進場：隔天開盤→最新收盤；出場：出場收盤→最新收盤，多單出場後跌＝對）
    """
    week = [d for d in days if d <= until][-span:]
    wset = set(week)
    rows: dict[str, list[dict[str, Any]]] = {"LE": [], "LX": [], "SE": [], "SX": []}
    for code, s in series.items():
        n = len(s.dates)
        if n < 3 or s.dates[-1] != until:
            continue
        r = _mrl(s)
        last = n - 1
        for idx, (i, kind) in enumerate(r["events"]):
            if s.dates[i] not in wset or not s.basic_ok(i):
                continue
            long_side = kind in ("LE", "LX")
            base = {"code": code, "name": names.get(code, ""), "date": s.dates[i], "close": round(s.close[i], 2),
                    "pct": round((s.close[i] / s.close[i - 1] - 1) * 100, 2) if i > 0 and s.close[i - 1] else None,
                    "ema": round(r["ema"][i], 2), "slope": round(r["slope"][i], 2)}
            if kind in ("LE", "SE"):
                key = (r["keyUp"] if kind == "LE" else r["keyDn"])[i - 1]
                e = i + 1
                row = {**base, "key": round(key, 2) if key else None, "status": "pending", "ret": None, "fwd": None}
                if e <= last:
                    entry = s.open[e]
                    gap_skip = entry <= 0 or (long_side and entry >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100)) or ((not long_side) and entry <= s.close[i] * (1 - LIMIT_UP_GAP_PCT / 100))
                    row["entryDate"], row["entry"] = s.dates[e], round(entry, 2)
                    if gap_skip:
                        row["status"] = "skip"
                    else:
                        out_kind = "LX" if long_side else "SX"
                        x = next((j for j, k in r["events"][idx + 1:] if k == out_kind and j >= e), None)
                        end = last if x is None else x
                        px = r["exitPx"][x] if x is not None and r["exitPx"][x] is not None else s.close[end]
                        gross = (px / entry - 1) if long_side else (1 - px / entry)
                        row["ret"] = round(gross * 100 - COST_PCT, 2)
                        now_gross = (s.close[last] / entry - 1) if long_side else (1 - s.close[last] / entry)
                        row["fwd"] = round(now_gross * 100, 2)
                        row["status"] = "hold" if x is None else "exited"
                        if x is not None:
                            row["exitDate"], row["exit"] = s.dates[x], round(px, 2)
                        row["days"] = end - e + 1
                rows[kind].append(row)
            else:   # 出場／回補
                in_kind = "LE" if long_side else "SE"
                prev = next((j for j, k in reversed(r["events"][:idx]) if k == in_kind and j < i), None)
                buf = min_resistance.EXIT_BUF_ATR * (r["atr"][i] or 0)
                broke = (s.close[i] < r["ema"][i] - buf) if long_side else (s.close[i] > r["ema"][i] + buf)
                ex_px = r["exitPx"][i]   # 日線：盤中跌破（站上）最近 15 天最低（最高）點的停損，出場價就是它
                if ex_px is not None:
                    stop_px, stopped = (r["stop"][i - 1] if i > 0 else None), True
                else:
                    sb = min_resistance.PARAMS["stopBuf"] * (r["atr"][i] or 0)
                    stop_px = (r["stop"][i - 1] + (-sb if long_side else sb)) if i > 0 and r["stop"][i - 1] and not r["params"]["stopDays"] else None   # 停損價（停損基準 ∓ stopBuf 個 ATR）：空單收盤站上它、多單收盤跌破它＝假突破／假跌破
                    stopped = stop_px is not None and bool(min_resistance.PARAMS["stopKeyLong" if long_side else "stopKeyShort"]) and (s.close[i] < stop_px if long_side else s.close[i] > stop_px)
                out_px = ex_px if ex_px is not None else s.close[i]
                row = {**base, "why": "stop" if stopped else "break" if broke else "flat", "status": "closed", "ret": None, "fwd": None}
                if stopped:
                    row["stopAt"] = round(stop_px, 2)
                if prev is not None and prev + 1 <= i:
                    entry = s.open[prev + 1]
                    if entry > 0:
                        gross = (out_px / entry - 1) if long_side else (1 - out_px / entry)
                        row["entryDate"], row["entry"] = s.dates[prev + 1], round(entry, 2)
                        row["ret"] = round(gross * 100 - COST_PCT, 2)
                        row["days"] = i - prev
                else:
                    row["status"] = "early"   # 進場在資料更早以前（資料不夠長），沒辦法算這一筆
                if i < last and out_px:
                    aft = (s.close[last] / out_px - 1) * 100
                    row["fwd"] = round(-aft if long_side else aft, 2)   # 多單出場後跌＝對；空單回補後漲＝對
                    row["status"] = row["status"] if row["status"] == "early" else "closed"
                rows[kind].append(row)
    out: dict[str, Any] = {"days": week, "asOf": until, "kinds": {}}
    for kind, lst in rows.items():
        lst.sort(key=lambda x: (x["date"], x["pct"] or 0), reverse=True)
        fw = [x["fwd"] for x in lst if x["fwd"] is not None]
        rt = [x["ret"] for x in lst if x["ret"] is not None]
        out["kinds"][kind] = {
            "n": len(lst), "measured": len(fw), "right": sum(1 for v in fw if v > 0),
            "avgFwd": round(sum(fw) / len(fw), 2) if fw else None,
            "tradeN": len(rt), "tradeWin": sum(1 for v in rt if v > 0), "avgRet": round(sum(rt) / len(rt), 2) if rt else None,
            "bestRet": max(rt) if rt else None, "worstRet": min(rt) if rt else None,
            "rows": lst[:MRL_WEEK_ROWS]}
    return out


CONDITIONS: dict[str, Callable[[StockSeries, int], dict[str, Any] | None]] = {
    "bigInst": cond_big_inst, "kiloBull": cond_kilo_bull, "mainVsRetail": cond_main_vs_retail, "whaleHot": cond_whale_hot,
    "trustGrowth": cond_trust_growth, "bigInstFire": cond_big_inst_fire, "instThenRetail": cond_inst_then_retail,
    "instFirst": cond_inst_first, "revBoom": cond_rev_boom, "multiCombo": cond_multi_combo,
    "groupPullback": cond_group_pullback, "dtShort": cond_dt_short,
    "mrlLong": _with_week(_mrl_cond("LE")), "mrlShort": _mrl_cond("SE"), "mrlKeyUp": _with_week(cond_mrl_key_up),
    "rsiLong": _rsi_cond(1), "rsiShort": _rsi_cond(-1),
    "bbWalk": _with_week(cond_bb_walk), "bbWalkShort": cond_bb_walk_short,
    "bbSqueeze": _with_week(_bb_squeeze_cond(1)), "bbSqueezeShort": _bb_squeeze_cond(-1), "bbOpen": _with_week(cond_bb_open),
}


def signals_for(s: StockSeries, cond: Callable[[StockSeries, int], dict[str, Any] | None], start: int) -> list[tuple[int, dict[str, Any]]]:
    """條件剛成立的那幾天（前一天沒成立）。"""
    out = []
    prev = cond(s, start - 1) if start > 0 else None
    for i in range(start, len(s.dates)):
        cur = cond(s, i)
        if cur and not prev:
            out.append((i, cur))
        prev = cur
    return out


def simulate(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], *, hold_days: int = HOLD_DAYS,
             ma20_exit: bool = True, stop_pct: float | None = None) -> list[dict[str, Any]]:
    """照回測規則把訊號變成交易。還沒到出場日的是持有中（open=True、照最新收盤算）。
    hold_days／ma20_exit／stop_pct 是出場規則比較用的（stock_models_tuning）：stop_pct＝收盤比買進價跌這麼多 % 就當天收盤賣。"""
    trades = []
    busy_until = -1
    n = len(s.dates)
    for i, why in signals:
        if i <= busy_until or i + 1 >= n:
            continue
        e = i + 1
        entry = s.open[e]
        if entry <= 0 or entry >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100):
            continue
        last = min(e + hold_days - 1, n - 1)
        x, reason = last, "hold"
        for j in range(e, last + 1):
            if stop_pct is not None and s.close[j] <= entry * (1 - stop_pct / 100):
                x, reason = j, "stop"
                break
            if ma20_exit and s.ma20[j] is not None and s.close[j] < s.ma20[j]:
                x, reason = j, "ma20"
                break
        is_open = reason == "hold" and e + hold_days - 1 > n - 1
        exit_px = s.close[x]
        ret = (exit_px / entry - 1) * 100 - COST_PCT
        trades.append({"code": s.code, "signal": s.dates[i], "entryDate": s.dates[e], "entry": round(entry, 2), "exitDate": s.dates[x], "exit": round(exit_px, 2),
                       "ret": round(ret, 2), "reason": reason, "open": is_open, "entryIdx": e, "exitIdx": x})
        busy_until = x
    return trades


def simulate_pullback(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], *, entry: str = "trigger", stop_mode: str = "near",
                      hold_days: int = PULLBACK_HOLD_DAYS) -> list[dict[str, Any]]:
    """強勢族群拉回的回測（見 MODELS 裡的 backtestRules）。
    entry："trigger"＝隔天突破設定日最高價才買（拉回）；"open"＝隔天開盤買（突破就追的比較用）。
    stop_mode："near"＝跌 8% 和設定日最低價取比較近的；"fixed"＝只看跌 8%。
    停利：漲 12% 先賣一半；剩下的從買進隔天起收盤跌破 5 日線就賣，最多抱 hold_days 天。"""
    trades = []
    busy_until = -1
    n = len(s.dates)
    for i, why in signals:
        e = i + 1
        if i <= busy_until or e >= n:
            continue
        if s.open[e] <= 0 or s.open[e] >= s.close[i] * (1 + LIMIT_UP_GAP_PCT / 100):
            continue                                   # 開盤就漲停：買不到
        if entry == "trigger":
            if s.high[e] <= s.high[i]:
                continue                               # 沒突破設定日高點：不買
            price = max(s.open[e], s.high[i])
        else:
            price = s.open[e]
        stop = price * (1 - PULLBACK_STOP_PCT / 100)
        if stop_mode == "near":
            stop = max(stop, s.low[i]) if s.low[i] < price else stop
        target = price * (1 + PULLBACK_TARGET_PCT / 100)
        half = None                                     # 先賣一半的價格
        x, exit_px, reason = None, None, "hold"
        last = e + hold_days - 1
        for j in range(e, min(last, n - 1) + 1):
            if j == e:
                if s.close[j] <= stop:                  # 買進當天只看收盤
                    x, exit_px, reason = j, s.close[j], "stop"
                    break
            elif s.open[j] <= stop:
                x, exit_px, reason = j, s.open[j], "stop"
                break
            elif s.low[j] <= stop:
                x, exit_px, reason = j, stop, "stop"
                break
            if half is None and s.high[j] >= target:
                half = max(s.open[j], target) if j > e else target
            if j > e and s.ma5[j] is not None and s.close[j] < s.ma5[j]:   # 拉回後買的那天常常還在 5 日線下，從隔天起才看
                x, exit_px, reason = j, s.close[j], "ma5"
                break
            if j == last:
                x, exit_px, reason = j, s.close[j], "hold"
        is_open = x is None
        if is_open:
            x, exit_px = n - 1, s.close[n - 1]
        rest = (exit_px / price - 1) * 100
        ret = (rest if half is None else ((half / price - 1) * 100 + rest) / 2) - COST_PCT
        trades.append({"code": s.code, "signal": s.dates[i], "entryDate": s.dates[e], "entry": round(price, 2), "exitDate": s.dates[x],
                       "exit": round(exit_px, 2), "ret": round(ret, 2), "reason": reason + ("+half" if half is not None else ""), "open": is_open,
                       "entryIdx": e, "exitIdx": x, "group": why.get("group", "")})
        busy_until = x
    return trades


def simulate_dt_short(s: StockSeries, signals: list[tuple[int, dict[str, Any]]], *, entry: str = "rebound",
                      stop_pct: float = SHORT_STOP_PCT) -> list[dict[str, Any]]:
    """弱勢族群當沖空的回測：訊號隔天當沖空、當天回補（見 MODELS 的 backtestRules）。
    entry："rebound"（正式版，2026-11-28 使用者看完比較後選的）＝盤中反彈到昨收或 5 日線（取低的）才空，開盤就在上面的不空；
    "breakdown"＝跌破前一天最低價才空；"open"＝開盤就空。"""
    trades = []
    n = len(s.dates)
    for i, why in signals:
        e = i + 1
        if e >= n or s.open[e] <= 0:
            continue
        if s.open[e] <= s.close[i] * (1 - LIMIT_UP_GAP_PCT / 100):
            continue                                   # 開盤就跌停：空不到
        if entry == "open":
            price = s.open[e]
        elif entry == "rebound":
            level = min(s.close[i], s.ma5[i]) if s.ma5[i] is not None else s.close[i]
            if s.open[e] > level or s.high[e] < level:
                continue
            price = level
        else:
            if s.low[e] >= s.low[i]:
                continue
            price = min(s.open[e], s.low[i])
        stop = price * (1 + stop_pct / 100)
        if s.high[e] >= stop:
            cover, reason = stop, "stop"
        else:
            cover, reason = s.close[e], "close"
        ret = (price - cover) / price * 100 - DAYTRADE_COST_PCT
        trades.append({"code": s.code, "signal": s.dates[i], "entryDate": s.dates[e], "entry": round(price, 2), "exitDate": s.dates[e],
                       "exit": round(cover, 2), "ret": round(ret, 2), "reason": reason, "open": False, "entryIdx": e, "exitIdx": e, "side": "short",
                       "group": why.get("group", "")})
    return trades


SIMULATORS: dict[str, Callable[..., list[dict[str, Any]]]] = {"groupPullback": simulate_pullback, "dtShort": simulate_dt_short, "mrlLong": _simulate_mrl_long, "mrlShort": _simulate_mrl_short,
                                                             "rsiLong": _simulate_rsi_long, "rsiShort": _simulate_rsi_short,
                                                             "bbWalk": simulate_bb_mid, "bbWalkShort": _simulate_rsi_short,
                                                             "bbSqueeze": simulate_bb_mid, "bbSqueezeShort": _simulate_rsi_short, "bbOpen": simulate_bb_mid, "mrlKeyUp": simulate_key_up}   # 布林沿上軌走：收盤跌破中軌連 3 天站不回才賣（2026-12-10 使用者照影片改）；沿下軌走（空）照 RSI 共振：最近 10 天最高當停損、每天往下移、最多 60 天
ALL_TRADES_KEYS = ("groupPullback", "dtShort")   # 輸出整年每一筆交易的模型（筆數少）
SIGNALERS: dict[str, Callable[..., list[tuple[int, dict[str, Any]]]]] = {"dtShort": level_signals}


def summarize(trades: list[dict[str, Any]], series: dict[str, StockSeries], days: list[str], index: dict[str, list[tuple[str, float]]]) -> dict[str, Any]:
    """勝率、盈虧比、最大資金需求、用最大資金需求當本金的報酬率、最大回撤、權益曲線（跟加權、櫃買比）。"""
    closed = [t for t in trades if not t["open"]]
    wins = [t["ret"] for t in closed if t["ret"] > 0]
    losses = [t["ret"] for t in closed if t["ret"] <= 0]
    day_pos = {d: k for k, d in enumerate(days)}
    held = [0] * len(days)
    held_w = [0.0] * len(days)        # 當天抱著的部位合計（幾個「10 萬」）
    pnl_day = [0.0] * len(days)       # 當天收盤的累計損益（已實現＋未實現）
    realized_on = [0.0] * len(days)
    for t in trades:
        s = series[t["code"]]
        for j in range(t["entryIdx"], t["exitIdx"] + 1):
            k = day_pos.get(s.dates[j])
            if k is None:
                continue
            w = t.get("size", 1.0)   # 部位大小（最小阻力線：停損越遠買越少；其他模型都是 1＝每筆 10 萬）
            held[k] += 1
            held_w[k] += w
            if j == t["exitIdx"] and not t["open"]:
                realized_on[k] += POSITION_NTD * w * t["ret"] / 100          # 出場那天：已實現（含手續費、稅）
            else:
                pnl_day[k] += POSITION_NTD * w * (s.close[j] / t["entry"] - 1) * (-1 if t.get("side") == "short" else 1)   # 持有中：照當天收盤的未實現（空單賺跌）
    # 每天收盤的累計損益＝之前已實現的合計＋當天還抱著的未實現
    curve = []
    acc = 0.0
    for k in range(len(days)):
        acc += realized_on[k]
        curve.append(acc + pnl_day[k])
    max_conc = max(held) if held else 0
    capital = round(max(held_w) * POSITION_NTD) if held_w else 0
    total = curve[-1] if curve else 0.0
    mdd = 0.0
    if capital > 0:
        peak = capital
        for v in curve:
            eq = capital + v
            peak = max(peak, eq)
            mdd = max(mdd, (peak - eq) / peak * 100)

    def idx_ret(series_: list[tuple[str, float]]) -> tuple[float | None, list[list[Any]]]:
        if not series_ or not days:
            return None, []
        m = dict(series_)
        base = next((m[d] for d in days if d in m), None)
        if not base:
            return None, []
        pts = [[d, round((m[d] / base - 1) * 100, 2)] for d in days if d in m]
        return (pts[-1][1] if pts else None), pts

    taiex_ret, taiex_pts = idx_ret(index.get("TAIEX", []))
    otc_ret, otc_pts = idx_ret(index.get("TPEx", []))
    step = max(1, len(days) // 125)
    sum_w, sum_l = sum(wins), -sum(losses)
    return {
        "trades": len(closed), "open": len(trades) - len(closed), "wins": len(wins), "losses": len(losses),
        "winRate": round(len(wins) / len(closed) * 100, 1) if closed else None,
        "avgRet": round(sum(t["ret"] for t in closed) / len(closed), 2) if closed else None,
        "avgWin": round(sum_w / len(wins), 2) if wins else None,
        "avgLoss": round(-sum_l / len(losses), 2) if losses else None,
        "payoff": round((sum_w / len(wins)) / (sum_l / len(losses)), 2) if wins and losses and sum_l > 0 else None,
        "profitFactor": round(sum_w / sum_l, 2) if sum_l > 0 else None,
        "maxConcurrent": max_conc, "maxCapital": capital,
        "totalPnl": round(total), "retOnCapital": round(total / capital * 100, 1) if capital else None,
        "mdd": round(mdd, 1), "taiexRet": taiex_ret, "otcRet": otc_ret,
        "curve": [[days[k], round(curve[k] / capital * 100, 2) if capital else 0.0] for k in range(0, len(days), step)] + ([[days[-1], round(curve[-1] / capital * 100, 2) if capital else 0.0]] if days and (len(days) - 1) % step else []),
        "taiex": taiex_pts[::step], "otc": otc_pts[::step],
    }


# ------------------------------------------------------------------ 個股日K附加（個股頁主力成本線、散戶副圖用）

def daily_extras(code: str) -> dict[str, dict[str, int]]:
    """{日期: {"instNet": 外資＋投信淨買（張）, "foreignNet": 外資, "trustNet": 投信, "dealerNet": 自營商, "marginBal": 融資餘額（張）, "shortBal": 融券餘額（張）}}。2026-11-26 使用者：個股頁加主力成本線（估）、散戶副圖（近似）。
    法人／融資先用官方表，沒有的日子用 FinMind 回補的（一年）。"""
    from chips_daily import _schema as chips_schema
    from margin_balance import _schema as margin_schema

    code = str(code).strip().upper()
    out: dict[str, dict[str, int]] = {}
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        chips_schema(connection)
        margin_schema(connection)
        for table in ("model_inst_daily", "institutional_daily"):   # 官方表（institutional_daily）後讀，蓋掉 FinMind 回補的
            for row in fetch_rows(connection, f"SELECT trade_date, foreign_net, trust_net, dealer_net FROM {table} WHERE stock_code = ?", (code,)):
                day = out.setdefault(str(row["trade_date"]), {})
                fn, tn = int(row["foreign_net"]), int(row["trust_net"])
                day["instNet"] = round((fn + tn) / 1000)
                day["foreignNet"] = round(fn / 1000)   # 2026-12-02 溫老師版「主力籌碼連買」：外、投分開標
                day["trustNet"] = round(tn / 1000)
                day["dealerNet"] = round(int(row["dealer_net"]) / 1000)   # 2026-12-03 使用者：蔡老師版最下面一格加自營商（權證避險）
        for row in fetch_rows(connection, "SELECT trade_date, balance FROM model_margin_daily WHERE stock_code = ?", (code,)):
            out.setdefault(str(row["trade_date"]), {})["marginBal"] = int(row["balance"])
        for row in fetch_rows(connection, "SELECT trade_date, balance FROM model_short_daily WHERE stock_code = ?", (code,)):
            out.setdefault(str(row["trade_date"]), {})["shortBal"] = int(row["balance"])   # 融券餘額（張；K 線圖副圖「融券」，2026-12-23 使用者）：跟融資一樣先放回補的，官方表後讀蓋掉
        for row in fetch_rows(connection, "SELECT trade_date, margin_balance, short_balance FROM margin_daily WHERE stock_code = ?", (code,)):
            day = out.setdefault(str(row["trade_date"]), {})
            day["marginBal"] = int(row["margin_balance"])
            day["shortBal"] = int(row["short_balance"])
    return out


# ------------------------------------------------------------------ 計算

def market_up_map(index: dict[str, list[tuple[str, float]]], name: str = "TAIEX") -> dict[str, bool] | None:
    """{日期: 加權指數收盤在自己的 20 日均線之上}。前面不到 20 天的日子是 False；完全沒有指數資料回 None（不判斷）。"""
    rows = index.get(name) or []
    if not rows:
        return None
    ma = _ma([c for _, c in rows], 20)
    return {d: m is not None and c > m for (d, c), m in zip(rows, ma)}


def prepare_inputs() -> dict[str, Any]:
    """讀一次回測要的全部資料（日K、法人、集保、營收、融資、當沖、指數），compute 和調整比較（stock_models_tuning）共用。"""
    from heilong_backtest import _load_bars, _market_codes

    initialize_database()
    days_all = _trade_dates(load_days() + 5)   # 新到舊
    if len(days_all) < WARMUP_DAYS + 20:
        return {"status": "empty", "reason": "日K不夠"}
    days_all = list(reversed(days_all))
    since, until = days_all[0], days_all[-1]
    bt_days = days_all[-BACKTEST_DAYS:]
    codes = _market_codes(bt_days[0])
    bars = _load_bars(codes, since=since, until=until, adjusted=True)
    inst = _load_inst(since, until)
    inst_days = _inst_dates(since, until)
    tdcc = _load_tdcc(codes)
    revenue = _load_revenue()
    index = _load_index(since)   # 從暖身期開始讀：大盤月線（調整比較的大盤濾網）要前 20 天；報酬照樣從回測第一天算
    margin, margin_days = _load_daily_map("model_margin_daily", "balance", since, until, ("margin_daily", "margin_balance", 1.0))
    daytrade, daytrade_days = _load_daily_map("model_daytrade_daily", "lots", since, until, ("daytrade_daily", "dt_shares", 0.001))
    short, short_days = _load_daily_map("model_short_daily", "balance", since, until, ("margin_daily", "short_balance", 1.0))
    series: dict[str, StockSeries] = {}
    late: dict[str, StockSeries] = {}      # 前一、兩個交易日有、最新那天還沒有日K的（上櫃晚到、停牌）：只給 past_lists 用
    for code in codes:
        b = bars.get(code)
        if not b or len(b) < 30:
            continue
        if b[-1][0] < days_all[-1 - PAST_DAYS]:
            continue
        (series if b[-1][0] == until else late)[code] = StockSeries(code, b, inst.get(code, {}), inst_days, tdcc.get(code, []), revenue.get(code, {}),
                                   margin.get(code, {}), margin_days, daytrade.get(code, {}), daytrade_days)
    market = market_up_map(index)
    everyone = {**series, **late}
    for code, s in everyone.items():
        s.market_up = market
        s.short, s.short_days = short.get(code, {}), short_days
    from fundamentals_daily import shares_map
    from stock_groups import STOCK_GROUPS, UNRANKED_GROUP_NAMES

    shares = shares_map(list(everyone))
    for code, s in everyone.items():
        s.shares = shares.get(code)
    groups = {name: [str(c).strip().upper() for c, _ in members] for name, members in STOCK_GROUPS.items() if name not in UNRANKED_GROUP_NAMES}
    attach_hot_groups(series, groups)
    return {"status": "ok", "since": since, "until": until, "bt_days": bt_days, "series": series, "late": late, "groups": groups, "index": index,
            "inst_days": inst_days, "tdcc": tdcc, "revenue": revenue, "margin_days": margin_days, "daytrade_days": daytrade_days, "short_days": short_days,
            "names": _names()}


HITS_SKIP = frozenset({"multiCombo", "groupPullback", "dtShort", "mrlLong", "mrlShort", "rsiLong", "rsiShort", "bbWalk", "bbWalkShort",
                       "bbSqueeze", "bbSqueezeShort", "bbOpen", "mrlKeyUp"})   # 共振只看原本九個


def _pick_row(s: StockSeries, i: int, names: dict[str, str], why: dict[str, Any]) -> dict[str, Any]:
    return {"code": s.code, "name": names.get(s.code, ""), "close": round(s.close[i], 2),
            "pct": round((s.close[i] / s.close[i - 1] - 1) * 100, 2) if i > 0 and s.close[i - 1] else None, "why": why}


def past_lists(ctx: dict[str, Any], days: list[str]) -> list[dict[str, Any]]:
    """前一、兩個交易日（days）每個模型選到的股票和最小阻力線名單，跟那天收盤後算的一樣。要在 compute 主迴圈之後叫（共振要用 s.hits）。
    那天有日K的都算進來，最新那天還沒有日K的也算（上櫃晚到、停牌）：少了那些股票，不只它們自己不見，族群名次也會重排、選到別檔。
    用複本算：族群名次要照「那天有的股票」重排，不能改到最新那天用的那份。"""
    bt_from, series, names = ctx["bt_days"][0], ctx["series"], ctx["names"]
    stocks = {code: copy.copy(s) for code, s in sorted({**series, **ctx["late"]}.items())}
    attach_hot_groups(stocks, ctx["groups"])
    out: dict[str, dict[str, list[dict[str, Any]]]] = {d: {} for d in days}
    for spec in sorted(MODELS, key=lambda m: m["key"] == "multiCombo"):   # 共振最後算
        key = spec["key"]
        for code, s in stocks.items():
            known = code in series                         # 主迴圈算過的：s.hits 已經有了，只要看這幾天
            sig = SIGNALERS.get(key, signals_for)(s, CONDITIONS[key], max(1, bisect_left(s.dates, min(days) if known else bt_from)))
            if not known and key not in HITS_SKIP:
                s.hits[key] = {i for i, _ in sig}
            for i, why in sig:
                if s.dates[i] in out:
                    out[s.dates[i]].setdefault(key, []).append(_pick_row(s, i, names, why))
    return [{"date": d, "models": out[d], "mrl": mrl_day_lists(stocks, names, d)} for d in days]


def compute(now: datetime | None = None, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    started = time.monotonic()
    ctx = ctx or prepare_inputs()
    if ctx.get("status") != "ok":
        return ctx
    until, bt_days, series, index, names = ctx["until"], ctx["bt_days"], ctx["series"], ctx["index"], ctx["names"]
    inst_days, tdcc, revenue, margin_days, daytrade_days = ctx["inst_days"], ctx["tdcc"], ctx["revenue"], ctx["margin_days"], ctx["daytrade_days"]
    # 先算前九個（多模型共振要看它們發訊號的日子），最後算共振；輸出照 MODELS 的順序
    past_days = bt_days[:-1][-PAST_DAYS:][::-1]          # 前一、兩個交易日（新到舊）：選股頁切「前一天」用，存在 past，平常的回應不帶
    order = [m for m in MODELS if m["key"] != "multiCombo"] + [m for m in MODELS if m["key"] == "multiCombo"]
    by_key: dict[str, dict[str, Any]] = {}
    for spec in order:
        cond = CONDITIONS[spec["key"]]
        trades: list[dict[str, Any]] = []
        picks = []
        recent = []
        sim = SIMULATORS.get(spec["key"], simulate)
        signaler = SIGNALERS.get(spec["key"], signals_for)
        for code, s in series.items():
            start = bisect_left(s.dates, bt_days[0])
            sig = signaler(s, cond, max(1, start))
            if spec["key"] not in HITS_SKIP:
                s.hits[spec["key"]] = {i for i, _ in sig}
            trades.extend(sim(s, sig))
            for i, why in sig:
                if s.dates[i] == until:
                    picks.append(_pick_row(s, i, names, why))
                    continue
                if len(s.dates) - i <= 5:
                    recent.append({"code": code, "name": names.get(code, ""), "date": s.dates[i], "why": why})
        stats = summarize(trades, series, bt_days, index)
        if spec is not order[0]:
            stats.pop("taiex", None)
            stats.pop("otc", None)
        closed = sorted((t for t in trades if not t["open"]), key=lambda t: t["exitDate"], reverse=True)
        holding = [t for t in trades if t["open"]]
        clean = lambda t: {k: v for k, v in t.items() if k not in ("entryIdx", "exitIdx")} | {"name": names.get(t["code"], "")}   # noqa: E731
        by_key[spec["key"]] = ({
            **{k: spec[k] for k in ("key", "cat", "name", "ref", "idea", "rules")},
            "picks": sorted(picks, key=lambda p: p["code"]),
            "recent": sorted(recent, key=lambda p: (p["date"], p["code"]), reverse=True)[:30],
            "stats": stats,
            "lastTrades": [clean(t) for t in closed[:20]],
            "holding": [clean(t) for t in sorted(holding, key=lambda t: t["entryDate"], reverse=True)[:30]],
        })
        if spec["key"] in ALL_TRADES_KEYS:
            # 2026-11-28 使用者：「九月底往前算半年，那時候選到哪些股票？」短線模型一年才一兩百筆，整年的交易都給
            by_key[spec["key"]]["trades"] = [clean(t) for t in sorted(trades, key=lambda t: (t["signal"], t["code"]))]
    # 強勢族群拉回：大盤在月線下時也列出今天已經拉回好的（觀察名單：大盤站回月線、隔天突破高點才買）
    watch = []
    for code, s in series.items():
        i = len(s.dates) - 1
        if s.dates[i] != until:
            continue
        why = group_pullback_signal(s, i, market=False)
        if why:
            watch.append({"code": code, "name": names.get(code, ""), "close": round(s.close[i], 2), "why": why,
                          "marketOk": s.market_ok(i)})
    by_key["groupPullback"]["watch"] = sorted(watch, key=lambda w: (w["why"]["group"], w["code"]))
    # 等拉回名單（2026-11-28 使用者）：其他條件都符合、只差還沒拉回的，先放自選盯著；拉回到 5 日線附近、量縮，隔天突破當天高點才買
    in_watch = {w["code"] for w in watch}
    candidates = []
    for code, s in series.items():
        i = len(s.dates) - 1
        if s.dates[i] != until or code in in_watch:
            continue
        base = pullback_base(s, i)
        if not base or not s.ma5[i]:
            continue
        candidates.append({"code": code, "name": names.get(code, ""), "close": round(s.close[i], 2), "marketOk": s.market_ok(i),
                           "why": {**base, "ma5": round(s.ma5[i], 2), "gapMa5": round((s.close[i] / s.ma5[i] - 1) * 100, 1),
                                   "waitAt": round(s.ma5[i] * 1.02, 2)}})
    by_key["groupPullback"]["candidates"] = sorted(candidates, key=lambda c: (c["why"]["group"], c["why"]["gapMa5"], c["code"]))
    for key in ("groupPullback", "dtShort", "mrlLong", "mrlShort", "rsiLong", "rsiShort", "bbWalk", "bbWalkShort", "bbSqueeze", "bbSqueezeShort", "bbOpen", "mrlKeyUp"):
        spec = next(m for m in MODELS if m["key"] == key)
        by_key[key]["backtestRules"] = spec["backtestRules"]
        if spec.get("side"):
            by_key[key]["side"] = spec["side"]
    models_out = [by_key[m["key"]] for m in MODELS]
    first_stats = by_key[order[0]["key"]]["stats"]
    index_out = {"taiex": first_stats.pop("taiex", []), "otc": first_stats.pop("otc", []), "taiexRet": first_stats.get("taiexRet"), "otcRet": first_stats.get("otcRet")}
    inst_cov = sorted(d for d in inst_days if d >= bt_days[0])
    return {
        "status": "ok", "asOf": until, "generatedAt": (now or _now()).isoformat(timespec="seconds"),
        "backtest": {"from": bt_days[0], "to": until, "days": len(bt_days), "holdDays": HOLD_DAYS, "position": POSITION_NTD, "costPct": COST_PCT},
        "commonRules": COMMON_RULES, "backtestRules": BACKTEST_RULES, "categories": CATEGORIES, "models": models_out,
        "index": index_out,
        "mrl": {**mrl_snapshot(series, names, until), "week": mrl_week_review(series, names, until, bt_days)},
        "past": past_lists(ctx, past_days),
        "coverage": {"stocks": len(series), "instDays": len(inst_cov), "instFrom": inst_cov[0] if inst_cov else None,
                     "instLast": inst_cov[-1] if inst_cov else None,   # 法人資料最新到哪一天：前端拿來判斷籌碼類「今天算好了沒」（大跌那天可能真的 0 檔，不是沒更新）
                     "tdccWeeks": len({w[0] for v in tdcc.values() for w in v}), "revenueStocks": len(revenue),
                     "perStock": per_stock_progress(),
                     "shortDays": len([d for d in ctx.get("short_days", set()) if d >= bt_days[0]]),
                     "marginDays": len([d for d in margin_days if d >= bt_days[0]]), "daytradeDays": len([d for d in daytrade_days if d >= bt_days[0]]),
                     "indexDays": {k: len([x for x in v if x[0] >= bt_days[0]]) for k, v in index.items()}},
        "computeSeconds": round(time.monotonic() - started, 1),
    }


def _input_key() -> str:
    days = _trade_dates(1)
    with get_connection() as connection:
        _schema(connection)
        _fundamentals_schema(connection)
        inst = connection.execute("SELECT MAX(at) AS d, COUNT(*) AS n FROM model_fetch_log WHERE kind <> 'meta' AND rows > 0").fetchone()
        rev = connection.execute("SELECT COUNT(*) AS n FROM model_revenue").fetchone()
        tdcc = connection.execute("SELECT MAX(data_date) AS d FROM tdcc_weekly").fetchone()
        idx = connection.execute("SELECT MAX(trade_date) AS d FROM model_index_daily").fetchone()
        # 官方三大法人表（chips_daily 收的：上市約 16:30、上櫃 16:40 鏡像）——籌碼類模型的「今天」靠它；
        # 2026-12-07 使用者：法人已經 12/07 了、選股模型還停在 12/04 ←收盤後算第一次時法人還沒進來，進來了這把鑰匙卻沒變、不會重算
        try:
            off_d = connection.execute("SELECT MAX(trade_date) AS d FROM institutional_daily").fetchone()["d"]
            off_n = connection.execute("SELECT COUNT(*) AS n FROM institutional_daily WHERE trade_date = ?", (off_d,)).fetchone()["n"] if off_d else 0
            official = f"{off_d}:{off_n}" if off_d else ""   # 表是空的跟還沒建一樣（不然第一次建表就會讓鑰匙變、白算一次）
        except Exception:  # noqa: BLE001   # 表還沒建（新資料庫）
            official = ""
    # 每日名單（pick_lists）的大盤燈號要今天的加權收盤，資金水位（fund_umbrella）那份通常比 FinMind 這份早有：它一進來就要重算（2026-12-04）
    try:
        from fund_umbrella import latest_index_date

        fresh_index = latest_index_date()
    except Exception:  # noqa: BLE001
        fresh_index = ""
    return "|".join(str(x) for x in (days[0] if days else "", inst["d"], inst["n"], rev["n"], tdcc["d"], idx["d"], fresh_index, official))


def _pick_lists_key(input_key: str) -> str:
    """每日名單（pick_lists）什麼時候要重算。選股模型那把鑰匙（input_key）變了要重算，另外再看兩樣它沒在看的（2026-12-04 複查）：
    一、官方融資融券表最新一天進來幾筆了——上市晚上 9 點多、上櫃約 10 點才公布，收盤後第一次算名單時還沒有，
        到了要重算，做空名單的「券資比 30% 以下」才篩得到；
    二、最新一天的日K 進來幾檔了——有晚到的要補進去算。"""
    from margin_balance import _schema as margin_schema

    days = _trade_dates(1)
    with get_connection() as connection:
        margin_schema(connection)
        bars = connection.execute("SELECT COUNT(*) AS n FROM bars_1d WHERE bar_time >= ? AND bar_time < ? || 'z'", (days[0], days[0])).fetchone()["n"] if days else 0
        margin = connection.execute(
            "SELECT MAX(trade_date) AS d, COUNT(*) AS n FROM margin_daily WHERE trade_date = (SELECT MAX(trade_date) FROM margin_daily)").fetchone()
    return "|".join(str(x) for x in (input_key, bars, margin["d"], margin["n"]))


def _pick_lists_due(lists_key: str) -> bool:
    """這份資料的每日名單還要不要算：算成功過就不用；失敗過的再試，同一份資料最多試 PICK_LISTS_MAX_TRIES 次。"""
    if lists_key == _state.get("pickListsKey"):
        return False
    return not (_state.get("pickListsFailedKey") == lists_key and int(_state.get("pickListsTries") or 0) >= PICK_LISTS_MAX_TRIES)


def cached(key: str = "latest") -> dict[str, Any] | None:
    initialize_database()
    with get_connection() as connection:
        _schema(connection)
        row = connection.execute("SELECT payload FROM stock_models_cache WHERE key = ?", (key,)).fetchone()
    return json.loads(row["payload"]) if row else None


def _own_day(payload: dict[str, Any]) -> dict[str, Any]:
    """一份算好的結果裡「最新那天」選到的，整理成 past 那種格式。"""
    mrl = payload.get("mrl") or {}
    return {"date": payload.get("asOf"), "models": {m["key"]: m["picks"] for m in payload.get("models") or [] if m.get("picks")},
            "mrl": {k: [{x: r.get(x) for x in ("code", "name", "close", "pct")} for r in mrl.get(k) or []] for k in ("bull", "bear", "exitLong", "exitShort")}}


def day_picks(day: str | None = None) -> dict[str, Any] | None:
    """網站問的那份。day 沒給＝最新那天（past 拿掉，不讓平常的回應變大）；有給＝前一、兩個交易日每個模型選到的股票
    （2026-12-23 使用者：選股頁切「前一天」時，選股模型也要是那一天的）。不是那幾天、還沒算過＝status none，不拿別天的充數。"""
    payload = cached()
    if payload is None:
        return None
    past = payload.pop("past", None) or []
    if day is None:
        return payload
    return next(({"status": "ok", **p} for p in [_own_day(payload), *past] if p["date"] == day), {"status": "none", "date": day, "asOf": payload.get("asOf")})


def _save_cache(key: str, input_key: str, payload: dict[str, Any], connection: Any = None) -> None:
    """connection 有給＝接在那一筆交易後面寫、由呼叫的人送出（每日名單：紀錄和這包資料要一起成功）。
    那種用法不能在這裡跑 _schema()：executescript 會先把還沒送出的交易送出去，表要呼叫的人事先建好。"""
    row = (key, input_key, json.dumps(payload, ensure_ascii=False), _now().isoformat(timespec="seconds"))
    sql = "INSERT OR REPLACE INTO stock_models_cache (key, input_key, payload, at) VALUES (?, ?, ?, ?)"
    if connection is not None:
        connection.execute(sql, row)
        return
    with get_connection() as own:
        _schema(own)
        own.execute(sql, row)


def _run_tuning(ctx: dict[str, Any], input_key: str) -> None:
    """只看籌碼那五個模型的調整比較（stock_models_tuning）。出錯不影響主要的模型結果。"""
    from stock_models_tuning import compute_tuning

    try:
        tuning = compute_tuning(ctx)
        if tuning.get("status") == "ok":
            _save_cache("tuning", input_key, tuning)
        _state["tuningError"] = None
        _state["tuningSeconds"] = tuning.get("computeSeconds")
    except Exception as exc:  # noqa: BLE001
        logger.exception("選股模型調整比較失敗")
        _state["tuningError"] = f"{type(exc).__name__}: {exc}"[:300]


def _run_pick_lists(ctx: dict[str, Any], lists_key: str) -> None:
    """每日名單（pick_lists：做多／做空各最多 5 檔；2026-12-04 使用者）。用同一份日K 接著算；出錯不影響主要的模型結果。
    「等加權指數」的結果也照存：收盤後、指數還沒進來那段時間，網站要顯示「還在等」，不能繼續掛著昨天的名單。
    名單寫進實盤紀錄、整包資料存給網站是同一筆交易：其中一步失敗就整筆退回，不會紀錄換了、網站還掛著舊名單（2026-12-04 複查）。
    成功才記下這把鑰匙（pickListsKey）；失敗的下一輪再試（_pick_lists_due）。"""
    try:
        import pick_lists

        with get_connection() as connection:
            _schema(connection)                        # 先把表建好：它用 executescript，會把交易先送出去，所以要在名單開始寫之前跑
            payload = pick_lists.build(ctx, connection=connection)
            if payload.get("status") in ("ok", "pending"):
                _save_cache("pickLists", lists_key, payload, connection)
        _state["pickListsError"] = None
        _state["pickListsSeconds"] = payload.get("computeSeconds")
        _state["pickListsKey"], _state["pickListsFailedKey"], _state["pickListsTries"] = lists_key, None, 0
    except Exception as exc:  # noqa: BLE001
        logger.exception("每日名單計算失敗")
        _state["pickListsError"] = f"{type(exc).__name__}: {exc}"[:300]
        tries = int(_state.get("pickListsTries") or 0) + 1 if _state.get("pickListsFailedKey") == lists_key else 1
        _state["pickListsFailedKey"], _state["pickListsTries"] = lists_key, tries


def run_once(*, force: bool = False) -> dict[str, Any]:
    with _lock:
        if _state["running"]:
            return {"status": "busy"}
        _state["running"] = True
    try:
        days = _trade_dates(BACKTEST_DAYS + 5)
        _state["backfill"] = backfill(days)
        key = _input_key()
        lists_key = _pick_lists_key(key)
        models_due = force or key != _state.get("computedKey") or not cached()
        # 每日名單有自己的鑰匙：選股模型的資料沒變，它也可能要重算（融資融券晚上才到、上一輪算失敗）
        if not models_due and not _pick_lists_due(lists_key):
            return {"status": "unchanged", "key": key}
        ctx = prepare_inputs()
        status = ctx.get("status")
        if models_due:
            payload = compute(ctx=ctx)
            status = payload.get("status")
            if status == "ok":
                _save_cache("latest", key, payload)
                _state["computedKey"] = key
                _state["computeSeconds"] = payload.get("computeSeconds")
                _run_tuning(ctx, key)
        if status == "ok" and (force or _pick_lists_due(lists_key)):
            _run_pick_lists(ctx, lists_key)
        _state["lastError"] = None
        return {"status": status, "key": key}
    except Exception as exc:  # noqa: BLE001
        logger.exception("選股模型計算失敗")
        _state["lastError"] = f"{type(exc).__name__}: {exc}"[:300]
        return {"status": "error", "error": _state["lastError"]}
    finally:
        _state["running"] = False
        _state["lastRunAt"] = _now().isoformat(timespec="seconds")


def status() -> dict[str, Any]:
    return {"status": "ok", **{k: v for k, v in _state.items()}}


def start_stock_models_collector() -> None:
    global _started
    if _started or os.getenv("HANSTOCK_STOCK_MODELS_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return
    _started = True

    def loop() -> None:
        time.sleep(max(0, int(os.getenv("HANSTOCK_STOCK_MODELS_STARTUP_DELAY", "180"))))
        while True:
            hm = _now().strftime("%H:%M")
            if not ("08:30" <= hm <= "13:40"):   # 盤中不算，不跟即時行情搶資源
                run_once()
            time.sleep(POLL_SECONDS)

    threading.Thread(target=loop, name="stock-models", daemon=True).start()
