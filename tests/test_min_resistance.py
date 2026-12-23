"""最小阻力線（min_resistance.py）：演算法行為、跟前端 JS 版共用的測試向量、選股模型的進出場回測。"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import min_resistance as mr
import stock_models as sm

FIXTURE = Path(__file__).parent / "fixtures" / "mrl_cases.json"


def _ohlc(closes, spread=0.01):
    o = [c for c in closes]
    h = [c * (1 + spread) for c in closes]
    l = [c * (1 - spread) for c in closes]
    return o, h, l, list(closes)


_PULLBACK = (3, 5, 6.5, 5, 4, 6, 5, 4.5, 3.5, 4, 5, 4.2, 3.8, 3.5)   # 整理段離頂（底）多遠：最深 6.5，大約 2 個多 ATR


_KEY_STOP = {"stopDays": 0}   # 分K 用的停損（關鍵點 ∓ stopBuf 個 ATR、看收盤）；日線預設是 15 天最低／最高點


def _trend_then_breakout():
    """110 根慢慢往上（均線向上、價格在線上）、整理一段（形成波段高點）、再突破。"""
    closes = [100 + i * 0.4 for i in range(110)]
    top = closes[-1]
    closes += [top - x for x in _PULLBACK]   # 回檔 ≥ 2 個 ATR：之字波段才會確認前面那個高點
    closes += [top + 3.0, top + 4.0, top + 5.0]   # 收盤突破前面的波段高點
    return closes


def test_matches_shared_fixture():
    """跟前端 JS 版共用的測試向量：結果要完全一樣（前端用 scripts/mrl_parity_check.js 對同一份檔案）。"""
    fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for c in fx["cases"]:
        r = mr.analyze(c["open"], c["high"], c["low"], c["close"], c["tf"])
        e = c["expect"]
        assert [list(x) for x in r["events"]] == e["events"], c["name"]
        assert r["state"] == e["state"] and r["pos"] == e["pos"] and r["dir"] == e["dir"], c["name"]
        assert r["keyUp"] == e["keyUp"] and r["keyDn"] == e["keyDn"] and r["stop"] == e["stop"] and r["stopAt"] == e["stopAt"], c["name"]
        assert [r["ema"][i] for i in range(0, len(c["close"]), 10)] == e["emaEvery10"], c["name"]


def test_not_enough_bars_means_no_state():
    o, h, l, c = _ohlc([100.0] * 50)
    r = mr.analyze(o, h, l, c)
    assert set(r["state"]) == {"na"} and r["events"] == []
    assert mr.status_text(r) == "資料不足（要 100 根以上）"


def test_flat_market_does_nothing():
    closes = [100 + (1 if i % 2 else -1) * 0.3 for i in range(300)]
    r = mr.analyze(*_ohlc(closes))
    assert r["events"] == []
    assert {s for s in r["state"][110:]} <= {"flat", "wait"}


def test_long_entry_on_breakout_close_and_exit_under_the_average():
    closes = _trend_then_breakout()
    r = mr.analyze(*_ohlc(closes))
    kinds = [k for _, k in r["events"]]
    assert kinds[:1] == ["LE"], r["events"]
    i = r["events"][0][0]
    assert r["state"][i] == "bull" and r["pos"][i] == 1
    # 進場那根：收盤站上「前一根為止」的關鍵點、前一根收盤還在關鍵點下面
    ku = r["keyUp"][i - 1]
    assert closes[i] > ku >= closes[i - 1]
    # 價格一路崩到均線下面很多：出場
    tail = closes + [closes[-1] - 8 * k for k in range(1, 12)]
    r2 = mr.analyze(*_ohlc(tail))
    assert ("LX" in [k for _, k in r2["events"]]) and r2["pos"][-1] == 0


def test_short_entry_mirrors_long():
    closes = [200 - i * 0.4 for i in range(110)]
    bottom = closes[-1]
    closes += [bottom + x for x in _PULLBACK]
    closes += [bottom - 3.0, bottom - 4.0, bottom - 5.0]
    r = mr.analyze(*_ohlc(closes))
    assert [k for _, k in r["events"]][:1] == ["SE"], r["events"]
    q = mr.three_questions(r, closes)
    assert q["side"] == "short" and q["q1"] is True and q["q2"] is True


def test_entry_uses_key_level_known_before_the_bar():
    """關鍵點只用「前一根為止」已經確認的波段點：突破當天自己的高點不能拿來當關鍵點。"""
    closes = _trend_then_breakout()
    r = mr.analyze(*_ohlc(closes))
    i = r["events"][0][0]
    assert r["keyUp"][i - 1] is not None and r["keyUp"][i - 1] < closes[i]


def _series_from(closes, opens=None, vols=None):
    n = len(closes)
    d, days = date(2025, 1, 6), []
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    o = opens or list(closes)
    # 量：平常 5000 張，收盤比前一根跌超過 1.5% 的放量 3 倍（日線空單要「跌破那根量 ≥ 均量 2 倍」，2026-12-07）
    vol = [15000.0 if i and closes[i] < closes[i - 1] * 0.985 else 5000.0 for i in range(n)] if vols is None else vols
    bars = [(days[i], o[i], closes[i] * 1.01, closes[i] * 0.99, closes[i], vol[i]) for i in range(n)]
    return sm.StockSeries("9999", bars, {}, set(days), [], {})


def test_model_signal_and_backtest_trade():
    closes = _trend_then_breakout() + [_trend_then_breakout()[-1] + 6 + k for k in range(5)] + [_trend_then_breakout()[-1] - 20 - 3 * k for k in range(12)]
    s = _series_from(closes)
    cond = sm.CONDITIONS["mrlLong"]
    sigs = sm.signals_for(s, cond, 1)
    assert len(sigs) == 1
    i, why = sigs[0]
    assert why["mrl"] == "long" and why["key"] and why["outAt"] < why["ema"] + 1e-9
    trades = sm.SIMULATORS["mrlLong"](s, sigs)
    assert len(trades) == 1
    t = trades[0]
    assert t["entryIdx"] == i + 1 and not t["open"] and t["reason"] == "mrlExit" and t["exitIdx"] > t["entryIdx"]
    assert t["ret"] == round((s.close[t["exitIdx"]] / t["entry"] - 1) * 100 - sm.COST_PCT, 2)


def test_short_trade_return_formula():
    closes, bottom = _short_breakdown()
    s = _series_from(closes + [bottom - 7, bottom - 9, bottom - 11, bottom - 13, bottom + 5, bottom + 15, bottom + 25, bottom + 35])
    sigs = sm.signals_for(s, sm.CONDITIONS["mrlShort"], 1)
    trades = sm.SIMULATORS["mrlShort"](s, sigs)
    assert trades and trades[0]["side"] == "short"
    t = trades[0]
    # 空單：賺跌，報酬＝(1 − 出場價 ÷ 進場價) − 成本；出場價 > 進場價（均線太慢才出場）就是賠
    assert t["ret"] == round((1 - t["exit"] / t["entry"]) * 100 - sm.COST_PCT, 2)
    assert t["entryIdx"] > 0 and t["exitIdx"] >= t["entryIdx"]


def test_snapshot_lists_only_liquid_stocks_in_trend_states():
    closes = _trend_then_breakout()
    s = _series_from(closes)
    snap = sm.mrl_snapshot({"9999": s}, {"9999": "測試"}, s.dates[-1])
    assert snap["asOf"] == s.dates[-1] and "liveCols" in snap
    assert snap["counts"]["longPos"] == 1
    assert "9999" in snap["live"] and snap["live"]["9999"][0] == 1


def test_past_day_lists_equal_a_snapshot_taken_on_that_day():
    """選股頁切「前一天」：每一天的四張名單，都要跟資料只到那一天時的總覽一樣（不能偷看後面的）。"""
    base = _trend_then_breakout()
    closes = base + [base[-1] + 6 + k for k in range(5)] + [base[-1] - 20 - 3 * k for k in range(12)]
    s = _series_from(closes)
    seen = set()
    for n in range(len(closes) - 40, len(closes) + 1):
        cut = _series_from(closes[:n])
        snap = sm.mrl_snapshot({"9999": cut}, {"9999": "測試"}, cut.dates[-1])
        past = sm.mrl_day_lists({"9999": s}, {"9999": "測試"}, cut.dates[-1])
        for k in ("bull", "bear", "exitLong", "exitShort"):
            assert past[k] == [{x: r[x] for x in ("code", "name", "close", "pct")} for r in snap[k]], (n, k)
            seen |= {k} if past[k] else set()
    assert len(seen) >= 2, seen
    assert not any(sm.mrl_day_lists({"9999": s}, {}, "2000-01-01").values())


def test_week_review_lists_the_four_signal_kinds_with_their_outcomes():
    """上週回顧：進場／出場各自帶「這一筆交易的報酬」和「訊號後往對的方向走了幾 %」。"""
    base = _trend_then_breakout()
    closes = base + [base[-1] + 6 + k for k in range(5)] + [base[-1] - 20 - 3 * k for k in range(12)]
    s = _series_from(closes)
    r = sm._mrl(s)
    assert [k for _, k in r["events"]][:2] == ["LE", "LX"], r["events"]
    i_le, i_lx = r["events"][0][0], r["events"][1][0]
    wk = sm.mrl_week_review({"9999": s}, {"9999": "測試"}, s.dates[-1], s.dates, span=len(s.dates) - i_le + 1)   # 「上週」放寬到從進場前一天起，才看得到進場
    le = wk["kinds"]["LE"]["rows"][0]
    assert le["date"] == s.dates[i_le] and le["status"] == "exited" and le["exitDate"] == s.dates[i_lx]
    assert le["entry"] == round(s.open[i_le + 1], 2) and le["ret"] == round((s.close[i_lx] / s.open[i_le + 1] - 1) * 100 - sm.COST_PCT, 2)
    lx = wk["kinds"]["LX"]["rows"][0]
    assert lx["date"] == s.dates[i_lx] and lx["ret"] == le["ret"] and lx["why"] in ("break", "flat", "stop")
    assert lx["fwd"] == round(-(s.close[-1] / s.close[i_lx] - 1) * 100, 2)   # 多單出場後又跌＝出場是對的（fwd 為正）
    assert wk["kinds"]["LE"]["tradeN"] == 1 and wk["kinds"]["LX"]["tradeN"] == 1
    assert wk["kinds"]["SE"]["n"] == 0 and wk["kinds"]["SX"]["n"] == 0
    # 只看最近 5 天：進場在更早，不列
    recent = sm.mrl_week_review({"9999": s}, {"9999": "測試"}, s.dates[-1], s.dates)
    assert recent["days"] == s.dates[-5:] and recent["kinds"]["LE"]["n"] == 0


def test_week_review_signal_on_the_last_day_is_pending():
    base = _trend_then_breakout()
    s = _series_from(base[:125])   # 最後一根就是突破那根
    assert sm._mrl(s)["events"][-1][0] == len(s.dates) - 1
    wk = sm.mrl_week_review({"9999": s}, {"9999": "測試"}, s.dates[-1], s.dates)
    row = wk["kinds"]["LE"]["rows"][0]
    assert row["status"] == "pending" and row["ret"] is None and row["fwd"] is None


def _short_breakdown():
    closes = [200 - i * 0.4 for i in range(110)]
    bottom = closes[-1]
    closes += [bottom + x for x in _PULLBACK]
    closes += [bottom - 3.0, bottom - 4.0, bottom - 5.0]
    return closes, bottom


def test_short_stop_covers_when_close_returns_above_the_broken_key_level():
    """空單停損改近（2026-12-06 使用者）：跌破關鍵點進場後，收盤又站回那個關鍵點再多 0.75 個 ATR＝假跌破，馬上回補，不等遠處的均線。"""
    closes, bottom = _short_breakdown()
    base = mr.analyze(*_ohlc(closes), params=_KEY_STOP)
    i_se = base["events"][0][0]
    key = base["keyDn"][i_se - 1]
    assert base["events"][0][1] == "SE" and base["stop"][i_se] == key
    assert base["stopAt"][i_se] > key   # 觸發價＝關鍵點 ＋ 0.75 個 ATR
    atr = base["atr"][i_se]
    # 剛站回關鍵點、還沒超過緩衝：不補
    inside = mr.analyze(*_ohlc(closes + [key + 0.1 * atr]), params=_KEY_STOP)
    assert [k for _, k in inside["events"]] == ["SE"] and inside["pos"][-1] == -1
    # 站回關鍵點再多超過緩衝（離均線還很遠）：補
    bounce = closes + [key + 1.5 * atr]
    r = mr.analyze(*_ohlc(bounce), params=_KEY_STOP)
    assert [k for _, k in r["events"]][:2] == ["SE", "SX"] and r["events"][1][0] == len(bounce) - 1
    assert r["stop"][-1] is None and r["stopAt"][-1] is None and r["pos"][-1] == 0
    # 關掉停損：同一串價格要等均線才回補（這裡還沒到，所以還在空單中）
    off = mr.analyze(*_ohlc(bounce), params={**_KEY_STOP, "stopKeyShort": 0})
    assert [k for _, k in off["events"]] == ["SE"] and off["pos"][-1] == -1 and off["stop"][-1] == key
    # 沒站回關鍵點的小反彈不算
    small = mr.analyze(*_ohlc(closes + [key - 1.0]), params=_KEY_STOP)
    assert [k for _, k in small["events"]] == ["SE"] and small["pos"][-1] == -1


def test_week_review_marks_the_stopped_short_cover():
    """日線空單：盤中站上最近 15 天的最高點＝停損回補，出場價＝停損價（不是收盤價）。"""
    closes, bottom = _short_breakdown()
    base = mr.analyze(*_ohlc(closes))
    i_se = base["events"][0][0]
    assert base["events"][0][1] == "SE"
    hi15 = max(c * 1.01 for c in closes[-15:])
    assert abs(base["stopAt"][-1] - hi15) < 1e-9                       # 停損＝最近 15 天（含今天）的最高點
    # 隔天盤中衝過去、收盤又拉回（收在均線下面）：一樣停損，出場價＝停損價
    o, h, l, c = _ohlc(closes)
    o.append(closes[-1]); h.append(hi15 + 1); l.append(closes[-1] * 0.99); c.append(closes[-1])
    r = mr.analyze(o, h, l, c)
    assert r["events"][-1] == (len(c) - 1, "SX") and abs(r["exitPx"][-1] - hi15) < 1e-9
    s = _series_from(c)
    s.high[-1] = h[-1]
    wk = sm.mrl_week_review({"9999": s}, {"9999": "測試"}, s.dates[-1], s.dates)
    row = wk["kinds"]["SX"]["rows"][0]
    entry = s.open[i_se + 1]
    assert row["why"] == "stop" and row["stopAt"] == round(hi15, 2) and row["ret"] == round((1 - hi15 / entry) * 100 - sm.COST_PCT, 2)
    snap = sm.mrl_snapshot({"9999": s}, {"9999": "測試"}, s.dates[-1])
    assert snap["liveCols"][8] == "stop" and snap["liveCols"][9:] == ["emaBack", "above", "below", "watchUp", "watchDn", "volAvg20"]

def test_ema_length_per_timeframe():
    """日線 100 根 EMA；1 分K 25 根、其他分K 20 根（圖上的歷史不夠算 100 根）、週線 20 根、月線 12 根（2026-12-06、12-08 使用者）。"""
    closes = [100 + i * 0.05 for i in range(150)]
    daily = mr.analyze(*_ohlc(closes), tf="daily")
    assert daily["params"]["emaN"] == 100 and daily["ema"][98] is None and daily["ema"][99] is not None
    for tf in ("m5", "m10", "m15", "m30", "m60", "weekly"):
        r = mr.analyze(*_ohlc(closes), tf=tf)
        assert r["params"]["emaN"] == 20 and r["ema"][18] is None and r["ema"][19] is not None, tf
    m1 = mr.analyze(*_ohlc(closes), tf="m1")   # 1 分K 25 根（2026-12-08 使用者）
    assert m1["params"]["emaN"] == 25 and m1["ema"][23] is None and m1["ema"][24] is not None
    assert mr.analyze(*_ohlc(closes), tf="monthly")["params"]["emaN"] == 12
    short = mr.analyze(*_ohlc(closes[:60]), tf="m5")
    assert short["state"][-1] != "na" and mr.status_text(mr.analyze(*_ohlc(closes[:10]), tf="m5")) == "資料不足（要 20 根以上）"
    assert mr.status_text(mr.analyze(*_ohlc(closes[:50]), tf="daily")) == "資料不足（要 100 根以上）"



def test_long_stop_exits_when_close_falls_back_below_the_broken_key_level():
    """做多也有防守停損線（2026-12-06 使用者）：突破關鍵點進場後，收盤又跌回關鍵點再少 0.75 個 ATR＝假突破，馬上出場，不等均線。"""
    closes = _trend_then_breakout()
    base = mr.analyze(*_ohlc(closes), params=_KEY_STOP)
    i_le = base["events"][0][0]
    key = base["keyUp"][i_le - 1]
    assert base["events"][0][1] == "LE" and base["stop"][i_le] == key and base["stopAt"][i_le] < key   # 觸發價＝關鍵點 − 0.75 個 ATR
    atr = base["atr"][i_le]
    # 還沒跌破緩衝：不出場
    inside = mr.analyze(*_ohlc(closes + [key - 0.1 * atr]), params=_KEY_STOP)
    assert [k for _, k in inside["events"]] == ["LE"] and inside["pos"][-1] == 1
    # 跌回關鍵點再少超過緩衝（離均線還很遠）：出場
    broken = closes + [key - 1.5 * atr]
    r = mr.analyze(*_ohlc(broken), params=_KEY_STOP)
    assert [k for _, k in r["events"]][:2] == ["LE", "LX"] and r["events"][1][0] == len(broken) - 1 and r["stop"][-1] is None
    # 關掉多單停損：同一串價格要等均線才出場（這裡還沒到）
    off = mr.analyze(*_ohlc(broken), params={**_KEY_STOP, "stopKeyLong": 0})
    assert [k for _, k in off["events"]] == ["LE"] and off["pos"][-1] == 1


def test_key_level_is_the_nearest_swing_level_to_the_close():
    """關鍵點改取「現價上方最近的波段高點／下方最近的波段低點」（2026-12-06 使用者：轉多頭後還要等到最高的波段點，已經漲一大段了）。"""
    top = 100 + 0.4 * 109
    closes = [100 + 0.4 * i for i in range(110)] + [top + x for x in (1, 2, 3, 4, 5, 6, 5, 4, 3, 2, 1, 2, 3, 4, 3.2, 2.5, 2, 1.5, 1, 1.5, 2)]
    near = mr.analyze(*_ohlc(closes, 0.002))
    far = mr.analyze(*_ohlc(closes, 0.002), params={"keyNear": 0})
    i = len(closes) - 1
    assert near["keyUp"][i] is not None and near["keyUp"][i] > closes[i]                      # 現價上方
    assert far["keyUp"][i] is not None and far["keyUp"][i] > near["keyUp"][i]                 # 最極端的那個比較遠
    assert near["keyDn"][i] is None or near["keyDn"][i] < closes[i]                           # 現價下方
    # 三問濾網：已經持有就算「已經收盤突破過關鍵點」
    long_case = _trend_then_breakout()
    r = mr.analyze(*_ohlc(long_case))
    q = mr.three_questions(r, long_case)
    assert r["pos"][-1] == 1 and q["side"] == "long" and q["q2"] is True


def test_stop_trails_up_to_the_nearest_swing_low_while_holding_a_long():
    """持有中停損跟著最近的波段低點往上走、不會往回退（2026-12-06 使用者：日線停損離現價太遠）。"""
    base = _trend_then_breakout()
    closes = list(base)
    for _ in range(6):   # 突破之後一路往上、中間回檔：每一輪漲 6 根、跌 6 根（回檔 ≥ 2 個 ATR 才算一波；每次回檔的最低點都比前一次高）
        closes += [closes[-1] + 3 * k for k in range(1, 7)]
        closes += [closes[-1] - 1.5 * k for k in range(1, 7)]
    on = mr.analyze(*_ohlc(closes), params=_KEY_STOP)
    off = mr.analyze(*_ohlc(closes), params={**_KEY_STOP, "trail": 0})
    i_le = on["events"][0][0]
    assert on["events"][0][1] == "LE" and on["stop"][i_le] == off["stop"][i_le]
    held = [i for i in range(i_le, len(closes)) if on["pos"][i] == 1 and off["pos"][i] == 1]
    assert held and max(on["stop"][i] for i in held) > off["stop"][held[0]]         # 有往上跟
    stops = [on["stop"][i] for i in held]
    assert all(b >= a for a, b in zip(stops, stops[1:]))                            # 只往上、不退
    assert all(on["stop"][i] < closes[i] for i in held)                             # 一直在現價下面
    assert all(off["stop"][i] == off["stop"][held[0]] for i in held)                # 關掉就固定在進場時


def test_swing_point_needs_a_two_atr_reversal():
    """波段點改成之字波段（2026-12-06 回測挑出來的）：從高點回落不到 2 個 ATR 的小抖動不算一波，關鍵點不會被它取代。"""
    closes = [100 + i * 0.4 for i in range(110)]
    top = closes[-1]
    closes += [top - 0.5, top - 1.0, top - 0.8, top - 0.6, top - 1.0, top - 0.7]   # 只回 1 塊左右（ATR 大約 3）
    zz = mr.analyze(*_ohlc(closes), params={"keyGap": 0, "upFallback": 0})
    pivot = mr.analyze(*_ohlc(closes), params={"swing": "pivot", "keyGap": 0, "upFallback": 0})
    assert zz["params"]["swing"] == "zz" and zz["params"]["zzATR"] == 2.0
    assert pivot["keyUp"][-1] is not None and abs(pivot["keyUp"][-1] - top * 1.01) < 1e-9   # 舊算法：左右 5 根就算波段高點
    assert zz["keyUp"][-1] is None                                                           # 新算法：回不到 2 個 ATR，不算
    # 回落超過 2 個 ATR：這個高點就確認了
    deep = mr.analyze(*_ohlc(closes + [top - 5, top - 7]), params={"keyGap": 0, "upFallback": 0})
    assert deep["keyUp"][-1] is not None and abs(deep["keyUp"][-1] - top * 1.01) < 1e-9


def test_key_level_keeps_at_least_one_atr_away_from_the_close():
    """關鍵點至少離收盤 1 個 ATR（2026-12-06 使用者：2355 5 分K 的關鍵點貼著現價、不合理）：太近的跳過。"""
    base = _trend_then_breakout()[:124]   # 整理段、還沒突破
    r = mr.analyze(*_ohlc(base))
    key, atr = r["keyUp"][-1], r["atr"][-1]
    assert key is not None and key - base[-1] >= atr
    near = base + [key - 0.5 * atr]   # 收盤靠到關鍵點下面半個 ATR
    on = mr.analyze(*_ohlc(near), params={"upFallback": 0})
    off = mr.analyze(*_ohlc(near), params={"keyGap": 0, "upFallback": 0})
    assert off["keyUp"][-1] == key and on["keyUp"][-1] is None


def test_new_high_uses_the_prior_high_as_the_breakout_level():
    """創新高（上方沒有波段高點）：用往回看範圍內的最高價（前高）當突破價，收盤站上就做多（2026-12-06 使用者：空手時上下都要有價位）；
    創新低不補（不追空，回測追空反而賠）。"""
    closes = [100 + i * 0.4 for i in range(110)]
    top = closes[-1]
    closes += [top - 0.5, top - 1.0, top - 0.8, top - 0.6, top - 1.0, top - 0.7]   # 小整理：回不到 2 個 ATR，沒有波段高點
    r = mr.analyze(*_ohlc(closes))
    lb = mr.key_lookback("daily")
    assert r["params"]["upFallback"] == 1
    assert r["keyUp"][-1] == max(c * 1.01 for c in closes[-lb:])                   # 前高
    brk = closes + [top + 3]
    on = mr.analyze(*_ohlc(brk))
    off = mr.analyze(*_ohlc(brk), params={"upFallback": 0})
    assert on["events"] and on["events"][-1] == (len(brk) - 1, "LE")              # 收盤站上前高＝再創新高 → 做多
    assert not any(k == "LE" for _, k in off["events"])
    # 創新低：下方沒有波段低點就是沒有，不拿前低當跌破價
    down = [200 - i * 0.4 for i in range(110)]
    d = mr.analyze(*_ohlc(down))
    assert d["keyDn"][-1] is None and d["state"][-1] == "bear"


def test_daily_stop_is_the_15_day_low_hit_intraday():
    """日線停損改成最近 15 天（含當天）的最低點（2026-12-06 使用者＋回測）：隔天盤中跌破就出場，出場價＝停損價；開盤就跳空跌破＝開盤價。分K 不變。"""
    closes = _trend_then_breakout()
    base = mr.analyze(*_ohlc(closes))
    i_le = base["events"][0][0]
    assert base["events"][0][1] == "LE" and base["params"]["stopDays"] == 15
    lo15 = min(c * 0.99 for c in closes[-15:])
    assert abs(base["stopAt"][-1] - lo15) < 1e-9 and base["pos"][-1] == 1
    o, h, l, c = _ohlc(closes)
    # 盤中跌破、收盤拉回：出場價＝停損價
    r = mr.analyze(o + [closes[-1]], h + [closes[-1] * 1.01], l + [lo15 - 1], c + [closes[-1]])
    assert r["events"][-1] == (len(c), "LX") and abs(r["exitPx"][-1] - lo15) < 1e-9
    # 開盤就跳空跌破：出場價＝開盤價
    g = mr.analyze(o + [lo15 - 2], h + [lo15 - 1], l + [lo15 - 3], c + [lo15 - 1.5])
    assert g["events"][-1] == (len(c), "LX") and g["exitPx"][-1] == lo15 - 2
    # 沒破：照抱
    k = mr.analyze(o + [closes[-1]], h + [closes[-1] * 1.01], l + [lo15 + 0.1], c + [closes[-1]])
    assert k["pos"][-1] == 1 and k["exitPx"][-1] is None
    # 選股模型回測：出場價用停損價
    s = _series_from(c + [closes[-1]])
    s.low[-1] = lo15 - 1
    sigs = sm.signals_for(s, sm.CONDITIONS["mrlLong"], 1)
    t = sm.SIMULATORS["mrlLong"](s, sigs)[0]
    assert t["exitIdx"] == len(c) and t["exit"] == round(lo15, 2) and t["ret"] == round((lo15 / t["entry"] - 1) * 100 - sm.COST_PCT, 2)
    # 5 分K 不變：還是關鍵點停損
    assert mr.analyze(*_ohlc(closes), tf="m5")["params"]["stopDays"] == 0


def test_position_size_is_smaller_when_the_stop_is_far():
    """建議買平常的幾成＝1 成 ÷ 停損距離（最多 10 成）：停損越遠買越少，被停損時大約只賠平常一筆的 1 成（2026-12-06 使用者）。"""
    assert mr.size_tenths(73.6, 48.3, True) == (3, 34.4)      # 敬鵬：要跌 34.4% 才碰到停損 → 只買 3 成
    assert mr.size_tenths(100, 92, True) == (10, 8.0)         # 停損近（跌 8%）→ 照平常的量
    assert mr.size_tenths(223, 238, False) == (10, 6.7)       # 空單：要漲 6.7% 才碰到
    assert mr.size_tenths(100, 75, False)[0] == 10 and mr.size_tenths(100, 160, False)[0] == 2
    assert mr.size_tenths(None, 10)[0] == 10


def test_snapshot_gives_what_the_page_needs_to_spot_a_daily_trend_flip_intraday():
    """日線趨勢剛翻轉的盤中提醒（2026-12-06 使用者）：live 多給 4 根前的 EMA、到昨天為止連續收在均線上／下幾根，前端拿即時價算今天收盤會不會翻成偏多／偏空。"""
    closes = _trend_then_breakout()
    s = _series_from(closes)
    snap = sm.mrl_snapshot({"9999": s}, {"9999": "測試"}, s.dates[-1])
    row = dict(zip(snap["liveCols"], snap["live"]["9999"]))
    r = mr.analyze(s.open, s.high, s.low, s.close)
    i = len(closes) - 1
    assert row["emaBack"] == round(r["ema"][i - mr.SLOPE_N + 1], 3)
    # 今天收盤＝昨收的話，用這些欄位算出來的斜率要跟演算法算明天那一根一樣
    alpha = 2 / (mr.EMA_N + 1)
    ema_t = r["ema"][i] + alpha * (closes[i] - r["ema"][i])
    r2 = mr.analyze(s.open + [closes[i]], s.high + [closes[i]], s.low + [closes[i]], s.close + [closes[i]])
    assert abs((ema_t - r["ema"][i - mr.SLOPE_N + 1]) - (r2["ema"][i + 1] - r2["ema"][i + 1 - mr.SLOPE_N])) < 1e-9
    k = 0
    while r["ema"][i - k] is not None and closes[i - k] > r["ema"][i - k]:
        k += 1
    assert row["above"] == k and row["below"] == 0


def test_watch_line_stays_put_when_the_key_jumps_away():
    """提醒線（2026-12-07 使用者，台指期夜盤）：關鍵點規定離收盤至少 1 個 ATR，價格靠近就跳到更遠的波段點；
    提醒線要留在原來那條，等收盤穿過才換 → 碰到（HU）、突破（KU）、12 根內又收回去（FU）都要抓到。進出場（keyUp／events）不受影響。"""
    n = 8
    res = {"keyUp": [39300, 39300, 39845, 39845, 39845, 39845, 39845, 39845], "keyDn": [None] * n, "pos": [0] * n, "events": []}
    closes = [39200, 39249, 39274, 39299, 39386, 39329, 39289, 39236]
    highs = [39230, 39273, 39288, 39338, 39391, 39387, 39315, 39300]
    lows = [c - 50 for c in closes]
    w = mr.watch(res, highs, lows, closes)
    assert w["up"][:4] == [39300, 39300, 39300, 39300]       # 關鍵點跳到 39845，提醒線還是 39300
    assert w["up"][4] == 39845                                # 收盤站上 39300 之後才換
    assert w["ev"][3] == ("HU", 39300)                        # 影線碰到、收盤沒站上
    assert w["ev"][4] == ("KU", 39300)                        # 收盤突破
    assert w["ev"][6] == ("FU", 39300)                        # 又跌回 39300 下面＝假突破
    assert w["ev"][7] is None
    assert res["keyUp"][3] == 39845                           # 進場用的關鍵點沒變


def test_watch_takes_a_nearer_new_key_and_reports_entries_as_entries():
    n = 4
    res = {"keyUp": [110.0, 105.0, 105.0, 105.0], "keyDn": [90.0, 90.0, 92.0, 92.0], "pos": [0, 0, 0, 1], "events": [(3, "LE")]}
    closes, highs, lows = [100.0, 101.0, 101.0, 106.0], [101.0, 102.0, 102.0, 106.5], [99.0, 100.0, 100.0, 104.0]
    w = mr.watch(res, highs, lows, closes)
    assert w["up"][1] == 105.0 and w["dn"][2] == 92.0         # 出現更近的新關鍵點就換過去
    assert w["ev"][3] == ("LE", 105.0)


def test_daily_short_needs_double_volume_on_the_breakdown_bar():
    """2026-12-07 回測：日線空單要「跌破那根的量 ≥ 前 20 根平均量 2 倍」才進場；量不夠只是跌破（先注意），做多不看量。"""
    closes, _bottom = _short_breakdown()
    o, h, l, c = _ohlc(closes)
    i_se = mr.analyze(o, h, l, c)["events"][0][0]                       # 不給量：照舊
    flat = [5000.0] * len(c)
    assert not any(k == "SE" for _, k in mr.analyze(o, h, l, c, "daily", volumes=flat)["events"])   # 量平平：不進場
    spike = list(flat); spike[i_se] = 10000.0
    assert (i_se, "SE") in mr.analyze(o, h, l, c, "daily", volumes=spike)["events"]                 # 剛好 2 倍：進場
    assert (i_se, "SE") in mr.analyze(o, h, l, c, "m5", volumes=flat)["events"]                     # 分K 不加這條
    assert mr.vol_ratio(spike, i_se) == 2.0 and mr.vol_ratio(spike, 5) is None and mr.vol_ratio([0.0] * 30, 25) is None


def test_watch_close_equal_to_the_line_counts_as_a_break():
    """2026-12-08 使用者（台灣大 12/07 收 125.5＝提醒線 125.5）：收盤剛好等於提醒線也算站上／跌破。"""
    res = {"keyUp": [125.5, 130.5, 130.5], "keyDn": [118.0, 118.0, 118.0], "pos": [0, 0, 0], "events": []}
    w = mr.watch(res, [124.0, 127.0, 126.0], [121.0, 122.0, 121.0], [122.0, 125.5, 124.0])
    assert w["ev"][1] == ("KU", 125.5) and w["up"][1] == 130.5
    assert w["ev"][2] == ("FU", 125.5)
    res2 = {"keyUp": [130.0, 130.0], "keyDn": [118.0, 110.0], "pos": [0, 0], "events": []}
    w2 = mr.watch(res2, [125.0, 121.0], [120.0, 117.5], [122.0, 118.0])
    assert w2["ev"][1] == ("KD", 118.0)


# ------------------------------------------------------------------ 日線站上關鍵點（2026-12-10 使用者：盤後選股再加一個；趨勢還沒偏多、收盤站上上方關鍵點）

def _key_up_series(closes, ev_kind="KU", state="flat", ema=90.0, level=101.0):
    """收盤序列＋假的最小阻力線結果：最後一根是 ev_kind 事件（關鍵點 level），狀態、均線照給的。"""
    s = _series_from(closes)
    n = len(closes)
    s._mrl = {"ema": [ema] * n, "state": [state] * n, "slope": [0.02] * n, "params": mr.PARAMS}
    s._mrlw = {"ev": [None] * (n - 1) + [(ev_kind, level)]}
    return s


def test_key_up_model_is_registered():
    spec = next(m for m in sm.MODELS if m["key"] == "mrlKeyUp")
    assert (spec["side"], spec["cat"], spec["ref"]) == ("long", "trend", 22)
    assert len({m["ref"] for m in sm.MODELS}) == len(sm.MODELS)            # 編號不重複
    assert sm.SIMULATORS["mrlKeyUp"] is sm.simulate_key_up


def test_key_up_signal_needs_ku_event_above_the_average_and_not_bearish():
    closes = [100.0 + (k % 5) * 0.2 for k in range(139)] + [102.0]
    i = len(closes) - 1
    s = _key_up_series(closes)
    why = sm.CONDITIONS["mrlKeyUp"](s, i)
    assert why and why["mrlKey"] == 1 and why["key"] == 101.0 and why["ema"] == 90.0 and why["state"] == "flat"
    assert why["stopAt"] == round(min(s.low[i - 14:i + 1]), 2)             # 停損＝最近 15 天最低點
    assert why["size"] >= 1 and why["stopDist"] is not None
    assert sm.CONDITIONS["mrlKeyUp"](_key_up_series(closes, ev_kind="LE"), i) is None      # 已經偏多又突破：歸「最小阻力線多」
    assert sm.CONDITIONS["mrlKeyUp"](_key_up_series(closes, ev_kind="HU"), i) is None      # 只有影線碰到：不算
    assert sm.CONDITIONS["mrlKeyUp"](_key_up_series(closes, state="bear"), i) is None      # 偏空：不列
    assert sm.CONDITIONS["mrlKeyUp"](_key_up_series(closes, ema=105.0), i) is None         # 收盤還在百日線下：不列
    assert sm.CONDITIONS["mrlKeyUp"](_key_up_series(closes, state="wait"), i) is not None  # 還沒確認（等待）：列
    thin = _series_from(closes, vols=[10.0] * len(closes))
    thin._mrl, thin._mrlw = s._mrl, s._mrlw
    assert sm.CONDITIONS["mrlKeyUp"](thin, i) is None                                      # 量太小：不列


def test_key_up_condition_runs_on_real_analysis_output():
    s = _series_from(_trend_then_breakout())
    sigs = sm.signals_for(s, sm.CONDITIONS["mrlKeyUp"], 1)                 # 真的跑一次演算法＋提醒線，不能出錯
    assert all(why["mrlKey"] == 1 and s.close[i] > why["ema"] for i, why in sigs)
    ev = sm._mrl_watch(s)["ev"]
    assert all(ev[i][0] == "KU" for i, _ in sigs)


def test_key_up_trade_exits_on_the_trailing_15_day_low():
    up = [100.0 + k * 0.5 for k in range(40)]                              # 一路往上：停損跟著往上移
    closes = [100.0] * 30 + up + [up[-1] - 3.0 * k for k in range(1, 9)]   # 最後連跌：跌破最近 15 天最低點
    s = _series_from(closes)
    i = 30                                                                 # 訊號那天（隔天開盤買）
    trades = sm.simulate_key_up(s, [(i, {"mrlKey": 1})])
    assert len(trades) == 1
    t = trades[0]
    assert t["entryIdx"] == i + 1 and t["entry"] == round(s.open[i + 1], 2) and t["side"] == "long"
    assert t["reason"] == "stop" and not t["open"]
    x = t["exitIdx"]
    stop = min(s.low[x - 15:x])
    assert s.low[x] <= stop and t["exit"] == round(min(s.open[x], stop), 2)
    assert all(s.low[j] > min(s.low[max(0, j - 15):j]) for j in range(i + 1, x))   # 之前每天都沒碰到當天的停損
    assert t["ret"] == round((t["exit"] / t["entry"] - 1) * 100 - sm.COST_PCT, 2)
    assert t["exit"] > t["entry"]                                          # 停損往上移過：這筆是賺的（也當停利）


def test_key_up_trade_times_out_after_60_days_and_skips_entries_below_the_stop():
    closes = [100.0] * 30 + [100.0 + k * 0.3 for k in range(80)]           # 一直漲、從來沒碰到停損
    s = _series_from(closes)
    t = sm.simulate_key_up(s, [(30, {"mrlKey": 1})])[0]
    assert t["reason"] == "maxHold" and t["exitIdx"] - t["entryIdx"] + 1 == sm.RSI_MAX_HOLD
    opens = list(closes)
    opens[31] = 90.0                                                       # 隔天開盤就在停損（最近 15 天最低約 99）下面：不買
    assert sm.simulate_key_up(_series_from(closes, opens=opens), [(30, {"mrlKey": 1})]) == []
    opens[31] = 111.0                                                      # 隔天開盤漲停買不到：跳過
    assert sm.simulate_key_up(_series_from(closes, opens=opens), [(30, {"mrlKey": 1})]) == []
