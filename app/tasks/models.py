"""Task and mailbox data model, per docs/architecture.md.

Plain dataclasses over sqlite3.Row-backed dicts — no ORM. JSON-encoded list/dict fields are
decoded at the boundary so callers work with normal Python values.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

TASK_STATES = (
    "queued",
    "ready",
    "running",
    "waiting_for_user",
    "waiting_for_budget",
    "review",
    "completed",
    "failed",
    "cancelled",
)

MESSAGE_TYPES = (
    "request",
    "finding",
    "proposed_action",
    "review_feedback",
    "question",
    "completion",
)


def new_id() -> str:
    return uuid.uuid4().hex


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Task:
    owner: str
    goal: str
    expected_deliverable: str
    acceptance_criteria: list[str]
    priority: int = 0
    deadline: Optional[str] = None
    dependencies: list[str] = field(default_factory=list)
    estimated_calls: int = 0
    max_approved_calls: Optional[int] = None
    permitted_actions: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    state: str = "queued"
    repair_cycles: int = 0
    id: str = field(default_factory=new_id)
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def insert(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT INTO tasks (
                id, owner, goal, expected_deliverable, acceptance_criteria, priority,
                deadline, dependencies, estimated_calls, max_approved_calls,
                permitted_actions, sources, state, repair_cycles, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.id,
                self.owner,
                self.goal,
                self.expected_deliverable,
                json.dumps(self.acceptance_criteria),
                self.priority,
                self.deadline,
                json.dumps(self.dependencies),
                self.estimated_calls,
                self.max_approved_calls,
                json.dumps(self.permitted_actions),
                json.dumps(self.sources),
                self.state,
                self.repair_cycles,
                self.created_at,
                self.updated_at,
            ),
        )
        conn.commit()

    @staticmethod
    def from_row(row: sqlite3.Row) -> "Task":
        return Task(
            id=row["id"],
            owner=row["owner"],
            goal=row["goal"],
            expected_deliverable=row["expected_deliverable"],
            acceptance_criteria=json.loads(row["acceptance_criteria"]),
            priority=row["priority"],
            deadline=row["deadline"],
            dependencies=json.loads(row["dependencies"]),
            estimated_calls=row["estimated_calls"],
            max_approved_calls=row["max_approved_calls"],
            permitted_actions=json.loads(row["permitted_actions"]),
            sources=json.loads(row["sources"]),
            state=row["state"],
            repair_cycles=row["repair_cycles"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


def get_task(conn: sqlite3.Connection, task_id: str) -> Optional[Task]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return Task.from_row(row) if row else None


def list_tasks(conn: sqlite3.Connection, state: Optional[str] = None) -> list[Task]:
    if state:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE state = ? ORDER BY priority DESC, created_at ASC", (state,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM tasks ORDER BY priority DESC, created_at ASC").fetchall()
    return [Task.from_row(r) for r in rows]


@dataclass
class Message:
    task_id: str
    sender: str
    recipient: str
    message_type: str
    content: str
    artifact_refs: list[str] = field(default_factory=list)
    correlation_key: Optional[str] = None
    idempotency_key: Optional[str] = None
    delivered: bool = False
    acknowledged: bool = False
    id: str = field(default_factory=new_id)
    created_at: str = field(default_factory=now_iso)

    def __post_init__(self) -> None:
        if self.message_type not in MESSAGE_TYPES:
            raise ValueError(f"invalid message_type: {self.message_type}")
        if len(self.content) > 3000:
            raise ValueError("message content should be a short summary (<300 words), not a transcript")

    def insert(self, conn: sqlite3.Connection) -> None:
        """Insert idempotently: a repeated idempotency_key is a no-op, not a duplicate row."""
        if self.idempotency_key:
            existing = conn.execute(
                "SELECT id FROM messages WHERE idempotency_key = ?", (self.idempotency_key,)
            ).fetchone()
            if existing:
                return
        conn.execute(
            """
            INSERT INTO messages (
                id, task_id, sender, recipient, message_type, content, artifact_refs,
                correlation_key, idempotency_key, delivered, acknowledged, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.id,
                self.task_id,
                self.sender,
                self.recipient,
                self.message_type,
                self.content,
                json.dumps(self.artifact_refs),
                self.correlation_key,
                self.idempotency_key,
                int(self.delivered),
                int(self.acknowledged),
                self.created_at,
            ),
        )
        conn.commit()


def list_messages(conn: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM messages WHERE task_id = ? ORDER BY created_at ASC", (task_id,)
    ).fetchall()
    return [dict(r) for r in rows]
