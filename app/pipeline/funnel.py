"""Funnel-state tracking: "stages write timestamped
state transitions to the tracking export; follow-up surfaced at 10 business days, never
sent." Every pipeline stage that moves a listing forward (screened -> fetched -> assessed ->
drafted -> ... -> submitted, whenever a real submission path exists) records a timestamped
transition here, in its own small SQLite store under data/pipeline/ -- never data/agent.db.
scripts/export_tracking.py reads this to show WHEN an application moved through each stage,
not just a flat current-status snapshot (closing the gap docs/architecture.md's backlog had
flagged: "a funnel-shaped tracking export with per-stage timestamps... is still a flat
current-status snapshot").

`is_followup_due` only ever returns a bool for a caller (a report, a UI) to act on -- nothing
in this module sends a message, an email, or anything else. Per CLAUDE.md's
send_message_to_recruiter_or_employer approval gate, a follow-up is a human action this
project surfaces, never performs.
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.tasks.models import new_id, now_iso

DEFAULT_PATH = Path("data/pipeline/funnel.db")

FOLLOWUP_BUSINESS_DAYS = 10

# Post-submission outcomes (2026-09-28, career-ops port). Recorded ONLY by the user via
# `jobs outcome <link> <state>` -- never inferred, never auto-set (no_response is at most
# suggested once is_followup_due passes). Read by scripts/outcome_report.py.
OUTCOME_STATES = (
    "screen_rejected", "interview", "offer", "rejected_after_interview", "no_response", "withdrawn",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS funnel_transitions (
    id TEXT PRIMARY KEY,
    employer TEXT NOT NULL,
    title TEXT NOT NULL,
    provider TEXT,
    board_token TEXT,
    from_state TEXT,
    to_state TEXT NOT NULL,
    transitioned_at TEXT NOT NULL
);
"""


def get_connection(path: Path = DEFAULT_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(funnel_transitions)")}
    if "note" not in columns:
        try:
            conn.execute("ALTER TABLE funnel_transitions ADD COLUMN note TEXT")
        except sqlite3.OperationalError:
            # Another process added it first (duplicate column) or holds the write lock;
            # re-check rather than fail -- a missing note column only matters to --note.
            columns = {r[1] for r in conn.execute("PRAGMA table_info(funnel_transitions)")}
            if "note" not in columns and "locked" not in str(sys.exc_info()[1]):
                raise
    conn.commit()
    return conn


def record_transition(
    conn: sqlite3.Connection,
    employer: str,
    title: str,
    to_state: str,
    from_state: Optional[str] = None,
    provider: Optional[str] = None,
    board_token: Optional[str] = None,
    transitioned_at: Optional[str] = None,
) -> str:
    transition_id = new_id()
    conn.execute(
        "INSERT INTO funnel_transitions (id, employer, title, provider, board_token, from_state, to_state, transitioned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (transition_id, employer, title, provider, board_token, from_state, to_state, transitioned_at or now_iso()),
    )
    conn.commit()
    return transition_id


def record_outcome(conn: sqlite3.Connection, employer: str, title: str, state: str, note: Optional[str] = None) -> str:
    """The user's own post-submission outcome for one listing. Raises ValueError on an
    unknown state; from_state is whatever the listing's latest state was."""
    if state not in OUTCOME_STATES:
        raise ValueError(f"unknown outcome {state!r}; expected one of {', '.join(OUTCOME_STATES)}")
    latest = latest_state(conn, employer, title)
    transition_id = record_transition(conn, employer, title, to_state=state,
                                      from_state=latest["to_state"] if latest else None,
                                      provider=latest["provider"] if latest else None,
                                      board_token=latest["board_token"] if latest else None)
    if note:
        conn.execute("UPDATE funnel_transitions SET note = ? WHERE id = ?", (note, transition_id))
        conn.commit()
    return transition_id


def get_transitions(conn: sqlite3.Connection, employer: str, title: str) -> list[dict]:
    """Ordered oldest-first -- the natural reading order for a funnel history."""
    rows = conn.execute(
        "SELECT * FROM funnel_transitions WHERE employer = ? AND title = ? ORDER BY transitioned_at ASC",
        (employer, title),
    ).fetchall()
    return [dict(r) for r in rows]


def latest_state(conn: sqlite3.Connection, employer: str, title: str) -> Optional[dict]:
    transitions = get_transitions(conn, employer, title)
    return transitions[-1] if transitions else None


def all_latest_states(conn: sqlite3.Connection) -> list[dict]:
    """One row per distinct (employer, title), each its most recent transition -- the shape
    scripts/export_tracking.py's Funnel sheet reads directly."""
    rows = conn.execute(
        """
        SELECT t.* FROM funnel_transitions t
        INNER JOIN (
            SELECT employer, title, MAX(transitioned_at) AS max_at
            FROM funnel_transitions GROUP BY employer, title
        ) latest ON t.employer = latest.employer AND t.title = latest.title AND t.transitioned_at = latest.max_at
        ORDER BY t.employer, t.title
        """
    ).fetchall()
    return [dict(r) for r in rows]


def business_days_between(start: datetime, end: datetime) -> int:
    """Weekdays only (Mon-Fri), counting each full day strictly after `start` up to and
    including `end`'s date -- no holiday calendar exists in this project, so a real holiday
    isn't excluded; this is a simple, disclosed weekday count, not a full business calendar."""
    if end <= start:
        return 0
    days = 0
    current = start.date() + timedelta(days=1)
    end_date = end.date()
    while current <= end_date:
        if current.weekday() < 5:  # Monday=0 .. Friday=4
            days += 1
        current += timedelta(days=1)
    return days


# States the pipeline itself writes while (re)discovering or (re)assessing a posting -- they
# can recur for the same employer+title after a submission (a repost, a re-check) and are
# never a reply from the employer. Anything else after `submitted` (an outcome, an
# interview_scheduled, ...) means the application moved forward.
_PIPELINE_SIDE_STATES = frozenset({
    "discovered", "repost_suspect", "screened", "fetched", "closed_on_reverify", "drafted",
    "skipped_unresolved_eligibility", "recruiters_prepared", "application_prepared",
})


def _is_pipeline_side(state: str) -> bool:
    return state in _PIPELINE_SIDE_STATES or state.startswith("assessed_")


def _latest_awaiting_reply(transitions: list[dict], since_state: str = "submitted") -> Optional[dict]:
    """The latest `since_state` transition if nothing but pipeline-side rows followed it."""
    last = None
    for t in transitions:
        if t["to_state"] == since_state:
            last = t
        elif not _is_pipeline_side(t["to_state"]):
            last = None
    return last


def awaiting_reply(conn: sqlite3.Connection) -> list[dict]:
    """One row per employer+title that was submitted and has no outcome recorded since --
    whatever discovery-side rows came after. The `status` verb's submitted list."""
    rows = []
    for latest in all_latest_states(conn):
        submitted = _latest_awaiting_reply(get_transitions(conn, latest["employer"], latest["title"]))
        if submitted is not None:
            rows.append(submitted)
    return rows


def is_followup_due(
    conn: sqlite3.Connection,
    employer: str,
    title: str,
    since_state: str = "submitted",
    as_of: Optional[datetime] = None,
) -> bool:
    """True only when the listing reached `since_state` and nothing but pipeline-side rows
    followed it (no outcome, reply, interview_scheduled, ...), AND at least
    FOLLOWUP_BUSINESS_DAYS business days have elapsed since. Discovery-side rows written
    later for the same employer+title (discovered, repost_suspect, assessed_*, a closed
    re-check) are not replies and never hide a follow-up (2026-09-28). Never sends
    anything -- the caller decides what to do with this bool."""
    latest = _latest_awaiting_reply(get_transitions(conn, employer, title), since_state)
    if latest is None:
        return False
    transitioned_at = datetime.fromisoformat(latest["transitioned_at"])
    if transitioned_at.tzinfo is None:
        transitioned_at = transitioned_at.replace(tzinfo=timezone.utc)
    now = as_of or datetime.now(timezone.utc)
    return business_days_between(transitioned_at, now) >= FOLLOWUP_BUSINESS_DAYS
