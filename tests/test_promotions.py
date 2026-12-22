"""Owner decisions preserve original evidence, prior facts and their visibility."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from nixie import memory_store
from nixie.archive import WorkArchive
from nixie.promotions import PromotionConflict
from nixie.store import Store


@pytest.fixture
def archive(tmp_path):
    store = Store(str(tmp_path / "owner.db"))
    wiki = WorkArchive(store, tmp_path, "owner")
    first = wiki.add("episode", "회의", "개발", "화요일에 회의")
    note = wiki.note(first["id"], "오전 10시")
    summary = wiki.add_summary([note["id"], first["id"]], "화요일 오전 회의", model="local", model_version="v1")
    return store, summary


def test_pending_and_rejected_do_not_change_facts_or_documents(archive):
    store, summary = archive
    previous = store.add_memory("회의는 월요일", "public", pinned=True)
    docs, facts = store.archive_docs(), store.memories()
    proposal = store.propose_promotion(summary["id"], " 화요일 회의 ", confidence=1, supersedes_id=previous)
    assert proposal["text"] == "화요일 회의" and proposal["supersedes_id"] == previous
    assert proposal["source_ids"] == summary["source_ids"] and proposal["source"] == f"archive:{summary['id']}"
    assert proposal["confidence"] == 1 and not proposal["user_confirmed"] and proposal["status"] == "pending"
    assert proposal["memory_id"] is None and proposal["decided_at"] is None and proposal["reverted_at"] is None
    assert store.memories() == list(store.active_memories()) == facts
    assert store.promotions(status="pending", summary_id=summary["id"]) == [proposal]
    assert not store.promotions(summary_id="other")
    cid = proposal["id"]
    with pytest.raises(PromotionConflict):
        store.decide_promotion(cid, "undo")
    rejected = store.decide_promotion(cid, "reject")
    assert rejected["decided_at"] and rejected["status"] == "rejected" and not rejected["user_confirmed"]
    assert rejected == store.decide_promotion(cid, "reject")
    with pytest.raises(PromotionConflict):
        store.decide_promotion(cid, "confirm")
    assert store.memories() == list(store.active_memories()) == facts
    assert store.archive_docs() == docs and store.verify_archive()


def test_confirm_and_undo_persist_keep_history_and_allow_later_replacement(archive, tmp_path, monkeypatch):
    store, summary = archive
    fixed = "2026-09-04T00:00:00.123Z"
    monkeypatch.setattr("nixie.promotions.now_iso", lambda: fixed)
    monkeypatch.setattr("nixie.store._now", lambda: fixed)
    previous = store.add_memory("월요일", "trusted", pinned=True, user_confirmed=True, source="calendar",
                                valid_from="2022-01-01", confidence=0.9)
    docs, facts = store.archive_docs(), store.memories()
    proposed = store.propose_promotion(summary["id"], "화요일", confidence=0.8, supersedes_id=previous)
    cid = proposed["id"]
    confirmed = store.decide_promotion(cid, "confirm")
    mid = confirmed["memory_id"]
    assert confirmed["status"] == "confirmed" and confirmed["user_confirmed"]
    assert confirmed["decided_at"] == fixed and confirmed["reverted_at"] is None
    instant = datetime.fromisoformat(fixed)
    assert list(store.active_memories(at=instant - timedelta(microseconds=1)))[0]["id"] == previous
    current, = store.active_memories(at=instant)
    assert current["id"] == mid and current["supersedes_id"] == previous and current["user_confirmed"]
    assert current["confidence"] == 0.8 and current["source"] == proposed["source"]
    assert current["visibility"] == "private"
    assert not list(store.active_memories(at=instant, visibilities={"public", "trusted"}))
    assert store.memories()[0]["superseded_by_id"] == mid
    with pytest.raises(PromotionConflict):
        store.decide_promotion(cid, "reject")

    # Undo in the same millisecond, then reopen with a new connection.
    reverted = store.decide_promotion(cid, "undo")
    reopened = Store(str(tmp_path / "owner.db"))
    assert reverted == reopened.decide_promotion(cid, "undo")
    assert reopened.promotions(status="reverted") == [reverted]
    assert reverted["reverted_at"] == fixed and reverted["decided_at"] == fixed
    assert reverted["memory_id"] == mid and reverted["supersedes_id"] == previous and not reverted["user_confirmed"]
    assert reopened.memories() == list(reopened.active_memories(at=instant)) == facts
    assert reopened.archive_docs() == docs and reopened.verify_archive()
    with pytest.raises(PromotionConflict):
        reopened.decide_promotion(cid, "confirm")
    with pytest.raises(KeyError):
        reopened.update_memory_metadata(mid, valid_to=None, user_confirmed=True)
    with pytest.raises(ValueError):
        reopened.add_memory("invalid", supersedes_id=mid)
    saved = reopened._db.execute("SELECT * FROM memory_metadata WHERE memory_id=?", (mid,)).fetchone()
    assert saved["valid_from"] < saved["valid_to"] <= memory_store.timestamp(fixed)
    assert saved["supersedes_id"] is None and not saved["user_confirmed"]
    new = reopened.add_memory("수요일", supersedes_id=previous)
    assert [f["id"] for f in reopened.active_memories(at=instant)] == [new]


def test_undo_never_revives_expired_predecessor_or_an_unrelated_fact(archive):
    store, summary = archive
    expired = store.add_memory("old", valid_to="2001-01-01")
    facts = store.memories()
    for target in (None, expired):
        cid = store.propose_promotion(summary["id"], "new", confidence=0, supersedes_id=target)["id"]
        store.decide_promotion(cid, "confirm")
        assert [m["text"] for m in store.active_memories()] == ["new"]
        store.decide_promotion(cid, "undo")
        assert store.memories() == facts and not list(store.active_memories())


def test_undo_chain_in_reverse_order_and_recheck_pending_replacement(archive):
    store, summary = archive
    original = store.add_memory("original")

    def propose(text, target):
        return store.propose_promotion(summary["id"], text, confidence=0.5, supersedes_id=target)["id"]

    first = propose("first", original)
    first_mid = store.decide_promotion(first, "confirm")["memory_id"]
    second = propose("second", first_mid)
    waiting = propose("waiting", first_mid)
    second_mid = store.decide_promotion(second, "confirm")["memory_id"]
    with pytest.raises(PromotionConflict):
        store.decide_promotion(first, "undo")
    with pytest.raises(PromotionConflict):
        store.decide_promotion(waiting, "confirm")
    assert [m["id"] for m in store.active_memories()] == [second_mid]
    store.decide_promotion(second, "undo")
    assert [m["id"] for m in store.active_memories()] == [first_mid]
    store.decide_promotion(first, "undo")
    with pytest.raises(PromotionConflict):
        store.decide_promotion(waiting, "confirm")
    assert store.promotions(status="pending")[0]["id"] == waiting
    assert [m["id"] for m in store.active_memories()] == [original]


def test_concurrent_proposals_and_decisions_are_idempotent(archive, tmp_path):
    first, summary = archive
    stores = [first, Store(str(tmp_path / "owner.db"))]
    previous = first.add_memory("original")

    def propose(store):
        return store.propose_promotion(summary["id"], "new", confidence=0.8, supersedes_id=previous)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(propose, stores)
        assert a == b and first.promotions() == [a]
        cid = a["id"]
        x, y = pool.map(lambda s: s.decide_promotion(cid, "confirm"), stores)
        assert x == y == propose(first)
        assert [m["id"] for m in first.memories()] == [previous, x["memory_id"]]
        x, y = pool.map(lambda s: s.decide_promotion(cid, "undo"), stores)
        assert x == y and x["status"] == "reverted"
        assert [m["id"] for m in first.memories()] == [previous]


def test_failed_decision_rolls_back_both_state_and_memory(archive):
    store, summary = archive
    cid = store.propose_promotion(summary["id"], "new", confidence=0.8)["id"]
    for action in ("confirm", "undo"):
        before = store.promotions(), store.memories(), list(store.active_memories())
        store._db.execute("CREATE TRIGGER fail_decision BEFORE UPDATE ON memory_promotions "
                          "BEGIN SELECT RAISE(ABORT, 'write failed'); END")
        with pytest.raises(sqlite3.IntegrityError):
            store.decide_promotion(cid, action)
        assert not store._db.in_transaction
        assert before == (store.promotions(), store.memories(), list(store.active_memories()))
        store._db.execute("DROP TRIGGER fail_decision")
        store.decide_promotion(cid, action)


def test_competing_confirm_and_reject_cannot_leave_an_orphan_fact(archive, tmp_path):
    store, summary = archive
    other = Store(str(tmp_path / "owner.db"))
    old = store.add_memory("old")
    cid = store.propose_promotion(summary["id"], "new", confidence=0.7, supersedes_id=old)["id"]

    def decide(connection, action):
        try:
            return connection.decide_promotion(cid, action)
        except PromotionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = pool.map(decide, (store, other), ("confirm", "reject"))
        winner, = (r for r in results if r)
    assert store.promotions() == [winner]
    if winner["status"] == "confirmed":
        assert [m["id"] for m in other.memories()] == [old, winner["memory_id"]]
        assert [m["id"] for m in other.active_memories()] == [winner["memory_id"]]
    else:
        assert winner["status"] == "rejected"
        assert [m["id"] for m in other.memories()] == [old]


def test_reject_invalid_inputs_and_non_summary_evidence(archive):
    store, summary = archive
    for params in ({"text": ""}, {"text": " "}, {"text": "x" * 2001}, {"confidence": True}, {"confidence": -1},
                   {"confidence": 1.01}, {"confidence": float("nan")}, {"supersedes_id": ""}):
        with pytest.raises(ValueError):
            store.propose_promotion(summary["id"], **({"text": "new", "confidence": 1} | params))
    with pytest.raises(ValueError):
        store.propose_promotion(summary["source_ids"][0], "new", confidence=0.7)
    with pytest.raises(KeyError):
        store.propose_promotion("unknown", "new", confidence=0.7)
    with pytest.raises(KeyError):
        store.propose_promotion(summary["id"], "new", confidence=0.7, supersedes_id="missing")
    with pytest.raises(KeyError):
        store.decide_promotion("missing", "confirm")
    with pytest.raises(ValueError):
        store.decide_promotion("unknown", "auto")
    with pytest.raises(ValueError):
        store.promotions(status="invalid")
    assert store.promotions() == store.memories() == []


def test_missing_evidence_blocks_only_confirmation_and_preserves_decision_history(archive):
    store, summary = archive
    first = store.propose_promotion(summary["id"], "first", confidence=0.5)["id"]
    second = store.propose_promotion(summary["id"], "second", confidence=0.5)["id"]
    store.decide_promotion(first, "confirm")
    # Simulate a partial restore in an isolated test database.
    with store._db:
        store._db.execute("DROP TRIGGER summary_no_delete")
        store._db.execute("DELETE FROM archive_summaries WHERE doc_id=?", (summary["id"],))
    assert not store.verify_archive()
    with pytest.raises(PromotionConflict):
        store.decide_promotion(second, "confirm")
    for cid, action in ((first, "undo"), (second, "reject")):
        result = store.decide_promotion(cid, action)
        assert result["source_ids"] == summary["source_ids"]
    assert not store.memories()


def test_predecessor_validity_and_direct_replacement_are_checked_again(archive):
    store, summary = archive
    previous = store.add_memory("old")
    cid = store.propose_promotion(summary["id"], "new", confidence=0.5, supersedes_id=previous)["id"]
    store.update_memory_metadata(previous, valid_from="2999-01-01")
    with pytest.raises(PromotionConflict):
        store.decide_promotion(cid, "confirm")
    store.update_memory_metadata(previous, valid_from=None)
    successor = store.add_memory("other", supersedes_id=previous)
    with pytest.raises(PromotionConflict):
        store.decide_promotion(cid, "confirm")
    assert store.promotions(status="pending")[0]["id"] == cid
    assert [m["id"] for m in store.active_memories()] == [successor]


def test_ordinary_agent_memory_writes_cannot_bypass_owner_review(archive):
    store, summary = archive
    cid = store.propose_promotion(summary["id"], "  화요일 회의 ", confidence=0.8)["id"]

    def check_blocked():
        before = store.memories()
        with pytest.raises(ValueError, match="Review this candidate in the wiki"):
            store.add_memory("\t화요일 회의\n", "public", source="agent")
        assert before == store.memories() and not store._db.in_transaction

    check_blocked()
    store.decide_promotion(cid, "reject")
    check_blocked()
    second = store.propose_promotion(summary["id"], "화요일 회의", confidence=0.8)["id"]
    store.decide_promotion(second, "confirm")
    check_blocked()
    store.decide_promotion(second, "undo")
    check_blocked()
    other = store.add_memory("different", source="agent")
    direct = store.add_memory("화요일 회의", source="owner")
    assert [m["id"] for m in store.memories()] == [other, direct]
