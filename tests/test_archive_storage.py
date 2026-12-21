from __future__ import annotations

import hashlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from nixie.store import Store


def document(doc_id, **overrides):
    return {"id": doc_id, "ts": "2026-11-20T01:00:00.000Z", "kind": "task", "title": "요청",
            "topic": "일정", "tags": ["task", "일정"], "body": "회의 일정 변경", "refs": [],
            "path": f"docs/{doc_id}.md", "sha256": "a" * 64, **overrides}


def test_migrate_archive_preserves_exact_legacy_bytes_and_mixed_chain(tmp_path):
    path = str(tmp_path / "legacy.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE archive (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, ts TEXT, "
               "kind TEXT, title TEXT, topic TEXT, tags TEXT, body TEXT, refs TEXT, follows TEXT, path TEXT, "
               "sha256 TEXT, prev_hash TEXT, hash TEXT)")
    prev = "0" * 64
    old = ("old", "2026-11-19T00:00:00.000Z", "task", "요청", "일정", '["task", "일정"]', "일정 | 변경", "[]")
    sha = "a" * 64
    digest = hashlib.sha256("|".join((prev, *old, "", sha)).encode()).hexdigest()
    original = (1, *old, None, "docs/old.md", sha, prev, digest)
    db.execute("INSERT INTO archive VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", original)
    db.commit()
    db.close()

    store = Store(path)
    assert tuple(store._db.execute("SELECT * FROM archive").fetchone()) == (*original, None, None)
    assert store.verify_archive()
    store.add_archive(document("new", episode_type="decision", source="회의 | 기록", refs=["old"]))
    store.add_archive(document("legacy-client"))
    assert store.archive_doc("new")["prev_hash"] == digest
    assert store.archive_doc("new")["source"] == "회의 | 기록"
    assert store.archive_doc("new")["episode_type"] == "decision"
    assert Store(path).verify_archive()
    assert tuple(store._db.execute("SELECT * FROM archive WHERE seq=1").fetchone()) == (*original, None, None)


@pytest.mark.parametrize("metadata, changed", [
    ({}, {"body": None}),
    ({}, {"source": "changed"}),
    ({"source": "planner"}, {"source": None}),
    ({"source": "planner"}, {"source": b"not-text"}),
    ({"episode_type": "decision"}, {"episode_type": "request"}),
    ({"episode_type": "decision", "source": "planner"}, {"source": "other"}),
    ({"episode_type": "decision", "source": "planner"}, {"episode_type": None, "source": None}),
])
def test_verification_rejects_inconsistent_or_malformed_rows(metadata, changed):
    original = Store(":memory:")
    original.add_archive(document("entry", **metadata))
    assert original.verify_archive()
    # A separate test database contains the original digest but different row data.
    copy = Store(":memory:")
    row = dict(original._db.execute("SELECT * FROM archive").fetchone()) | changed
    copy._db.execute("INSERT INTO archive VALUES (" + ",".join("?" for _ in row) + ")", tuple(row.values()))
    assert not copy.verify_archive()


def test_metadata_must_survive_sqlite_text_roundtrip():
    store = Store(":memory:")
    with pytest.raises(ValueError, match="source"):
        store.add_archive(document("bad-source", source=42))
    assert store.verify_archive() and store.archive_docs() == []


def test_half_open_time_range_and_other_filters_across_pages_with_unordered_times():
    store = Store(":memory:")
    start, end = "2026-11-20T01:00:00.001Z", "2026-11-20T01:00:00.003Z"
    for i in range(350):
        store.add_archive(document(str(i), ts=f"2026-11-20T01:00:00.00{i % 4}Z",
                                   topic="휴가" if i % 5 else "일정", kind="task" if i % 3 else "note"))
    filtered = store.iter_archive(since=start, until=end, topic="휴가", kind="task")
    assert [d["id"] for d in filtered] == [str(i) for i in reversed(range(350)) if i % 4 in (1, 2) and i % 5 and i % 3]
    dated = store.iter_archive(since=start, until=end)
    assert [d["id"] for d in dated] == [str(i) for i in reversed(range(350)) if i % 4 in (1, 2)]


def test_independent_writers_share_one_chain_and_roll_back_failures(tmp_path, monkeypatch):
    path = str(tmp_path / "writers.db")
    writers = [Store(path) for _ in range(4)]
    barrier = threading.Barrier(len(writers))

    def write(i):
        barrier.wait(timeout=5)
        for j in range(8):
            writers[i].add_archive(document(f"{i}-{j}", source=f"writer-{i}"))

    with ThreadPoolExecutor(max_workers=len(writers)) as pool:
        list(pool.map(write, range(len(writers))))
    first = writers[0]
    assert len(first.archive_docs()) == len(first.changes_since(0)) == 32
    assert first.verify_archive()

    def fail_bump(topic, ref):
        raise RuntimeError("change feed unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(first, "_bump", fail_bump)
        with pytest.raises(RuntimeError, match="change feed"):
            first.add_archive(document("retry"))
    assert not first._db.in_transaction
    assert first.archive_doc("retry") is None
    writers[1].add_archive(document("retry"))
    assert first.verify_archive()
    assert len(first.changes_since(0)) == 33


def test_paged_history_filters_topics_and_backlinks_cover_the_full_archive():
    store = Store(":memory:")
    store.add_archive(document("old", topic="기록"))
    store.add_archive(document("reference", topic="기록", refs=["old"]))
    store.add_archive(document("note", kind="note", follows="old"))
    for i in range(2001):
        store.add_archive(document(str(i), ts="2026-11-21T01:00:00.000Z", episode_type="request"))
    docs = store.iter_archive()
    assert next(docs)["id"] == "2000"
    # A write between pages must neither enter this scan nor shift a page boundary.
    store.add_archive(document("later", ts="2026-11-22T01:00:00.000Z"))
    assert [d["seq"] for d in docs] == list(range(2003, 0, -1))
    assert len(store.archive_docs()) == 2005
    assert [d["id"] for d in store.archive_docs(2)] == ["later", "2000"]
    filtered = store.iter_archive(topic="일정", kind="task", since="2026-11-21T01:00:00.000Z",
                                  until="2026-11-22T01:00:00.000Z")
    assert [d["id"] for d in filtered] == [str(i) for i in range(2000, -1, -1)]
    dated = store.iter_archive(since="2026-11-21T01:00:00.000Z", until="2026-11-22T01:00:00.000Z")
    assert [d["id"] for d in dated] == [str(i) for i in range(2000, -1, -1)]
    assert [d["id"] for d in store.iter_archive(kind="note", topic="일정")] == ["note"]
    assert store.archive_backlinks("old") == [
        {"id": "note", "title": "요청", "kind": "note"},
        {"id": "reference", "title": "요청", "kind": "task"},
    ]
    assert store.archive_topics() == [
        {"topic": "일정", "count": 2003, "last": "2026-11-22T01:00:00.000Z"},
        {"topic": "기록", "count": 2, "last": "2026-11-20T01:00:00.000Z"},
    ]
    indexes = {row["name"] for row in store._db.execute("PRAGMA index_list(archive)")}
    assert {"archive_topic_seq", "archive_kind_seq", "archive_ts"} <= indexes
    assert store.verify_archive()
