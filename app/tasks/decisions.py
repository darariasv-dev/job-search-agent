"""Thin, structured wrapper around app/tasks/models.Message for logging a short decision
summary around a meaningful action (sourcing search start/end, a verification check, etc.) --
NOT a new messaging system and NOT a new model call, just a consistent shape for an existing
Message write. A short decision summary, not a transcript --
this enforces that shape by construction instead of leaving callers to freehand it.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from app.tasks.models import Message


def log_decision(
    conn: sqlite3.Connection,
    task_id: str,
    sender: str,
    action: str,
    evidence: str,
    expected_deliverable: str,
    uncertainty: Optional[str] = None,
    artifact_refs: Optional[list[str]] = None,
    idempotency_key: Optional[str] = None,
) -> None:
    """One line per field, capped by Message's own 3000-char/300-word limit -- if a caller's
    content would exceed that, it's a signal they're logging a transcript, not a decision, and
    should pass a reference via artifact_refs instead of inlining more text here."""
    lines = [f"Action: {action}", f"Evidence: {evidence}", f"Expected deliverable: {expected_deliverable}"]
    if uncertainty:
        lines.append(f"Unresolved uncertainty: {uncertainty}")
    Message(
        task_id=task_id,
        sender=sender,
        recipient="user",
        message_type="finding",
        content="\n".join(lines),
        artifact_refs=artifact_refs or [],
        idempotency_key=idempotency_key,
    ).insert(conn)
