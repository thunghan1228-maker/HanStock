"""永豐逐筆訂閱名單（2026-12-05 使用者換一批）：冷門族群股拿掉、XQ 細產業成交值大的加進來，總數不能超過逐筆上限。"""
from __future__ import annotations

from unittest.mock import MagicMock

import stock_groups
import stock_universe_subscriber

TICK_LIMIT = 586   # 主連線 190＋共享池 2 條各 198


def test_swap_lists_are_consistent():
    industry = stock_groups.industry_group_codes()
    assert stock_groups.TICK_DROP_CODES <= industry, "要拿掉的必須原本就是族群股"
    assert not (stock_groups.TICK_ADD_CODES & industry), "要加的必須原本不在族群股裡"
    assert len(stock_groups.TICK_DROP_CODES) == 103
    assert len(stock_groups.TICK_ADD_CODES) == 102


def test_tick_scan_codes_fit_subscription_limit():
    scan = stock_groups.tick_scan_codes()
    industry = stock_groups.industry_group_codes()
    assert scan == (industry - stock_groups.TICK_DROP_CODES) | stock_groups.TICK_ADD_CODES
    assert len(scan) <= len(industry), "換完不能比換之前多"
    assert len(scan) <= TICK_LIMIT - 4, "要留幾個空位給點開個股報價臨時訂閱"
    assert "2330" in scan and "2431" not in scan


def test_subscribe_once_uses_tick_scan_codes():
    service = MagicMock()
    service.state.logged_in = True
    service.ensure_stock_subscriptions.return_value = {"newly_subscribed": [], "already_subscribed": [], "failed": {}}
    out = stock_universe_subscriber.subscribe_once(service)
    sent = set(service.ensure_stock_subscriptions.call_args[0][0])
    assert sent == set(stock_groups.tick_scan_codes())
    assert out["requested"] == len(stock_groups.tick_scan_codes())
