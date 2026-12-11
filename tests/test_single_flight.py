"""2026-12-11 例行檢查：收盤後快取同時失效，選股 7 個請求各算一次（每個 90 秒）、其他重的端點也一起重算。

single_flight：同一個 key 同時只算一次，一起來的等第一個、拿同一份；失敗的例外每個人都收到、不留下來；不同 key 互不等。
"""

from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

import single_flight as module
from single_flight import single_flight


class SingleFlightTests(unittest.TestCase):
    def _run_threads(self, n, target):
        results: list = [None] * n
        threads = [threading.Thread(target=lambda i=i: results.__setitem__(i, target(i))) for i in range(n)]
        for t in threads:
            t.start()
        return threads, results

    def test_concurrent_callers_share_one_computation(self):
        calls = []
        started = threading.Event()
        release = threading.Event()

        def build():
            calls.append(threading.get_ident())
            started.set()
            release.wait(5)
            return {"rows": [1, 2, 3]}

        threads, results = self._run_threads(7, lambda i: single_flight("screener|2026-12-11", build))
        self.assertTrue(started.wait(5))
        deadline = time.monotonic() + 5
        while module.in_flight().get("screener|2026-12-11", 0) < 6 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(module.in_flight(), {"screener|2026-12-11": 6})   # 1 個在算、6 個在等
        release.set()
        for t in threads:
            t.join(5)
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(r is results[0] for r in results))           # 拿到同一份
        self.assertEqual(module.in_flight(), {})

    def test_exception_reaches_all_waiters_and_is_not_cached(self):
        release = threading.Event()
        attempts = []

        def failing():
            attempts.append(1)
            release.wait(5)
            raise ValueError("資料庫忙")

        errors: list = []

        def call(_i):
            try:
                return single_flight("k", failing)
            except ValueError as exc:
                errors.append(str(exc))
                return None

        threads, _ = self._run_threads(4, call)
        deadline = time.monotonic() + 5
        while module.in_flight().get("k", 0) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        release.set()
        for t in threads:
            t.join(5)
        self.assertEqual((len(attempts), errors), (1, ["資料庫忙"] * 4))
        self.assertEqual(single_flight("k", lambda: "第二次重算"), "第二次重算")   # 失敗不留下來

    def test_different_keys_do_not_wait_for_each_other(self):
        slow_started = threading.Event()
        release = threading.Event()

        def slow():
            slow_started.set()
            release.wait(5)
            return "slow"

        t = threading.Thread(target=lambda: single_flight("slow", slow))
        t.start()
        self.assertTrue(slow_started.wait(5))
        started = time.monotonic()
        self.assertEqual(single_flight("fast", lambda: "fast"), "fast")      # 不用等別的 key（沒有全域鎖）
        self.assertLess(time.monotonic() - started, 1.0)
        release.set()
        t.join(5)

    def test_sequential_calls_recompute(self):
        counter = iter(range(10))
        self.assertEqual(single_flight("x", lambda: next(counter)), 0)
        self.assertEqual(single_flight("x", lambda: next(counter)), 1)       # 不快取（快取由呼叫端管）


class BuilderUsesSingleFlightTests(unittest.TestCase):
    def test_trend_high_payload_computes_once_for_concurrent_requests(self):
        import trend_high

        class _Panel:
            key = "2026-12-11:1"
            loaded_at = "x"

        computes = []
        release = threading.Event()

        def compute(panel, dividends=None):
            computes.append(1)
            release.wait(5)
            return {"status": "ok", "rows": []}

        trend_high._cache.update({"key": None, "payload": None})
        with patch.object(trend_high.heilong_picker, "load_panel", return_value=_Panel()), \
                patch.object(trend_high, "compute", compute), patch.object(trend_high, "load_dividends", return_value={}):
            out: list = []
            threads = [threading.Thread(target=lambda: out.append(trend_high.payload())) for _ in range(5)]
            for t in threads:
                t.start()
            deadline = time.monotonic() + 5
            while module.in_flight().get(str(("trend_high", "2026-12-11:1")), 0) < 4 and time.monotonic() < deadline:
                time.sleep(0.01)
            release.set()
            for t in threads:
                t.join(5)
        trend_high._cache.update({"key": None, "payload": None})
        self.assertEqual((len(computes), len(out)), (1, 5))
        self.assertTrue(all(o is out[0] for o in out))


if __name__ == "__main__":
    unittest.main()
