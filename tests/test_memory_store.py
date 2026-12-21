import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from nixie.store import Store


def active_ids(store, when, **filters):
    return [m["id"] for m in store.active_memories(at=datetime.fromisoformat(when), **filters)]


def test_upgrade_old_file_patch_and_reopen_with_legacy_writer(tmp_path):
    path = str(tmp_path / "owner.db")
    old = sqlite3.connect(path)
    original = ("m0", "회의 장소", "private", "2020-01-02T00:00:00Z")
    with old:
        old.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, text TEXT, visibility TEXT, created TEXT)")
        old.execute("INSERT INTO memories VALUES (?,?,?,?)", original)
    store = Store(path)
    assert store.memories() == [{
        "id": "m0", "text": "회의 장소", "visibility": "private", "created": original[3], "source": "legacy",
        "confidence": None, "valid_from": None, "valid_to": None, "supersedes_id": None,
        "superseded_by_id": None, "pinned": False, "user_confirmed": False,
    }]
    store.update_memory_metadata("m0", source="calendar", confidence=0.8, pinned=True)
    updated = store.update_memory_metadata("m0", user_confirmed=True)
    assert updated["pinned"] is True and updated["user_confirmed"] is True
    assert updated["confidence"] == 0.8 and updated["source"] == "calendar"
    assert old.execute("SELECT * FROM memories").fetchone() == original
    with old:
        old.execute("INSERT INTO memories VALUES ('m1', 'another', 'trusted', '2021-01-01T00:00:00Z')")
    old.close()
    mid = store.add_memory("third", "public")
    reopened = Store(path)
    first, second, third = reopened.memories()
    assert first == updated and second["source"] == "legacy"
    assert third["source"] == "owner" and third["id"] == mid
    assert list(reopened.active_memories()) == [first, second, third]


def test_validity_uses_microsecond_boundaries_in_utc_and_local_input():
    store = Store(":memory:")
    mid = store.add_memory("서울", valid_from="2026-03-01T09:00:00.000001",
                           valid_to=datetime(2026, 3, 1, 0, 0, 0, 3, tzinfo=timezone.utc))
    row = store.memories()[0]
    assert row["valid_from"] == "2026-03-01T00:00:00.000001Z"
    assert row["valid_to"] == "2026-03-01T00:00:00.000003Z"
    assert active_ids(store, "2026-03-01T09:00:00") == []
    assert active_ids(store, "2026-03-01T09:00:00.000001+09:00") == [mid]
    assert active_ids(store, "2026-03-01T00:00:00.000002Z") == [mid]
    assert active_ids(store, "2026-03-01T00:00:00.000003Z") == []
    with pytest.raises(ValueError):
        store.update_memory_metadata(mid, valid_from=row["valid_to"], pinned=True)
    assert store.memories()[0] == row
    store.update_memory_metadata(mid, valid_to=None)
    assert active_ids(store, "2027-01-01") == [mid]


def test_supersession_precedes_visibility_and_length_filters():
    store = Store(":memory:")
    a = store.add_memory("A", "public", pinned=True)
    b = store.add_memory("longer", "private", supersedes_id=a, valid_from="2030-01-01", valid_to="2031-01-01")
    c = store.add_memory("C", "public", supersedes_id=b, valid_from="2032-01-01")
    assert active_ids(store, "2029-12-31", max_chars=1, visibilities={"public"}) == [a]
    assert active_ids(store, "2030-01-01") == [b]
    assert active_ids(store, "2030-01-01", visibilities={"public"}) == []
    assert active_ids(store, "2030-01-01", max_chars=5) == []
    assert active_ids(store, "2031-01-01") == []
    assert active_ids(store, "2032-01-01") == [c]
    assert active_ids(store, "2032-01-01", visibilities=set()) == []
    history = store.memories()
    assert [m["superseded_by_id"] for m in history] == [b, c, None]
    assert [m["supersedes_id"] for m in history] == [None, a, b]
    with pytest.raises(ValueError):
        store.add_memory("earlier", supersedes_id=c, valid_from="2030-01-01")
    with pytest.raises(ValueError):
        store.update_memory_metadata(a, valid_from="2030-01-02")
    with pytest.raises(ValueError):
        store.update_memory_metadata(b, supersedes_id=c)
    with pytest.raises(KeyError):
        store.update_memory_metadata("missing", pinned=True)
    assert store.memories() == history


@pytest.mark.parametrize("metadata", [
    {"confidence": True}, {"confidence": -0.1}, {"confidence": 1.1}, {"confidence": float("nan")},
    {"source": "  "}, {"source": "a" * 129}, {"pinned": 1}, {"user_confirmed": "true"},
    {"valid_from": "invalid"}, {"valid_to": 42}, {"valid_from": "2030-01-01", "valid_to": "2030-01-01"},
    {"supersedes_id": "missing"}, {"supersedes_id": ""},
])
def test_invalid_metadata_rolls_back_base_insert(metadata):
    store = Store(":memory:")
    with pytest.raises(ValueError):
        store.add_memory("bad", **metadata)
    assert store.memories() == []


def test_competing_replacements_have_one_winner_without_orphan_rows(tmp_path):
    path = str(tmp_path / "owner.db")
    stores = [Store(path), Store(path)]
    first = stores[0].add_memory("original")

    def replace(store):
        try:
            return store.add_memory("replacement", supersedes_id=first)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [mid for mid in pool.map(replace, stores) if mid]
    assert len(winners) == 1
    assert len(stores[0].memories()) == 2
    assert [m["id"] for m in stores[0].active_memories()] == winners
