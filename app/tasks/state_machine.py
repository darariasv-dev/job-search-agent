"""Task state machine: explicit valid transitions, enforced in code.

No task becomes `completed` without passing through `review` first — this is what makes
"acceptance criteria were checked" a structural guarantee rather than a hope.
"""
from __future__ import annotations

import sqlite3

from app.tasks.models import Task, now_iso

VALID_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"ready", "cancelled"},
    "ready": {"running", "cancelled"},
    "running": {"waiting_for_user", "waiting_for_budget", "review", "failed", "cancelled"},
    "waiting_for_user": {"ready", "cancelled"},
    "waiting_for_budget": {"ready", "cancelled"},
    "review": {"running", "completed", "failed"},
    "completed": set(),
    "failed": {"ready", "cancelled"},
    "cancelled": set(),
}


class InvalidTransition(ValueError):
    pass


def transition(conn: sqlite3.Connection, task: Task, new_state: str) -> Task:
    allowed = VALID_TRANSITIONS.get(task.state, set())
    if new_state not in allowed:
        raise InvalidTransition(f"cannot move task {task.id} from {task.state!r} to {new_state!r}")
    conn.execute(
        "UPDATE tasks SET state = ?, updated_at = ? WHERE id = ?",
        (new_state, now_iso(), task.id),
    )
    conn.commit()
    task.state = new_state
    task.updated_at = now_iso()
    return task


def record_repair_cycle(conn: sqlite3.Connection, task: Task, max_repair_cycles: int = 2) -> bool:
    """Increment the repair-cycle count. Returns False if the bound is already exceeded,
    meaning the caller must hand off to the user rather than loop again."""
    if task.repair_cycles >= max_repair_cycles:
        return False
    conn.execute(
        "UPDATE tasks SET repair_cycles = repair_cycles + 1, updated_at = ? WHERE id = ?",
        (now_iso(), task.id),
    )
    conn.commit()
    task.repair_cycles += 1
    return True
