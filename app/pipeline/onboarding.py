"""Release 2 (DECIDE), S2.3: the seven answer-library fields as one typed, ordered schema
shared by the `onboard` verb and the Profile page. Values are saved ONLY through
app.workers.answer_library.save_answer (the declared write path into data/agent.db's
approved_answers, provenance-tracked, never overwritten -- a new row supersedes the old).

Two rules the user set: the salary expectation is a RANGE (with "prefer to discuss" as the
only non-numeric value), and the start date is a DATE (or "immediately available") with no
free-text reason attached. `required_for_submission` marks the fields a form cannot be
submitted without; the Profile page shows those first.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Optional

from app.workers import answer_library

PREFER_TO_DISCUSS = "prefer to discuss"
IMMEDIATELY_AVAILABLE = "immediately available"


@dataclass(frozen=True)
class Field:
    meaning: str
    prompt: str
    kind: str  # "text" | "salary_range" | "date" | "days"
    required_for_submission: bool
    hint: str


FIELDS: tuple[Field, ...] = (
    Field(answer_library.QUESTION_MEANING_CURRENT_RESIDENCE, "Current residence (City, ST)", "text", True,
          "Most forms ask for this; it also drives remote-eligibility."),
    Field(answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY, "Work-location availability", "text", True,
          "e.g. Remote / Hybrid (2 days) / On-site — the arrangement you will actually accept."),
    Field(answer_library.QUESTION_MEANING_DESIRED_SALARY, "Desired base salary (annual USD range)", "salary_range", True,
          f"e.g. 80000-120000, or '{PREFER_TO_DISCUSS}'."),
    Field(answer_library.QUESTION_MEANING_EARLIEST_START_DATE, "Earliest start date", "date", True,
          f"YYYY-MM-DD or '{IMMEDIATELY_AVAILABLE}'. A date only — no reason is stored."),
    Field(answer_library.QUESTION_MEANING_NOTICE_PERIOD, "Notice period (days)", "days", False,
          "Whole number of days; 0 if none."),
    Field(answer_library.QUESTION_MEANING_PLANNED_RESIDENCE, "Planned residence (City, ST) — only if relocating", "text", False,
          "Leave blank if you are not planning a move."),
    Field(answer_library.QUESTION_MEANING_PLANNED_MOVE_DATE, "Planned move date — only if relocating", "date", False,
          "YYYY-MM-DD; leave blank if not relocating."),
)

FIELDS_BY_MEANING = {f.meaning: f for f in FIELDS}
_SALARY_RANGE_RE = re.compile(r"^\$?\s*(\d[\d,]*)\s*(?:k)?\s*[-–to]+\s*\$?\s*(\d[\d,]*)\s*(k)?$", re.IGNORECASE)
# "City, ST": something before a comma and something after it (state code or name).
_CITY_STATE_RE = re.compile(r"^[^,]*[A-Za-z][^,]*,\s*[A-Za-z][^,]*$")
# Availability must name a work mode somewhere in the sentence.
_WORK_MODE_RE = re.compile(r"\b(remote|hybrid|on[- ]?site)\b", re.IGNORECASE)


def normalize(meaning: str, raw: str) -> str:
    """Canonical stored form for one field, or ValueError with a plain-language reason."""
    field = FIELDS_BY_MEANING[meaning]
    value = (raw or "").strip()
    if not value:
        raise ValueError("empty")
    if field.kind == "salary_range":
        if value.lower() == PREFER_TO_DISCUSS:
            return PREFER_TO_DISCUSS
        m = _SALARY_RANGE_RE.match(value.replace("to", "-"))
        if not m:
            raise ValueError(f"a range like 80000-120000, or '{PREFER_TO_DISCUSS}'")
        lo, hi = int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))
        if m.group(3) or (lo < 1000 and hi < 1000):
            lo, hi = lo * 1000, hi * 1000
        if lo > hi:
            raise ValueError("the low end is above the high end")
        return f"{lo}-{hi}"
    if field.kind == "date":
        if value.lower() == IMMEDIATELY_AVAILABLE and meaning == answer_library.QUESTION_MEANING_EARLIEST_START_DATE:
            return IMMEDIATELY_AVAILABLE
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            raise ValueError("a date as YYYY-MM-DD" + (f", or '{IMMEDIATELY_AVAILABLE}'" if meaning == answer_library.QUESTION_MEANING_EARLIEST_START_DATE else ""))
    if field.kind == "days":
        if not value.isdigit():
            raise ValueError("a whole number of days")
        return str(int(value))
    # Format rules for the free-text fields (design rule, after a bare "yes"
    # was once accepted): a residence must read "City, ST"; availability must name a mode.
    if meaning in (answer_library.QUESTION_MEANING_CURRENT_RESIDENCE, answer_library.QUESTION_MEANING_PLANNED_RESIDENCE):
        if not _CITY_STATE_RE.match(value):
            raise ValueError("City, ST (a comma between city and state), e.g. Denver, CO")
        return value
    if meaning == answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY:
        if not _WORK_MODE_RE.search(value):
            raise ValueError("one of Remote / Hybrid / On-site, or a sentence naming one of them, e.g. 'Remote or Hybrid up to 3 days'")
        return value
    return value


def is_valid(meaning: str, stored: Optional[str]) -> bool:
    """Whether an already-stored value passes today's rules -- `status` uses this so
    submission_ready means VALID values, not merely non-empty ones."""
    if not stored:
        return False
    try:
        normalize(meaning, stored)
    except ValueError:
        return False
    return True


def save(conn: sqlite3.Connection, meaning: str, raw: str) -> str:
    """Normalizes and saves one answer through answer_library.save_answer (source
    user_provided). Returns the stored canonical value."""
    value = normalize(meaning, raw)
    answer_library.save_answer(conn, meaning, value, answer_library.SOURCE_USER_PROVIDED)
    return value


def current_answers(conn: sqlite3.Connection) -> dict[str, Optional[str]]:
    out: dict[str, Optional[str]] = {}
    for f in FIELDS:
        row = answer_library.get_approved_answer(conn, f.meaning)
        out[f.meaning] = row["answer_value"] if row else None
    return out


def status(conn: sqlite3.Connection) -> dict:
    """`submission_ready` requires every required field to hold a VALID value under today's
    rules (re-checked via `is_valid`), not merely a non-empty one; `invalid` lists stored
    values that fail, so a loosely-saved older value is surfaced instead of trusted."""
    answers = current_answers(conn)
    answered = [m for m, v in answers.items() if v]
    invalid = [m for m, v in answers.items() if v and not is_valid(m, v)]
    missing_required = [f.meaning for f in FIELDS if f.required_for_submission and not is_valid(f.meaning, answers.get(f.meaning))]
    return {"answered": len(answered), "total": len(FIELDS), "missing_required": missing_required,
            "invalid": invalid, "submission_ready": not missing_required}
