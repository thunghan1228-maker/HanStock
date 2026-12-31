"""老師連三買／連三賣的上榜次數（stair_streak.py）：
欄位 x＝老師現在用的條件（主力到前一個交易日連買 3 天、當天也還在買＋外資那一腳要四樓梯、投信那一腳要 10 日均線在 60 日均線上面）；
欄位 m、t、k＝以前比較寬的算法（四樓梯＋當天量 500 張以上＋外資／主力和投信／主力到前一個交易日連買 3 天以上），要跟改之前一模一樣；
漲跌用還原收盤；只讀、不問永豐。代號都是編的。"""
from __future__ import annotations

import hashlib
import json
import random
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import database
import flip_live as fv
import lamp4
import mrl_daily_live as md
import stair_streak as ss
from database import get_connection, initialize_database
from tests.test_flip_live import PREV, _bars, _dividend, _flat, _insert, _weekdays

DAYS = _weekdays(PREV, 24)                                      # 舊到新，最後一天＝PREV
UP = (101.0, 104.0, 100.0, 103.0, 30000)                        # 收 103：前面都是 101 高 → 四盞天燈
HOLD = (103.0, 103.5, 102.0, 103.0, 30000)                      # 沒亮燈：四組維持原來那一邊
DOWN = (99.0, 100.0, 96.0, 97.0, 30000)
SAG = (97.0, 98.0, 96.5, 97.0, 30000)
SHELF = (100.0, 101.0, 99.0, 100.5, 10000)                      # 收高一點點、沒過前高：四組都不亮，10 日均線會慢慢高過 60 日
SHELF_DOWN = (100.0, 101.0, 99.0, 99.5, 10000)


def _inst(code, nets, *, market="TSE", trust=0, end=PREV):
    """nets＝外資每天買賣超（股），舊到新，最後一個是 end 那天；trust＝投信（一個數字＝每天都一樣，或跟 nets 一樣長）。"""
    from chips_daily import _schema

    days = _weekdays(end, len(nets))
    trusts = trust if isinstance(trust, list) else [trust] * len(nets)
    with get_connection() as connection:
        _schema(connection)
        connection.executemany("INSERT OR REPLACE INTO institutional_daily VALUES (?,?,?,?,?,?,?,?,?,?)",
                               [(d, code, market, code, n, t, 0, n + t, "test", "") for d, n, t in zip(days, nets, trusts)])


def _market(seed=11, count=90):
    """編一個亂數市場：→ [(代號, 日K, 外資, 投信, 主力)]，日K 120 根、籌碼 24 天（最後一天＝PREV）；趨勢、連買都會持續一陣子，三類、多空都湊得到。"""
    rng, out = random.Random(seed), []

    def nets(size):
        side, row = rng.choice((-1, 1)), []
        for _ in range(24):
            side = -side if rng.random() < 0.16 else side
            row.append(0 if rng.random() < 0.05 else side * rng.randrange(1, size))
        return row

    for n in range(count):
        c, drift, bars = 100.0, rng.choice((-0.005, -0.002, 0.002, 0.005)), []
        for _ in range(120):
            o, c = c, round(c * (1 + drift + rng.uniform(-0.02, 0.02)), 1)
            bars.append((o, round(max(o, c) + 0.3, 1), round(min(o, c) - 0.3, 1), c, rng.choice((300, 499, 500, 2000, 9000))))
        out.append((str(9500 + n), bars, nets(4000), nets(3000), nets(60)))
    return out


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()[:16]


OLD_LIST = (71, "ea9019b7dde90699")                             # 加 x 之前那一版跑 _market() 的 (幾列, 指紋)


class StairStreakTests(unittest.TestCase):
    def _fetch(self, url, timeout=30):
        self.asked.append(url)
        if self.main is None:
            raise OSError("測試：主力那份讀不到")
        return self.main

    def _main(self, rows, *, end=PREV):
        """rows＝{代號: 分點主力每天幾張，舊到新，最後一個是 end 那天}。"""
        n = len(next(iter(rows.values())))
        self.main = {"status": "ok", "date": end, "days": _weekdays(end, n), "rows": rows}

    def setUp(self):
        self.main, self.asked = {"status": "ok", "date": PREV, "days": DAYS, "rows": {"9491": [0] * 24}}, []
        self.temp_dir = tempfile.TemporaryDirectory()
        self.patches = [patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db"),
                        patch.object(fv, "_names", lambda: (lambda code: "名" + code)),
                        patch("stock_groups.industry_group_codes", return_value={"9402"}),
                        patch("stock_groups.TICK_ADD_CODES", frozenset()),
                        patch("chips_daily._default_fetcher", self._fetch),
                        patch.object(md, "_snapshot_quotes", side_effect=AssertionError("不該問永豐 Snapshot")),
                        patch("pick_list_preview.live_quotes", side_effect=AssertionError("不該問永豐／證交所"))]
        for p in self.patches:
            p.start()
        initialize_database()
        self._reset()
        for code in ("9491", "9492", "9493"):                   # 每天都有成交的普通股票（交易日照它們認）
            _insert(_bars(code, _flat(119) + [UP]))
        _inst("9491", [0] * 24)                                 # 上市、上櫃每天都有法人資料
        _inst("9492", [0] * 24, market="OTC")

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()
        self._reset()

    def _reset(self):
        fv._table_ready = False
        fv._book = None
        lamp4._cache.update({"key": None, "payload": None})
        ss._cache.update({"key": None, "at": 0.0, "payload": None, "ttl": ss.CACHE_SECONDS})
        ss._main.update({"at": None, "ok": False, "days": [], "rows": {}})

    def _out(self):
        ss._cache.update({"key": None, "at": 0.0, "payload": None})
        ss._main["at"] = None
        if fv._book is None:
            self.assertIsNotNone(fv.rebuild("test"))
        return ss.payload()

    def _row(self, out, code):
        return next((dict(zip(out["fields"], r)) for r in out["rows"] if r[0] == code), None)

    def test_warming_and_off(self):
        self.assertEqual(ss.payload()["status"], "warming")
        with patch.object(fv, "enabled", return_value=False):
            self.assertEqual((ss.payload()["status"], ss.payload()["rows"]), ("off", []))

    def test_days_are_the_last_eleven_trading_days_and_the_first_is_only_a_base(self):
        out = self._out()
        self.assertEqual((out["status"], out["date"]), ("ok", PREV))
        self.assertEqual([d["date"] for d in out["days"]], DAYS[-11:])
        self.assertEqual([d["state"] for d in out["days"]], ["base"] + ["ok"] * 10)
        self.assertEqual([d["chips"] for d in out["days"]][1:], DAYS[-11:-1])   # 每一天用的是前一個交易日的法人

    def test_a_day_counts_only_with_stairs_volume_and_three_days_of_buying_up_to_the_day_before(self):
        _insert(_bars("9401", _flat(115) + [UP, HOLD, HOLD, (103.0, 103.5, 102.0, 103.0, 499), HOLD]))      # 倒數第 5 天站上四樓梯；倒數第 2 天只有 499 張
        _inst("9401", [-1000] * 18 + [5000] * 6)                                 # 外資從倒數第 6 天開始買
        row = self._row(self._out(), "9401")
        # 倒數第 5 天：到前一天只連買 1 天；第 4 天：2 天；第 3 天：3 天 → 上榜；第 2 天量不夠；最後一天上榜
        self.assertEqual(row["m"], [0] * 6 + [0, 0, 1, 0, 1])
        self.assertEqual((row["name"], row["close"], row["last"]), ("名9401", 103.0, PREV))
        self.assertEqual(row["a"][-6:], [100.0, 103.0, 103.0, 103.0, 103.0, 103.0])

    def test_todays_own_buying_does_not_matter(self):
        _insert(_bars("9401", _flat(118) + [UP, HOLD]))
        _inst("9401", [5000] * 23 + [-9000])                                     # 今天外資大賣：名單看的是到前一個交易日
        self.assertEqual(self._row(self._out(), "9401")["m"][-2:], [1, 1])
        _inst("9401", [5000] * 22 + [-1, 5000])                                  # 昨天賣一股：今天就不算
        self.assertEqual(self._row(self._out(), "9401")["m"][-2:], [1, 0])

    def test_five_hundred_lots_is_enough(self):
        _insert(_bars("9401", _flat(119) + [(101.0, 104.0, 100.0, 103.0, 500)]))
        _inst("9401", [5000] * 24)
        self.assertEqual(self._row(self._out(), "9401")["m"][-1], 1)

    def test_the_short_side_is_the_mirror_and_a_stock_can_be_on_both_lists_in_one_window(self):
        _insert(_bars("9401", _flat(114) + [DOWN, SAG, SAG, SAG, SAG, (99.0, 105.0, 98.0, 104.0, 30000)]))
        _inst("9401", [-5000] * 21 + [5000] * 3)
        row = self._row(self._out(), "9401")
        self.assertEqual(row["m"][-6:], [-1, -1, -1, -1, 0, 0])                  # 倒數第 2 天：外資到前一天連買 1 天，不再是連賣；最後一天翻多但外資只連買 2 天
        _inst("9401", [-5000] * 20 + [5000] * 4)
        self.assertEqual(self._row(self._out(), "9401")["m"][-6:], [-1, -1, -1, 0, 0, 1])

    def test_stairs_without_foreign_buying_or_the_other_way_round_are_not_listed(self):
        _insert(_bars("9401", _flat(119) + [UP]) + _bars("9403", _flat(120)) + _bars("0051", _flat(119) + [UP]))
        _inst("9403", [5000] * 24)                                               # 一直買，可是從來沒站上四樓梯
        _inst("0051", [5000] * 24)                                               # ETF 不列
        self.assertEqual(self._out()["rows"], [])

    def test_less_than_half_a_lot_counts_only_for_group_stocks_like_the_page(self):
        _insert(_bars("9401", _flat(119) + [UP]) + _bars("9402", _flat(119) + [UP]) + _bars("9404", _flat(119) + [UP]))
        for code in ("9401", "9402"):
            _inst(code, [5000] * 22 + [400, 0])                                  # 前一天只買 400 股（0 張）
        _inst("9404", [5000] * 22 + [400, 0], trust=3000)                        # 投信有買：排行裡有這一列
        out = self._out()
        self.assertEqual([r[0] for r in out["rows"] if r[2][-1]], ["9402", "9404"])

    def test_main_and_trust_buying_three_days_is_its_own_mark(self):
        _insert(_bars("9401", _flat(115) + [UP, HOLD, HOLD, HOLD, HOLD]))        # 倒數第 5 天站上四樓梯
        _inst("9401", [-2000] * 24, trust=3000)                                  # 外資一直賣、投信一直買
        self._main({"9401": [-5] * 19 + [7, 7, 7, 7, -1]})                       # 主力從倒數第 5 天開始買，最後一天翻賣
        row = self._row(self._out(), "9401")
        self.assertEqual((row["m"], row["t"]), ([0] * 11, [0] * 9 + [1, 1]))     # 倒數第 2 天：到前一天連買 3 天；最後一天：當天的主力不看
        _inst("9401", [2000] * 24, trust=3000)
        row = self._row(self._out(), "9401")
        self.assertEqual((row["m"][-5:], row["t"][-5:]), ([1] * 5, [0, 0, 0, 1, 1]))        # 兩類都有＝兩邊都標，不互相蓋掉

    def test_the_main_and_trust_mark_needs_every_one_of_its_parts(self):
        last = [0] * 21
        _insert(_bars("9401", _flat(119) + [UP]) + _bars("9404", _flat(119) + [UP]) + _bars("9405", _flat(120)) + _bars("9406", _flat(119) + [(101.0, 104.0, 100.0, 103.0, 499)])
                + _bars("9407", _flat(119) + [UP]) + _bars("9408", _flat(119) + [DOWN]) + _bars("9409", _flat(119) + [UP]) + _bars("9410", _flat(119) + [UP]))
        for code in ("9401", "9404", "9405", "9406", "9409", "9410"):
            _inst(code, [0] * 24, trust=3000)
        _inst("9407", [0] * 24)                                                  # 投信沒買
        _inst("9408", [0] * 24, trust=-3000)
        self._main({"9401": last + [1, 1, 0], "9404": last[:-1] + [5, 0, 5, 5], "9405": [9] * 24, "9406": [9] * 24, "9407": [9] * 24, "9408": [-9] * 24, "9410": [9] * 21 + [None, 9, 9]})
        out = self._out()                                                        # 9401 主力只連買 2 天、9404 中間斷一天、9405 沒站上四樓梯、9406 只有 499 張、9409 沒有主力資料、9410 有一天沒收到
        self.assertEqual({r[0]: (r[2][-1], r[6][-1]) for r in out["rows"] if r[2][-1] or r[6][-1]}, {"9408": (0, -1)})
        self._main({"9401": last[:-1] + [1, 1, 1, 0], "9410": [9] * 24})
        self.assertEqual({r[0]: (r[2][-1], r[6][-1]) for r in self._out()["rows"]}, {"9401": (0, 1), "9410": (0, 1)})

    def test_main_buying_alone_is_its_own_mark_whatever_foreign_and_trust_do(self):
        """欄位 k：只看主力；外資、投信有沒有買都不影響。跟外資同一天都有＝網頁的「主力＋外資」。"""
        last = [0] * 21
        _insert(_bars("9401", _flat(115) + [UP, HOLD, HOLD, HOLD, HOLD]) + _bars("9403", _flat(119) + [UP]) + _bars("9404", _flat(119) + [UP]) + _bars("9405", _flat(120)) + _bars("9406", _flat(119) + [(101.0, 104.0, 100.0, 103.0, 499)])
                + _bars("9407", _flat(119) + [UP]) + _bars("9408", _flat(119) + [DOWN]) + _bars("9409", _flat(119) + [DOWN]) + _bars("9410", _flat(119) + [UP]))
        _inst("9401", [-2000] * 24, trust=-3000)                                 # 外資、投信都在賣
        _inst("9403", [2000] * 24)                                               # 外資也連買；9404 沒有法人資料
        self._main({"9401": [-5] * 19 + [7, 7, 7, 7, -1], "9403": [9] * 24, "9404": [9] * 24, "9405": [9] * 24, "9406": [9] * 24, "9407": last + [1, 1, 0], "9408": [-9] * 24, "9409": [9] * 24, "9410": last[:-1] + [None, 9, 9, 9]})
        out = self._out()                                                        # 9405 沒站上四樓梯、9406 只有 499 張、9407 只連買 2 天、9409 主力買可是在空方那邊、9410 到前一天才買 2 天
        row = self._row(out, "9401")
        self.assertEqual((row["m"], row["t"], row["k"]), ([0] * 11, [0] * 11, [0] * 9 + [1, 1]))     # 倒數第 2 天：到前一天連買 3 天；最後一天：當天的主力不看
        self.assertEqual({r[0]: (r[2][-1], r[6][-1], r[7][-1]) for r in out["rows"]}, {"9401": (0, 0, 1), "9403": (1, 0, 1), "9404": (0, 0, 1), "9408": (0, 0, -1)})
        self.assertEqual(out["fields"], ["code", "name", "m", "a", "close", "last", "t", "k", "x"])      # 舊的順序不動，新的放最後

    # ------------------------------------------------------------------ 老師現在用的條件（欄位 x）

    def _x(self, out=None):
        """最後一天 x 不是 0 的：{代號: x}。"""
        out = out or self._out()
        return {r["code"]: r["x"][-1] for r in (dict(zip(out["fields"], x)) for x in out["rows"]) if r["x"][-1]}

    def _wipe(self, day, market=None):
        with get_connection() as connection:
            connection.execute("DELETE FROM institutional_daily WHERE trade_date = ?" + (" AND market = ?" if market else ""), (day, market) if market else (day,))

    def test_x_main_must_buy_three_days_up_to_the_day_before_and_still_buy_that_day(self):
        want = {"9401": ([1, 1, 1, 1], 1), "9403": ([0, 1, 1, 1], 0), "9404": ([1, 1, 1, 0], 0), "9405": ([1, 1, 1, -1], 0), "9406": ([1, 1, 1, None], 0), "9407": ([1, None, 1, 1], 0), "9408": ([-1, -1, -1, -1], 0)}
        for code in want:                                                        # 外資、四樓梯、量都過，只差主力
            _insert(_bars(code, _flat(119) + [UP]))
            _inst(code, [5000] * 24)
        self._main({c: [0] * 20 + v for c, (v, _x) in want.items()})
        out = self._out()
        self.assertEqual(self._x(out), {c: x for c, (_v, x) in want.items() if x})
        self.assertEqual({r[0]: r[2][-1] for r in out["rows"]}, dict.fromkeys(want, 1))     # 以前那一類（m）不看主力：照樣都在

    def test_x_foreign_leg_needs_three_days_that_day_the_stairs_and_volume(self):
        ok, bars = [0] * 20 + [1000] * 4, _flat(119) + [UP]
        cases = {"9401": (bars, ok, 1),
                 "9403": (bars, [0] * 21 + [1000] * 3, 0),                       # 到前一天只連買 2 天
                 "9404": (bars, ok[:-1] + [-1000], 0),                           # 當天轉賣
                 "9405": (bars, ok[:-1] + [500], 0),                             # 當天只買半張：四捨五入是 0 張
                 "9406": (bars, ok[:-1] + [501], 1),                             # 剛好一張
                 "9407": (_flat(119) + [(101.0, 104.0, 100.0, 103.0, 499)], ok, 0),
                 "9408": (_flat(119) + [(101.0, 104.0, 100.0, 103.0, 500)], ok, 1),
                 "9409": (_flat(119) + [(100.0, 102.0, 99.0, 101.0, 30000)], ok, 0),      # 剛好等於前高：沒站上，四樓梯不算
                 "9410": (_flat(110) + [SHELF] * 10, ok, 0)}                     # 10 日均線在上面也沒用：外資那一腳看四樓梯
        for code, (series, nets, _want) in cases.items():
            _insert(_bars(code, series))
            _inst(code, nets)
        _insert(_bars("9411", bars))
        _inst("9411", ok[:-1], end=DAYS[-2])                                     # 當天兩個市場都有了、可是沒有它那一列＝沒買
        self._main({c: [9] * 24 for c in (*cases, "9411")})
        self.assertEqual(self._x(), {c: w for c, (_b, _n, w) in cases.items() if w})

    def test_x_trust_leg_looks_at_the_two_averages_and_not_the_stairs(self):
        ok, up = [0] * 20 + [1000] * 4, _flat(110) + [SHELF] * 10
        cases = {"9401": (up, ok, 2),
                 "9403": (up, [0] * 21 + [1000] * 3, 0),
                 "9404": (up, ok[:-1] + [-1000], 0),
                 "9405": (up, ok[:-1] + [0], 0),
                 "9406": (_flat(59) + [SHELF] + _flat(60), ok, 0),               # 最後一天剛好 60 根都一樣高：兩條均線一樣，不算
                 "9407": (_flat(110) + [SHELF_DOWN] * 10, ok, 0),                # 10 日在 60 日下面
                 "9408": (up[-60:], ok, 2),                                      # 剛好滿 60 根
                 "9409": (_flat(58) + [UP], ok, 0),                              # 少一根（四樓梯到了也沒用）
                 "9410": (up[:-1] + [(100.0, 101.0, 99.0, 100.5, 499)], ok, 0),
                 "9411": (up[:-1] + [(100.0, 101.0, 99.0, 100.5, 500)], ok, 2),
                 "9412": (_flat(119) + [(101.0, 104.0, 100.0, 103.0, 30000)], ok, 2)}      # 四樓梯也到了：照樣只是投信那一腳
        for code, (series, nets, _want) in cases.items():
            _insert(_bars(code, series))
            _inst(code, [0] * 24, trust=nets)
        self._main({c: [9] * 24 for c in cases})
        out = self._out()
        self.assertEqual(self._x(out), {c: w for c, (_b, _n, w) in cases.items() if w})
        row = self._row(out, "9401")
        self.assertEqual((row["m"], row["t"], row["k"]), ([0] * 11,) * 3)        # 只有 x 的也列；以前那三類都要四樓梯，一律 0
        self.assertEqual(row["a"][-1], 100.5)

    def test_x_says_which_legs_are_left_after_that_day(self):
        both, sold = [0] * 20 + [1000] * 4, [0] * 20 + [1000] * 3 + [-1000]
        cases = {"9401": (both, both, 3), "9403": (sold, both, 2), "9404": (both, sold, 1), "9405": (sold, sold, 0)}
        for code, (foreign, trust, _want) in cases.items():
            _insert(_bars(code, _flat(119) + [UP]))
            _inst(code, foreign, trust=trust)
        self._main({c: [9] * 24 for c in cases})
        out = self._out()
        self.assertEqual(self._x(out), {"9401": 3, "9403": 2, "9404": 1})
        self.assertEqual({r[0]: (r[2][-1], r[6][-1], r[7][-1]) for r in out["rows"]}, dict.fromkeys(cases, (1, 1, 1)))      # 以前那三類不看當天

    def test_x_short_side_is_the_mirror(self):
        sell = [0] * 20 + [-1000] * 4
        cases = {"9401": (_flat(119) + [DOWN], sell, [0] * 24, -1), "9403": (_flat(110) + [SHELF_DOWN] * 10, [0] * 24, sell, -2), "9404": (_flat(119) + [DOWN], sell, sell, -3),
                 "9405": (_flat(119) + [DOWN], sell[:-1] + [1000], [0] * 24, 0),          # 當天翻買
                 "9406": (_flat(119) + [UP], sell, [0] * 24, 0),                          # 四樓梯是多方
                 "9407": (_flat(110) + [SHELF] * 10, [0] * 24, sell, 0),
                 "9408": (_flat(119) + [DOWN], [1000] * 24, [1000] * 24, 0)}              # 主力賣、外資投信買：不是同一邊
        for code, (series, foreign, trust, _want) in cases.items():
            _insert(_bars(code, series))
            _inst(code, foreign, trust=trust)
        self._main({c: [-9] * 24 for c in cases})
        self.assertEqual(self._x(), {c: v[-1] for c, v in cases.items() if v[-1]})

    def test_x_lists_first_and_drops_the_sellers_once_that_day_is_published(self):
        """當天的籌碼晚上才有：沒有的那一項先不看（先列），一個市場到了就先篩那個市場，都到了就只剩今天還在買的。"""
        good, sold = [0] * 20 + [1000] * 4, [0] * 20 + [1000] * 3 + [-1000]
        board = {"9401": "TSE", "9403": "TSE", "9404": "OTC", "9405": "OTC", "9406": "TSE"}
        for code, market in board.items():
            _insert(_bars(code, _flat(119) + [UP]))
            _inst(code, good if code in ("9401", "9404", "9406") else sold, market=market)
        with get_connection() as connection:
            today = [tuple(r) for r in connection.execute("SELECT * FROM institutional_daily WHERE trade_date = ?", (PREV,))]
        self._wipe(PREV)
        main = {c: [9] * 24 for c in board}
        main["9406"] = [9] * 23 + [-9]
        self._main({c: v[:-1] for c, v in main.items()}, end=DAYS[-2])           # 主力也只到前一天

        def publish(market):
            with get_connection() as connection:
                connection.executemany("INSERT OR REPLACE INTO institutional_daily VALUES (?,?,?,?,?,?,?,?,?,?)", [r for r in today if r[2] == market])

        def look():
            out = self._out()
            self.assertEqual([d["hold"] for d in out["days"][1:-1]], ["ok"] * 9)
            self.assertNotIn("hold", out["days"][0])
            self.assertEqual((out["days"][-1]["state"], out["days"][-1]["main"], {r[0] for r in out["rows"] if r[2][-1]}), ("ok", "ok", set(board)))      # 前一個交易日的都在；以前那一類不受影響
            return out["days"][-1]["hold"], sorted(self._x(out))

        self.assertEqual(look(), ("none", ["9401", "9403", "9404", "9405", "9406"]))
        publish("TSE")
        self.assertEqual(look(), ("part", ["9401", "9404", "9405", "9406"]))     # 上市轉賣的 9403 拿掉；上櫃的還沒公布，先不看
        publish("OTC")
        self.assertEqual(look(), ("part", ["9401", "9404", "9406"]))             # 法人都有了，主力還沒有
        self._main(main)
        self.assertEqual(look(), ("ok", ["9401", "9404"]))                       # 主力今天轉賣的 9406 拿掉
        self._wipe(PREV)
        self.assertEqual(look(), ("part", ["9401", "9403", "9404", "9405"]))     # 主力先到、法人還沒有
        publish("OTC")
        self.assertEqual(look(), ("part", ["9401", "9403", "9404"]))             # 只差上市的法人：還不算都看過了

    def test_x_a_past_day_uses_its_own_chips_and_its_own_averages(self):
        _insert(_bars("9401", _flat(116) + [UP, HOLD, HOLD, HOLD]))
        _inst("9401", [0] * 18 + [1000, 1000, 1000, 1000, -1000, 1000])          # 倒數第 2 天賣一天：那天轉賣拿掉，隔天連買斷了也不在
        _insert(_bars("9403", _flat(108) + [SHELF] * 10 + [(95.0, 96.0, 94.0, 95.0, 9000)] * 2))
        _inst("9403", [0] * 24, trust=2000)
        self._main({"9401": [9] * 24, "9403": [9] * 24})
        out = self._out()
        row = self._row(out, "9401")
        self.assertEqual((row["m"][-4:], row["x"][-4:]), ([0, 1, 1, 0], [0, 1, 0, 0]))
        self.assertEqual(self._row(out, "9403")["x"], [0, 2, 2, 2, 2, 2, 2, 2, 2, 0, 0])      # 第一天只當底；最後兩天 10 日掉到 60 日下面

    def test_x_averages_use_adjusted_closes(self):
        fall = [(95.0, 96.0, 94.0, 95.0, 9000)] * 9
        for code in ("9401", "9403"):
            _insert(_bars(code, _flat(110) + [SHELF] + fall))                    # 除息 5% 以後都收 95
            _inst(code, [0] * 24, trust=2000)
        _dividend("9401", _weekdays(PREV, 9)[0], 0.945)                          # 還原以後 95 比之前的 94.5 高 → 10 日在上面
        self._main({"9401": [9] * 24, "9403": [9] * 24})
        self.assertEqual(self._x(), {"9401": 2})                                 # 沒有事件的那檔：真的跌

    def test_x_a_missing_ex_dividend_event_hides_that_day(self):
        _insert(_bars("9401", _flat(110) + [SHELF] * 10))
        _inst("9401", [0] * 24, trust=2000)
        self._main({"9401": [9] * 24})
        self.assertIsNotNone(fv.rebuild("test"))
        fv._save(PREV, [], {"refMismatch": {"9401": {"ref": 90.0}}})
        row = self._row(self._out(), "9401")
        self.assertEqual((row["x"][-2:], row["a"]), ([2, 0], None))

    def test_x_without_the_main_file_or_the_day_before_nobody_is_listed(self):
        _insert(_bars("9401", _flat(118) + [UP, HOLD]))
        _inst("9401", [5000] * 24, trust=3000)
        self._reset_main(None)
        with self.assertLogs("stair_streak", level="WARNING"):
            out = self._out()
        self.assertEqual((self._x(out), [d["hold"] for d in out["days"][1:]]), ({}, ["part"] * 10))      # 沒有主力就排不出來（main＝none）
        self._main({"9401": [9] * 24})
        self.assertEqual(self._x(), {"9401": 3})
        self._wipe(DAYS[-2])
        out = self._out()
        self.assertEqual((out["days"][-1]["state"], out["days"][-1]["hold"], self._x(out)), ("none", "ok", {}))

    def test_x_equals_the_rule_worked_out_from_the_raw_numbers_and_the_old_fields_did_not_move(self):
        """亂數市場：x 另外用最笨的方法從原始資料算一次要一樣；m、t、k、a 要跟加 x 之前那一版逐字一樣（指紋是拿舊版程式跑同一份資料記下來的）。"""
        market = _market()
        for code, bars, foreign, trust, _held in market:
            _insert(_bars(code, bars))
            _inst(code, [v * 1000 for v in foreign], trust=[v * 1000 for v in trust], market="OTC" if int(code) % 3 else "TSE")
        self._main({code: held for code, *_rest, held in market})
        out = self._out()
        got = {r[0]: r[8] for r in out["rows"]}
        seen = set()
        for code, bars, foreign, trust, held in market:
            want = []
            for back in range(10, -1, -1):
                end, closes = 120 - back, [b[3] for b in bars[:120 - back]]
                stairs = [0] * 4
                for i in range(end):
                    for w, span in enumerate((13, 21, 34, 55)):
                        if i >= span and (bars[i][3] > max(b[1] for b in bars[i - span:i]) or bars[i][3] < min(b[2] for b in bars[i - span:i])):
                            stairs[w] = 1 if bars[i][3] > max(b[1] for b in bars[i - span:i]) else -1
                gap = round(sum(closes[-10:]) / 10 - sum(closes[-60:]) / 60, 9)
                x = 0
                for side in (1, -1):
                    steady = [all(v * side > 0 for v in chips[20 - back:24 - back]) for chips in (foreign, trust, held)]      # 到前一天的 3 天＋當天
                    if bars[end - 1][4] >= 500 and steady[2] and back < 10:
                        x += side * ((1 if steady[0] and stairs == [side] * 4 else 0) + (2 if steady[1] and gap * side > 0 else 0))
                want.append(x)
            self.assertEqual(got.get(code, [0] * 11), want, code)
            seen |= set(want)
        self.assertEqual(seen, {-3, -2, -1, 0, 1, 2, 3})
        old = [r[:8] for r in out["rows"] if any(r[2]) or any(r[6]) or any(r[7])]
        self.assertLess(len(old), len(out["rows"]))                              # 只有投信那一腳（沒有四樓梯）的是新多出來的列
        self.assertEqual((len(old), _digest([[{k: v for k, v in d.items() if k != "hold"} for d in out["days"]], old])), OLD_LIST)

    def test_without_the_main_file_the_foreign_list_is_unchanged_and_the_days_say_so(self):
        _insert(_bars("9401", _flat(118) + [UP, HOLD]) + _bars("9404", _flat(118) + [UP, HOLD]))
        _inst("9401", [5000] * 24, trust=3000)
        _inst("9404", [0] * 24, trust=3000)
        self._main({"9401": [9] * 24, "9404": [9] * 24})
        good = self._out()
        self.assertEqual([d.get("main") for d in good["days"]], [None] + ["ok"] * 10)
        self.assertEqual({r[0]: (r[2][-2:], r[6][-2:], r[7][-2:]) for r in good["rows"]}, {"9401": ([1, 1], [1, 1], [1, 1]), "9404": ([0, 0], [1, 1], [1, 1])})
        for bad in (None, {"status": "ok", "days": []}, {"status": "error"}, [1]):
            self._reset_main(bad)
            with self.assertLogs("stair_streak", level="WARNING"):
                out = self._out()
            self.assertEqual([d.get("main") for d in out["days"]], [None] + ["none"] * 10)
            self.assertEqual({r[0]: (r[2][-2:], r[6][-2:], r[7][-2:]) for r in out["rows"]}, {"9401": ([1, 1], [0, 0], [0, 0])})
            self.assertEqual(ss._cache["ttl"], ss.MAIN_RETRY)                    # 主力沒讀到：早一點重算
        self._reset_main({"status": "ok", "date": DAYS[-3], "days": DAYS[:-2], "rows": {"9401": [9] * 22, "9404": [9] * 22}})      # 主力還沒更新到前一個交易日
        out = self._out()
        self.assertEqual([d.get("main") for d in out["days"]][-3:], ["ok", "ok", "none"])
        self.assertEqual(self._row(out, "9404")["t"][-2:], [1, 0])

    def _reset_main(self, payload):
        self.main = payload
        ss._main.update({"at": None, "ok": False, "days": [], "rows": {}})

    def test_the_main_file_is_asked_once_in_ten_minutes_and_the_last_good_copy_is_kept(self):
        self._main({"9401": [9] * 24})
        self.assertIn("9401", ss.main_history()["rows"])
        ss.main_history()
        self.assertEqual(len(self.asked), 1)
        self.assertIn("/broker-main/hist.json?v=", self.asked[0])
        self.main, ss._main["at"] = None, ss._main["at"] - ss.CACHE_SECONDS - 1
        with self.assertLogs("stair_streak", level="WARNING"):
            self.assertIn("9401", ss.main_history()["rows"])                     # 讀不到：沿用上一份
        ss.main_history()
        self.assertEqual(len(self.asked), 2)                                     # 兩分鐘內不再問
        ss._main["at"] -= ss.MAIN_RETRY + 1
        self._main({"9402": [9] * 24})
        self.assertEqual(list(ss.main_history()["rows"]), ["9402"])

    def test_a_hanging_main_file_does_not_hold_the_foreign_list(self):
        """抓主力那份卡住：等 MAIN_WAIT 秒就先出外資那一類、兩分鐘後重算；晚到的那份下一次就用得到，中間不會再多開一條。"""
        _insert(_bars("9401", _flat(119) + [UP]))
        _inst("9401", [2000] * 24, trust=3000)
        self._main({"9401": [9] * 24})
        go, fetch = threading.Event(), self._fetch
        self.addCleanup(go.set)
        with patch.object(ss, "MAIN_WAIT", 0.05), patch("chips_daily._default_fetcher", lambda *a, **k: (go.wait(10), fetch(*a, **k))[1]):
            out = self._out()
            self.assertEqual((out["status"], ss._cache["ttl"]), ("ok", ss.MAIN_RETRY))
            self.assertEqual({d.get("main") for d in out["days"][1:]}, {"none"})
            row = self._row(out, "9401")
            self.assertEqual((row["m"][-1], row["t"][-1]), (1, 0))
            job = ss._job
            ss._cache.update({"key": None})
            ss.payload()
            self.assertIs(ss._job, job)                                          # 還在抓：不另外再開
            go.set()
            job.join(10)
        ss._cache.update({"key": None})
        self.assertEqual(self._row(ss.payload(), "9401")["t"][-1], 1)
        self.assertEqual((len(self.asked), ss._cache["ttl"]), (1, ss.CACHE_SECONDS))

    def test_the_latest_day_is_the_same_list_the_page_builds_from_lamp4_and_inst_rank(self):
        """網頁：lamp4 的 st 四個同號＋vol ≥ 500，外資看前一個交易日 inst-rank 的 fs ≥ 3。"""
        import chips_daily

        for k, code in enumerate(["94%02d" % n for n in range(10, 58)]):
            last = [UP, DOWN, HOLD, (101.0, 104.0, 100.0, 103.0, 400)][k % 4]
            _insert(_bars(code, _flat(117) + [HOLD if k % 3 else UP, SAG if k % 5 == 0 else HOLD, last]))
            _inst(code, [(-1 if (k // 8 + d) % 7 == 0 else 1) * (3000 if (k // 4) % 2 else -3000) for d in range(24)])
        out = self._out()
        rows = [dict(zip(lamp4.FIELDS, r)) for r in lamp4.payload()["rows"]]
        fs = {r["code"]: r["fs"] for r in chips_daily.inst_rank(DAYS[-2])["rows"]}
        want = {r["code"]: s for r in rows for s in (1, -1) if all(x * s > 0 for x in r["st"]) and r["vol"] >= 500 and s * fs.get(r["code"], 0) >= 3}
        self.assertGreaterEqual(min(list(want.values()).count(1), list(want.values()).count(-1)), 3, want)
        self.assertLess(len(want), 40)
        self.assertEqual({r[0]: r[2][-1] for r in out["rows"] if r[2][-1]}, want)

    def test_an_ex_dividend_day_does_not_count_as_a_fall(self):
        _insert(_bars("9401", _flat(118) + [UP, (97.85, 98.0, 97.0, 97.85, 30000)]))     # 除息 5%：收 97.85＝參考價，其實平盤
        _inst("9401", [5000] * 24)
        _dividend("9401", PREV, 0.95)
        row = self._row(self._out(), "9401")
        self.assertEqual(row["m"][-2:], [1, 1])
        self.assertAlmostEqual(row["a"][-2], row["a"][-1], places=3)
        self.assertEqual(row["close"], 97.85)

    def test_a_missing_ex_dividend_event_hides_that_day_and_the_change(self):
        _insert(_bars("9401", _flat(118) + [UP, (90.0, 91.0, 89.0, 90.0, 30000)]))
        _inst("9401", [5000] * 24)
        self.assertIsNotNone(fv.rebuild("test"))
        fv._save(PREV, [], {"refMismatch": {"9401": {"ref": 90.0}}})                      # 盤中參考價 90 跟昨收 103 對不上，事件還沒進來
        row = self._row(self._out(), "9401")
        self.assertEqual((row["m"][-2:], row["a"]), ([1, 0], None))                       # 之前那天照算；漲跌不給（那是除息不是跌）

    def test_a_day_whose_previous_trading_day_has_no_institutional_data_says_so(self):
        _insert(_bars("9401", _flat(118) + [UP, HOLD]))
        _inst("9401", [5000] * 24)
        with get_connection() as connection:
            connection.execute("DELETE FROM institutional_daily WHERE trade_date = ?", (DAYS[-2],))
            connection.execute("DELETE FROM institutional_daily WHERE trade_date = ? AND market = 'OTC'", (DAYS[-3],))
        out = self._out()
        self.assertEqual([(d["state"], d["chips"]) for d in out["days"][-3:]], [("ok", DAYS[-4]), ("part", DAYS[-3]), ("none", None)])
        self.assertEqual(self._row(out, "9401")["m"][-2:], [1, 0])

    def test_a_suspended_day_is_null_and_the_last_close_carries_its_date(self):
        bars = _bars("9401", _flat(116) + [UP, HOLD, HOLD, HOLD])
        _insert([b for b in bars if DAYS[-2] not in str(b) and PREV not in str(b)])        # 最後兩天停牌
        _inst("9401", [5000] * 24)
        row = self._row(self._out(), "9401")
        self.assertEqual((row["m"][-4:], row["a"][-2:], row["last"]), ([1, 1, 0, 0], [None, None], DAYS[-3]))

    def test_same_book_is_answered_from_cache_until_it_changes(self):
        first = self._out()
        with patch.object(ss, "build", side_effect=AssertionError("book 沒變不該重算")):
            self.assertIs(ss.payload(), first)
        _insert(_bars("9491", _flat(119) + [DOWN]))
        self.assertEqual(fv.refresh_changed(), ["9491"])
        self.assertIsNot(ss.payload(), first)

    def test_events_that_cannot_be_read_never_break_the_list(self):
        _insert(_bars("9401", _flat(119) + [UP]))
        _inst("9401", [5000] * 24)
        with patch("dividend_adjust.recent_events", side_effect=RuntimeError("db locked")), self.assertLogs("stair_streak", level="WARNING"):
            self.assertEqual(self._row(self._out(), "9401")["m"][-1], 1)

    def test_only_stocks_that_could_be_listed_keep_the_two_week_history(self):
        fv.rebuild("test")
        self.assertEqual(len(fv._book["entries"]["9491"].lamp["hist"]), lamp4.HIST_DAYS)
        shelf = _flat(110) + [SHELF] * 10
        _insert(_bars("9405", _flat(120)) + _bars("9406", shelf) + _bars("9407", [(*b[:4], 499) for b in shelf]))
        fv.rebuild("test")
        self.assertEqual(fv._book["entries"]["9405"].lamp["hist"], ())            # 四樓梯沒亮過、兩條均線一樣：不可能上榜
        self.assertEqual(len(fv._book["entries"]["9406"].lamp["hist"]), lamp4.HIST_DAYS)      # 四樓梯沒亮過，可是 10 日在 60 日上面：投信那一腳用得到
        self.assertEqual(fv._book["entries"]["9407"].lamp["hist"], ())            # 量從來不夠

    def test_the_route_returns_the_payload(self):
        import persistent_app

        with patch.object(ss, "payload", return_value={"status": "ok"}):
            self.assertEqual(persistent_app.get_stair_streak(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
