"""Work archive: a wiki of what the agent did for its owner.

- The agent writes a document after work: a request with actions, an approval decision, a meeting outcome.
- Documents are read-only: no update or delete (SQLite triggers), a hash chain, files with mode 0444.
- The archive grows without edits: a document links to earlier documents of the same topic, and the owner adds
  a follow-up note as a NEW document that points to the old one.
- Files: <home>/archive/docs/<id>.md (Markdown with front matter). A bundle adds index.md and topics/*.md (hubs)
  for a local wiki folder (any Markdown viewer, for example Obsidian).
- The agent searches the archive (tool `search_archive`, command `/wiki`) and gets related documents automatically.
"""

from __future__ import annotations

import hashlib
import heapq
import io
import json
import re
import secrets
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Any, NamedTuple

from .store import SUMMARY_FIELDS, Store, validate_source_ids
from .timeutil import KST, kst, now_iso, parse, utc_iso

EPISODE_TYPES = ("task", "decision", "outcome", "follow_up", "observation", "incident", "lesson", "summary")
_DEFAULT_TYPES = {"task": "task", "approval": "decision", "meeting": "outcome", "note": "follow_up"}
_TASK_TOOLS = ("do_task", "schedule_meeting", "ask_peer", "run_shell", "remember", "browse")


def _metadata(d: dict[str, Any]) -> tuple[str, str]:
    """Infer missing fields on read only. Never change a legacy document or its Markdown."""
    kind, tags = d["kind"], d["tags"]
    episode = d.get("episode_type") or _DEFAULT_TYPES.get(kind, "observation")
    source = d.get("source")
    if not source:
        if kind in ("task", "approval"):
            tool = next((t for t in _TASK_TOOLS if t in tags), None)
            if kind == "approval" or tool == "do_task":
                source = next((t for t in tags if t != kind and t not in _TASK_TOOLS), None)
            source = source or tool or kind
            if tool == "remember" and not d.get("episode_type"):
                episode = "observation"
        elif kind == "meeting":
            source = "schedule_meeting"
        else:
            source = "owner" if kind in ("episode", "note") else kind
    return episode, source


def _bound(value: str | None, *, end: bool = False) -> str | None:
    """Dates include the whole KST day. A timestamp is an exact, exclusive upper bound."""
    if not value:
        return None
    try:
        value = value.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}.*)?", value):
            raise ValueError
        dt = parse(value)
        if end and len(value) == 10:
            dt += timedelta(days=1)
        # Stored timestamps have millisecond precision. Round both half-open bounds up.
        dt += timedelta(microseconds=-dt.microsecond % 1000)
        return utc_iso(dt, "milliseconds")
    except (ValueError, OverflowError) as exc:
        raise ValueError("Expected YYYY-MM-DD or an ISO date and time") from exc


class _Hit(NamedTuple):
    """Only rank and identity need to survive past the current batch of documents."""
    score: int
    seq: int
    doc_id: str
    topic: str
    source: str


def _diversify(hits: Iterator[_Hit], count: int) -> Iterator[_Hit]:
    """Choose less represented topics and sources first, then break ties by the original rank."""
    groups: dict[tuple[str, str], list[_Hit]] = defaultdict(list)
    for hit in hits:
        group = groups[hit.topic, hit.source]
        # No group can contribute more than count hits. Consider every group, even a rare old one.
        if len(group) < count:
            heapq.heappush(group, hit)
        else:
            heapq.heappushpop(group, hit)
    # Group by the less numerous dimension first (usually source). Picking one hit
    # then updates a single queue instead of rescanning every group for every result.
    by_source = len({s for _, s in groups}) <= len({t for t, _ in groups})
    queues: dict[str, list[tuple[int, int, int, str]]] = defaultdict(list)
    outer_uses: Counter[str] = Counter()
    inner_uses: Counter[str] = Counter()

    def offer(hit: _Hit) -> None:
        outer, inner = (hit.source, hit.topic) if by_source else (hit.topic, hit.source)
        heapq.heappush(queues[outer], (inner_uses[inner], -hit.score, -hit.seq, inner))

    for group in groups.values():
        group.sort()
        offer(group[-1])

    def priority(outer: str) -> tuple[int, int, int, str]:
        queue = queues[outer]
        # Uses only increase. Refresh stale leaders lazily when another queue used this label.
        while queue[0][0] < inner_uses[queue[0][3]]:
            _, score, seq, inner = queue[0]
            heapq.heapreplace(queue, (inner_uses[inner], score, seq, inner))
        uses, score, seq, _ = queue[0]
        return outer_uses[outer] + uses, score, seq, outer

    leaders = [priority(outer) for outer in queues]
    heapq.heapify(leaders)
    while leaders and count:
        best = leaders[0]
        outer = best[3]
        updated = priority(outer)
        if updated != best:
            heapq.heapreplace(leaders, updated)
            continue
        heapq.heappop(leaders)
        *_, inner = heapq.heappop(queues[outer])
        group = groups[inner, outer] if by_source else groups[outer, inner]
        yield group.pop()
        count -= 1
        inner_uses[inner] += 1
        outer_uses[outer] += 1
        if group:
            offer(group[-1])
        if queues[outer]:
            heapq.heappush(leaders, priority(outer))


PARTICLES = ("에서는", "으로는", "에게서", "에서", "으로", "에게", "께서", "까지", "부터", "보다", "처럼", "하고",
             "이랑", "랑", "은", "는", "이", "가", "을", "를", "에", "로", "와", "과", "의", "도", "만", "께", "요")
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_TOKEN = re.compile(r"[\w.\-]+", re.UNICODE)


def _tokens(q: str) -> list[str]:
    out: list[str] = []
    for t in _TOKEN.findall(q.lower()):
        for p in PARTICLES:
            if t.endswith(p) and len(t) - len(p) >= 2:
                t = t[: -len(p)]
                break
        if len(t) >= 2 and t not in out:
            out.append(t)
    return out


def topic_file(topic: str) -> str:
    return (_UNSAFE.sub("_", topic).strip(" .") or "기타")[:60] + ".md"


class WorkArchive:
    def __init__(self, store: Store, home: Path, owner: str):
        self.store = store
        self.dir = Path(home) / "archive" / "docs"
        self.owner = owner

    # ------------------------------------------------------------------ write
    def add(self, kind: str, title: str, topic: str, body: str, tags: list[str] | None = None,
            follows: str | None = None, *, episode_type: str | None = None, source: str | None = None,
            inputs: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
        """Archive one document. It cannot be changed later."""
        if kind == "summary" or episode_type == "summary":
            raise ValueError("Summaries require source documents and generation metadata")
        if episode_type is not None and episode_type not in EPISODE_TYPES:
            raise ValueError("Unknown episode_type")
        if source is not None and not 1 <= len(source.strip()) <= 128:
            raise ValueError("Source must contain 1 to 128 characters")
        return self._append(kind, title, topic, body, tags or [], follows, episode_type, source, inputs=inputs)

    def originals(self, source_ids: list[str]) -> list[dict[str, Any]]:
        """Load every input before running the model. Never silently omit a missing source."""
        validate_source_ids(source_ids)
        docs = []
        for doc_id in source_ids:
            doc = self.store.archive_doc(doc_id)
            if not doc:
                raise KeyError(doc_id)
            if doc["kind"] == "summary":
                raise ValueError("Select original documents, not other summaries")
            docs.append(doc)
        return docs

    def add_summary(self, source_ids: list[str], body: str, *, model: str, model_version: str,
                    title: str | None = None, topic: str | None = None) -> dict[str, Any]:
        """Append a separate document. Explicit evidence is independent of same-topic links."""
        docs = self.originals(source_ids)
        if not body.strip():
            raise ValueError("Empty summary")
        first = docs[0]
        title = (title or "").strip() or f"요약 · {first['title']}" + (f" 외 {len(docs)-1}건" if len(docs) > 1 else "")
        topic = (topic or "").strip() or first["topic"]
        # Keep the automatic retrieval exclusion for archived memory writes and their notes.
        tags = ["remember"] if any("remember" in d["tags"] for d in docs) else []
        metadata = {"source_ids": list(source_ids), "model": model, "model_version": model_version,
                    "generator_version": "1"}
        return self._append("summary", title, topic, body, tags, None, "summary", "archive",
                            metadata, {d["id"]: d["title"] for d in docs})

    def _append(self, kind: str, title: str, topic: str, body: str, tags: list[str], follows: str | None,
                episode_type: str | None, source: str | None, metadata: dict[str, Any] | None = None,
                source_titles: dict[str, str] | None = None,
                inputs: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
        ts = now_iso()
        doc_id = f"{kst(ts, '%Y%m%d-%H%M%S')}-{secrets.token_hex(8)}"
        titles = source_titles or {}
        earlier = [d for d in self.store.archive_by_topic(topic, 4 + len(titles))
                   if d["id"] != follows and d["id"] not in titles][:3]
        parent = self.store.archive_doc(follows) if follows else None
        refs = [d["id"] for d in earlier]
        titles.update({d["id"]: d["title"] for d in earlier})
        if parent:
            titles[parent["id"]] = parent["title"]
        tags = sorted({kind, *tags})
        doc = {"id": doc_id, "ts": ts, "kind": kind, "title": title.strip()[:120] or kind, "topic": topic,
               "tags": tags, "body": body.strip(), "refs": refs, "follows": follows, "path": f"docs/{doc_id}.md"}
        doc["episode_type"], doc["source"] = _metadata(
            {**doc, "episode_type": episode_type, "source": source.strip() if source else None})
        if metadata:
            doc.update(metadata)
        text = self.render(doc, titles)
        doc["sha256"] = hashlib.sha256(text.encode()).hexdigest()
        saved = self.store.add_archive(doc, inputs=inputs)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            f = self.dir / f"{doc_id}.md"
            f.write_text(text, encoding="utf-8")
            f.chmod(0o444)  # read-only copy on the user's disk
        except OSError:
            pass  # the database row is the record; the file is a copy
        return saved

    def note(self, parent_id: str, text: str) -> dict[str, Any]:
        """A follow-up note is a new document that points to the old one (the old one does not change)."""
        parent = self.store.archive_doc(parent_id)
        if not parent:
            raise KeyError(parent_id)
        text = text.strip()
        if not text:
            raise ValueError("empty note")
        return self.add("note", f"후속 메모: {parent['title']}"[:120], parent["topic"],
                        f"{text[:5000]}\n\n원래 문서: [{parent['title']}]({parent['id']}.md)",
                        [t for t in parent["tags"] if t != parent["kind"]], follows=parent_id,
                        source=_metadata(parent)[1])

    # ------------------------------------------------------------------ render
    def render(self, doc: dict[str, Any], titles: dict[str, str]) -> str:
        """The Markdown file. Same input -> same bytes (the sha256 is stored)."""
        fm = {"id": doc["id"], "title": doc["title"], "kind": doc["kind"], "topic": doc["topic"],
              "date": kst(doc["ts"], "%Y-%m-%d %H:%M KST"), "created_utc": doc["ts"], "tags": doc["tags"],
              "follows": doc.get("follows"), "related": doc["refs"], "owner": self.owner, "read_only": True}
        for field in ("episode_type", "source", *SUMMARY_FIELDS):
            if doc.get(field) is not None:
                fm[field] = doc[field]
        lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in fm.items()] + ["---", "",
                                                                                                   f"# {doc['title']}", ""]
        lines.append(f"> {fm['date']} · {doc['topic']} · 보관 문서(수정 불가)")
        lines += ["", doc["body"], ""]
        if doc.get("source_ids"):
            lines.append("## 요약 근거")
            for r in doc["source_ids"]:
                lines.append(f"- [{titles.get(r, r)}]({r}.md)")
            lines.append("")
        if doc.get("follows") or doc["refs"]:
            lines.append("## 관련 문서")
            if doc.get("follows"):
                lines.append(f"- 이어지는 원문: [{titles.get(doc['follows'], doc['follows'])}]({doc['follows']}.md)")
            for r in doc["refs"]:
                lines.append(f"- [{titles.get(r, r)}]({r}.md)")
            lines.append("")
        return "\n".join(lines)

    def file_text(self, doc: dict[str, Any]) -> str:
        current = self.store.archive_doc(doc["id"])
        if current is None:
            raise KeyError(doc["id"])
        doc = current
        titles = {}
        for r in [*doc["refs"], *doc.get("source_ids", []), *([doc["follows"]] if doc.get("follows") else [])]:
            d = self.store.archive_doc(r)
            if d:
                titles[r] = d["title"]
        return self.render(doc, titles)

    # ------------------------------------------------------------------ read
    def search(self, query: str, limit: int = 10, topic: str | None = None, *,
               exclude_tag: str | None = None, kind: str | None = None, tag: str | None = None,
               episode_type: str | None = None, source: str | None = None,
               since: str | None = None, until: str | None = None, diverse: bool = False,
               offset: int = 0, require_terms: bool = False) -> list[dict[str, Any]]:
        """Match title (3), topic/tags (2), body (1), newest first on ties. Filters intersect."""
        if offset < 0:
            raise ValueError("Offset must be non-negative")
        if episode_type and episode_type not in EPISODE_TYPES:
            raise ValueError("Unknown episode_type")
        start, end = _bound(since), _bound(until, end=True)
        if start and end and start >= end:
            raise ValueError("Start must precede the end of the search period")
        if limit <= 0:
            return []
        toks = _tokens(query or "")
        if require_terms and not toks:
            return []  # An automatic lookup must not fall back to the latest unrelated documents.
        want_tag = tag.strip().casefold() if tag else None
        want_source = source.strip().casefold() if source else None

        def filtered() -> Iterator[tuple[dict[str, Any], str]]:
            for d in self.store.iter_archive(topic=topic or None, kind=kind or None, since=start, until=end):
                if exclude_tag in d["tags"] or (want_tag and not any(t.casefold() == want_tag for t in d["tags"])):
                    continue
                episode, origin = _metadata(d)
                if (episode_type and episode_type != episode) or (want_source and want_source != origin.casefold()):
                    continue
                yield d, origin

        count = limit + offset
        if not toks and not diverse:
            return [self.summary(d) for d, _ in islice(filtered(), offset, count)]

        def matches() -> Iterator[_Hit]:
            for d, origin in filtered():
                score = 1
                if toks:
                    title = d["title"].lower()
                    meta = (d["topic"] + " " + " ".join(d["tags"])).lower()
                    body = d["body"].lower()
                    score = sum(3 * (t in title) + 2 * (t in meta) + (t in body) for t in toks)
                if score:
                    yield _Hit(score, d["seq"], d["id"], d["topic"].strip().casefold(), origin.strip().casefold())

        ranked = _diversify(matches(), count) if diverse else iter(heapq.nlargest(count, matches()))
        # Archive IDs are immutable, so we can load just the final page for snippets.
        return [self.summary(doc, toks) for hit in islice(ranked, offset, count)
                if (doc := self.store.archive_doc(hit.doc_id)) is not None]

    @staticmethod
    def summary(d: dict[str, Any], toks: list[str] | None = None) -> dict[str, Any]:
        body = d["body"]
        lowered = body.lower()
        pos = min((at for t in (toks or []) if (at := lowered.find(t)) >= 0), default=0)
        episode, source = _metadata(d)
        snippet = re.sub(r"\s+", " ", body[max(0, pos - 40): pos + 160]).strip()
        return {"id": d["id"], "ts": d["ts"], "kind": d["kind"], "title": d["title"], "topic": d["topic"],
                "episode_type": episode, "source": source,
                **{k: d[k] for k in SUMMARY_FIELDS if k in d},
                "tags": d["tags"], "follows": d.get("follows"), "snippet": snippet}

    def get(self, doc_id: str) -> dict[str, Any] | None:
        d = self.store.archive_doc(doc_id)
        if not d:
            return None
        episode, source = _metadata(d)
        backlinks = self.store.archive_backlinks(doc_id)
        refs = [{"id": r, "title": (self.store.archive_doc(r) or {}).get("title", r)} for r in d["refs"]]
        if "source_ids" in d:
            d["sources"] = [{"id": r, "title": (self.store.archive_doc(r) or {}).get("title", r)}
                            for r in d["source_ids"]]
        follows = None
        if d.get("follows"):
            p = self.store.archive_doc(d["follows"])
            follows = {"id": d["follows"], "title": p["title"] if p else d["follows"]}
        return {**d, "episode_type": episode, "source": source, "refs": refs, "follows": follows,
                "backlinks": backlinks, "read_only": True}

    def topics(self) -> list[dict[str, Any]]:
        return self.store.archive_topics()

    # ------------------------------------------------------------------ local wiki folder
    def bundle(self) -> dict[str, Any]:
        """All files of the local wiki: docs (read-only) + hubs (index.md, topics/*.md; rebuilt each time)."""
        revision = self.store.deletion_revision()
        seq = self.store.archive_sequence()
        docs = list(reversed(self.store.archive_docs()))  # oldest first
        titles = {d["id"]: d["title"] for d in docs}
        files = []
        for d in docs:
            text = self.render(d, titles)
            files.append({"path": d["path"], "content": text, "sha256": hashlib.sha256(text.encode()).hexdigest(),
                          "read_only": True})
        by_topic: dict[str, list[dict[str, Any]]] = {}
        for d in docs:
            by_topic.setdefault(d["topic"], []).append(d)
        for topic, items in by_topic.items():
            lines = [f"# {topic}", "", "[← 업무 위키](../index.md)", ""]
            for d in items:
                pre = "  - ↳ " if d.get("follows") else "- "
                lines.append(f"{pre}{kst(d['ts'], '%Y-%m-%d %H:%M')} [{d['title']}](../{d['path']})")
            files.append(self._hub(f"topics/{topic_file(topic)}", "\n".join(lines) + "\n"))
        now = datetime.now(timezone.utc).astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
        idx = [f"# {self.owner}님의 업무 위키", "",
               "에이전트가 수행한 업무를 자동으로 보관한 문서입니다. 보관 문서는 수정할 수 없습니다.",
               "내용을 보충하려면 웹 화면에서 '후속 메모'를 추가하십시오(새 문서로 보관됩니다).", "",
               f"마지막 동기화: {now} · 문서 {len(docs)}개", "", "## 주제", ""]
        for t in sorted(by_topic, key=lambda k: by_topic[k][-1]["ts"], reverse=True):
            idx.append(f"- [{t}](topics/{topic_file(t).replace(' ', '%20')}) ({len(by_topic[t])})")
        idx += ["", "## 최근 문서", ""]
        for d in list(reversed(docs))[:30]:
            idx.append(f"- {kst(d['ts'], '%Y-%m-%d %H:%M')} [{d['title']}]({d['path']}) · {d['topic']}")
        files.append(self._hub("index.md", "\n".join(idx) + "\n"))
        return {"seq": seq, "deletion_revision": revision, "count": len(docs), "files": files,
                "integrity_ok": self.store.verify_archive()}

    @staticmethod
    def _hub(path: str, text: str) -> dict[str, Any]:
        return {"path": path, "content": text, "sha256": hashlib.sha256(text.encode()).hexdigest(), "read_only": False}

    def zip_bytes(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in self.bundle()["files"]:
                info = zipfile.ZipInfo(f"nixie-wiki/{f['path']}", date_time=(2026, 1, 1, 0, 0, 0))
                info.external_attr = (0o444 if f["read_only"] else 0o644) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, f["content"])
        return buf.getvalue()
