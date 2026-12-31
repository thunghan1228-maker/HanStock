"""選股頁條件分頁的後端名單（pick_conds.py、pick_cond_chips.py）：全市場跑一遍、存起來、回給網頁；籌碼每一條多空兩邊、門檻、缺資料寫原因；
天燈跟 /api/hub/lamp4 同一天的名單一樣；週線、月線跟網頁合成的一樣；盤中不算、重新啟動直接讀；
換參數的原料（/api/hub/pick-ma）跟條件名單是同一批股票、同一個 sig。技術規則一條一條的在 test_pick_cond_rules.py。"""
from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import chips_daily
import database
import flip_live as fv
import fundamentals_daily
import lamp4
import margin_balance
import persistent_app
import pick_cond_chips as chips
import pick_cond_rules as rules
import pick_conds as pc
import sbl_balance
from database import get_connection, initialize_database
from tests.test_flip_live import _bars, _dividend, _flat, _insert, _weekdays
from tests.test_pick_cond_rules import noise

DAY = "2026-12-24"
WEEKDAYS = _weekdays(DAY, 14)[::-1]                     # 新到舊
EVENING = datetime(2026, 12, 24, 22, 0, tzinfo=pc.TW_TZ)
JS = json.loads((Path(__file__).parent / "fixtures" / "pick_conds_js.json").read_text(encoding="utf-8"))["long"]


class DbCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"), patch.object(fv, "_book", None),
                        patch.object(fv, "_names", lambda: (lambda code: "")), patch.dict(pc._state, {})]
        for p in self.patches:
            p.start()
        initialize_database()
        fv._table_ready = False
        pc._bodies.clear()
        lamp4._cache.update({"key": None, "payload": None})
        lamp4._past.update({"key": None, "days": {}})

    def tearDown(self):
        fv._table_ready = False
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def _run(self, watcher=None, now=EVENING):
        """看兩次：第一次記下版本，第二次一樣才算。"""
        watcher = watcher or pc.Watcher()
        return [watcher.look(now, pause=0) for _ in range(2)]

    @staticmethod
    def _names(out, key):
        return [out["codes"][i] for i in out["conds"][key]]


# ------------------------------------------------------------------ ETF 專區

class EtfTests(DbCase):
    def _market(self):
        rows = [r for k in range(6) for r in _bars(f"{9101 + k}", noise(k, 130), end=DAY)]
        for k, code in enumerate(("0091", "00911", "009111", "00912B", "00913L")):
            rows += _bars(code, noise(k + 1, 400 if k == 1 else 130), end=DAY)
        rows += _bars("00914", noise(8, 90), end=WEEKDAYS[1]) + _bars("020111", noise(9, 90), end=DAY)      # 最新那天沒成交的 ETF、ETN
        _insert(rows)
        _dividend("00911", WEEKDAYS[0], 0.97)

    def test_same_rules_other_list(self):
        """ETF 那幾份：名單只有 ETF、每一條的結果＝把同樣的 K 棒當成一般股票算；股票那幾份跟沒有 ETF 的時候一模一樣。"""
        self._market()
        self._run()
        with get_connection() as connection:
            connection.execute("CREATE TABLE keep AS SELECT * FROM bars_1d")
        stocks = {(d, f): pc.body(d, f) for d in WEEKDAYS[:3] for f in pc.FRAMES}
        etfs = {(d, f): pc.payload(d, f, True) for d in WEEKDAYS[:3] for f in pc.FRAMES}
        self.assertEqual(etfs[DAY, "d"]["codes"], ["0091", "00911", "009111", "00912B", "00913L"])
        self.assertIn("00914", etfs[WEEKDAYS[1], "d"]["codes"])
        self.assertEqual(json.loads(stocks[DAY, "d"])["codes"], [f"{9101 + k}" for k in range(6)])
        self.assertEqual(json.loads(gzip.decompress(pc.ma_blob(DAY, "d", True)))["codes"], etfs[DAY, "d"]["codes"])
        self.assertEqual(json.loads(gzip.decompress(pc.ma_blob(DAY, "d", True)))["sig"], etfs[DAY, "d"]["sig"])
        # 同樣的 K 棒換成股票代號
        swap = {"0091": "9201", "00911": "9202", "009111": "9203", "00912B": "9204", "00913L": "9205", "00914": "9206"}
        with get_connection() as connection:
            connection.execute("DELETE FROM bars_1d")
            for a, b in swap.items():
                connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) SELECT ?, bar_time, open, high, low, close, volume FROM keep WHERE stock_code = ?", (b, a))
        _dividend("9202", WEEKDAYS[0], 0.97)
        same = pc.build_day(WEEKDAYS[:3], pause=0)
        hits = 0
        for (day, frame), got in etfs.items():
            want = same[day][frame]
            self.assertEqual([swap[c] for c in got["codes"]], want["codes"])
            for name, at in want["conds"].items():
                if not name.startswith("limit"):
                    self.assertEqual(got["conds"].get(name), at, (day, frame, name))
                    hits += len(at)
            self.assertEqual((got["quad"], got["runs"]), (want["quad"], want["runs"]))
        self.assertGreater(hits, 100)
        with get_connection() as connection:                                      # 沒有 ETF 的資料庫：股票那幾份一個位元組都不變
            connection.execute("DELETE FROM bars_1d")
            connection.execute("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) SELECT stock_code, bar_time, open, high, low, close, volume FROM keep WHERE stock_code >= '9'")
            connection.execute("DELETE FROM pick_conds_daily")
        pc._bodies.clear()
        self._run()
        for (day, frame), body in stocks.items():
            now, was = json.loads(pc.body(day, frame)), json.loads(body)
            self.assertEqual({k: v for k, v in now.items() if k != "sig"}, {k: v for k, v in was.items() if k != "sig"}, (day, frame))

    def test_what_etfs_do_not_have_says_so(self):
        self._market()
        self._run()
        out = pc.payload(None, "d", True)
        self.assertEqual({out["none"][f"{k}_{s}"] for k in chips.KEYS for s in "ud"}, {"ETF 專區沒有籌碼這幾條"})
        self.assertIn("ETF 沒有這一條", out["none"]["limit_u"])
        self.assertFalse(set(out["none"]) & set(out["conds"]))
        self.assertEqual({k.rsplit("_", 1)[0] for k in (*out["conds"], *out["none"])}, {*pc.KEYS, *chips.KEYS})

    def test_one_side_breaking_leaves_the_other(self):
        self._market()
        real = pc.build_day
        with patch.object(pc, "build_day", side_effect=lambda *a, **k: 1 / 0 if k["etf"] else real(*a, **k)):
            self._run()
        self.assertEqual((pc.payload()["status"], pc.payload(None, "d", True)["status"]), ("ok", "warming"))
        self.assertTrue(pc._state["lastError"].startswith("ETF：ZeroDivisionError"))
        self._run()                                                                # 重新啟動：補上 ETF，股票不重算
        self.assertEqual((pc.payload(None, "d", True)["status"], pc._state["lastError"]), ("ok", None))

    def test_only_the_etf_part_is_rebuilt_when_its_version_changes(self):
        self._market()
        self._run()
        with patch.object(pc, "ETF_VERSION", 99), patch.object(pc, "build_day", wraps=pc.build_day) as build:
            self._run()
        self.assertEqual([c.kwargs["etf"] for c in build.call_args_list], [True])

    def test_endpoints(self):
        import etf_list

        client = TestClient(persistent_app.app)
        self.assertEqual((client.get("/api/hub/pick-conds?u=etf").json()["status"], client.get("/api/hub/etf-list").json()["status"]), ("warming", "none"))
        self._market()
        self._run()
        a, b, c = (client.get(f"/api/hub/{p}").json() for p in ("pick-conds?u=etf&tf=w", "pick-ma?u=etf&tf=w", "etf-list"))
        self.assertEqual((a["codes"], a["sig"], a["tf"]), (b["codes"], b["sig"], b["tf"]))
        self.assertEqual((c["status"], c["date"], {r[0] for r in c["rows"]}), ("ok", DAY, {*a["codes"], "00914"}))
        self.assertEqual(client.get("/api/hub/pick-conds?u=abc").status_code, 422)
        self.assertEqual(client.get(f"/api/hub/etf-list?date={WEEKDAYS[12]}").json()["status"], "none")
        etf_list._kept.clear()


# ------------------------------------------------------------------ 全市場跑一遍

class MarketTests(DbCase):
    def _market(self):
        rows = []
        for k in range(24):
            rows += _bars(f"{9101 + k}", noise(k, 480 if k == 5 else 400 if k % 4 else 130), end=DAY)
        rows += _bars("0050", noise(3, 100), end=DAY) + _bars("91011", noise(4, 100), end=DAY)            # ETF、權證不列
        rows += _bars("9301", noise(5, 100), end=WEEKDAYS[1]) + _bars("9302", noise(6, 100), end=WEEKDAYS[2])      # 最新那天沒成交
        rows += _bars("9303", noise(7, 100), end="2026-11-30")                                             # 很久沒成交
        _insert(rows)
        _dividend("9101", WEEKDAYS[1], 0.95)
        _dividend("9105", WEEKDAYS[0], 0.9)
        _dividend("9110", "2026-11-05", 0.93)

    def test_lamps_and_list_are_the_same_as_the_lamp_endpoint(self):
        """/api/hub/lamp4 最新一天、前兩個交易日的名單，跟這裡同一天的：代號一樣、五條天燈一檔不差。"""
        self._market()
        fv._book = fv.build(pause=0)
        self._run()
        hits = 0
        for day in WEEKDAYS[:3]:
            want, got = lamp4.payload(date=day), pc.payload(day)
            self.assertEqual((want["status"], got["status"], got["codes"], got["complete"]), ("ok", "ok", [r[0] for r in want["rows"]], want["complete"]), day)
            for suffix, s in (("u", 1), ("d", -1)):
                for key, test in (("lamp4", lambda r: r["n"] == 4 * s), ("lamp_first", lambda r: r["n"] == 4 * s and r["prev"] != 4 * s),
                                  ("lamp4_run", lambda r: r["n"] == 4 * s and r["run"] >= 4), ("lamp4_dense", lambda r: r["n"] == 4 * s and r["c5"].count(4 * s) >= 3),
                                  ("lamp_stair", lambda r: all(x * s > 0 for x in r["st"]))):
                    names = [r[0] for r in want["rows"] if test(dict(zip(lamp4.FIELDS, r)))]
                    self.assertEqual(self._names(got, f"{key}_{suffix}"), names, (day, key, suffix))
                    hits += len(names)
        self.assertGreater(hits, 20)
        self.assertNotIn("0050", got["codes"])
        self.assertIn("9301", pc.payload(WEEKDAYS[1])["codes"])

    def test_wrong_adjustment_is_left_out_like_the_lamp_list(self):
        """除權息事件還沒補進來的那檔：還原價是錯的，不列（跟天燈同一個核對）。"""
        _insert(_bars("9101", _flat(70), end=DAY) + _bars("9102", _flat(69) + [(95.0, 96.0, 94.0, 95.0, 30000)], end=DAY))
        fv._save(DAY, [], {"refMismatch": {"9102": {"ref": 95.0}}})
        self._run()
        out = pc.payload()
        self.assertEqual((out["codes"], out["unchecked"], out["conds"]["lamp4_d"]), (["9101"], 1, []))
        _dividend("9102", DAY, 0.95)                                                   # 事件補進來：名單回來，不是跌破
        self._run()
        out = pc.payload()
        self.assertEqual((out["codes"], out["unchecked"], out["conds"]["lamp4_d"]), (["9101", "9102"], 0, []))

    def test_each_stock_is_marked_like_a_stock_on_its_own(self):
        """名單裡每一檔的記號＝單獨拿它的還原日K（日、週、月）問規則。"""
        self._market()
        self._run()
        from daily_bars_store import adjust_daily_bar_dicts, load_daily_bars

        for back, day in enumerate(WEEKDAYS[:3]):
            for frame in pc.FRAMES:
                out = pc.payload(day, frame)
                for code in ("9101", "9106"):
                    bars = [b for b in adjust_daily_bar_dicts(code, load_daily_bars(code, limit=780))[0] if str(b["ts"])[:10] <= day]
                    if frame == "d":
                        t = rules.Series.of(bars).tail(365 - back)                     # 天燈那些只看最近 365 根，九尾狐看整段
                    else:
                        marks = pc._period_keys([str(b["ts"])[:10] for b in bars])
                        t = pc._Long(rules.Series.of(bars), [marks[str(b["ts"])[:10]][frame == "m"] for b in bars]).upto(len(bars) - 1)
                    at = out["codes"].index(code)
                    for (key, _need, _fn), mark in zip(rules.RULES, rules.evaluate(t, t.n - 1)):
                        for bit, suffix in ((1, "u"), (2, "d")):
                            hits = out["conds"].get(f"{key}_{suffix}")
                            self.assertEqual(at in (hits or []), bool((mark or 0) & bit) and hits is not None, (day, frame, code, key))
                    self.assertEqual(tuple(dict(out["quad"][s]).get(at, 0) for s in "ud"), rules.quad(t, t.n - 1), (day, frame, code))
                    self.assertEqual([out["runs"][k][at] for k in rules.RUNS], rules.runs(t, t.n - 1), (day, frame, code))
                    self.assertTrue(all(len(x) == len(out["codes"]) for x in out["runs"].values()), (day, frame))

    def test_depositary_receipts_are_left_out_of_the_candle_tab(self):
        """名稱最後是 -DR 的：K線那一頁的條件、連續根數都不列，其他頁照舊。"""
        self._market()
        plain = {f: v for f, v in ((f, pc.build_day([DAY], pause=0)[DAY][f]) for f in pc.FRAMES)}
        with patch.object(fv, "_names", lambda: (lambda code: {"9105": "編的-DR", "9106": "編的"}.get(code, ""))):
            built = pc.build_day([DAY], pause=0)[DAY]
        dropped = 0
        for f in pc.FRAMES:
            out, at = built[f], built[f]["codes"].index("9105")
            for name, hits in out["conds"].items():
                want = plain[f]["conds"][name]
                if name.startswith(pc.NO_DR):
                    dropped += at in want
                    want = [i for i in want if i != at]
                self.assertEqual(hits, want, (f, name))
            self.assertEqual({k: v[at] for k, v in out["runs"].items()}, {"ha": 0, "hb": 0, "up": 0})
        self.assertGreater(dropped, 3)

    def test_depositary_receipts_are_left_out_of_the_volume_tab(self):
        """名稱最後是 -DR 的：量價那一頁的條件不列，其他頁照舊。"""
        self._market()
        plain = pc.build_day([DAY], pause=0)[DAY]
        with patch.object(fv, "_names", lambda: (lambda code: {"9105": "編的-DR", "9106": "編的"}.get(code, ""))):
            built = pc.build_day([DAY], pause=0)[DAY]
        dropped = 0
        for f in pc.FRAMES:
            at = built[f]["codes"].index("9105")
            for name, hits in built[f]["conds"].items():
                want = plain[f]["conds"][name]
                if name.startswith(pc.NO_DR):
                    dropped += at in want
                    want = [i for i in want if i != at]
                self.assertEqual(hits, want, (f, name))
        self.assertGreater(dropped, 3)

    def test_quad_dots_are_the_quad_lists(self):
        """quad 每檔亮哪幾項，跟 quad2、quad3、quad4 的名單、單獨那幾條的名單對得起來。"""
        self._market()
        self._run()
        lit = 0
        for day in WEEKDAYS[:3]:
            out = pc.payload(day)
            self.assertEqual(out["quad"]["bits"], ["黃布林", "九尾狐", "二線貼合", "均線雙助漲"])
            for s in "ud":
                dots = out["quad"][s]
                self.assertTrue(all(0 < bits < 16 for _i, bits in dots) and [i for i, _b in dots] == sorted({i for i, _b in dots}))
                for least in (2, 3, 4):
                    self.assertEqual([i for i, bits in dots if bits.bit_count() >= least], out["conds"][f"quad{least}_{s}"], (day, s, least))
                for bit, key in ((1, "yb_on"), (2, "fox"), (4, "cloud2_touch")):
                    self.assertEqual([i for i, bits in dots if bits & bit], out["conds"][f"{key}_{s}"], (day, s, key))
                lit += len(dots)
        self.assertGreater(lit, 20)

    def test_raw_numbers_go_with_the_list(self):
        """/api/hub/pick-ma：每一檔一列、順序跟 codes 一樣；日週月的 codes、sig 跟 pick-conds 都一樣；數字＝單獨拿那檔的還原日K 算的。"""
        from daily_bars_store import adjust_daily_bar_dicts, load_daily_bars

        self._market()
        fv._save(DAY, [], {"refMismatch": {"9103": {"ref": 1.0}}})                     # 還原價不對的那檔：兩邊都不列
        self._run()
        sigs = set()
        for day in WEEKDAYS[:3]:
            outs = {f: pc.payload(day, f) for f in pc.FRAMES}
            raws = {f: json.loads(gzip.decompress(pc.ma_blob(day, f))) for f in pc.FRAMES}
            self.assertEqual(len({(x["sig"], tuple(x["codes"])) for x in (*outs.values(), *raws.values())}), 1)
            self.assertEqual("9103" in outs["d"]["codes"], day != DAY)
            sigs.add(outs["d"]["sig"])
            for frame, raw in raws.items():
                self.assertEqual({k: raw[k] for k in ("status", "v", "date", "tf", "complete")}, {"status": "ok", "v": 1, "date": day, "tf": frame, "complete": outs[frame]["complete"]})
                self.assertEqual((raw["fields"], {len(r) for r in raw["rows"]}, len(raw["rows"])), (pc.MA_FIELDS, {42}, len(raw["codes"])))
                for code in ("9101", "9102", "9105", "9106"):                          # 9105 最新那天除息：前一天的還原量跟真的成交量不一樣
                    daily = load_daily_bars(code, limit=780)
                    real = [b["volume"] for b in daily if str(b["ts"])[:10] <= day]
                    volumes = [real[-1], sum(real[-20:]) / 20]
                    bars = [b for b in adjust_daily_bar_dicts(code, daily)[0] if str(b["ts"])[:10] <= day]
                    t = rules.Series.of(bars)
                    if frame != "d":
                        marks = pc._period_keys([str(b["ts"])[:10] for b in bars])
                        t = pc._Long(t, [marks[str(b["ts"])[:10]][frame == "m"] for b in bars]).upto(len(bars) - 1)
                    want = [None if x is None else float(f"{x:.6g}") for x in (*rules.ma_row(t, t.n - 1), *volumes)]
                    self.assertEqual(raw["rows"][raw["codes"].index(code)], want, (day, frame, code))
        self.assertEqual(len(sigs), 3)

    def test_volumes_are_the_ones_on_the_lamp_list(self):
        """v、v20 是真的成交張數（沒還原），跟 /api/hub/lamp4 同一天的 vol、v20 一樣：網頁拿哪一份套量的門檻都是同一批股票。"""
        self._market()
        fv._book = fv.build(pause=0)
        self._run()
        for day in WEEKDAYS[:3]:
            raw, lamp = json.loads(gzip.decompress(pc.ma_blob(day))), [dict(zip(lamp4.FIELDS, r)) for r in lamp4.payload(date=day)["rows"]]
            at = [raw["fields"].index(k) for k in ("v", "v20")]
            self.assertEqual([(c, *(r[k] for k in at)) for c, r in zip(raw["codes"], raw["rows"])], [(r["code"], *(float(f"{r[k]:.6g}") for k in ("vol", "v20"))) for r in lamp], day)

    def test_raw_numbers_give_the_same_answer_as_the_conditions(self):
        """網頁拿原料自己比出來的，跟後端算好的同一條一樣（6 位有效數字夠用）。"""
        self._market()
        self._run()
        for frame in ("d", "w"):
            out, raw = pc.payload(None, frame), json.loads(gzip.decompress(pc.ma_blob(None, frame)))
            rows = [dict(zip(raw["fields"], r)) for r in raw["rows"]]
            for key, test in (("conv_on_u", lambda r: r["k26"] is not None and r["t9"] > r["k26"]), ("conv_on_d", lambda r: r["k26"] is not None and r["t9"] < r["k26"]),
                              ("ma_on20_u", lambda r: r["m20"] is not None and r["c"] > r["m20"]), ("ma_slope20_d", lambda r: r["m20_1"] is not None and r["m20"] < r["m20_1"])):
                self.assertEqual([i for i, r in enumerate(rows) if test(r)], out["conds"][key], (frame, key))

    def test_week_and_month_bars_are_the_ones_on_the_chart(self):
        s, marks = rules.Series(*zip(*JS["bars"])), pc._period_keys(JS["days"])
        for k, key in enumerate(("week", "month")):
            long = pc._Long(s, [marks[d][k] for d in JS["days"]])
            t = long.upto(s.n - 1)
            self.assertEqual([list(x) for x in zip(t.O, t.H, t.L, t.C, t.V)], JS[key])
            for i in range(s.n):                                                       # 看到第 i 天為止＝那天真的收盤時合成的
                a, b = long.upto(i), pc._Long(rules.Series(*zip(*JS["bars"][:i + 1])), [marks[d][k] for d in JS["days"][:i + 1]]).upto(i)
                self.assertEqual((a.O, a.H, a.L, a.C, a.V), (b.O, b.H, b.L, b.C, b.V))

    def test_what_cannot_be_computed_says_why(self):
        _insert(_bars("9101", _flat(130), end=DAY) + _bars("9102", _flat(30), end=DAY))
        self._run()
        out = pc.payload()
        self.assertEqual(out["none"]["ma_on240_u"], "要 240 根日K，現在最多只有 130 根")
        self.assertIn("ma_on120_u", out["conds"])                                      # 有一檔夠就算得出來；不夠的那檔只是不在裡面
        self.assertEqual(out["conds"]["ma_tight_u"], [0])
        week, month = pc.payload(None, "w"), pc.payload(None, "m")
        with patch.object(pc, "ABLE_PART", 0.6):                                       # 兩檔只有一檔夠：不到門檻就整條不列，不要只剩幾檔
            built = pc.build_day([DAY], pause=0)[DAY]["d"]
        self.assertEqual((built["none"]["ma_on120_u"], "ma_on20_u" in built["conds"]), ("要 120 根日K，現在大部分股票都不夠", True))
        self.assertIn("根週K", week["none"]["ma_on60_d"])
        self.assertIn("根月K", month["none"]["ma_on10_u"])
        self.assertEqual((week["none"]["limit_u"], week["none"]["sup_turn_u"], week["none"]["fi_3_u"]),
                         ("週線、月線沒有漲停、跌停", "只有日線有這一條", "籌碼只有日線有"))
        self.assertIn("pw_on_u", week["conds"])                                        # 萬紫千紅、量價那兩頁也有週、月可以切
        self.assertTrue({"v_boom_u", "v_x15_u", "near20_3_d", "near_top_u", "up2_u", "up4_d"} <= set(week["conds"]) & set(out["conds"]))
        keys = {f"{k}_{s}" for k in (*pc.KEYS, *chips.KEYS) for s in "ud"}
        for x in (out, week, month):                                                   # 每一個 key 不是在 conds 就是在 none，沒有漏的、沒有兩邊都放的
            self.assertEqual((set(x["conds"]) | set(x["none"]), set(x["conds"]) & set(x["none"])), (keys, set()))

    def test_limit_up_uses_the_real_limit_price(self):
        def last(code, prev, close, n=30):
            return _bars(code, [(prev, prev, prev, prev, 100)] * (n - 1) + [(prev, max(prev, close), min(prev, close), close, 100)], end=DAY)
        _insert(last("9101", 33.35, 36.65) + last("9102", 33.35, 36.6) + last("9103", 33.35, 30.05) + last("9104", 33.35, 30.1)      # 36.685 → 36.65、30.015 → 30.05
                + last("9105", 100.0, 110.0, n=5) + last("9106", 100.0, 110.0, n=6)    # 第 5 天還沒有漲跌幅限制、第 6 天有
                + last("9107", 100.0, 110.0))
        _dividend("9107", DAY, 0.95)                                                   # 除息那天不算
        self._run()
        out = pc.payload()
        self.assertEqual((self._names(out, "limit_u"), self._names(out, "limit_d")), (["9101", "9106"], ["9103"]))


# ------------------------------------------------------------------ 籌碼

class ChipTests(DbCase):
    CODES = [f"{9101 + i}" for i in range(8)]

    def setUp(self):
        super().setUp()
        rows = []
        for i, code in enumerate(self.CODES):
            rows += _bars(code, [(10.0 * (i + 1),) * 4 + (1000 + i,)] * 14, end=DAY)   # 收盤 10、20…80
        _insert(rows)
        fundamentals_daily.save_shares("TSE", {c: 1_000_000 * (i + 1) for i, c in enumerate(self.CODES)})

    @staticmethod
    def _market(code):
        return "TSE" if int(code) % 2 else "OTC"

    def _split(self, values):
        """{代號: x} → [(市場, [(代號, x)])]，兩個市場都有。"""
        return [(m, [(c, v) for c, v in values.items() if self._market(c) == m]) for m in ("TSE", "OTC")]

    def _inst(self, day, values, skip=()):
        """values＝{代號: (外資, 投信, 自營)}（張）"""
        for market, rows in self._split({**{"9191": (0, 0, 0), "9192": (0, 0, 0)}, **values}):
            if market not in skip:
                chips_daily.save_institutional(day, market, [{"code": c, "foreign": f * 1000, "trust": t * 1000, "dealer": d * 1000, "total": (f + t + d) * 1000}
                                                             for c, (f, t, d) in rows], "x")

    def _build(self, day=DAY):
        with get_connection() as connection:
            out = chips.build(connection, day, self.CODES, [d for d in WEEKDAYS if d <= day])
        return {**out, "codes": self.CODES}

    def _pair(self, out, key):
        return self._names(out, key + "_u"), self._names(out, key + "_d")

    def test_streaks(self):
        a, b, c, d, e = self.CODES[:5]
        for k, day in enumerate(WEEKDAYS[:6]):
            values = {a: (1, 1, 1), b: (-1, -1, -1), c: (1 if k < 3 else -1, 1, -5), d: (0 if k == 2 else 1, 1, 1)}
            if k != 1:
                values[e] = (1, 0, 0)                                                  # 前一天沒有這一檔＝那天沒買賣：斷掉
            self._inst(day, values)
        out = self._build()
        self.assertEqual((self._pair(out, "fi_3"), self._pair(out, "fi_5")), (([a, c], [b]), ([a], [b])))
        self.assertEqual((self._pair(out, "ti_5"), self._pair(out, "de_5")), (([a, c, d], [b]), ([a, d], [b, c])))
        self.assertEqual((self._pair(out, "in_3"), self._pair(out, "in_5")), (([a, d], [b, c]), ([a, d], [b, c])))
        self.assertEqual((self._pair(out, "in_all"), self._pair(out, "in_ft")), (([a, d], [b]), ([a, c, d], [b])))
        self.assertEqual(out["asOf"]["inst"], DAY)

    def test_rankings(self):
        """股本比：買超股數 ÷ 股本；金額：每天張數 × 那天收盤，5 天加起來。只列買超（賣超），取前幾名。"""
        a, b, c, d = self.CODES[:4]                                                    # 收盤 10、20、30、40；股本 1、2、3、4 百萬股
        for k, day in enumerate(WEEKDAYS[:5]):
            self._inst(day, {a: (30, 0, 0), b: (40, 0, 0), c: (-90 if k else 45, 0, 0), d: (-10, 0, 0)})
        with patch.object(chips, "TOP", 2):
            out = self._build()
        self.assertEqual(self._pair(out, "fi_s1"), ([a, b], [d]))                      # 3%、2%、1.5%：前兩名
        self.assertEqual(self._pair(out, "fi_a1"), ([b, c], [d]))                      # 30、80、135 萬：前兩名；賣超只有一檔就列一檔
        self.assertEqual(self._pair(out, "fi_s5"), ([a, b], [c, d]))                   # c 五天合計是賣超
        self.assertEqual(self._pair(out, "fi_a5"), ([a, b], [c, d]))
        self.assertEqual(self._pair(out, "ti_s1"), ([], []))                           # 投信沒有買賣：沒有人，不是算不出來

    def test_every_investor_has_the_same_six_lists(self):
        """外資、投信、自營商、三大法人合計：各自的連買、股本比、金額（多空兩邊）都是看自己那一欄。"""
        buy = {"fi": "9101", "ti": "9103", "de": "9105"}
        sell = {"fi": "9102", "ti": "9104", "de": "9106"}
        at = {"fi": 0, "ti": 1, "de": 2}
        values = {}
        for sign, who in ((1, buy), (-1, sell)):
            for kind, code in who.items():
                values[code] = tuple(sign * 7 if k == at[kind] else 0 for k in range(3))
        for day in WEEKDAYS[:5]:
            self._inst(day, values)
        out = self._build()
        for key in chips.FLOW_KEYS:
            for kind in at:
                self.assertEqual(self._pair(out, f"{kind}_{key}"), ([buy[kind]], [sell[kind]]), (kind, key))
            self.assertEqual(tuple(map(sorted, self._pair(out, f"in_{key}"))), (sorted(buy.values()), sorted(sell.values())), key)

    def test_a_tie_goes_to_the_larger_turnover(self):
        a, b, c = self.CODES[:3]                                                       # 1:2:3 的股本，一樣 1%；成交值 c 最大
        self._inst(DAY, {a: (10, 0, 0), b: (20, 0, 0), c: (30, 0, 0)})
        with patch.object(chips, "TOP", 2):
            self.assertEqual(self._names(self._build(), "fi_s1_u"), [b, c])

    def test_hundred_at_most(self):
        codes = [f"{9200 + i}" for i in range(130)]
        _insert([r for c in codes for r in _bars(c, [(50.0,) * 4 + (100,)] * 14, end=DAY)])
        fundamentals_daily.save_shares("TSE", {c: 1_000_000 for c in codes})
        self._inst(DAY, {c: (i + 1, 0, 0) for i, c in enumerate(codes)})
        with get_connection() as connection:
            out = {**chips.build(connection, DAY, codes, WEEKDAYS), "codes": codes}
        self.assertEqual(self._names(out, "fi_s1_u"), codes[30:])                      # 130 檔都買超：前 100 名

    def test_missing_day_is_a_reason_not_a_zero(self):
        a = self.CODES[0]
        for k, day in enumerate(WEEKDAYS[:5]):
            self._inst(day, {a: (1, 1, 1)}, skip=("OTC",) if k == 3 else ())
        out = self._build()
        self.assertEqual(self._names(out, "fi_3_u"), [a])
        self.assertEqual(out["none"]["fi_5_u"], "缺 12/21 上櫃的三大法人資料，算不出來")
        self.assertTrue({"fi_s5_d", "in_a5_u", "de_5_d"} <= set(out["none"]))
        self.assertNotIn("fi_5_u", out["conds"])

    def test_list_day_without_institutions_yet_uses_the_day_before(self):
        a = self.CODES[0]
        self._inst(DAY, {a: (-1, -1, -1)}, skip=("OTC",))                              # 今天只有上市到
        for day in WEEKDAYS[1:4]:
            self._inst(day, {a: (1, 1, 1)})
        out = self._build()
        self.assertEqual((out["asOf"]["inst"], self._names(out, "fi_3_u")), (WEEKDAYS[1], [a]))

    def test_nothing_collected_at_all(self):
        out = self._build()
        self.assertEqual((out["conds"], out["asOf"]), ({}, {"inst": None, "margin": None, "lend": None, "holder": None, "hedge": None}))
        self.assertEqual(out["none"]["wr_3_u"], "最近 5 個交易日沒有上市、上櫃的自營商避險買賣超資料")
        self.assertEqual(out["none"]["bh_w1_d"], "還沒有集保股權分散資料")
        self.assertEqual(set(out["none"]), {f"{k}_{s}" for k in chips.KEYS for s in "ud"})

    def test_too_few_share_counts(self):
        self._inst(DAY, {})
        with get_connection() as connection:
            connection.execute("DELETE FROM stock_shares WHERE stock_code > '9103'")
        out = self._build()
        self.assertIn("股本", out["none"]["fi_s1_u"])
        self.assertIn("fi_a1_u", out["conds"])

    def _margin(self, day, values):
        """values＝{代號: (前日餘額, 餘額, 限額, 融券餘額)}（張）"""
        for market, rows in self._split({**{"9191": (1, 1, 1, 0), "9192": (1, 1, 1, 0)}, **values}):
            margin_balance.save_margin(day, market, [{"code": c, "buy": 0, "sell": 0, "repay": 0, "prev": p, "balance": b, "limit": m, "short": s}
                                                     for c, (p, b, m, s) in rows], "x")

    def test_margin(self):
        a, b, c = self.CODES[:3]                                                       # d 以後沒有融資：不列
        for k, day in enumerate(WEEKDAYS[:6]):
            self._margin(day, {a: (100 - 10 * (k + 1), 100 - 10 * k, 1000, 0), b: (500 + 10 * (k + 1), 500 + 10 * k, 1000, 0),
                               c: (300, 300 + (60 if k == 0 else 0), 1000, 0)})
        with patch.object(chips, "TOP", 2):
            out = self._build()
        self.assertEqual((self._pair(out, "mg_3"), self._pair(out, "mg_5")), (([a], [b]), ([a], [b])))      # c 前幾天沒變
        self.assertEqual(self._pair(out, "mg_s1"), ([a, c], [b]))                      # 1%、2%
        self.assertEqual(self._pair(out, "mg_a1"), ([a, c], [b]))
        self.assertEqual(self._pair(out, "mg_s5"), ([a, c], [b]))
        self.assertEqual(self._pair(out, "mg_a5"), ([a, c], [b]))
        self.assertEqual(self._names(out, "mg_u1_u"), [b, c])                          # 使用率 10%、50%、36%：最高的兩檔
        self.assertIn("空方", out["none"]["mg_u1_d"])
        self.assertEqual(self._pair(out, "mg_du5"), ([a, c], [b]))                     # 比 5 天前：＋5、－5、＋6 個百分點
        self.assertEqual(out["asOf"]["margin"], DAY)

    def test_margin_needs_enough_days(self):
        for day in WEEKDAYS[:5]:
            self._margin(day, {self.CODES[0]: (1, 2, 10, 0)})
        out = self._build()
        self.assertIn("mg_5_u", out["conds"])
        self.assertIn("缺 12/17 上市、上櫃的融資融券資料", out["none"]["mg_du5_u"])        # 比 5 天前要 6 天

    def test_locked_long_and_short(self):
        a, b, c, d, e = self.CODES[:5]
        shorts = {a: (420, 400, 380), b: (420, 400, 380), c: (301, 300, 280), d: (1000, 1000, 900), e: (1001, 1000, 1000)}      # 今天、昨天、前天的融券餘額
        for k, day in enumerate(WEEKDAYS[:3]):
            self._margin(day, {code: (100, 101 if (code, k) != (b, 0) else 100, 1000, s[k]) for code, s in shorts.items()})
        out = self._build()
        # 融資、融券同一天都增加就算，只多 1 張也算（2026-12-31：原本要多 5% 而且 20 張）。b 融資沒有增加；d 融券沒有增加；e 昨天融券沒有增加
        self.assertEqual(self._pair(out, "ml_lock1"), ([a, c, e], [a, c, e]))
        self.assertEqual(self._pair(out, "ml_lock2"), ([a, c], [a, c]))
        self._margin(WEEKDAYS[1], {a: (100, 100, 1000, 400), c: (100, 101, 1000, 300)})      # 昨天 a 的融資沒增加
        self.assertEqual(self._pair(self._build(), "ml_lock2"), ([c], [c]))

    def _lend(self, day, values):
        for market, rows in self._split({**{"9191": (1, 1), "9192": (1, 1)}, **values}):
            sbl_balance.save(day, market, [{"code": c, "prev": p * 1000, "balance": x * 1000} for c, (p, x) in rows], "x")

    def test_lending(self):
        a, b, c, d = self.CODES[:4]
        for k, day in enumerate(WEEKDAYS[:3]):
            self._lend(day, {a: (100, 70), b: (100, 90), c: (100, 95 if k != 1 else 100), d: (100, 101)})
        with patch.object(chips, "TOP", 2):
            out = self._build()
        self.assertEqual(self._pair(out, "sb_dn1"), ([a, b], [d]))                     # 減少 30×10、10×20、5×30：前兩名；空方＝增加
        self.assertEqual(self._pair(out, "sb_dn3"), ([a, b], [d]))                     # c 中間一天沒變
        with get_connection() as connection:
            connection.execute("DELETE FROM sbl_daily WHERE trade_date = ? AND market = 'OTC'", (WEEKDAYS[2],))
        out = self._build()
        self.assertEqual((out["none"]["sb_dn3_u"], "sb_dn1_u" in out["conds"]), ("缺 12/22 上櫃的借券賣出餘額資料，算不出來", True))

    def _holders(self, week, pct):
        fundamentals_daily.save_tdcc(week, [(c, 15, 1, 1, p) for c, p in pct.items()])

    def test_big_holders(self):
        a, b, c, d = self.CODES[:4]
        self._holders("2026-12-24", {a: 30.01, b: 29.99, c: 30, d: 31})
        self._holders("2026-12-18", {a: 30, b: 30, c: 30})                             # d 上週沒有資料
        self._holders("2026-12-11", {a: 29.9, b: 30.1, c: 30})
        out = self._build()
        self.assertEqual(self._pair(out, "bh_w1"), ([a], [b]))                         # 比上週多就算（2026-12-31：原本要多 0.3 個百分點），一樣的不算
        self.assertEqual(self._pair(out, "bh_w2"), ([a], [b]))
        self.assertEqual((out["asOf"]["holder"], self._build(WEEKDAYS[1])["asOf"]["holder"]), ("2026-12-24", "2026-12-18"))      # 看前一天的：那時候還沒有這週的
        with get_connection() as connection:
            connection.execute("DELETE FROM tdcc_weekly WHERE data_date = '2026-12-18'")
        out = self._build()
        self.assertEqual(self._pair(out, "bh_w1"), ([a], [b]))                         # 隔 13 天：春節那種連著兩週才結算一次的還算，跟上一次比
        self.assertNotIn("bh_w2_u", out["conds"])
        with get_connection() as connection:
            connection.execute("UPDATE tdcc_weekly SET data_date = '2026-12-04' WHERE data_date = '2026-12-11'")
        self.assertIn("少了一週", self._build()["none"]["bh_w1_u"])                      # 隔 20 天：中間一定少了

    def test_warrants_follow_the_dealers_hedge(self):
        a, b, c = self.CODES[:3]
        for day in WEEKDAYS[:5]:
            for market, rows in self._split({**{"9191": 0, "9192": 0}, a: 30, b: 40, c: -5}):
                chips_daily.save_hedge(day, market, [{"code": x, "dealer": 0, "hedge": n * 1000} for x, n in rows], "x")
        with patch.object(chips, "TOP", 1):
            out = self._build()
        for key in ("wr_3", "wr_5"):
            self.assertEqual(self._pair(out, key), ([a, b], [c]))
        for key, want in (("wr_s1", a), ("wr_s5", a), ("wr_a1", b), ("wr_a5", b)):
            self.assertEqual(self._pair(out, key), ([want], [c]), key)
        self.assertEqual(out["asOf"]["hedge"], DAY)
        with get_connection() as connection:
            connection.execute("DELETE FROM dealer_hedge_daily WHERE market = 'OTC'")
        out = self._build()                                                            # 上櫃一直沒有：寫原因，不拿上市的充數
        self.assertEqual((out["none"]["wr_a1_u"], out["asOf"]["hedge"]), ("最近 5 個交易日沒有上櫃的自營商避險買賣超資料", None))

    def test_version_changes_when_any_feed_changes(self):
        def version():
            with get_connection() as connection:
                return chips.version(connection, WEEKDAYS[:5])
        seen = [version()]
        for change in (lambda: self._inst(DAY, {}), lambda: self._margin(DAY, {}), lambda: self._lend(DAY, {}), lambda: self._holders("2026-12-24", {"9101": 1}),
                       lambda: chips_daily.save_hedge(DAY, "TSE", [{"code": "9101", "dealer": 1, "hedge": 1}], "x")):
            change()
            seen.append(version())
        self.assertEqual(len(set(seen)), len(seen))
        self.assertEqual(version(), seen[-1])


# ------------------------------------------------------------------ 什麼時候算、怎麼回

class ServiceTests(DbCase):
    def _bars_in(self, count=10, days=30, end=DAY):
        _insert([r for k in range(count) for r in _bars(f"{9101 + k}", _flat(days), end=end)])

    def test_waits_until_the_bars_stop_changing(self):
        self._bars_in()
        w = pc.Watcher()
        self.assertEqual(w.look(EVENING, pause=0), "wait,wait,wait")
        _insert(_bars("9111", _flat(30), end=DAY))                                     # 還在進來：再等一次
        self.assertEqual(w.look(EVENING, pause=0), "wait,wait,wait")
        self.assertIn("tech", w.look(EVENING, pause=0))
        self.assertEqual(w.look(EVENING, pause=0), "")
        self.assertEqual(len(pc.payload()["codes"]), 11)

    def test_restart_reads_the_database(self):
        self._bars_in()
        self._run()
        pc._bodies.clear()
        with patch.object(pc, "build_day", side_effect=AssertionError("不該重算")):
            self.assertEqual(self._run(), ["", ""])
            self.assertEqual((pc.payload()["status"], pc.payload()["date"]), ("ok", DAY))

    def test_only_the_changed_day_is_rebuilt(self):
        self._bars_in(end=WEEKDAYS[1])
        self._run()
        _insert(_bars("9101", _flat(1), end=DAY) + [r for k in range(1, 10) for r in _bars(f"{9101 + k}", _flat(1), end=DAY)])
        with patch.object(pc, "build_day", wraps=pc.build_day) as build:
            self._run()
        self.assertEqual([(list(c.args[0]), c.kwargs["etf"]) for c in build.call_args_list], [([DAY], False), ([DAY], True)])
        self.assertEqual(pc.payload()["date"], DAY)

    def test_quiet_during_the_session(self):
        self._bars_in()
        w = pc.Watcher()
        for hour, minute, quiet in ((8, 24, False), (8, 25, True), (13, 34, True), (13, 35, False)):
            now = datetime(2026, 12, 28, hour, minute, tzinfo=pc.TW_TZ)
            self.assertEqual(pc.quiet_time(now), quiet)
        self.assertEqual([w.look(datetime(2026, 12, 28, 10, 0, tzinfo=pc.TW_TZ), pause=0) for _ in range(3)], ["", "", ""])
        self.assertFalse(pc.quiet_time(datetime(2026, 12, 27, 10, 0, tzinfo=pc.TW_TZ)))      # 星期日
        self.assertEqual(pc.build_day([DAY], pause=1e-6, keep_going=lambda: False), {})       # 算到一半快開盤了：停

    def test_a_half_arrived_day_waits_then_goes_out_as_incomplete(self):
        self._bars_in(end=WEEKDAYS[1])
        self._run()
        _insert([r for k in range(5) for r in _bars(f"{9101 + k}", _flat(1), end=DAY)])      # 10 檔只到 5 檔
        w = pc.Watcher()
        self.assertEqual([w.look(EVENING, pause=0) for _ in range(3)], ["wait"] * 3)
        self.assertEqual((pc.payload()["date"], pc.payload(DAY)["status"]), (WEEKDAYS[1], "warming"))      # 還沒算好：最新＝前一天；指名問今天＝還在算
        with patch.object(pc, "PARTIAL_WAIT_SECONDS", 0):
            self.assertIn("tech", w.look(EVENING, pause=0))
        self.assertEqual((pc.payload()["complete"], len(pc.payload()["codes"])), (False, 5))
        _insert([r for k in range(5, 10) for r in _bars(f"{9101 + k}", _flat(1), end=DAY)])
        self._run(w)
        self.assertEqual((pc.payload()["complete"], len(pc.payload()["codes"])), (True, 10))

    def test_late_chips_only_redo_the_chips(self):
        self._bars_in()
        self._run()
        self.assertIsNone(pc.payload()["asOf"]["inst"])
        for market, code in (("TSE", "9101"), ("OTC", "9102")):
            chips_daily.save_institutional(DAY, market, [{"code": code, "foreign": 1000, "trust": 1000, "dealer": 1000, "total": 3000}], "x")
        with patch.object(pc, "build_day", side_effect=AssertionError("不該重算")):
            self.assertEqual(pc.Watcher().look(EVENING, pause=0), "chips")
        out = pc.payload()
        self.assertEqual((out["asOf"]["inst"], self._names(out, "in_all_u")), (DAY, ["9101", "9102"]))

    def test_chips_never_point_at_another_stock(self):
        """名單換過（晚到的那幾檔排在前面）、籌碼還沒重算好：那幾秒籌碼要說還在算，不能拿舊的索引指到別檔。"""
        self._bars_in(end=WEEKDAYS[1])
        _insert([r for k in range(5, 10) for r in _bars(f"{9101 + k}", _flat(1), end=DAY)])                    # 今天先到 9106～9110
        for market, code in (("TSE", "9106"), ("OTC", "9107")):
            chips_daily.save_institutional(DAY, market, [{"code": code, "foreign": 1000, "trust": 1000, "dealer": 1000, "total": 3000}], "x")
        w = pc.Watcher()
        with patch.object(pc, "PARTIAL_WAIT_SECONDS", 0):
            self._run(w)
        self.assertEqual(self._names(pc.payload(), "in_all_u"), ["9106", "9107"])
        _insert([r for k in range(5) for r in _bars(f"{9101 + k}", _flat(1), end=DAY)])
        with patch.object(chips, "build", side_effect=ValueError("壞了")):
            self._run(w)
        out = pc.payload()
        self.assertEqual((len(out["codes"]), "in_all_u" in out["conds"], out["none"]["in_all_u"]), (10, False, "籌碼還在算，等一下再看"))
        self.assertIn("籌碼 " + DAY, pc._state["lastError"])
        self._run()
        self.assertEqual((self._names(pc.payload(), "in_all_u"), pc._state["lastError"]), (["9106", "9107"], None))

    def test_a_failure_is_not_retried_every_minute(self):
        self._bars_in()
        w = pc.Watcher()
        with patch.object(pc, "build_day", side_effect=ValueError("壞了")) as build:
            for _ in range(5):
                w.look(EVENING, pause=0)
        self.assertEqual((build.call_count, pc._state["lastError"]), (2, "ValueError: 壞了"))      # 股票、ETF 各一次
        self.assertEqual(pc.payload()["status"], "warming")

    def test_one_broken_stock_does_not_drop_the_rest(self):
        self._bars_in()
        real = pc._limit_mark
        with patch.object(pc, "_limit_mark", side_effect=lambda raw, *a: real(raw, *a) if raw[-1]["volume"] else 1 / 0):
            _insert(_bars("9109", [(100.0, 101.0, 99.0, 100.0, 0)] * 30, end=DAY))
            self._run()
        self.assertEqual(len(pc.payload()["codes"]), 9)

    def test_a_stock_that_breaks_halfway_is_left_out_everywhere(self):
        """日線算完、週線才壞掉的那檔：每一份都不列。只有日線列的話，後面每一檔的索引都會差一格，sig 卻一樣。"""
        self._bars_in()
        _insert(_bars("9103", _flat(29) + [(100.0, 101.0, 99.0, 100.5, 30000)], end=DAY))
        real = pc._Long.upto
        with patch.object(pc._Long, "upto", lambda long, last: 1 / 0 if long.s.C[-1] == 100.5 else real(long, last)):
            self._run()
        for day in WEEKDAYS[:3]:
            outs = [pc.payload(day, f) for f in pc.FRAMES] + [json.loads(gzip.decompress(pc.ma_blob(day, f))) for f in pc.FRAMES]
            self.assertEqual({(x["sig"], tuple(x["codes"])) for x in outs}, {(outs[0]["sig"], tuple(f"{9101 + k}" for k in range(10) if k != 2))}, day)

    def test_old_days_are_pruned(self):
        for i, day in enumerate(WEEKDAYS[:9]):
            pc._save(day, str(i), {"d": {}, "ma_d": b"{}"})
        pc.prune()
        self.assertEqual(sorted(pc._versions(), reverse=True), WEEKDAYS[:pc.KEEP_DAYS])

    def test_endpoint(self):
        client = TestClient(persistent_app.app)
        self.assertEqual(client.get("/api/hub/pick-conds").json()["status"], "warming")
        self._bars_in(days=70)
        self._run()
        got = client.get("/api/hub/pick-conds")
        body = got.json()
        self.assertEqual((got.status_code, got.headers["content-type"]), (200, "application/json"))
        self.assertEqual({k: body[k] for k in ("status", "v", "date", "tf", "complete")}, {"status": "ok", "v": 1, "date": DAY, "tf": "d", "complete": True})
        self.assertEqual((body["asOf"]["price"], body["codes"][0], body["conds"]["ma_tight_u"], body["conds"]["lamp4_u"]), (DAY, "9101", list(range(10)), []))
        self.assertEqual(set(body["asOf"]), {"price", "inst", "margin", "lend", "holder", "hedge"})
        self.assertEqual(client.get(f"/api/hub/pick-conds?date={WEEKDAYS[2]}&tf=w").json()["date"], WEEKDAYS[2])
        self.assertEqual(client.get(f"/api/hub/pick-conds?date={WEEKDAYS[3]}").json()["status"], "none")      # 太舊的不拿別天的充數
        for bad in ("date=2026-13-01", "date=abc", "tf=x", "tf=dw"):
            self.assertEqual(client.get("/api/hub/pick-conds?" + bad).status_code, 422, bad)
        with patch.dict("os.environ", {"HANSTOCK_PICK_CONDS_ENABLED": "false"}):
            self.assertEqual(client.get("/api/hub/pick-conds").json()["status"], "off")
        status = client.get("/api/hub/pick-conds/status").json()
        self.assertEqual((status["status"], status["latest"]["codes"], sorted(status["days"][DAY])),
                         ("ok", 10, ["c", "d", "etf_d", "etf_m", "etf_ma_d", "etf_ma_m", "etf_ma_w", "etf_w", "m", "ma_d", "ma_m", "ma_w", "w"]))
        self.assertIn("fi_3_u", status["latest"]["none"])

    def test_raw_endpoint(self):
        client = TestClient(persistent_app.app)
        waiting = client.get("/api/hub/pick-ma").json()
        self.assertEqual((waiting["status"], waiting["date"], waiting["codes"], waiting["rows"], waiting["fields"]), ("warming", None, [], [], pc.MA_FIELDS))
        self._bars_in(days=70)
        self._run()
        with patch.object(pc, "build_day", side_effect=AssertionError("只讀，不重算")):
            for headers in ({"accept-encoding": "gzip"}, {"accept-encoding": "identity"}):      # 存著的就是壓好的：能收 gzip 的直接給，不能的才解開
                got = client.get("/api/hub/pick-ma?tf=d", headers=headers)
                self.assertEqual((got.status_code, got.headers["content-type"], got.headers.get("content-encoding")),
                                 (200, "application/json", "gzip" if headers["accept-encoding"] == "gzip" else None))
                body = got.json()
                self.assertEqual((body["date"], body["sig"], body["codes"]), (DAY, pc.payload()["sig"], [f"{9101 + k}" for k in range(10)]))
                row = dict(zip(body["fields"], body["rows"][0]))
                self.assertEqual({k: row[k] for k in ("c", "c1", "e5", "m20", "s20", "t9", "k26", "v20", "m120", "s240_1", "e240")},
                                 {"c": 100, "c1": 100, "e5": 100, "m20": 100, "s20": 0, "t9": 100, "k26": 100, "v20": row["v"], "m120": None, "s240_1": None, "e240": None})
        self.assertEqual(client.get(f"/api/hub/pick-ma?date={WEEKDAYS[2]}&tf=w").json()["date"], WEEKDAYS[2])
        self.assertEqual(client.get(f"/api/hub/pick-ma?date={WEEKDAYS[3]}").json()["status"], "none")
        for bad in ("date=2026-13-01", "tf=x"):
            self.assertEqual(client.get("/api/hub/pick-ma?" + bad).status_code, 422, bad)
        with patch.dict("os.environ", {"HANSTOCK_PICK_CONDS_ENABLED": "false"}):
            self.assertEqual(client.get("/api/hub/pick-ma").json()["status"], "off")

    def test_a_day_is_replaced_all_at_once(self):
        """存到一半壞掉：整天還是舊的那一份，不會日線是新的、週線是舊的。"""
        self._bars_in()
        self._run()
        before, sig = pc._versions()[DAY], pc.payload()["sig"]
        _insert(_bars("9111", _flat(30), end=DAY))
        real = pc.build_day

        def broken(*a, **k):
            return {day: {**parts, "ma_m": object()} for day, parts in real(*a, **k).items()}
        with patch.object(pc, "build_day", side_effect=broken):
            self._run()
        self.assertIsNotNone(pc._state["lastError"])
        self.assertEqual({k: v for k, v in pc._versions()[DAY].items() if k != "c"}, {k: v for k, v in before.items() if k != "c"})
        self.assertEqual((pc.payload()["sig"], pc.payload(None, "w")["sig"]), (sig, sig))
        self._run()
        out = [pc.payload(None, f) for f in pc.FRAMES] + [json.loads(gzip.decompress(pc.ma_blob(None, f))) for f in pc.FRAMES]
        self.assertEqual({(x["sig"] != sig, len(x["codes"]), x["sig"] == out[0]["sig"]) for x in out}, {(True, 11, True)})

    def test_a_day_from_before_the_rules_changed(self):
        """部署完、還沒重算好的那幾分鐘：舊的照樣給，新加的條件說還沒有，原料說還在算。"""
        self._bars_in()
        self._run()
        old = pc._read(DAY, "d")
        for name in ("gate_on_u", "gate_on_d"):
            old["conds"].pop(name, None)
            old["none"].pop(name, None)
        old = {k: v for k, v in old.items() if k not in ("sig", "quad", "runs")}
        with get_connection() as connection:
            connection.execute("DELETE FROM pick_conds_daily")
        pc._save(DAY, "1|x", {"d": old})
        out = pc.payload()
        self.assertEqual((out["status"], out["sig"], out["quad"]["u"], out["runs"], out["none"]["gate_on_u"]), ("ok", None, [], {}, "這一天是規則更新前算的，還沒有這一條"))
        self.assertEqual(json.loads(gzip.decompress(pc.ma_blob(DAY)))["status"], "warming")
        self._run()
        self.assertEqual((pc.payload()["sig"] is None, json.loads(gzip.decompress(pc.ma_blob(DAY)))["status"]), (False, "ok"))

    def test_answers_are_kept_only_for_the_shown_days(self):
        self._bars_in(days=70)
        self._run()
        for _ in range(2):
            for day in WEEKDAYS[:3]:
                for frame in pc.FRAMES:
                    pc.body(day, frame)
        self.assertEqual((len(pc._bodies), pc.MAX_BODIES), (9, 18))                       # 另外一半留給 ETF
        with patch.object(pc, "_merge", side_effect=AssertionError("記著的直接回")):
            pc.body(DAY, "d")


if __name__ == "__main__":
    unittest.main()
