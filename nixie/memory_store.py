"""Persistence helpers for the optional metadata attached to owner memories."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from .timeutil import KST, parse, utc_iso

# A side table preserves old readers and writers, including four-value positional INSERTs.
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_metadata (
  memory_id TEXT PRIMARY KEY REFERENCES memories(id),
  source TEXT NOT NULL, confidence REAL, valid_from TEXT, valid_to TEXT,
  supersedes_id TEXT UNIQUE REFERENCES memories(id),
  pinned INTEGER NOT NULL, user_confirmed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_created ON memories(created);
"""

SELECT = """
SELECT m.id, m.text, m.visibility, m.created, COALESCE(d.source, 'legacy') AS source,
       d.confidence, d.valid_from, d.valid_to, d.supersedes_id, successor.memory_id AS superseded_by_id,
       COALESCE(d.pinned, 0) AS pinned, COALESCE(d.user_confirmed, 0) AS user_confirmed
FROM memories m LEFT JOIN memory_metadata d ON d.memory_id = m.id
LEFT JOIN memory_metadata successor ON successor.supersedes_id = m.id
"""

EDITABLE = ("source", "confidence", "valid_from", "valid_to", "pinned", "user_confirmed")


def unpack(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row) | {"pinned": bool(row["pinned"]), "user_confirmed": bool(row["user_confirmed"])}


def timestamp(value: str | datetime) -> str:
    """Use fixed precision so text comparisons preserve instant order in SQLite."""
    if not isinstance(value, (str, datetime)):
        raise ValueError("expected an ISO 8601 date or datetime")
    try:
        dt = parse(value) if isinstance(value, str) else value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return utc_iso(dt, "microseconds")
    except (OverflowError, ValueError) as exc:
        raise ValueError("invalid memory timestamp") from exc


def save(db: sqlite3.Connection, mid: str, *, created: str, source: str, confidence: float | None,
         valid_from: str | datetime | None, valid_to: str | datetime | None, pinned: bool, user_confirmed: bool,
         supersedes_id: str | None, superseded_by_id: str | None = None) -> None:
    """Validate the complete new state in the same write transaction as the memory."""
    if not isinstance(source, str) or not source.strip() or len(source) > 128:
        raise ValueError("source must be nonblank and at most 128 characters")
    if confidence is not None and (type(confidence) not in (int, float) or not 0 <= confidence <= 1):
        raise ValueError("confidence must be between 0 and 1")
    if not isinstance(pinned, bool) or not isinstance(user_confirmed, bool):
        raise ValueError("pinned and user_confirmed must be booleans")
    start = timestamp(valid_from) if valid_from is not None else None
    end = timestamp(valid_to) if valid_to is not None else None
    if supersedes_id is not None:
        if not isinstance(supersedes_id, str) or not supersedes_id.strip() or supersedes_id == mid:
            raise ValueError("invalid supersedes_id")
        previous = db.execute(SELECT + " WHERE m.id = ?", (supersedes_id,)).fetchone()
        if previous is None or previous["superseded_by_id"] not in (None, mid):
            raise ValueError("predecessor is missing or already replaced")
        start = start or timestamp(created)
        if previous["valid_from"] and previous["valid_from"] > start:
            raise ValueError("replacement cannot start before its predecessor")
    if start and end and start >= end:
        raise ValueError("valid_to must be later than valid_from")
    if start and superseded_by_id:
        successor = db.execute("SELECT valid_from FROM memory_metadata WHERE memory_id=?", (superseded_by_id,)).fetchone()
        if start > successor["valid_from"]:
            raise ValueError("memory cannot start after its replacement")

    db.execute(
        "INSERT INTO memory_metadata "
        "(memory_id, source, confidence, valid_from, valid_to, supersedes_id, pinned, user_confirmed) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(memory_id) DO UPDATE SET "
        "source=excluded.source, confidence=excluded.confidence, valid_from=excluded.valid_from, "
        "valid_to=excluded.valid_to, pinned=excluded.pinned, user_confirmed=excluded.user_confirmed",
        (mid, source.strip(), confidence, start, end, supersedes_id, pinned, user_confirmed))
