"""Contact ranking (2026-09-11, outreach workflow MVP). Evidence-weighted, not a rigid
unconditional category order: a genuine existing connection normally outranks a recruiter,
who normally outranks a hiring manager, who normally outranks a teammate -- but a category
alone proves nothing ("works at the company" or "a shared former employer" alone is not
evidence of responsibility for THIS opening or of a personal relationship), so a
well-evidenced lower-category contact can and should outrank a weakly-evidenced higher one.
This is a heuristic scoring function, not a certainty -- documented as such, same posture as
app/tools/fabrication_lint.py's token heuristic.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from app.tasks.models import new_id, now_iso
from app.workers import outreach_contacts

CATEGORY_WEIGHTS = {
    "existing_connection": 40,
    "recruiter": 35,
    "hiring_manager": 30,
    "teammate": 20,
}
STALE_AFTER_DAYS = 180
MIN_SCORE_THRESHOLD = 15
_SPECIFIC_EVIDENCE_MIN_LENGTH = 20

_PAREN_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")

_PURPOSE_BY_CATEGORY = {
    "recruiter": "ask what's driving this specific opening and what they're prioritizing in a candidate",
    "hiring_manager": "ask about a priority stated in the posting",
    "teammate": "ask a focused question about the actual day-to-day work",
    "existing_connection": "ask for team context or whether an introduction makes sense",
}


@dataclass
class ContactScore:
    contact_id: str
    name: str
    category: str
    excluded_reason: Optional[str]
    stale_flag: bool
    evidence_multiplier: float
    total_score: float
    rationale: str


def _normalize_employer(name: str) -> str:
    """Strips a trailing "(...)" annotation (fixtures carry "(sample data — not a real
    employer)" on both sides) before comparing, so real-world data without that convention
    still compares correctly."""
    return _PAREN_SUFFIX_RE.sub("", name or "").strip().lower()


def _parse_date(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def score_contact(contact: dict, listing: dict, prior_outreach: list[dict], as_of: Optional[datetime] = None) -> ContactScore:
    as_of = as_of or datetime.now(timezone.utc)
    category = contact["category"]

    if _normalize_employer(contact["employer"]) != _normalize_employer(listing["employer"]):
        return ContactScore(contact["id"], contact["name"], category, "employer mismatch", False, 0.0, 0.0, "employer does not match this opportunity's employer")

    if contact.get("do_not_contact"):
        reason = f"do-not-contact: {contact.get('do_not_contact_reason') or 'flagged'}"
        return ContactScore(contact["id"], contact["name"], category, reason, False, 0.0, 0.0, reason)

    if prior_outreach:
        other_listings = {p["listing_id"] for p in prior_outreach if p["listing_id"] != listing["id"]}
        if other_listings:
            reason = f"already contacted about a different opportunity (listing {next(iter(other_listings))})"
        else:
            reason = "already contacted about this opportunity"
        return ContactScore(contact["id"], contact["name"], category, reason, False, 0.0, 0.0, reason)

    evidence = (contact.get("relationship_evidence") or "").strip()
    specific_evidence = len(evidence) > _SPECIFIC_EVIDENCE_MIN_LENGTH
    multiplier = 0.3
    if specific_evidence:
        multiplier += 0.4
    if contact.get("personally_known"):
        multiplier += 0.3
    multiplier = min(multiplier, 1.0)

    stale = False
    confidence = contact.get("employment_confidence") or "unknown"
    if confidence == "uncertain":
        stale = True
    else:
        verified_at = _parse_date(contact.get("employment_verified_at"))
        if verified_at is None or (as_of - verified_at).days > STALE_AFTER_DAYS:
            stale = True
    if stale:
        multiplier *= 0.7

    total = round(CATEGORY_WEIGHTS.get(category, 0) * multiplier, 2)

    rationale_bits = [category.replace("_", " ")]
    rationale_bits.append("with specific, verified evidence" if specific_evidence else "with limited or generic evidence")
    if contact.get("personally_known"):
        rationale_bits.append("and personally known")
    if stale:
        rationale_bits.append("(employment info stale or uncertain)")
    rationale = " ".join(rationale_bits)

    return ContactScore(contact["id"], contact["name"], category, None, stale, round(multiplier, 2), total, rationale)


def rank_contacts(conn: sqlite3.Connection, listing_id: str, as_of: Optional[datetime] = None) -> dict:
    """Scores every contact for this listing, persists one outreach_selections row, and
    returns {"selection_id", "selected_contact_id", "rationale", "purpose", "rejected"}.
    selected_contact_id is None when no candidate clears MIN_SCORE_THRESHOLD -- "insufficient
    evidence to recommend a contact" -- and every candidate still appears in `rejected` with
    its real reason."""
    as_of = as_of or datetime.now(timezone.utc)
    listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
    contacts = outreach_contacts.get_contacts_for_listing(conn, listing_id)

    scores = []
    for contact in contacts:
        prior = outreach_contacts.prior_outreach_for_person(conn, contact["person_key"])
        scores.append(score_contact(contact, listing, prior, as_of=as_of))

    eligible = [s for s in scores if s.excluded_reason is None]
    selected: Optional[ContactScore] = None
    if eligible:
        best = max(eligible, key=lambda s: s.total_score)
        if best.total_score >= MIN_SCORE_THRESHOLD:
            selected = best

    rejected = []
    for s in scores:
        if selected is not None and s.contact_id == selected.contact_id:
            continue
        reason = s.excluded_reason or f"scored {s.total_score}, below confidence threshold ({MIN_SCORE_THRESHOLD})"
        rejected.append({"contact_id": s.contact_id, "name": s.name, "category": s.category, "score": s.total_score, "reason": reason})

    if selected is not None:
        rationale = f"Selected {selected.name} ({selected.category.replace('_', ' ')}) — {selected.rationale}."
        purpose = _PURPOSE_BY_CATEGORY.get(selected.category, "ask a clarifying question about the role")
        selected_contact_id = selected.contact_id
    else:
        rationale = "Insufficient evidence to recommend a contact — no candidate cleared the confidence threshold."
        purpose = None
        selected_contact_id = None

    selection_id = new_id()
    conn.execute(
        """
        INSERT INTO outreach_selections (
            id, listing_id, selected_contact_id, selection_rationale, selection_purpose,
            rejected_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (selection_id, listing_id, selected_contact_id, rationale, purpose, json.dumps(rejected), now_iso()),
    )
    conn.commit()

    return {
        "selection_id": selection_id,
        "selected_contact_id": selected_contact_id,
        "rationale": rationale,
        "purpose": purpose,
        "rejected": rejected,
    }
