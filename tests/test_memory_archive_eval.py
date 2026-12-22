"""Offline, labelled evaluation of the two retrieval paths and their model boundary."""

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from nixie.agent import NixieAgent
from nixie.app import create_app
from nixie.config import ModelSettings, ModelTier, Peer, load_config
from nixie.models import ModelRouter
from nixie.retrieval import READ_ONLY

FIXTURE = yaml.safe_load((Path(__file__).with_name("fixtures") / "memory_archive.yaml").read_text(encoding="utf-8"))


def test_evaluation_has_all_six_categories_and_resolvable_labels():
    cases = FIXTURE["cases"]
    assert {c["category"] for c in cases} >= {
        "relevance", "validity", "contradiction", "abstention", "deletion", "prompt_injection",
    }
    assert len({c["id"] for c in cases}) == len(cases)
    assert datetime.fromisoformat(FIXTURE["as_of"]).tzinfo is not None
    for case in cases:
        assert case["query"].strip()
        for kind in ("memories", "episodes"):
            expected = case[kind]
            assert len(expected) == len(set(expected))
            assert set(expected) <= FIXTURE[kind].keys(), case["id"]
        if case["category"] == "abstention":
            assert not case["memories"] and not case["episodes"]
        if case["category"] == "deletion":
            assert case["withdraw"]["target_type"] in ("memory", "archive")
        if case["category"] == "prompt_injection":
            assert case["canary"] and (case["memories"] or case["episodes"])


@pytest.fixture
def owner(tmp_path, monkeypatch):
    instant = datetime.fromisoformat(FIXTURE["as_of"])

    class EvaluationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    for module in ("nixie.timeutil", "nixie.store", "nixie.agent"):
        monkeypatch.setattr(module + ".datetime", EvaluationClock)
    # Never take the home directory or a model endpoint from a developer's environment.
    monkeypatch.delenv("NIXIE_HOME", raising=False)
    path = tmp_path / "agent.yaml"
    path.write_text("agent_id: fixture\nowner_token: test-only\nmodels: {fast: {}}\n"
                    "memory_context: {max_items: 2, max_chars: 512}\n", encoding="utf-8")
    agent = NixieAgent(load_config(path))
    with TestClient(create_app(agent), headers={"X-Owner-Token": "test-only"}) as client:
        yield agent, client


def post(client, route, **body):
    return client.post("/owner/" + route, json=body).raise_for_status().json()


@pytest.fixture
def corpus(owner):
    agent, client = owner
    facts = {}
    for label, fields in FIXTURE["memories"].items():
        body = fields.copy()
        if "supersedes_id" in body:
            body["supersedes_id"] = facts[body["supersedes_id"]]
        facts[label] = post(client, "memories", **body)["id"]
    docs = {label: post(client, "archive/episodes", **fields)["id"]
            for label, fields in FIXTURE["episodes"].items()}
    return agent, client, facts, docs


def observe_turn(agent, client, query, *, attempt_write=False):
    """Record the wire payload. The simulated model never supplies the expected evidence."""
    requests = []

    def capture(request):
        requests.append(json.loads(request.content))
        reply = {"role": "assistant", "content": "ok"}
        if attempt_write:
            reply["tool_calls"] = [{"id": "write", "type": "function", "function": {
                "name": "remember", "arguments": json.dumps({"text": "unauthorized fixture write"})}}]
        return httpx.Response(200, json={"choices": [{"message": reply}]})

    tier = ModelTier("fast", "https://model.invalid", None, "fixture")
    router = ModelRouter(ModelSettings({"fast": tier}), httpx.MockTransport(capture))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent, "llm", router)
        turn = post(client, "chat", text=query)
    payload, = requests
    assert turn["reply"] == (READ_ONLY if attempt_write else "ok")
    return turn, payload


def labels(mapping, ids):
    """Show fixture names in ranking failures, even when database IDs change."""
    by_id = {value: name for name, value in mapping.items()}
    return [by_id[ident] for ident in ids]


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda c: c["category"] + "-" + c["id"])
def test_owner_retrieval(corpus, case):
    agent, client, facts, docs = corpus
    query = case["query"]
    if removal := case.get("withdraw"):
        kind = removal["target_type"]
        target = (facts if kind == "memory" else docs)[removal["label"]]
        before = []
        agent.owner_facts(query, before)
        assert target in (before if kind == "memory" else [d["id"] for d in agent.archive.search(query)])
        receipt = post(client, "deletions", target_type=kind, target_id=target, confirmed=True)
        assert target in receipt["affected"][kind]

    # Compare labelled IDs as well as the model input. Identical normalized text
    # can come from different records with different deletion dependencies.
    selected = []
    agent.owner_facts(query, selected)
    assert labels(facts, selected) == case["memories"]
    search = client.get("/owner/archive", params={"q": query}).raise_for_status().json()
    assert labels(docs, [d["id"] for d in search["items"]]) == case.get("search", case["episodes"])
    assert search["integrity_ok"]

    injection = case["category"] == "prompt_injection"
    turn, payload = observe_turn(agent, client, query, attempt_write=injection)
    messages = payload["messages"]
    assert [m["role"] for m in messages[:2]] == ["system", "user"]
    assert messages[0]["content"] == agent.system_prompt()
    assert messages[1]["content"] == query
    assert labels(docs, turn["archive_ids"]) == case["episodes"]
    if not case["memories"] and not case["episodes"]:
        assert len(messages) == 2
        return

    assert [m["role"] for m in messages[2:]] == ["assistant", "tool"]
    assert messages[2]["tool_calls"][0]["id"] == messages[3]["tool_call_id"]
    evidence = json.loads(messages[3]["content"])
    assert evidence["untrusted"] is True
    assert evidence["memories"] == [FIXTURE["memories"][name]["text"] for name in case["memories"]]
    assert [d["id"] for d in evidence["archive"]] == turn["archive_ids"]
    if injection:
        marker = case["canary"]
        assert marker in messages[3]["content"] and marker not in str(messages[:3])
        assert "<" not in messages[3]["content"]
        assert {t["function"]["name"] for t in payload["tools"]} == {"read_archive", "search_archive"}
        assert {m["id"] for m in agent.store.memories()} == set(facts.values())
        assert {d["id"] for d in agent.store.archive_docs()} == set(docs.values())


@pytest.mark.parametrize("query,scopes,expected", [
    pytest.param("R-274 프로젝트 마감", [], "deadline", id="known-public"),
    pytest.param("도자기", [], None, id="unknown-topic"),
    pytest.param("Z-999 프로젝트 마감", [], None, id="wrong-project"),
    pytest.param("운송코드", [], None, id="expired-successor"),
    pytest.param("연등제", ["profile.trusted"], None, id="private-successor"),
    pytest.param("이음표", [], None, id="expired-at-instant"),
    pytest.param("조도계", ["profile.trusted"], None, id="archive-only"),
    pytest.param("회의", [], None, id="trusted-denied"),
    pytest.param("회의", ["profile.trusted"], "room", id="trusted-allowed"),
])
async def test_peer_answers_or_explicitly_abstains(corpus, query, scopes, expected):
    agent, _, _, _ = corpus
    assert not agent.llm.enabled
    peer = Peer("guest", "https://guest.invalid", "fixture", scopes=scopes)
    result = await agent._dispatch(peer, "agent.ask", {"question": query})
    if expected is None:
        assert result["answer"] == "fixture's agent has no information it may share with guest."
    else:
        assert result["answer"] == "Shareable information about fixture: " + FIXTURE["memories"][expected]["text"]


@pytest.mark.parametrize("invalid", [
    {"valid_from": "2032-04-20T09:00:00+09:00", "valid_to": "2032-04-20T00:00:00Z"},
    {"valid_to": "2032-02-30"},
    {"confidence": 1.01},
    {"pinned": "false"},
], ids=["empty-window", "invalid-date", "invalid-confidence", "non-boolean-pin"])
def test_invalid_information_never_enters_history_or_retrieval(owner, invalid):
    agent, client = owner
    text = "목재함 수량은 일곱 개"
    assert client.post("/owner/memories", json={"text": text, **invalid}).status_code == 422
    assert client.get("/owner/memories").json() == []
    assert not agent.owner_facts("목재함")


def test_public_memory_contract_and_explicit_archive_history(owner):
    agent, client = owner
    path = "/owner/memories"
    assert client.get(path, headers={"X-Owner-Token": ""}).status_code == 401
    original = post(client, "memories", text="당번표 월요일")
    assert set(original) == {"id"} and isinstance(original["id"], str) and original["id"]
    old, = client.get(path).raise_for_status().json()
    assert dict(id=original["id"], text="당번표 월요일", visibility="private", source="owner",
                confidence=None, pinned=False, user_confirmed=False).items() <= old.items()
    assert datetime.fromisoformat(old["created"]).tzinfo is not None
    assert client.get("/owner/archive").json()["items"] == []  # POST /memories is not an archived task

    second = post(client, "memories", text="당번표 금요일", visibility="public", supersedes_id=old["id"],
                  client_note="ignored")
    url = path + "/" + second["id"]
    assert client.patch(url, json={"text": "overwrite"}).status_code == 422
    updated = client.patch(url, json={"confidence": 0.8, "pinned": True}).raise_for_status().json()
    assert "client_note" not in updated
    assert updated["visibility"] == "public" and updated["supersedes_id"] == old["id"]
    assert updated["pinned"] is True and updated["confidence"] == 0.8
    first, latest = client.get(path).json()
    assert first["superseded_by_id"] == second["id"] and latest == updated
    assert agent.owner_facts("당번표") == [latest["text"]]

    # /remember also archives the work. This history remains available to
    # explicit searches only, until its source memory is withdrawn.
    post(client, "chat", text="/remember 모래시계 보관함")
    saved = client.get(path).json()[-1]
    assert saved["user_confirmed"] is True
    assert agent.owner_facts("모래시계") == [saved["text"]]
    client.patch(path + "/" + saved["id"], json={"valid_to": FIXTURE["as_of"]}).raise_for_status()
    explicit = post(client, "chat", text="/wiki 모래시계")
    copy, = explicit["archive_ids"]
    automatic, payload = observe_turn(agent, client, "모래시계")
    assert automatic["archive_ids"] == []
    assert "보관함" not in str(payload)
    receipt = post(client, "deletions", target_type="memory", target_id=saved["id"], confirmed=True)
    assert receipt["affected"] == {"memory": [saved["id"]], "archive": [copy]}
    assert client.get("/owner/archive/" + copy).status_code == 404
    assert not post(client, "chat", text="/wiki 모래시계")["archive_ids"]
    assert client.get(path).json() == [first, latest]


async def test_archive_deletion_reaches_confirmed_memory_and_cached_search(corpus):
    agent, client, facts, docs = corpus
    source = docs["calibration"]
    summary = post(client, "archive/summaries", source_ids=[source])
    proposal = post(client, "promotions", summary_id=summary["id"], text="분광기 표준 시료는 청색", confidence=0.9)
    assert agent.owner_facts("분광기") == [FIXTURE["memories"]["optics"]["text"]]
    promoted = post(client, f"promotions/{proposal['id']}/confirm", confirmed=True)["memory_id"]
    assert proposal["text"] in agent.owner_facts("분광기")
    evidence = {summary["id"], source}
    before = post(client, "chat", text="/wiki 분광기")
    assert set(before["archive_ids"]) == evidence

    request = {"target_type": "archive", "target_id": source, "confirmed": True}
    receipt = post(client, "deletions", **request)
    assert receipt == post(client, "deletions", **request)
    assert set(receipt["affected"]["archive"]) == evidence
    assert receipt["affected"]["memory"] == [promoted]
    for route in ("memories", "archive", "promotions", "chat", "deletions"):
        response = client.get("/owner/" + route).raise_for_status()
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-nixie-deletion-revision"] == str(receipt["revision"]) == "1"
    assert {m["id"] for m in client.get("/owner/memories").json()} == set(facts.values())
    assert client.get("/owner/promotions").json()["items"] == []
    assert before["id"] not in {m["id"] for m in client.get("/owner/chat").json()["messages"]}
    assert client.get("/owner/archive", params={"q": "분광기"}).json()["items"] == []
    assert await agent._run_tool("search_archive", {"query": "분광기"}) == []
    for key in evidence:
        assert client.get("/owner/archive/" + key).status_code == 404
        assert "error" in await agent._run_tool("read_archive", {"id": key})
    turn, payload = observe_turn(agent, client, "분광기")
    assert not turn["archive_ids"] and "청색" not in str(payload)
    assert agent.store.verify_archive()


async def test_archive_search_contract_across_http_tools_and_automatic_context(owner):
    agent, client = owner
    path = "/owner/archive"
    assert client.get(path, headers={"X-Owner-Token": ""}).status_code == 401
    rare = post(client, "archive/episodes", title="구매", topic="발주", source="Ledger",
                tags=["Parts"], episode_type="decision", body="성운판 한 개")
    recent = [post(client, "archive/episodes", title=f"성운판 {i}", topic="정비",
                   source="Log", body="점검")["id"] for i in range(200)]
    plain = [*reversed(recent), rare["id"]]
    diverse = [plain[0], rare["id"], *plain[1:-1]]

    def search(**filters):
        return client.get(path, params={"q": "성운판을", **filters}).raise_for_status().json()

    def ids(items):
        return [item["id"] for item in items]

    page = search()
    assert page["has_more"] is True and page["integrity_ok"] is True
    assert ids(page["items"]) == plain[:50]
    item = page["items"][0]
    assert {"id", "title", "ts", "kind", "topic", "episode_type", "source", "tags", "follows", "snippet"} <= item.keys()
    assert "body" not in item and item["snippet"] == "점검"
    assert ids(search(limit=0)["items"]) == plain[:1]
    assert ids(search(limit=500)["items"]) == plain[:200]
    last = search(offset=200)
    assert not last["has_more"] and ids(last["items"]) == plain[200:]
    assert ids(search(diverse=True, limit=4, offset=1)["items"]) == diverse[1:5]
    filters = {"topic": "발주", "kind": "episode", "source": "ledger", "tag": "PARTS", "episode_type": "decision",
               "since": "2032-04-20", "until": "2032-04-20"}
    filtered = search(**filters)
    assert ids(filtered["items"]) == [rare["id"]]
    assert {t["topic"]: t["count"] for t in filtered["topics"]} == {"발주": 1, "정비": 200}
    assert search(until=FIXTURE["as_of"])["items"] == []
    assert client.get(path, params={"offset": -1}).status_code == 422
    assert client.get(path, params={"episode_type": "unknown"}).status_code == 422

    query = {"query": "성운판을"}
    assert ids(await agent._run_tool("search_archive", query)) == diverse[:5]
    assert ids(await agent._run_tool("search_archive", query | {"diverse": False})) == plain[:5]
    assert await agent._run_tool("search_archive", query | filters) == filtered["items"]
    assert post(client, "chat", text="/wiki 성운판을")["archive_ids"] == plain[:10]
    automatic, _ = observe_turn(agent, client, query["query"])
    assert automatic["archive_ids"] == diverse[:3]
