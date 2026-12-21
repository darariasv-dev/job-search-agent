"""DB-level CRUD over `site_credentials` -- the reference table, never the secret itself.
Secrets are delegated entirely to app/tools/credentials.py (the OS keychain wrapper).

Storing a credential here is a direct, explicit user action (like filling in the intake
form), called only from a user-driven web route (app/web/main.py), never autonomously by a
worker. It is deliberately not one of the actions in app/tasks/approval_gates.py: it doesn't
submit anything, message anyone, create an account, or disclose the private note -- it only
records how to look up a secret the user is choosing to hand this tool, for an account the
user already created themselves.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from app.tasks.models import new_id, now_iso
from app.tools import credentials


def link_account(
    conn: sqlite3.Connection, platform_domain: str, identifier_hint: str, username: str, password: str
) -> str:
    credentials.store_credential(platform_domain, username, password)
    record_id = new_id()
    conn.execute(
        """
        INSERT INTO site_credentials (
            id, platform_domain, identifier_hint, keyring_service_name, keyring_username,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(platform_domain) DO UPDATE SET
            identifier_hint = excluded.identifier_hint,
            keyring_username = excluded.keyring_username,
            updated_at = excluded.updated_at
        """,
        (
            record_id,
            platform_domain,
            identifier_hint,
            credentials.service_name(platform_domain),
            username,
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()
    return record_id


def get_credentials_for_domain(conn: sqlite3.Connection, platform_domain: str) -> Optional[tuple[str, str]]:
    """Exact-host match first, then a parent-domain suffix match (e.g. a credential stored
    for 'myworkdayjobs.com' still resolves for 'acme.wd5.myworkdayjobs.com') -- mirrors
    app/workers/source_trust.py's own suffix-matching logic. Returns (username, password) or
    None; never raises for a missing entry, since "no stored credentials" is an expected,
    handled case (the caller routes to a blocked_login_required record, not an error)."""
    row = conn.execute(
        "SELECT * FROM site_credentials WHERE platform_domain = ?", (platform_domain,)
    ).fetchone()
    if row is None:
        for cred_row in conn.execute("SELECT * FROM site_credentials").fetchall():
            if platform_domain.endswith("." + cred_row["platform_domain"]):
                row = cred_row
                break
    if row is None:
        return None
    password = credentials.get_credential(row["platform_domain"], row["keyring_username"])
    if password is None:
        return None
    return (row["keyring_username"], password)


def list_credentials(conn: sqlite3.Connection) -> list[dict]:
    """UI listing -- deliberately selects only non-secret columns."""
    rows = conn.execute(
        "SELECT id, platform_domain, identifier_hint, created_at FROM site_credentials "
        "ORDER BY platform_domain"
    ).fetchall()
    return [dict(r) for r in rows]


def remove_account(conn: sqlite3.Connection, platform_domain: str) -> None:
    row = conn.execute(
        "SELECT keyring_username FROM site_credentials WHERE platform_domain = ?", (platform_domain,)
    ).fetchone()
    if row is None:
        return
    credentials.delete_credential(platform_domain, row["keyring_username"])
    conn.execute("DELETE FROM site_credentials WHERE platform_domain = ?", (platform_domain,))
    conn.commit()
