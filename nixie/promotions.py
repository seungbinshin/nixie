"""Owner-reviewed promotion of a read-only archive summary into a private fact.

All state transitions run inside the Store's write transaction. The immutable
summary owns the evidence. The proposal retains the decision and prior link
even when the promoted fact is withdrawn.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import timedelta
from typing import Any

from . import memory_store
from .timeutil import now_iso, parse

_SELECT = """
SELECT * FROM memory_promotions p
WHERE NOT EXISTS (SELECT 1 FROM deletion_effects e WHERE e.kind='archive' AND e.item_id=p.summary_id)
  AND NOT EXISTS (SELECT 1 FROM deletion_effects e WHERE e.kind='memory' AND e.item_id=p.memory_id)
"""
_TRANSITIONS = {"confirm": ("pending", "confirmed"), "reject": ("pending", "rejected"), "undo": ("confirmed", "reverted")}


class PromotionConflict(RuntimeError):
    """The requested decision would overwrite a newer decision or replacement."""


def _unpack(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row) | {"source_ids": json.loads(row["source_ids"]), "source": f"archive:{row['summary_id']}",
                        "user_confirmed": row["status"] == "confirmed"}


def _get(db: sqlite3.Connection, candidate_id: str) -> dict[str, Any]:
    row = db.execute(_SELECT + " AND p.id=?", (candidate_id,)).fetchone()
    if row is None:
        raise KeyError(candidate_id)
    return _unpack(row)


def candidates(db: sqlite3.Connection, summary_id: str | None, status: str | None) -> list[dict[str, Any]]:
    if status is not None and status not in ("pending", "confirmed", "rejected", "reverted"):
        raise ValueError("unknown promotion status")
    conditions, args = [], []
    for clause, value in (("p.summary_id=?", summary_id), ("p.status=?", status)):
        if value is not None:
            conditions.append(clause)
            args.append(value)
    where = " AND " + " AND ".join(conditions) if conditions else ""
    return [_unpack(r) for r in db.execute(_SELECT + where + " ORDER BY p.rowid DESC", args)]


def _check_target(db: sqlite3.Connection, target: str | None, now: str) -> None:
    if target is None:
        return
    previous = db.execute(memory_store.SELECT + " WHERE m.id=?", (target,)).fetchone()
    if previous is None:
        raise KeyError(target)
    if previous["superseded_by_id"] or (previous["valid_from"] and previous["valid_from"] > memory_store.timestamp(now)):
        raise PromotionConflict("predecessor already replaced or not yet effective")


def _evidence(db: sqlite3.Connection, summary_id: str) -> list[str]:
    summary = db.execute("SELECT a.kind, s.source_ids FROM visible_archive a LEFT JOIN archive_summaries s ON s.doc_id=a.id "
                         "WHERE a.id=?", (summary_id,)).fetchone()
    if summary is None:
        raise KeyError(summary_id)
    ids = json.loads(summary["source_ids"] or "[]")
    if summary["kind"] != "summary" or not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise ValueError("promotion requires a summary with evidence")
    originals = db.execute("SELECT COUNT(*) FROM visible_archive WHERE kind!='summary' "
                           "AND id IN (SELECT value FROM json_each(?))", (summary["source_ids"],)).fetchone()[0]
    if originals != len(ids):
        raise PromotionConflict("summary evidence unavailable")
    return ids


def propose(db: sqlite3.Connection, summary_id: str, text: str, confidence: float,
            supersedes_id: str | None) -> dict[str, Any]:
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
        raise ValueError("candidate text must contain 1 to 2000 characters")
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        raise ValueError("confidence must be between 0 and 1")
    if supersedes_id is not None and (not isinstance(supersedes_id, str) or not supersedes_id.strip()):
        raise ValueError("invalid supersedes_id")
    ids = _evidence(db, summary_id)
    text = text.strip()
    # A retry of the same proposal, including one just confirmed, must not create a second fact.
    match = db.execute("SELECT id FROM memory_promotions WHERE summary_id=? AND text=? AND confidence=? "
                       "AND supersedes_id IS ? AND status IN ('pending','confirmed')",
                       (summary_id, text, confidence, supersedes_id)).fetchone()
    if match:
        return _get(db, match["id"])
    now = now_iso()
    _check_target(db, supersedes_id, now)
    candidate_id = uuid.uuid4().hex
    db.execute("INSERT INTO memory_promotions(id, summary_id, source_ids, text, confidence, supersedes_id, created) "
               "VALUES(?,?,?,?,?,?,?)", (candidate_id, summary_id, json.dumps(ids), text, confidence, supersedes_id, now))
    return _get(db, candidate_id)


def _withdraw(db: sqlite3.Connection, mid: str, now: str) -> None:
    fact = db.execute(memory_store.SELECT + " WHERE m.id=?", (mid,)).fetchone()
    if fact is None or fact["superseded_by_id"]:
        raise PromotionConflict("cannot undo a missing fact or a fact with a later replacement")
    # Keep the row inactive even for pre-promotion readers that only inspect validity.
    end = memory_store.timestamp(now)
    if fact["valid_to"]:
        end = min(end, fact["valid_to"])
    start = fact["valid_from"]
    if start and start >= end:
        start = memory_store.timestamp(parse(end) - timedelta(microseconds=1))
    # Release the unique link, without rewriting the predecessor's validity, source or flags.
    db.execute("UPDATE memory_metadata SET supersedes_id=NULL, user_confirmed=0, pinned=0, "
               "valid_from=?, valid_to=? WHERE memory_id=?", (start, end, mid))


def decide(db: sqlite3.Connection, candidate_id: str, action: str) -> dict[str, Any]:
    if action not in _TRANSITIONS:
        raise ValueError("unknown promotion action")
    before, after = _TRANSITIONS[action]
    candidate = _get(db, candidate_id)
    if candidate["status"] == after:
        return candidate
    if candidate["status"] != before:
        raise PromotionConflict("this decision cannot be applied to the current state")
    now = now_iso()
    if action == "undo":
        _withdraw(db, candidate["memory_id"], now)
        db.execute("UPDATE memory_promotions SET status=?, reverted_at=? WHERE id=?", (after, now, candidate_id))
    else:
        mid = None
        if action == "confirm":
            try:
                if candidate["source_ids"] != _evidence(db, candidate["summary_id"]):
                    raise PromotionConflict("summary evidence changed")
                _check_target(db, candidate["supersedes_id"], now)
            except (KeyError, ValueError) as exc:
                raise PromotionConflict("summary or predecessor is no longer available") from exc
            mid = memory_store.insert(db, candidate["text"], "private", created=now, source=candidate["source"],
                                      confidence=candidate["confidence"], valid_from=now, valid_to=None,
                                      supersedes_id=candidate["supersedes_id"], pinned=False, user_confirmed=True)
        db.execute("UPDATE memory_promotions SET status=?, decided_at=?, memory_id=? WHERE id=?",
                   (after, now, mid, candidate_id))
    return _get(db, candidate_id)
