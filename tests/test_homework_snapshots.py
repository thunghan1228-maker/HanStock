from __future__ import annotations

import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

import database
import homework_snapshots
from homework_snapshots import load_snapshots, save_snapshot
from otc_index import TW_TZ

NOW = datetime(2026, 10, 19, 9, 31, 20, tzinfo=TW_TZ)


@pytest.fixture(autouse=True)
def temp_db():
    with tempfile.TemporaryDirectory() as tmp, patch.object(database, "DATABASE_PATH", Path(tmp) / "t.db"):
        homework_snapshots._table_ready_path = None
        yield
        homework_snapshots._table_ready_path = None


def _payload(**extra):
    return {
        "date": "2026-10-19", "slot": "09:30", "total": 66, "otcLabel": "強多", "otcPct": 0.92, "quoteTime": "09:31:05",
        "rows": [
            {"code": "2478", "name": "大毅", "zone": "lower", "g": "被動元件", "gr": 41, "mk": "🔪", "pct": 0.7, "price": 150.5, "ma": 11, "big": -23.2, "avg": 1851023933, "hi": 4.2},
            {"code": "bad!", "zone": "lower"},
            {"code": "1303", "name": "南亞", "zone": "nowhere"},
        ],
        "k12": [{"code": "2484", "name": "希華", "g": "石英", "gr": 58, "pct": 0.0}],
        **extra,
    }


def test_saves_current_slot_once_and_cleans_rows():
    first = save_snapshot(_payload(), now=NOW)
    again = save_snapshot(_payload(rows=[]), now=NOW)
    assert first["saved"] is True and again["saved"] is False
    data = load_snapshots("2026-10-19")
    snap = data["slots"]["09:30"]
    assert [r["code"] for r in snap["rows"]] == ["2478"]
    assert snap["rows"][0]["big"] == -23.2 and snap["rows"][0]["gr"] == 41
    assert snap["k12"][0]["code"] == "2484"
    assert data["dates"] == ["2026-10-19"]


def test_saves_fire23_list_and_old_payload_gets_empty_list():
    """2026-11-13：火多多(23) 的名單也一起存（機器人 23 的「第一次進名單」時間用）；沒送的舊版前端存成空清單。"""
    save_snapshot(_payload(f23=[{"code": "1409", "name": "新纖", "g": "化學二", "gr": 9, "mk": "🐎", "pct": 4.55}, {"code": "bad!"}]), now=NOW)
    snap = load_snapshots("2026-10-19")["slots"]["09:30"]
    assert [r["code"] for r in snap["f23"]] == ["1409"] and snap["f23"][0]["mk"] == "🐎" and snap["f23"][0]["gr"] == 9
    save_snapshot(_payload(slot="09:35"), now=NOW.replace(minute=36))
    assert load_snapshots("2026-10-19")["slots"]["09:35"]["f23"] == []


def test_saves_strong_of_strong_list():
    """2026-11-14：強中強(888) 的名單也存（「兩份名單同時符合」最早的時間用）；不認得的名單名稱丟掉，剩不到兩份的那檔不收。"""
    save_snapshot(_payload(ss=[
        {"code": "3374", "name": "精材", "tags": ["強勢股觀察中", "強勢紅K", "240", "260"]},
        {"code": "2468", "name": "華經", "tags": ["240", "亂寫的", "260", "240"]},
        {"code": "1802", "name": "台玻", "tags": ["240", "亂寫的"]},
        {"code": "bad!", "tags": ["240", "260"]},
        "not-a-dict",
    ]), now=NOW)
    snap = load_snapshots("2026-10-19")["slots"]["09:30"]
    assert snap["ss"] == [
        {"code": "3374", "name": "精材", "tags": ["強勢股觀察中", "強勢紅K", "240", "260"]},
        {"code": "2468", "name": "華經", "tags": ["240", "260"]},
    ]
    save_snapshot(_payload(slot="09:35"), now=NOW.replace(minute=36))
    assert load_snapshots("2026-10-19")["slots"]["09:35"]["ss"] == []


def test_saves_any_of_four_lists():
    """2026-11-14：四份名單任何一份有的也存（h4，收盤觀察股的符合時間用）；一份就收，不認得的名單名稱丟掉。"""
    save_snapshot(_payload(h4=[
        {"code": "2603", "name": "長榮", "tags": ["240"]},
        {"code": "1303", "tags": ["260", "亂寫的"]},
        {"code": "1301", "tags": ["亂寫的"]},
    ]), now=NOW)
    snap = load_snapshots("2026-10-19")["slots"]["09:30"]
    assert snap["h4"] == [{"code": "2603", "name": "長榮", "tags": ["240"]}, {"code": "1303", "name": "", "tags": ["260"]}]
    assert snap["ss"] == []


def test_rejects_other_days_and_slots_far_from_now():
    with pytest.raises(ValueError):
        save_snapshot(_payload(date="2026-10-18"), now=NOW)
    with pytest.raises(ValueError):
        save_snapshot(_payload(slot="10:00"), now=NOW)   # 還沒到
    with pytest.raises(ValueError):
        save_snapshot(_payload(slot="09:15"), now=NOW)   # 太久以前
    with pytest.raises(ValueError):
        save_snapshot(_payload(slot="09:32"), now=NOW)   # 不是 5 分鐘整點
    with pytest.raises(ValueError):
        save_snapshot(_payload(slot="08:55"), now=NOW.replace(hour=8, minute=56))


def test_load_without_date_falls_back_to_latest_day():
    save_snapshot(_payload(), now=NOW)
    with patch("homework_snapshots.datetime") as fake:
        fake.now.return_value = datetime(2026, 10, 20, 8, 0, tzinfo=TW_TZ)
        data = load_snapshots()
    assert data["date"] == "2026-10-19"
    assert list(data["slots"]) == ["09:30"]


def test_keeps_rules_version_and_unquoted_codes():
    """2026-12-17：紀錄帶規則版本 rv（前端 TD_RULES_VER，版本不一樣的紀錄不接）和這一輪沒報價的代號 nq（沒報價不等於跑）。"""
    save_snapshot(_payload(rv=1, nq=["1718", " 2489 ", "1718", "bad!", 123, None, "x" * 50, "6419"]), now=NOW)
    snap = load_snapshots("2026-10-19")["slots"]["09:30"]
    assert snap["rv"] == 1 and isinstance(snap["rv"], int)
    assert snap["nq"] == ["1718", "2489", "6419"]
    # 舊版前端沒送：rv＝null（前端照接）、nq＝空清單
    save_snapshot(_payload(slot="09:35"), now=NOW.replace(minute=36))
    old = load_snapshots("2026-10-19")["slots"]["09:35"]
    assert old["rv"] is None and old["nq"] == []


@pytest.mark.parametrize("raw, want", [
    (2, 2), (2.0, 2), ("3", 3), (9999, 9999),
    (True, None), (False, None), (0, None), (-1, None), (10000, None), (1.5, None), ("1.5", None), ("abc", None),
    # 2026-12-17 審查：str.isdigit() 認、int() 卻丟例外的（上標、全形以外的 Unicode 數字、超長數字字串）以前整份紀錄被退 422
    ("²", None), ("1²", None), ("٣", None), pytest.param("9" * 5000, None, id="5000-digits"), ("10000", None), (" 7 ", 7), ("0007", 7),
    ([1], None), ({"v": 1}, None), (None, None), (float("nan"), None), (float("inf"), None),
])
def test_rules_version_type_checked(raw, want):
    assert homework_snapshots.clean_payload({"rv": raw})["rv"] == want


def test_odd_rules_version_does_not_reject_the_snapshot():
    save_snapshot(_payload(rv="²", nq=["1718"]), now=NOW)
    snap = load_snapshots("2026-10-19")["slots"]["09:30"]
    assert snap["rv"] is None and snap["nq"] == ["1718"]


def test_unquoted_codes_capped_and_type_checked():
    many = [f"{1000 + i}" for i in range(300)]
    assert homework_snapshots.clean_payload({"nq": many})["nq"] == many[:homework_snapshots.MAX_NQ]
    assert homework_snapshots.MAX_NQ == 100
    assert homework_snapshots.clean_payload({"nq": "1718,2489"})["nq"] == []          # 不是清單：不收
    assert homework_snapshots.clean_payload({"nq": {"1718": 1}})["nq"] == []


def test_newer_rules_replace_an_old_tabs_record():
    """2026-12-26：改規則前就開著的舊分頁先送了舊規則那份，新規則的可以換掉；反過來、同版本都照舊不覆蓋。"""
    first = save_snapshot(_payload(rv=1, nq=["9901"]), now=NOW)
    assert first["saved"]
    assert save_snapshot(_payload(rv=2, nq=["9902"]), now=NOW)["saved"]
    snap = homework_snapshots.load_snapshots(first["date"])["slots"][first["slot"]]
    assert (snap["rv"], snap["nq"]) == (2, ["9902"])
    for later in (_payload(rv=1, nq=["9903"]), _payload(rv=2, nq=["9904"]), _payload(nq=["9905"])):
        assert not save_snapshot(later, now=NOW)["saved"]
    assert homework_snapshots.load_snapshots(first["date"])["slots"][first["slot"]]["nq"] == ["9902"]
