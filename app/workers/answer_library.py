"""A provenance-tracked, MEANING-keyed reusable answer library — distinct from
app/workers/profile_builder.py's application_identity (the single mutable source of truth for
identity-shaped facts) and from app/workers/submission.py's application_packages (a frozen
snapshot bound to one specific approval). This module is the middle layer: a cross-application
cache of answers to open-ended questions, matched by MEANING, never by keyword similarity --
two questions can share keywords and still need different answers.

QUESTION_MEANINGS is a closed, fixed set defined here in Python, not free text a caller can
invent -- this is what structurally keeps current residence, planned residence, and move date
distinct (the user named this exact confusion risk), and what structurally excludes anything
EEO/demographic/consent/signature-shaped, since no meaning for those exists in this enum.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from app.tasks.models import new_id, now_iso
from app.tools import redaction

QUESTION_MEANING_CURRENT_RESIDENCE = "current_residence_city_state"
QUESTION_MEANING_PLANNED_RESIDENCE = "planned_residence_city_state"
QUESTION_MEANING_PLANNED_MOVE_DATE = "planned_move_date"
QUESTION_MEANING_WORK_LOCATION_AVAILABILITY = "work_location_availability"
QUESTION_MEANING_DESIRED_SALARY = "desired_salary_amount"
QUESTION_MEANING_EARLIEST_START_DATE = "earliest_start_date"
QUESTION_MEANING_NOTICE_PERIOD = "notice_period_days"

QUESTION_MEANINGS = frozenset(
    {
        QUESTION_MEANING_CURRENT_RESIDENCE,
        QUESTION_MEANING_PLANNED_RESIDENCE,
        QUESTION_MEANING_PLANNED_MOVE_DATE,
        QUESTION_MEANING_WORK_LOCATION_AVAILABILITY,
        QUESTION_MEANING_DESIRED_SALARY,
        QUESTION_MEANING_EARLIEST_START_DATE,
        QUESTION_MEANING_NOTICE_PERIOD,
    }
)

SOURCE_USER_PROVIDED = "user_provided"
SOURCE_APPLICATION_IDENTITY = "application_identity"
SOURCE_WORK_HISTORY = "work_history_entries"
SOURCE_DERIVED_FROM_CONFIRMATION = "derived_from_user_confirmation"


class UnknownQuestionMeaning(ValueError):
    pass


def save_answer(
    conn: sqlite3.Connection,
    question_meaning: str,
    answer_value: str,
    source: str,
    effective_date: Optional[str] = None,
    expires_at: Optional[str] = None,
    notes: Optional[str] = None,
) -> str:
    """Never overwrites -- a new row supersedes the previous one via superseded_by, same
    "new row per version, never mutate history" convention used throughout this codebase
    (fit_assessments, form_fill_records, resume_versions)."""
    if question_meaning not in QUESTION_MEANINGS:
        raise UnknownQuestionMeaning(f"{question_meaning!r} is not a recognized question meaning")

    redaction.scan_and_raise(conn, answer_value, f"approved answer for {question_meaning}")

    previous = conn.execute(
        "SELECT id FROM approved_answers WHERE question_meaning = ? AND superseded_by IS NULL "
        "ORDER BY approved_at DESC LIMIT 1",
        (question_meaning,),
    ).fetchone()

    answer_id = new_id()
    conn.execute(
        """
        INSERT INTO approved_answers (
            id, question_meaning, answer_value, source, approved_at, effective_date,
            expires_at, notes, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (answer_id, question_meaning, answer_value, source, now_iso(), effective_date, expires_at, notes, now_iso()),
    )
    if previous:
        conn.execute("UPDATE approved_answers SET superseded_by = ? WHERE id = ?", (answer_id, previous["id"]))
    conn.commit()
    return answer_id


def get_approved_answer(conn: sqlite3.Connection, question_meaning: str) -> Optional[dict]:
    """Returns the current (non-superseded, non-expired) answer for a meaning, or None. Never
    matched by keyword similarity -- the caller must already know the exact meaning."""
    if question_meaning not in QUESTION_MEANINGS:
        return None
    row = conn.execute(
        "SELECT * FROM approved_answers WHERE question_meaning = ? AND superseded_by IS NULL "
        "ORDER BY approved_at DESC LIMIT 1",
        (question_meaning,),
    ).fetchone()
    if row is None:
        return None
    if row["expires_at"] and row["expires_at"] < now_iso():
        return None
    return dict(row)
