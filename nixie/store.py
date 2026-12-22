"""SQLite persistence on the user's disk.

Tables: owner memory, booked events, approvals, agent-to-agent transcript (append-only, hash chain), audit log,
owner<->agent chat, room read markers, notification inbox, and a change feed.

All timestamps are UTC ISO 8601 with "Z" (see timeutil.py).
The change feed (`changes`) is read by the gateway to push real-time updates without waking the agent.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import deletions, memory_store
from . import promotions as promotion_store
from .timeutil import now_iso, utc_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY, text TEXT, visibility TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, title TEXT, start TEXT, end TEXT, with_peer TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, kind TEXT, peer TEXT, payload TEXT, status TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS transcript (id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT, ts TEXT, speaker TEXT,
  peer TEXT, intent TEXT, text TEXT, data TEXT, prev_hash TEXT, hash TEXT);
CREATE TRIGGER IF NOT EXISTS transcript_no_update BEFORE UPDATE ON transcript BEGIN SELECT RAISE(ABORT, 'transcript is append-only'); END;
CREATE TRIGGER IF NOT EXISTS transcript_no_delete BEFORE DELETE ON transcript BEGIN SELECT RAISE(ABORT, 'transcript is append-only'); END;
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, direction TEXT, peer TEXT, intent TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, role TEXT, text TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS room_reads (peer TEXT PRIMARY KEY, last_line_id INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS notifications (id TEXT PRIMARY KEY, ts TEXT, kind TEXT, title TEXT, body TEXT,
  source TEXT, source_url TEXT, ref_type TEXT, ref_id TEXT, read_at TEXT, dedupe_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS changes (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, topic TEXT, ref TEXT);
CREATE TABLE IF NOT EXISTS archive (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, ts TEXT, kind TEXT,
  title TEXT, topic TEXT, tags TEXT, body TEXT, refs TEXT, follows TEXT, path TEXT, sha256 TEXT, prev_hash TEXT, hash TEXT,
  episode_type TEXT, source TEXT);
CREATE TRIGGER IF NOT EXISTS archive_no_update BEFORE UPDATE ON archive BEGIN SELECT RAISE(ABORT, 'archive is read-only'); END;
CREATE TRIGGER IF NOT EXISTS archive_no_delete BEFORE DELETE ON archive BEGIN SELECT RAISE(ABORT, 'archive is read-only'); END;
CREATE TABLE IF NOT EXISTS archive_summaries (
  doc_id TEXT PRIMARY KEY REFERENCES archive(id), source_ids TEXT NOT NULL, model TEXT NOT NULL,
  model_version TEXT NOT NULL, generator_version TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS summary_no_update BEFORE UPDATE ON archive_summaries
  BEGIN SELECT RAISE(ABORT, 'summary is read-only'); END;
CREATE TRIGGER IF NOT EXISTS summary_no_delete BEFORE DELETE ON archive_summaries
  BEGIN SELECT RAISE(ABORT, 'summary is read-only'); END;
CREATE INDEX IF NOT EXISTS archive_topic_seq ON archive (topic, seq);
CREATE INDEX IF NOT EXISTS archive_kind_seq ON archive (kind, seq);
CREATE INDEX IF NOT EXISTS archive_ts ON archive (ts);
CREATE INDEX IF NOT EXISTS transcript_peer ON transcript (peer, id);
""" + memory_store.SCHEMA + deletions.SCHEMA

# Columns added after the first release (ALTER TABLE on old disks).
MIGRATIONS = {
    "approvals": {"decision": "TEXT", "decided_at": "TEXT", "result": "TEXT"},
    "archive": {"episode_type": "TEXT", "source": "TEXT"},
}

# Topics of the change feed. The web UI reloads the matching panel.
TOPIC_ROOM, TOPIC_CHAT, TOPIC_APPROVAL, TOPIC_NOTIFICATION, TOPIC_ARCHIVE = "room", "chat", "approval", "notification", "archive"


def _now() -> str:
    return now_iso()


_SUMMARY_JOIN = " LEFT JOIN archive_summaries ON archive_summaries.doc_id=archive.id"
SUMMARY_FIELDS = ("source_ids", "model", "model_version", "generator_version")
_RAW_ARCHIVE = "SELECT archive.*, " + ", ".join(SUMMARY_FIELDS) + " FROM archive"
_ARCHIVE_SELECT = "SELECT archive.*, " + ", ".join(SUMMARY_FIELDS) + " FROM visible_archive AS archive"


def validate_source_ids(ids: list[str]) -> None:
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 10
            or any(not isinstance(i, str) or not i.strip() for i in ids) or len(set(ids)) != len(ids)):
        raise ValueError("Expected 1 to 10 distinct archive document IDs")


def _archive_hash(row: dict[str, Any] | sqlite3.Row) -> str:
    """Hash the stored values, including the original JSON strings for tags and refs."""
    summary = row["source_ids"] is not None
    if not summary and row["episode_type"] is None and row["source"] is None:
        # Pre-episode archives used exactly these bytes. Never re-encode or backfill them.
        data = "|".join([row["prev_hash"], row["id"], row["ts"], row["kind"], row["title"], row["topic"],
                         row["tags"], row["body"], row["refs"], row["follows"] or "", row["sha256"]])
    else:
        fields = ("prev_hash", "id", "ts", "kind", "title", "topic", "tags", "body", "refs", "follows",
                  "path", "sha256", "episode_type", "source")
        if summary:
            fields += SUMMARY_FIELDS
        payload = {"version": 3 if summary else 2, **{key: row[key] for key in fields}}
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(SCHEMA)
            # Another process can open the same pre-upgrade database at startup.
            self._db.execute("BEGIN IMMEDIATE")
            for table, cols in MIGRATIONS.items():
                have = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}
                for col, decl in cols.items():
                    if col not in have:
                        self._db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    def _exec(self, sql: str, args: tuple = (), bump: tuple[str, str] | None = None) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._db.execute(sql, args)
            rows = cur.fetchall()
            if bump and cur.rowcount != 0:
                self._bump(*bump)
            self._db.commit()
            return rows

    def _write(self, sql: str, args: tuple = (), bump: tuple[str, str] | None = None) -> int:
        """Run one write. Return the number of changed rows."""
        with self._lock:
            n = self._db.execute(sql, args).rowcount
            if bump and n:
                self._bump(*bump)
            self._db.commit()
            return n

    def _bump(self, topic: str, ref: str) -> None:
        """Add one entry to the change feed. Call with the lock held, in the same transaction as the write."""
        self._db.execute("INSERT INTO changes (ts, topic, ref) VALUES (?,?,?)", (_now(), topic, ref))

    def request_deletion(self, target_type: str, target_id: str) -> dict[str, Any]:
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            receipt, created = deletions.request(self._db, target_type, target_id)
            if created:
                self._bump("deletion", str(receipt["revision"]))
            return receipt

    def deletion_revision(self) -> int:
        with self._lock:
            return deletions.revision(self._db)

    def deletions_since(self, after: int = 0, limit: int = 50) -> dict[str, Any]:
        with self._lock:
            return deletions.since(self._db, after, limit)

    def _hidden(self, kind: str, ids: set[str]) -> set[str]:
        if not ids:
            return set()
        rows = self._exec("SELECT item_id FROM deletion_effects WHERE kind=? "
                          "AND item_id IN (SELECT value FROM json_each(?))", (kind, json.dumps(list(ids))))
        return {row[0] for row in rows}

    def inputs_visible(self, archive_ids: list[str], memory_ids: list[str]) -> bool:
        return not self._hidden("archive", set(archive_ids)) and not self._hidden("memory", set(memory_ids))

    # ---------------------------------------------------------------- memories
    def add_memory(self, text: str, visibility: str = "private", *, source: str = "owner",
                   confidence: float | None = None, valid_from: str | datetime | None = None,
                   valid_to: str | datetime | None = None, supersedes_id: str | None = None,
                   pinned: bool = False, user_confirmed: bool = False) -> str:
        with self._lock, self._db:
            if isinstance(source, str) and source.strip() == "agent" and not user_confirmed and isinstance(text, str):
                # The ordinary remember tool must not bypass a pending or prior owner decision.
                self._db.execute("BEGIN IMMEDIATE")
                if self._db.execute("SELECT 1 FROM memory_promotions WHERE text=? LIMIT 1", (text.strip(),)).fetchone():
                    raise ValueError("Review this candidate in the wiki")
                if self._db.execute(
                        "SELECT 1 FROM deletion_effects e JOIN memories m ON m.id=e.item_id "
                        "WHERE e.kind='memory' AND trim(m.text, ?)=? LIMIT 1", (" \t\n\r", text.strip())).fetchone():
                    raise ValueError("Only the owner can save this memory again")
            return memory_store.insert(self._db, text, visibility, created=_now(), source=source, confidence=confidence,
                                       valid_from=valid_from, valid_to=valid_to, supersedes_id=supersedes_id,
                                       pinned=pinned, user_confirmed=user_confirmed)

    def memories(self) -> list[dict[str, Any]]:
        return [memory_store.unpack(r) for r in self._exec(memory_store.SELECT + " ORDER BY m.created, m.rowid")]

    def update_memory_metadata(self, mid: str, **patch: Any) -> dict[str, Any]:
        if patch.keys() - set(memory_store.EDITABLE):
            raise ValueError("unknown or immutable memory field")
        lookup = memory_store.SELECT + " WHERE m.id = ?"
        with self._lock, self._db:
            # Serialize read-modify-write even when two Store instances share a disk.
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(lookup, (mid,)).fetchone()
            if row is None:
                raise KeyError(mid)
            current = memory_store.unpack(row)
            merged = {key: current[key] for key in memory_store.EDITABLE} | patch
            memory_store.save(self._db, mid, created=current["created"], supersedes_id=current["supersedes_id"],
                              superseded_by_id=current["superseded_by_id"], **merged)
            return memory_store.unpack(self._db.execute(lookup, (mid,)).fetchone())

    def active_memories(self, *, at: datetime | None = None, visibilities: set[str] | None = None,
                        max_chars: int | None = None) -> Iterator[dict[str, Any]]:
        """Stream eligible memories. Once a successor starts, expiry never revives its predecessor."""
        instant = memory_store.timestamp(at if at is not None else datetime.now(timezone.utc))
        sql = memory_store.SELECT + """
            WHERE (d.valid_from IS NULL OR d.valid_from <= ?)
              AND (d.valid_to IS NULL OR d.valid_to > ?)
              AND (successor.memory_id IS NULL OR successor.valid_from > ?)
        """
        args = [instant, instant, instant]
        if visibilities is not None:
            if not visibilities:
                return
            sql += " AND m.visibility IN (" + ",".join("?" for _ in visibilities) + ")"
            args.extend(visibilities)
        if max_chars is not None:
            sql += " AND length(m.text) <= ?"
            args.append(max_chars)
        with self._lock:
            cursor = self._db.execute(sql + " ORDER BY m.created, m.rowid", args)
        try:
            while True:
                with self._lock:
                    rows = cursor.fetchmany(64)
                if not rows:
                    break
                for row in rows:
                    yield memory_store.unpack(row)
        finally:
            with self._lock:
                cursor.close()

    # -------------------------------------------------------- owner-reviewed archive promotions
    def propose_promotion(self, summary_id: str, text: str, *, confidence: float,
                          supersedes_id: str | None = None) -> dict[str, Any]:
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            return promotion_store.propose(self._db, summary_id, text, confidence, supersedes_id)

    def promotions(self, *, summary_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return promotion_store.candidates(self._db, summary_id, status)

    def decide_promotion(self, candidate_id: str, action: str) -> dict[str, Any]:
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            return promotion_store.decide(self._db, candidate_id, action)

    # ---------------------------------------------------------------- events (start/end in UTC)
    def add_event(self, title: str, start: datetime, end: datetime, with_peer: str | None) -> str:
        eid = uuid.uuid4().hex[:12]
        self._exec("INSERT INTO events VALUES (?,?,?,?,?,?)",
                   (eid, title, utc_iso(start), utc_iso(end), with_peer, _now()))
        return eid

    def events(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._exec("SELECT * FROM events ORDER BY start")]

    # ---------------------------------------------------------------- approvals
    @staticmethod
    def _approval(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        d["result"] = json.loads(d["result"]) if d.get("result") else None
        return d

    def add_approval(self, kind: str, peer: str, payload: dict[str, Any]) -> str:
        aid = uuid.uuid4().hex[:12]
        self._exec("INSERT INTO approvals (id, kind, peer, payload, status, created) VALUES (?,?,?,?,?,?)",
                   (aid, kind, peer, json.dumps(payload, ensure_ascii=False), "pending", _now()),
                   bump=(TOPIC_APPROVAL, aid))
        return aid

    def get_approval(self, aid: str) -> dict[str, Any] | None:
        rows = self._exec("SELECT * FROM approvals WHERE id=?", (aid,))
        return self._approval(rows[0]) if rows else None

    def approvals(self, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            rows = self._exec("SELECT * FROM approvals WHERE status=? ORDER BY created", (status,))
        else:
            rows = self._exec("SELECT * FROM approvals ORDER BY created")
        return [self._approval(r) for r in rows]

    def set_approval_status(self, aid: str, status: str) -> None:
        self._write("UPDATE approvals SET status=? WHERE id=?", (status, aid), bump=(TOPIC_APPROVAL, aid))

    def claim_approval(self, aid: str, status: str, decision: str | None = None) -> bool:
        """Atomic pending -> status. Only one caller wins, so one decision runs once."""
        return self._write("UPDATE approvals SET status=?, decision=?, decided_at=? WHERE id=? AND status='pending'",
                           (status, decision, _now(), aid), bump=(TOPIC_APPROVAL, aid)) == 1

    def finish_approval(self, aid: str, status: str, result: dict[str, Any]) -> None:
        self._write("UPDATE approvals SET status=?, result=? WHERE id=?",
                    (status, json.dumps(result, ensure_ascii=False, default=str), aid), bump=(TOPIC_APPROVAL, aid))

    # ---------------------------------------------------------------- agent-to-agent transcript
    def add_line(self, conv_id: str, speaker: str, peer: str, intent: str, text: str, data: Any) -> int:
        """Append one line (owners can read, not write). Return the line id."""
        with self._lock:
            row = self._db.execute("SELECT hash FROM transcript ORDER BY id DESC LIMIT 1").fetchone()
            prev = row["hash"] if row else "0" * 64
            ts = _now()
            body = json.dumps(data, ensure_ascii=False, default=str, sort_keys=True)
            h = hashlib.sha256("|".join([prev, conv_id, ts, speaker, peer, intent, text, body]).encode()).hexdigest()
            cur = self._db.execute(
                "INSERT INTO transcript (conv_id, ts, speaker, peer, intent, text, data, prev_hash, hash) VALUES (?,?,?,?,?,?,?,?,?)",
                (conv_id, ts, speaker, peer, intent, text, body, prev, h),
            )
            self._bump(TOPIC_ROOM, peer)
            self._db.commit()
            return int(cur.lastrowid or 0)

    def conversations(self) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT conv_id, peer, MIN(ts) AS started, MAX(ts) AS updated, COUNT(*) AS lines "
            "FROM transcript GROUP BY conv_id, peer ORDER BY updated DESC"
        )
        return [dict(r) for r in rows]

    def conversation(self, conv_id: str) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM transcript WHERE conv_id=? ORDER BY id", (conv_id,))
        return [dict(r) | {"data": json.loads(r["data"])} for r in rows]

    def verify_transcript(self) -> bool:
        prev = "0" * 64
        for r in self._exec("SELECT * FROM transcript ORDER BY id"):
            h = hashlib.sha256("|".join([prev, r["conv_id"], r["ts"], r["speaker"], r["peer"], r["intent"],
                                         r["text"], r["data"]]).encode()).hexdigest()
            if r["prev_hash"] != prev or r["hash"] != h:
                return False
            prev = h
        return True

    # ---------------------------------------------------------------- rooms (one room = one peer pair)
    def room_summaries(self) -> list[dict[str, Any]]:
        """One row per peer: last line, line count, unread count. Newest activity first."""
        rows = self._exec(
            "SELECT t.peer, t.id AS last_id, t.ts AS updated, t.speaker AS last_speaker, t.text AS last_text, "
            "  (SELECT COUNT(*) FROM transcript x WHERE x.peer=t.peer) AS lines, "
            "  (SELECT COUNT(*) FROM transcript x WHERE x.peer=t.peer AND x.id > COALESCE(r.last_line_id, 0)) AS unread "
            "FROM transcript t LEFT JOIN room_reads r ON r.peer=t.peer "
            "WHERE t.id = (SELECT MAX(id) FROM transcript y WHERE y.peer=t.peer) ORDER BY t.id DESC"
        )
        return [dict(r) for r in rows]

    def room_lines(self, peer: str, limit: int = 500) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM (SELECT * FROM transcript WHERE peer=? ORDER BY id DESC LIMIT ?) ORDER BY id",
                          (peer, limit))
        return [dict(r) | {"data": json.loads(r["data"])} for r in rows]

    def last_read(self, peer: str) -> int:
        rows = self._exec("SELECT last_line_id FROM room_reads WHERE peer=?", (peer,))
        return int(rows[0]["last_line_id"]) if rows else 0

    def mark_room_read(self, peer: str, upto: int | None = None) -> int:
        """Move the read marker forward (never back). Return the new marker."""
        with self._lock:
            top = self._db.execute("SELECT COALESCE(MAX(id), 0) AS m FROM transcript WHERE peer=?", (peer,)).fetchone()["m"]
            want = top if upto is None else min(int(upto), top)
            cur = self._db.execute(
                "INSERT INTO room_reads (peer, last_line_id, ts) VALUES (?,?,?) "
                "ON CONFLICT(peer) DO UPDATE SET last_line_id=excluded.last_line_id, ts=excluded.ts "
                "WHERE excluded.last_line_id > room_reads.last_line_id", (peer, want, _now()))
            if cur.rowcount:
                self._bump(TOPIC_ROOM, peer)
            self._db.commit()
            row = self._db.execute("SELECT last_line_id FROM room_reads WHERE peer=?", (peer,)).fetchone()
            return int(row["last_line_id"]) if row else 0

    # ---------------------------------------------------------------- owner <-> own agent chat
    def add_chat(self, role: str, text: str, data: Any = None) -> int:
        with self._lock:
            cur = self._db.execute("INSERT INTO chat (ts, role, text, data) VALUES (?,?,?,?)",
                                   (_now(), role, text, json.dumps(data, ensure_ascii=False, default=str)))
            self._bump(TOPIC_CHAT, str(cur.lastrowid))
            self._db.commit()
            return int(cur.lastrowid or 0)

    def chat_history(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM (SELECT * FROM chat ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,))
        messages = [dict(r) | {"data": json.loads(r["data"]) if r["data"] else None} for r in rows]
        # Chat answers (including /wiki results) are cached projections. Never
        # expose internal memory IDs in the public reply or rewrite the log.
        sources = {}
        for message in messages:
            data = message["data"]
            if message["role"] != "agent" or not isinstance(data, dict):
                continue
            saved = set(data.pop("saved_ids", []))
            legacy = re.fullmatch(r"saved ([a-f0-9]{12}) \((?:private|trusted|public)\)", message["text"])
            if legacy:
                saved.add(legacy[1])
            sources[message["id"]] = (set(data.get("archive_ids", [])), set(data.pop("memory_ids", [])) | saved,
                                      saved, data.get("reply_to"))
        docs = self._hidden("archive", {key for ids, *_ in sources.values() for key in ids})
        facts = self._hidden("memory", {key for _, ids, *_ in sources.values() for key in ids})
        hidden = set()
        for mid, (archives, memories, saved, request_id) in sources.items():
            if archives & docs or memories & facts:
                hidden.add(mid)
            if saved & facts:
                hidden.add(request_id)
        return [m for m in messages if m["id"] not in hidden]

    # ---------------------------------------------------------------- notifications
    def add_notification(self, kind: str, title: str, body: str = "", *, source: str = "nixie",
                         source_url: str | None = None, ref_type: str | None = None, ref_id: str | None = None,
                         dedupe_key: str | None = None) -> tuple[str, bool]:
        """Add one notification. Return (id, created). The same dedupe_key is stored once."""
        nid = uuid.uuid4().hex[:12]
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO notifications (id, ts, kind, title, body, source, source_url, ref_type, ref_id, "
                "read_at, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,NULL,?)",
                (nid, _now(), kind, title, body, source, source_url, ref_type, ref_id, dedupe_key))
            if cur.rowcount == 0:
                row = self._db.execute("SELECT id FROM notifications WHERE dedupe_key=?", (dedupe_key,)).fetchone()
                self._db.commit()
                return row["id"], False
            self._bump(TOPIC_NOTIFICATION, nid)
            self._db.commit()
            return nid, True

    def notifications(self, unread_only: bool = False, limit: int = 200) -> list[dict[str, Any]]:
        where = "WHERE read_at IS NULL" if unread_only else ""
        rows = self._exec(f"SELECT * FROM notifications {where} ORDER BY ts DESC, rowid DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def unread_notifications(self) -> int:
        return int(self._exec("SELECT COUNT(*) AS n FROM notifications WHERE read_at IS NULL")[0]["n"])

    def mark_notification_read(self, nid: str) -> bool:
        return self._write("UPDATE notifications SET read_at=? WHERE id=? AND read_at IS NULL", (_now(), nid),
                           bump=(TOPIC_NOTIFICATION, nid)) == 1

    def mark_all_notifications_read(self) -> int:
        return self._write("UPDATE notifications SET read_at=? WHERE read_at IS NULL", (_now(),),
                           bump=(TOPIC_NOTIFICATION, "*"))

    # ---------------------------------------------------------------- work archive (append-only, hash chain)
    def add_archive(self, doc: dict[str, Any], *, inputs: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
        """Append one immutable document and its optional episode metadata."""
        row = {**doc, "tags": json.dumps(doc["tags"], ensure_ascii=False), "refs": json.dumps(doc["refs"]),
               "follows": doc.get("follows"), "episode_type": doc.get("episode_type"), "source": doc.get("source")}
        # SQLite would coerce numeric values to TEXT after computing the hash.
        for field in ("episode_type", "source"):
            if row[field] is not None and not isinstance(row[field], str):
                raise ValueError(f"{field} must be text")
        ids = doc.get("source_ids")
        if doc["kind"] == "summary":
            validate_source_ids(ids)
            for name in ("model", "model_version", "generator_version"):
                if not isinstance(row.get(name), str) or not row[name].strip() or len(row[name]) > 256:
                    raise ValueError(f"Invalid {name}")
            row["source_ids"] = json.dumps(ids)
        elif any(doc.get(k) is not None for k in SUMMARY_FIELDS):
            raise ValueError("Only summaries have generation metadata")
        else:
            row["source_ids"] = None
        with self._lock, self._db:
            # Take the database writer lock before reading the tip, even across Store instances.
            self._db.execute("BEGIN IMMEDIATE")
            if row["follows"] and not self._db.execute("SELECT 1 FROM visible_archive WHERE id=?",
                                                       (row["follows"],)).fetchone():
                raise KeyError(row["follows"])
            for kind, key in inputs:
                if self._db.execute("SELECT 1 FROM deletion_effects WHERE kind=? AND item_id=?",
                                    (kind, key)).fetchone():
                    raise KeyError(key)
            if ids:
                found = self._db.execute(
                    "SELECT COUNT(*) FROM visible_archive WHERE kind!='summary' AND id IN (SELECT value FROM json_each(?))",
                    (row["source_ids"],)).fetchone()[0]
                if found != len(ids):
                    raise ValueError("Summary sources must be existing original documents")
            tip = self._db.execute("SELECT hash FROM archive ORDER BY seq DESC LIMIT 1").fetchone()
            row["prev_hash"] = tip["hash"] if tip else "0" * 64
            row["hash"] = _archive_hash(row)
            cur = self._db.execute(
                "INSERT INTO archive (id, ts, kind, title, topic, tags, body, refs, follows, path, sha256, "
                "episode_type, source, prev_hash, hash) VALUES (:id, :ts, :kind, :title, :topic, :tags, :body, "
                ":refs, :follows, :path, :sha256, :episode_type, :source, :prev_hash, :hash)", row)
            if ids:
                self._db.execute("INSERT INTO archive_summaries (doc_id, source_ids, model, model_version, generator_version) "
                                 "VALUES (:id, :source_ids, :model, :model_version, :generator_version)", row)
            self._db.executemany("INSERT INTO archive_inputs(kind, item_id, doc_id) VALUES (?,?,?)",
                                 ((kind, key, doc["id"]) for kind, key in set(inputs)))
            self._bump(TOPIC_ARCHIVE, doc["id"])
            return {**doc, "seq": cur.lastrowid, "hash": row["hash"]}

    @staticmethod
    def _doc(r: sqlite3.Row) -> dict[str, Any]:
        doc = dict(r) | {"tags": json.loads(r["tags"] or "[]"), "refs": json.loads(r["refs"] or "[]")}
        if doc["source_ids"] is not None:
            doc["source_ids"] = json.loads(doc["source_ids"])
        else:
            for key in SUMMARY_FIELDS:
                del doc[key]
        return doc

    def _visible_docs(self, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        docs = [self._doc(r) for r in rows]
        # Keep the stored refs and hashes intact. Only the public projection
        # drops links to suppressed documents, including in exported Markdown.
        hidden = self._hidden("archive", {ref for d in docs for ref in d["refs"]})
        if hidden:
            for d in docs:
                d["refs"] = [ref for ref in d["refs"] if ref not in hidden]
        return docs

    def iter_archive(self, *, topic: str | None = None, kind: str | None = None,
                     since: str | None = None, until: str | None = None) -> Iterator[dict[str, Any]]:
        """Newest first, bounded pages. UTC millisecond timestamps use [since, until)."""
        page_size = 64
        clauses, args = [], {}
        for key, clause, value in (("topic", "topic=:topic", topic), ("kind", "kind=:kind", kind),
                                   ("since", "ts>=:since", since), ("until", "ts<:until", until)):
            if value is not None:
                clauses.append(clause)
                args[key] = value
        table = _ARCHIVE_SELECT
        while True:
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            with self._lock:
                rows = self._db.execute(f"{table}{_SUMMARY_JOIN}{where} ORDER BY seq DESC LIMIT {page_size}",
                                        args).fetchall()
            yield from self._visible_docs(rows)
            if len(rows) < page_size:
                return
            if "before" not in args:
                clauses.append("seq<:before")
                # A date index can find the first page, but re-sorting the same time range for
                # every subsequent page is quadratic. Continue directly from the rowid instead.
                if topic is None and kind is None:
                    table = _ARCHIVE_SELECT + " NOT INDEXED"
            args["before"] = rows[-1]["seq"]

    def archive_docs(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Full history for export, or at most limit documents, newest first."""
        if limit is None:
            return list(self.iter_archive())
        return self._visible_docs(self._exec(_ARCHIVE_SELECT + _SUMMARY_JOIN + " ORDER BY seq DESC LIMIT ?", (limit,)))

    def archive_sequence(self) -> int:
        return self._exec("SELECT COALESCE(MAX(seq), 0) FROM archive")[0][0]

    def archive_topics(self) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT a.topic, t.n AS count, a.ts AS last FROM visible_archive a JOIN "
            "(SELECT MAX(seq) AS latest, COUNT(*) AS n FROM visible_archive GROUP BY topic) t "
            "ON a.seq=t.latest ORDER BY a.ts DESC, a.seq DESC")
        return [dict(r) for r in rows]

    def archive_backlinks(self, doc_id: str) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT id, title, kind FROM visible_archive AS archive" + _SUMMARY_JOIN +
            " WHERE EXISTS (SELECT 1 FROM visible_archive WHERE id=?) AND (follows=? OR "
            "EXISTS (SELECT 1 FROM json_each(archive.refs) WHERE value=?) OR "
            "(source_ids IS NOT NULL AND EXISTS (SELECT 1 FROM json_each(source_ids) WHERE value=?))) "
            "ORDER BY seq DESC", (doc_id, doc_id, doc_id, doc_id))
        return [dict(r) for r in rows]

    def archive_doc(self, doc_id: str) -> dict[str, Any] | None:
        rows = self._exec(_ARCHIVE_SELECT + _SUMMARY_JOIN + " WHERE id=?", (doc_id,))
        return self._visible_docs(rows)[0] if rows else None

    def archive_by_topic(self, topic: str, limit: int = 3) -> list[dict[str, Any]]:
        rows = self._exec(_ARCHIVE_SELECT + _SUMMARY_JOIN + " WHERE topic=? ORDER BY seq DESC LIMIT ?", (topic, limit))
        return self._visible_docs(rows)

    def verify_archive(self) -> bool:
        prev = "0" * 64
        with self._lock:
            for r in self._db.execute(_RAW_ARCHIVE + _SUMMARY_JOIN + " ORDER BY seq"):
                try:
                    digest = _archive_hash(r)
                except TypeError:  # NULL in a legacy text field, or a BLOB in place of text.
                    return False
                if r["prev_hash"] != prev or r["hash"] != digest:
                    return False
                prev = digest
        return True

    # ---------------------------------------------------------------- change feed
    def changes_since(self, seq: int, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(r) for r in self._exec("SELECT * FROM changes WHERE seq > ? ORDER BY seq LIMIT ?", (seq, limit))]

    # ---------------------------------------------------------------- audit
    def audit(self, direction: str, peer: str, intent: str, payload: Any) -> None:
        self._exec(
            "INSERT INTO audit (ts, direction, peer, intent, payload) VALUES (?,?,?,?,?)",
            (_now(), direction, peer, intent, json.dumps(payload, ensure_ascii=False, default=str)),
        )

    def audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) | {"payload": json.loads(r["payload"])} for r in rows]


def read_changes(db_path: Path, since: int, limit: int = 100) -> tuple[int, list[dict[str, Any]]]:
    """Read the change feed from another process (the gateway), read-only. Return (max_seq, new rows).

    The file may not exist yet (user never started); then (0, []).
    """
    if not Path(db_path).is_file():
        return 0, []
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        db.row_factory = sqlite3.Row
        try:
            top = db.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM changes").fetchone()["m"]
            rows = db.execute("SELECT seq, ts, topic, ref FROM changes WHERE seq > ? ORDER BY seq LIMIT ?",
                              (since, limit)).fetchall()
        except sqlite3.OperationalError:  # old disk without the table
            return 0, []
        return int(top), [dict(r) for r in rows]
    finally:
        db.close()
