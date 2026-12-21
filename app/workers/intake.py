"""Runtime intake: the questions the system asks the user before it can do anything useful,
per the user's own workflow spec section 2 (CLAUDE.md). These are answered once
and retained — the point is to never make the user repeat themselves.

Two separate stores, deliberately: `experience_profile` (employer-facing source of truth,
read by app/workers/tailoring.py) and `private_preferences` (read by nothing that generates
employer-facing text — see docs/security.md). A field's `target` says which table it writes
to; this is the structural enforcement of "never disclosed without explicit authorization."
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional

from app.tasks.models import now_iso

# Order matches the user's own spec (CLAUDE.md, section 2).
INTAKE_FIELDS = [
    dict(
        key="resume_text",
        prompt="Paste your current resume text, or a summary of work history, projects, "
        "accomplishments, certifications, and portfolio material.",
        field_type="textarea",
        target="experience_profile",
        required=True,
    ),
    dict(
        key="target_titles",
        prompt="Target job titles (comma-separated).",
        field_type="text",
        target="experience_profile",
        required=True,
    ),
    dict(
        key="industries",
        prompt="Target industries (comma-separated, optional).",
        field_type="text",
        target="experience_profile",
        required=False,
    ),
    dict(
        key="seniority",
        prompt="Target seniority level (e.g. mid, senior, staff).",
        field_type="text",
        target="experience_profile",
        required=True,
    ),
    dict(
        key="roles_to_avoid",
        prompt="Roles or types of work you want to avoid (optional).",
        field_type="text",
        target="experience_profile",
        required=False,
    ),
    dict(
        key="employment_type",
        prompt="Employment type: full-time, part-time, or contract.",
        field_type="text",
        target="experience_profile",
        required=True,
    ),
    dict(
        key="state_of_residence",
        prompt="Your state of residence (used for remote-eligibility matching).",
        field_type="text",
        target="experience_profile",
        required=True,
    ),
    dict(
        key="commute_tolerance_miles",
        prompt="Acceptable commuting distance to Raleigh, Charlotte, or DC (miles), "
        "if you'd consider a hybrid/on-site role at all.",
        field_type="text",
        target="experience_profile",
        required=False,
    ),
    dict(
        key="max_office_days_per_week",
        prompt="Maximum office days per week you'd accept for a hybrid role.",
        field_type="text",
        target="experience_profile",
        required=False,
    ),
    dict(
        key="relocation_possible",
        prompt="Is relocation possible? (yes/no)",
        field_type="text",
        target="experience_profile",
        required=False,
    ),
    dict(
        key="availability_hours",
        prompt="Your availability, preferred working hours, and any resulting schedule "
        "constraints. Describe the constraint itself (e.g. 'need afternoons off "
        "Tue/Thu'), not the reason behind it.",
        field_type="textarea",
        target="experience_profile",
        required=True,
    ),
    dict(
        key="travel_overtime_oncall_tolerance",
        prompt="Are occasional travel, overtime, or on-call duties acceptable?",
        field_type="textarea",
        target="experience_profile",
        required=False,
    ),
    dict(
        key="work_authorization",
        prompt="Work authorization / sponsorship needs / relevant clearance or licensing.",
        field_type="textarea",
        target="experience_profile",
        required=True,
    ),
    dict(
        key="search_frequency_and_volume",
        prompt="Preferred search frequency and application volume. Default: one search per "
        "weekday, up to five strong matches per digest.",
        field_type="text",
        target="experience_profile",
        required=False,
    ),
    dict(
        key="confidential_note",
        prompt="Private — never shown to employers. Any private context you "
        "want considered internally (e.g. 'need flexibility Tue/Thu afternoons'). "
        "Leave blank if none.",
        field_type="textarea",
        target="private_preferences",
        required=False,
    ),
    dict(
        key="confidential_name",
        prompt="Private — never shown to employers. A name (person, organization) that must "
        "never appear in generated text; the confidentiality scanner blocks any artifact that "
        "contains it. Leave blank if none.",
        field_type="text",
        target="private_preferences",
        required=False,
    ),
    dict(
        key="confidential_project",
        prompt="Private — never shown to employers. A project or program name to block "
        "the same way. Leave blank if none.",
        field_type="text",
        target="private_preferences",
        required=False,
    ),
]

_FIELDS_BY_KEY = {f["key"]: f for f in INTAKE_FIELDS}


@dataclass
class ExperienceProfile:
    resume_text: Optional[str] = None
    target_titles: Optional[str] = None
    industries: Optional[str] = None
    seniority: Optional[str] = None
    roles_to_avoid: Optional[str] = None
    employment_type: Optional[str] = None
    state_of_residence: Optional[str] = None
    commute_tolerance_miles: Optional[str] = None
    max_office_days_per_week: Optional[str] = None
    relocation_possible: Optional[str] = None
    availability_hours: Optional[str] = None
    travel_overtime_oncall_tolerance: Optional[str] = None
    work_authorization: Optional[str] = None
    search_frequency_and_volume: Optional[str] = None


def _ensure_rows(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO experience_profile (id, updated_at) VALUES ('default', ?)",
        (now_iso(),),
    )
    conn.execute(
        "INSERT OR IGNORE INTO private_preferences (id, updated_at) VALUES ('default', ?)",
        (now_iso(),),
    )
    conn.commit()


def get_profile(conn: sqlite3.Connection) -> ExperienceProfile:
    _ensure_rows(conn)
    row = conn.execute("SELECT * FROM experience_profile WHERE id = 'default'").fetchone()
    return ExperienceProfile(**{k: row[k] for k in ExperienceProfile.__dataclass_fields__})


def get_private_note(conn: sqlite3.Connection) -> Optional[str]:
    _ensure_rows(conn)
    row = conn.execute(
        "SELECT confidential_note FROM private_preferences WHERE id = 'default'"
    ).fetchone()
    return row["confidential_note"]


def missing_required_fields(conn: sqlite3.Connection) -> list[dict]:
    _ensure_rows(conn)
    profile_row = dict(conn.execute("SELECT * FROM experience_profile WHERE id = 'default'").fetchone())
    missing = []
    for field_def in INTAKE_FIELDS:
        if not field_def["required"]:
            continue
        if field_def["target"] != "experience_profile":
            continue
        if not profile_row.get(field_def["key"]):
            missing.append(field_def)
    return missing


def is_profile_complete(conn: sqlite3.Connection) -> bool:
    return len(missing_required_fields(conn)) == 0


def save_answers(conn: sqlite3.Connection, answers: dict[str, str]) -> None:
    """Write submitted intake answers to the correct table per field, ignoring unknown
    keys (defends against a malformed form post rather than trusting client input)."""
    _ensure_rows(conn)
    profile_updates = {}
    private_updates = {}
    for key, value in answers.items():
        field_def = _FIELDS_BY_KEY.get(key)
        if field_def is None:
            continue
        value = value.strip()
        if not value:
            continue
        if field_def["target"] == "experience_profile":
            profile_updates[key] = value
        else:
            private_updates[key] = value

    if profile_updates:
        set_clause = ", ".join(f"{k} = ?" for k in profile_updates)
        conn.execute(
            f"UPDATE experience_profile SET {set_clause}, updated_at = ? WHERE id = 'default'",
            (*profile_updates.values(), now_iso()),
        )
    if private_updates:
        set_clause = ", ".join(f"{k} = ?" for k in private_updates)
        conn.execute(
            f"UPDATE private_preferences SET {set_clause}, updated_at = ? WHERE id = 'default'",
            (*private_updates.values(), now_iso()),
        )
    conn.commit()
