"""Work archive compatibility, search ranking, calendar boundaries and the owner API."""

import hashlib
import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from nixie.agent import NixieAgent
from nixie.app import create_app
from nixie.archive import WorkArchive
from nixie.config import load_config
from nixie.store import Store


@pytest.fixture
def wiki(tmp_path):
    return WorkArchive(Store(":memory:"), tmp_path, "Alice")


def test_existing_ranking_particles_and_exact_filters(wiki):
    title = wiki.add("task", "회의실 예약", "일정", "목요일", ["OPS"])
    meta = wiki.add("approval", "승인", "일정", "금요일", ["회의실", "ops"], source="Calendar")
    body = wiki.add("task", "내용", "일정", "회의실")
    latest = wiki.add("task", "최근", "기타", "회의실", ["remember"])
    assert [r["id"] for r in wiki.search("회의실을")] == [d["id"] for d in (title, meta, latest, body)]
    assert [r["id"] for r in wiki.search("", 2, "일정")] == [body["id"], meta["id"]]
    assert [r["id"] for r in wiki.search("회의실", exclude_tag="remember")] == [d["id"] for d in (title, meta, body)]
    match, = wiki.search("회의실을", topic="일정", kind="approval", episode_type="decision", tag="OPS", source="calendar")
    assert match["id"] == meta["id"] and match["source"] == "Calendar"
    assert not wiki.search("", tag="OP")
    assert not wiki.search("", source="Cal")
    assert not wiki.search("", topic="기타", tag="ops")


def test_period_includes_both_kst_dates_and_uses_offsets(wiki, monkeypatch):
    times = iter(["2026-11-30T14:59:59.999Z", "2026-11-30T15:00:00.000Z",
                  "2026-12-01T14:59:59.999Z", "2026-12-01T15:00:00.000Z"])
    monkeypatch.setattr("nixie.archive.now_iso", lambda: next(times))
    for n in range(4):
        wiki.add("episode", str(n), "기간", "월말")
    assert [d["title"] for d in wiki.search("", since="2026-12-01", until="2026-12-01")] == ["2", "1"]
    assert [d["title"] for d in wiki.search("", since="2026-12-01T00:00:00+09:00",
                                         until="2026-12-01T14:59:59.999Z")] == ["1"]
    assert [d["title"] for d in wiki.search("", since="2026-12-01T00:00:00.0001")] == ["3", "2"]
    assert [d["title"] for d in wiki.search("", until="2026-11-30")] == ["0"]


@pytest.mark.parametrize("topic,source", [("B", "two"), ("A", "two"), ("B", "one")])
def test_diversity_backfills_remaining_matches_with_stable_pages(wiki, topic, source):
    rare = wiki.add("episode", "복구", topic, "과거", source=source)
    for i in range(8):
        wiki.add("episode", "복구", "A", str(i), source="ONE" if i % 2 else "one")
    plain = wiki.search("복구")
    assert plain[-1]["id"] == rare["id"]
    ranked = wiki.search("복구", diverse=True)
    assert ranked == [plain[0], plain[-1], *plain[1:-1]]
    assert [d for offset in range(0, 12, 3) for d in wiki.search("복구", 3, diverse=True, offset=offset)] == ranked


@pytest.mark.parametrize("n_topics,n_sources", [(4, 9), (9, 4)])
def test_diverse_pages_keep_rank_when_topics_and_sources_overlap(wiki, n_topics, n_sources):
    for i in range(48):
        wiki.add("episode", "점검" if i % 3 else "기록", f"topic-{i % n_topics}", "점검",
                 source=f"source-{i % n_sources}")
    remaining = wiki.search("점검", limit=100)
    expected = []
    while remaining:
        # Reference ranking: fewest combined appearances, then original score and recency.
        def repeats(doc):
            return sum(prev[key] == doc[key] for prev in expected for key in ("topic", "source"))
        best = min(remaining, key=repeats)
        expected.append(best)
        remaining.remove(best)
    assert len(expected) == 48
    actual = [d for offset in range(0, 48, 7) for d in wiki.search("점검", 7, offset=offset, diverse=True)]
    assert actual == expected


def test_legacy_and_new_markdown_roundtrip_without_rewriting(wiki):
    old = {"id": "old", "ts": "2026-11-30T15:00:00.000Z", "kind": "task", "title": "기존", "body": "기록",
           "topic": "업무", "tags": ["do_task", "report.run", "task"], "refs": [], "path": "docs/old.md"}
    original = wiki.render(old, {})
    assert "episode_type:" not in original and "source:" not in original
    old["sha256"] = hashlib.sha256(original.encode()).hexdigest()
    wiki.store.add_archive(old)
    assert wiki.get("old")["source"] == "report.run"
    assert wiki.search("", source="report.run", episode_type="task")[0]["id"] == "old"
    note = wiki.note("old", "추가")
    assert (note["episode_type"], note["source"]) == ("follow_up", "report.run")
    assert wiki.store.archive_doc("old")["episode_type"] is None
    assert wiki.get("old")["backlinks"][0]["id"] == note["id"]
    with zipfile.ZipFile(io.BytesIO(wiki.zip_bytes())) as bundle:
        assert bundle.read("nixie-wiki/docs/old.md") == original.encode()
        new_file = bundle.read(f"nixie-wiki/{note['path']}")
        assert 'episode_type: "follow_up"' in new_file.decode()
        assert hashlib.sha256(new_file).hexdigest() == note["sha256"]
    assert wiki.store.verify_archive()


def test_retrieval_and_export_reach_beyond_latest_two_thousand(wiki, monkeypatch):
    old = wiki.add("episode", "배포 초기기록", "첫 주제", "근거", ["rare"], source="old")
    for n in range(2050):
        doc = {**old, "id": f"later-{n}", "path": f"docs/later-{n}.md", "tags": ["episode"],
               "title": "배포", "topic": "반복", "source": "batch"}
        doc["sha256"] = hashlib.sha256(wiki.render(doc, {}).encode()).hexdigest()
        wiki.store.add_archive(doc)
    with monkeypatch.context() as patch:
        def no_full_load(*args, **kwargs):
            raise AssertionError("search must not materialize every document")
        patch.setattr(wiki.store, "archive_docs", no_full_load)
        assert wiki.search("초기기록")[0]["id"] == old["id"]
        assert wiki.search("", tag="rare")[0]["id"] == old["id"]
        assert wiki.search("", offset=2050)[0]["id"] == old["id"]
        assert [d["id"] for d in wiki.search("배포", 2, diverse=True)] == ["later-2049", old["id"]]
        assert sum(t["count"] for t in wiki.topics()) == 2051
    exported = wiki.bundle()
    assert exported["count"] == 2051 and exported["integrity_ok"]
    assert exported["files"][0]["sha256"] == old["sha256"]


def test_owner_episode_api_filter_paging_and_validation(tmp_path):
    config = tmp_path / "agent.yaml"
    config.write_text("agent_id: demo\nowner_token: demo-token\n")
    agent = NixieAgent(load_config(config))
    client = TestClient(create_app(agent))
    path = "/owner/archive"
    data = {"topic": "운영", "title": " 점검 ", "body": "확인", "tags": [" 주간 ", "ops", "ops"],
            "episode_type": "lesson", "source": "검토"}
    assert client.post(path + "/episodes", json=data).status_code == 401
    assert client.get(path).status_code == 401
    client.headers["X-Owner-Token"] = "demo-token"
    for invalid in ({"topic": " "}, {"title": " "}, {"body": " "}, {"source": " "}, {"tags": [" "]},
                    {"tags": ["x" * 65]}, {"tags": ["x"] * 31}, {"episode_type": "???"},
                    {"id": "custom"}, {"path": "../file"}, {"ts": "2020-01-01"}):
        assert client.post(path + "/episodes", json=data | invalid).status_code == 422
    for invalid in ({"since": "2026-12-03", "until": "2026-12-02"}, {"since": "2026-02-29"},
                    {"until": "not-a-date"}, {"offset": -1}, {"episode_type": "unknown"}):
        assert client.get(path, params=invalid).status_code == 422
    assert agent.store.archive_docs() == []
    doc = client.post(path + "/episodes", json=data).json()
    assert doc["kind"] == "episode" and doc["tags"] == ["episode", "ops", "주간"]
    assert client.get(path + "/" + doc["id"]).json()["title"] == "점검"
    default = client.post(path + "/episodes", json={"topic": "기타", "title": "관찰", "body": "상태"}).json()
    assert default["source"] == "owner" and default["episode_type"] == "observation"
    params = {"q": "점검", "topic": "운영", "kind": "episode", "episode_type": "lesson", "tag": "OPS",
              "source": "검토", "diverse": True, "since": "2000-01-01", "until": "2099-12-31"}
    result = client.get(path, params=params).json()
    assert result["integrity_ok"] and not result["has_more"] and len(result["items"]) == 1
    assert result["items"][0]["id"] == doc["id"]
    pages = [client.get(path, params={"offset": n, "limit": 1}).json() for n in (0, 1)]
    assert [p["items"][0]["id"] for p in pages] == [default["id"], doc["id"]]
    assert [p["has_more"] for p in pages] == [True, False]
