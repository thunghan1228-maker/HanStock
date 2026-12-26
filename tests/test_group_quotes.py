"""證交所報價代抓（tw-groups 首頁的報價中心）：分段同時抓、5 秒共用、30 秒內先給舊的背景再抓、每檔留最新一筆
（舊主機回的舊資料不蓋掉新的）、部分失敗照回、全部失敗丟例外、端點。"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import brew_launch_history as module
import database
import persistent_app


def mis_fetcher(fail_codes: set[str] | None = None, calls: list[str] | None = None, price: str = "101", clock: str = "09:44:55"):
    """假的證交所：每檔上市、昨收 100、成交 101（2330 沒成交只剩委買 = 漲停價 110）；fail_codes 裡的代號那一段整段失敗。"""
    lock = threading.Lock()

    def fetch(url: str):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        channels = query["ex_ch"][0].split("|")
        codes = [c.split("_")[1].replace(".tw", "") for c in channels if c.startswith("tse_")]
        with lock:
            if calls is not None:
                calls.append(",".join(codes))
        if fail_codes and fail_codes & set(codes):
            raise TimeoutError("timed out")
        items = []
        for code in codes:
            if code == "2330":
                items.append({"c": code, "n": "台積電", "z": "-", "b": "110_109.5_", "a": "-", "y": "100", "o": "102", "v": "5000",
                              "u": "110", "w": "90", "d": "20261006", "t": "09:45:00"})
            else:
                items.append({"c": code, "n": "股" + code, "z": price, "y": "100", "o": "100.5", "v": "800", "u": "110", "w": "90",
                              "d": "20261006", "t": clock})
        return {"msgArray": items}

    return fetch


class GroupQuotesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        database.initialize_database()
        module._reset_group_quotes()
        self.open_patch = patch.object(module, "_market_open", return_value=True)   # 測盤中的 5 秒／30 秒
        self.open_patch.start()
        # 2026-11-23：main 的 CI 剛好在交易日 08:41 跑，沒給時間的 overlay_realtime_ticks 用「現在」判斷落在盤前試撮時段，
        # 走了試撮那條路，4 個測試失敗。沒給時間的一律當作不在盤前時段；有給時間的（測盤前那幾個）照舊用真的判斷。
        real_window = module._preopen_window
        self.preopen_patch = patch.object(module, "_preopen_window", side_effect=lambda now=None: real_window(now) if now is not None else False)
        self.preopen_patch.start()

    def tearDown(self) -> None:
        self.preopen_patch.stop()
        self.open_patch.stop()
        module._reset_group_quotes()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_quotes_fields_and_cache(self) -> None:
        calls: list[str] = []
        codes = ",".join(str(1000 + i) for i in range(170)) + ",2330, 2330 ,bad!,12"
        payload = module.group_quotes_payload(codes, fetcher=mis_fetcher(calls=calls))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(len(calls), 3)                                   # 171 檔 → 80／80／11 三段
        self.assertEqual((payload["missing"], payload["failedChunks"]), (0, 0))
        self.assertEqual((payload["quoteDate"], payload["quoteTime"]), ("2026-10-06", "09:45:00"))
        q = payload["quotes"]["1000"]
        self.assertEqual((q["price"], q["prevClose"], q["change"], q["open"], q["volume"], q["name"]), (101.0, 100.0, 1.0, 100.5, 800, "股1000"))
        self.assertAlmostEqual(q["changePercent"], 1.0)
        tsmc = payload["quotes"]["2330"]
        self.assertEqual((tsmc["price"], tsmc["limitUp"], tsmc["name"]), (110.0, True, "台積電"))   # 沒成交：用委買（漲停鎖死）
        again = module.group_quotes_payload(codes, fetcher=mis_fetcher(calls=calls))
        self.assertIs(again, payload)                                     # 5 秒內同一批：不再打證交所
        self.assertEqual(len(calls), 3)

    def test_stale_while_refresh_and_keep_newest(self) -> None:
        codes = "1000,1001"
        first = module.group_quotes_payload(codes, fetcher=mis_fetcher(price="101", clock="09:45:10"))
        key = "1000,1001"
        at, payload = module._group_quotes_cache["payloads"][key]
        module._group_quotes_cache["payloads"][key] = (at - 10, payload)     # 10 秒前的：先給舊的、背景抓
        calls: list[str] = []
        got = module.group_quotes_payload(codes, fetcher=mis_fetcher(calls=calls, price="105", clock="09:45:30"))
        self.assertIs(got, first)
        module._group_quotes_cache["threads"].get(key) and module._group_quotes_cache["threads"][key].join(5)
        for _ in range(50):
            if module._group_quotes_cache["payloads"][key][1] is not first:
                break
            threading.Event().wait(0.05)
        fresh = module.group_quotes_payload(codes, fetcher=mis_fetcher())
        self.assertEqual((fresh["quotes"]["1000"]["price"], fresh["quoteTime"]), (105.0, "09:45:30"))
        self.assertEqual(len(calls), 1)
        # 舊主機回比較舊的資料（09:44:00、價格 99）：不蓋掉 09:45:30 那筆
        at, payload = module._group_quotes_cache["payloads"][key]
        module._group_quotes_cache["payloads"][key] = (at - 60, payload)     # 超過 30 秒：等這次抓完
        older = module.group_quotes_payload(codes, fetcher=mis_fetcher(price="99", clock="09:44:00"))
        self.assertEqual((older["quotes"]["1000"]["price"], older["quoteTime"]), (105.0, "09:45:30"))
        self.assertIsNot(older, fresh)
        # 跨日：1001 那段今天沒抓到，不拿昨天那筆冒充今天
        def next_day(url: str):
            data = mis_fetcher(price="120", clock="09:01:00")(url)
            data["msgArray"] = [dict(i, d="20261007") for i in data["msgArray"] if i["c"] == "1000"]
            return data
        module._group_quotes_cache["payloads"].clear()
        nd = module.group_quotes_payload(codes, fetcher=next_day)
        self.assertEqual((sorted(nd["quotes"]), nd["quoteDate"], nd["missing"]), (["1000"], "2026-10-07", 1))

    def test_no_trade_no_book_does_not_overwrite_limit_up_price(self) -> None:
        # 2026-10-13 廣寰科：漲停鎖死（委買＝漲停價 110），之後某一輪證交所回「沒成交、也沒有委買委賣」，
        # 只能退回開盤價 102——不能蓋掉漲停價，量照樣更新。
        def locked(url: str):
            return {"msgArray": [{"c": "3287", "n": "廣寰科", "z": "-", "b": "110_", "a": "-", "y": "100", "o": "102", "v": "4000",
                                  "u": "110", "w": "90", "d": "20261013", "t": "10:31:00"}]}

        def empty_book(url: str):
            return {"msgArray": [{"c": "3287", "n": "廣寰科", "z": "-", "b": "-", "a": "-", "y": "100", "o": "102", "v": "4145",
                                  "u": "110", "w": "90", "d": "20261013", "t": "10:51:00"}]}

        first = module.group_quotes_payload("3287", fetcher=locked)["quotes"]["3287"]
        self.assertEqual((first["price"], first["limitUp"]), (110.0, True))
        module._group_quotes_cache["payloads"].clear()
        later = module.group_quotes_payload("3287", fetcher=empty_book)["quotes"]["3287"]
        self.assertEqual((later["price"], later["limitUp"], later["volume"]), (110.0, True, 4145))
        # 一開始就只拿得到開盤價（沒有更早的資料）：照舊用開盤價，之後有委買委賣就換掉
        module._reset_group_quotes()
        only = module.group_quotes_payload("3287", fetcher=empty_book)["quotes"]["3287"]
        self.assertEqual((only["price"], only["limitUp"]), (102.0, False))
        module._group_quotes_cache["payloads"].clear()

        def locked_later(url: str):
            data = locked(url)
            data["msgArray"][0]["t"] = "10:52:00"
            return data

        fixed = module.group_quotes_payload("3287", fetcher=locked_later)["quotes"]["3287"]
        self.assertEqual((fixed["price"], fixed["limitUp"]), (110.0, True))

    def test_off_hours_windows(self) -> None:
        # 收盤後：快取 2 分鐘內直接給、12 小時內先給舊的再背景抓（不讓每次都等 10 秒重抓）
        from datetime import datetime as dt

        self.open_patch.stop()
        try:
            self.assertFalse(module._market_open(dt(2026, 10, 12, 23, 30, tzinfo=module.TW_TZ)))
            self.assertTrue(module._market_open(dt(2026, 10, 12, 10, 0, tzinfo=module.TW_TZ)))
            self.assertFalse(module._market_open(dt(2026, 10, 11, 10, 0, tzinfo=module.TW_TZ)))   # 週日
            with patch.object(module, "_market_open", return_value=False):
                codes = "1000,1001"
                first = module.group_quotes_payload(codes, fetcher=mis_fetcher())
                key = "1000,1001"
                at, payload = module._group_quotes_cache["payloads"][key]
                module._group_quotes_cache["payloads"][key] = (at - 90, payload)   # 90 秒前：收盤後還算新
                calls: list[str] = []
                self.assertIs(module.group_quotes_payload(codes, fetcher=mis_fetcher(calls=calls)), first)
                self.assertEqual(calls, [])
                module._group_quotes_cache["payloads"][key] = (at - 3600, payload)   # 一小時前：先給舊的、背景抓
                self.assertIs(module.group_quotes_payload(codes, fetcher=mis_fetcher(calls=calls)), first)
                th = module._group_quotes_cache["threads"].get(key)
                th and th.join(5)
                self.assertEqual(len(calls), 1)
        finally:
            self.open_patch.start()

    def test_partial_and_total_failure(self) -> None:
        codes = ",".join(str(1000 + i) for i in range(160))
        partial = module.group_quotes_payload(codes, fetcher=mis_fetcher(fail_codes={"1000"}))
        self.assertEqual((partial["failedChunks"], partial["missing"], len(partial["quotes"])), (1, 80, 80))
        module._reset_group_quotes()
        with self.assertRaises(RuntimeError):
            module.group_quotes_payload(codes, fetcher=mis_fetcher(fail_codes={"1000", "1080"}))
        with self.assertRaises(ValueError):
            module.group_quotes_payload(" ,bad!")

    def test_endpoint(self) -> None:
        client = TestClient(persistent_app.app)
        self.assertEqual(client.get("/api/hub/group-quotes?codes=").status_code, 400)
        with patch.object(module, "_default_fetcher", mis_fetcher()):
            ok = client.get("/api/hub/group-quotes?codes=2330,2317")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(sorted(ok.json()["quotes"]), ["2317", "2330"])
        module._reset_group_quotes()
        with patch.object(module, "_default_fetcher", mis_fetcher(fail_codes={"2330"})):
            down = client.get("/api/hub/group-quotes?codes=2330,2317")
        self.assertEqual(down.status_code, 502)
        self.assertIn("證交所報價抓不到", down.json()["error"])


    # ---- 逐筆成交蓋過證交所那份（2026-10-21 使用者：新鉅科漲回去了，刀劍空一兩分鐘後才消掉）----
    @staticmethod
    def _tick(code: str, close: float, total_volume: int, clock: str = "09:46:10", day: str = "2026-10-06", **extra):
        return {"code": code, "close": close, "open": 100.5, "total_volume": total_volume, "tick_time": f"{day}T{clock}.123456+08:00",
                "simtrade": False, "intraday_odd": False, "suspend": False, **extra}

    def test_overlay_newer_tick_wins(self) -> None:
        payload = module.group_quotes_payload("1000,1001,1002,1003", fetcher=mis_fetcher())   # 昨收 100、成交 101、量 800、09:44:55
        before = {c: dict(q) for c, q in payload["quotes"].items()}
        ticks = {
            "1000": self._tick("1000", 103.5, 830),                    # 量比較多＝比較新：蓋上去
            "1001": self._tick("1001", 99.0, 800),                     # 量一樣＝同一盤，維持證交所
            "1002": self._tick("1002", 99.0, 790),                     # 量比較少＝比較舊
            "1003": self._tick("1003", 99.0, 900, day="2026-10-05"),   # 昨天的成交（盤前還留著）不蓋
        }
        got = module.overlay_realtime_ticks(payload, ticks)
        self.assertEqual(payload["quotes"], before)                    # 快取裡那份不能被改
        one = got["quotes"]["1000"]
        self.assertEqual((one["price"], one["change"], one["volume"]), (103.5, 3.5, 830))
        self.assertAlmostEqual(one["changePercent"], 3.5)
        self.assertEqual(one["name"], "股1000")
        for code in ("1001", "1002", "1003"):
            self.assertEqual(got["quotes"][code], before[code])
        self.assertEqual((got["realtimeTicks"], got["quoteTime"]), (1, "09:46:10"))

    def test_day_high_and_low(self) -> None:
        # 2026-12-26 例行檢查：283「今天最高漲幅」要用最高價，後端代抓的報價原本沒有這兩欄
        base = mis_fetcher()

        def fetch(url: str):
            out = base(url)
            for item in out["msgArray"]:
                if item["c"] != "1002":
                    item.update({"h": "108", "l": "99.5"})
            return out

        payload = module.group_quotes_payload("1000,1001,1002", fetcher=fetch)
        edges = {c: (q["high"], q["low"]) for c, q in payload["quotes"].items()}
        self.assertEqual(edges, {"1000": (108.0, 99.5), "1001": (108.0, 99.5), "1002": (None, None)})
        ticks = {"1000": self._tick("1000", 103.5, 830, high=109.0, low=99.0), "1002": self._tick("1002", 103.5, 830)}
        got = module.overlay_realtime_ticks(payload, ticks)["quotes"]
        self.assertEqual([(got[c]["high"], got[c]["low"]) for c in ("1000", "1001", "1002")], [(109.0, 99.0), (108.0, 99.5), (103.5, 103.5)])
        trial = module.overlay_realtime_ticks(payload, {"1000": self._sim("1000", 104.0, 4.0)}, now=self._at(8, 45))["quotes"]
        self.assertEqual((trial["1000"]["high"], trial["1000"]["low"]), (None, None))      # 盤前是試撮，還沒有最高最低
        self.assertEqual(module._day_edge(max, None, 0, "x"), None)

    def test_overlay_skips_auction_odd_lot_and_off_hours(self) -> None:
        payload = module.group_quotes_payload("1000,1001,1002", fetcher=mis_fetcher())
        ticks = {
            "1000": self._tick("1000", 103.5, 830, simtrade=True),
            "1001": self._tick("1001", 103.5, 830, intraday_odd=True),
            "1002": self._tick("1002", 103.5, 830, suspend=True),
        }
        self.assertIs(module.overlay_realtime_ticks(payload, ticks), payload)
        self.assertIs(module.overlay_realtime_ticks(payload, None), payload)
        with patch.object(module, "_market_open", return_value=False):
            good = {"1000": self._tick("1000", 103.5, 830)}
            self.assertIs(module.overlay_realtime_ticks(payload, good), payload)

    def test_overlay_limit_flags(self) -> None:
        payload = module.group_quotes_payload("2330,1000", fetcher=mis_fetcher())   # 2330 鎖在漲停 110、1000 成交 101
        ticks = {
            "2330": self._tick("2330", 109.5, 5100),    # 漲停打開：旗標要拿掉
            "1000": self._tick("1000", 110.0, 830),     # 剛鎖上漲停：要補上旗標
        }
        got = module.overlay_realtime_ticks(payload, ticks)["quotes"]
        self.assertFalse(got["2330"]["limitUp"])
        self.assertTrue(got["1000"]["limitUp"])
        self.assertFalse(got["1000"]["limitDown"])

    def test_endpoint_overlays_ticks(self) -> None:
        class FakeService:
            def get_stock_quotes(self, codes):
                return {"2317": GroupQuotesTests._tick("2317", 104.0, 850)}

        client = TestClient(persistent_app.app)
        with patch.object(module, "_default_fetcher", mis_fetcher()), patch.object(persistent_app, "get_quote_service", return_value=FakeService()):
            got = client.get("/api/hub/group-quotes?codes=2330,2317").json()
        self.assertEqual(got["quotes"]["2317"]["price"], 104.0)
        self.assertEqual(got["quotes"]["2330"]["price"], 110.0)
        module._reset_group_quotes()

        def boom():
            raise RuntimeError("Shioaji 沒登入")

        with patch.object(module, "_default_fetcher", mis_fetcher()), patch.object(persistent_app, "get_quote_service", side_effect=boom):
            fallback = client.get("/api/hub/group-quotes?codes=2330,2317").json()
        self.assertEqual(fallback["quotes"]["2317"]["price"], 101.0)   # 逐筆拿不到就維持證交所那份


    # ---- 盤前撮合（2026-10-22 使用者：用即時價選股的功能從盤前試撮開始就要算；2026-11-02 起 08:30 開始，原本 08:40）----
    @staticmethod
    def _sim(code: str, close: float, chg: float, clock: str = "08:41:05", day: str = "2026-10-06", **extra):
        return {"code": code, "close": close, "price_chg": chg, "total_volume": 0, "tick_time": f"{day}T{clock}.000000+08:00",
                "simtrade": True, "intraday_odd": False, "suspend": False, **extra}

    @staticmethod
    def _at(hour: int, minute: int):
        from datetime import datetime as dt

        return dt(2026, 10, 6, hour, minute, tzinfo=module.TW_TZ)   # 2026-10-06 是週二

    def test_preopen_window(self) -> None:
        self.assertFalse(module._preopen_window(self._at(8, 29)))
        self.assertTrue(module._preopen_window(self._at(8, 30)))
        self.assertTrue(module._preopen_window(self._at(8, 59)))
        self.assertFalse(module._preopen_window(self._at(9, 0)))
        from datetime import datetime as dt

        self.assertFalse(module._preopen_window(dt(2026, 10, 11, 8, 50, tzinfo=module.TW_TZ)))   # 週日

    def test_overlay_preopen_uses_trial_match_price(self) -> None:
        payload = module.group_quotes_payload("1000,1001,1002,1003", fetcher=mis_fetcher())   # 昨收 100
        before = {c: dict(q) for c, q in payload["quotes"].items()}
        ticks = {
            "1000": self._sim("1000", 104.0, 4.0),                      # 試算 +4%：蓋上去
            "1001": self._sim("1001", 110.0, 10.0),                     # 試算漲停
            "1002": self._sim("1002", 103.0, 3.0, day="2026-10-05"),    # 昨天的試撮不算
            "1003": {**self._sim("1003", 103.0, 3.0), "simtrade": False},   # 真的成交（盤前不該有）不當試撮
        }
        got = module.overlay_realtime_ticks(payload, ticks, now=self._at(8, 45))
        self.assertEqual(payload["quotes"], before)                     # 快取裡那份不能被改
        one = got["quotes"]["1000"]
        self.assertEqual((one["price"], one["change"], one["volume"], one["preopen"]), (104.0, 4.0, None, True))
        self.assertAlmostEqual(one["changePercent"], 4.0)
        self.assertTrue(got["quotes"]["1001"]["limitUp"])
        for code in ("1002", "1003"):
            self.assertEqual(got["quotes"][code], before[code])
        self.assertEqual((got["preopen"], got["preopenTicks"], got["quoteDate"], got["quoteTime"]), (True, 2, "2026-10-06", "08:41:05"))
        # 沒有任何試撮逐筆＝維持證交所那份、不標 preopen
        self.assertIs(module.overlay_realtime_ticks(payload, {}, now=self._at(8, 45)), payload)
        self.assertIs(module.overlay_realtime_ticks(payload, {"1002": ticks["1002"]}, now=self._at(8, 45)), payload)
        # 08:30 之前、09:00 之後都不走盤前那條（09:00 之後試撮不算，照盤中規則）
        self.assertIs(module.overlay_realtime_ticks(payload, {"1000": ticks["1000"]}, now=self._at(8, 29)), payload)
        self.assertIs(module.overlay_realtime_ticks(payload, {"1000": ticks["1000"]}, now=self._at(9, 5)), payload)

    def test_session_close_released_early_only_with_enough_trial_ticks(self) -> None:
        stocks = {f"{1000 + i}": {"close": 100.0} for i in range(40)}
        held = {"status": "ok", "held": True, "tradingDay": True, "today": "2026-10-06", "session": "2026-10-05", "stocks": stocks}

        def ticks_for(n: int):
            return lambda codes: {c: self._sim(c, 101.0, 1.0) for c in list(stocks)[:n]}

        now = self._at(8, 41)
        released = persistent_app.release_hold_for_preopen(held, now, ticks_for(35))
        self.assertEqual((released["held"], released["preopen"]), (False, True))
        self.assertTrue(held["held"])                                          # 原本那份不能被改（快取共用）
        no_mis = lambda codes: {"quotes": {}}   # noqa: E731  證交所也沒有試撮價
        self.assertIs(persistent_app.release_hold_for_preopen(held, now, ticks_for(5), no_mis), held)      # 試撮不夠多：維持暫留
        self.assertIs(persistent_app.release_hold_for_preopen(held, self._at(8, 29), ticks_for(35)), held)   # 08:30 以前
        not_held = {**held, "held": False}
        self.assertIs(persistent_app.release_hold_for_preopen(not_held, now, ticks_for(35)), not_held)   # 本來就沒暫留：不動

        def boom(codes):
            raise RuntimeError("Shioaji 沒登入")

        self.assertIs(persistent_app.release_hold_for_preopen(held, now, boom, no_mis), held)
        closed = {**held, "tradingDay": False}
        self.assertIs(persistent_app.release_hold_for_preopen(closed, now, ticks_for(35)), closed)


    # ---- 2026-11-23 使用者：08:30 開始撮合首頁卻停在昨收到 08:45（那天永豐試撮逐筆只有 2 檔）——證交所的試撮價（委買委賣）也要用 ----
    @staticmethod
    def _book_fetcher(item: dict):
        def fetch(url: str):
            return {"msgArray": [{"c": "1802", "n": "台玻", "y": "52.9", "u": "58.1", "w": "47.65", "d": "20261006", "t": "08:41:00", "v": "0", "z": "-", **item}]}
        return fetch

    def test_mis_book_is_trial_price_in_preopen(self) -> None:
        f = self._book_fetcher({"b": "48.00_47.95_", "a": "48.10_48.15_"})
        q = module.fetch_mis_quotes(["1802"], {"1802": "TSE"}, fetcher=f, now=self._at(8, 41))["1802"]
        self.assertEqual((q["price"], q["priceSource"], q["preopen"], q["volume"], q["quoteDate"]), (48.05, "preopen", True, None, "2026-10-06"))
        locked = module.fetch_mis_quotes(["1802"], {"1802": "TSE"}, fetcher=self._book_fetcher({"b": "-", "a": "47.65_47.70_"}), now=self._at(8, 41))["1802"]
        self.assertEqual((locked["price"], locked["priceSource"], locked["limitDown"]), (47.65, "preopen", True))   # 跌停試撮
        after = module.fetch_mis_quotes(["1802"], {"1802": "TSE"}, fetcher=f, now=self._at(9, 5))["1802"]
        self.assertEqual((after["price"], after["priceSource"]), (52.9, "notrade"))   # 09:00 以後整天沒成交照舊＝平盤
        self.assertNotIn("preopen", after)
        self.assertEqual(module.count_mis_preopen({"1802": q, "x": after}, self._at(8, 41)), 1)

    def test_overlay_marks_mis_preopen_without_ticks(self) -> None:
        q = {"price": 48.05, "prevClose": 52.9, "priceSource": "preopen", "quoteDate": "2026-10-06", "preopen": True, "volume": None}
        payload = {"status": "ok", "quotes": {"1802": q, "2330": {"price": 100.0, "priceSource": "notrade", "quoteDate": "2026-10-06"}}, "quoteDate": "2026-10-06"}
        got = module.overlay_realtime_ticks(payload, {}, now=self._at(8, 45))
        self.assertEqual((got["preopen"], got["preopenMis"], got["preopenTicks"], got["quotes"]["1802"]["price"]), (True, 1, 0, 48.05))
        self.assertIs(module.overlay_realtime_ticks(payload, {}, now=self._at(9, 5)), payload)   # 盤中照舊

    def test_session_close_released_by_mis_trial_prices(self) -> None:
        stocks = {f"{1000 + i}": {"close": 100.0} for i in range(40)}
        held = {"status": "ok", "held": True, "tradingDay": True, "today": "2026-10-06", "session": "2026-10-05", "stocks": stocks}
        few_ticks = lambda codes: {c: self._sim(c, 101.0, 1.0) for c in list(stocks)[:2]}   # noqa: E731  永豐只有 2 檔
        def mis_for(n: int):
            return lambda codes: {"quotes": {c: {"priceSource": "preopen", "quoteDate": "2026-10-06"} for c in codes[:n]}}
        released = persistent_app.release_hold_for_preopen(held, self._at(8, 31), few_ticks, mis_for(35))
        self.assertEqual((released["held"], released["preopen"], released["preopenSource"]), (False, True, "mis"))
        self.assertIs(persistent_app.release_hold_for_preopen(held, self._at(8, 31), few_ticks, mis_for(10)), held)
        def mis_boom(codes):
            raise RuntimeError("證交所掛了")
        self.assertIs(persistent_app.release_hold_for_preopen(held, self._at(8, 31), few_ticks, mis_boom), held)
        enough = persistent_app.release_hold_for_preopen(held, self._at(8, 31), lambda codes: {c: self._sim(c, 101.0, 1.0) for c in stocks}, mis_boom)
        self.assertEqual(enough["preopenSource"], "shioaji")                    # 永豐夠就不用問證交所

    # ---- 證交所整批抓不到時改用逐筆成交（2026-10-21 12:10 後端被證交所切連線，首頁／機器人代碼讀不到）----
    def _provider(self, ticks):
        calls: list[list[str]] = []

        def provider(codes):
            calls.append(list(codes))
            return ticks

        self.addCleanup(module.set_group_quote_tick_provider, None)
        module.set_group_quote_tick_provider(provider)
        return calls

    @staticmethod
    def _live_tick(code: str, close: float, chg: float, total: int, clock: str = "09:46:10", day: str | None = None):
        from datetime import datetime as dt

        day = day or dt.now(module.TW_TZ).strftime("%Y-%m-%d")
        return {"code": code, "close": close, "price_chg": chg, "open": 100.5, "total_volume": total, "tick_time": f"{day}T{clock}.1+08:00",
                "simtrade": False, "intraday_odd": False, "suspend": False}

    def test_total_failure_falls_back_to_ticks_and_pauses_mis(self) -> None:
        ticks = {"1000": self._live_tick("1000", 110.0, 10.0, 900), "1001": self._live_tick("1001", 99.0, -1.0, 500, clock="09:46:20"),
                 "1002": {**self._live_tick("1002", 105.0, 5.0, 100), "intraday_odd": True}}
        calls = self._provider(ticks)
        mis_calls: list[str] = []
        got = module.group_quotes_payload("1000,1001,1002,1003", fetcher=mis_fetcher(fail_codes={"1000", "1001", "1002", "1003"}, calls=mis_calls))
        self.assertEqual(got["source"], "shioaji")
        self.assertEqual(sorted(got["quotes"]), ["1000", "1001"])          # 零股、沒逐筆的不算
        one = got["quotes"]["1000"]
        self.assertEqual((one["price"], one["change"], one["volume"], one["limitUp"]), (110.0, 10.0, 900, True))
        self.assertAlmostEqual(got["quotes"]["1001"]["changePercent"], -1.0)
        self.assertEqual((got["missing"], got["quoteTime"]), (2, "09:46:20"))
        self.assertGreater(module._mis_down_until, 0)
        # 對方擋著的這段時間不再打證交所
        key = "1000,1001,1002,1003"
        at, payload = module._group_quotes_cache["payloads"][key]
        module._group_quotes_cache["payloads"][key] = (at - 10, payload)
        mis_calls.clear()
        module.group_quotes_payload("1000,1001,1002,1003", fetcher=mis_fetcher(calls=mis_calls))
        th = module._group_quotes_cache["threads"].get(key)
        th and th.join(5)
        self.assertEqual(mis_calls, [])
        self.assertTrue(calls)

    def test_partial_failure_filled_by_ticks(self) -> None:
        codes = ",".join(str(1000 + i) for i in range(160))
        self._provider({"1000": self._live_tick("1000", 103.0, 3.0, 700, day="2026-10-06"), "1001": self._live_tick("1001", 103.0, 3.0, 700, day="2026-10-05")})
        got = module.group_quotes_payload(codes, fetcher=mis_fetcher(fail_codes={"1000"}))   # 1000～1079 那段失敗
        self.assertEqual(len(got["quotes"]), 81)               # 1001 的逐筆是前一天的，不湊
        self.assertEqual(got["quotes"]["1000"]["price"], 103.0)
        self.assertNotIn("1001", got["quotes"])
        self.assertEqual(got["missing"], 79)

    # ---- 2026-12-17 對老師名單：證交所整批擋後端時，沒訂逐筆的族群股（化學二 4 檔）整檔沒價格、族群名次亂跳 ----
    @staticmethod
    def _today_fetcher(**kwargs):
        """mis_fetcher 換成今天的日期（整批失敗那條只拿今天抓到過的）。"""
        from datetime import datetime as dt

        day = dt.now(module.TW_TZ).strftime("%Y%m%d")
        base = mis_fetcher(**kwargs)

        def fetch(url: str):
            data = base(url)
            data["msgArray"] = [dict(i, d=day) for i in data["msgArray"]]
            return data
        return fetch

    def test_total_failure_fills_from_todays_best_then_overlays_ticks(self) -> None:
        from datetime import datetime as dt

        today = dt.now(module.TW_TZ).strftime("%Y-%m-%d")
        module.group_quotes_payload("1000,1001,1002", fetcher=self._today_fetcher(clock="10:20:00"))   # 稍早抓到過：成交 101、量 800
        ticks = {"1000": self._live_tick("1000", 103.0, 3.0, 900, clock="10:26:10"),     # 量比較多：逐筆比較新，蓋上去
                 "1001": self._live_tick("1001", 99.0, -1.0, 500, clock="10:05:00"),     # 量比較少：這筆逐筆比較舊，留舊報價
                 "1003": self._live_tick("1003", 98.0, -2.0, 300, clock="10:26:00")}     # 沒抓到過、有逐筆
        self._provider(ticks)
        codes = "1000,1001,1002,1003,1004"
        mis_calls: list[str] = []
        got = module.group_quotes_payload(codes, fetcher=self._today_fetcher(fail_codes={"1000"}, calls=mis_calls))
        q = got["quotes"]
        self.assertEqual(sorted(q), ["1000", "1001", "1002", "1003"])                     # 1004 今天沒抓到過也沒逐筆：照舊缺
        self.assertEqual((q["1000"]["price"], q["1000"]["priceSource"], q["1000"]["volume"], q["1000"]["name"]), (103.0, "tick", 900, "股1000"))
        # 沿用的：priceSource 照原本（成交價 trade），另標 stale（2026-12-17 審查：不蓋掉原本的來源）
        self.assertEqual((q["1001"]["price"], q["1001"]["priceSource"], q["1001"]["stale"], q["1001"]["volume"]), (101.0, "trade", True, 800))
        self.assertEqual((q["1002"]["price"], q["1002"]["prevClose"], q["1002"]["change"], q["1002"]["priceSource"], q["1002"]["stale"]),
                         (101.0, 100.0, 1.0, "trade", True))
        self.assertEqual((q["1002"]["quoteDate"], q["1002"]["quoteTime"]), (today, "10:20:00"))
        self.assertAlmostEqual(q["1002"]["changePercent"], 1.0)
        self.assertEqual((q["1003"]["price"], q["1003"]["prevClose"], q["1003"]["priceSource"]), (98.0, 100.0, "tick"))
        self.assertNotIn("stale", q["1000"])
        self.assertNotIn("stale", q["1003"])
        self.assertEqual((got["staleCount"], got["missing"], got["failedChunks"], got["source"]), (2, 1, 1, "shioaji"))
        self.assertEqual((got["quoteDate"], got["quoteTime"]), (today, "10:26:10"))
        self.assertGreater(module._mis_down_until, 0)
        # 擋著的 60 秒內（不打證交所）也一樣先拿今天抓到過的
        key = codes
        at, payload = module._group_quotes_cache["payloads"][key]
        module._group_quotes_cache["payloads"][key] = (at - 60, payload)
        mis_calls.clear()
        again = module.group_quotes_payload(codes, fetcher=self._today_fetcher(calls=mis_calls))
        self.assertEqual(mis_calls, [])
        self.assertEqual((again["staleCount"], again["missing"], again["quotes"]["1002"]["stale"]), (2, 1, True))
        # 端點照舊再蓋一次逐筆（量比較多的才蓋），沿用的那幾檔還在
        client = TestClient(persistent_app.app)
        module._group_quotes_cache["payloads"][key] = (at - 60, payload)
        with patch.object(module, "_default_fetcher", self._today_fetcher(fail_codes={"1000"})), \
                patch.object(persistent_app, "get_quote_service") as service:
            service.return_value.get_stock_quotes.return_value = ticks
            body = client.get("/api/hub/group-quotes?codes=" + codes).json()
        self.assertEqual((body["status"], body["staleCount"], sorted(body["quotes"])), ("ok", 2, ["1000", "1001", "1002", "1003"]))

    def test_total_failure_does_not_use_yesterdays_quotes(self) -> None:
        module.group_quotes_payload("1000,1001", fetcher=mis_fetcher())       # 2026-10-06 的報價（不是今天）
        self._provider({"1001": self._live_tick("1001", 99.0, -1.0, 500)})
        got = module.group_quotes_payload("1000,1001,1002", fetcher=mis_fetcher(fail_codes={"1000"}))
        self.assertEqual((sorted(got["quotes"]), got["staleCount"], got["missing"]), (["1001"], 0, 2))
        module._reset_group_quotes()
        module.group_quotes_payload("1000,1001", fetcher=mis_fetcher())
        module.set_group_quote_tick_provider(None)
        with self.assertRaises(RuntimeError):                                     # 沒逐筆、今天也沒抓到過：照舊丟例外
            module.group_quotes_payload("1000,1001,1002", fetcher=mis_fetcher(fail_codes={"1000"}))

    def test_total_failure_without_ticks_gives_todays_quotes_only_in_session(self) -> None:
        module.group_quotes_payload("1000,1001", fetcher=self._today_fetcher(clock="13:29:55"))
        got = module.group_quotes_payload("1000,1001,1002", fetcher=self._today_fetcher(fail_codes={"1000"}))   # 盤中、沒有逐筆提供者
        self.assertEqual((sorted(got["quotes"]), got["staleCount"], got["source"], got["quoteTime"]), (["1000", "1001"], 2, "stale", "13:29:55"))
        module._group_quotes_cache["payloads"].clear()
        with patch.object(module, "_market_open", return_value=False):          # 盤外照舊丟例外（worker 會改自己打證交所）
            with self.assertRaises(RuntimeError):
                module.group_quotes_payload("1000,1001,1002", fetcher=self._today_fetcher(fail_codes={"1000"}))

    def test_stale_fill_skips_other_days_and_preopen_prices_after_the_open(self) -> None:
        from datetime import datetime as dt

        best = module._group_quotes_cache["best"]
        best.update({
            "1000": {"price": 101.0, "prevClose": 100.0, "volume": 800, "quoteDate": "2026-12-17", "quoteTime": "10:20:00", "priceSource": "trade", "name": "甲"},
            "1001": {"price": 97.0, "prevClose": 100.0, "volume": None, "quoteDate": "2026-12-17", "quoteTime": "08:58:00", "priceSource": "preopen", "preopen": True},
            "1002": {"price": 99.0, "prevClose": 100.0, "volume": 50, "quoteDate": "2026-12-16", "quoteTime": "13:30:00", "priceSource": "trade"},
        })
        now_ts = 1_000_000.0
        module._group_quotes_cache["seen"].update({c: now_ts - 60 for c in best})
        at = lambda h, m: dt(2026, 12, 17, h, m, tzinfo=module.TW_TZ)   # noqa: E731
        out, latest = module._stale_quotes_from_best(["1000", "1001", "1002", "1003"], at(10, 30), now_ts)
        self.assertEqual((sorted(out), latest), (["1000"], "10:20:00"))    # 試撮價（09:00 前）、昨天的都不拿
        one = out["1000"]
        self.assertEqual((one["price"], one["prevClose"], one["change"], one["volume"], one["name"], one["priceSource"], one["stale"], one["limitUp"]),
                         (101.0, 100.0, 1.0, 800, "甲", "trade", True, False))
        pre, _ = module._stale_quotes_from_best(["1001"], at(8, 59), now_ts)       # 還在試撮時段：試撮價照用，來源跟 preopen 都留著
        self.assertEqual((pre["1001"]["price"], pre["1001"]["priceSource"], pre["1001"]["preopen"], pre["1001"]["stale"]), (97.0, "preopen", True, True))

    def test_stale_fill_only_quotes_the_exchange_returned_recently(self) -> None:
        # 2026-12-17 審查：worker 看不到 stale、缺不到一成就整份照收；擋一整個下午不能一直給擋之前的價格。
        # 證交所最後一次回這檔超過 15 分鐘就不沿用（照舊當缺，worker 缺超過一成會自己打證交所）
        self.assertEqual(module.STALE_QUOTE_MAX_AGE_SECONDS, 15 * 60)
        self._provider({})                                                          # 有逐筆提供者、但這幾檔沒逐筆
        module.group_quotes_payload("1000,1001,1002", fetcher=self._today_fetcher(clock="10:20:00"))
        seen = module._group_quotes_cache["seen"]
        self.assertEqual(sorted(seen), ["1000", "1001", "1002"])
        seen["1001"] -= module.STALE_QUOTE_MAX_AGE_SECONDS + 1                      # 1001：證交所 15 分鐘多沒回過了
        seen["1002"] -= module.STALE_QUOTE_MAX_AGE_SECONDS - 30                     # 1002：14 分半前：照沿用
        got = module.group_quotes_payload("1000,1001,1002,1003", fetcher=self._today_fetcher(fail_codes={"1000"}))
        self.assertEqual((sorted(got["quotes"]), got["staleCount"], got["missing"]), (["1000", "1002"], 2, 2))
        # 證交所回了比較舊的一盤（舊主機），best 沒換、但這檔算剛回過：照沿用
        old_host = self._today_fetcher(clock="10:10:00")
        module._group_quotes_cache["payloads"].clear()
        module._mis_down_until = 0.0                                                # 暫停重試的 60 秒過了
        module.group_quotes_payload("1001", fetcher=old_host)
        self.assertEqual(module._group_quotes_cache["best"]["1001"]["quoteTime"], "10:20:00")
        module._group_quotes_cache["payloads"].clear()
        got = module.group_quotes_payload("1000,1001,1002,1003", fetcher=self._today_fetcher(fail_codes={"1000"}))
        self.assertEqual((sorted(got["quotes"]), got["staleCount"]), (["1000", "1001", "1002"], 3))

    def test_total_failure_source_follows_ticks_actually_used(self) -> None:
        # 2026-12-17 審查：逐筆都比沿用的那筆舊（量比較少）、一筆都沒用到時，source 不能寫 shioaji
        module.group_quotes_payload("1000,1001", fetcher=self._today_fetcher(clock="10:20:00"))    # 量 800
        self._provider({"1000": self._live_tick("1000", 99.0, -1.0, 500, clock="10:05:00")})
        module._group_quotes_cache["payloads"].clear()
        got = module.group_quotes_payload("1000,1001", fetcher=self._today_fetcher(fail_codes={"1000"}))
        self.assertEqual((got["source"], got["staleCount"], got["quotes"]["1000"]["price"]), ("stale", 2, 101.0))
        module._group_quotes_cache["payloads"].clear()
        self._provider({"1000": self._live_tick("1000", 103.0, 3.0, 900, clock="10:26:00")})
        got = module.group_quotes_payload("1000,1001", fetcher=self._today_fetcher(fail_codes={"1000"}))
        self.assertEqual((got["source"], got["staleCount"], got["quotes"]["1000"]["priceSource"]), ("shioaji", 1, "tick"))

    def test_cached_stale_payload_not_served_after_the_close(self) -> None:
        # 2026-12-17 審查：13:45 前沿用舊價的那份，盤外快取放 12 小時、背景重抓擋著又一直失敗，會整晚給舊價。
        # 收盤後當沒快取：重抓得到就給新的，還是擋著就丟例外（worker 改自己打證交所）
        codes = "1000,1001,1002"
        self._provider({})                                                         # 有逐筆提供者、但這幾檔沒逐筆
        module.group_quotes_payload(codes, fetcher=self._today_fetcher(clock="13:29:55"))
        module._group_quotes_cache["payloads"].clear()
        stale = module.group_quotes_payload(codes, fetcher=self._today_fetcher(fail_codes={"1000"}))
        self.assertEqual(stale["staleCount"], 3)
        self.assertIs(module.group_quotes_payload(codes, fetcher=self._today_fetcher(fail_codes={"1000"})), stale)   # 盤中 5 秒內照舊共用
        at, payload = module._group_quotes_cache["payloads"][codes]
        with patch.object(module, "_market_open", return_value=False):
            module._group_quotes_cache["payloads"][codes] = (at - 60, payload)
            with self.assertRaises(RuntimeError):
                module.group_quotes_payload(codes, fetcher=self._today_fetcher(fail_codes={"1000"}))
            calls: list[str] = []
            module._mis_down_until = 0.0                                           # 暫停重試的 60 秒過了、證交所也不擋了
            fresh = module.group_quotes_payload(codes, fetcher=self._today_fetcher(clock="13:30:00", calls=calls))
            self.assertTrue(calls)
            self.assertNotIn("staleCount", fresh)
            self.assertIs(module.group_quotes_payload(codes, fetcher=self._today_fetcher(fail_codes={"1000"})), fresh)  # 沒沿用的照舊用快取

    def test_partial_failure_does_not_carry_trial_prices_past_the_open(self) -> None:
        # 2026-12-17 審查（原本就有）：部分段落失敗時沿用的那幾檔，09:00 開盤後不拿 09:00 前的試撮價（跟整批失敗那條一樣）
        from datetime import datetime as dt

        clock = {"now": dt(2026, 12, 17, 8, 50, tzinfo=module.TW_TZ)}

        class FixedClock(dt):
            @classmethod
            def now(cls, tz=None):
                return clock["now"]

        def fetcher(fail_codes=None, t="08:50:00"):
            base = mis_fetcher(fail_codes=fail_codes, clock=t)

            def fetch(url: str):
                data = base(url)
                data["msgArray"] = [dict(i, d="20261217") for i in data["msgArray"]]
                return data
            return fetch

        codes = ",".join(str(1000 + i) for i in range(160))
        with patch.object(module, "datetime", FixedClock):
            module.group_quotes_payload(codes, fetcher=fetcher())                       # 08:50 全部抓到（試撮時段的價）
            clock["now"] = dt(2026, 12, 17, 8, 55, tzinfo=module.TW_TZ)
            module._group_quotes_cache["payloads"].clear()
            pre = module.group_quotes_payload(codes, fetcher=fetcher(fail_codes={"1000"}, t="08:55:00"))
            self.assertEqual((len(pre["quotes"]), pre["missing"]), (160, 0))             # 還沒開盤：照沿用
            clock["now"] = dt(2026, 12, 17, 9, 10, tzinfo=module.TW_TZ)
            module._group_quotes_cache["payloads"].clear()
            got = module.group_quotes_payload(codes, fetcher=fetcher(fail_codes={"1000"}, t="09:09:55"))
            self.assertEqual((len(got["quotes"]), got["missing"]), (80, 80))             # 1000～1079 只有 08:50 的：不沿用
            self.assertNotIn("1000", got["quotes"])
            clock["now"] = dt(2026, 12, 17, 9, 20, tzinfo=module.TW_TZ)
            module._group_quotes_cache["payloads"].clear()
            module.group_quotes_payload(codes, fetcher=fetcher(t="09:15:00"))
            clock["now"] = dt(2026, 12, 17, 9, 30, tzinfo=module.TW_TZ)
            module._group_quotes_cache["payloads"].clear()
            got = module.group_quotes_payload(codes, fetcher=fetcher(fail_codes={"1000"}, t="09:29:55"))
            self.assertEqual((len(got["quotes"]), got["quotes"]["1000"]["quoteTime"]), (160, "09:15:00"))   # 開盤後抓到的照沿用

    def test_quotes_carry_their_date_so_mis_trial_prices_count(self) -> None:
        # 2026-12-17 審查（原本就有）：報價中心回的每檔沒有 quoteDate，count_mis_preopen／盤前標記永遠是 0，
        # 「永豐試撮逐筆不夠時看證交所試撮價」提前解除暫留那條（2026-11-23）從來沒生效過
        from datetime import datetime as dt

        now = dt.now(module.TW_TZ)
        day = now.strftime("%Y%m%d")

        def preopen_book(url: str):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            codes = [c.split("_")[1].replace(".tw", "") for c in query["ex_ch"][0].split("|") if c.startswith("tse_")]
            return {"msgArray": [{"c": c, "n": "股" + c, "z": "-", "b": "101_100.5_", "a": "101.5_102_", "y": "100", "v": "0",
                                  "u": "110", "w": "90", "d": day, "t": "08:41:00"} for c in codes]}

        codes = [str(1000 + i) for i in range(40)]
        with patch.object(module, "_preopen_window", return_value=True):
            payload = module.group_quotes_payload(",".join(codes), fetcher=preopen_book)
        one = payload["quotes"]["1000"]
        self.assertEqual((one["priceSource"], one["preopen"], one["quoteDate"], one["quoteTime"]), ("preopen", True, now.strftime("%Y-%m-%d"), "08:41:00"))
        self.assertEqual(module.count_mis_preopen(payload["quotes"], now), 40)
        # 證交所整批擋、沿用的那份也一樣：盤前標記照算、推估價（mid）照舊讓逐筆蓋
        at = dt(2026, 12, 17, 8, 45, tzinfo=module.TW_TZ)
        best = module._group_quotes_cache["best"]
        best.clear()
        best.update({
            "1802": {"price": 48.05, "prevClose": 52.9, "volume": None, "quoteDate": "2026-12-17", "quoteTime": "08:44:00", "priceSource": "preopen", "preopen": True},
            "1803": {"price": 50.0, "prevClose": 50.0, "volume": 800, "quoteDate": "2026-12-17", "quoteTime": "10:20:00", "priceSource": "mid"},
        })
        module._group_quotes_cache["seen"].update({"1802": time.time(), "1803": time.time()})
        out, _ = module._stale_quotes_from_best(["1802"], at)
        got = module.overlay_realtime_ticks({"status": "ok", "quotes": out, "quoteDate": "2026-12-17"}, {}, now=at)
        self.assertEqual((got.get("preopen"), got.get("preopenMis")), (True, 1))
        later = dt(2026, 12, 17, 10, 30, tzinfo=module.TW_TZ)
        out, _ = module._stale_quotes_from_best(["1803"], later)
        tick = self._live_tick("1803", 50.5, 0.5, 500, clock="10:25:00", day="2026-12-17")             # 量比較少，但沿用的是推估價：照蓋
        got = module.overlay_realtime_ticks({"status": "ok", "quotes": out, "quoteDate": "2026-12-17"}, {"1803": tick}, now=later)
        self.assertEqual((got["quotes"]["1803"]["price"], got["quotes"]["1803"]["priceSource"]), (50.5, "tick"))

    def test_no_provider_or_off_hours_still_raises(self) -> None:
        self._provider({"1000": self._live_tick("1000", 103.0, 3.0, 700)})
        with patch.object(module, "_market_open", return_value=False):
            with self.assertRaises(RuntimeError):
                module.group_quotes_payload("1000,1001", fetcher=mis_fetcher(fail_codes={"1000", "1001"}))
        module._reset_group_quotes()
        module.set_group_quote_tick_provider(None)
        with self.assertRaises(RuntimeError):
            module.group_quotes_payload("1000,1001", fetcher=mis_fetcher(fail_codes={"1000", "1001"}))

    # ---- 2026-11-18 使用者對老師 177：全譜整天沒成交、安鈦克收盤價沒抓到，電腦周邊名次差 13 名 ----
    @staticmethod
    def _close_book(url: str):
        return {"msgArray": [
            # 全譜：整天一張都沒成交，只有委買 19.00／委賣 19.05 → 平盤（老師 0.00%），不是中間價 19.025
            {"c": "6228", "n": "全譜", "z": "-", "b": "19.00_18.95_", "a": "19.05_19.10_", "y": "19.45", "o": "-", "v": "0",
             "u": "21.35", "w": "17.55", "d": "20261118", "t": "13:30:00"},
            # 安鈦克：有成交（31 張）但這一盤沒成交價，只給委買委賣 → 中間價 12.55（推估的）
            {"c": "6276", "n": "安鈦克", "z": "-", "b": "12.50_", "a": "12.60_", "y": "11.75", "o": "11.55", "v": "31",
             "u": "12.90", "w": "10.60", "d": "20261118", "t": "13:30:00"},
            # 整天沒成交但跌停鎖死（只剩委賣＝跌停價）：照舊用跌停價
            {"c": "9999", "n": "鎖跌停", "z": "-", "b": "-", "a": "90_90.5_", "y": "100", "o": "-", "v": "0",
             "u": "110", "w": "90", "d": "20261118", "t": "13:30:00"},
        ]}

    def test_no_trade_all_day_is_flat_and_locked_book_kept(self) -> None:
        q = module.group_quotes_payload("6228,6276,9999", fetcher=self._close_book)["quotes"]
        self.assertEqual((q["6228"]["price"], q["6228"]["change"], q["6228"]["priceSource"]), (19.45, 0.0, "notrade"))
        self.assertEqual((q["6276"]["price"], q["6276"]["priceSource"]), (12.55, "mid"))
        self.assertEqual((q["9999"]["price"], q["9999"]["limitDown"], q["9999"]["priceSource"]), (90.0, True, "book"))

    def test_estimated_price_replaced_by_last_trade_even_after_close(self) -> None:
        payload = module.group_quotes_payload("6228,6276", fetcher=self._close_book)
        ticks = {"6276": self._tick("6276", 12.75, 31, clock="13:30:00", day="2026-11-18")}   # 量一樣，但這才是真的收盤價
        got = module.overlay_realtime_ticks(payload, ticks)["quotes"]["6276"]
        self.assertEqual((got["price"], got["volume"], got["priceSource"]), (12.75, 31, "tick"))
        self.assertAlmostEqual(got["changePercent"], 8.5106, places=3)
        with patch.object(module, "_market_open", return_value=False):   # 收盤後也蓋（只蓋推估價的）
            after = module.overlay_realtime_ticks(payload, ticks)["quotes"]["6276"]
            self.assertEqual(after["price"], 12.75)
            normal = module.group_quotes_payload("1000", fetcher=mis_fetcher())   # 有成交價的：收盤後不蓋
            self.assertIs(module.overlay_realtime_ticks(normal, {"1000": self._tick("1000", 103.5, 830)}), normal)


if __name__ == "__main__":
    unittest.main()
