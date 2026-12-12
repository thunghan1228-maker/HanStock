"""翻轉直線（flip_line.py）：跟 K 線圖 chartKitCompute（tdWaveCalc＋kp.flip）逐根一樣、盤中接一根跟整段重算一樣、四種直線的規則。"""
from __future__ import annotations

import json
from pathlib import Path

import flip_line as fl

FIXTURE = Path(__file__).parent / "fixtures" / "flip_line_cases.json"


def _cases():
    fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for c in fx["cases"]:
        bars = [{"ts": d, "open": o, "high": h, "low": lo, "close": cl, "volume": v} for d, o, h, lo, cl, v in c["bars"]]
        yield c, bars


def b(c, h=None, lo=None, o=None, v=1000):
    return {"open": o if o is not None else c, "high": h if h is not None else c, "low": lo if lo is not None else c, "close": c, "volume": v}


FLAT = [b(100, 101, 99) for _ in range(40)]                 # 40 根平盤：副圖不翻色
DROP = [b(95, 99, 94, o=99)]                                 # 第 40 根：最低 94 跌破 55 根最低 99 × 0.995 → 翻空
LOW = [b(95, 96, 94) for _ in range(30)]
UP = [b(104, 105, 95, o=95)]                                 # 第 71 根：最高 105 > 101 × 1.005、收盤 104 > 線 101 × 1.01 → 翻多
HOLD = [b(104, 105, 103) for _ in range(39)]


def kinds(bars):
    return [(i, x["kind"]) for i, x in enumerate(fl.run(bars)) if x["kind"]]


# ------------------------------------------------------------------ 跟 JS 一樣（測試向量由 td.js＝chartKitCompute 原封不動產生）

def test_matches_the_chart_bar_by_bar():
    """前端 tw-groups scripts/flip_line_parity_check.js 對同一份檔案。"""
    n = 0
    for c, bars in _cases():
        r, e = fl.run(bars), c["expect"]
        assert [x["kind"] for x in r] == e["kind"], c["name"]
        assert [x["dir"] for x in r] == e["dir"], c["name"]
        assert [x["line"] for x in r] == e["line"], c["name"]
        assert [x["mainDir"] for x in r] == e["mainDir"], c["name"]
        n += sum(1 for k in e["kind"] if k)
    assert n > 30


def test_fixture_covers_every_kind_and_the_strong_volume_rule():
    names = {c["note"] for c, _ in _cases()}
    assert {"last bar = flipUp", "last bar = firstUp", "last bar = flipDn", "last bar = firstDn", "last bar = firstUpVuStrong"} <= names
    for c, bars in _cases():
        want = c["note"].replace("last bar = ", "").replace("VuStrong", "")
        if want in fl.KINDS:
            assert c["expect"]["kind"][-1] == want, c["name"]
        if "VuStrong" in c["note"]:
            assert bars[-1]["volume"] <= bars[-2]["volume"]                  # 量沒比昨天大，靠「收最高＋量大於前 5 根平均」


def test_intraday_step_equals_the_366_bar_recompute():
    """盤中：365 根走完的狀態接今天一根（peek）＝ JS 拿 366 根整段重算的最後一根。"""
    for c, bars in _cases():
        state, hv, _last = fl.prepare(bars[:-1])
        p = fl.peek(state, hv, bars[-1])
        e = c["expect"]
        assert (p["kind"], p["dir"], p["line"], p["mainDir"]) == (e["kind"][-1], e["dir"][-1], e["line"][-1], e["mainDir"][-1]), c["name"]
        assert p["prevDir"] == e["dir"][-2] and p["prevLine"] == e["line"][-2], c["name"]
        assert p["color"] == fl.color(e["kind"][-1])


def test_every_prefix_steps_like_a_full_pass():
    for c, bars in _cases():
        full = fl.run(bars)
        for k in (21, 60, 150, 300, len(bars) - 1):
            if k >= len(bars):
                continue
            state, hv, _last = fl.prepare(bars[:k])
            if not hv and (bars[k]["volume"] or 0) > 0:
                continue
            p = fl.peek(state, hv, bars[k])
            assert (p["kind"], p["dir"], p["line"], p["mainDir"]) == (full[k]["kind"], full[k]["dir"], full[k]["line"], full[k]["mainDir"]), (c["name"], k)


def test_peek_does_not_change_the_state():
    _c, bars = next(_cases())
    state, hv, _last = fl.prepare(bars[:-1])
    before = (state.i, list(state.H), list(state.L), list(state.V), state.last_close, vars(state.main).copy(), vars(state.sub).copy())
    for close in (bars[-1]["high"], bars[-1]["low"], bars[-1]["close"]):
        fl.peek(state, hv, dict(bars[-1], close=close))
    assert before == (state.i, list(state.H), list(state.L), list(state.V), state.last_close, vars(state.main).copy(), vars(state.sub).copy())


# ------------------------------------------------------------------ 規則

def test_flip_down_then_flip_up():
    assert kinds(FLAT + DROP + LOW + UP) == [(40, "flipDn"), (71, "flipUp")]
    r = fl.run(FLAT + DROP + LOW + UP)
    assert r[40]["line"] == 101 and r[40]["level"] == 99 * (1 - 0.005)        # 翻空：線＝最近 5 根最高；穿過 55 根最低 × 0.995
    assert r[71]["line"] == 94 and r[71]["level"] == 101 * (1 + 0.005)        # 翻多：線＝最近 5 根最低；穿過 55 根最高 × 1.005


def test_flip_up_from_bearish_needs_the_close_one_percent_above_the_line():
    """空方時最高價創 55 根新高還不夠，收盤還要站上線（101）1% 以上。"""
    assert kinds(FLAT + DROP + LOW + [b(102, 105, 95, o=95)]) == [(40, "flipDn")]
    assert kinds(FLAT + DROP + LOW + [b(102.1, 105, 95, o=95)]) == [(40, "flipDn"), (71, "flipUp")]


def test_new_high_by_less_than_half_a_percent_does_not_flip():
    assert kinds(FLAT + [b(100, 101.5, 99)]) == []
    assert kinds(FLAT + [b(100, 101.6, 99)]) == [(40, "flipUp")]


def test_first_sky_lamp_after_a_quiet_stretch():
    """多方：收盤創前 28 根新高＋量增＝天燈；離上一個天燈超過 35 根＝首次天燈（紅直線）。"""
    base = FLAT + DROP + LOW + UP + HOLD
    assert kinds(base + [b(107, 107.5, 104, v=2000)])[-1] == (111, "firstUp")
    assert kinds(base + [b(107, 107.5, 104, v=900)])[-1] == (71, "flipUp")      # 量縮：不亮燈
    soon = FLAT + DROP + LOW + UP + HOLD[:10] + [b(107, 107.5, 104, v=2000)]
    r = fl.run(soon)
    assert r[-1]["kind"] == "" and r[-1]["line"] == 103                         # 亮燈（線墊高）但隔不到 35 根、主圖也沒重新翻紅：不畫直線


def test_strong_volume_rule_close_at_the_high_and_above_the_five_bar_average():
    base = FLAT + DROP + LOW + UP + HOLD[:-1] + [b(104, 105, 103, v=5000)]     # 昨天爆量 5000，前 5 根平均 1800
    assert kinds(base + [b(107.5, 107.5, 104, v=2000)])[-1] == (111, "firstUp")  # 量比昨天小，但收最高、量 > 1800
    assert kinds(base + [b(107, 107.5, 104, v=2000)])[-1] == (71, "flipUp")      # 沒收在最高（差 0.47%）：不算
    assert kinds(base + [b(107.5, 107.5, 104, v=1700)])[-1] == (71, "flipUp")    # 量沒過前 5 根平均


def test_first_ground_lamp_after_a_quiet_stretch():
    seq = FLAT + DROP + [b(95, 96, 94) for _ in range(40)] + [b(93.5, 95, 93)]
    assert kinds(seq) == [(40, "flipDn"), (81, "firstDn")]
    r = fl.run(seq)
    assert r[81]["level"] == 94 and r[81]["line"] == 96                          # 收盤跌破這一波最低 94；線＝最近 5 根最高


def test_no_volume_anywhere_ignores_volume_rules_but_volume_only_today_cannot_be_stepped():
    base = [dict(x, volume=0) for x in FLAT + DROP + LOW + UP + HOLD]
    assert kinds(base + [b(107, 107.5, 104, v=0)])[-1] == (111, "firstUp")      # 整段沒量：亮燈不看量
    state, hv, _last = fl.prepare(base)
    assert hv is False
    assert fl.peek(state, hv, b(107, 107.5, 104, v=0))["kind"] == "firstUp"
    assert fl.peek(state, hv, b(107, 107.5, 104, v=10)) is None                # 歷史沒量、今天有量：JS 整段 hasVol 會變，不能只算一根


def test_colors_and_labels():
    assert [fl.color(k) for k in fl.KINDS] == ["red", "red", "green", "green"]
    assert fl.color("") == ""
    assert fl.LABELS == {"flipUp": "長線翻轉燈翻多", "firstUp": "首次天燈", "flipDn": "長線翻轉燈翻空", "firstDn": "首次地燈"}


def test_missing_fields_are_normalised_like_the_chart():
    """收盤沒有用前一根、開盤沒有用收盤、最高最低至少包住開收、量 ≤ 0 當 0（chartKitCompute 開頭那段）。"""
    seq = FLAT + DROP + LOW + [{"open": 95, "high": None, "low": 95, "close": 104, "volume": -5}]
    r = fl.run(seq)
    assert r[-1]["kind"] == "flipUp"                                            # 最高價沒有 → 用 max(開, 收) = 104
    state, hv, _last = fl.prepare(seq[:-1])
    assert fl.peek(state, hv, {"close": None, "volume": 0})["kind"] == ""      # 沒收盤 → 用昨收，什麼都不發生
