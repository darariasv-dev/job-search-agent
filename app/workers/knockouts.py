"""Knock-out pre-scan for application-form screening questions (2026-09-28, idea ported from
career-ops's apply mode). Some form questions silently auto-reject a candidate on one
answer: years of experience, degree level, work authorization/sponsorship, onsite days,
relocation, clearance, citizenship. The field mapper (mock or model) may treat those as
"standard yes/no eligibility fields" and auto-fill a guess. This module is the deterministic,
zero-model-call backstop that runs on the mapper's output BEFORE any value reaches the
browser: every field matching a knock-out category is pulled out of auto-fill and handed to
the user as `needs_knockout_review`, with the reason it may auto-reject.

The one category that stays auto-fillable is work authorization/sponsorship, and only when
the user's own experience_profile.work_authorization states both "authorized" and "no
sponsorship" AND the mapper's filled value agrees with it (yes to authorized, no to
sponsorship) -- that answer is on file and favorable, not a guess. Everything else is the
user's call per application. The model never picks a knock-out answer.

Degree questions always go to the user; nothing about education is inferred.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Optional

FIELD_OUTCOME_KNOCKOUT_REVIEW = "needs_knockout_review"

CATEGORY_SPONSORSHIP = "sponsorship"
CATEGORY_WORK_AUTHORIZATION = "work_authorization"
CATEGORY_YEARS = "years_of_experience"
CATEGORY_DEGREE = "degree"
CATEGORY_ONSITE = "onsite"
CATEGORY_RELOCATION = "relocation"
CATEGORY_CLEARANCE = "clearance"
CATEGORY_CITIZENSHIP = "citizenship"

# Order matters: the first matching category wins ("visa sponsorship" is sponsorship, not
# work authorization; "relocate to work onsite" is relocation).
_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    (CATEGORY_SPONSORSHIP, re.compile(r"sponsor|\bvisa\b|\bh-?1b\b")),
    (CATEGORY_WORK_AUTHORIZATION, re.compile(r"authori[sz]ed to work|work authori[sz]ation|legally (?:able|eligible|authori[sz]ed)|eligible to work|right to work")),
    (CATEGORY_CLEARANCE, re.compile(r"clearance")),
    (CATEGORY_CITIZENSHIP, re.compile(r"citizen")),
    (CATEGORY_RELOCATION, re.compile(r"relocat")),
    (CATEGORY_ONSITE, re.compile(r"on-?site|in[- ]office|in the office|days (?:per|a|each) week|commut|hybrid")),
    (CATEGORY_YEARS, re.compile(r"\d+\s*\+?\s*(?:or more\s+)?years?|years? of (?:professional |relevant |related )?experience")),
    (CATEGORY_DEGREE, re.compile(r"degree|bachelor|master'?s|\bph\.?d\b|doctorate|\bmba\b|\bb\.?s\.?\b|\bm\.?s\.?\b|education|diploma|graduat|\bgpa\b|enrolled|student")),
)

_ADVANCED_DEGREE = re.compile(r"master|\bph\.?d\b|doctorate|\bmba\b|\bm\.?s\.?\b|graduate degree|advanced degree")
_YEARS_NUMBER = re.compile(r"(\d+)\s*\+?\s*(?:or more\s+)?years?")


def detect_category(label: Optional[str]) -> Optional[str]:
    text = (label or "").lower()
    for category, pattern in _PATTERNS:
        if pattern.search(text):
            return category
    return None


def _experience_profile(conn: sqlite3.Connection) -> dict:
    try:
        row = conn.execute(
            "SELECT work_authorization, max_office_days_per_week, relocation_possible FROM experience_profile LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return {}
    return dict(row) if row else {}


def _authorization_on_file(profile: dict) -> bool:
    text = (profile.get("work_authorization") or "").lower()
    return "authorized" in text and "no sponsorship" in text


_EXACT_YES = re.compile(r"^\s*yes\s*\.?\s*$", re.IGNORECASE)
_EXACT_NO = re.compile(r"^\s*no\s*\.?\s*$", re.IGNORECASE)
# A question phrased in the negative inverts which answer is favorable ("able to work
# WITHOUT sponsorship?" wants "Yes") -- never auto-cleared; the user answers it.
_INVERTED_POLARITY = re.compile(r"\bwithout\b|\bnot\b|\bno longer\b|\bn't\b")
_NAMES_THE_US = re.compile(r"united states|\bu\.s\.a?\.?|\busa\b|\bus\b|\bamerica\b")


def _matches_profile(category: str, label: str, value) -> bool:
    """True only when the mapper's value is exactly the answer an on-file 'authorized, no
    sponsorship' profile gives to a plainly phrased question: "Yes" to US work authorization
    (the label must name the US), "No" to sponsorship (the label must not name another
    country). Negatively phrased labels, free-text or hedged values ("N/A", "I am not
    authorized") are never trusted."""
    from app.tools import job_boards

    text = "" if value is None else str(value)
    lowered = label.lower()
    if _INVERTED_POLARITY.search(lowered) or job_boards.detect_non_us_country(lowered):
        return False
    if category == CATEGORY_WORK_AUTHORIZATION:
        return bool(_NAMES_THE_US.search(lowered)) and bool(_EXACT_YES.match(text))
    return bool(_EXACT_NO.match(text))


def review_reason(category: str, label: str, profile: dict, value=None, outcome: Optional[str] = None) -> Optional[str]:
    """None when the field may keep the mapper's outcome; otherwise the user-facing reason."""
    if category in (CATEGORY_SPONSORSHIP, CATEGORY_WORK_AUTHORIZATION):
        if _authorization_on_file(profile) and outcome == "auto_filled" and _matches_profile(category, label, value):
            return None
        return ("work authorization/sponsorship screening question and the filled answer doesn't clearly match "
                "your profile's 'authorized, no sponsorship' -- a wrong answer auto-rejects; confirm it yourself")
    if category == CATEGORY_YEARS:
        m = _YEARS_NUMBER.search(label.lower())
        asked = f"asks for {m.group(1)}+ years" if m else "asks about years of experience"
        return f"knock-out: {asked} -- a 'No' or a low number usually auto-rejects; answer it yourself"
    if category == CATEGORY_DEGREE:
        if _ADVANCED_DEGREE.search(label.lower()):
            return "knock-out: asks about an advanced degree -- answer it yourself"
        return "knock-out: degree requirement -- confirm the answer yourself"
    if category == CATEGORY_ONSITE:
        days = profile.get("max_office_days_per_week")
        limit = f" (your profile: at most {days} office days/week)" if days else ""
        return f"knock-out: onsite/office-attendance question{limit} -- your decision per role"
    if category == CATEGORY_RELOCATION:
        on_file = profile.get("relocation_possible")
        note = f" (your profile: relocation possible = {on_file})" if on_file else ""
        return f"knock-out: relocation question{note} -- your decision per role"
    if category == CATEGORY_CLEARANCE:
        return "knock-out: security clearance question -- answer it yourself"
    if category == CATEGORY_CITIZENSHIP:
        return "knock-out: citizenship question -- answer it yourself"
    return None


def apply_knockout_prescan(conn: sqlite3.Connection, mappings: list[dict], protected_keywords: tuple = ()) -> list[dict]:
    """Mutates and returns `mappings` (form_filler field mappings). Any knock-out field not
    cleared by review_reason() becomes needs_knockout_review with value None, so
    form_filler never fills it. A field whose label contains one of `protected_keywords`
    (form_filler's EEO/legal-attestation list) keeps the mapper's classification -- it stays
    a needs_user_only consent -- except that an auto-filled knock-out with such wording is
    forced back to needs_user_only with no value."""
    profile = _experience_profile(conn)
    for mapping in mappings:
        label = mapping.get("field_label") or mapping.get("field_name") or ""
        category = detect_category(label)
        if any(k in label.lower() for k in protected_keywords):
            # EEO/legal/attestation wording: never re-labelled -- but never auto-filled
            # either. A mapper that auto-filled one ("Do you certify you have 5+ years?")
            # is sent back to needs_user_only with no value (review finding, 2026-09-28).
            if mapping.get("outcome") == "auto_filled" and category is not None:
                mapping["outcome"] = "needs_user_only"
                mapping["value"] = None
                mapping["knockout_category"] = category
                mapping["reason"] = "legal/attestation wording on a knock-out question -- yours to answer"
            continue
        if category is None:
            continue
        reason = review_reason(category, label, profile, value=mapping.get("value"), outcome=mapping.get("outcome"))
        if reason is None:
            continue
        mapping["outcome"] = FIELD_OUTCOME_KNOCKOUT_REVIEW
        mapping["value"] = None
        mapping["knockout_category"] = category
        mapping["reason"] = reason
    return mappings
