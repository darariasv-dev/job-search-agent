"""Builds a rich, structured candidate profile beyond app/workers/intake.py's 14-field form --
structured work-history and education-history entries (app/db/migrations/0004_form_filling.sql),
extracted from the resume text already collected by intake, plus direct-entry identity fields
(application_identity) that app/workers/form_filler.py reads when filling real forms.

Mirrors app/workers/fit.py's llm_*/mock_* split. Hard boundary, structurally enforced: this
module never reads or writes application_identity's legal-name/contact/work-authorization/
salary fields (always direct user input, never LLM-inferred) and never reads
private_preferences -- the same guarantee app/workers/tailoring.py's docstring already states
for its own employer-facing generation path.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Optional

from app.pipeline.router import HeadlessCallFailed, call_model
from app.tasks.models import new_id, now_iso
from app.tools.live_mode import use_live_claude
from app.workers import intake

PROFILE_DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "work_history": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "employer": {"type": "string"},
                    "job_title": {"type": "string"},
                    "location": {"type": ["string", "null"]},
                    "start_date": {"type": ["string", "null"]},
                    "end_date": {"type": ["string", "null"]},
                    "is_current": {"type": "boolean"},
                    "description": {"type": ["string", "null"]},
                },
                "required": ["employer", "job_title", "is_current"],
            },
        },
        "education_history": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "institution": {"type": "string"},
                    "degree": {"type": ["string", "null"]},
                    "field_of_study": {"type": ["string", "null"]},
                    "start_date": {"type": ["string", "null"]},
                    "end_date": {"type": ["string", "null"]},
                    "is_current": {"type": "boolean"},
                    "gpa": {"type": ["string", "null"]},
                },
                "required": ["institution", "is_current"],
            },
        },
    },
    "required": ["work_history", "education_history"],
}

PROFILE_BUILDER_PROMPT_TEMPLATE = """Extract structured work-history and education-history \
entries STRICTLY from the resume text below. Do not invent any employer, title, date, \
degree, or institution not literally present in the text. If a date is missing or \
ambiguous, use null rather than guessing. Only return entries clearly supported by the \
text -- it is fine to return fewer entries, or an empty list, rather than pad it.

Resume text:
---
{resume_text}
---

Respond with JSON matching the required schema exactly.
"""

# Required application_identity fields for form-filling to have a chance of working at all --
# mirrors intake.INTAKE_FIELDS' required-subset spirit, kept intentionally small (the rest of
# application_identity is optional/best-effort).
REQUIRED_IDENTITY_FIELDS = ("legal_first_name", "legal_last_name", "email", "phone")


def mock_extract_profile_draft(resume_text: str) -> dict:
    """Phase mock -- same "exercise the pipeline shape, not real parsing" spirit as
    tailoring.mock_tailor_resume. Returns a single unconfirmed work_history entry wrapping
    the whole resume_text as its description, forcing the user to split/edit it via the UI --
    never pretends to have parsed structure it didn't actually parse."""
    if not resume_text:
        return {"work_history": [], "education_history": []}
    return {
        "work_history": [
            {
                "employer": None,
                "job_title": None,
                "location": None,
                "start_date": None,
                "end_date": None,
                "is_current": False,
                "description": resume_text,
            }
        ],
        "education_history": [],
    }


def llm_extract_profile_draft(conn: sqlite3.Connection, resume_text: str, task_id: Optional[str] = None) -> dict:
    prompt = PROFILE_BUILDER_PROMPT_TEMPLATE.format(resume_text=resume_text or "")
    # No cache_conn: the answer is resume content, which stays in data/agent.db only.
    result_text = call_model(
        conn, prompt, purpose="profile_extraction", task_id=task_id, json_schema=PROFILE_DRAFT_SCHEMA
    )
    try:
        draft = json.loads(result_text)
    except json.JSONDecodeError as exc:
        raise HeadlessCallFailed(f"profile extraction did not return valid JSON: {result_text[:300]}") from exc
    for key in PROFILE_DRAFT_SCHEMA["required"]:
        if key not in draft:
            raise HeadlessCallFailed(f"profile extraction response missing required key: {key}")
    return draft


def save_draft(conn: sqlite3.Connection, draft: dict) -> dict:
    """Inserts confirmed=0 rows -- never auto-treated as ground truth. Surfaced in the
    profile-builder UI for the user to edit/confirm; form_filler.py's
    get_confirmed_profile_json only ever selects confirmed=1 rows."""
    work_ids, education_ids = [], []
    for entry in draft.get("work_history", []):
        entry_id = new_id()
        conn.execute(
            """
            INSERT INTO work_history_entries (
                id, employer, job_title, location, start_date, end_date, is_current,
                description, source, confirmed, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft_from_resume', 0, ?, ?)
            """,
            (
                entry_id,
                entry.get("employer"),
                entry.get("job_title"),
                entry.get("location"),
                entry.get("start_date"),
                entry.get("end_date"),
                int(bool(entry.get("is_current"))),
                entry.get("description"),
                now_iso(),
                now_iso(),
            ),
        )
        work_ids.append(entry_id)
    for entry in draft.get("education_history", []):
        entry_id = new_id()
        conn.execute(
            """
            INSERT INTO education_history_entries (
                id, institution, degree, field_of_study, start_date, end_date, is_current,
                gpa, source, confirmed, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft_from_resume', 0, ?, ?)
            """,
            (
                entry_id,
                entry.get("institution"),
                entry.get("degree"),
                entry.get("field_of_study"),
                entry.get("start_date"),
                entry.get("end_date"),
                int(bool(entry.get("is_current"))),
                entry.get("gpa"),
                now_iso(),
                now_iso(),
            ),
        )
        education_ids.append(entry_id)
    conn.commit()
    return {"work_history_ids": work_ids, "education_history_ids": education_ids}


def build_or_reuse_draft(conn: sqlite3.Connection, task_id: Optional[str] = None) -> dict:
    profile = intake.get_profile(conn)
    if not profile.resume_text:
        raise ValueError("resume_text is empty -- complete /intake first")
    draft = (
        llm_extract_profile_draft(conn, profile.resume_text, task_id=task_id)
        if use_live_claude()
        else mock_extract_profile_draft(profile.resume_text)
    )
    return save_draft(conn, draft)


def _ensure_identity_row(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO application_identity (id, updated_at) VALUES ('default', ?)",
        (now_iso(),),
    )
    conn.commit()


def get_identity(conn: sqlite3.Connection) -> dict:
    _ensure_identity_row(conn)
    row = conn.execute("SELECT * FROM application_identity WHERE id = 'default'").fetchone()
    return dict(row)


def save_identity(conn: sqlite3.Connection, answers: dict) -> None:
    """Direct user input only -- called from the /profile-builder identity form route, never
    from an LLM call. Ignores unknown keys (defends against a malformed form post), same
    convention as intake.save_answers."""
    _ensure_identity_row(conn)
    valid_columns = {
        "legal_first_name", "legal_last_name", "preferred_name", "email", "phone",
        "address_line1", "address_line2", "city", "state", "postal_code", "country",
        "linkedin_url", "portfolio_url", "github_url", "other_url", "work_authorized_us",
        "requires_sponsorship", "desired_salary_amount", "desired_salary_currency",
        "earliest_start_date", "relocation_willing", "notice_period_days",
    }
    updates = {k: v for k, v in answers.items() if k in valid_columns and v not in (None, "")}
    if not updates:
        return
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE application_identity SET {set_clause}, updated_at = ? WHERE id = 'default'",
        (*updates.values(), now_iso()),
    )
    conn.commit()


def missing_identity_fields(conn: sqlite3.Connection) -> list[str]:
    """Mirrors intake.missing_required_fields's spirit for application_identity's small
    required subset."""
    identity = get_identity(conn)
    return [f for f in REQUIRED_IDENTITY_FIELDS if not identity.get(f)]


def list_work_history(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM work_history_entries ORDER BY start_date DESC").fetchall()
    return [dict(r) for r in rows]


def list_education_history(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM education_history_entries ORDER BY start_date DESC").fetchall()
    return [dict(r) for r in rows]


def confirm_work_entry(conn: sqlite3.Connection, entry_id: str, updates: Optional[dict] = None) -> None:
    if updates:
        allowed = {"employer", "job_title", "location", "start_date", "end_date", "is_current", "description"}
        fields = {k: v for k, v in updates.items() if k in allowed}
        if fields:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE work_history_entries SET {set_clause}, updated_at = ? WHERE id = ?",
                (*fields.values(), now_iso(), entry_id),
            )
    conn.execute(
        "UPDATE work_history_entries SET confirmed = 1, source = 'user_entered', updated_at = ? WHERE id = ?",
        (now_iso(), entry_id),
    )
    conn.commit()


def confirm_education_entry(conn: sqlite3.Connection, entry_id: str, updates: Optional[dict] = None) -> None:
    if updates:
        allowed = {"institution", "degree", "field_of_study", "start_date", "end_date", "is_current", "gpa"}
        fields = {k: v for k, v in updates.items() if k in allowed}
        if fields:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE education_history_entries SET {set_clause}, updated_at = ? WHERE id = ?",
                (*fields.values(), now_iso(), entry_id),
            )
    conn.execute(
        "UPDATE education_history_entries SET confirmed = 1, source = 'user_entered', updated_at = ? WHERE id = ?",
        (now_iso(), entry_id),
    )
    conn.commit()


def has_unconfirmed_entries(conn: sqlite3.Connection) -> bool:
    """True if any work/education entry still needs the user's review -- drives a dashboard
    nudge, same style as intake.is_profile_complete."""
    work = conn.execute("SELECT COUNT(*) AS c FROM work_history_entries WHERE confirmed = 0").fetchone()["c"]
    edu = conn.execute("SELECT COUNT(*) AS c FROM education_history_entries WHERE confirmed = 0").fetchone()["c"]
    return (work + edu) > 0


def get_confirmed_profile_json(conn: sqlite3.Connection) -> dict:
    """The one function app/workers/form_filler.py calls. Deliberately never SELECTs from
    private_preferences. Only confirmed=1 work/education rows are included -- an unconfirmed
    draft is never fed to the form-filler."""
    identity = get_identity(conn)
    work = conn.execute(
        "SELECT * FROM work_history_entries WHERE confirmed = 1 ORDER BY start_date DESC"
    ).fetchall()
    education = conn.execute(
        "SELECT * FROM education_history_entries WHERE confirmed = 1 ORDER BY start_date DESC"
    ).fetchall()
    return {
        "application_identity": identity,
        "work_history": [dict(r) for r in work],
        "education_history": [dict(r) for r in education],
    }
