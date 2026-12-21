"""General confidentiality/redaction scanner. A denylist-driven pass over every
employer-facing artifact, so a private fact can never leak through a resume, a message or an
answer. Structural defenses (tailoring never receives private_preferences) stay in place; this
is the second layer.

The denylist is split in two: `confidentiality_denylist` (seeded by a migration with generic
English terms only) and `private_preferences`'s `confidential_name`/`confidential_project`
columns (the user's own private strings, local only, never in code). `load_denylist` merges
both at scan time.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass


@dataclass
class Hit:
    term: str
    category: str
    span: tuple[int, int]
    context: str


class ConfidentialityDisclosureDetected(Exception):
    """Raised by scan_and_raise; carries the list of Hits. Fail-closed -- matches
    app/tools/browser_automation.py's exception-ladder style (raise, never silently guess or
    downgrade to a warning)."""

    def __init__(self, hits: list[Hit], artifact_label: str = ""):
        self.hits = hits
        label = f" in {artifact_label}" if artifact_label else ""
        super().__init__(f"{len(hits)} confidentiality denylist hit(s){label}: {[h.term for h in hits]}")


def load_denylist(conn: sqlite3.Connection) -> list[tuple[str, bool, str]]:
    """Returns (term, is_regex, category) tuples: every confidentiality_denylist row plus
    private_preferences.confidential_name/confidential_project when set (skipped when null/empty)."""
    rows = conn.execute("SELECT term, is_regex, category FROM confidentiality_denylist").fetchall()
    denylist = [(row["term"], bool(row["is_regex"]), row["category"]) for row in rows]

    pref_row = conn.execute(
        "SELECT confidential_name, confidential_project FROM private_preferences WHERE id = 'default'"
    ).fetchone()
    if pref_row:
        if pref_row["confidential_name"]:
            denylist.append((pref_row["confidential_name"], False, "confidential_name"))
        if pref_row["confidential_project"]:
            denylist.append((pref_row["confidential_project"], False, "confidential_project"))
    return denylist


def scan_for_disclosure(text: str, denylist: list[tuple[str, bool, str]]) -> list[Hit]:
    """Pure function, no DB access. Returns every Hit found (not just the first), so a report
    can show everything at once."""
    if not text:
        return []
    hits: list[Hit] = []
    for term, is_regex, category in denylist:
        if not term:
            continue
        pattern = term if is_regex else re.escape(term)
        # Literal terms match case-insensitively. Regex rows match exactly as written, so
        # [A-Z] means uppercase; write (?i) into the term for case-folding.
        flags = 0 if is_regex else re.IGNORECASE
        for match in re.finditer(pattern, text, flags):
            start, end = match.span()
            context_start = max(0, start - 20)
            context_end = min(len(text), end + 20)
            hits.append(
                Hit(
                    term=term,
                    category=category,
                    span=(start, end),
                    context=text[context_start:context_end],
                )
            )
    return hits


def scan_and_raise(conn: sqlite3.Connection, text: str, artifact_label: str = "") -> None:
    """Convenience wrapper: load_denylist + scan_for_disclosure + raise
    ConfidentialityDisclosureDetected if anything hits, else return None."""
    hits = scan_for_disclosure(text, load_denylist(conn))
    if hits:
        raise ConfidentialityDisclosureDetected(hits, artifact_label)
