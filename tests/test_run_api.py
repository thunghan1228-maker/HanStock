"""run_api：啟動時把執行緒切換間隔調短（背景工作忙的時候，查資料庫的請求才不會一筆一筆排隊）。"""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

import run_api


class SwitchIntervalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.before = sys.getswitchinterval()

    def tearDown(self) -> None:
        sys.setswitchinterval(self.before)

    def _apply(self, value: str | None) -> float:
        sys.setswitchinterval(0.005)
        env = {} if value is None else {"HANSTOCK_SWITCH_INTERVAL_MS": value}
        with patch.dict(os.environ, env):
            if value is None:
                os.environ.pop("HANSTOCK_SWITCH_INTERVAL_MS", None)
            run_api.apply_switch_interval()
        return round(sys.getswitchinterval() * 1000, 3)

    def test_default_and_override(self) -> None:
        self.assertEqual(self._apply(None), 0.5)
        self.assertEqual(self._apply("5"), 5.0)       # 要改回原本的，設環境變數就好
        for bad in ("", "abc", "0", "-1", "nan", "1000"):
            self.assertEqual(self._apply(bad), 0.5, bad)


if __name__ == "__main__":
    unittest.main()
