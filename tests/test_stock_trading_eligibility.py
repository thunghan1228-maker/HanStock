import unittest
from unittest.mock import patch

import stock_trading_eligibility as module

_taifex_offline = patch("stock_futures_rank.contracts", side_effect=OSError("測試不連期交所"))


def setUpModule():
    # 2026-12-11：股期種類改看期交所標的清單（網路）；warm_trading_eligibility 的測試不要真的去連期交所
    _taifex_offline.start()


def tearDownModule():
    _taifex_offline.stop()


class FakeContract:
    def __init__(self, margin_trading_balance=1, short_selling_balance=1, day_trade="Yes"):
        self.margin_trading_balance = margin_trading_balance
        self.short_selling_balance = short_selling_balance
        self.day_trade = day_trade


class FakeService:
    def __init__(self, contract):
        self._contract = contract

    def _resolve_stock_contract(self, code):
        return self._contract


class TradingEligibilityTests(unittest.TestCase):
    def setUp(self):
        module.clear_trading_eligibility_cache()

    def test_has_stock_futures_checks_static_group_membership(self):
        futures_code = next(iter(module._FUTURES_UNDERLYING_CODES))
        self.assertTrue(module.has_stock_futures(futures_code))
        self.assertFalse(module.has_stock_futures("非股期標的999"))

    def test_expired_futures_contracts_do_not_count(self):
        # 契約到期、期交所沒有再掛新月份：族群表還留著（訂閱照舊），「有沒有股期」三個地方都不算
        import grail_radar
        import screener
        from stock_groups import FUTURES_GONE, STOCK_GROUPS

        listed = {code for code, _name in STOCK_GROUPS["股期標的"]}
        self.assertTrue(FUTURES_GONE)
        with patch.dict(screener._futures, {"at": 0.0, "std": None, "mini": None, "source": ""}):
            fallback, _mini, source = screener.futures_sets(lambda _url: "")
        self.assertEqual(source, "內建清單")
        for code in FUTURES_GONE:
            self.assertIn(code, listed)
            self.assertFalse(module.has_stock_futures(code))
            self.assertNotIn(code, grail_radar._futures_codes())
            self.assertNotIn(code, fallback)

    def test_reads_marginable_shortable_and_day_trade_from_contract(self):
        service = FakeService(FakeContract(margin_trading_balance=1, short_selling_balance=0, day_trade="Yes"))
        result = module.get_trading_eligibility("2330", service=service)
        self.assertTrue(result["marginable"])
        self.assertFalse(result["shortable"])
        self.assertTrue(result["dayTradeEligible"])

    def test_only_buy_day_trade_counts_as_eligible(self):
        service = FakeService(FakeContract(day_trade="OnlyBuy"))
        result = module.get_trading_eligibility("2330", service=service)
        self.assertTrue(result["dayTradeEligible"])

    def test_no_day_trade_is_not_eligible(self):
        service = FakeService(FakeContract(day_trade="No"))
        result = module.get_trading_eligibility("2330", service=service)
        self.assertFalse(result["dayTradeEligible"])

    def test_zero_balance_flags_are_falsy(self):
        service = FakeService(FakeContract(margin_trading_balance=0, short_selling_balance=0))
        result = module.get_trading_eligibility("2330", service=service)
        self.assertFalse(result["marginable"])
        self.assertFalse(result["shortable"])

    def test_missing_contract_leaves_fields_none_but_still_reports_futures_flag(self):
        service = FakeService(None)
        result = module.get_trading_eligibility("2330", service=service)
        self.assertIsNone(result["marginable"])
        self.assertIsNone(result["shortable"])
        self.assertIsNone(result["dayTradeEligible"])
        self.assertIn("hasStockFutures", result)

    def test_result_is_cached_per_code(self):
        service = FakeService(FakeContract())
        first = module.get_trading_eligibility("2330", service=service)
        service._contract = None  # 改變底層合約也不該影響已經快取的結果
        second = module.get_trading_eligibility("2330", service=service)
        self.assertEqual(first, second)

    def test_unfetched_contract_fields_are_unknown_and_not_cached(self):
        # 正式環境 2026-09-22：登入後合約清單還沒下載完，Contract 拿得到但 day_trade 是空字串、
        # 餘額 0，舊版把它當成「不可融資／不可當沖」永久快取，整天每一檔都顯示不可。
        blank = FakeContract(margin_trading_balance=0, short_selling_balance=0, day_trade="")
        service = FakeService(blank)
        first = module.get_trading_eligibility("2330", service=service)
        self.assertIsNone(first["marginable"])
        self.assertIsNone(first["shortable"])
        self.assertIsNone(first["dayTradeEligible"])

        service._contract = FakeContract(margin_trading_balance=1, short_selling_balance=1, day_trade="Yes")
        second = module.get_trading_eligibility("2330", service=service)
        self.assertTrue(second["marginable"])
        self.assertTrue(second["dayTradeEligible"])

    def test_cache_resets_on_a_new_trading_day(self):
        service = FakeService(FakeContract(margin_trading_balance=1, day_trade="Yes"))
        self.assertTrue(module.get_trading_eligibility("2330", service=service)["marginable"])
        service._contract = FakeContract(margin_trading_balance=0, day_trade="Yes")
        module._cache_day = "2000-01-01"  # 假裝跨日
        self.assertFalse(module.get_trading_eligibility("2330", service=service)["marginable"])

    # ---- 2026-12-04 每日名單：做空名單要分清楚「可以先賣」跟「只能先買後賣」，所以多留原始值和資料日期 ----
    def test_info_row_keeps_the_raw_day_trade_value_and_its_data_date(self):
        fields = module._fields_from_info({"day_trade": "OnlyBuy", "update_date": "2026/12/04"})
        self.assertEqual((fields["dayTrade"], fields["infoDate"], fields["dayTradeEligible"]), ("onlybuy", "2026-12-04", True))
        self.assertEqual(module._fields_from_info({"day_trade": "Yes", "update_date": "2026-12-04"})["dayTrade"], "yes")
        self.assertEqual(module._fields_from_info({"day_trade": "No"})["dayTrade"], "no")

    def test_info_date_accepts_date_objects_and_drops_garbage(self):
        from datetime import date, datetime

        self.assertEqual(module._fields_from_info({"day_trade": "Yes", "update_date": date(2026, 12, 4)})["infoDate"], "2026-12-04")
        self.assertEqual(module._fields_from_info({"day_trade": "Yes", "update_date": datetime(2026, 12, 4, 8, 0)})["infoDate"], "2026-12-04")
        for junk in (None, "", "昨天", 20261204, "2026-13-40"):
            self.assertNotIn("infoDate", module._fields_from_info({"day_trade": "Yes", "update_date": junk}), junk)

    def test_blank_day_trade_leaves_no_raw_value(self):
        self.assertNotIn("dayTrade", module._fields_from_info({"day_trade": "", "margin_loan_ratio": 0.6}))

    # ---- 2026-12-05 複查：能不能先賣不能只看 day_trade，暫停融券（停券）也要留下來給名單看 ----
    def test_info_row_keeps_whether_short_selling_is_suspended(self):
        self.assertIs(module._fields_from_info({"day_trade": "Yes", "short_selling_suspended": True})["shortSellingSuspended"], True)
        self.assertIs(module._fields_from_info({"day_trade": "Yes", "short_selling_suspended": False})["shortSellingSuspended"], False)
        self.assertNotIn("shortSellingSuspended", module._fields_from_info({"day_trade": "Yes", "short_selling_suspended": None}))   # 券商沒給＝不知道

    def test_cached_entry_carries_short_selling_suspended(self):
        from types import SimpleNamespace

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9, short_selling_suspended=True, disposition_level=0,
                                       attention_flag=False, trading_suspended=False, update_date="2026-12-04")

        module.warm_trading_eligibility(["2454"], service=SimpleNamespace(api=SimpleNamespace(contracts=Contracts())))
        cached = module.peek_trading_eligibility("2454")
        self.assertEqual((cached["dayTrade"], cached["shortSellingSuspended"], cached["tradingSuspended"]), ("yes", True, False))

    def test_full_contract_keeps_the_raw_day_trade_value_and_its_data_date(self):
        contract = FakeContract(day_trade="No")
        contract.update_date = "2026/12/04"
        result = module.get_trading_eligibility("2330", service=FakeService(contract))
        self.assertEqual((result["dayTrade"], result["infoDate"], result["dayTradeEligible"]), ("no", "2026-12-04", False))
        self.assertEqual(module.peek_trading_eligibility("2330")["dayTrade"], "no")

    def test_unknown_stock_has_no_raw_day_trade(self):
        result = module.get_trading_eligibility("2330", service=FakeService(None))
        self.assertIsNone(result["dayTrade"])
        self.assertIsNone(result["infoDate"])

    def test_inspect_contract_reports_raw_fields(self):
        service = FakeService(FakeContract(margin_trading_balance=5, short_selling_balance=0, day_trade="OnlyBuy"))
        info = module.inspect_contract("2330", service=service)
        self.assertEqual(info["contract"]["day_trade"], "onlybuy")
        self.assertEqual(info["contract"]["margin_trading_balance"], 5)
        self.assertTrue(info["contract"]["full"])

    def test_contract_debug_is_a_cached_snapshot_from_the_warmer(self):
        # 端點的 debug 不能在請求路徑碰 Shioaji：暖機還沒跑就是 pending，跑過就是上一輪的檢查結果。
        self.assertTrue(module.contract_debug("2330")["pending"])
        service = FakeService(FakeContract(margin_trading_balance=1, short_selling_balance=1, day_trade="Yes"))
        module.warm_trading_eligibility(["2330", "1101"], service=service)
        debug = module.contract_debug("2330")
        self.assertEqual(debug["code"], "2330")
        self.assertEqual(debug["contract"]["type"], "FakeContract")
        self.assertTrue(debug["cached"]["marginable"])
        self.assertNotIn("pending", debug)

    def test_credit_enquires_decide_margin_and_short_even_when_contract_balances_are_zero(self):
        # 正式環境：合約物件的融資券餘額欄位整天是 0，改以永豐信用額度查詢的成數為準。
        class Row:
            def __init__(self, stock_id, margin_loan_ratio, short_margin_ratio, margin_unit=0, short_unit=0):
                self.stock_id = stock_id
                self.margin_loan_ratio = margin_loan_ratio
                self.short_margin_ratio = short_margin_ratio
                self.margin_unit = margin_unit
                self.short_unit = short_unit

        class FakeApi:
            def __init__(self):
                self.calls = []

            def credit_enquires(self, contracts, timeout=30000):
                self.calls.append(len(contracts))
                # 2330 成數是小數且當天額度單位已用完（0）：成數 > 0 就算可；8996 全 0 → 不可
                return [Row("2330", 0.6, 0.9, margin_unit=0, short_unit=0), Row("8996", 0, 0)]

        class CreditService(FakeService):
            def __init__(self, contract):
                super().__init__(contract)
                self.api = FakeApi()

        service = CreditService(FakeContract(margin_trading_balance=0, short_selling_balance=0, day_trade="Yes"))
        status = module.warm_trading_eligibility(["2330", "8996"], service=service)
        self.assertEqual(status["credit"]["resolved"], 2)
        self.assertEqual(status["credit"]["batches"], 1)
        self.assertIsNone(status["credit"]["error"])
        self.assertTrue(module.get_trading_eligibility("2330", service=service)["marginable"])
        self.assertTrue(module.get_trading_eligibility("2330", service=service)["shortable"])
        self.assertFalse(module.get_trading_eligibility("8996", service=service)["marginable"])
        self.assertFalse(module.get_trading_eligibility("8996", service=service)["shortable"])
        self.assertTrue(module.get_trading_eligibility("8996", service=service)["dayTradeEligible"])
        # 30 分鐘內再暖一次不會重打信用查詢
        module.warm_trading_eligibility(["2330", "8996"], service=service)
        self.assertEqual(service.api.calls, [2])

    def test_credit_enquiry_failure_is_reported_and_contract_fields_still_used(self):
        class FakeApi:
            def credit_enquires(self, contracts, timeout=30000):
                raise RuntimeError("not logged in")

        class CreditService(FakeService):
            def __init__(self, contract):
                super().__init__(contract)
                self.api = FakeApi()

        service = CreditService(FakeContract(margin_trading_balance=1, short_selling_balance=1, day_trade="Yes"))
        status = module.warm_trading_eligibility(["2330"], service=service)
        self.assertIn("not logged in", status["credit"]["error"])
        self.assertTrue(module.get_trading_eligibility("2330", service=service)["marginable"])

    def test_base_contract_from_resolver_is_upgraded_via_contracts_stocks(self):
        # 正式環境 2026-09-22：服務的解析器回 BaseContract（只有代號／交易所，沒有 day_trade 等欄位），
        # 融資券／當沖整天都是「不知道」；要再從 Contracts.Stocks 換成完整合約。
        from types import SimpleNamespace

        class BaseContract:
            def __init__(self, code):
                self.code = code
                self.security_type = "STK"

        class Stocks:
            def __getitem__(self, code):
                if code != "2330":
                    raise KeyError(code)
                return FakeContract(margin_trading_balance=1, short_selling_balance=0, day_trade="OnlyBuy")

        class BaseService(FakeService):
            def __init__(self):
                super().__init__(None)
                self.api = SimpleNamespace(Contracts=SimpleNamespace(Stocks=Stocks()))

            def _resolve_stock_contract(self, code):
                return BaseContract(code)

        service = BaseService()
        # 請求路徑（deep=False）只看合約物件本身：BaseContract 沒欄位 → 還不知道、不快取
        shallow = module.get_trading_eligibility("2330", service=service)
        self.assertIsNone(shallow["dayTradeEligible"])
        self.assertIsNone(module.peek_trading_eligibility("2330"))
        # 背景暖機（deep=True）才走 Contracts.Stocks
        result = module.get_trading_eligibility("2330", service=service, deep=True)
        self.assertTrue(result["marginable"])
        self.assertFalse(result["shortable"])
        self.assertTrue(result["dayTradeEligible"])
        self.assertEqual(result["source"], "stocks")
        self.assertTrue(module.peek_trading_eligibility("2330")["marginable"])
        # 清單裡還沒有的代號維持 BaseContract → 還不知道、不快取
        unknown = module.get_trading_eligibility("1101", service=service, deep=True)
        self.assertIsNone(unknown["dayTradeEligible"])
        self.assertIsNone(module.peek_trading_eligibility("1101"))
        info = module.inspect_contract("2330", service=service)
        self.assertEqual(info["contract"]["type"], "BaseContract")
        self.assertFalse(info["contract"]["full"])
        self.assertEqual(info["fullContract"], "FakeContract")
        self.assertIsNone(module.inspect_contract("1101", service=service)["fullContract"])

    def test_contracts_info_row_decides_flags_and_disposition_level(self):
        # Shioaji 1.7 的 api.contracts.info(base)：成數欄位 > 0 就是可融資／可融券，另外帶處置等級。
        from types import SimpleNamespace

        class BaseContract:
            def __init__(self, code):
                self.code = code

        rows = {
            # 正式環境 2026-09-22 的成數是小數（0.6／0.9），不是 60／90
            "2330": SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9, short_selling_suspended=False, disposition_level=0, attention_flag=False, trading_suspended=False),
            "8996": SimpleNamespace(day_trade="No", margin_loan_ratio=0, short_margin_ratio=0, short_selling_suspended=False, disposition_level=1, attention_flag=True, trading_suspended=False),
            "2454": SimpleNamespace(day_trade="OnlyBuy", margin_loan_ratio=60, short_margin_ratio=90, short_selling_suspended=True, disposition_level=0, attention_flag=False, trading_suspended=False),
        }

        class Contracts:
            def __init__(self):
                self.info_calls = []

            def get(self, code):
                return BaseContract(code)

            def info(self, base):
                self.info_calls.append(base.code)
                return rows.get(base.code)

        class InfoService:
            def __init__(self):
                self.api = SimpleNamespace(contracts=Contracts())

        service = InfoService()
        status = module.warm_trading_eligibility(["2330", "8996", "2454", "1101"], service=service)
        self.assertEqual(status["resolved"], 3)
        self.assertEqual(status["unknown"], 1)
        self.assertTrue(status["paths"]["info"]["enabled"])
        self.assertGreaterEqual(status["paths"]["info"]["calls"], 4)
        tsmc = module.peek_trading_eligibility("2330")
        self.assertEqual((tsmc["marginable"], tsmc["shortable"], tsmc["dayTradeEligible"], tsmc["dispositionLevel"]), (True, True, True, 0))
        self.assertEqual(tsmc["source"], "info")
        gaoli = module.peek_trading_eligibility("8996")
        self.assertEqual((gaoli["marginable"], gaoli["shortable"], gaoli["dayTradeEligible"], gaoli["dispositionLevel"]), (False, False, False, 1))
        self.assertTrue(gaoli["attention"])
        mediatek = module.peek_trading_eligibility("2454")
        self.assertTrue(mediatek["marginable"])
        self.assertFalse(mediatek["shortable"])  # 暫停融券
        self.assertTrue(mediatek["dayTradeEligible"])
        self.assertIsNone(module.peek_trading_eligibility("1101"))
        debug = module.contract_debug()
        self.assertEqual(debug["info"]["margin_loan_ratio"], 0.6)
        self.assertEqual(debug["info"]["day_trade"], "Yes")

    def test_slow_background_path_is_disabled_for_the_rest_of_the_round(self):
        from types import SimpleNamespace

        class Contracts:
            def __init__(self):
                self.info_calls = 0

            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                self.info_calls += 1
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=60, short_margin_ratio=90)

        service = SimpleNamespace(api=SimpleNamespace(contracts=Contracts()))
        with patch.object(module, "SLOW_CALL_SECONDS", 0.0):  # 任何一次呼叫都算太慢
            status = module.warm_trading_eligibility(["2330", "2317", "2454"], service=service)
        self.assertEqual(service.api.contracts.info_calls, 1)
        self.assertFalse(status["paths"]["info"]["enabled"])
        self.assertIn("秒", status["paths"]["info"]["disabledReason"])
        # 第一檔還是查到了；後面兩檔這一輪先跳過，下一輪重新啟用
        self.assertTrue(module.peek_trading_eligibility("2330")["marginable"])
        self.assertIsNone(module.peek_trading_eligibility("2317"))
        status = module.warm_trading_eligibility(["2317"], service=service)
        self.assertTrue(status["paths"]["info"]["enabled"])
        self.assertTrue(module.peek_trading_eligibility("2317")["marginable"])

    def test_failing_background_path_is_disabled_after_repeated_errors(self):
        from types import SimpleNamespace

        class Contracts:
            def __init__(self):
                self.info_calls = 0

            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                self.info_calls += 1
                raise RuntimeError("Contracts not fetched")

        service = SimpleNamespace(api=SimpleNamespace(contracts=Contracts()))
        status = module.warm_trading_eligibility(["2330", "2317", "2454", "1101", "1216"], service=service)
        self.assertEqual(service.api.contracts.info_calls, module.PATH_MAX_ERRORS)
        self.assertFalse(status["paths"]["info"]["enabled"])
        self.assertIn("Contracts not fetched", status["paths"]["info"]["disabledReason"])
        self.assertEqual(status["unknown"], 5)
        self.assertEqual(module.contract_debug()["info"]["error"], status["paths"]["info"]["disabledReason"])

    def test_credit_enquiry_reports_codes_the_broker_did_not_return(self):
        class Row:
            def __init__(self, stock_id):
                self.stock_id = stock_id
                self.margin_loan_ratio = 60
                self.short_margin_ratio = 90
                self.margin_unit = 0
                self.short_unit = 0

        class FakeApi:
            def credit_enquires(self, contracts, timeout=30000):
                return [Row("2330")]

        class CreditService(FakeService):
            def __init__(self, contract):
                super().__init__(contract)
                self.api = FakeApi()

        service = CreditService(FakeContract(margin_trading_balance=0, short_selling_balance=0, day_trade="Yes"))
        status = module.refresh_credit_flags(["2330", "8996"], service=service)
        self.assertEqual(status["resolved"], 1)
        self.assertEqual(status["missing"], 1)
        self.assertEqual(status["missingSample"], ["8996"])
        self.assertTrue(module.get_trading_eligibility("2330", service=service)["marginable"])
        # 沒回的那檔維持合約欄位的判讀（餘額 0 → 不可），不會誤判
        self.assertFalse(module.get_trading_eligibility("8996", service=service)["marginable"])
        self.assertEqual(module.inspect_contract("2330", service=service)["credit"]["marginable"], True)

    def test_first_credit_refresh_runs_even_when_process_uptime_is_short(self):
        import time as time_module

        class FakeApi:
            def __init__(self):
                self.calls = 0

            def credit_enquires(self, contracts, timeout=30000):
                self.calls += 1
                return []

        class CreditService(FakeService):
            def __init__(self, contract):
                super().__init__(contract)
                self.api = FakeApi()

        service = CreditService(FakeContract())
        with patch.object(time_module, "monotonic", lambda: 12.0):  # 剛開機 12 秒，遠小於 30 分鐘冷卻
            module.refresh_credit_flags(["2330"], service=service)
        self.assertEqual(service.api.calls, 1)

    def test_clear_cache_forces_refetch(self):
        service = FakeService(FakeContract(margin_trading_balance=1))
        first = module.get_trading_eligibility("2330", service=service)
        self.assertTrue(first["marginable"])
        service._contract = FakeContract(margin_trading_balance=0)
        module.clear_trading_eligibility_cache()
        second = module.get_trading_eligibility("2330", service=service)
        self.assertFalse(second["marginable"])

    # ---- 2026-12-08 正式環境：582 檔只有 126 檔知道能不能當沖（預告的旺矽標「當沖？」）----
    # 重開機後合約清單還沒好的那一輪，只有融資券（信用額度查詢）有答案，就被快取一整天；之後每一輪暖機都直接回快取、
    # 不再查 contracts.info。台塑的個股資訊列明明寫 day_trade=Yes（12/08 的資料），快取裡卻一直是「不知道」。
    CREDIT = {"2330": {"marginable": True, "shortable": True, "updatedAt": "2026-12-08T09:00:00+08:00"}}

    @staticmethod
    def _info_service(*, ready: bool, day_trade: str = "Yes"):
        from types import SimpleNamespace

        class Contracts:
            def __init__(self):
                self.ready, self.day_trade, self.info_calls = ready, day_trade, 0

            def get(self, code):
                return SimpleNamespace(code=code) if self.ready else None   # 合約清單還沒下載完：拿不到合約

            def info(self, base):
                self.info_calls += 1
                return SimpleNamespace(day_trade=self.day_trade, margin_loan_ratio=0.6, short_margin_ratio=0.9, update_date="2026/12/08")

        contracts = Contracts()
        return SimpleNamespace(api=SimpleNamespace(contracts=contracts)), contracts

    def test_a_credit_only_entry_gets_its_day_trade_answer_on_a_later_background_round(self):
        service, contracts = self._info_service(ready=False)
        with patch.dict(module._credit_cache, self.CREDIT):
            first = module.get_trading_eligibility("2330", service=service, deep=True)
            self.assertEqual((first["marginable"], first["dayTradeEligible"]), (True, None))   # 融資券知道、當沖還不知道
            contracts.ready = True
            second = module.get_trading_eligibility("2330", service=service, deep=True)
        self.assertEqual((second["dayTradeEligible"], second["dayTrade"], second["infoDate"], second["marginable"]), (True, "yes", "2026-12-08", True))
        self.assertEqual(module.peek_trading_eligibility("2330")["dayTrade"], "yes")

    def test_a_stock_whose_info_row_has_no_day_trade_answer_is_rechecked_only_every_few_minutes(self):
        import time as time_module

        service, contracts = self._info_service(ready=True, day_trade="")
        clock = [5000.0]
        with patch.dict(module._credit_cache, self.CREDIT), patch.object(time_module, "monotonic", lambda: clock[0]):
            module.get_trading_eligibility("2330", service=service, deep=True)
            module.get_trading_eligibility("2330", service=service, deep=True)    # 下一輪：剛查過，先不再查
            self.assertEqual(contracts.info_calls, 1)
            clock[0] += module.DEEP_RETRY_SECONDS
            contracts.day_trade = "OnlyBuy"
            got = module.get_trading_eligibility("2330", service=service, deep=True)
        self.assertEqual((contracts.info_calls, got["dayTrade"], got["dayTradeEligible"]), (2, "onlybuy", True))

    def test_the_request_path_still_only_reads_the_cache(self):
        # 請求路徑（deep=False）照舊只讀快取、不碰 contracts.info：補查只在背景暖機做
        service, contracts = self._info_service(ready=False)
        with patch.dict(module._credit_cache, self.CREDIT):
            module.get_trading_eligibility("2330", service=service, deep=True)
            contracts.ready = True
            got = module.get_trading_eligibility("2330", service=service)
        self.assertEqual((got["dayTradeEligible"], contracts.info_calls), (None, 0))


class MarketEligibilityTests(unittest.TestCase):
    """2026-12-26 使用者：選股頁的 K 線圖要標融資融券、停資停券、現股當沖——全市場都要有，但不能為了這個多問券商信用額度。"""

    def setUp(self):
        module.clear_trading_eligibility_cache()

    def tearDown(self):
        module.clear_trading_eligibility_cache()

    def _service(self, calls):
        from types import SimpleNamespace

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                calls["info"].append(base.code)
                today = module._today()      # 資料日期是今天的（不是今天的會被當成舊資料重讀，另外有測試）
                if base.code == "9903":      # 停資、停券、只能先買後賣
                    return SimpleNamespace(day_trade="OnlyBuy", margin_loan_ratio=0, short_margin_ratio=0.9, short_selling_suspended=True,
                                           update_date=today)
                if base.code == "9904":      # 這一檔券商沒有資料
                    return None
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9, update_date=today)

        def credit_enquires(batch, timeout=None):
            calls["credit"].append([c.code for c in batch])
            return []

        return SimpleNamespace(api=SimpleNamespace(contracts=Contracts(), credit_enquires=credit_enquires))

    def test_reads_contract_info_only_and_never_asks_credit(self):
        calls = {"info": [], "credit": []}
        status = module.warm_market_eligibility(["9901", "9902", "9903", "9904"], service=self._service(calls))
        self.assertEqual(calls["credit"], [])                      # 全市場那一輪不查信用額度
        self.assertEqual(sorted(calls["info"]), ["9901", "9902", "9903", "9904"])
        self.assertEqual((status["total"], status["tried"], status["resolved"], status["known"]), (4, 4, 3, 3))
        ok = module.peek_trading_eligibility("9901")
        self.assertEqual((ok["marginable"], ok["shortable"], ok["dayTrade"], ok["source"]), (True, True, "yes", "info"))
        stop = module.peek_trading_eligibility("9903")
        self.assertEqual((stop["marginable"], stop["shortable"], stop["dayTrade"], stop["dayTradeEligible"]), (False, False, "onlybuy", True))
        self.assertIsNone(module.peek_trading_eligibility("9904"))   # 查不到的不快取＝還不知道，不是「不行」

    def test_known_codes_are_not_asked_again_and_batch_is_capped(self):
        calls = {"info": [], "credit": []}
        service = self._service(calls)
        codes = ["99%02d" % i for i in range(10, 20)]                # 10 檔
        first = module.warm_market_eligibility(codes, service=service, limit=4)
        self.assertEqual((first["tried"], first["resolved"], first["known"]), (4, 4, 4))
        self.assertEqual(calls["info"], codes[:4])                   # 照代號順序，一輪最多 4 檔
        second = module.warm_market_eligibility(codes, service=service, limit=4)
        self.assertEqual(calls["info"], codes[:8])                   # 查過的不重查，接著查下面 4 檔
        self.assertEqual((second["tried"], second["known"]), (4, 8))
        module.warm_market_eligibility(codes, service=service, limit=4)
        done = module.warm_market_eligibility(codes, service=service, limit=4)
        self.assertEqual(len(calls["info"]), 10)
        self.assertEqual((done["tried"], done["known"], done["total"]), (0, 10, 10))
        self.assertEqual(module.market_eligibility_status()["known"], 10)

    def test_group_codes_already_warmed_with_credit_keep_their_flags(self):
        calls = {"info": [], "credit": []}
        service = self._service(calls)
        module.warm_trading_eligibility(["9901"], service=service)   # 族群那一輪：會查信用額度
        self.assertEqual(calls["credit"], [["9901"]])
        calls["info"].clear()
        status = module.warm_market_eligibility(["9901", "9902"], service=service)
        self.assertEqual(calls["info"], ["9902"])                    # 族群那一檔已經有了，不重查
        self.assertEqual(calls["credit"], [["9901"]])                # 也沒有多查信用額度
        self.assertEqual((status["known"], status["tried"]), (2, 1))

    def test_stops_when_only_the_contract_info_path_is_disabled(self):
        """複查：個股資訊那一條被停用時不可以改走完整合約（融資融券是用餘額猜的，全市場這些沒有信用額度查詢蓋過去）。"""
        from types import SimpleNamespace
        calls = {"info": [], "credit": []}
        service = self._service(calls)
        full = SimpleNamespace(code="9901", day_trade="Yes", margin_trading_balance=0, short_selling_balance=0, exchange="TSE",
                               category="24", name="測試", symbol="TSE9901", limit_up=1.0, limit_down=1.0, reference=1.0)
        module._reset_paths()
        module._path("info")["enabled"] = False                      # stocks 那一條還開著
        with patch.object(module, "full_stock_contract", lambda api, code: full), \
                patch.object(module, "is_full_contract", lambda contract: contract is full):
            status = module.warm_market_eligibility(["9901", "9902"], service=service)
        self.assertEqual((status["tried"], status["resolved"]), (0, 0))
        self.assertIn("停用", status["error"])
        self.assertIsNone(module.peek_trading_eligibility("9901"))   # 沒有被餘額猜的結果填進去

    def test_yesterdays_rows_are_read_again_but_not_too_often(self):
        """複查：過半夜後用券商前一個交易日的資料填滿就整天不再讀——資料日期不是今天的要隔一段時間重讀。"""
        from types import SimpleNamespace
        today = module._today()
        state = {"date": "2020-01-02", "short": 0.9, "reads": []}

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                state["reads"].append(base.code)
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=state["short"], update_date=state["date"])

        service = SimpleNamespace(api=SimpleNamespace(contracts=Contracts()))
        module.warm_market_eligibility(["9901", "9902"], service=service)
        self.assertEqual(state["reads"], ["9901", "9902"])
        again = module.warm_market_eligibility(["9901", "9902"], service=service)   # 資料是舊日期：這一輪剩下的名額拿來重讀
        self.assertEqual((state["reads"], again["refreshed"], again["resolved"]), (["9901", "9902"] * 2, 2, 0))
        module.warm_market_eligibility(["9901", "9902"], service=service)           # 剛重讀過：隔 MARKET_REFRESH_SECONDS 才再讀
        self.assertEqual(len(state["reads"]), 4)
        state.update({"date": today, "short": 0})                                   # 券商換成今天的資料：今天停券
        module._market_reread.clear()
        module.warm_market_eligibility(["9901", "9902"], service=service)
        entry = module.peek_trading_eligibility("9901")
        self.assertEqual((entry["shortable"], entry["infoDate"]), (False, today))
        module._market_reread.clear()
        module.warm_market_eligibility(["9901", "9902"], service=service)           # 已經是今天的：不再重讀
        self.assertEqual(len(state["reads"]), 6)

    def test_a_reread_that_gets_no_contract_info_keeps_the_good_row(self):
        from types import SimpleNamespace
        state = {"none": False}

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                return None if state["none"] else SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9, update_date="2020-01-02")

        service = SimpleNamespace(api=SimpleNamespace(contracts=Contracts()))
        module.warm_market_eligibility(["9901"], service=service)
        state["none"] = True
        status = module.warm_market_eligibility(["9901"], service=service)
        entry = module.peek_trading_eligibility("9901")
        self.assertEqual((status["refreshed"], entry["marginable"], entry["dayTrade"], entry["source"]), (1, True, "yes", "info"))

    def test_credit_rows_not_asked_this_round_are_dropped(self):
        """複查：前幾天上過名單的代號，信用額度的舊結果不能留著蓋掉當天的個股資訊。"""
        from types import SimpleNamespace

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9)

        def credit_enquires(batch, timeout=None):
            return [SimpleNamespace(stock_id=c.code, margin_loan_ratio=0.6, margin_unit=1, short_margin_ratio=0, short_unit=0) for c in batch]

        service = SimpleNamespace(api=SimpleNamespace(contracts=Contracts(), credit_enquires=credit_enquires))
        module.refresh_credit_flags(["9901", "9903"], service=service, force=True)
        self.assertEqual(sorted(module._credit_cache), ["9901", "9903"])
        module.refresh_credit_flags(["9901"], service=service, force=True)           # 9903 今天不在名單裡了
        self.assertEqual(sorted(module._credit_cache), ["9901"])
        module.warm_market_eligibility(["9903"], service=service)
        entry = module.peek_trading_eligibility("9903")
        self.assertEqual((entry["shortable"], entry["source"]), (True, "info"))      # 看當天的個股資訊，不是幾天前的信用資料

    def test_margin_shortable_is_kept_and_only_trusted_when_it_matches_credit(self):
        """複查：正式環境的個股資訊沒有 short_selling_suspended，券商給的是 margin_shortable；它沒填時可能就是 False，要對過信用額度才用。"""
        from types import SimpleNamespace
        state = {"flag_for_group": True}

        class Contracts:
            def get(self, code):
                return SimpleNamespace(code=code)

            def info(self, base):
                group = base.code.startswith("98")
                return SimpleNamespace(day_trade="Yes", margin_loan_ratio=0.6, short_margin_ratio=0.9,
                                       margin_shortable=state["flag_for_group"] if group else False)

        def credit_enquires(batch, timeout=None):
            return [SimpleNamespace(stock_id=c.code, margin_loan_ratio=0.6, margin_unit=1, short_margin_ratio=0.9, short_unit=1) for c in batch]

        service = SimpleNamespace(api=SimpleNamespace(contracts=Contracts(), credit_enquires=credit_enquires))
        group = ["98%02d" % i for i in range(60)]
        with patch.object(module, "refresh_futures_kinds", lambda **k: None):
            module.warm_trading_eligibility(group, service=service)
        module.warm_market_eligibility(group + ["9901"], service=service)
        self.assertIs(module.peek_trading_eligibility("9901")["marginShortable"], False)
        self.assertIs(module.peek_trading_eligibility("9901")["shortable"], True)   # 快取裡照融券成數；要不要改成停券由端點看規則
        self.assertEqual(module.market_short_rule(), {"samples": 60, "agree": 60, "use": True})
        module.clear_trading_eligibility_cache()
        state["flag_for_group"] = False                                              # 欄位其實沒填（全部都是 False）：跟信用額度對不上
        with patch.object(module, "refresh_futures_kinds", lambda **k: None):
            module.warm_trading_eligibility(group, service=service)
        self.assertEqual(module.market_short_rule(), {"samples": 60, "agree": 0, "use": False})

    def test_stops_when_contract_info_path_is_disabled(self):
        calls = {"info": [], "credit": []}
        service = self._service(calls)
        module._reset_paths()
        module._path("info")["enabled"] = False
        module._path("stocks")["enabled"] = False
        status = module.warm_market_eligibility(["9901", "9902"], service=service)
        self.assertEqual(status["tried"], 0)
        self.assertIn("下一輪", status["error"])
        module._reset_paths()

    def test_warmer_remembers_market_provider_even_if_already_started(self):
        with patch.object(module, "_warmer_started", True), patch.object(module, "_market_provider", None):
            self.assertFalse(module.start_trading_eligibility_warmer(lambda: [], lambda: ["9901"]))
            self.assertEqual(list(module._market_provider()), ["9901"])


class FuturesKindsTests(unittest.TestCase):
    """2026-10-16：從永豐期貨合約判斷每檔有沒有標準型股期、小型股期。"""

    def setUp(self):
        module._futures_kinds.clear()
        module._futures_kinds_last_run = None

    tearDown = setUp

    def _service(self, contracts):
        from types import SimpleNamespace

        categories = {}
        for c in contracts:
            categories.setdefault(c.category, []).append(c)
        return SimpleNamespace(api=SimpleNamespace(Contracts=SimpleNamespace(Futures=list(categories.values()))))

    def _contract(self, category, name, underlying, unit=None):
        from types import SimpleNamespace

        return SimpleNamespace(category=category, name=name, underlying_code=underlying, unit=unit)

    @staticmethod
    def _taifex_down():
        raise OSError("taifex down")

    def test_marks_kinds_from_taifex_list_without_shioaji(self):
        """2026-12-11：期貨不走永豐 → 看期交所股票期貨標的清單（每口 2000 股／ETF 10000＝標準型，100／1000＝小型），不碰永豐期貨合約。"""
        from types import SimpleNamespace

        class Exploding:
            @property
            def Contracts(self):  # noqa: N802
                raise AssertionError("不可以讀永豐期貨合約")

        mapping = {
            "CDF": {"code": "2330", "shares": 2000}, "QFF": {"code": "2330", "shares": 100}, "DHF": {"code": "2317", "shares": 2000},
            "UOF": {"code": "1303", "shares": 100}, "NYF": {"code": "0050", "shares": 10000}, "SRF": {"code": "0050", "shares": 1000},
        }
        status = module.refresh_futures_kinds(service=SimpleNamespace(api=Exploding()), force=True, taifex_contracts=lambda: mapping)
        self.assertEqual((status["error"], status["source"], status["underlyings"], status["mini"]), (None, "taifex", 4, 3))
        self.assertEqual(module.stock_futures_kinds("2330"), {"regular": True, "mini": True})
        self.assertEqual(module.stock_futures_kinds("2317"), {"regular": True, "mini": False})
        self.assertEqual(module.stock_futures_kinds("1303"), {"regular": False, "mini": True})
        self.assertEqual(module.stock_futures_kinds("0050"), {"regular": True, "mini": True})
        self.assertEqual(module.stock_futures_kinds("1101"), {"regular": False, "mini": False})

    def test_marks_regular_and_mini_stock_futures(self):
        """期交所讀不到、而且永豐期貨總開關打開時，才退回永豐期貨合約。"""
        import os
        from unittest.mock import patch

        service = self._service([
            self._contract("CDF", "台積電期貨", "2330"), self._contract("QFF", "小型台積電期貨", "2330"),
            self._contract("DHF", "鴻海期貨", "2317"), self._contract("XYZ", "某股期", "1303", unit=100),
            self._contract("TXF", "臺股期貨", ""), self._contract("MXF", "小型臺指", "#001"),
        ])
        with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "true"}):
            status = module.refresh_futures_kinds(service=service, force=True, taifex_contracts=self._taifex_down)
        self.assertIsNone(status["error"])
        self.assertEqual(status["source"], "shioaji")
        self.assertEqual(status["underlyings"], 3)
        self.assertEqual(status["mini"], 2)
        self.assertEqual(module.stock_futures_kinds("2330"), {"regular": True, "mini": True})
        self.assertEqual(module.stock_futures_kinds("2317"), {"regular": True, "mini": False})
        self.assertEqual(module.stock_futures_kinds("1303"), {"regular": False, "mini": True})   # 契約單位 100 股＝小型
        self.assertEqual(module.stock_futures_kinds("1101"), {"regular": False, "mini": False})

    def test_unknown_until_contracts_scanned(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch

        self.assertIsNone(module.stock_futures_kinds("2330"))
        with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "false"}):
            status = module.refresh_futures_kinds(service=SimpleNamespace(api=None), force=True, taifex_contracts=self._taifex_down)
        self.assertIn("期交所", status["error"])                                     # 永豐期貨關著：不退回永豐
        with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "true"}):
            status = module.refresh_futures_kinds(service=SimpleNamespace(api=None), force=True, taifex_contracts=self._taifex_down)
        self.assertIn("未登入", status["error"])
        self.assertIsNone(module.stock_futures_kinds("2330"))

    def test_stored_list_fills_in_while_taifex_is_down(self):
        """2026-12-26：重新啟動後期交所抓不到 → 用資料庫存的股期清單頂著；期交所回來就換掉，已經有期交所那份就不動。"""
        import os
        from types import SimpleNamespace

        stored = {"CDF": {"code": "9101", "name": "甲", "shares": 2000}, "QFF": {"code": "9101", "name": "甲", "shares": 100},
                  "DHF": {"code": "9102", "name": "乙", "shares": 2000}}
        with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "false"}):
            status = module.refresh_futures_kinds(service=SimpleNamespace(api=None), force=True, taifex_contracts=self._taifex_down,
                                                  stored_contracts=lambda: stored)
        self.assertEqual((status["source"], status["underlyings"], status["mini"]), ("stored", 2, 1))
        self.assertIn("期交所", status["error"])                    # 錯誤訊息留著：看得出來現在是頂著用的
        self.assertIsNone(module._futures_kinds_last_run)           # 不算查過：期交所照原本的步調繼續試
        self.assertEqual(module.stock_futures_kinds("9101"), {"regular": True, "mini": True})
        self.assertEqual(module.stock_futures_kinds("9102"), {"regular": True, "mini": False})
        self.assertEqual(module.stock_futures_kinds("9103"), {"regular": False, "mini": False})
        # 下一輪期交所還是抓不到：照樣報頂著用的那份（不再讀資料庫）
        reads = []
        with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "false"}):
            status = module.refresh_futures_kinds(service=SimpleNamespace(api=None), force=True, taifex_contracts=self._taifex_down,
                                                  stored_contracts=lambda: reads.append(1) or stored)
        self.assertEqual((status["source"], status["underlyings"], status["mini"]), ("stored", 2, 1))
        self.assertEqual(reads, [])                                 # 手上有了就不用再讀資料庫
        # 期交所回來：整份換掉
        live = {"CDF": {"code": "9101", "name": "甲", "shares": 2000}, "ZZF": {"code": "9103", "name": "丙", "shares": 100}}
        status = module.refresh_futures_kinds(force=True, taifex_contracts=lambda: live, stored_contracts=lambda: stored)
        self.assertEqual((status["source"], status["underlyings"], status["error"]), ("taifex", 2, None))
        self.assertEqual(module.stock_futures_kinds("9101"), {"regular": True, "mini": False})
        self.assertEqual(module.stock_futures_kinds("9103"), {"regular": False, "mini": True})
        # 已經有期交所那份，之後又抓不到：留著期交所那份，不拿資料庫的蓋掉
        with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "false"}):
            module.refresh_futures_kinds(service=SimpleNamespace(api=None), force=True, taifex_contracts=self._taifex_down,
                                         stored_contracts=lambda: stored)
        self.assertEqual(module.stock_futures_kinds("9103"), {"regular": False, "mini": True})

    def test_stored_list_failure_or_empty_stays_unknown(self):
        import os
        from types import SimpleNamespace

        def broken():
            raise RuntimeError("資料庫讀不到")

        for loader in (broken, lambda: {}):
            with patch.dict(os.environ, {"SHIOAJI_FUTURES_ENABLED": "false"}):
                status = module.refresh_futures_kinds(service=SimpleNamespace(api=None), force=True, taifex_contracts=self._taifex_down,
                                                      stored_contracts=loader)
            self.assertIn("期交所", status["error"])
            self.assertIsNone(module.stock_futures_kinds("9101"))

    def test_stored_contracts_merge_the_last_few_days(self):
        import tempfile
        from pathlib import Path

        import database
        import stock_futures_rank

        def row(contract, code, shares):
            return {"contract": contract, "code": code, "name": "甲", "shares": shares, "volume": 1, "night": 0, "oi": 1, "near": None}

        with tempfile.TemporaryDirectory() as folder, patch.object(database, "DATABASE_PATH", Path(folder) / "test.db"):
            database.initialize_database()
            self.assertEqual(module._stored_futures_contracts(), {})                 # 還沒收過：空的
            stock_futures_rank.save("2026-12-23", [row("CDF", "9101", 2000), row("QFF", "9101", 100)])
            stock_futures_rank.save("2026-12-24", [row("CDF", "9101", 2000), row("DHF", "9102", 2000)])   # 小型那一口這天沒交易
            for day in ("2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"):        # 第 6 天以前的不算
                stock_futures_rank.save(day, [row("OLD", "9109", 2000)])
            stock_futures_rank.save("2026-12-22", [row("CDF", "9101", 2000)])
            mapping = module._stored_futures_contracts()
        self.assertEqual(sorted(mapping), ["CDF", "DHF", "OLD", "QFF"])               # 最近 5 天：12/24、23、22、15、14
        self.assertEqual(mapping["QFF"], {"code": "9101", "name": "甲", "shares": 100})
        kinds = module._kinds_from_taifex(mapping)
        self.assertEqual(kinds["9101"], {"regular": True, "mini": True})
        self.assertEqual(kinds["9102"], {"regular": True, "mini": False})


class CreditRefreshIntervalTests(unittest.TestCase):
    """2026-12-26：沒開盤的日子信用額度 6 小時查一輪（以前照樣每 30 分鐘 12 批）。"""

    def setUp(self):
        module._credit_cache.clear()
        module._credit_last_run = None
        module._credit_status.update({"lastRunAt": None, "resolved": 0, "batches": 0, "missing": 0, "emptyBatches": 0, "error": None})

    tearDown = setUp

    def test_half_answered_round_is_asked_again_in_thirty_minutes(self):
        """重新啟動剛好在假日、第一輪有一批整批沒回：手上雖然有東西，還是照 30 分鐘再問（不能等 6 小時）。"""
        from datetime import datetime
        from types import SimpleNamespace

        saturday = datetime(2026, 12, 26, 11, 0, tzinfo=module.TW_TZ)
        calls = []

        class Api:
            def credit_enquires(self, batch, timeout=None):
                calls.append(len(batch))
                if lost["on"] and len(calls) == 2:
                    return []
                return [SimpleNamespace(stock_id=c.code, margin_loan_ratio=0.6, short_margin_ratio=0.9) for c in batch]

        lost = {"on": True}
        codes = [str(9000 + i) for i in range(module.CREDIT_BATCH_SIZE * 2)]
        service = SimpleNamespace(api=Api())
        with patch.object(module, "_resolve_stock_contract", lambda _s, code: SimpleNamespace(code=code)):
            status = module.refresh_credit_flags(codes, service=service, force=True)
            self.assertEqual((status["resolved"], status["emptyBatches"]), (module.CREDIT_BATCH_SIZE, 1))
            self.assertEqual(module._credit_refresh_seconds(saturday), module.CREDIT_REFRESH_SECONDS)
            lost["on"] = False                                       # 下一輪兩批都回了 → 才放 6 小時
            status = module.refresh_credit_flags(codes, service=service, force=True)
            self.assertEqual((status["resolved"], status["emptyBatches"]), (module.CREDIT_BATCH_SIZE * 2, 0))
            self.assertEqual(module._credit_refresh_seconds(saturday), module.CREDIT_REFRESH_CLOSED_SECONDS)
        module._credit_status["error"] = "TimeoutError: x"           # 上一輪出錯：一樣 30 分鐘
        self.assertEqual(module._credit_refresh_seconds(saturday), module.CREDIT_REFRESH_SECONDS)

    def test_interval_depends_on_trading_day_and_cache(self):
        from datetime import datetime

        saturday = datetime(2026, 12, 26, 11, 0, tzinfo=module.TW_TZ)
        holiday = datetime(2026, 12, 25, 11, 0, tzinfo=module.TW_TZ)
        monday = datetime(2026, 12, 28, 7, 0, tzinfo=module.TW_TZ)
        self.assertEqual(module._credit_refresh_seconds(saturday), module.CREDIT_REFRESH_SECONDS)    # 還沒查到東西：照舊
        module._credit_cache["9101"] = {"marginable": True, "shortable": True, "updatedAt": "x"}
        self.assertEqual(module._credit_refresh_seconds(saturday), module.CREDIT_REFRESH_CLOSED_SECONDS)
        self.assertEqual(module._credit_refresh_seconds(holiday), module.CREDIT_REFRESH_CLOSED_SECONDS)
        self.assertEqual(module._credit_refresh_seconds(monday), module.CREDIT_REFRESH_SECONDS)      # 開盤日（開盤前也算）照舊 30 分鐘
        self.assertGreaterEqual(module.CREDIT_REFRESH_CLOSED_SECONDS, 6 * 3600)
        with patch("trading_days.is_trading_day", side_effect=RuntimeError("日曆讀不到")):
            self.assertEqual(module._credit_refresh_seconds(saturday), module.CREDIT_REFRESH_SECONDS)

    def test_closed_day_skips_rounds_inside_six_hours(self):
        from types import SimpleNamespace

        calls = []

        class Api:
            def credit_enquires(self, batch, timeout=None):
                calls.append(len(batch))
                return [SimpleNamespace(stock_id=c.code, margin_loan_ratio=0.6, short_margin_ratio=0.9) for c in batch]

        service = SimpleNamespace(api=Api(), _resolve_stock_contract=lambda code: SimpleNamespace(code=code))
        clock = {"t": 1000.0}
        with patch.object(module, "_resolve_stock_contract", lambda svc, code: SimpleNamespace(code=code)), \
                patch.object(module.time, "monotonic", lambda: clock["t"]):
            with patch.object(module, "_credit_refresh_seconds", lambda now_tw=None: module.CREDIT_REFRESH_CLOSED_SECONDS):
                module.refresh_credit_flags(["9101"], service=service)                 # 第一輪照樣馬上查
                clock["t"] += 3600
                module.refresh_credit_flags(["9101"], service=service)                 # 1 小時後：不查
                self.assertEqual(len(calls), 1)
                clock["t"] += 6 * 3600
                module.refresh_credit_flags(["9101"], service=service)                 # 過了 6 小時：查
                self.assertEqual(len(calls), 2)
            with patch.object(module, "_credit_refresh_seconds", lambda now_tw=None: module.CREDIT_REFRESH_SECONDS):
                clock["t"] += 1801
                module.refresh_credit_flags(["9101"], service=service)                 # 換成開盤日：30 分鐘就查
                self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
