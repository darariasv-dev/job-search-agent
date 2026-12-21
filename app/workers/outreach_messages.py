"""Outreach draft persistence and approval binding (2026-09-11, outreach workflow MVP).
Mirrors app/workers/submission.py's _canonical_package_dict/compute_package_hash pattern
exactly, deliberately duplicated rather than imported -- outreach must never import
submission (see tests/unit/test_outreach_isolation.py); the convention is shared, the code is
not.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Optional

from app.tasks import approval_gates
from app.tasks.models import new_id, now_iso
from app.workers.outreach_drafting import DraftResult

APPROVAL_ACTION = "send_message_to_recruiter_or_employer"


def _canonical_outreach_dict(contact_id: str, channel: str, message_text: str) -> dict:
    return {"contact_id": contact_id, "channel": channel, "message_text": message_text}


def compute_outreach_hash(canonical: dict) -> str:
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()


def hash_of(message: dict) -> str:
    """Recomputes the content hash fresh from a message row's own current fields -- the
    public entry point other modules (e.g. outreach_response.simulate_send) should use rather
    than reaching into _canonical_outreach_dict directly."""
    return compute_outreach_hash(_canonical_outreach_dict(message["contact_id"], message["channel"], message["draft_text"]))


def build_message_record(conn: sqlite3.Connection, listing_id: str, contact_id: str, draft: DraftResult) -> dict:
    """Supersedes any prior non-superseded message for this (listing_id, contact_id) pair --
    same supersede-not-mutate convention as experience_facts.supersede_fact. A new row means
    a new content_hash, which is exactly how "editing invalidates approval" falls out for
    free: the old row's approval (bound to the old hash) simply never matches again."""
    previous = conn.execute(
        "SELECT id FROM outreach_messages WHERE listing_id = ? AND contact_id = ? AND superseded_by IS NULL "
        "ORDER BY created_at DESC LIMIT 1",
        (listing_id, contact_id),
    ).fetchone()

    message_id = new_id()
    content_hash = compute_outreach_hash(_canonical_outreach_dict(contact_id, draft.channel, draft.draft_text))
    conn.execute(
        """
        INSERT INTO outreach_messages (
            id, listing_id, contact_id, channel, draft_text, cited_fact_ids_json,
            cited_opportunity_fields_json, clarification_questions_json, content_hash,
            status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'drafted', ?, ?)
        """,
        (
            message_id, listing_id, contact_id, draft.channel, draft.draft_text,
            json.dumps(draft.cited_fact_ids), json.dumps(draft.cited_opportunity_fields),
            json.dumps(draft.clarification_questions), content_hash, now_iso(), now_iso(),
        ),
    )
    if previous:
        conn.execute(
            "UPDATE outreach_messages SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE id = ?",
            (message_id, now_iso(), previous["id"]),
        )
    conn.commit()
    return get_message(conn, message_id)


def get_message(conn: sqlite3.Connection, message_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM outreach_messages WHERE id = ?", (message_id,)).fetchone()
    return dict(row) if row else None


def approve_message(conn: sqlite3.Connection, message_id: str) -> str:
    """The ONLY place an outreach approval is created -- mirrors approval_gates.record_approval's
    own contract (called from a real, explicit user action, never a worker acting on its own
    behalf). Recomputes the hash fresh from the message row's own current fields."""
    msg = get_message(conn, message_id)
    if msg is None:
        raise ValueError(f"no outreach message {message_id}")
    current_hash = hash_of(msg)
    return approval_gates.record_approval(
        conn, APPROVAL_ACTION, scope_type="outreach", scope_id=message_id, content_hash=current_hash,
    )
