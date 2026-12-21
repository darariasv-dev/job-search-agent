"""Send/response/follow-up timeline (2026-09-11, outreach workflow MVP). Every function takes
an explicit `as_of` clock parameter, defaulting to real-now only at the point of use -- same
shape as app/workers/verification.py's classify_freshness(posted_at, as_of=None) -- so no
test or the demo ever depends on wall-clock time, and no scheduler/timer/background job is
introduced anywhere in this module.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.tasks import approval_gates
from app.tasks.models import new_id, now_iso
from app.tools import outreach_delivery
from app.workers import outreach_contacts, outreach_messages

BUSINESS_DAYS_MIN = 6


class MessageNoLongerCurrent(Exception):
    """The message being sent has been superseded by a newer draft since it was approved.
    Even though the OLD row's own content_hash never changed (superseding only touches
    status/superseded_by on the old row), it must never be sent -- a superseded draft is not
    the version the user last reviewed."""


class RecipientNotEligible(Exception):
    """The recipient has become ineligible since approval was granted: do-not-contact
    (directly, or on a different opportunity's record for the same real person), or a
    conflicting/unresolved prior outreach exists to the same person via a different
    message. Raised before approval is consumed and before the delivery adapter is ever
    invoked."""


def _now(as_of: Optional[datetime]) -> datetime:
    return as_of or datetime.now(timezone.utc)


def _revalidate_before_send(conn: sqlite3.Connection, msg: dict, contact: Optional[dict]) -> None:
    """Final, defense-in-depth checks re-run immediately before consuming approval or
    invoking the delivery adapter -- catches a race where something material changed AFTER
    approval was granted but this exact message's own approval row would otherwise still
    look valid on content-hash alone (the hash only covers contact_id/channel/text, not
    whether the message is still current or the recipient is still eligible)."""
    if msg["status"] == "superseded" or msg["superseded_by"] is not None:
        raise MessageNoLongerCurrent(
            f"outreach message {msg['id']} has been superseded by {msg['superseded_by']!r} -- "
            "the approved draft is no longer the current version"
        )

    if contact is None:
        raise RecipientNotEligible(f"no contact record found for message {msg['id']}")

    if contact["do_not_contact"]:
        raise RecipientNotEligible(
            f"{contact['name']} is marked do-not-contact "
            f"({contact.get('do_not_contact_reason') or 'no reason recorded'})"
        )

    if outreach_contacts.is_do_not_contact_by_person_key(conn, contact["person_key"]):
        raise RecipientNotEligible(
            f"{contact['name']} has become do-not-contact via a different opportunity record "
            "since this draft was approved"
        )

    conflicting = [
        p for p in outreach_contacts.prior_outreach_for_person(conn, contact["person_key"])
        if p["message_id"] != msg["id"]
    ]
    if conflicting:
        raise RecipientNotEligible(
            f"{contact['name']} already has outreach history via a different message "
            f"({conflicting[0]['message_id']}) -- resolve or reconcile that before sending a new one"
        )


def _insert_event(conn: sqlite3.Connection, message_id: str, event_type: str, as_of: Optional[datetime], detail: Optional[str] = None, next_action: Optional[str] = None) -> dict:
    event_id = new_id()
    event_at = _now(as_of).isoformat()
    conn.execute(
        """
        INSERT INTO outreach_events (id, message_id, event_type, event_at, detail, next_action, is_simulated, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (event_id, message_id, event_type, event_at, detail, next_action, now_iso()),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM outreach_events WHERE id = ?", (event_id,)).fetchone())


def _latest_event(conn: sqlite3.Connection, message_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM outreach_events WHERE message_id = ? ORDER BY event_at DESC, created_at DESC LIMIT 1",
        (message_id,),
    ).fetchone()
    return dict(row) if row else None


def simulate_send(conn: sqlite3.Connection, message_id: str, as_of: Optional[datetime] = None) -> dict:
    """1) Check for an existing 'simulated_sent' event FIRST -- if found, return
    {"status": "already_sent", ...} immediately, without touching the approval gate at all.
    This ordering is what makes repeated calls (including across a simulated process
    restart, since this reads from the DB, never in-memory state) safe: enforce_gate consumes
    (one-shot) the approval on success, so calling it again on an already-sent message would
    otherwise incorrectly raise ApprovalRequired instead of recognizing "already done."
    2) Revalidate (_revalidate_before_send) -- message still current/non-superseded,
    recipient still eligible (not do-not-contact anywhere, no conflicting prior outreach).
    Raises before approval is touched or the adapter is invoked. 3) enforce_gate -- raises
    ApprovalRequired if missing or stale (edited/superseded since approval; a superseded
    message is also caught earlier and more specifically by step 2). 4) Insert the event (the
    partial unique index on outreach_events is a second layer against a race, not the primary
    mechanism -- step 1 is). 5) Simulate delivery, update status."""
    existing = conn.execute(
        "SELECT * FROM outreach_events WHERE message_id = ? AND event_type = 'simulated_sent'", (message_id,)
    ).fetchone()
    if existing:
        return {"status": "already_sent", "event": dict(existing)}

    msg = outreach_messages.get_message(conn, message_id)
    if msg is None:
        raise ValueError(f"no outreach message {message_id}")

    contact = outreach_contacts.get_contact(conn, msg["contact_id"])
    _revalidate_before_send(conn, msg, contact)

    current_hash = outreach_messages.hash_of(msg)
    approval_gates.enforce_gate(
        conn, outreach_messages.APPROVAL_ACTION, scope_type="outreach", scope_id=message_id, content_hash=current_hash,
    )

    delivery = outreach_delivery.simulate_delivery(contact, msg["channel"], msg["draft_text"], as_of=as_of)
    event = _insert_event(conn, message_id, "simulated_sent", as_of, detail=delivery.label)
    conn.execute("UPDATE outreach_messages SET status = 'simulated_sent', updated_at = ? WHERE id = ?", (now_iso(), message_id))
    conn.commit()
    return {"status": "sent", "event": event, "delivery": delivery}


def record_reply(conn: sqlite3.Connection, message_id: str, sentiment: str, as_of: Optional[datetime] = None, detail: str = "") -> dict:
    if sentiment not in ("positive", "negative", "uncertain"):
        raise ValueError(f"unknown sentiment {sentiment!r}")

    if sentiment == "positive":
        return _insert_event(conn, message_id, "response_positive", as_of, detail=detail, next_action="schedule_followup_conversation")
    if sentiment == "negative":
        event = _insert_event(conn, message_id, "response_negative", as_of, detail=detail, next_action="suppress_further_outreach")
        msg = outreach_messages.get_message(conn, message_id)
        contact = outreach_contacts.get_contact(conn, msg["contact_id"])
        outreach_contacts.mark_do_not_contact_by_person_key(
            conn, contact["person_key"], "declined outreach / asked not to be contacted"
        )
        return event
    return _insert_event(conn, message_id, "response_uncertain", as_of, detail=detail, next_action="manual_reconciliation_required")


def reconcile_uncertain_response(conn: sqlite3.Connection, message_id: str, resolved_sentiment: str, as_of: Optional[datetime] = None, detail: str = "") -> dict:
    """The ONLY way out of response_uncertain -- records a 'reconciled' event, then defers to
    record_reply's normal positive/negative handling. Never auto-guessed."""
    if resolved_sentiment not in ("positive", "negative"):
        raise ValueError("reconciliation must resolve to 'positive' or 'negative', never 'uncertain' again")
    _insert_event(conn, message_id, "reconciled", as_of, detail=detail or f"resolved as {resolved_sentiment}")
    return record_reply(conn, message_id, resolved_sentiment, as_of=as_of, detail=detail)


_TERMINAL_REPLY_REASONS = {
    "response_positive": "a positive reply has already been received",
    "response_negative": "outreach was suppressed after a negative reply",
    "response_uncertain": "an uncertain reply requires reconciliation before any follow-up",
}


def check_followup_due(conn: sqlite3.Connection, message_id: str, as_of: Optional[datetime] = None) -> dict:
    """Evaluates the CURRENT state -- the latest event, not "has a follow-up ever been
    suggested at any point in history" -- before ever returning a follow-up as due. This is
    the fix for a real bug: checking "does a followup_suggested event exist anywhere" before
    checking what happened *after* it meant a reply arriving after a follow-up was suggested
    never cancelled that follow-up -- check_followup_due kept reporting the stale suggestion
    as still due even once a reply (positive, negative, or uncertain) had since arrived. The
    old followup_suggested event row is never deleted (history is preserved), it's just no
    longer treated as the actionable state once something newer has happened.

    Only suggests a NEW follow-up if the latest event is still exactly 'simulated_sent' (no
    reply, no follow-up already suggested) and enough business days have passed. If a
    followup_suggested event IS the latest event, returns that same one instead of creating a
    second -- this is the entire "at most one, never repeated" mechanism, scoped correctly to
    "latest," not "ever.\""""
    events = [dict(e) for e in conn.execute(
        "SELECT * FROM outreach_events WHERE message_id = ? ORDER BY event_at, created_at", (message_id,)
    ).fetchall()]
    if not events:
        return {"due": False, "reason": "not sent yet"}

    latest = events[-1]

    if latest["event_type"] in _TERMINAL_REPLY_REASONS:
        return {"due": False, "reason": _TERMINAL_REPLY_REASONS[latest["event_type"]], "next_action": latest["next_action"]}

    if latest["event_type"] == "followup_suggested":
        return {"due": True, "event": latest, "already_suggested": True}

    if latest["event_type"] != "simulated_sent":
        # e.g. 'reconciled' -- record_reply always follows it in the same call, so this is
        # only reachable defensively, never in the normal reconcile_uncertain_response flow.
        return {"due": False, "reason": f"latest event is {latest['event_type']!r}, not awaiting a reply"}

    sent_at = datetime.fromisoformat(latest["event_at"])
    now = _now(as_of)
    if business_days_between(sent_at, now) < BUSINESS_DAYS_MIN:
        return {"due": False, "reason": "follow-up window has not elapsed yet"}

    event = _insert_event(
        conn, message_id, "followup_suggested", as_of,
        detail=f"no response after {BUSINESS_DAYS_MIN}+ business days", next_action="send_one_followup",
    )
    return {"due": True, "event": event, "already_suggested": False}


def business_days_between(start: datetime, end: datetime) -> int:
    """Plain Mon-Fri counter, no holiday calendar -- sufficient for a 5-7 business day
    follow-up window."""
    if end <= start:
        return 0
    count = 0
    cursor = start
    one_day = timedelta(days=1)
    while cursor.date() < end.date():
        cursor += one_day
        if cursor.weekday() < 5:
            count += 1
    return count


def latest_status(conn: sqlite3.Connection, message_id: str) -> dict:
    latest = _latest_event(conn, message_id)
    msg = outreach_messages.get_message(conn, message_id)
    return {
        "message_id": message_id,
        "status": msg["status"] if msg else None,
        "last_event_type": latest["event_type"] if latest else None,
        "last_event_at": latest["event_at"] if latest else None,
        "next_action": latest["next_action"] if latest else None,
    }
