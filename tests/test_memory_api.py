from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from nixie.agent import NixieAgent
from nixie.app import create_app
from nixie.config import load_config

PATH = "/owner/memories"
OWNER = {"X-Owner-Token": "test-owner"}


@pytest.fixture
def client(tmp_path):
    config = tmp_path / "agent.yaml"
    config.write_text("agent_id: demo\nowner_token: test-owner\ntimezone: Asia/Singapore\n", encoding="utf-8")
    with TestClient(create_app(NixieAgent(load_config(config)))) as c:
        yield c


def test_only_owner_can_read_create_and_confirm(client):
    assert client.get(PATH).status_code == 401
    assert client.post(PATH, json={"text": "note"}).status_code == 401
    assert client.patch(f"{PATH}/unknown", json={"user_confirmed": True}).status_code == 401
    assert client.get(PATH, headers=OWNER).json() == []


def test_old_requests_and_new_revision_metadata(client):
    client.headers.update(OWNER)
    first = client.post(PATH, json={"text": "old"}).json()
    assert set(first) == {"id"}
    old, = client.get(PATH).json()
    assert old["id"] == first["id"] and old["text"] == "old" and old["visibility"] == "private"
    assert old["created"] and not old["pinned"] and not old["user_confirmed"]

    metadata = {"source": "calendar", "confidence": 0.8, "pinned": True, "user_confirmed": True,
                "supersedes_id": first["id"]}
    new = client.post(PATH, json={"text": "new", "visibility": "trusted", **metadata,
                                  "valid_from": "2031-02-03T09:00", "valid_to": "2031-02-04T10:00+09:00"}).json()
    old, current = client.get(PATH).json()
    assert old["superseded_by_id"] == current["id"] == new["id"]
    assert current["visibility"] == "trusted" and metadata.items() <= current.items()
    for key, day in (("valid_from", 3), ("valid_to", 4)):
        assert datetime.fromisoformat(current[key]) == datetime(2031, 2, day, 1, tzinfo=timezone.utc)

    patch = {"confidence": None, "valid_to": None, "pinned": False}
    result = client.patch(f"{PATH}/{new['id']}", json=patch)
    assert result.json() == {**current, **patch} == client.get(PATH).json()[1]


def test_invalid_metadata_is_rejected_without_writes(client):
    client.headers.update(OWNER)
    mid = client.post(PATH, json={"text": "old", "visibility": "public"}).json()["id"]
    assert client.patch(f"{PATH}/unknown", json={"pinned": True}).status_code == 404
    before = client.get(PATH).json()
    for invalid in ({"pinned": "false"}, {"confidence": True}, {"confidence": -0.01}, {"confidence": 1.1},
                    {"source": " "}, {"valid_from": "no date"}, {"valid_to": 123},
                    {"valid_from": "2031-02-05", "valid_to": "2031-02-04"}):
        assert client.post(PATH, json={"text": "bad", **invalid}).status_code == 422
        assert client.patch(f"{PATH}/{mid}", json=invalid).status_code == 422
    assert client.post(PATH, json={"text": "bad", "supersedes_id": "unknown"}).status_code == 422
    assert client.post(PATH, json={"text": "   ", "supersedes_id": mid}).status_code == 422
    assert client.post(PATH, json={"text": "bad", "visibility": "other"}).status_code == 422
    for invalid in ({}, {"supersedes_id": mid}, {"text": "other"}, {"visibility": "private"}):
        assert client.patch(f"{PATH}/{mid}", json=invalid).status_code == 422
    assert client.get(PATH).json() == before
