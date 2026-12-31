"""更早的日K（older_bars.py）＋條件名單的週線、月線：從假的證交所、假的鏡像一路收到算出名單，週K、月K、均線由這裡另外寫一份算法核對。
代號都是編的。這份測試自己的「真實行情」是 WORLD：每一檔從 2021-01-04（或上市那天）到 DAY 的原始日K＋還原事件。"""
from __future__ import annotations

import gzip
import json
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from fastapi.testclient import TestClient

import bars_history
import database
import dividend_adjust
import flip_live as fv
import lamp4
import older_bars as ob
import persistent_app
import pick_conds as pc
import price_adjust
from database import get_connection, initialize_database

DAY = "2026-12-24"
SEAM = "2023-10-04"                                       # bars_1d 的第一天：星期三，那一週、那個月都已經過了幾天
NIGHT = datetime(2026, 12, 24, 22, 0, tzinfo=ob.TW_TZ)     # 交易日晚上：可以抓
NOON = datetime(2026, 12, 24, 10, 0, tzinfo=ob.TW_TZ)
HOLIDAYS = {"2021-02-10", "2021-02-11", "2021-02-12", "2021-04-05", "2022-01-31", "2022-02-01", "2023-01-23", "2023-10-10", "2024-01-01"}


def all_days() -> list[str]:
    out, d = [], date(2021, 1, 4)
    while d.isoformat() <= DAY:
        if d.weekday() < 5 and d.isoformat() not in HOLIDAYS:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


DAYS = all_days()
# 代號: (市場, 上市那天, {事件日: (因子的分子, 分母, 哪一種)})。事件那天的開盤已經是換算過的價格
STOCKS = {
    "9101": ("TSE", DAYS[0], {"2022-07-14": (95, 100, "twse-dividend"), "2025-07-10": (96, 100, "shared-dividend")}),
    "9102": ("TSE", DAYS[0], {"2022-11-08": (5, 2, "twse-reduction")}),
    "9103": ("TSE", "2022-03-15", {}),
    "9104": ("TSE", "2024-05-02", {}),                                                          # 接縫以後才上市
    "9105": ("TSE", DAYS[0], {"2021-08-19": (90, 100, "twse-dividend"), "2023-10-03": (97, 100, "twse-dividend"), "2023-10-05": (94, 100, "shared-dividend")}),
    "009101": ("TSE", DAYS[0], {"2022-05-24": (1, 4, "halt"), "2023-10-12": (1, 5, "halt")}),      # ETF 分割：官方表沒有，要從日K推測；第二次停牌跨過接縫
    "9201": ("OTC", DAYS[0], {"2022-09-06": (92, 100, "tpex-dividend")}),
    "9202": ("OTC", DAYS[0], {"2021-11-16": (1, 2, "quote")}),                                    # 變更面額：只看得出漲跌是跟參考價比的
    "9203": ("OTC", DAYS[0], {"2023-03-07": (2, 1, "tpex-reduction")}),
}
HALTED = 5                                                # 減資、分割前停幾個交易日


def _halt(code: str) -> set[str]:
    out: set[str] = set()
    for day, (_a, _b, kind) in STOCKS[code][2].items():
        if "dividend" not in kind:
            at = DAYS.index(day)
            out |= set(DAYS[at - HALTED:at])
    return out


def make(code: str) -> list[tuple]:
    """[(日期, 開, 高, 低, 收, 股, 漲跌)]：兩位小數的隨機走勢；事件那天從「前收 × 因子」開始走。"""
    rnd, _market, (_m, listed, events) = random.Random(int(code)), None, STOCKS[code]
    out, last, halted = [], 40.0 + int(code) % 7 * 11, _halt(code)
    for day in DAYS:
        if day < listed or day in halted:
            continue
        a, b, _k = events.get(day, (1, 1, ""))
        ref = round(last * a / b, 2)
        o = round(ref * (1 + rnd.uniform(-0.01, 0.01)), 2)
        c = round(o * (1 + rnd.uniform(-0.03, 0.0305)), 2)
        h, lo = round(max(o, c) * 1.01, 2), round(min(o, c) * 0.99, 2)
        out.append((day, o, h, lo, c, rnd.randint(400, 9000) * 1000 + rnd.randint(0, 999), round(c - ref, 2)))
        last = c
    return out


WORLD = {code: make(code) for code in STOCKS}
BY_DAY: dict[str, dict[str, tuple]] = {}
for _code, _rows in WORLD.items():
    for _r in _rows:
        BY_DAY.setdefault(_r[0], {})[_code] = _r


def close_before(code: str, day: str) -> float:
    return [r[4] for r in WORLD[code] if r[0] < day][-1]


# ------------------------------------------------------------------ 另外寫一份：從原始行情直接算週K、月K（分數，不經過程式裡的任何函式）

def expected(code: str, frame: str, upto: str = DAY) -> list[tuple]:
    """[(開, 高, 低, 收, 量)]，還原到最新。量＝每天四捨五入成張、除以因子再四捨五入，加起來。"""
    events = {}
    for day, (a, b, kind) in STOCKS[code][2].items():
        if kind in ("halt", "quote"):
            events[day] = Fraction(a, b)
        else:                                                                                    # 官方表：參考價（兩位小數）÷ 前收
            prev = close_before(code, day)
            events[day] = Fraction(str(round(prev * a / b, 2))) / Fraction(str(prev))
    groups: dict[str, list[tuple]] = {}
    for day, o, h, lo, c, shares, _chg in WORLD[code]:
        if day > upto:
            continue
        f = Fraction(1)
        for when, factor in events.items():
            if when > day:
                f *= factor
        d = date.fromisoformat(day)
        key = "%d-%02d" % (d.year, d.month) if frame == "m" else "%d-%02d" % tuple(d.isocalendar()[:2])
        lots = (shares + 500) // 1000
        groups.setdefault(key, []).append((*(float(Fraction(str(x)) * f) for x in (o, h, lo, c)), float(lots / f)))
    return [(g[0][0], max(x[1] for x in g), min(x[2] for x in g), g[-1][3], sum(x[4] for x in g)) for g in (groups[k] for k in sorted(groups))]


# ------------------------------------------------------------------ 假的證交所、鏡像

class Sources:
    def __init__(self) -> None:
        self.asked: list[str] = []
        self.tables: list[str] = []
        self.files: list[str] = []
        self.glitch: dict[str, int] = {}                     # 哪一天前幾次回空的
        self.down = False
        self.lost_months: set[str] = set()
        self.false_closed: set[str] = set()                  # 鏡像記成休市、其實有開盤的日子
        self.no_files: set[str] = set()

    def tse(self, day: date) -> list[dict]:
        iso = day.isoformat()
        self.asked.append(iso)
        if self.down:
            raise RuntimeError("FOR SECURITY REASONS")
        if self.glitch.get(iso, 0) > 0:
            self.glitch[iso] -= 1
            return []
        return [{"stock_code": c, "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": (r[5] + 500) // 1000}
                for c, r in BY_DAY.get(iso, {}).items() if STOCKS[c][0] == "TSE"]

    @staticmethod
    def _rows(kind: str, first: str, last: str) -> list[tuple[str, str, float, float]]:
        out = []
        for code, (_m, _l, events) in STOCKS.items():
            for day, (a, b, how) in events.items():
                if how == kind and first <= day <= last:
                    prev = close_before(code, day)
                    out.append((code, day, prev, round(prev * a / b, 2)))
        return out

    def table(self, url: str, params: dict[str, str]) -> dict:
        first, last = (f"{x[:4]}-{x[4:6]}-{x[6:]}" for x in (params["startDate"], params["endDate"]))
        self.tables.append(f"{url.rsplit('/', 1)[1]} {first}")
        roc = lambda d: f"{int(d[:4]) - 1911}/{d[5:7]}/{d[8:]}"  # noqa: E731
        if "TWT49U" in url:
            rows = [("9999", first, 100.0, 99.0), *self._rows("twse-dividend", first, last)]     # 每個月都有別檔除息
            return {"fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息", "開盤競價基準"],
                    "data": [[roc(d), c, "編的", str(p), str(r), "1", "息", str(r)] for c, d, p, r in rows]}
        rows = [("9998", first, 10.0, 20.0), *self._rows("twse-reduction", first, last)] if "TWTAUU" in url else []
        return {"fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價", "減資原因"],
                "data": [[roc(d), c, "編的", str(p), str(r), "彌補虧損"] for c, d, p, r in rows]}

    def raw(self, url: str) -> bytes:
        name = url.split("/tpex/", 1)[1].split("?", 1)[0]
        self.files.append(name)
        months = sorted({d[:7] for d in DAYS} - self.lost_months)
        if name in self.no_files:
            raise HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
        if name == "quotes/index.json":
            return json.dumps({"months": {ym: {"days": sum(d[:7] == ym and d not in self.false_closed for d in DAYS), "last": max(d for d in DAYS if d[:7] == ym)} for ym in months}}).encode()
        if name.startswith("quotes/"):
            ym = name[7:14]
            days = {d: [[c, "編的", *r[1:5], r[6], r[5]] for c, r in BY_DAY[d].items() if STOCKS[c][0] == "OTC"] for d in DAYS if d[:7] == ym and d not in self.false_closed}
            return gzip.compress(json.dumps({"month": ym, "days": days, "closed": [d for d in {*HOLIDAYS, *self.false_closed} if d[:7] == ym]}).encode())
        year = name.rsplit("-", 1)[1][:4]
        if "revivt" in name:
            rows = [("9997", f"{year}-06-01", 10.0, 20.0), *self._rows("tpex-reduction", f"{year}-01-01", f"{year}-12-31")]
            return json.dumps({"fields": ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格", "減資原因"], "data": [[d, c, p, r, "x"] for c, d, p, r in rows]}).encode()
        rows = [("9996", f"{year}-06-01", 100.0, 99.0), *self._rows("tpex-dividend", f"{year}-01-01", f"{year}-12-31")]
        return json.dumps({"fields": ["除權息日期", "代號", "除權息前收盤價", "除權息參考價", "權/息"], "data": [[d, c, p, r, "除息"] for c, d, p, r in rows]}).encode()


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"), patch.object(fv, "_book", None),
                        patch.object(fv, "_names", lambda: (lambda code: "")), patch.dict(pc._state, {}), patch.dict(ob._state, {}), patch.object(ob, "_mirror_seen", ("", [])),
                        patch.object(ob, "TSE_MIN", 3), patch.object(ob, "OTC_MIN", 2), patch.object(bars_history, "target_start", lambda today=None: date(2023, 12, 24))]
        for p in self.patches:
            p.start()
        initialize_database()
        pc._bodies.clear()
        lamp4._cache.update({"key": None, "payload": None})
        self.src, self.slept = Sources(), []

    def tearDown(self) -> None:
        fv._table_ready = False
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def recent(self) -> None:
        """bars_1d 裡本來就有的：接縫那天起；兩張事件表裡本來就有的：接縫以後的除息。"""
        with get_connection() as c:
            c.executemany("INSERT INTO stocks (stock_code, stock_name, market, updated_at) VALUES (?, ?, ?, '')", [(k, "編的" + k, m) for k, (m, _l, _e) in STOCKS.items()])
            c.executemany("INSERT INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                          [(k, r[0] + "T00:00:00+00:00", *r[1:5], (r[5] + 500) // 1000) for k, rows in WORLD.items() for r in rows if r[0] >= SEAM])
        dividend_adjust.save_events([{"code": c, "date": d, "prevClose": p, "refPrice": r, "source": "twse", "note": "息"} for c, d, p, r in Sources._rows("shared-dividend", SEAM, DAY)])

    def round(self, now=NIGHT, **kw) -> str:
        return ob.run_round(now=(lambda: now) if isinstance(now, datetime) else now, tse=kw.get("tse", self.src.tse), table=self.src.table, raw=self.src.raw, sleep=self.slept.append)

    @staticmethod
    def dump(*tables: str) -> list:
        with get_connection() as c:
            return [[tuple(r) for r in c.execute(f"SELECT * FROM {t}")] for t in tables]

    def build(self) -> None:
        watcher = pc.Watcher()
        for _ in range(2):
            watcher.look(NIGHT, pause=0)

    def check_series(self) -> int:
        """每一檔的每一根週K、月K（看到最新那天、前兩個交易日）＝另外算的。回比了幾根。"""
        older, bars = pc._Older(list(STOCKS)), 0
        with get_connection() as c:
            for code in STOCKS:
                stored = fv._rows_to_bars(c.execute("SELECT bar_time, open, high, low, close, volume FROM bars_1d WHERE stock_code = ? ORDER BY bar_time DESC", (code,)).fetchall())
                whole, dates = older.joined(c, code, stored)
                self.assertEqual(dates, [r[0] for r in WORLD[code]], code)                        # 一天不少、一天不重複、上市以前沒有
                marks = pc._period_keys(dates)
                for k, frame in enumerate("wm"):
                    long = pc._Long(whole, [marks[d][k] for d in dates])
                    for back in range(3):
                        t, want = long.upto(whole.n - 1 - back), expected(code, frame, DAYS[-1 - back])
                        self.assertEqual(t.n, len(want), (code, frame, back))
                        for i, bar in enumerate(want):
                            for x, y in zip((t.O[i], t.H[i], t.L[i], t.C[i]), bar):
                                self.assertAlmostEqual(x, y, delta=2e-4 + y * 1e-6, msg=(code, frame, back, i))      # 還原價存到小數四位
                            self.assertLess(abs(t.V[i] - bar[4]), 15, (code, frame, back, i))      # 一天最多差半張
                        bars += t.n
        return bars


class WholeRunTests(Case):
    def test_from_sources_to_the_monthly_list(self) -> None:
        self.recent()
        tables = ("bars_1d", "price_adjust_events", "dividend_events", "stocks")
        price_adjust.load_events()                                                               # 先把那張表建起來
        before = self.dump(*tables)
        self.build()
        old = {(f, u): pc.payload(None, f, u) for f in pc.FRAMES for u in (False, True)}
        self.assertRegex(old["m", False]["none"]["ma_on60_u"], r"^要 60 根月K，現在最多只有 3\d 根$")
        self.src.glitch = {"2021-03-02": 1}                                                      # 有開盤、證交所那次卻回空的
        self.assertEqual((self.round(), ob.ready()), ("waiting", None))                          # 證交所說休市、鏡像說有開盤：先不收，下一輪再問
        self.build()
        self.assertEqual(pc.payload(None, "m")["sig"], old["m", False]["sig"])                   # 還沒收齊：名單不重算
        asked = len(self.src.asked)
        self.assertEqual(self.round(), "done")
        self.assertEqual(self.src.asked[asked:], ["2021-03-02"])                                 # 收過的（連休市日）都不再問
        done = ob.ready()
        self.assertEqual((done["start"], done["doubts"], done["jumps"]), ("2021-01-04", [], 0), done)
        self.assertEqual(self.dump(*tables), before)                                             # 別的功能讀的表一個字都沒動
        self.assertGreater(self.check_series(), 6000)
        self.assertEqual({(d, round(f, 4)) for d, f in ob.load_events(["009101"])["009101"]}, {("2022-05-24", 0.25), ("2023-10-12", 0.2)})     # 停牌跨過接縫的那次也認得
        # 名單：六十根月線、二百四十根週線（另外算）
        session = pc.Watcher()
        self.assertEqual([session.look(NOON, pause=0) for _ in range(3)], ["", "", ""])          # 收齊了，盤中也不重算
        self.assertEqual(pc.payload(None, "m")["sig"], old["m", False]["sig"])
        self.build()
        month, week, day = (pc.payload(None, f) for f in "mwd")
        self.assertNotEqual(month["sig"], old["m", False]["sig"])
        self.assertEqual(day["conds"], old["d", False]["conds"])                                 # 日線那一份一檔不差
        raw = {f: json.loads(gzip.decompress(pc.ma_blob(None, f))) for f in "wm"}
        for frame, out, need, field in (("m", month, 60, "m60"), ("w", week, 240, "m240")):
            up, down = [], []
            for at, code in enumerate(out["codes"]):
                closes = [b[3] for b in expected(code, frame)]
                average = sum(closes[-need:]) / need if len(closes) >= need else None
                value = raw[frame]["rows"][at][raw[frame]["fields"].index(field)]
                if average is None:
                    self.assertIsNone(value, (code, frame))
                    continue
                self.assertAlmostEqual(value / average, 1, places=4)
                (up if closes[-1] > average else down).append(at)
            self.assertEqual((out["conds"][f"ma_on{need}_u"], out["conds"][f"ma_on{need}_d"]), (up, down), frame)
            self.assertGreater(len(up + down), 4)
        self.assertEqual(month["none"]["ma_on120_u"], "要 120 根月K，現在最多只有 72 根")          # 兩年、二十年的照實寫
        self.assertEqual(month["none"]["ma_on240_u"], "要 240 根月K，現在最多只有 72 根")
        self.assertIn("ma_on60_u", pc.payload(None, "m", True)["conds"])                         # ETF 專區也一樣
        self.assertIn("lamp_stair_u", month["conds"])
        looked = pc.Watcher()
        self.assertEqual([looked.look(NIGHT, pause=0) for _ in range(2)], ["", ""])              # 只重算一次

    def test_days_dropped_from_the_table_are_kept_here(self) -> None:
        """bars_1d 只留最近八百天：刪掉以前這裡已經抄好；快用完自己再抄一段，不連外、版本不變、結果不變。"""
        self.recent()
        with patch.object(ob, "HANDOVER_DAYS", 60), patch.object(ob, "HANDOVER_LOW", 20):
            self.assertEqual(self.round(), "done")
            first = ob.ready()
            asked = (len(self.src.asked), len(self.src.tables), len(self.src.files))
            for cut in (45, 90, 130):
                with get_connection() as c:
                    c.execute("DELETE FROM bars_1d WHERE bar_time < ?", (DAYS[DAYS.index(SEAM) + cut],))
                self.check_series()
                self.assertEqual(self.round(), "done")
            again = ob.ready()
            self.check_series()
        self.assertEqual((len(self.src.asked), len(self.src.tables), len(self.src.files)), asked)
        self.assertEqual(again["version"], first["version"])
        self.assertGreater(again["until"], first["until"])

    def test_a_gap_is_refetched(self) -> None:
        """服務停太久、抄的那一段用完了還沒再抄：中間少的日子回去問來源，補好才算收齊。"""
        self.recent()
        with patch.object(ob, "HANDOVER_DAYS", 10), patch.object(ob, "HANDOVER_LOW", 5):
            self.assertEqual(self.round(), "done")
            with get_connection() as c:
                c.execute("DELETE FROM bars_1d WHERE bar_time < ?", (DAYS[DAYS.index(SEAM) + 30],))
            self.src.asked.clear()
            self.round()
        at = DAYS.index(SEAM)
        self.assertEqual([d for d in self.src.asked if d in DAYS], DAYS[at + 10:at + 30])
        self.check_series()

    def test_a_gap_is_never_listed(self) -> None:
        """抄的那一段用完了（關掉太久）：補好以前，週線、月線照舊只用 bars_1d 的，不可以拿中間缺一段的去算。"""
        self.recent()
        cut = DAYS[DAYS.index(SEAM) + 100]
        with patch.object(ob, "HANDOVER_DAYS", 10), patch.object(ob, "HANDOVER_LOW", 5):
            self.build()
            with get_connection() as c:
                c.execute("DELETE FROM bars_1d WHERE bar_time < ?", (cut,))
            alone = pc.build_day([DAY], pause=0)[DAY]                                            # 沒有更早的日K 時的結果
            with get_connection() as c:
                c.executemany("INSERT OR IGNORE INTO bars_1d (stock_code, bar_time, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                              [(k, r[0] + "T00:00:00+00:00", *r[1:5], (r[5] + 500) // 1000) for k, rows in WORLD.items() for r in rows if r[0] >= SEAM])
            self.assertEqual(self.round(), "done")
            self.assertTrue(ob.version())
            self.assertGreater(pc.build_day([DAY], pause=0)[DAY]["m"]["conds"].keys(), alone["m"]["conds"].keys())
            with get_connection() as c:
                c.execute("DELETE FROM bars_1d WHERE bar_time < ?", (cut,))
            self.assertEqual(ob.version(), "")
            self.assertEqual(pc.build_day([DAY], pause=0)[DAY], alone)
            self.src.asked.clear()
            self.assertEqual(self.round(), "done")                                               # 缺口比接縫晚好幾個月，一樣補得回來
        self.assertEqual([d for d in self.src.asked if d in DAYS], DAYS[DAYS.index(SEAM) + 10:DAYS.index(cut)])
        self.assertTrue(ob.version())
        self.check_series()

    def test_the_mirror_comes_months_later(self) -> None:
        """鏡像很晚才回補：那時候 bars_1d 開頭已經刪掉好幾個月，刪掉的那一段兩個市場都要補到。"""
        self.recent()
        self.src.lost_months = {"2021-05"}
        self.assertEqual(self.round(), "waiting")
        with get_connection() as c:
            c.execute("DELETE FROM bars_1d WHERE bar_time < ?", (DAYS[DAYS.index(SEAM) + 70],))
        self.src.lost_months = set()
        self.assertEqual(self.round(), "done")
        self.assertEqual(ob.status()["otc"]["left"], 0)
        self.check_series()

    def test_switched_off(self) -> None:
        """HANSTOCK_OLDER_BARS_ENABLED=false：收齊了也不用，名單回到只用 bars_1d 的樣子。"""
        self.recent()
        alone = pc.build_day([DAY], pause=0)[DAY]
        self.assertEqual(self.round(), "done")
        with patch.dict("os.environ", {"HANSTOCK_OLDER_BARS_ENABLED": "false"}):
            self.assertEqual((ob.version(), pc.build_day([DAY], pause=0)[DAY]), ("", alone))
        self.assertTrue(ob.version())


class PolitenessTests(Case):
    def test_only_outside_the_session(self) -> None:
        for hh, mm, ok in ((7, 29, True), (7, 30, False), (9, 0, False), (13, 40, False), (17, 59, False), (18, 0, True), (23, 0, True)):
            self.assertEqual(ob.may_fetch(datetime(2026, 12, 24, hh, mm, tzinfo=ob.TW_TZ)), ok, (hh, mm))
        self.assertTrue(ob.may_fetch(datetime(2026, 12, 25, 10, 0, tzinfo=ob.TW_TZ)))              # 行憲紀念日不開盤
        self.recent()
        self.assertEqual((self.round(NOON), self.src.asked, self.src.files, self.src.tables), ("quiet", [], [], []))

    def test_stops_when_the_morning_comes_and_goes_on_later(self) -> None:
        self.recent()
        clock = iter([NIGHT] * 12)
        self.assertEqual(self.round(lambda: next(clock, NOON)), "quiet")
        got = len(self.src.asked)
        self.assertTrue(0 < got < 12)
        self.assertEqual(self.round(), "done")
        self.assertEqual(len(self.src.asked), len(set(self.src.asked)))                          # 接著補，問過的不重問

    def test_gives_up_politely(self) -> None:
        self.recent()
        self.src.down = True
        self.assertEqual((self.round(), len(self.src.asked)), ("stopped", ob.STOP_STREAK))
        self.assertGreaterEqual(max(self.slept), 60)
        self.assertIn("FOR SECURITY REASONS", ob.status()["lastError"])
        self.assertIsNone(ob.ready())

    def test_waits_while_the_three_year_backfill_runs(self) -> None:
        self.recent()
        self.assertTrue(bars_history._run_lock.acquire(blocking=False))
        seen = []

        def sleep(seconds: float) -> None:
            seen.append((seconds, len(self.src.files)))
            if len(seen) == 3:
                bars_history._run_lock.release()

        ob.run_round(now=lambda: NIGHT, tse=self.src.tse, table=self.src.table, raw=self.src.raw, sleep=sleep)
        self.assertEqual(seen[:3], [(15.0, 0)] * 3)                                              # 等的時候一個請求都沒送

    def test_waits_for_the_three_year_backfill_to_finish(self) -> None:
        with patch.object(bars_history, "target_start", lambda today=None: date(2023, 1, 1)):    # bars_1d 還沒補到三年前
            self.recent()
            self.assertEqual((self.round(), self.src.asked), ("waiting", []))
        self.assertIsNone(ob.status()["seam"])

    def test_missing_mirror_months_are_named_and_the_rest_goes_on(self) -> None:
        self.recent()
        self.src.lost_months, self.src.no_files = {"2021-05", "2021-06"}, {"actions/exdiv-2021.json"}
        self.assertEqual((self.round(), ob.ready()), ("waiting", None))
        out = TestClient(persistent_app.app).get("/api/hub/bars-history/status").json()["older"]
        self.assertEqual((out["otcMissing"], out["tse"]["left"], out["otc"]["left"] > 700, out["events"]["total"] - out["events"]["done"]), (["2021-05", "2021-06"], 0, True, 1))
        self.assertEqual([x for x in self.src.files if x.startswith("quotes/2")], [])              # 少月份就不整批讀
        self.assertEqual(ob.version(), "")
        self.src.lost_months, self.src.no_files = set(), set()                                   # 鏡像補好了
        self.assertEqual(self.round(), "done")
        self.assertEqual(TestClient(persistent_app.app).get("/api/hub/bars-history/status").json()["older"]["ready"]["start"], "2021-01-04")
        self.check_series()

    def test_a_day_nobody_can_settle(self) -> None:
        """證交所一直說沒資料、上櫃有開盤：問三次為止，列在 doubts，太多天就不算收齊。"""
        self.recent()
        self.src.glitch = {"2021-03-02": 99}
        self.assertEqual([self.round() for _ in range(3)], ["waiting", "waiting", "done"])
        self.assertEqual((self.src.asked.count("2021-03-02"), ob.ready()["doubts"]), (3, ["2021-03-02"]))

    def test_a_day_the_mirror_wrongly_calls_closed(self) -> None:
        """反過來：證交所有資料、鏡像記成休市。鏡像補好以後要讀得到，不可以記一次休市就不再看。"""
        self.recent()
        self.src.false_closed = {"2021-03-02"}
        self.assertEqual(self.round(), "waiting")
        self.src.false_closed = set()
        self.assertEqual((self.round(), ob.ready()["doubts"], self.src.asked.count("2021-03-02")), ("done", [], 1))
        self.check_series()

    def test_a_doubt_is_settled_when_the_mirror_is_mended_later(self) -> None:
        """鏡像一直記成休市：問三次先收（列在 doubts）；之後鏡像補好了，自己再讀那一天、名單換新的版本，不用動資料庫。"""
        self.recent()
        self.src.false_closed = {"2021-03-02"}
        self.assertEqual([self.round() for _ in range(3)], ["waiting", "waiting", "done"])
        first, asked = ob.ready(), len(self.src.files)
        self.assertEqual(first["doubts"], ["2021-03-02"])
        self.assertEqual((self.round(), self.src.files[asked:]), ("done", ["quotes/index.json"]))   # 鏡像沒有變：只看一眼目錄
        self.assertEqual(ob.ready(), first)
        self.src.false_closed = set()
        self.assertEqual((self.round(), ob.ready()["doubts"], self.src.asked.count("2021-03-02")), ("done", [], 1))
        self.assertNotEqual(ob.version(), first["version"])
        self.check_series()
        asked = len(self.src.files)
        self.assertEqual((self.round(), len(self.src.files)), ("done", asked))                   # 沒有對不上的日子了：不再連外

    def test_too_many_doubts(self) -> None:
        self.recent()
        self.src.glitch = {d: 99 for d in DAYS[40:46]}
        self.assertEqual({self.round() for _ in range(5)}, {"waiting"})


class ParseTests(unittest.TestCase):
    FIELDS = ["證券代號", "證券名稱", "成交股數", "開盤價", "最高價", "最低價", "收盤價"]

    def _payload(self, n: int, **more) -> dict:
        return {"stat": "OK", "date": "20210315", "tables": [{"fields": self.FIELDS, "data": [[f"{9400 + i}", "編的", "1,500", "10.05", "10.1", "10", "10.05"] for i in range(n)]}], **more}

    def test_what_counts_as_a_day(self) -> None:
        day = date(2021, 3, 15)
        rows = ob.fetch_tse_day(day, lambda url, params: self._payload(600))
        self.assertEqual((len(rows), rows[0]["close"], rows[0]["volume"]), (600, 10.05, 2))
        self.assertEqual(ob.fetch_tse_day(day, lambda url, params: {"stat": "很抱歉，沒有符合條件的資料!"}), [])
        for bad in (self._payload(600, date="20210316"), self._payload(30), [], {"stat": "OK", "tables": [{"fields": ["別的"], "data": [["1"]]}]}):
            with self.assertRaises(ValueError):
                ob.fetch_tse_day(day, lambda url, params: bad)

    def test_nothing_is_lost_when_stored(self) -> None:
        rows = [("9101", 0.01, 6123.45, 9.9999, 10.05, 0), ("0091ZB", 14.07, 14.11, 14.0, 14.1, 4_000_000)]
        n, blob = ob._pack_day(rows)
        import zlib
        from array import array
        self.assertEqual(n, 2)
        self.assertEqual(sorted(zlib.decompress(blob).decode().split("\n")), sorted(["9101,100,61234500,99999,100500,0", "0091ZB,140700,141100,140000,141000,4000000"]))
        columns = [array(k, x) for k, x in zip(ob.COLUMNS, ([7674, 8000], [1, 2], [3, 4], [5, 6], [7, 4_000_000_000], [0, 9]))]
        self.assertEqual(ob._unpack_stock(2, ob._pack_stock(columns)), columns)


if __name__ == "__main__":
    unittest.main()
