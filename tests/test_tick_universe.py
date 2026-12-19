"""永豐逐筆訂閱名單（2026-12-05 使用者換一批）：冷門族群股拿掉、XQ 細產業成交值大的加進來，總數不能超過逐筆上限。
2026-12-11 使用者：網站族群表「其他」那組也要有逐筆；共享連線多開一條（2→3），上限 586→784。"""
from __future__ import annotations

from unittest.mock import MagicMock

import stock_groups
import stock_universe_subscriber

TICK_LIMIT = 784   # 主連線 190＋共享池 3 條各 198（2026-12-11 從 2 條加到 3 條）


def test_swap_lists_are_consistent():
    industry = stock_groups.industry_group_codes()
    assert stock_groups.TICK_DROP_CODES <= industry, "要拿掉的必須原本就是族群股"
    assert not (stock_groups.TICK_ADD_CODES & industry), "要加的必須原本不在族群股裡"
    assert len(stock_groups.TICK_DROP_CODES) == 103
    assert len(stock_groups.TICK_ADD_CODES) == 100   # 2026-12-19：仁大資訊 7767、資拓宏宇 6614 歸進資訊族（變成族群股），所以從 102 少兩檔；實際訂閱的總數不變


def test_tick_scan_codes_fit_subscription_limit():
    scan = stock_groups.tick_scan_codes()
    industry = stock_groups.industry_group_codes()
    assert scan == (industry - stock_groups.TICK_DROP_CODES) | stock_groups.TICK_ADD_CODES | stock_groups.WEB_OTHER_CODES
    assert len(scan) <= TICK_LIMIT - 60, "要留空位給自選股、點開的個股（族群股優先，滿了會先讓出它們）"
    assert "2330" in scan and "2431" not in scan
    assert {"2466", "5245", "6532"} <= scan, "網站「其他」那組也要有逐筆"


def test_web_other_codes_are_outside_the_industry_groups():
    assert len(stock_groups.WEB_OTHER_CODES) == 153
    assert not (stock_groups.WEB_OTHER_CODES & stock_groups.industry_group_codes())


def test_subscribe_once_uses_tick_scan_codes():
    service = MagicMock()
    service.state.logged_in = True
    service.ensure_stock_subscriptions.return_value = {"newly_subscribed": [], "already_subscribed": [], "failed": {}}
    out = stock_universe_subscriber.subscribe_once(service)
    sent = set(service.ensure_stock_subscriptions.call_args[0][0])
    assert sent == set(stock_groups.tick_scan_codes())
    assert out["requested"] == len(stock_groups.tick_scan_codes())


def test_group_representatives_do_not_blow_the_subscription_cap():
    """本地族群排名備援的代表股（每族群 2 檔）優先挑有逐筆的；整族都被拿掉的族群只退回挑 1 檔。
    代表股＋逐筆名單加起來不能超過 586 上限（以前代表股裡有 24 檔是被拿掉的，會到 605 檔）。"""
    import intraday_large_order

    service = MagicMock()
    intraday_large_order._ensure_group_universe_subscriptions(service)
    sent = set(service.ensure_stock_subscriptions.call_args[0][0])
    scan = stock_groups.tick_scan_codes()
    outside = sent - scan
    empty_groups = [g for g, m in stock_groups.STOCK_GROUPS.items()
                    if g not in intraday_large_order.EXCLUDED_GROUPS and not any(str(c).strip().upper() in scan for c, _ in m)]
    assert sorted(empty_groups) == ["鋰電池", "黃金"]
    assert len(outside) == len(empty_groups), "scan 以外的代表股只能是整族被拿掉的族群退回挑的那 1 檔"
    assert len(scan | sent) <= TICK_LIMIT - 3
