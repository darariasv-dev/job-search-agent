"""Confirmed gaps (2026-09-12 evidence-state correction) -- the ONLY mechanism that can ever
produce a "confirmed_absent" requirement status in app/workers/fit.py. A requirement with no
supporting evidence is "undocumented" by default; it becomes "confirmed_absent" -- and only
then triggers the mandatory-requirement exclusion gate -- when the user has explicitly
recorded here that they don't have it, or an objective fact independently disqualifies it.
Never written to automatically from a model's inference or a substring-match miss.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from app.tasks.models import new_id, now_iso


def create_confirmed_gap(conn: sqlite3.Connection, requirement_text: str, reason: Optional[str] = None) -> dict:
    """Supersede-not-mutate, same convention as experience_facts.supersede_fact: if a gap
    already exists for the same requirement_text (case-insensitive), the old row is marked
    superseded rather than overwritten."""
    previous = conn.execute(
        "SELECT id FROM confirmed_gaps WHERE lower(requirement_text) = lower(?) AND superseded_by IS NULL "
        "ORDER BY confirmed_at DESC LIMIT 1",
        (requirement_text,),
    ).fetchone()
    gap_id = new_id()
    conn.execute(
        "INSERT INTO confirmed_gaps (id, requirement_text, reason, confirmed_at, created_at) VALUES (?, ?, ?, ?, ?)",
        (gap_id, requirement_text, reason, now_iso(), now_iso()),
    )
    if previous:
        conn.execute("UPDATE confirmed_gaps SET superseded_by = ? WHERE id = ?", (gap_id, previous["id"]))
    conn.commit()
    return get_confirmed_gap(conn, gap_id)


def get_confirmed_gap(conn: sqlite3.Connection, gap_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM confirmed_gaps WHERE id = ?", (gap_id,)).fetchone()
    return dict(row) if row else None


def get_confirmed_gaps(conn: sqlite3.Connection) -> list[dict]:
    """Excludes superseded rows -- only the current, confirmed set."""
    rows = conn.execute(
        "SELECT * FROM confirmed_gaps WHERE superseded_by IS NULL ORDER BY requirement_text"
    ).fetchall()
    return [dict(r) for r in rows]


def matches_confirmed_gap(gaps: list[dict], requirement_text: str) -> Optional[dict]:
    """Case-insensitive substring match in either direction -- mirrors
    experience_facts/fit.py's own _mentions_fact heuristic style. Pure, no DB access, so it
    can run as a deterministic post-processing step over an already-computed assessment."""
    req_lower = requirement_text.lower()
    for gap in gaps:
        gap_lower = gap["requirement_text"].lower()
        if gap_lower in req_lower or req_lower in gap_lower:
            return gap
    return None
