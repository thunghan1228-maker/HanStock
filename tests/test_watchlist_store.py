"""自選股：同步碼存取、版本號避免兩台電腦互相蓋掉、清單格式整理、端點。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import database
import persistent_app
import watchlist_store as module


class WatchlistStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.db_patch = patch.object(database, "DATABASE_PATH", self.db_path)
        self.db_patch.start()
        database.initialize_database()
        module._pairs.clear()
        module._pair_fails.clear()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_key_rules(self) -> None:
        self.assertEqual(module.normalize_key("  Judy-2026 "), "judy-2026")
        self.assertEqual(module.normalize_key("我的自選股2026"), "我的自選股2026")
        for bad in ("", "abc", "has space", "semi;colon", "x" * 41, None):
            with self.assertRaises(module.WatchlistError):
                module.normalize_key(bad)

    def test_sanitize_cleans_items_and_groups(self) -> None:
        raw = {"groups": [
            {"id": "hold", "name": "  持股  ", "items": [
                {"code": "2330", "note": "  長抱 ", "addedAt": "2026-10-05", "above": "1500", "below": -3, "ma": 10, "junk": 1},
                {"code": "2330"},                      # 重複
                {"code": "abc"},                       # 不是代號
                {"code": "6669a"},                     # 小寫轉大寫還是不合格式（6 碼以內英數字）的會被收下
                "2317",                                # 格式不對
                {"code": "IDX_TXF", "name": "台指期近月"},   # 指數／期貨（看盤版面＋自選股）
                {"code": "IDX_../x"},                  # IDX_ 後面不是英數字
                {"code": "1234567"},                   # 7 碼數字不是代號
            ]},
            {"id": "hold", "name": "", "items": [{"code": "3707", "ma": 7, "lots": 2, "name": " 漢磊 "}]},   # id 重複、名字空白
            "garbage",
        ], "settings": {"notifyLaunch": True, "bad key": 1, "level": 3, "tag": "x" * 80, "obj": {"a": 1},
                        "trkMuted": ["2330", " 2317 ", "2330", "", None, {"x": 1}, True] + [str(5000 + i) for i in range(300)]}}
        clean = module.sanitize(raw)
        first, second = clean["groups"]
        self.assertEqual((first["id"], first["name"]), ("hold", "持股"))
        self.assertEqual([i["code"] for i in first["items"]], ["2330", "6669A", "IDX_TXF"])
        self.assertEqual(first["items"][0], {"code": "2330", "note": "長抱", "addedAt": "2026-10-05", "above": 1500.0, "ma": 10})
        self.assertNotEqual(second["id"], "hold")
        self.assertEqual((second["name"], second["items"]), ("自選", [{"code": "3707", "name": "漢磊", "lots": 2.0}]))   # ma 7 不在選項裡
        muted = clean["settings"].pop("trkMuted")                 # 一串代號：重複、空的、不是字的拿掉，太長的切掉（以前整串丟掉，「關閉訊號」一同步就失效）
        self.assertEqual(muted[:3], ["2330", "2317", "5000"])
        self.assertEqual(len(muted), 302)                        # 「全部關閉」一次關三百檔：一檔都不能少
        long = module.sanitize({"groups": [], "settings": {"trkMuted": [f"{i:04d}" for i in range(module.MAX_SETTING_LIST + 100)]}})
        self.assertEqual(len(long["settings"]["trkMuted"]), module.MAX_SETTING_LIST)
        self.assertEqual(module.sanitize({"groups": [], "settings": {"mineGroups": []}})["settings"], {"mineGroups": []})   # 全部不勾也要記得
        self.assertEqual(clean["settings"], {"notifyLaunch": True, "level": 3, "tag": "x" * 50})
        with self.assertRaises(module.WatchlistError):
            module.sanitize({"groups": "not a list"})
        many_groups = module.sanitize({"groups": [{"name": f"g{i}", "items": [{"code": "2330"}]} for i in range(module.MAX_GROUPS + 5)]})
        self.assertEqual(len(many_groups["groups"]), module.MAX_GROUPS)
        many_items = module.sanitize({"groups": [{"name": "g", "items": [{"code": f"{1000 + j}"} for j in range(module.MAX_ITEMS + 50)]}]})
        self.assertEqual(len(many_items["groups"][0]["items"]), module.MAX_ITEMS)
        with self.assertRaises(module.WatchlistError):              # 備註寫太多，整份超過 256KB
            module.sanitize({"groups": [{"name": "g", "items": [{"code": f"{1000 + j}", "note": "長" * 200} for j in range(400)]} for _ in range(2)]})

    def test_save_load_and_version_conflict(self) -> None:
        empty = module.load("judy-2026")
        self.assertEqual((empty["version"], empty["data"]["groups"]), (0, []))
        data = {"groups": [{"id": "g1", "name": "持股", "items": [{"code": "2330"}]}]}
        first = module.save("judy-2026", data, 0)
        self.assertEqual((first["status"], first["version"]), ("ok", 1))
        self.assertEqual(module.load("JUDY-2026")["data"]["groups"][0]["items"], [{"code": "2330"}])   # 大小寫都同一份
        second = module.save("judy-2026", {"groups": [{"id": "g1", "name": "持股", "items": [{"code": "2330"}, {"code": "2317"}]}]}, 1)
        self.assertEqual(second["version"], 2)
        # 另一台電腦還拿著版本 1 就存：不能蓋掉，回最新的一份
        stale = module.save("judy-2026", {"groups": []}, 1)
        self.assertEqual((stale["status"], stale["version"]), ("conflict", 2))
        self.assertEqual([i["code"] for i in stale["data"]["groups"][0]["items"]], ["2330", "2317"])
        again = module.save("judy-2026", {"groups": []}, 0)        # 以為是第一次存，但已經有了
        self.assertEqual(again["status"], "conflict")
        self.assertEqual(module.load("other-code")["version"], 0)  # 不同同步碼互不相干

    def test_database_keeps_only_the_hash_of_the_key(self) -> None:
        module.save("secret-code-1", {"groups": []}, 0)
        with sqlite3.connect(self.db_path) as connection:
            keys = [row[0] for row in connection.execute("SELECT key_hash FROM watchlists")]
        self.assertEqual(len(keys), 1)
        self.assertNotIn("secret", keys[0])
        self.assertEqual(len(keys[0]), 64)

    def test_endpoints(self) -> None:
        client = TestClient(persistent_app.app)
        bad = client.post("/api/hub/watchlist/load", json={"key": "abc"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("同步碼", bad.json()["error"])
        ok = client.post("/api/hub/watchlist/save", json={"key": "judy-2026", "data": {"groups": [{"name": "觀察", "items": [{"code": "3707"}]}]}, "baseVersion": 0})
        self.assertEqual((ok.status_code, ok.json()["version"]), (200, 1))
        conflict = client.post("/api/hub/watchlist/save", json={"key": "judy-2026", "data": {"groups": []}, "baseVersion": 0})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["data"]["groups"][0]["items"], [{"code": "3707"}])
        loaded = client.post("/api/hub/watchlist/load", json={"key": "judy-2026"})
        self.assertEqual((loaded.status_code, loaded.json()["version"]), (200, 1))
        bad_data = client.post("/api/hub/watchlist/save", json={"key": "judy-2026", "data": [], "baseVersion": 1})
        self.assertEqual(bad_data.status_code, 400)

    def test_conds_are_cleaned_and_kept(self) -> None:
        clean = module.sanitize({"groups": [], "conds": [
            {"n": " 強勢 ", "side": "b", "c": ["外資買超", "外資買超", "", 5, "投信買超"], "at": 1700000000000.7, "junk": 1},
            {"n": "強勢", "side": "b", "c": ["別的"]},             # 同一邊同名：留第一組
            {"n": "強勢", "side": "s", "c": ["外資賣超"], "at": True},   # 空方同名：另外一組
            {"n": "", "side": "b", "c": ["x"]}, {"n": "沒條件", "side": "b", "c": []}, {"n": "壞的", "c": "x"}, "garbage",
        ]})
        self.assertEqual(clean["conds"], [
            {"n": "強勢", "side": "b", "c": ["外資買超", "投信買超"], "at": 1700000000000},
            {"n": "強勢", "side": "s", "c": ["外資賣超"]},
        ])
        many = module.sanitize({"groups": [], "conds": [{"n": f"n{i}", "side": "b", "c": [f"c{j}" for j in range(12)]} for i in range(70)]})
        self.assertEqual((len(many["conds"]), len(many["conds"][0]["c"])), (module.MAX_CONDS, module.MAX_COND_NAMES))
        # 舊版網頁沒帶 conds：不要變成空的（空的＝使用者刪光）；帶空的就照存
        self.assertNotIn("conds", module.sanitize({"groups": []}))
        self.assertNotIn("conds", module.sanitize({"groups": [], "conds": None}))
        self.assertEqual(module.sanitize({"groups": [], "conds": []})["conds"], [])
        module.save("judy-2026", {"groups": [], "conds": [{"n": "a", "side": "b", "c": ["x"]}]}, 0)
        self.assertEqual(module.load("judy-2026")["data"]["conds"], [{"n": "a", "side": "b", "c": ["x"]}])

    def test_load_have_returns_same_only_for_the_current_version(self) -> None:
        self.assertNotIn("same", module.load("judy-2026", 0))            # 雲端還沒有：照舊回版本 0
        module.save("judy-2026", {"groups": []}, 0)
        same = module.load("judy-2026", 1)
        self.assertTrue(same["same"])
        self.assertEqual(same["version"], 1)
        self.assertNotIn("data", same)
        for other in (0, 2, None, "1", True):
            self.assertIn("data", module.load("judy-2026", other))

    def test_pair_code_gives_the_same_key_for_ten_minutes(self) -> None:
        made = module.pair_create(" Judy-2026 ", now=1000.0)
        self.assertRegex(made["code"], r"^[0-9]{6}$")
        spaced = made["code"][:3] + " " + made["code"][3:]
        self.assertEqual(module.pair_join(spaced, now=1001.0)["key"], "judy-2026")
        self.assertEqual(module.pair_join(made["code"], now=1599.0)["key"], "judy-2026")   # 好幾台打同一組
        with self.assertRaises(module.WatchlistError):
            module.pair_join(made["code"], now=1600.0)                   # 過期
        first = module.pair_create("judy-2026", now=2000.0)["code"]
        second = module.pair_create("judy-2026", now=2001.0)["code"]
        other = module.pair_create("other-code", now=2002.0)["code"]
        if first != second:
            with self.assertRaises(module.WatchlistError):
                module.pair_join(first, now=2003.0)                      # 同一份清單只留最新的一組
        self.assertEqual(module.pair_join(other, now=2003.0)["key"], "other-code")         # 別人的互不相干
        for bad in ("", "12345", "1234567", "abcdef", None):
            with self.assertRaises(module.WatchlistError):
                module.pair_join(bad, now=2004.0)
        with self.assertRaises(module.WatchlistError):
            module.pair_create("abc", now=2004.0)

    def test_too_many_wrong_codes_stop_pairing(self) -> None:
        code = module.pair_create("judy-2026", now=1000.0)["code"]
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(module.PAIR_MAX_FAILS):
            with self.assertRaises(module.WatchlistError):
                module.pair_join(wrong, now=1001.0)
        with self.assertRaises(module.PairBusy):
            module.pair_join(code, now=1002.0)                           # 對的也不收
        with self.assertRaises(module.PairBusy):
            module.pair_create("judy-2026", now=1002.0)
        again = module.pair_create("judy-2026", now=1001.0 + module.PAIR_TTL)["code"]     # 10 分鐘後恢復
        self.assertEqual(module.pair_join(again, now=1002.0 + module.PAIR_TTL)["key"], "judy-2026")

    def test_pair_endpoints(self) -> None:
        client = TestClient(persistent_app.app)
        self.assertEqual(client.post("/api/hub/watchlist/pair", json={"key": "abc"}).status_code, 400)
        made = client.post("/api/hub/watchlist/pair", json={"key": "judy-2026"}).json()
        joined = client.post("/api/hub/watchlist/join", json={"code": made["code"]})
        self.assertEqual((joined.status_code, joined.json()["key"]), (200, "judy-2026"))
        self.assertEqual(client.post("/api/hub/watchlist/join", json={"code": "12"}).status_code, 400)
        module._pair_fails.extend([module.time.time()] * module.PAIR_MAX_FAILS)
        self.assertEqual(client.post("/api/hub/watchlist/join", json={"code": made["code"]}).status_code, 429)
        self.assertEqual(client.post("/api/hub/watchlist/pair", json={"key": "judy-2026"}).status_code, 429)
        client.post("/api/hub/watchlist/save", json={"key": "judy-2026", "data": {"groups": []}, "baseVersion": 0})
        self.assertTrue(client.post("/api/hub/watchlist/load", json={"key": "judy-2026", "have": 1}).json()["same"])


if __name__ == "__main__":
    unittest.main()
