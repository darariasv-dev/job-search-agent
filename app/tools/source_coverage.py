"""Source-diversity and rotation ledger for the outreach pilot (2026-09-12, second
correction pass). The first pilot polled the same 15 known Greenhouse companies from
scratch every run, with no memory of what was already tried -- this module gives the pilot a
small, PERSISTENT (unlike the disposable per-run pilot database) record of what's been
polled, so a rotation can prefer least-recently-polled sources and a blocked/empty source
shows up as a labeled coverage gap instead of silently looking like "zero jobs."

Deliberately narrow: this is not the full generalized "coverage ledger" the original
gap-register review sketched (G6) -- just enough for the pilot's own bounded, diversified
sourcing. Lives at data/pilot/source_coverage.db, its own file, separate from both
data/agent.db and the timestamped per-run pilot databases.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from app.tasks.models import new_id, now_iso

DEFAULT_PATH = Path("data/pilot/source_coverage.db")

OUTCOME_NOT_YET_POLLED = "not_yet_polled"
OUTCOME_NO_POSTINGS = "no_postings"
OUTCOME_NO_QUALIFYING_LISTING = "no_qualifying_listing"
OUTCOME_QUALIFYING_CANDIDATE_FOUND = "qualifying_candidate_found"
OUTCOME_BLOCKED = "blocked"
OUTCOME_FAILED = "failed"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_coverage (
    id TEXT PRIMARY KEY,
    ats_platform TEXT NOT NULL,
    company_slug TEXT NOT NULL,
    employer_name TEXT,
    industry_guess TEXT,
    role_family_match TEXT NOT NULL DEFAULT 'unknown',
    geography TEXT,
    work_arrangement_seen TEXT,
    last_polled_at TEXT,
    last_outcome TEXT NOT NULL DEFAULT 'not_yet_polled',
    times_polled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_source_coverage_unique ON source_coverage(ats_platform, company_slug);
"""


def get_connection(path: Path = DEFAULT_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def register_source(
    conn: sqlite3.Connection, ats_platform: str, company_slug: str,
    employer_name: Optional[str] = None, industry_guess: Optional[str] = None,
    role_family_match: str = "unknown",
) -> None:
    """INSERT OR IGNORE -- registering an already-known source is a no-op, never resets its
    polling history."""
    conn.execute(
        "INSERT OR IGNORE INTO source_coverage (id, ats_platform, company_slug, employer_name, "
        "industry_guess, role_family_match, last_outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (new_id(), ats_platform, company_slug, employer_name, industry_guess, role_family_match, OUTCOME_NOT_YET_POLLED, now_iso()),
    )
    conn.commit()


def record_poll_outcome(
    conn: sqlite3.Connection, ats_platform: str, company_slug: str, outcome: str,
    work_arrangement_seen: Optional[str] = None,
) -> None:
    conn.execute(
        "UPDATE source_coverage SET last_polled_at = ?, last_outcome = ?, times_polled = times_polled + 1, "
        "work_arrangement_seen = COALESCE(?, work_arrangement_seen) WHERE ats_platform = ? AND company_slug = ?",
        (now_iso(), outcome, work_arrangement_seen, ats_platform, company_slug),
    )
    conn.commit()


def rotation_order(conn: sqlite3.Connection, role_family_filter: Optional[list[str]] = None, limit: int = 20) -> list[dict]:
    """Least-recently-polled first (never-polled sources sort first, via NULL-first
    ordering), optionally restricted to sources already tagged as matching the given role
    families -- this is what keeps "the same first employers... from consuming every run.\""""
    query = "SELECT * FROM source_coverage"
    params: list = []
    if role_family_filter:
        placeholders = ",".join("?" for _ in role_family_filter)
        query += f" WHERE role_family_match IN ({placeholders})"
        params.extend(role_family_filter)
    query += " ORDER BY (last_polled_at IS NOT NULL), last_polled_at ASC LIMIT ?"
    params.append(limit)
    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def coverage_summary(conn: sqlite3.Connection) -> dict:
    """One row per outcome/role-family/industry -- the diagnostic breakdown Section 5 asks
    for, and what turns "a blocked source" into a labeled gap instead of a silent zero."""
    by_outcome = {r["last_outcome"]: r["c"] for r in conn.execute(
        "SELECT last_outcome, COUNT(*) AS c FROM source_coverage GROUP BY last_outcome"
    ).fetchall()}
    by_industry = {r["industry_guess"] or "unknown": r["c"] for r in conn.execute(
        "SELECT industry_guess, COUNT(*) AS c FROM source_coverage GROUP BY industry_guess"
    ).fetchall()}
    by_role_family = {r["role_family_match"]: r["c"] for r in conn.execute(
        "SELECT role_family_match, COUNT(*) AS c FROM source_coverage GROUP BY role_family_match"
    ).fetchall()}
    by_platform = {r["ats_platform"]: r["c"] for r in conn.execute(
        "SELECT ats_platform, COUNT(*) AS c FROM source_coverage GROUP BY ats_platform"
    ).fetchall()}
    total = conn.execute("SELECT COUNT(*) AS c FROM source_coverage").fetchone()["c"]
    return {"total_sources": total, "by_outcome": by_outcome, "by_industry": by_industry, "by_role_family": by_role_family, "by_platform": by_platform}
