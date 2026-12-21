"""Outreach contact records (2026-09-11, outreach workflow MVP). Contacts are imported per
listing (fixtures or a small manual list in this phase -- no automated discovery, no live
LinkedIn integration), capped at 3 per listing per the spec. `person_key` is what lets the
SAME real person recurring across different listings be recognized as one person for
duplicate-outreach and do-not-contact purposes, without a separate listing-independent
contacts table -- a per-listing row's `person_key` is enough to join across listings when
needed (see `prior_outreach_for_person`).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Optional

from app.tasks.models import new_id, now_iso

FIXTURES_PATH = Path(__file__).parent / "fixtures" / "mock_outreach_contacts.json"
MAX_CONTACTS_PER_LISTING = 3
CATEGORIES = frozenset({"existing_connection", "recruiter", "hiring_manager", "teammate"})


class TooManyContacts(ValueError):
    pass


class UnknownContactCategory(ValueError):
    pass


def load_candidate_contacts() -> dict[str, list[dict]]:
    """Keyed by requisition_id, mirroring sourcing.load_candidate_listings's fixture shape."""
    return json.loads(FIXTURES_PATH.read_text())


def _person_key(name: str, employer: str) -> str:
    return f"{(name or '').strip().lower()}|{(employer or '').strip().lower()}"


def _hydrate(row: sqlite3.Row) -> dict:
    return dict(row)


def import_contacts(conn: sqlite3.Connection, listing_id: str, contacts: list[dict]) -> list[dict]:
    """Inserts up to MAX_CONTACTS_PER_LISTING contact rows for a listing. Raises
    TooManyContacts above the cap, UnknownContactCategory for an unrecognized category --
    fail closed rather than silently truncating or guessing."""
    if len(contacts) > MAX_CONTACTS_PER_LISTING:
        raise TooManyContacts(
            f"got {len(contacts)} contacts, max {MAX_CONTACTS_PER_LISTING} per listing"
        )
    created = []
    for contact in contacts:
        category = contact["category"]
        if category not in CATEGORIES:
            raise UnknownContactCategory(f"{category!r} is not a recognized contact category")
        contact_id = new_id()
        conn.execute(
            """
            INSERT INTO outreach_contacts (
                id, listing_id, person_key, name, role, employer, profile_reference, category,
                relationship_evidence, employment_verified_at, employment_confidence,
                personally_known, do_not_contact, do_not_contact_reason, is_fixture, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contact_id, listing_id, _person_key(contact["name"], contact["employer"]),
                contact["name"], contact.get("role"), contact["employer"],
                contact.get("profile_reference"), category, contact.get("relationship_evidence"),
                contact.get("employment_verified_at"), contact.get("employment_confidence", "unknown"),
                int(bool(contact.get("personally_known", False))),
                int(bool(contact.get("do_not_contact", False))), contact.get("do_not_contact_reason"),
                int(bool(contact.get("is_fixture", True))), now_iso(),
            ),
        )
        created.append(contact_id)
    conn.commit()
    return get_contacts_for_listing(conn, listing_id)


def get_contacts_for_listing(conn: sqlite3.Connection, listing_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM outreach_contacts WHERE listing_id = ? ORDER BY created_at", (listing_id,)
    ).fetchall()
    return [_hydrate(r) for r in rows]


def get_contact(conn: sqlite3.Connection, contact_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM outreach_contacts WHERE id = ?", (contact_id,)).fetchone()
    return _hydrate(row) if row else None


def mark_do_not_contact(conn: sqlite3.Connection, contact_id: str, reason: str) -> dict:
    conn.execute(
        "UPDATE outreach_contacts SET do_not_contact = 1, do_not_contact_reason = ? WHERE id = ?",
        (reason, contact_id),
    )
    conn.commit()
    contact = get_contact(conn, contact_id)
    if contact is None:
        raise ValueError(f"no outreach contact {contact_id}")
    return contact


def mark_do_not_contact_by_person_key(conn: sqlite3.Connection, person_key: str, reason: str) -> int:
    """Applies do-not-contact to EVERY row sharing this person_key, across every listing --
    used after a decline/negative reply so the same real person is protected everywhere they
    were proposed as a contact, not just on the listing where they replied."""
    cur = conn.execute(
        "UPDATE outreach_contacts SET do_not_contact = 1, do_not_contact_reason = ? WHERE person_key = ?",
        (reason, person_key),
    )
    conn.commit()
    return cur.rowcount


def is_do_not_contact_by_person_key(conn: sqlite3.Connection, person_key: str) -> bool:
    """True if ANY contact row sharing this person_key -- on any listing -- is currently
    do_not_contact, not just the specific row a caller happens to be holding. A row created
    for a new opportunity after a decline elsewhere starts do_not_contact=0 from its own
    imported data (mark_do_not_contact_by_person_key only reaches rows that already existed
    at decline time), so a send-time check must look at every row sharing the key, not trust
    a single row's own flag."""
    row = conn.execute(
        "SELECT 1 FROM outreach_contacts WHERE person_key = ? AND do_not_contact = 1 LIMIT 1", (person_key,)
    ).fetchone()
    return row is not None


def prior_outreach_for_person(conn: sqlite3.Connection, person_key: str) -> list[dict]:
    """Joins outreach_messages+outreach_events by person_key ACROSS EVERY LISTING -- the
    explicit cross-opportunity duplicate-outreach check the spec requires. Returns one row
    per (message, event) pair already recorded for this real person, regardless of which
    listing proposed them."""
    rows = conn.execute(
        """
        SELECT oc.listing_id, om.id AS message_id, oe.event_type, oe.event_at
        FROM outreach_contacts oc
        JOIN outreach_messages om ON om.contact_id = oc.id
        JOIN outreach_events oe ON oe.message_id = om.id
        WHERE oc.person_key = ? AND oe.event_type IN ('simulated_sent', 'response_positive', 'response_negative', 'response_uncertain')
        ORDER BY oe.event_at
        """,
        (person_key,),
    ).fetchall()
    return [dict(r) for r in rows]
