"""Persistent state for the `search` command -- distinct from
app.pipeline.cache (the assessment cache) and app.pipeline.funnel (stage-transition history).
Two small, independent concerns: (1) a per-board fetch cache with a configurable TTL, so a
repeat `search` run doesn't always re-hit every one of the 66+ registered boards live -- only
a board whose cache has gone stale gets refetched, which is what naturally makes repeat runs
"rotate" across boards rather than hammering all of them every time; (2) a seen-listings set,
so a repeat run can mark which candidates are genuinely NEW since the last search and
--new-only can filter to just those. Lives at data/pipeline/search/state.db -- its own file,
matching every other pipeline store's "small, dedicated sqlite file under data/pipeline/"
convention, never data/agent.db.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

DEFAULT_PATH = Path("data/pipeline/search/state.db")
DEFAULT_TTL_HOURS = 6


def get_connection(path: Path = DEFAULT_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS board_cache ("
        "provider TEXT NOT NULL, board_token TEXT NOT NULL, fetched_at TEXT NOT NULL, "
        "status TEXT NOT NULL, http_status INTEGER, listings_json TEXT NOT NULL, "
        "PRIMARY KEY (provider, board_token))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS seen_listings ("
        "canonical_url TEXT PRIMARY KEY, employer TEXT, title TEXT, first_seen_at TEXT NOT NULL)"
    )
    # Per-job description cache for search-time enrichment (app.pipeline.search_enrich):
    # only the few dozen listings that SURVIVE the search filters ever get a bounded per-job
    # fetch, and never twice inside the TTL.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS job_detail_cache ("
        "canonical_url TEXT PRIMARY KEY, fetched_at TEXT NOT NULL, description_text TEXT NOT NULL)"
    )
    conn.commit()
    return conn


def _ensure_cursor_table(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS discovery_cursor (id INTEGER PRIMARY KEY CHECK (id = 1), offset INTEGER NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO discovery_cursor (id, offset) VALUES (1, 0)")


def next_board_offset(conn: sqlite3.Connection, n_boards: int) -> int:
    """Release 1 / S1.5 rotation: returns the current fetch-order offset and advances it by
    one (mod n_boards), so consecutive runs walk the registry starting from a different
    board -- the boards whose 6h cache has gone stale get refetched in rotating order rather
    than always the same first-listed ones. n_boards <= 0 -> 0, cursor untouched."""
    if n_boards <= 0:
        return 0
    _ensure_cursor_table(conn)
    row = conn.execute("SELECT offset FROM discovery_cursor WHERE id = 1").fetchone()
    current = int(row["offset"]) % n_boards
    conn.execute("UPDATE discovery_cursor SET offset = ? WHERE id = 1", ((current + 1) % n_boards,))
    conn.commit()
    return current


def get_cached_job_detail(conn: sqlite3.Connection, canonical_url: str, ttl_hours: int = 24) -> Optional[str]:
    """The cached plain-text description for one listing if fetched within ttl_hours, else
    None. An empty string is a real cached value (a fetch that returned nothing), distinct
    from None (never fetched / stale)."""
    row = conn.execute(
        "SELECT fetched_at, description_text FROM job_detail_cache WHERE canonical_url = ?", (canonical_url,)
    ).fetchone()
    if row is None:
        return None
    fetched_at = datetime.fromisoformat(row["fetched_at"])
    if datetime.now(timezone.utc) - fetched_at > timedelta(hours=ttl_hours):
        return None
    return row["description_text"]


def save_cached_job_detail(conn: sqlite3.Connection, canonical_url: str, description_text: str) -> None:
    conn.execute(
        "INSERT INTO job_detail_cache (canonical_url, fetched_at, description_text) VALUES (?, ?, ?) "
        "ON CONFLICT(canonical_url) DO UPDATE SET fetched_at = excluded.fetched_at, "
        "description_text = excluded.description_text",
        (canonical_url, datetime.now(timezone.utc).isoformat(), description_text),
    )
    conn.commit()


def get_cached_board(
    conn: sqlite3.Connection, provider: str, board_token: str, ttl_hours: int = DEFAULT_TTL_HOURS
) -> Optional[tuple[str, Optional[int], list[dict]]]:
    """Returns (status, http_status, listings) if a fresh (< ttl_hours old) cache entry
    exists, else None -- caller re-fetches live and calls save_cached_board on a miss."""
    row = conn.execute(
        "SELECT * FROM board_cache WHERE provider = ? AND board_token = ?", (provider, board_token)
    ).fetchone()
    if row is None:
        return None
    fetched_at = datetime.fromisoformat(row["fetched_at"])
    if datetime.now(timezone.utc) - fetched_at > timedelta(hours=ttl_hours):
        return None
    return row["status"], row["http_status"], json.loads(row["listings_json"])


def get_last_good_board(conn: sqlite3.Connection, provider: str, board_token: str) -> Optional[tuple[str, list[dict]]]:
    """(fetched_at, listings) of the last successful fetch of a board, at ANY age -- only for
    the labelled stale fallback when a live refetch failed (stages.discover_live_multi_cached);
    never used as if it were fresh."""
    row = conn.execute(
        "SELECT fetched_at, listings_json FROM board_cache WHERE provider = ? AND board_token = ?", (provider, board_token)
    ).fetchone()
    if row is None:
        return None
    return row["fetched_at"], json.loads(row["listings_json"])


def save_cached_board(
    conn: sqlite3.Connection, provider: str, board_token: str,
    status: str, http_status: Optional[int], listings: list[dict],
) -> None:
    conn.execute(
        "INSERT INTO board_cache (provider, board_token, fetched_at, status, http_status, listings_json) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(provider, board_token) DO UPDATE SET "
        "fetched_at = excluded.fetched_at, status = excluded.status, "
        "http_status = excluded.http_status, listings_json = excluded.listings_json",
        (provider, board_token, datetime.now(timezone.utc).isoformat(), status, http_status, json.dumps(listings)),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Feed snapshot (Release 1 app surface): the last full `search` run's rows, so the Feed
# screen reads a few dozen JSON rows instead of re-parsing 66 cached board payloads.
# ---------------------------------------------------------------------------


def _ensure_feed_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS feed_snapshot ("
        "canonical_url TEXT PRIMARY KEY, row_json TEXT NOT NULL, position INTEGER NOT NULL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS feed_snapshot_meta (key TEXT PRIMARY KEY, value_json TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS feed_flags ("
        "canonical_url TEXT PRIMARY KEY, flag TEXT NOT NULL, set_at TEXT NOT NULL)"
    )


def save_feed_snapshot(conn: sqlite3.Connection, results: list, meta: dict) -> None:
    """Replaces the whole snapshot (rows AND meta) in one transaction. `results` are
    SearchResult dataclasses; position is the list index so the Feed keeps search's order."""
    import dataclasses

    _ensure_feed_tables(conn)
    with conn:
        conn.execute("DELETE FROM feed_snapshot")
        conn.execute("DELETE FROM feed_snapshot_meta")
        for position, r in enumerate(results):
            conn.execute(
                "INSERT OR REPLACE INTO feed_snapshot (canonical_url, row_json, position) VALUES (?, ?, ?)",
                (r.canonical_url, json.dumps(dataclasses.asdict(r), default=str), position),
            )
        for key, value in meta.items():
            conn.execute(
                "INSERT OR REPLACE INTO feed_snapshot_meta (key, value_json) VALUES (?, ?)",
                (key, json.dumps(value, default=str)),
            )


def update_feed_snapshot_meta(conn: sqlite3.Connection, updates: dict) -> None:
    """Merges keys into the meta without touching the rows (a --new-only run must not
    replace the full feed)."""
    _ensure_feed_tables(conn)
    with conn:
        for key, value in updates.items():
            conn.execute(
                "INSERT OR REPLACE INTO feed_snapshot_meta (key, value_json) VALUES (?, ?)",
                (key, json.dumps(value, default=str)),
            )


def load_feed_snapshot(conn: sqlite3.Connection) -> tuple[list, dict]:
    """(rows as SearchResult objects in position order, meta dict); ([], {}) when empty.
    Unknown keys in a stored row are ignored and missing ones take the dataclass defaults,
    so a snapshot written by an older SearchResult shape still loads."""
    import dataclasses

    from app.pipeline.records import SearchResult

    _ensure_feed_tables(conn)
    field_names = {f.name for f in dataclasses.fields(SearchResult)}
    rows = []
    for row in conn.execute("SELECT row_json FROM feed_snapshot ORDER BY position"):
        data = json.loads(row["row_json"])
        rows.append(SearchResult(**{k: v for k, v in data.items() if k in field_names}))
    meta = {row["key"]: json.loads(row["value_json"]) for row in conn.execute("SELECT key, value_json FROM feed_snapshot_meta")}
    return rows, meta


def set_feed_flag(conn: sqlite3.Connection, canonical_url: str, flag: Optional[str]) -> None:
    """The user's own hide/save mark on a Feed row; None removes it."""
    _ensure_feed_tables(conn)
    with conn:
        if flag is None:
            conn.execute("DELETE FROM feed_flags WHERE canonical_url = ?", (canonical_url,))
        else:
            conn.execute(
                "INSERT OR REPLACE INTO feed_flags (canonical_url, flag, set_at) VALUES (?, ?, ?)",
                (canonical_url, flag, datetime.now(timezone.utc).isoformat()),
            )


def get_feed_flags(conn: sqlite3.Connection) -> dict[str, str]:
    _ensure_feed_tables(conn)
    return {row["canonical_url"]: row["flag"] for row in conn.execute("SELECT canonical_url, flag FROM feed_flags")}


# ---------------------------------------------------------------------------
# Assessment results (Release 2, S2.1/S2.2): every `assess <link>` result, kept in order so
# the match panel can render the latest one, `answer <id> <n>` can find its questions, and a
# re-assess can be diffed against the previous one. Never the model's raw output -- the
# already-gated, fact-ID-verified result dict commands.assess_listing returns.
# ---------------------------------------------------------------------------


def _ensure_assessment_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS assessment_results ("
        "id TEXT PRIMARY KEY, canonical_url TEXT NOT NULL, assessed_at TEXT NOT NULL, result_json TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_assessment_results_link ON assessment_results(canonical_url, assessed_at)")


def _assessment_record(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "canonical_url": row["canonical_url"], "assessed_at": row["assessed_at"],
            "result": json.loads(row["result_json"])}


def save_assessment_result(conn: sqlite3.Connection, canonical_url: str, result: dict) -> str:
    """Stores one assessment result; returns its short id (12 hex chars), which `assess`
    prints and `answer` accepts."""
    import hashlib

    _ensure_assessment_table(conn)
    assessed_at = datetime.now(timezone.utc).isoformat()
    short_id = hashlib.sha256(f"{canonical_url}|{assessed_at}".encode()).hexdigest()[:12]
    with conn:
        conn.execute(
            "INSERT INTO assessment_results (id, canonical_url, assessed_at, result_json) VALUES (?, ?, ?, ?)",
            (short_id, canonical_url, assessed_at, json.dumps(result, default=str)),
        )
    return short_id


def load_assessment_by_id(conn: sqlite3.Connection, short_id: str) -> Optional[dict]:
    _ensure_assessment_table(conn)
    row = conn.execute("SELECT * FROM assessment_results WHERE id = ?", (short_id,)).fetchone()
    return _assessment_record(row) if row else None


def load_assessment_by_link(conn: sqlite3.Connection, canonical_url: str) -> Optional[dict]:
    """The most recent stored assessment for a listing link, or None."""
    _ensure_assessment_table(conn)
    row = conn.execute(
        "SELECT * FROM assessment_results WHERE canonical_url = ? ORDER BY assessed_at DESC LIMIT 1", (canonical_url,)
    ).fetchone()
    return _assessment_record(row) if row else None


load_latest_assessment = load_assessment_by_link


def load_previous_assessment(conn: sqlite3.Connection, canonical_url: str) -> Optional[dict]:
    """The second most recent stored assessment for a link (the one a re-assess is diffed
    against), or None when there has been only one."""
    _ensure_assessment_table(conn)
    row = conn.execute(
        "SELECT * FROM assessment_results WHERE canonical_url = ? ORDER BY assessed_at DESC LIMIT 1 OFFSET 1",
        (canonical_url,),
    ).fetchone()
    return _assessment_record(row) if row else None


def is_new(conn: sqlite3.Connection, canonical_url: str) -> bool:
    row = conn.execute("SELECT 1 FROM seen_listings WHERE canonical_url = ?", (canonical_url,)).fetchone()
    return row is None


def seen_listing_rows(conn: sqlite3.Connection) -> list[dict]:
    """Every previously seen listing, for app.pipeline.dedup.find_prior_posting's repost
    check. Read once per search run, BEFORE this run's rows are marked seen."""
    rows = conn.execute("SELECT canonical_url, employer, title, first_seen_at FROM seen_listings").fetchall()
    return [dict(r) for r in rows]


def _ensure_repost_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS repost_flags ("
        "canonical_url TEXT PRIMARY KEY, repost_of TEXT NOT NULL, prior_first_seen_at TEXT, flagged_at TEXT NOT NULL)"
    )


def save_repost_flag(conn: sqlite3.Connection, canonical_url: str, repost_of: str, prior_first_seen_at: Optional[str]) -> None:
    """Persists a search-time repost flag so it survives later runs (where the row is no
    longer new and the flag could not be recomputed). First flag wins."""
    _ensure_repost_table(conn)
    conn.execute(
        "INSERT OR IGNORE INTO repost_flags (canonical_url, repost_of, prior_first_seen_at, flagged_at) VALUES (?, ?, ?, ?)",
        (canonical_url, repost_of, prior_first_seen_at, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def load_repost_flags(conn: sqlite3.Connection) -> dict[str, dict]:
    _ensure_repost_table(conn)
    rows = conn.execute("SELECT canonical_url, repost_of, prior_first_seen_at FROM repost_flags").fetchall()
    return {r["canonical_url"]: {"repost_of": r["repost_of"], "prior_first_seen_at": r["prior_first_seen_at"] or ""} for r in rows}


def mark_seen(conn: sqlite3.Connection, canonical_url: str, employer: str, title: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO seen_listings (canonical_url, employer, title, first_seen_at) VALUES (?, ?, ?, ?)",
        (canonical_url, employer, title, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
