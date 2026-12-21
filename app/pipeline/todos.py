"""Release 1 (SEE, S1.4/S1.6): per-row route label and user to-dos for the search table.

Reads only what is already in hand -- the row's own description text (set by
stages.search_listings for Lever/Ashby and by search_enrich for fetched rows) and, when
present, the reconnaissance corpus in data/agent.db (`requirement_discovery`, populated by
app/workers/recon.py from real application forms the agent inspected and never submitted).
The agent.db read is strictly read-only (`mode=ro`) and every failure -- missing file,
missing table, locked db -- degrades to "no recon observation", never an exception, so
`search` can never be blocked by the application database's state.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from app.pipeline import eligibility_gates, route_taxonomy
from app.pipeline.records import SearchResult

DEFAULT_AGENT_DB_PATH = Path("data/agent.db")

_RECON_COLUMNS = ("requires_account", "requires_captcha", "has_assessment_or_declaration", "blocked_reason")


def _open_readonly(agent_db_path: Path) -> Optional[sqlite3.Connection]:
    if not Path(agent_db_path).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{agent_db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM requirement_discovery LIMIT 1")
        return conn
    except sqlite3.Error:
        return None


def recon_row_for_link(conn: Optional[sqlite3.Connection], canonical_url: str) -> Optional[dict]:
    """The most recent reconnaissance observation for this exact application link, or None."""
    if conn is None or not canonical_url:
        return None
    try:
        row = conn.execute(
            "SELECT requires_account, requires_captcha, has_assessment_or_declaration, blocked_reason "
            "FROM requirement_discovery WHERE application_link = ? ORDER BY discovered_at DESC LIMIT 1",
            (canonical_url,),
        ).fetchone()
    except sqlite3.Error:
        return None
    return {k: row[k] for k in _RECON_COLUMNS} if row else None


def annotate_search_results(
    results: list[SearchResult], cache_conn=None, agent_db_path: Path = DEFAULT_AGENT_DB_PATH,
) -> list[SearchResult]:
    """Mutates each row in place: clearance/citizenship from its own description text,
    route label, and to-dos. `cache_conn` is accepted for call-site symmetry with
    search_enrich and is not used here."""
    recon_conn = _open_readonly(agent_db_path)
    try:
        for row in results:
            flags = eligibility_gates.classify_for_search(row.description_text or "")
            row.clearance = flags["clearance"]
            row.citizenship = flags["citizenship"]
            recon_row = recon_row_for_link(recon_conn, row.canonical_url)
            row.route = route_taxonomy.search_route_label(row.provider, row.canonical_url, recon_row)
            row.todos = route_taxonomy.user_todos(row.route, recon_row, row.clearance, row.citizenship)
    finally:
        if recon_conn is not None:
            recon_conn.close()
    return results
