"""Deterministic liveness check for a listing's application_link -- distinguishes "confirmed
closed" from "inaccessible" from "verified active." No Claude call for the common case: this
is exactly the kind of check that should be ordinary code, not a model call, per the user's
own "run ordinary software whenever reasoning is unnecessary" instruction.

Confirmed live, 2026-09-10: a bare HTTP 404 is NOT proof a listing is closed -- it could be a
transient block, a redirect issue, or a network hiccup. Only a page whose body actually says
the role is gone counts as verified_closed; everything else that isn't a clean 200 is
inaccessible, not closed. Reused as the pre-check in app/workers/form_filler.py before a
browser ever launches, and via a user-triggered re-check route in app/web/main.py.
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import httpx

from app.tasks.models import now_iso

STATUS_VERIFIED_ACTIVE = "verified_active"
STATUS_VERIFIED_CLOSED = "verified_closed"
STATUS_INACCESSIBLE = "inaccessible"
STATUS_PARSE_FAILURE = "parse_failure"

REQUEST_TIMEOUT_SECONDS = 15

# Freshness/ghost-job policy (2026-09-11 repair, gap-register G8): an evergreen "always
# hiring" req or a stale listing shouldn't dominate a shortlist or silently absorb a real
# submission slot. Two independent thresholds, both configurable:
FRESHNESS_FRESH = "fresh"
FRESHNESS_EVERGREEN_SUSPECT = "evergreen_suspect"
FRESHNESS_UNKNOWN_POSTED_DATE = "unknown_posted_date"

DEFAULT_MAX_POSTING_AGE_DAYS = 45
DEFAULT_EVERGREEN_SUSPECT_AFTER_DAYS = 120


def max_posting_age_days() -> int:
    return int(os.environ.get("AGENT_LISTING_MAX_AGE_DAYS", str(DEFAULT_MAX_POSTING_AGE_DAYS)))


def evergreen_suspect_after_days() -> int:
    return int(os.environ.get("AGENT_EVERGREEN_SUSPECT_AFTER_DAYS", str(DEFAULT_EVERGREEN_SUSPECT_AFTER_DAYS)))


def _parse_posted_at(posted_at: Optional[str]) -> Optional[datetime]:
    if not posted_at:
        return None
    try:
        parsed = datetime.fromisoformat(posted_at)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def posting_age_days(posted_at: Optional[str], as_of: Optional[datetime] = None) -> Optional[int]:
    """None when posted_at is missing or unparseable -- an unknown age is never treated as
    stale, same "unresolved, never silently narrowed" posture this codebase already applies
    to missing salary/eligibility data."""
    parsed = _parse_posted_at(posted_at)
    if parsed is None:
        return None
    now = as_of or datetime.now(timezone.utc)
    return (now - parsed).days


def is_too_old_for_discovery(posted_at: Optional[str], as_of: Optional[datetime] = None) -> bool:
    """Pure, deterministic -- no Claude call. Used by sourcing.deterministic_filter at
    ingest time (gap-register G8: "default max age 45 days at discovery"). A missing/
    unparseable posted_at is never rejected on this basis alone -- unknown isn't stale."""
    age = posting_age_days(posted_at, as_of)
    return age is not None and age > max_posting_age_days()


def classify_freshness(posted_at: Optional[str], as_of: Optional[datetime] = None) -> str:
    """Pure, deterministic. FRESHNESS_EVERGREEN_SUSPECT flags a listing that has stayed
    "open" well past the discovery-time max-age cutover (gap-register G8: "flag employers
    whose reqs persist beyond 120 days") -- a signal to review, not an automatic exclusion;
    the listing may simply be a real, ongoing req at a company with informal posting hygiene."""
    age = posting_age_days(posted_at, as_of)
    if age is None:
        return FRESHNESS_UNKNOWN_POSTED_DATE
    if age > evergreen_suspect_after_days():
        return FRESHNESS_EVERGREEN_SUSPECT
    return FRESHNESS_FRESH

# Positive evidence of closure -- the page must actually say the role is gone, not merely
# return a non-200. Lowercased substring match, same marker-list pattern as
# app/workers/source_trust.py's domain lists. "we couldn't find anything here" is Lever's own
# 404 body text, confirmed live 2026-09-10.
_CLOSED_MARKERS = (
    "no longer accepting applications",
    "position has been filled",
    "this job is no longer available",
    "job posting has expired",
    "we couldn't find anything here",
    "this position is closed",
    "job not found",
)


@dataclass
class VerificationResult:
    status: str
    evidence: str
    checked_at: str


def verify_listing(application_link: str) -> VerificationResult:
    """Never raises -- a network failure or timeout is `inaccessible`, not `verified_closed`.
    A non-200 response is only `verified_closed` if its body contains a known closure marker;
    a bare 404 with no marker text is `inaccessible`."""
    try:
        resp = httpx.get(
            application_link,
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; job-search-assistant/1.0)"},
        )
    except httpx.RequestError as exc:
        return VerificationResult(STATUS_INACCESSIBLE, f"request failed: {exc}", now_iso())

    body_lower = (resp.text or "").lower()
    matched_marker = next((m for m in _CLOSED_MARKERS if m in body_lower), None)

    if matched_marker:
        return VerificationResult(
            STATUS_VERIFIED_CLOSED, f"HTTP {resp.status_code}, matched '{matched_marker}'", now_iso()
        )
    if resp.status_code == 200:
        return VerificationResult(STATUS_VERIFIED_ACTIVE, f"HTTP {resp.status_code}, no closure marker found", now_iso())
    return VerificationResult(STATUS_INACCESSIBLE, f"HTTP {resp.status_code}, no closure marker found", now_iso())


def record_verification(conn: sqlite3.Connection, listing_id: str, result: VerificationResult) -> None:
    conn.execute(
        "UPDATE listings SET last_verified_at = ?, last_verified_status = ? WHERE id = ?",
        (result.checked_at, result.status, listing_id),
    )
    conn.commit()
