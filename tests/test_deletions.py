"""Deletion requests withdraw content from use without editing the archive or its evidence."""

import asyncio
import io
import sqlite3
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from nixie.agent import NixieAgent
from nixie.app import create_app
from nixie.config import Peer, load_config
from nixie.memory_context import select_facts
from nixie.store import Store

AUTH = {"X-Owner-Token": "owner-test"}
PATH = "/owner/deletions"


@pytest.fixture
def agent(tmp_path):
    config = tmp_path / "agent.yaml"
    config.write_text("agent_id: demo\nowner_token: owner-test\n")
    return NixieAgent(load_config(config))


@pytest.fixture
def owner(agent):
    with TestClient(create_app(agent), headers=AUTH) as client:
        yield client


def request(client, kind, key):
    response = client.post(PATH, json={"target_type": kind, "target_id": key, "confirmed": True})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def test_only_the_owner_can_explicitly_request_or_list_deletions(agent):
    mid = agent.store.add_memory("private text")
    body = {"target_type": "memory", "target_id": mid, "confirmed": True}
    with TestClient(create_app(agent)) as c:
        assert c.post(PATH, json=body).status_code == c.get(PATH).status_code == 401
        c.headers.update(AUTH)
        for patch in ({"confirmed": False}, {"confirmed": 1}, {"confirmed": "true"}, {"target_type": "chat"},
                      {"target_id": " "}, {"target_id": ""}, {"reason": "do not log me"}, {"affected": {}}):
            assert c.post(PATH, json=body | patch).status_code == 422
        assert c.post(PATH, json={"target_type": "memory", "target_id": mid}).status_code == 422
        for patch in ({"target_id": "unknown"}, {"target_type": "archive"}):
            assert c.post(PATH, json=body | patch).status_code == 404
        assert c.get(PATH).json() == {"revision": 0, "items": [], "has_more": False}
        assert agent.store.audit_log() == []
        assert [m["id"] for m in agent.store.memories()] == [mid]


def test_deleted_memory_stays_out_of_mine_and_peers_context_after_reopening(agent, owner):
    store = agent.store
    mid = store.add_memory("Atlas SECRET", "public", pinned=True, user_confirmed=True)
    keep = store.add_memory("Atlas unrelated")
    assert select_facts(store, [], "Atlas", agent.cfg.memory_context)[0] == "Atlas SECRET"
    receipt = request(owner, "memory", mid)
    assert receipt["requested_at"].endswith("Z")
    assert receipt["revision"] == 1 and receipt["affected"] == {"archive": [], "memory": [mid]}
    assert request(owner, "memory", mid) == receipt
    assert owner.patch(f"/owner/memories/{mid}", json={"pinned": True}).status_code == 404
    assert owner.post("/owner/memories", json={"text": "new", "supersedes_id": mid}).status_code == 422
    assert [m["id"] for m in owner.get("/owner/memories").json()] == [keep]
    again = NixieAgent(agent.cfg)
    assert [m["id"] for m in again.store.active_memories()] == [keep]
    assert select_facts(again.store, [], "Atlas", again.cfg.memory_context) == ["Atlas unrelated"]
    peer = Peer("guest", "http://guest", "token")
    result = asyncio.run(again._dispatch(peer, "agent.ask", {"question": "Atlas?"}))
    assert "SECRET" not in result["answer"]
    audit, = owner.get("/owner/audit").json()
    assert audit["direction"] == "owner" and audit["intent"] == "memory.delete"
    assert audit["payload"]["target_id"] == mid and audit["payload"]["revision"] == 1
    assert "SECRET" not in str((audit, receipt, owner.get(PATH).json()))
    event, = again.store.changes_since(0)
    assert (event["topic"], event["ref"]) == ("deletion", "1")


def test_replacement_boundaries_survive_deletion_of_either_end(agent, owner):
    store = agent.store
    a = store.add_memory("Monday", "public")
    b = store.add_memory("Tuesday", supersedes_id=a)
    request(owner, "memory", b)
    assert list(store.active_memories()) == []  # no implicit undo, including for peers
    first = store.add_memory("June")
    last = store.add_memory("July", supersedes_id=first)
    request(owner, "memory", first)
    assert store.update_memory_metadata(last, pinned=True)["pinned"]
    assert [m["id"] for m in store.active_memories()] == [last]


def test_deletion_is_atomic_idempotent_and_replayable_across_writers(agent, owner):
    s = agent.store
    mid = s.add_memory("private")
    other = Store(agent.cfg.db_path)
    s._db.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT,'fail'); END")
    with pytest.raises(sqlite3.IntegrityError):
        s.request_deletion("memory", mid)
    assert not s._db.in_transaction and other.deletion_revision() == 0
    assert len(other.memories()) == 1 and other.changes_since(0) == []
    s._db.execute("DROP TRIGGER fail_audit")
    barrier = threading.Barrier(2)

    def remove(store):
        barrier.wait(timeout=5)
        return store.request_deletion("memory", mid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, retry = pool.map(remove, (s, other))
    assert first == retry and len(s.audit_log()) == 1
    doc = agent.archive.add("episode", "Red", "team", "internal")
    second = request(owner, "archive", doc["id"])
    assert second["revision"] == 2
    assert owner.get(PATH, params={"limit": 1}).json() == {"revision": 2, "items": [first], "has_more": True}
    assert owner.get(f"{PATH}?after=1").json() == {"revision": 2, "items": [second], "has_more": False}
    assert owner.get(f"{PATH}?after=2").json()["items"] == []
    assert owner.get(f"{PATH}?after=-1").status_code == 422
    assert [row["ref"] for row in other.changes_since(0) if row["topic"] == "deletion"] == ["1", "2"]
    for path in ("/owner/memories", "/owner/archive", "/owner/archive/bundle", "/owner/promotions", "/owner/chat"):
        r = owner.get(path)
        assert r.headers["X-Nixie-Deletion-Revision"] == "2" and r.headers["cache-control"] == "no-store"


def test_archive_withdrawal_propagates_but_preserves_raw_bytes_and_unrelated_links(agent, owner):
    a, s = agent.archive, agent.store
    source = a.add("episode", "HIDDEN TITLE", "shared", "HIDDEN body")
    neighbor = a.add("episode", "Keep", "shared", "visible")
    other = a.add("episode", "Other", "other", "independent")
    note = a.note(source["id"], "HIDDEN note")
    summary = a.add_summary([source["id"], other["id"]], "HIDDEN derived", model="test", model_version="1")
    follow = a.note(summary["id"], "HIDDEN follow")
    nested = a.add_summary([follow["id"]], "HIDDEN nested", model="test", model_version="1")
    group = [source, note, summary, follow, nested]
    before = [(a.dir / (d["id"] + ".md")).read_bytes() for d in group]
    hashes = [tuple(r) for r in s._db.execute("SELECT id, prev_hash, hash FROM archive ORDER BY seq")]
    old_seq = a.bundle()["seq"]
    receipt = request(owner, "archive", source["id"])
    assert set(receipt["affected"]["archive"]) == {d["id"] for d in group}
    assert [m["id"] for m in s.archive_docs(10)] == [other["id"], neighbor["id"]]
    assert [m["id"] for m in s.archive_by_topic("shared")] == [neighbor["id"]]
    assert s.archive_backlinks(source["id"]) == s.archive_backlinks(other["id"]) == []
    assert a.get(neighbor["id"])["refs"] == [] and s.archive_doc(neighbor["id"])["refs"] == []
    for doc in group:
        key = doc["id"]
        assert s.archive_doc(key) is None and a.get(key) is None
        assert owner.get("/owner/archive/" + key).status_code == 404
        assert owner.post(f"/owner/archive/{key}/notes", json={"text": "more"}).status_code == 404
        assert owner.post("/owner/archive/summaries", json={"source_ids": [key]}).status_code == 404
        assert "error" in asyncio.run(agent._run_tool("read_archive", {"id": key}))
    assert not a.search("HIDDEN", diverse=True)
    assert not asyncio.run(agent._run_tool("search_archive", {"query": "HIDDEN"}))
    assert not asyncio.run(agent.owner_chat_turn("/wiki HIDDEN"))["archive_ids"]
    for query in ("", "?q=HIDDEN", "?diverse=true&limit=1&offset=1", "?kind=summary", "?topic=shared"):
        result = owner.get("/owner/archive" + query).json()
        assert "HIDDEN" not in str(result) and result["integrity_ok"]
        assert {t["topic"]: t["count"] for t in result["topics"]} == {"other": 1, "shared": 1}
    bundle = a.bundle()
    assert bundle["deletion_revision"] == 1 and bundle["seq"] >= old_seq and bundle["count"] == 2
    assert "HIDDEN" not in str(bundle) and all(d["id"] not in str(bundle) for d in group)
    with zipfile.ZipFile(io.BytesIO(owner.get("/owner/archive/export.zip").content)) as z:
        contents = b"".join(z.read(path) for path in z.namelist())
        assert b"HIDDEN" not in contents and b"visible" in contents
        assert all(d["id"].encode() not in contents for d in group)
    assert hashes == [tuple(r) for r in s._db.execute("SELECT id, prev_hash, hash FROM archive ORDER BY seq")]
    assert before == [(a.dir / (d["id"] + ".md")).read_bytes() for d in group]
    later = a.add("episode", "Last", "shared", "new")
    assert later["refs"] == [neighbor["id"]] and Store(agent.cfg.db_path).verify_archive()
    # A suppressed record is still part of the verified chain.
    with s._db:
        s._db.execute("DROP TRIGGER archive_no_update")
        s._db.execute("UPDATE archive SET body='corrupt' WHERE id=?", (source["id"],))
    assert not s.verify_archive()


def test_deleting_evidence_also_hides_candidates_and_promoted_facts(agent, owner):
    a, s = agent.archive, agent.store
    doc = a.add("episode", "Plan", "work", "internal")
    summary = a.add_summary([doc["id"]], "draft", model="test", model_version="1")

    def propose(text):
        return s.propose_promotion(summary["id"], text, confidence=1)["id"]

    pending, accepted = propose("secret one"), propose("secret two")
    mid = s.decide_promotion(accepted, "confirm")["memory_id"]
    result = request(owner, "archive", doc["id"])
    assert result["affected"]["memory"] == [mid]
    assert s.promotions() == s.memories() == list(s.active_memories()) == []
    assert not owner.get("/owner/promotions?status=pending").json()["items"]
    assert owner.post("/owner/promotions", json={"summary_id": summary["id"], "text": "x",
                                                  "confidence": 1}).status_code == 404
    for cid in (pending, accepted):
        for action in ("confirm", "reject", "undo"):
            assert owner.post(f"/owner/promotions/{cid}/{action}", json={"confirmed": True}).status_code == 404
    assert s._db.execute("SELECT count(*) FROM memory_promotions").fetchone()[0] == 2
    assert s.verify_archive()


def test_deleting_a_promoted_memory_does_not_delete_its_sources(agent, owner):
    a, s = agent.archive, agent.store
    doc = a.add("episode", "Plan", "work", "source")
    summary = a.add_summary([doc["id"]], "draft", model="test", model_version="1")
    cid = s.propose_promotion(summary["id"], "sensitive fact", confidence=1)["id"]
    mid = s.decide_promotion(cid, "confirm")["memory_id"]
    request(owner, "memory", mid)
    assert a.get(summary["id"])["body"] == "draft" and a.get(doc["id"])["body"] == "source"
    assert not s.promotions()
    with pytest.raises(KeyError):
        s.decide_promotion(cid, "confirm")


def test_old_and_new_remember_copies_do_not_resurface_via_wiki_or_chat(agent, owner):
    a, s = agent.archive, agent.store
    saved = owner.post("/owner/chat", json={"text": "/remember Atlas SECRET"}).json()
    mid = s.memories()[0]["id"]
    copy = s.archive_docs()[0]
    # An older disk may only have the generated step result with the actual memory ID.
    legacy = a.add("task", "메모: Atlas SECRET", "메모와 사실",
                   "1. 메모 저장: Atlas SECRET → " + str({"id": mid}), ["remember"])
    summary = a.add_summary([copy["id"]], "SECRET", model="test", model_version="1")
    visible = a.add("episode", "Atlas", "other", "other")
    search = owner.post("/owner/chat", json={"text": "/wiki Atlas"}).json()
    assert copy["id"] in search["archive_ids"] and saved["reply"].startswith("saved")
    result = request(owner, "memory", mid)
    assert set(result["affected"]["archive"]) == {d["id"] for d in (copy, legacy, summary)}
    assert [d["id"] for d in a.search("Atlas")] == [visible["id"]]
    history = owner.get("/owner/chat").json()["messages"]
    assert "SECRET" not in str(history) and copy["id"] not in str(history)
    assert "SECRET" not in str(a.bundle()) and not s.promotions()


def test_stale_export_objects_and_cached_links_cannot_bypass_visibility(agent, owner):
    a = agent.archive
    original = a.add("episode", "Withdraw me", "topic", "details")
    neighbor = a.add("episode", "Keep me", "topic", "more details")
    assert original["id"] in a.file_text(neighbor)
    request(owner, "archive", original["id"])
    with pytest.raises(KeyError):
        a.file_text(original)
    assert original["id"] not in a.file_text(neighbor)


def test_summary_and_follow_up_writes_recheck_sources_under_writer_lock(agent, owner, monkeypatch):
    a, s = agent.archive, agent.store
    other = Store(agent.cfg.db_path)
    append = s.add_archive

    for kind in ("summary", "note"):
        doc = a.add("episode", "Original", "topic", "unchanged")

        def remove_then_append(*args, key=doc["id"], **kwargs):
            other.request_deletion("archive", key)
            return append(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(s, "add_archive", remove_then_append)
            with pytest.raises((KeyError, ValueError)):
                if kind == "summary":
                    a.add_summary([doc["id"]], "late", model="test", model_version="1")
                else:
                    a.note(doc["id"], "late")
        assert not s.archive_docs() and s.verify_archive()
    assert s._db.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 2


def test_confirm_racing_with_deletion_always_finishes_without_a_visible_fact(agent):
    a, s = agent.archive, agent.store
    other = Store(agent.cfg.db_path)
    doc = a.add("episode", "original", "topic", "evidence")
    summary = a.add_summary([doc["id"]], "derived", model="test", model_version="1")
    cid = s.propose_promotion(summary["id"], "new fact", confidence=1)["id"]
    barrier = threading.Barrier(2)

    def decide():
        barrier.wait(timeout=5)
        try:
            return s.decide_promotion(cid, "confirm")["memory_id"]
        except KeyError:
            return None

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(decide)
        barrier.wait(timeout=5)
        withdrawn = other.request_deletion("archive", doc["id"])
        mid = result.result(timeout=5)
    assert withdrawn["affected"]["memory"] == ([mid] if mid else [])
    assert not s.promotions() and not s.memories() and not other.archive_docs()
    assert s.verify_archive()


def test_visible_page_is_filled_before_ranking_and_pagination(agent):
    a = agent.archive
    live = a.add("episode", "Atlas", "live", "older visible item")
    second = a.add("episode", "Atlas", "live", "second visible item")
    parent = a.add("episode", "Atlas", "retired", "newest")
    for i in range(70):
        a.note(parent["id"], f"Atlas {i}")
    agent.store.request_deletion("archive", parent["id"])
    for diverse in (False, True):
        assert [d["id"] for d in a.search("Atlas", 2, diverse=diverse)] == [second["id"], live["id"]]
        assert a.search("", 1, offset=1, diverse=diverse)[0]["id"] == live["id"]
    assert len(agent.store.archive_docs()) == 2 and agent.store.verify_archive()


def test_automatic_remember_cannot_replay_a_deleted_fact_but_owner_can_enter_it_again(agent, owner):
    s = agent.store
    key = s.add_memory("Atlas decision")
    request(owner, "memory", key)
    assert "error" in asyncio.run(agent._run_tool("remember", {"text": "  Atlas decision\n"}))
    assert not s.memories()
    newly_entered = owner.post("/owner/memories", json={"text": "Atlas decision"}).json()
    assert newly_entered["id"] != key and len(s.memories()) == 1


def test_json_budget_includes_escaped_role_tokens(agent):
    from nixie.config import MemoryBudget
    agent.store.add_memory("Atlas <tag>", pinned=True)
    agent.store.add_memory("Atlas fine")
    assert select_facts(agent.store, [], "Atlas", MemoryBudget(max_chars=18)) == ["Atlas fine"]
