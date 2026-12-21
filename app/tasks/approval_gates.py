"""The list of actions that always require explicit, per-instance user approval, plus the
real enforcement primitive behind it (2026-09-10 repair).

Before `enforce_gate`/`record_approval` existed, only `submit_application` had genuine,
code-checked enforcement — via `app/workers/applications.py`'s own state machine, not via
anything in this module. The other 8 actions had zero code path referencing this file at all;
they were "protected" only because no worker existed yet that would perform them. `enforce_gate`
is the primitive every current and future gated action must call before proceeding — a real,
one-shot, content-hash-bound DB lookup, not a hardcoded-literal-in-frozenset tautology.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from app.tasks.models import new_id, now_iso

APPROVAL_GATED_ACTIONS = frozenset(
    {
        "submit_application",
        "send_message_to_recruiter_or_employer",
        "create_account_or_accept_terms",
        "publish_or_change_public_profile",
        "disclose_confidential_information",
        "communicate_or_negotiate_compensation",
        "book_interview_or_commit_availability",
        "delete_or_withdraw_application",
        "pay_fee_or_purchase_service",
    }
)


def requires_approval(action: str) -> bool:
    return action in APPROVAL_GATED_ACTIONS


class ApprovalRequired(Exception):
    """Raised by enforce_gate when no matching, unconsumed approval exists. Fail-closed —
    callers must not catch this and proceed anyway."""


def record_approval(
    conn: sqlite3.Connection,
    action: str,
    scope_type: str,
    scope_id: Optional[str] = None,
    content_hash: Optional[str] = None,
    approved_by: str = "user",
) -> str:
    """Inserts a new gate_approvals row. This is the ONLY way an approval comes into
    existence — called from a web route (a real user click), never from a worker acting on
    its own behalf."""
    if action not in APPROVAL_GATED_ACTIONS:
        raise ValueError(f"{action!r} is not a recognized approval-gated action")
    approval_id = new_id()
    conn.execute(
        """
        INSERT INTO gate_approvals (
            id, action, scope_type, scope_id, content_hash, approved_by, approved_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (approval_id, action, scope_type, scope_id, content_hash, approved_by, now_iso()),
    )
    conn.commit()
    return approval_id


def enforce_gate(
    conn: sqlite3.Connection,
    action: str,
    scope_type: str,
    scope_id: Optional[str] = None,
    content_hash: Optional[str] = None,
) -> str:
    """Raises ValueError if `action` isn't in APPROVAL_GATED_ACTIONS (calling this for an
    ungated action is a programmer error, not a runtime condition to handle gracefully).
    Looks up the most recent unconsumed approval matching (action, scope_type, scope_id,
    content_hash) exactly; raises ApprovalRequired if none exists — a changed content_hash
    (e.g. a message body edited after approval) simply won't match, naturally invalidating a
    stale approval with no separate invalidation step needed, the same trick
    `application_records.approved_package_hash` already uses. On success, marks that row
    consumed (one-shot: it can never be replayed for a second, later instance of the same
    action) and returns its id."""
    if action not in APPROVAL_GATED_ACTIONS:
        raise ValueError(f"{action!r} is not a recognized approval-gated action")
    row = conn.execute(
        """
        SELECT id FROM gate_approvals
        WHERE action = ? AND scope_type = ? AND scope_id IS ? AND content_hash IS ?
          AND consumed_at IS NULL
        ORDER BY approved_at DESC LIMIT 1
        """,
        (action, scope_type, scope_id, content_hash),
    ).fetchone()
    if row is None:
        raise ApprovalRequired(
            f"no unconsumed approval for action={action!r} scope_type={scope_type!r} "
            f"scope_id={scope_id!r} content_hash={content_hash!r}"
        )
    conn.execute("UPDATE gate_approvals SET consumed_at = ? WHERE id = ?", (now_iso(), row["id"]))
    conn.commit()
    return row["id"]
