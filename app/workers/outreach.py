"""Thin orchestrator tying contact selection to drafting (2026-09-11, outreach workflow
MVP). Approval and delivery stay separate, explicit calls -- never auto-chained here, since
both require a human decision point (see app/workers/outreach_messages.approve_message and
app/workers/outreach_response.simulate_send).
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from app.workers import outreach_drafting, outreach_messages, outreach_ranking


def run_outreach_for_listing(conn: sqlite3.Connection, listing_id: str, task_id: Optional[str] = None) -> dict:
    """1. If the opportunity's fit assessment bucket is 'excluded' (a verified
    incompatibility), returns immediately with no ranking and no draft -- reaching out about
    a role you're disqualified from isn't useful, the same hard-stop treatment 'excluded'
    already gets everywhere else in this codebase.
    2. Otherwise ranks contacts; if one is selected, drafts a message for them.
    Returns {"selection": ..., "message": ...|None}. Never approves, never sends."""
    fit_row = conn.execute(
        "SELECT bucket FROM fit_assessments WHERE listing_id = ? ORDER BY created_at DESC LIMIT 1", (listing_id,)
    ).fetchone()
    if fit_row is not None and fit_row["bucket"] == "excluded":
        return {
            "selection": None,
            "message": None,
            "reason": "opportunity excluded -- missing a mandatory requirement, no outreach drafted",
        }

    selection = outreach_ranking.rank_contacts(conn, listing_id)
    message_record = None
    if selection["selected_contact_id"]:
        contact = conn.execute(
            "SELECT * FROM outreach_contacts WHERE id = ?", (selection["selected_contact_id"],)
        ).fetchone()
        draft = outreach_drafting.draft_message(conn, listing_id, dict(contact), task_id=task_id)
        message_record = outreach_messages.build_message_record(conn, listing_id, selection["selected_contact_id"], draft)

    return {"selection": selection, "message": message_record}
