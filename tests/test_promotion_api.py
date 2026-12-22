"""Only the owner can convert a proposed archive fact into an active memory."""

import pytest
from fastapi.testclient import TestClient

from nixie.agent import NixieAgent
from nixie.app import create_app
from nixie.config import load_config

PATH = "/owner/promotions"
AUTH = {"X-Owner-Token": "demo-token"}


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "agent.yaml"
    path.write_text("agent_id: demo\nowner_token: demo-token\n")
    agent = NixieAgent(load_config(path))
    source = agent.archive.add("episode", "점검 결정", "운영팀", "금요일로 변경")
    doc = agent.archive.add_summary([source["id"]], "금요일", model="test", model_version="1")
    proposal = {"summary_id": doc["id"], "confidence": 0.95, "text": "정기점검 금요일"}
    return agent, TestClient(create_app(agent)), proposal


def test_owner_auth_and_strict_confirmation(setup):
    agent, c, proposal = setup
    assert c.get(PATH).status_code == 401
    assert c.post(PATH, json=proposal).status_code == 401
    for action in ("confirm", "reject", "undo"):
        assert c.post(f"{PATH}/test/{action}", json={"confirmed": True}).status_code == 401
    c.headers.update(AUTH)
    assert c.get(PATH, params={"status": "missing"}).status_code == 422
    assert c.post(PATH, json=proposal | {"summary_id": "missing"}).status_code == 404
    assert c.post(PATH, json=proposal | {"supersedes_id": "unknown"}).status_code == 404
    for extra in ({"confidence": True}, {"confidence": -0.1}, {"confidence": 1.01}, {"text": " "},
                  {"text": "x" * 2001}, {"user_confirmed": True}, {"status": "confirmed"},
                  {"source": "fake"}, {"memory_id": "fake"}, {"source_ids": ["fake"]}):
        assert c.post(PATH, json=proposal | extra).status_code == 422
    assert not agent.store.promotions()
    candidate = c.post(PATH, json=proposal).json()
    assert candidate["status"] == "pending" and not candidate["user_confirmed"]
    assert candidate["source"] == "archive:" + proposal["summary_id"]
    assert candidate["source_ids"] == agent.archive.get(proposal["summary_id"])["source_ids"]
    assert c.get(PATH, params={"summary_id": proposal["summary_id"], "status": "pending"}).json()["items"] == [candidate]
    assert c.get(PATH, params={"summary_id": "other"}).json()["items"] == []
    path = PATH + "/" + candidate["id"]
    for body in (None, {}, {"confirmed": False}, {"confirmed": 1}, {"confirmed": "true"},
                 {"confirmed": True, "text": "different"}):
        assert c.post(path + "/confirm", json=body).status_code == 422
    assert c.post(path + "/undo").status_code == 409
    assert c.post(path + "/reject").json()["status"] == "rejected"
    assert c.post(path + "/confirm", json={"confirmed": True}).status_code == 409
    assert c.get("/owner/memories").json() == [] and not list(agent.store.active_memories())
    assert agent.store.verify_archive()


async def test_owner_fact_context_changes_only_on_confirmation_and_reverts(setup):
    agent, c, proposal = setup
    c.headers.update(AUTH)
    old = agent.store.add_memory("정기점검 월요일", pinned=True, user_confirmed=True)
    previous = agent.store.memories()
    docs = agent.store.archive_docs()
    candidate = c.post(PATH, json=proposal | {"supersedes_id": old}).json()
    path = PATH + "/" + candidate["id"]
    assert "정기점검 월요일" in agent.system_prompt("정기점검")
    assert "정기점검 금요일" not in agent.system_prompt("정기점검")
    assert "error" in await agent._run_tool("remember", {"text": proposal["text"]})
    assert agent.store.memories() == previous
    for _ in range(2):
        confirmed = c.post(path + "/confirm", json={"confirmed": True}).json()
        assert confirmed["user_confirmed"] and confirmed["status"] == "confirmed"
    assert len(agent.store.memories()) == 2
    fact, = agent.store.active_memories()
    assert fact["id"] == confirmed["memory_id"] and fact["supersedes_id"] == old
    assert fact["promotion_summary_id"] == proposal["summary_id"]
    assert fact["visibility"] == "private" and fact["user_confirmed"]
    assert fact["source"] == candidate["source"] and fact["confidence"] == 0.95
    assert "정기점검 금요일" in agent.system_prompt("정기점검")
    assert "정기점검 월요일" not in agent.system_prompt("정기점검")
    assert c.post(path + "/reject").status_code == 409
    for _ in range(2):
        undone = c.post(path + "/undo").json()
        assert undone["status"] == "reverted" and not undone["user_confirmed"]
        assert undone["supersedes_id"] == old and undone["memory_id"] == fact["id"]
    assert c.post(path + "/confirm", json={"confirmed": True}).status_code == 409
    assert "error" in await agent._run_tool("remember", {"text": proposal["text"]})
    assert c.get("/owner/memories").json() == previous
    assert "정기점검 월요일" in agent.system_prompt("정기점검")
    assert "정기점검 금요일" not in agent.system_prompt("정기점검")
    assert agent.store.archive_docs() == docs and agent.store.verify_archive()


def test_newer_replacement_blocks_undo_and_damaged_evidence_blocks_confirmation(setup):
    agent, c, proposal = setup
    c.headers.update(AUTH)
    candidate = c.post(PATH, json=proposal).json()
    path = PATH + "/" + candidate["id"]
    confirmed = c.post(path + "/confirm", json={"confirmed": True}).json()
    later = agent.store.add_memory("이후 변경", supersedes_id=confirmed["memory_id"])
    assert c.post(path + "/undo").status_code == 409
    assert [f["id"] for f in agent.store.active_memories()] == [later]
    other = c.post(PATH, json=proposal | {"text": "다른 후보"}).json()
    other_path = PATH + "/" + other["id"]
    with agent.store._db as db:
        db.execute("DROP TRIGGER summary_no_update")
        db.execute("UPDATE archive_summaries SET model_version='changed'")
    assert c.post(other_path + "/confirm", json={"confirmed": True}).status_code == 409
    assert c.post(other_path + "/reject").json()["status"] == "rejected"
    assert [f["id"] for f in agent.store.active_memories()] == [later]
