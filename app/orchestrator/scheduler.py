"""Deterministic task selection. No LLM call happens in this module — it only decides what
runs next, based on state, priority, deadline, and dependencies (docs/architecture.md)."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Optional

from app.tasks.models import Task, list_tasks

MAX_REPAIR_CYCLES_DEFAULT = 2


def _deadline_urgency(task: Task) -> float:
    if not task.deadline:
        return float("inf")
    try:
        deadline = datetime.fromisoformat(task.deadline)
        now = datetime.now(deadline.tzinfo)
        return (deadline - now).total_seconds()
    except ValueError:
        return float("inf")


def _dependencies_satisfied(conn: sqlite3.Connection, task: Task) -> bool:
    if not task.dependencies:
        return True
    for dep_id in task.dependencies:
        row = conn.execute("SELECT state FROM tasks WHERE id = ?", (dep_id,)).fetchone()
        if row is None or row["state"] != "completed":
            return False
    return True


def next_task(conn: sqlite3.Connection) -> Optional[Task]:
    """Pick the next `ready` task ordered by priority (desc), then deadline urgency (soonest
    first), then age (oldest first) — a plain, explainable, configurable ordering rather than
    a speculative numeric "business value" score."""
    candidates = [t for t in list_tasks(conn, state="ready") if _dependencies_satisfied(conn, t)]
    if not candidates:
        return None
    candidates.sort(key=lambda t: (-t.priority, _deadline_urgency(t), t.created_at))
    return candidates[0]
