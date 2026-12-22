"""Owner-scoped withdrawal of content from use. Never edit the evidence.

A request, its transitive effects, the audit entry and the change event share
one SQLite writer transaction. The request revision is the cache generation
for this owner's database. Replicas can replay it without receiving any text.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .timeutil import now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS deletion_requests (
  revision INTEGER PRIMARY KEY AUTOINCREMENT,
  target_type TEXT NOT NULL CHECK (target_type IN ('memory','archive')),
  target_id TEXT NOT NULL, requested_at TEXT NOT NULL, UNIQUE(target_type, target_id)
);
CREATE TABLE IF NOT EXISTS deletion_effects (
  kind TEXT NOT NULL CHECK (kind IN ('memory','archive')), item_id TEXT NOT NULL,
  revision INTEGER NOT NULL REFERENCES deletion_requests(revision), PRIMARY KEY(kind, item_id)
);
CREATE INDEX IF NOT EXISTS effects_revision ON deletion_effects(revision);
CREATE TABLE IF NOT EXISTS archive_inputs (
  kind TEXT NOT NULL CHECK (kind IN ('memory','archive')), item_id TEXT NOT NULL,
  doc_id TEXT NOT NULL REFERENCES archive(id), PRIMARY KEY(kind, item_id, doc_id)
);
CREATE VIEW IF NOT EXISTS visible_archive AS
  SELECT * FROM archive WHERE NOT EXISTS (
    SELECT 1 FROM deletion_effects e WHERE e.kind='archive' AND e.item_id=archive.id
  );
CREATE TRIGGER IF NOT EXISTS requests_no_update BEFORE UPDATE ON deletion_requests
  BEGIN SELECT RAISE(ABORT, 'deletion requests are append-only'); END;
CREATE TRIGGER IF NOT EXISTS requests_no_delete BEFORE DELETE ON deletion_requests
  BEGIN SELECT RAISE(ABORT, 'deletion requests are append-only'); END;
CREATE TRIGGER IF NOT EXISTS effects_no_update BEFORE UPDATE ON deletion_effects
  BEGIN SELECT RAISE(ABORT, 'deletion effects are append-only'); END;
CREATE TRIGGER IF NOT EXISTS effects_no_delete BEFORE DELETE ON deletion_effects
  BEGIN SELECT RAISE(ABORT, 'deletion effects are append-only'); END;
"""

# A same-topic reference is a navigation link, not a dependency. In contrast
# a follow-up embeds its parent's title in its immutable title and body.
# UNION deduplicates paths (including overlapping evidence and cycles).
_CASCADE = """
WITH RECURSIVE edges(parent_kind, parent_id, kind, item_id) AS (
  SELECT 'archive', follows, 'archive', id FROM archive WHERE follows IS NOT NULL
  UNION ALL
  SELECT 'archive', j.value, 'archive', s.doc_id FROM archive_summaries s, json_each(s.source_ids) j
  UNION ALL
  SELECT 'archive', summary_id, 'memory', memory_id FROM memory_promotions WHERE memory_id IS NOT NULL
  UNION ALL
  SELECT kind, item_id, 'archive', doc_id FROM archive_inputs
), affected(kind, item_id) AS (
  VALUES (?, ?)
  UNION
  SELECT e.kind, e.item_id FROM affected a JOIN edges e ON e.parent_kind=a.kind AND e.parent_id=a.item_id
)
INSERT INTO deletion_effects(kind, item_id, revision)
SELECT kind, item_id, ? FROM affected WHERE true
ON CONFLICT(kind, item_id) DO NOTHING
"""


def revision(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COALESCE(MAX(revision), 0) FROM deletion_requests").fetchone()[0]


def _receipt(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    affected: dict[str, list[str]] = {"memory": [], "archive": []}
    for kind, item_id in db.execute("SELECT kind, item_id FROM deletion_effects WHERE revision=? ORDER BY item_id",
                                    (row["revision"],)):
        affected[kind].append(item_id)
    return dict(row) | {"affected": affected}


def since(db: sqlite3.Connection, after: int, limit: int) -> dict[str, Any]:
    top = revision(db)
    rows = db.execute("SELECT * FROM deletion_requests WHERE revision>? AND revision<=? ORDER BY revision LIMIT ?",
                      (after, top, limit + 1)).fetchall()
    return {"revision": top, "items": [_receipt(db, row) for row in rows[:limit]], "has_more": len(rows) > limit}


def request(db: sqlite3.Connection, kind: str, key: str) -> tuple[dict[str, Any], bool]:
    """Return the first receipt on retry, even for an item already withdrawn by propagation."""
    if kind not in ("memory", "archive"):
        raise ValueError("Unknown deletion target")
    prior = db.execute("SELECT r.* FROM deletion_effects e JOIN deletion_requests r USING(revision) "
                       "WHERE e.kind=? AND e.item_id=?", (kind, key)).fetchone()
    if prior:
        return _receipt(db, prior), False
    if kind == "memory":
        memory = db.execute("SELECT text FROM memories WHERE id=?", (key,)).fetchone()
        if not memory:
            raise KeyError(key)
        # Pre-Step-5 task copies have no structured input IDs. Match the
        # generated successful step including the ID, never just similar prose.
        step = f"메모 저장: {memory['text']} → " + str({"id": key})
        db.execute("INSERT OR IGNORE INTO archive_inputs SELECT 'memory', ?, id FROM archive "
                   "WHERE kind='task' AND instr(tags, '\"remember\"') AND instr(body, ?)", (key, step))
    elif not db.execute("SELECT 1 FROM archive WHERE id=?", (key,)).fetchone():
        raise KeyError(key)

    ts = now_iso()
    rev = db.execute("INSERT INTO deletion_requests(target_type, target_id, requested_at) VALUES (?,?,?)",
                     (kind, key, ts)).lastrowid
    db.execute(_CASCADE, (kind, key, rev))
    row = db.execute("SELECT * FROM deletion_requests WHERE revision=?", (rev,)).fetchone()
    result = _receipt(db, row)
    counts = {k: len(ids) for k, ids in result["affected"].items()}
    payload = {"target_id": key, "revision": rev, "counts": counts}
    db.execute("INSERT INTO audit(ts, direction, peer, intent, payload) VALUES (?, 'owner', '-', ?, ?)",
               (ts, kind + ".delete", json.dumps(payload)))
    return result, True
