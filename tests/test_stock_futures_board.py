"""股票期貨價格板（首頁股票期貨排名(155) 用）。2026-12-11 起全部用期交所 MIS，不碰永豐。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import database
import stock_futures_board as module

# 期交所股票期貨標的清單（stock_futures_rank.contracts() 的格式）：標準型 2000 股／ETF 10000 單位，小型 100 股／小型 ETF 1000 單位
CONTRACTS = {
    "CDF": {"code": "2330", "name": "台積電", "shares": 2000}, "QFF": {"code": "2330", "name": "台積電", "shares": 100},
    "NYF": {"code": "0050", "name": "元大台灣50", "shares": 10000}, "SRF": {"code": "0050", "name": "元大台灣50", "shares": 1000},
    "DHF": {"code": "2317", "name": "鴻海", "shares": 2000}, "LXF": {"code": "2327", "name": "國巨", "shares": 2000},
    "VRF": {"code": "6442", "name": "光聖", "shares": 2000}, "UOF": {"code": "1303", "name": "南亞", "shares": 100},
}


def at(day: int, h: int, m: int) -> float:
    return datetime(2026, 12, day, h, m, tzinfo=module.TW_TZ).timestamp()


def live(cid: str, last, ref, pct, date="2026-12-11", time="13:44:59", diff=None, month="L6"):
    """stock_futures_rank.parse_live 的格式（MIS 日盤近月那一列）。"""
    return {"last": last, "ref": ref, "diff": diff if diff is not None else (round(last - ref, 2) if last and ref else None), "pct": pct,
            "volume": 100, "time": time, "date": date, "symbol": f"{cid}{month}-F"}


def board(codes, quotes, tx=None, now=None, contracts=None, yahoo=None):
    return module.compute_board(codes, contracts_of=lambda: CONTRACTS if contracts is None else contracts,
                                live_quotes=lambda: quotes, tx_live=lambda: tx, now=now,
                                **({"yahoo_quotes": yahoo} if yahoo is not None else {}))


def yahoo_row(symbol, price, prev, when, change=None):
    """台灣版 Yahoo StockServices.stockList 的一列（12-11 實測的格式：數字是 {raw, fmt}、時間是 UTC）。"""
    return {"symbol": symbol, "price": {"raw": str(price), "fmt": f"{price:,}"}, "change": {"raw": str(change if change is not None else round(price - prev, 2))},
            "regularMarketPreviousClose": {"raw": str(prev)}, "regularMarketTime": when, "volume": "16878"}


class StockFuturesBoardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(database, "DATABASE_PATH", Path(self.temp_dir.name) / "test.db")
        self.db_patch.start()
        module._map_state.update({"map": None, "failedAt": float("-inf")})
        module._cache.update({"at": 0.0, "value": None, "good": None, "failedAt": float("-inf"), "error": ""})
        module._tx_day.update({"quote": None, "loaded": False})
        module._sf_day.update({"date": None, "quotes": {}, "seen": "", "none": [], "loaded": False, "savedAt": float("-inf")})
        module._yahoo_state["failedAt"] = float("-inf")
        # 預設 Yahoo 什麼都沒有（測試不能真的連網路）；要 Yahoo 的測試自己給 yahoo=
        self.yahoo_calls: list[list[str]] = []
        self.real_yahoo = module._yahoo_quotes
        self.yahoo_patch = patch.object(module, "_yahoo_quotes", lambda cids, clock: self.yahoo_calls.append(list(cids)) or {})
        self.yahoo_patch.start()

    def tearDown(self) -> None:
        self.yahoo_patch.stop()
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_standard_contracts_skip_minis(self) -> None:
        mapping = module.standard_contracts(CONTRACTS)
        self.assertEqual(mapping["2330"], "CDF")          # 不是小型台積電期 QFF
        self.assertEqual(mapping["0050"], "NYF")          # 不是小型台灣50期 SRF
        self.assertNotIn("1303", mapping)                 # 只有小型股期的不算
        self.assertEqual(module.standard_contracts({"XXF": {"code": "9999", "shares": None}}), {})

    def test_mis_prices_and_tx(self) -> None:
        quotes = {
            "CDF": live("CDF", 2010.0, 2008.0, 0.1, time="10:00:01"), "QFF": live("QFF", 2018.0, 2008.0, 0.5, time="10:00:01"),
            "NYF": live("NYF", 86.15, 85.85, 0.35, time="09:59:58"), "SRF": live("SRF", 86.5, 85.85, 0.76, time="09:59:58"),
            "LXF": live("LXF", 360.0, 362.5, None, diff=-2.5, time="09:58:00"),
        }
        tx = live("TXF", 36554.0, 38968.0, -6.19, time="10:00:02")
        out = board(["2330", "0050", "2327", "2317", "1101"], quotes, tx, now=at(11, 10, 0))
        self.assertEqual((out["status"], out["requested"], out["resolved"], out["count"]), ("ok", 5, 4, 3))
        cdf = out["quotes"]["2330"]
        self.assertEqual((cdf["price"], cdf["changePct"], cdf["futuresCode"], cdf["session"]), (2010.0, 0.1, "CDFL6", "day"))
        self.assertEqual(cdf["time"], "2026-12-11T10:00:01+08:00")                     # 完整時間：前端拿前 10 個字比日期
        self.assertEqual(out["quotes"]["0050"]["futuresCode"], "NYFL6")                # 標準型，不是 SRF
        self.assertAlmostEqual(out["quotes"]["2327"]["changePct"], -0.69, places=2)    # 沒給漲跌幅就用參考價算
        self.assertEqual(out["noQuote"], {"2317": "DHF"})                              # 有股期、MIS 沒那一列
        self.assertNotIn("1101", out["quotes"])
        self.assertEqual((out["tx"]["price"], out["tx"]["change"], out["tx"]["changePct"], out["tx"]["session"]), (36554.0, -2414.0, -6.19, "day"))
        self.assertEqual(out["tx"]["time"], "2026-12-11T10:00:02+08:00")
        self.assertEqual(out["source"], "taifex_mis")

    def test_not_traded_yet_counts_as_zero(self) -> None:
        """2026-12-11 審查：08:45 開盤後還沒成交的股期（MIS 05:00 清掉日盤成交價）：給參考價、漲跌 0、時間＝前一個交易日，
        前端照 2026-10-22 的規則當 0.00%（原本永豐 Snapshot 給昨天最後一筆也是這樣），不能整檔沒報價（前端會改用現股、或整檔不算）。"""
        untraded = {"CDF": live("CDF", None, 2008.0, 0.0, time=None)}
        out = board(["2330"], untraded, None, now=at(11, 8, 46))
        q = out["quotes"]["2330"]
        self.assertEqual((q["price"], q["change"], q["changePct"], q["untraded"]), (2008.0, 0.0, 0.0, True))
        self.assertEqual(q["time"][:10], "2026-12-10")                                   # 前一個交易日：前端當 0.00%
        self.assertEqual((out["noQuote"], out["tx"]), ({}, None))
        self.assertEqual(module._sf_day["quotes"], {})                                   # 不是今天的成交，不記成白天盤
        self.assertEqual(self.yahoo_calls, [["TXF"]])                                    # MIS 有那一列就不問 Yahoo（台指期這次沒給才問）
        self.assertEqual(board(["2330"], untraded, None, now=at(11, 7, 0))["quotes"], {})   # 白天盤時間以外不給（收盤後用記下來的收盤）
        self.assertEqual(board(["2330"], untraded, None, now=at(14, 8, 46))["quotes"]["2330"]["time"][:10], "2026-12-11")   # 星期一：上星期五

    def test_mis_blocked_falls_back_to_yahoo(self) -> None:
        """2026-12-11 審查：期交所擋 Railway（HTTP 520）時，MIS 沒給的股期、台指期問台灣版 Yahoo，不能整個 503。"""
        def down():
            raise OSError("HTTP Error 520")

        asked: list[list[str]] = []

        def yahoo(cids, clock):
            asked.append(list(cids))
            rows = [yahoo_row("WCDF&", 2026, 2008, "2026-12-11T02:00:01Z"), yahoo_row("WTX&", 36700, 36522, "2026-12-11T02:00:02Z"),
                    yahoo_row("WLXF&", 330.5, 367, "2026-12-10T05:42:00Z")]                                   # 國巨期 Yahoo 最新是昨天：不是今天的
            return module.parse_yahoo(rows, {module.yahoo_symbol(c): c for c in cids}, clock)

        out = module.compute_board(["2330", "2327"], contracts_of=lambda: CONTRACTS, live_quotes=down, tx_live=down, yahoo_quotes=yahoo, now=at(11, 10, 0))
        self.assertEqual(asked, [["CDF", "LXF", "TXF"]])
        cdf = out["quotes"]["2330"]
        self.assertEqual((cdf["price"], cdf["change"], cdf["session"], cdf["source"], cdf["time"]), (2026.0, 18.0, "day", "yahoo", "2026-12-11T10:00:01+08:00"))
        self.assertAlmostEqual(cdf["changePct"], 0.896, places=3)
        self.assertIsNone(cdf["volume"])                                                 # Yahoo 日盤時段的量含前一晚夜盤，不給
        self.assertEqual(out["quotes"]["2327"]["session"], "day-close")
        self.assertEqual((out["tx"]["price"], out["tx"]["change"], out["tx"]["session"]), (36700.0, 178.0, "day"))
        self.assertEqual((out["status"], out["yahoo"], len(out["errors"])), ("ok", 3, 2))
        self.assertIn("2330", module._sf_day["quotes"])                                  # Yahoo 的今天日盤一樣記下來，收盤後用

    def test_mis_partial_only_missing_go_to_yahoo(self) -> None:
        asked: list[list[str]] = []
        quotes = {"CDF": live("CDF", 2010.0, 2008.0, 0.1, time="10:00:01")}               # 鴻海期（DHF）MIS 沒那一列
        board(["2330", "2317"], quotes, live("TXF", 36554.0, 38968.0, -6.19, time="10:00:02"), now=at(11, 10, 0),
              yahoo=lambda cids, clock: asked.append(list(cids)) or {})
        self.assertEqual(asked, [["DHF"]])

    def test_closed_day_uses_the_saved_close(self) -> None:
        """2026-12-26 例行檢查：休市日、晚上的看板就是記下來的白天盤收盤，整份都記好就不用再問期交所和 Yahoo。"""
        def closed(day: int, h: int, m: int, codes=("2330", "2317")):
            return module.closed_day_board(codes, datetime(2026, 12, day, h, m, tzinfo=module.TW_TZ), contracts_of=lambda: CONTRACTS)

        self.assertIsNone(closed(11, 15, 1))                                                  # 還沒記過
        quotes = {"CDF": live("CDF", 2010.0, 2008.0, 0.1), "DHF": live("DHF", 250.0, 248.0, 0.81)}
        board(["2330", "2317"], quotes, live("TXF", 36554.0, 38968.0, -6.19), now=at(11, 13, 46))
        saved = closed(11, 15, 1)
        full = board(["2330", "2317"], quotes, live("TXF", 36554.0, 38968.0, -6.19), now=at(11, 15, 1))
        for key in ("status", "requested", "resolved", "count", "noQuote", "quotes", "tx", "source"):
            self.assertEqual(saved[key], full[key], key)
        self.assertEqual((saved["dayClose"], saved["quotes"]["2330"]["session"]), ("2026-12-11", "day-close"))
        self.assertIsNone(closed(11, 14, 59))                                                 # 還在白天盤時間：照原本的抓
        self.assertIsNotNone(closed(13, 10, 0))                                               # 星期日
        self.assertIsNotNone(closed(14, 8, 44))                                               # 星期一開盤前
        self.assertIsNone(closed(14, 8, 45))
        self.assertIsNone(closed(14, 15, 0))                                                  # 星期一沒有記到：不能拿星期五的
        self.assertIsNone(closed(11, 20, 0, codes=("2330", "2317", "2327")))                  # 收盤後才加進來的那檔沒記到：照原本的去抓
        module._sf_day.update({"date": None, "quotes": {}, "seen": "", "none": [], "loaded": False, "savedAt": float("-inf")})
        module._tx_day.update({"quote": None, "loaded": False})
        self.assertIsNotNone(closed(12, 9, 0))                                                # 重新啟動：從資料庫讀回來

    def test_closed_day_needs_the_real_close(self) -> None:
        quotes = {"CDF": live("CDF", 2010.0, 2008.0, 0.1, time="13:29:59")}
        board(["2330"], quotes, live("TXF", 36554.0, 38968.0, -6.19, time="13:30:01"), now=at(11, 13, 30))   # 後端 13:30 以後沒在跑
        clock = datetime(2026, 12, 11, 20, 0, tzinfo=module.TW_TZ)
        self.assertIsNone(module.closed_day_board(["2330"], clock, contracts_of=lambda: CONTRACTS))

    def test_closed_day_not_seen_after_the_bell(self) -> None:
        """13:44 記的那份還不是收盤：之後都抓不到的話不能整晚用它。收盤那次就沒有報價的那檔，不用每次為了它重抓。"""
        clock = datetime(2026, 12, 11, 20, 0, tzinfo=module.TW_TZ)
        quotes = {"CDF": live("CDF", 2010.0, 2008.0, 0.1, time="13:44:10")}
        tx = live("TXF", 36554.0, 38968.0, -6.19, time="13:44:12")
        board(["2330", "2317"], quotes, tx, now=at(11, 13, 44))
        self.assertIsNone(module.closed_day_board(["2330", "2317"], clock, contracts_of=lambda: CONTRACTS))
        board(["2330", "2317"], quotes, tx, now=at(11, 13, 46))
        saved = module.closed_day_board(["2330", "2317"], clock, contracts_of=lambda: CONTRACTS)
        self.assertEqual((saved["count"], list(saved["noQuote"])), (1, ["2317"]))

    def test_parse_yahoo_only_day_session(self) -> None:
        """Yahoo 只給最新那一盤：夜盤時段的是夜盤價（看板要白天盤）不收；時間在未來的（Yahoo 夜盤日期往後挪）不收；名單外的不收。"""
        clock = datetime(2026, 12, 11, 19, 54, tzinfo=module.TW_TZ)
        rows = [yahoo_row("WTX&", 36995, 36522, "2026-12-11T11:54:16Z"),                 # 19:54 夜盤：不收
                yahoo_row("WLXF&", 330.5, 367, "2026-12-11T05:42:00Z", change=-36.5),     # 13:42 白天盤（國巨期沒有夜盤）
                yahoo_row("WCDF&", 2026, 2008, "2026-12-12T02:00:00Z"),                   # 明天：不收
                yahoo_row("WZZF&", 10, 9, "2026-12-11T05:00:00Z"), "bad", {"symbol": "WCCF&", "price": {"raw": "-"}}]
        out = module.parse_yahoo(rows, {module.yahoo_symbol(c): c for c in ("TXF", "LXF", "CDF", "CCF")}, clock)
        self.assertEqual(list(out), ["LXF"])
        self.assertEqual(out["LXF"], {"last": 330.5, "ref": 367.0, "diff": -36.5, "pct": None, "volume": None, "time": "13:42:00",
                                      "date": "2026-12-11", "symbol": "LXF", "source": "yahoo"})
        self.assertEqual([module.yahoo_symbol(c) for c in ("TXF", "MXF", "tmf", "CDF")], ["WTX&", "WMT&", "WTM&", "WCDF&"])

    def test_yahoo_requests_in_chunks_and_backs_off(self) -> None:
        import gzip
        import io
        import json

        urls: list[str] = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def ok(request, timeout=0):
            urls.append(request.full_url)
            self.assertEqual(request.get_header("Accept-encoding"), "gzip")
            return Resp(gzip.compress(json.dumps([yahoo_row("WCDF&", 2026, 2008, "2026-12-11T02:00:01Z")]).encode("utf-8")))

        cids = ["TXF"] + [f"{chr(65 + i // 26)}{chr(65 + i % 26)}F" for i in range(119)]
        clock = datetime(2026, 12, 11, 10, 0, 5, tzinfo=module.TW_TZ)
        with patch("urllib.request.urlopen", ok):
            out = self.real_yahoo(cids, clock)
        self.assertEqual(len(urls), 3)                                                   # 120 檔：每 50 檔一批（Yahoo 超過 70 檔回 400）
        self.assertTrue(urls[-1].endswith(",WTX%26"))                                    # & 要編碼（W<商品代號>&）
        self.assertEqual(out["CDF"]["last"], 2026.0)

        def blocked(request, timeout=0):
            urls.append(request.full_url)
            raise OSError("timeout")

        urls.clear()
        with patch("urllib.request.urlopen", blocked):
            with self.assertRaises(OSError):
                self.real_yahoo(["CDF"], clock)
            with self.assertRaises(RuntimeError):
                self.real_yahoo(["CDF"], clock)                                          # 60 秒內不再問
        self.assertEqual(len(urls), 1)

    def test_stale_board_instead_of_503(self) -> None:
        """2026-12-11 審查：MIS、Yahoo 都讀不到：給上一份好的看板（stale），60 秒內不重算；連上一份都沒有才往上丟（503），也 60 秒內不重算。"""
        calls: list[int] = []
        results: list = [RuntimeError("期交所股期報價全部抓不到"), {"status": "ok", "quotes": {"2330": {"price": 1.0}}, "tx": None, "generatedAt": "2026-12-11T10:00:00+08:00"},
                         RuntimeError("期交所股期報價全部抓不到")]

        def compute(_codes):
            calls.append(1)
            result = results[len(calls) - 1]
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(module, "compute_board", compute), patch.object(module, "board_underlyings", lambda: ["2330"]):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    module.get_stock_futures_board()
            self.assertEqual(len(calls), 1)                                              # 沒有上一份：失敗後 60 秒內不重算
            module._cache["failedAt"] -= module.FAIL_BACKOFF_SECONDS + 1
            self.assertNotIn("stale", module.get_stock_futures_board())
            module._cache["at"] -= module.CACHE_SECONDS + 1                              # 快取過期
            stale = module.get_stock_futures_board()
            self.assertEqual((stale["status"], stale["stale"], stale["quotes"]["2330"]["price"], stale["generatedAt"]),
                             ("ok", True, 1.0, "2026-12-11T10:00:00+08:00"))
            self.assertIn("全部抓不到", stale["staleError"])
            self.assertIs(module.get_stock_futures_board(), stale)                       # 一樣快取 60 秒
        self.assertEqual(len(calls), 3)

    def test_never_touches_shioaji(self) -> None:
        """2026-12-11：看板整條路（標的清單、股期、台指期、收盤抓取）都不能碰永豐（股期共享連線、Snapshot、期貨合約）。"""
        import stock_futures_rank
        import stock_futures_service
        import txf_mis

        def boom(*_a, **_k):
            raise AssertionError("不可以碰永豐")

        mis_tx = {"RtData": {"QuoteList": [{"SymbolID": "TXFL6-F", "CLastPrice": "36554.00", "CRefPrice": "38968.00", "CDiff": "-2414.00",
                                             "CDiffRate": "-6.19", "CTime": "134500", "CDate": "20261211"}]}}
        payload = {"status": "ok", "quotes": {"CDF": live("CDF", 2010.0, 2008.0, 0.1)}}
        with patch.object(stock_futures_service, "get_stock_futures_quote_service", boom), \
                patch.object(stock_futures_service, "resolve_front_month_contract", boom), \
                patch("futures_bar_bootstrap._lookup_api_contract", boom), \
                patch.object(stock_futures_rank, "contracts", lambda fetcher=None: CONTRACTS), \
                patch.object(stock_futures_rank, "live_payload", lambda fetcher=None: payload), \
                patch.object(txf_mis, "quote_list", lambda market, cid="TXF", kind=None: mis_tx), \
                patch.object(module, "board_underlyings", lambda: ["2330"]):
            out = module.get_stock_futures_board()
        self.assertEqual(out["quotes"]["2330"]["price"], 2010.0)
        self.assertEqual(out["tx"]["price"], 36554.0)

    def test_close_grab_schedule(self) -> None:
        from datetime import datetime
        tz = module.TW_TZ
        at = lambda h, m: datetime(2026, 12, 9, h, m, tzinfo=tz)
        self.assertIsNone(module._due_grab(at(13, 45), set()))                       # 還沒收完
        self.assertEqual(module._due_grab(at(13, 46), set()), "2026-12-09 13:46")
        self.assertIsNone(module._due_grab(at(13, 47), {"2026-12-09 13:46"}))         # 抓過了，下一次 13:52
        self.assertEqual(module._due_grab(at(14, 0), {"2026-12-09 13:46"}), "2026-12-09 13:52")
        self.assertIsNone(module._due_grab(at(15, 0), set()))                         # 15:00 夜盤開始就不抓（會抓到夜盤的）
        self.assertEqual(module._due_grab(at(14, 57), {"2026-12-08 14:56", "2026-12-09 13:46", "2026-12-09 13:52", "2026-12-09 14:30"}), "2026-12-09 14:56")

    def test_contract_map_falls_back_to_last_good_copy(self) -> None:
        """期交所標的清單網頁讀不到：用記憶體裡上一份；重新部署（記憶體清空）讀資料庫那份；都沒有才算失敗。"""
        quotes = {"CDF": live("CDF", 2010.0, 2008.0, 0.1, time="10:00:01")}
        board(["2330"], quotes, now=at(11, 10, 0))

        def down():
            raise OSError("taifex down")

        out = module.compute_board(["2330"], contracts_of=down, live_quotes=lambda: quotes, tx_live=lambda: None, now=at(11, 10, 1))
        self.assertEqual(out["quotes"]["2330"]["futuresCode"], "CDFL6")
        module._map_state.update({"map": None, "failedAt": float("-inf")})
        out = module.compute_board(["2330"], contracts_of=down, live_quotes=lambda: quotes, tx_live=lambda: None, now=at(11, 10, 2))
        self.assertEqual(out["resolved"], 1)                                            # 資料庫那份
        with database.get_connection() as connection:
            connection.execute("DELETE FROM stock_futures_board_meta")
        module._map_state.update({"map": None, "failedAt": float("-inf")})
        with self.assertRaises(RuntimeError):
            module.compute_board(["2330"], contracts_of=down, live_quotes=lambda: quotes, tx_live=lambda: None, now=at(11, 10, 3))

    def test_contract_list_failure_backs_off(self) -> None:
        """標的清單網頁逾時 30 秒：抓不到 10 分鐘內不再試（看板每分鐘算一次，不要每次都卡住）。"""
        import stock_futures_rank

        calls = []

        def down(fetcher=None):
            calls.append(1)
            raise OSError("timeout")

        board(["2330"], {"CDF": live("CDF", 2010.0, 2008.0, 0.1)}, now=at(11, 10, 0))   # 先有一份好的
        with patch.object(stock_futures_rank, "contracts", down):
            for minute in (1, 2, 3):
                module.compute_board(["2330"], live_quotes=lambda: {}, tx_live=lambda: None, now=at(11, 19, minute))
        self.assertEqual(len(calls), 1)

    def test_all_mis_fail_raises_but_after_hours_keeps_day_close(self) -> None:
        def down():
            raise OSError("MIS blocked")

        with self.assertRaises(RuntimeError):
            module.compute_board(["2330"], contracts_of=lambda: CONTRACTS, live_quotes=down, tx_live=down, now=at(11, 10, 0))
        board(["2330"], {"CDF": live("CDF", 2010.0, 2008.0, 0.1)}, live("TXF", 36554.0, 38968.0, -6.19, time="13:45:00"), now=at(11, 13, 46))
        out = module.compute_board(["2330"], contracts_of=lambda: CONTRACTS, live_quotes=down, tx_live=down, now=at(11, 20, 0))
        self.assertEqual((out["quotes"]["2330"]["price"], out["quotes"]["2330"]["session"]), (2010.0, "day-close"))
        self.assertEqual((out["tx"]["price"], out["tx"]["session"]), (36554.0, "day-close"))
        self.assertEqual(len(out["errors"]), 2)

    def test_underlyings_only_ranked_groups_with_futures(self) -> None:
        groups = {"半導體": [("2330", "台積電"), ("1101", "台泥")], "金融股": [("2886", "兆豐金")], "股期標的": [("2454", "聯發科")]}
        with patch("stock_groups.STOCK_GROUPS", groups), patch("stock_trading_eligibility.has_stock_futures", lambda c: c in {"2330", "2886", "2454"}):
            self.assertEqual(module.board_underlyings(), ["2330"])

    def test_tx_after_hours_is_day_close(self) -> None:
        """MIS 日盤那一列收盤後（夜盤時間）就是白天盤收盤：bot 72 標「白天盤收盤」（session＝day-close）；MIS 讀不到給記下來的（重新部署讀資料庫）。"""
        def down():
            raise OSError("MIS blocked")

        close = live("TXF", 36554.0, 38968.0, -6.19, time="13:45:00")
        out = board([], {}, close, now=at(11, 13, 50))
        self.assertEqual((out["tx"]["time"], out["tx"]["session"]), ("2026-12-11T13:45:00+08:00", "day"))   # 13:45～15:00 照舊標白天盤
        out = board([], {}, close, now=at(11, 19, 30))
        self.assertEqual((out["tx"]["changePct"], out["tx"]["session"]), (-6.19, "day-close"))              # 夜盤時間：白天盤收盤
        module._tx_day.update({"quote": None, "loaded": False})                                            # 晚上重新部署：記憶體清空
        out = module.compute_board([], contracts_of=lambda: CONTRACTS, live_quotes=lambda: {}, tx_live=down, now=at(11, 20, 0))
        self.assertEqual((out["tx"]["price"], out["tx"]["session"]), (36554.0, "day-close"))                # 從資料庫讀回白天盤收盤
        stale = live("TXF", 38968.0, 38000.0, 2.55, date="2026-12-10", time="13:45:00")                     # MIS 還是前一天那份
        out = board([], {}, stale, now=at(11, 21, 0))
        self.assertEqual(out["tx"]["price"], 36554.0)                                                       # 記下來的比較新
        out = board([], {}, live("TXF", 36700.0, 36554.0, 0.4, date="2026-12-12", time="08:30:00"), now=at(12, 8, 30))
        self.assertEqual((out["tx"]["price"], out["tx"]["session"]), (36700.0, "day-close"))                # 星期六：不是交易日，不算白天盤
        with database.get_connection() as connection:
            connection.execute("DELETE FROM stock_futures_board_meta")
        module._tx_day.update({"quote": None, "loaded": False})
        out = module.compute_board([], contracts_of=lambda: CONTRACTS, live_quotes=lambda: {}, tx_live=down, now=at(12, 9, 0))
        self.assertIsNone(out["tx"])                                                                       # 都沒有就不給

    def test_stock_futures_keep_the_day_close_after_three_pm(self) -> None:
        """2026-12-08：收盤後給白天盤收盤那筆（晚上重新部署也讀得回來）；2026-12-11 改 MIS 後，MIS 日盤那一列比記下來的新就用 MIS 的。"""
        day = {"LXF": live("LXF", 357.5, 360.0, -0.69, date="2026-12-08", time="13:42:00"),
               "VRF": live("VRF", 995.0, 1000.0, -0.5, date="2026-12-08", time="13:44:00")}
        out = board(["2327", "6442"], day, now=at(8, 13, 46))
        self.assertEqual((out["quotes"]["2327"]["changePct"], out["quotes"]["2327"]["session"]), (-0.69, "day"))
        evening = {"LXF": live("LXF", 357.5, 357.5, 0.0, date="2026-12-08", time="13:42:00")}             # 一樣時間、漲跌變 0；光聖整個沒回
        out = board(["2327", "6442"], evening, now=at(8, 19, 56))
        self.assertEqual((out["quotes"]["2327"]["changePct"], out["quotes"]["2327"]["session"]), (-0.69, "day-close"))
        self.assertEqual(out["quotes"]["6442"]["changePct"], -0.5)                         # 晚上整個沒回的也補回來
        self.assertEqual(out["count"], 2)
        module._sf_day.update({"date": None, "quotes": {}, "loaded": False})              # 晚上重新部署：記憶體清空
        out = board(["2327", "6442"], {}, now=at(8, 20, 30))
        self.assertEqual(out["quotes"]["6442"]["changePct"], -0.5)                         # 從資料庫讀回白天盤收盤
        newer = {"LXF": live("LXF", 362.0, 357.5, 1.26, date="2026-12-09", time="13:44:59")}   # 12/09 白天後端沒在跑、沒記到
        out = board(["2327", "6442"], newer, now=at(9, 19, 0))
        self.assertEqual((out["quotes"]["2327"]["changePct"], out["quotes"]["2327"]["session"]), (1.26, "day-close"))
        self.assertEqual(out["quotes"]["6442"]["time"], "2026-12-08T13:44:00+08:00")      # MIS 沒有的照樣給記下來的
        nxt = {"LXF": live("LXF", 360.0, 357.5, 0.7, date="2026-12-10", time="08:50:00"), "VRF": live("VRF", 1000.0, 995.0, 0.5, date="2026-12-10", time="08:50:00")}
        out = board(["2327", "6442"], nxt, now=at(10, 8, 51))
        self.assertEqual((out["quotes"]["2327"]["changePct"], out["quotes"]["2327"]["session"]), (0.7, "day"))   # 隔天開盤照新的

    def test_endpoint_returns_503_on_error(self) -> None:
        from fastapi.testclient import TestClient

        import persistent_app

        with patch.object(module, "get_stock_futures_board", side_effect=RuntimeError("股期共享連線還沒準備好")):
            resp = TestClient(persistent_app.app).get("/api/hub/stock-futures-board")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["status"], "error")


class SnapshotApiTests(unittest.TestCase):
    def test_snapshot_api_works_when_stock_futures_subscriptions_disabled(self) -> None:
        # 正式環境關掉股期即時訂閱（名額留給現貨逐筆），Snapshot 不訂閱，照樣要拿得到共享連線
        import stock_futures_service as sfs

        service = sfs.StockFuturesQuoteService(api_factory=lambda: object())
        service._stock_futures_enabled = False
        pool_api = object()
        service._pools = [SimpleNamespace(healthy=False, api=object()), SimpleNamespace(healthy=True, api=pool_api)]
        with patch.object(service, "_ensure_pools", lambda: None):
            self.assertIs(service.snapshot_api(), pool_api)
            service._pools = [SimpleNamespace(healthy=False, api=object())]
            with self.assertRaises(RuntimeError):
                service.snapshot_api()


if __name__ == "__main__":
    unittest.main()
