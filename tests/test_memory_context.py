"""Exercise selection at the prompt boundary, without an external model."""

import asyncio
import json

import pytest

from nixie.agent import NixieAgent
from nixie.config import Fact, MemoryBudget, Peer, load_config
from nixie.memory_context import render_facts, select_facts
from nixie.store import Store


class Capture:
    enabled = True

    def __init__(self):
        self.prompts = {}

    async def chat(self, messages, **kwargs):
        await asyncio.sleep(0)
        context = [m["content"] for m in messages if m["role"] == "tool"]
        self.prompts[messages[1]["content"]] = context[0] if context else ""
        return {"content": "OK"}


@pytest.fixture
def agent(tmp_path):
    path = tmp_path / "agent.yaml"
    path.write_text("agent_id: demo\nmemory_context: {max_chars: 128, max_items: 2}\n")
    return NixieAgent(load_config(path), llm=Capture())


async def test_owner_relevance_and_priority_are_per_request(agent):
    s = agent.store
    s.add_memory("회의는 오전", pinned=True)
    s.add_memory("회의 자료는 미리 공유", user_confirmed=True)
    s.add_memory("회의 자료 보관", confidence=1)
    s.add_memory("커피는 디카페인", pinned=True, user_confirmed=True)
    s.add_memory("회의 장소 옛날", valid_to="2001-01-01", pinned=True)
    s.add_memory("회의 장소 미래", valid_from="2099-01-01", pinned=True)
    agent.cfg.facts = [Fact("점심은 한식")]
    questions = ["회의를 준비해 줘", "Coffee? 커피 추천해줘", "영화 추천해줘", "lunch?"]
    await asyncio.gather(*(agent.owner_chat(q) for q in questions))
    meeting, coffee, movies, lunch = [agent.llm.prompts[q] for q in questions]
    assert "회의는 오전" in meeting and "회의 자료는 미리 공유" in meeting
    assert all(t not in meeting for t in ("옛날", "미래", "보관", "디카페인", "한식"))
    assert "디카페인" in coffee and "회의는 오전" not in coffee
    assert not movies and "한식" in lunch
    assert "회의는 오전" not in agent.system_prompt("회의")


async def test_replaced_memory_cannot_return_via_automatic_archive(agent):
    await agent.owner_chat("/remember 점심 메뉴는 비빔밥")
    old, = agent.store.memories()
    assert old["source"] == "owner" and old["user_confirmed"]
    doc = agent.store.archive_docs()[0]
    agent.archive.note(doc["id"], "점심 후속 메모")
    agent.store.add_memory("점심 메뉴는 국수", supersedes_id=old["id"])
    await agent.owner_chat("점심 메뉴 알려줘")
    sent = agent.llm.prompts["점심 메뉴 알려줘"]
    assert "비빔밥" not in sent and "국수" in sent and "후속 메모" not in sent
    assert "비빔밥" in await agent.owner_chat("/wiki 점심")
    agent.cfg.memory_context = MemoryBudget(max_chars=0)
    await agent.owner_chat("점심 메뉴")
    assert "비빔밥" not in agent.llm.prompts["점심 메뉴"] and "국수" not in agent.llm.prompts["점심 메뉴"]


async def test_tool_cannot_claim_owner_confirmation(agent):
    await agent._run_tool("remember", {"text": "회의 시간", "pinned": True, "user_confirmed": True, "source": "owner"})
    row, = agent.store.memories()
    assert row["source"] == "agent" and not row["user_confirmed"] and not row["pinned"]


async def test_peer_visibility_precedes_selection_even_with_private_successor(agent):
    s = agent.store
    old = s.add_memory("Atlas legacy", "public", pinned=True)
    s.add_memory("Atlas confidential", "private", supersedes_id=old, pinned=True, user_confirmed=True)
    s.add_memory("Atlas private", "private", pinned=True)
    s.add_memory("Atlas trusted", "trusted", user_confirmed=True)
    s.add_memory("Atlas public", "public")
    s.add_memory("unrelated", "public", pinned=True)
    agent.cfg.facts = [Fact("Atlas static private"), Fact("unrelated profile", "public")]
    agent.cfg.memory_context = MemoryBudget(max_items=1)
    peer = Peer("guest", "http://guest", "token")
    for scopes, expected in (([], "Atlas public"), (["profile.trusted"], "Atlas trusted")):
        peer.scopes = scopes
        await agent._dispatch(peer, "agent.ask", {"question": "Atlas?"})
        assert json.loads(agent.llm.prompts["Atlas?"])["memories"] == [expected]
    agent.llm.enabled = False
    data = await agent._dispatch(peer, "agent.ask", {"question": "Atlas?"})
    assert "Atlas trusted" in data["answer"] and "legacy" not in data["answer"]


def test_exact_json_cost_skips_oversize_duplicate_and_escaped_text():
    s = Store(":memory:")
    s.add_memory("atlas " + "a" * 9000, pinned=True)
    s.add_memory("atlas " + '"' * 10, pinned=True)
    s.add_memory("atlas   short", confidence=0.9)
    s.add_memory("ATLAS short", confidence=0.1)
    s.add_memory("atlas new", confidence=0.2)
    expected = ["atlas short", "atlas new"]
    size = len(json.dumps(expected, separators=(",", ":")))
    assert select_facts(s, [], "Atlas", MemoryBudget(size)) == expected
    assert select_facts(s, [], "Atlas", MemoryBudget(size - 1)) == expected[:1]
    assert select_facts(s, [], " ", MemoryBudget()) == []
    assert select_facts(s, [], "Atlas", MemoryBudget(max_items=0)) == []


def test_large_history_and_duplicate_config_do_not_grow_prompt(agent):
    db = agent.store._db
    with db:
        db.executemany("INSERT INTO memories VALUES (?, ?, 'private', '2020-01-01T00:00:00Z')",
                       ((str(i), f"Atlas item {i}") for i in range(2000)))
    agent.store.add_memory("Atlas 기준", user_confirmed=True)
    data = select_facts(agent.store, ["Atlas 기준"] * 50, "Atlas", agent.cfg.memory_context)
    assert len(data) == 2 and data[0] == "Atlas 기준" and data.count("Atlas 기준") == 1
    assert len(render_facts(data)) <= 128
    assert data == select_facts(agent.store, [], "Atlas", agent.cfg.memory_context)


@pytest.mark.parametrize("kwargs", [{"max_chars": -1}, {"max_chars": 8193}, {"max_items": 33}, {"max_items": True}])
def test_hard_limits(kwargs):
    with pytest.raises(ValueError):
        MemoryBudget(**kwargs)


@pytest.mark.parametrize("code", ["Atlas", "A", "R-120"])
def test_project_identifier_beats_shared_topics(code):
    store = Store(":memory:")
    store.add_memory("Zephyr 프로젝트 마감은 금요일", pinned=True, user_confirmed=True)
    target = f"{code} 마감은 수요일"
    store.add_memory(target)
    assert select_facts(store, [], f"{code} 프로젝트 마감", MemoryBudget()) == [target]
