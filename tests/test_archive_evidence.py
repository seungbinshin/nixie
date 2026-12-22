"""Archive references are owner-turn metadata, independent of the model's prose."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from nixie.agent import NixieAgent
from nixie.app import create_app
from nixie.config import Peer, load_config


class Capture:
    enabled = True

    def __init__(self):
        self.calls = {}
        self.messages = {}

    async def chat(self, messages, *, kind, step=0, **kwargs):
        question = messages[1]["content"]
        self.messages[kind, question] = messages.copy()
        if kind == "owner_chat" and not step and question in self.calls:
            return {"tool_calls": [
                {"id": str(i), "function": {"name": name, "arguments": json.dumps(args)}}
                for i, (name, args) in enumerate(self.calls[question])
            ]}
        return {"content": "확인했습니다."}


@pytest.fixture
def agent(tmp_path):
    path = tmp_path / "agent.yaml"
    path.write_text("agent_id: demo\nowner_token: demo-token\n")
    return NixieAgent(load_config(path), llm=Capture())


def test_owner_chat_records_context_and_successful_tools_in_order(agent):
    a = agent.archive
    first = a.add("task", "alpha", "개발", "자동 검색")["id"]
    second = a.add("task", "beta", "운영", "배포", ["launch"], episode_type="incident", source="console")["id"]
    third = a.add("task", "gamma", "기획", "상세 내용")["id"]
    a.add("task", "beta", "운영", "다른 출처", ["launch"], episode_type="incident", source="other")
    filters = {"query": "", "topic": "운영", "kind": "task", "tag": "launch", "source": "console",
               "episode_type": "incident", "since": "2000-01-01", "until": "2099-12-31", "diverse": False}
    schema = next(t["function"] for t in agent.TOOLS if t["function"]["name"] == "search_archive")
    assert set(filters) <= schema["parameters"]["properties"].keys()
    agent.llm.calls["alpha"] = [
        ("search_archive", filters), ("read_archive", {"id": second}),
        ("read_archive", {"id": "invented"}), ("read_archive", {"id": third}),
        ("read_archive", {"id": first}), ("search_archive", {"query": "", "until": "invalid"}),
        ("remember", {"text": "메모"}),
    ]
    client = TestClient(create_app(agent), headers={"X-Owner-Token": "demo-token"})
    result = client.post("/owner/chat", json={"text": "alpha"}).json()
    assert result["reply"] == "확인했습니다."
    assert result["archive_ids"] == [first, second, third]
    messages = agent.llm.messages["owner_chat", "alpha"]
    assert first not in messages[0]["content"] and second not in messages[0]["content"]
    context, *responses = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    assert [h["id"] for h in context["archive"]] == [first]
    assert context["untrusted"] and all(r["untrusted"] for r in responses)
    tools = [r["result"] for r in responses]
    assert [d["id"] for d in tools[0]] == [second]
    assert "error" in tools[2] and "error" in tools[5]
    assert tools[3]["body"] == "상세 내용" and "error" in tools[6]
    assert not agent.store.memories()  # A mixed batch cannot turn a lookup into a write.
    owner, reply = client.get("/owner/chat").json()["messages"]
    assert reply["id"] == result["id"]
    assert reply["data"] == {"reply_to": owner["id"], "archive_ids": [first, second, third]}


async def test_concurrent_turns_keep_separate_evidence_and_peer_prompts(agent, monkeypatch):
    ids = {q: agent.archive.add("task", q, "기획", "내부용")["id"] for q in ("orchid", "cactus")}
    barrier = asyncio.Barrier(2)
    capture = agent.llm.chat

    async def overlap(*args, **kwargs):
        if kwargs["kind"] == "owner_chat":
            await asyncio.wait_for(barrier.wait(), timeout=5)
        return await capture(*args, **kwargs)

    monkeypatch.setattr(agent.llm, "chat", overlap)
    turns = await asyncio.gather(*(agent.owner_chat_turn(q) for q in ids))
    history = {m["id"]: m for m in agent.store.chat_history()}
    for q, turn in zip(ids, turns):
        assert turn["archive_ids"] == [ids[q]] == history[turn["id"]]["data"]["archive_ids"]
    peer = Peer("guest", "http://guest", "token")
    data = await agent._dispatch(peer, "agent.ask", {"question": "orchid"})
    prompt = agent.llm.messages["peer_answer", "orchid"][0]["content"]
    assert "archive_ids" not in data and ids["orchid"] not in prompt and "내부용" not in prompt


async def test_remember_appears_only_on_explicit_wiki_lookup(agent):
    saved = await agent.owner_chat_turn("/remember 점심 메뉴")
    doc, = agent.store.archive_docs()
    assert (doc["episode_type"], doc["source"]) == ("observation", "remember")
    assert saved["archive_ids"] == []
    assert (await agent.owner_chat_turn("점심"))["archive_ids"] == []
    assert (await agent.owner_chat_turn("/wiki 점심"))["archive_ids"] == [doc["id"]]
    assert (await agent.owner_chat_turn("/wiki no-match"))["archive_ids"] == []


async def test_failed_archive_lookup_preserves_reply(agent, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(agent.archive, "search", unavailable)
    agent.llm.calls["alpha"] = [("search_archive", {"query": "beta"})]
    result = await agent.owner_chat_turn("alpha")
    assert result["reply"] == "확인했습니다." and not result["archive_ids"]
    assert "error" in json.loads(agent.llm.messages["owner_chat", "alpha"][-1]["content"])["result"]


async def test_agent_diversifies_automatic_and_tool_results_by_default(agent):
    rare = agent.archive.add("task", "atlas", "일정", "검토", source="schedule_meeting")["id"]
    for i in range(6):
        agent.archive.add("task", f"atlas {i}", "승인", "검토", source="leave.request")
    assert (await agent.owner_chat_turn("?"))["archive_ids"] == []
    auto = await agent.owner_chat_turn("atlas")
    tool = await agent._run_tool("search_archive", {"query": "atlas"})
    plain = await agent._run_tool("search_archive", {"query": "atlas", "diverse": False})
    assert rare in auto["archive_ids"] and rare in {d["id"] for d in tool}
    assert rare not in {d["id"] for d in plain}
    assert plain == agent.archive.search("atlas", 5)


async def test_results_after_last_model_step_are_not_evidence(agent, monkeypatch):
    docs = [agent.archive.add("task", f"업무 {i}", "일정", "검토")["id"] for i in range(6)]

    async def keep_reading(messages, *, step, **kwargs):
        call = {"name": "read_archive", "arguments": json.dumps({"id": docs[step]})}
        return {"tool_calls": [{"id": str(step), "function": call}]}

    monkeypatch.setattr(agent.llm, "chat", keep_reading)
    turn = await agent.owner_chat_turn("no-match")
    assert turn["archive_ids"] == docs[:-1]


async def test_tasks_decisions_and_meeting_outcomes_use_stable_sources(agent):
    task = await agent.owner_chat_turn("/do leave.request kind=annual")
    await agent.decide(json.loads(task["reply"])["approval_id"], False)
    proposal = {"proposal_id": "m1", "title": "주간 회의", "start": "2026-10-12T00:00:00Z", "end": "2026-10-12T01:00:00Z"}
    agent.store.add_approval("outbound_proposal", "private-peer", proposal)
    agent._finalize_outbound("m1", "declined")
    agent._archive_decision({"kind": "inbound_proposal", "peer": "private-peer", "payload": proposal},
                            False, {"status": "declined"})
    assert [(d["kind"], d["episode_type"], d["source"]) for d in reversed(agent.store.archive_docs())] == [
        ("task", "task", "leave.request"), ("approval", "decision", "leave.request"),
        ("meeting", "outcome", "schedule_meeting"), ("meeting", "decision", "schedule_meeting"),
    ]
