"""Structured, fact-level experience corpus (2026-09-10 repair) -- the missing piece behind
fit-scoring and resume tailoring, which previously worked only against one free-text resume
blob (app/workers/intake.py's `resume_text`). Each fact is a single verifiable statement with
a stable `display_id`; tailoring must cite these IDs per bullet
(app/tools/fabrication_lint.py enforces this), and fit-scoring prefers matching against
approved facts before falling back to substring-matching `resume_text`. This is additive --
`resume_text` is not deprecated and remains the fallback for an empty or partial corpus.

Same supersede-not-mutate convention as app/workers/answer_library.py: editing a fact inserts
a new row and marks the old one `superseded_by`, never overwrites history in place.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Optional

from app.tasks.models import new_id, now_iso

# "user_statement" (Release 2, app.pipeline.answers): a requirement the user affirmed verbatim
# in answer to an undocumented-must question, evidence "user statement <date>". Caught live
# 2026-09-13: answers wrote this type but seeding refused it, blocking every later assess.
FACT_TYPES = frozenset({"responsibility", "tool", "outcome", "credential", "education", "user_statement"})


class UnknownFactType(ValueError):
    pass


def _next_display_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT COUNT(*) AS c FROM experience_facts").fetchone()
    return f"EXP-{row['c'] + 1:03d}"


def _hydrate(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["tags"] = json.loads(result["tags_json"])
    return result


def create_fact(
    conn: sqlite3.Connection,
    fact_type: str,
    statement: str,
    employer: Optional[str] = None,
    role: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    evidence: Optional[str] = None,
    tags: Optional[list[str]] = None,
    approved: bool = False,
) -> dict:
    if fact_type not in FACT_TYPES:
        raise UnknownFactType(f"{fact_type!r} is not a recognized fact type, expected one of {sorted(FACT_TYPES)}")
    fact_id = new_id()
    display_id = _next_display_id(conn)
    conn.execute(
        """
        INSERT INTO experience_facts (
            id, display_id, fact_type, employer, role, start_date, end_date, statement,
            evidence, tags_json, approved, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            fact_id, display_id, fact_type, employer, role, start_date, end_date, statement,
            evidence, json.dumps(tags or []), int(approved), now_iso(), now_iso(),
        ),
    )
    conn.commit()
    return get_fact(conn, fact_id)


def get_fact(conn: sqlite3.Connection, fact_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM experience_facts WHERE id = ?", (fact_id,)).fetchone()
    return _hydrate(row) if row is not None else None


def approve_fact(conn: sqlite3.Connection, fact_id: str) -> dict:
    conn.execute("UPDATE experience_facts SET approved = 1, updated_at = ? WHERE id = ?", (now_iso(), fact_id))
    conn.commit()
    fact = get_fact(conn, fact_id)
    if fact is None:
        raise ValueError(f"no experience fact {fact_id}")
    return fact


def supersede_fact(conn: sqlite3.Connection, fact_id: str, **new_fields) -> dict:
    """Inserts a new fact row carrying any updated fields (falling back to the old row's own
    values for anything not overridden), and marks the old row's `superseded_by`. Never
    mutates the old row's content in place -- same convention as approved_answers."""
    old = get_fact(conn, fact_id)
    if old is None:
        raise ValueError(f"no experience fact {fact_id}")
    merged = {
        "fact_type": old["fact_type"],
        "statement": old["statement"],
        "employer": old["employer"],
        "role": old["role"],
        "start_date": old["start_date"],
        "end_date": old["end_date"],
        "evidence": old["evidence"],
        "tags": old["tags"],
        "approved": bool(old["approved"]),
    }
    merged.update(new_fields)
    new_fact = create_fact(conn, **merged)
    conn.execute(
        "UPDATE experience_facts SET superseded_by = ?, updated_at = ? WHERE id = ?",
        (new_fact["id"], now_iso(), fact_id),
    )
    conn.commit()
    return new_fact


def get_approved_facts(conn: sqlite3.Connection) -> list[dict]:
    """Excludes unapproved facts (approved=0) and superseded rows -- only the current,
    user-approved corpus is ever handed to fit-scoring or tailoring."""
    rows = conn.execute(
        "SELECT * FROM experience_facts WHERE approved = 1 AND superseded_by IS NULL ORDER BY display_id"
    ).fetchall()
    return [_hydrate(row) for row in rows]


def format_facts_for_prompt(facts: list[dict]) -> str:
    """Numbered, ID-keyed block for the fit/tailoring prompts, so a live LLM call can cite a
    fact by its display_id."""
    if not facts:
        return "(no structured facts on file yet -- rely on the resume text below only)"
    lines = []
    for fact in facts:
        span = f" ({fact['start_date']}-{fact['end_date']})" if fact.get("start_date") else ""
        employer_role = f" @ {fact['employer']}" if fact.get("employer") else ""
        lines.append(f"[{fact['display_id']}] {fact['fact_type']}{employer_role}{span}: {fact['statement']}")
    return "\n".join(lines)
