from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from fastapi.testclient import TestClient

import disposition_stocks as module
import persistent_app

TODAY = date(2026, 9, 22)
_taifex_offline = patch("stock_futures_rank.contracts", side_effect=OSError("測試不連期交所"))


def setUpModule():
    # 2026-12-11：股期種類改看期交所標的清單（網路）；warm_trading_eligibility 的測試不要真的去連期交所
    _taifex_offline.start()


def tearDownModule():
    _taifex_offline.stop()


class ParsingTests(unittest.TestCase):
    def test_roc_and_gregorian_dates(self) -> None:
        self.assertEqual(module.parse_date("1150922"), date(2026, 9, 22))
        self.assertEqual(module.parse_date("115/09/22"), date(2026, 9, 22))
        self.assertEqual(module.parse_date("2026-09-22"), date(2026, 9, 22))
        self.assertEqual(module.parse_date("20260922"), date(2026, 9, 22))
        self.assertIsNone(module.parse_date(""))
        self.assertIsNone(module.parse_date("n/a"))

    def test_period_text(self) -> None:
        self.assertEqual(module.parse_period("1150923～1151006"), (date(2026, 9, 23), date(2026, 10, 6)))
        self.assertEqual(module.parse_period("115/09/23~115/10/06"), (date(2026, 9, 23), date(2026, 10, 6)))
        self.assertEqual(module.parse_period("2026-09-23至2026-10-06"), (date(2026, 9, 23), date(2026, 10, 6)))
        self.assertEqual(module.parse_period(None), (None, None))

    def test_extract_twse_like_rows_keeps_only_active_ones(self) -> None:
        rows = [
            {"Date": "1150919", "Number": "1", "Code": "8996", "Name": "高力", "DispositionPeriod": "1150922～1151006", "Reason": "連續三次"},
            {"Date": "1150901", "Number": "2", "Code": "2330", "Name": "台積電", "DispositionPeriod": "1150902～1150915", "Reason": "x"},
            {"Date": "1150922", "Number": "3", "Code": "ABC", "Name": "壞代號"},
        ]
        result = module.extract_rows(rows, source="twse", today=TODAY)
        self.assertEqual(sorted(result), ["8996"])
        self.assertEqual(result["8996"]["end"], "2026-10-06")
        self.assertEqual(result["8996"]["reason"], "連續三次")

    def test_extract_tpex_like_rows_with_separate_start_end_and_fallback(self) -> None:
        rows = [
            {"SecuritiesCompanyCode": "3661", "CompanyName": "世芯-KY", "DispositionStartDate": "2026/09/18", "DispositionEndDate": "2026/10/01"},
            {"SecuritiesCompanyCode": "6442", "CompanyName": "光聖", "Date": "1150915"},  # 沒有期間欄：公布起 14 天內當處置中
            {"SecuritiesCompanyCode": "1582", "CompanyName": "信錦", "Date": "1150801"},  # 太久以前
        ]
        result = module.extract_rows(rows, source="tpex", today=TODAY)
        self.assertEqual(sorted(result), ["3661", "6442"])
        self.assertEqual(result["3661"]["start"], "2026-09-18")


class RefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        module._map = {}
        module._status = {"fetchedAt": None, "sources": {}, "count": 0}

    def tearDown(self) -> None:
        module._map = {}

    def test_refresh_merges_both_sources_and_keeps_a_failing_sources_previous_list(self) -> None:
        payloads = {
            module.TWSE_URL: [{"Code": "8996", "Name": "高力", "DispositionPeriod": "1150922～1151006"}],
            module.TPEX_URL: [{"SecuritiesCompanyCode": "3661", "CompanyName": "世芯-KY", "DispositionPeriod": "1150918～1151001"}],
        }
        status = module.refresh(fetcher=lambda url: payloads[url], today=TODAY, punish_fetcher=lambda: None)
        self.assertEqual(status["count"], 2)
        self.assertEqual(status["codes"], ["3661", "8996"])
        self.assertTrue(status["sources"]["twse"]["ok"])
        self.assertIn("Code", status["sources"]["twse"]["fields"])
        self.assertTrue(module.is_disposition("8996"))

        def flaky(url):
            if url == module.TPEX_URL:
                raise RuntimeError("HTTP 503")
            return [{"Code": "2330", "Name": "台積電", "DispositionPeriod": "1150922～1151006"}]

        status = module.refresh(fetcher=flaky, today=TODAY, punish_fetcher=lambda: None)
        self.assertEqual(status["codes"], ["2330", "3661"])  # 櫃買那邊失敗就沿用上次的 3661
        self.assertFalse(status["sources"]["tpex"]["ok"])
        self.assertIn("HTTP 503", status["sources"]["tpex"]["error"])


class PunishTests(unittest.TestCase):
    def setUp(self) -> None:
        module._map = {}
        module._status = {"fetchedAt": None, "sources": {}, "count": 0}

    def tearDown(self) -> None:
        module._map = {}

    @staticmethod
    def _punish():
        # Shioaji api.punish() 是欄狀資料：每個欄位一個 list，日期是 date／datetime 物件。
        from datetime import datetime as dt
        from types import SimpleNamespace

        payload = SimpleNamespace(
            code=["8996", "3661", "2330", "ABC"],
            start_date=[date(2026, 9, 22), date(2026, 9, 18), date(2026, 9, 1), date(2026, 9, 22)],
            end_date=[date(2026, 10, 6), dt(2026, 10, 1, 0, 0), date(2026, 9, 15), date(2026, 10, 6)],
            updated_at=[None, None, None, None],
            interval=["5", "5", "5", "5"],
            unit_limit=[None, None, None, None],
            total_limit=[None, None, None, None],
            description=["連續三次", "第二次處置", "x", "壞代號"],
            announced_date=[date(2026, 9, 19), date(2026, 9, 17), date(2026, 8, 30), date(2026, 9, 19)],
        )
        payload.keys = lambda: ["code", "start_date", "end_date", "description", "announced_date"]
        return payload

    def test_extract_punish_columns_keeps_only_active_valid_codes(self) -> None:
        result = module.extract_punish(self._punish(), today=TODAY)
        self.assertEqual(sorted(result), ["3661", "8996"])
        self.assertEqual(result["8996"]["end"], "2026-10-06")
        self.assertEqual(result["8996"]["reason"], "連續三次")
        self.assertEqual(result["3661"]["end"], "2026-10-01")
        self.assertEqual(result["3661"]["source"], "shioaji")
        self.assertEqual(module.extract_punish(None, today=TODAY), {})
        self.assertEqual(module.extract_punish({"code": []}, today=TODAY), {})

    def test_refresh_uses_shioaji_punish_when_tpex_is_blocked(self) -> None:
        def fetcher(url):
            if url == module.TPEX_URL:
                raise RuntimeError("HTTPError: HTTP Error 403: Forbidden")
            return [{"Code": "8996", "Name": "高力", "DispositionPeriod": "1150922～1151006"}]

        status = module.refresh(fetcher=fetcher, today=TODAY, punish_fetcher=self._punish)
        self.assertEqual(status["codes"], ["3661", "8996"])  # 櫃買的 3661 靠 shioaji punish 補上
        self.assertTrue(status["sources"]["shioaji"]["ok"])
        self.assertEqual(status["sources"]["shioaji"]["active"], 2)
        self.assertEqual(status["sources"]["shioaji"]["rows"], 4)
        self.assertIn("code", status["sources"]["shioaji"]["fields"])
        self.assertFalse(status["sources"]["tpex"]["ok"])
        self.assertTrue(module.is_disposition("3661"))
        # 兩邊都有的代號保留期間較晚的那筆
        self.assertEqual(module.get_disposition_map()["8996"]["end"], "2026-10-06")

    def test_refresh_reports_not_logged_in_and_keeps_previous_shioaji_rows(self) -> None:
        module.refresh(fetcher=lambda url: [], today=TODAY, punish_fetcher=self._punish)
        self.assertTrue(module.is_disposition("3661"))
        status = module.refresh(fetcher=lambda url: [], today=TODAY, punish_fetcher=lambda: None)
        self.assertFalse(status["sources"]["shioaji"]["ok"])
        self.assertIn("未登入", status["sources"]["shioaji"]["error"])
        self.assertEqual(status["codes"], ["3661", "8996"])  # 沒登入就沿用上一次 shioaji 的清單

        def boom():
            raise RuntimeError("timeout")

        status = module.refresh(fetcher=lambda url: [], today=TODAY, punish_fetcher=boom)
        self.assertIn("timeout", status["sources"]["shioaji"]["error"])
        self.assertEqual(status["codes"], ["3661", "8996"])


class EmptyListFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        module._map = {}
        module._status = {"fetchedAt": None, "sources": {}, "count": 0}

    def tearDown(self) -> None:
        module._map = {}

    def test_empty_punish_after_hours_keeps_entries_still_within_their_period(self) -> None:
        # 永豐 punish 盤後回 0 筆（不是失敗）：上櫃處置股一到收盤就會沒有「處置到幾號」，
        # 所以上一次仍在期間內的先沿用；期間過了的不留。
        module.refresh(fetcher=lambda url: [], today=TODAY, punish_fetcher=PunishTests._punish)
        self.assertEqual(module.get_disposition_map()["3661"]["end"], "2026-10-01")

        status = module.refresh(fetcher=lambda url: [], today=TODAY, punish_fetcher=lambda: {"code": []})
        self.assertTrue(status["sources"]["shioaji"]["ok"])
        self.assertEqual(status["sources"]["shioaji"]["active"], 2)
        self.assertIn("沿用", status["sources"]["shioaji"]["note"])
        self.assertEqual(status["codes"], ["3661", "8996"])
        self.assertEqual(module.get_disposition_map()["3661"]["end"], "2026-10-01")

        # 過了 3661 的迄日再回空清單：3661 掉出去、8996（到 10/06）還在
        status = module.refresh(fetcher=lambda url: [], today=date(2026, 10, 2), punish_fetcher=lambda: {"code": []})
        self.assertEqual(status["codes"], ["8996"])

    def test_empty_list_without_previous_entries_stays_empty(self) -> None:
        status = module.refresh(fetcher=lambda url: [], today=TODAY, punish_fetcher=lambda: {"code": []})
        self.assertEqual(status["codes"], [])
        self.assertNotIn("note", status["sources"]["shioaji"])


class StockFlagsEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(persistent_app.app)
        module._map = {}

    def tearDown(self) -> None:
        module._map = {}

    def test_returns_flags_for_every_group_stock_with_disposition(self) -> None:
        module._map = {"8996": {"code": "8996", "name": "高力", "start": "2026-09-22", "end": "2026-10-06", "reason": "連續三次", "source": "twse"}}

        import stock_trading_eligibility as eligibility_module

        class FakeContract:
            def __init__(self, code):
                self.margin_trading_balance = 1
                self.short_selling_balance = 0 if code == "8996" else 1
                self.day_trade = "Yes"

        class FakeService:
            def _resolve_stock_contract(self, code):
                return FakeContract(code)

        eligibility_module.clear_trading_eligibility_cache()
        # 端點只讀快取：先像背景更新那樣暖一輪，再打端點。
        with patch.object(eligibility_module, "start_trading_eligibility_warmer", lambda provider: False), \
                patch.object(persistent_app, "start_trading_eligibility_warmer", lambda provider: False):
            eligibility_module.warm_trading_eligibility(["8996", "2317"], service=FakeService())
            resp = self.client.get("/api/hub/stock-flags")
        eligibility_module.clear_trading_eligibility_cache()
        data = resp.json()
        self.assertEqual(resp.status_code, 200)
        self.assertGreater(len(data["stocks"]), 300)
        self.assertEqual(data["stocks"]["8996"]["disposition"], True)
        self.assertEqual(data["stocks"]["8996"]["dispositionUntil"], "2026-10-06")
        self.assertEqual(data["stocks"]["8996"]["dispositionStart"], "2026-09-22")
        self.assertIsNone(data["stocks"]["2317"]["dispositionStart"])
        self.assertEqual(data["stocks"]["8996"]["shortable"], False)
        self.assertEqual(data["stocks"]["2317"]["disposition"], False)
        self.assertTrue(data["stocks"]["2317"]["hasStockFutures"])
        self.assertIsNone(data["stocks"]["2881"]["marginable"])  # 沒暖到的代號是「還不知道」，不是 false
        # 只在股期標的清單、不在 43 個族群裡的股票不列（2026-09-24 使用者：只掃 43 個族群）
        self.assertNotIn("2330", data["stocks"])
        self.assertNotIn("1101", data["stocks"])
        self.assertEqual(data["eligibilityWarmer"]["resolved"], 2)
        self.assertEqual(data["dispositionCodes"], ["8996"])
        self.assertEqual(data["dispositionLevelCodes"], [])
        self.assertIn("sources", data["disposition"])

    def test_market_flags_cover_stocks_outside_the_groups_in_compact_rows(self) -> None:
        """2026-12-26：選股頁的 K 線圖要標全市場每一檔的可交易條件（族群以外的也要）。"""
        import stock_trading_eligibility as eligibility_module
        from types import SimpleNamespace

        module._map = {"9903": {"code": "9903", "name": "測試三", "start": "2026-12-20", "end": "2026-12-31", "reason": "連續三次", "source": "twse"},
                       "9905": {"code": "9905", "name": "測試五", "start": "2026-12-20", "end": "2026-12-30", "reason": "連續三次", "source": "twse"}}

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                if base.code == "9903":
                    return SimpleNamespace(day_trade="OnlyBuy", margin_loan_ratio=0, short_margin_ratio=0.9, short_selling_suspended=True,
                                           attention_flag=True, update_date="2026/12/24")
                if base.code == "9902":
                    return SimpleNamespace(day_trade="No", margin_loan_ratio=0.6, short_margin_ratio=0, update_date="2026/12/24")
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9, update_date="2026/12/24")

        service = SimpleNamespace(api=SimpleNamespace(contracts=Contracts()))
        eligibility_module.clear_trading_eligibility_cache()
        with patch.object(persistent_app, "start_trading_eligibility_warmer", lambda *a, **k: False), \
                patch.object(persistent_app, "_market_stock_codes", lambda: ["9901", "9902", "9903", "9904", "9905"]), \
                patch.object(persistent_app, "_market_otc_codes", lambda: ["9902", "9904"]), \
                patch.object(persistent_app, "_group_stock_codes", lambda: ["2317"]):
            eligibility_module.warm_market_eligibility(["9901", "9902", "9903"], service=service)
            resp = self.client.get("/api/hub/stock-flags/market")
        eligibility_module.clear_trading_eligibility_cache()
        data = resp.json()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(data["fields"], ["marginable", "shortable", "dayTrade", "disposition", "attention", "suspended", "dispositionUntil"])
        self.assertEqual(data["rows"]["9901"], [1, 1, "yes", 0, 0, 0, None])
        self.assertEqual(data["rows"]["9902"], [1, 0, "no", 0, 0, 0, None])               # 停券、不能現股當沖
        self.assertEqual(data["rows"]["9903"], [0, 0, "onlybuy", 1, 1, 0, "2026-12-31"])  # 停資、停券、只能先買後賣、處置、注意
        self.assertNotIn("9904", data["rows"])                                            # 還不知道、也不是處置股：不列
        self.assertEqual(data["rows"]["9905"], [None, None, None, 1, 0, 0, "2026-12-30"])  # 還不知道，但公告說是處置股：照列
        self.assertNotIn("2317", data["rows"])                                            # 族群的也在範圍內，沒暖到一樣不列
        self.assertEqual((data["total"], data["count"], data["unknown"]), (6, 4, 3))
        self.assertEqual(data["infoDate"], "2026-12-24")
        self.assertEqual(data["otc"], ["9902", "9904"])                                   # 哪些是上櫃：rows 還沒列的也算
        self.assertEqual(data["warmer"]["resolved"], 3)

    def test_market_flags_use_margin_shortable_only_when_it_matches_credit_and_skip_guessed_rows(self) -> None:
        """2026-12-26 複查：停券多看個股資訊的 margin_shortable（對過信用額度才用）；只有用餘額猜的來源不標融資融券。"""
        import stock_trading_eligibility as eligibility_module

        def row(**extra):
            base = {"marginable": True, "shortable": True, "dayTradeEligible": True, "dayTrade": "yes", "source": "info",
                    "dispositionLevel": 0, "infoDate": "2026-12-24"}
            base.update(extra)
            return base

        cache = {"9901": row(marginShortable=False), "9902": row(marginShortable=True),
                 "9903": row(source="stocks", marginable=False, shortable=False),
                 "9904": row(source="info+credit", marginShortable=False)}           # 有信用額度的：券商說了算，不改
        module._map = {}
        for use in (True, False):
            eligibility_module.clear_trading_eligibility_cache()
            eligibility_module._cache.update({k: dict(v) for k, v in cache.items()})
            eligibility_module._cache_day = eligibility_module._today()
            with patch.object(persistent_app, "start_trading_eligibility_warmer", lambda *a, **k: False), \
                    patch.object(persistent_app, "_market_stock_codes", lambda: ["9901", "9902", "9903", "9904"]), \
                    patch.object(persistent_app, "_group_stock_codes", lambda: []), \
                    patch.object(eligibility_module, "market_short_rule", lambda use=use: {"samples": 60, "agree": 60 if use else 0, "use": use}):
                data = self.client.get("/api/hub/stock-flags/market").json()
            self.assertEqual(data["rows"]["9901"][:3], [1, 0 if use else 1, "yes"])   # 對得上才把「不能融券賣出」當停券
            self.assertEqual(data["rows"]["9902"][:3], [1, 1, "yes"])
            self.assertEqual(data["rows"]["9903"][:3], [None, None, "yes"])           # 餘額猜的：融資融券不標，當沖照標
            self.assertEqual(data["rows"]["9904"][:3], [1, 1, "yes"])
            self.assertEqual(data["shortRule"]["use"], use)
        eligibility_module.clear_trading_eligibility_cache()

    def test_market_codes_list_is_cached_and_survives_a_read_failure(self) -> None:
        import grail_radar

        persistent_app._market_codes_cache.update({"at": float("-inf"), "codes": []})
        with patch.object(grail_radar, "_universe", lambda: {"9902": {"market": "OTC"}, "9901": {"market": "TSE"}, "9903": {}}):
            self.assertEqual(persistent_app._market_stock_codes(), ["9901", "9902", "9903"])
        with patch.object(grail_radar, "_universe", side_effect=RuntimeError("不該再讀")):
            self.assertEqual(persistent_app._market_stock_codes(), ["9901", "9902", "9903"])       # 10 分鐘內不重讀
            self.assertEqual(persistent_app._market_otc_codes(), ["9902"])                         # 上櫃的那幾檔跟著同一份快取
            persistent_app._market_codes_cache["at"] = float("-inf")
            self.assertEqual(persistent_app._market_otc_codes(), ["9902"])                         # 讀不到：沿用上一份
            self.assertEqual(persistent_app._market_stock_codes(), ["9901", "9902", "9903"])
        persistent_app._market_codes_cache.update({"at": float("-inf"), "codes": [], "otc": []})

    def test_disposition_level_from_contract_info_counts_as_disposition(self) -> None:
        import stock_trading_eligibility as eligibility_module
        from types import SimpleNamespace

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                level = 1 if base.code == "3661" else 0
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9, disposition_level=level)

        eligibility_module.clear_trading_eligibility_cache()
        with patch.object(eligibility_module, "start_trading_eligibility_warmer", lambda provider: False), \
                patch.object(persistent_app, "start_trading_eligibility_warmer", lambda provider: False), \
                patch.object(persistent_app, "disposition_status", lambda: {"sources": {"shioaji": {"ok": False}, "twse": {"ok": True}, "tpex": {"ok": False}}}):
            eligibility_module.warm_trading_eligibility(["3661", "2317"], service=SimpleNamespace(api=SimpleNamespace(contracts=Contracts())))
            resp = self.client.get("/api/hub/stock-flags")
        eligibility_module.clear_trading_eligibility_cache()
        data = resp.json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["stocks"]["3661"]["disposition"])  # 公告清單沒抓齊，靠個股資訊列的處置等級
        self.assertEqual(data["stocks"]["3661"]["dispositionReason"], "永豐合約處置等級 1")
        self.assertFalse(data["stocks"]["2317"]["disposition"])
        self.assertEqual(data["dispositionCodes"], ["3661"])
        self.assertEqual(data["dispositionLevelCodes"], ["3661"])
        self.assertEqual(data["counts"]["disposition"], 1)

    def test_disposition_level_ignored_when_official_list_fetched(self) -> None:
        # 2026-10-16：和益 10/15 處置到期，永豐合約的處置等級隔天還是 1；公告清單抓得到時以公告為準
        import stock_trading_eligibility as eligibility_module
        from types import SimpleNamespace

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                return SimpleNamespace(day_trade="No", margin_loan_ratio=0.6, short_margin_ratio=0.9, disposition_level=1 if base.code == "1709" else 0)

        eligibility_module.clear_trading_eligibility_cache()
        with patch.object(eligibility_module, "start_trading_eligibility_warmer", lambda provider: False), \
                patch.object(persistent_app, "start_trading_eligibility_warmer", lambda provider: False), \
                patch.object(persistent_app, "disposition_status", lambda: {"sources": {"shioaji": {"ok": True}, "twse": {"ok": True}, "tpex": {"ok": False}}}):
            eligibility_module.warm_trading_eligibility(["1709"], service=SimpleNamespace(api=SimpleNamespace(contracts=Contracts())))
            resp = self.client.get("/api/hub/stock-flags")
        eligibility_module.clear_trading_eligibility_cache()
        data = resp.json()
        self.assertFalse(data["stocks"]["1709"]["disposition"])
        self.assertIsNone(data["stocks"]["1709"]["dispositionReason"])
        self.assertEqual(data["dispositionLevelCodes"], ["1709"])   # 診斷用：合約等級照列

    def test_stock_flags_report_mini_stock_futures(self) -> None:
        # 2026-10-16：K 線圖要標「有小型股期」；期貨合約還沒掃過時不標（None）
        import stock_trading_eligibility as eligibility_module

        eligibility_module.clear_trading_eligibility_cache()
        kinds = {"2330": {"regular": True, "mini": True}, "1101": {"regular": False, "mini": False}}
        with patch.object(persistent_app, "start_trading_eligibility_warmer", lambda provider: False), \
                patch.object(persistent_app, "_group_stock_codes", lambda: ["2330", "1101"]), \
                patch.object(eligibility_module, "stock_futures_kinds", lambda code: kinds.get(code, {"regular": False, "mini": False})):
            data = self.client.get("/api/hub/stock-flags").json()
        self.assertTrue(data["stocks"]["2330"]["hasMiniStockFutures"])
        self.assertTrue(data["stocks"]["2330"]["hasStockFutures"])
        self.assertFalse(data["stocks"]["1101"]["hasMiniStockFutures"])
        self.assertEqual(data["counts"]["miniStockFutures"], 1)
        with patch.object(persistent_app, "start_trading_eligibility_warmer", lambda provider: False), \
                patch.object(persistent_app, "_group_stock_codes", lambda: ["2330"]), \
                patch.object(eligibility_module, "stock_futures_kinds", lambda code: None):
            data = self.client.get("/api/hub/stock-flags").json()
        self.assertIsNone(data["stocks"]["2330"]["hasMiniStockFutures"])


if __name__ == "__main__":
    unittest.main()
