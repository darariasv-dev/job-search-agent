"""SQLite connection + plain versioned migrations.

No ORM: at this scale (single user, one writer process) plain SQL is easier to audit and
matches the master-prompt guidance not to add machinery beyond a demonstrated need.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _default_db_path() -> Path:
    return Path(os.environ.get("AGENT_DB_PATH", "data/agent.db"))


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or _default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn


def _applied_migrations(conn: sqlite3.Connection) -> set[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    rows = conn.execute("SELECT name FROM schema_migrations").fetchall()
    return {row["name"] for row in rows}


def run_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply any migration files not yet recorded as applied. Returns names applied."""
    from datetime import datetime, timezone

    applied = _applied_migrations(conn)
    newly_applied = []
    for migration_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if migration_file.name in applied:
            continue
        sql = migration_file.read_text()
        conn.executescript(sql)
        conn.execute(
            "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
            (migration_file.name, datetime.now(timezone.utc).isoformat()),
        )
        newly_applied.append(migration_file.name)
    conn.commit()
    return newly_applied


def init_db(db_path: Path | None = None) -> sqlite3.Connection:
    conn = get_connection(db_path)
    run_migrations(conn)
    return conn
