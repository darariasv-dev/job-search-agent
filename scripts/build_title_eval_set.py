#!/usr/bin/env python3
"""Section G1.2 (gap-register remediation Tier 1, 2026-09-12) -- the ONE model call explicitly
authorized in Tier 1 (every other Tier 1 item is ordinary code). Labels every distinct real
posting title already seen across the known companies as in_family / adjacent / out, against
the approved role taxonomy, to build a real precision/recall eval set for
app/tools/title_matching.py BEFORE tuning it further by intuition.

Real network calls (Greenhouse/Lever public JSON APIs, same as every other sourcing path) and
one labeling task, chunked into at most MAX_LIVE_CALLS_PER_RUN live Claude calls through
app.pipeline.router (finished chunks are cached, so a rerun never pays for them twice).
Writes tests/fixtures/title_eval.jsonl. Does not touch data/agent.db.

Run: python scripts/build_title_eval_set.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.db.connection import init_db
from app.pipeline import cache as pipeline_cache
from app.pipeline.router import HeadlessCallFailed, call_model
from app.tools import job_boards, role_taxonomy
from app.workers import board_sourcing

PILOT_DB_PATH = Path("data/pilot/outreach_pilot_20260912_000106.db")
OUTPUT_PATH = Path("tests/fixtures/title_eval.jsonl")

LABEL_SCHEMA = {
    "type": "object",
    "properties": {
        "labels": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "label": {"type": "string", "enum": ["in_family", "adjacent", "out"]},
                },
                "required": ["title", "label"],
            },
        },
    },
    "required": ["labels"],
}

LABEL_PROMPT_TEMPLATE = """Label each real job posting title below against this approved role \
family. Return exactly one label per title, in the same order given, never skipping or \
merging titles.

Approved role family: {primary_role_family}
Closely related titles (label these "in_family" whenever a posting title is clearly the same \
kind of role): {closely_related_titles}
Explicitly excluded families (label these "out", even if AI/ML/platform-adjacent):
{excluded_role_families}

Labels:
- "in_family": a genuine product-management role for AI/agentic/enterprise-platform products,
  matching the approved role family above.
- "adjacent": a real product-management role, but not clearly AI/agentic/platform-focused, OR
  an AI/ML-adjacent role that isn't itself product management (e.g. AI-focused engineering,
  data science, customer-facing AI roles) -- genuinely ambiguous, not a clean yes or no.
- "out": clearly not this role family at all (e.g. general software engineering, sales,
  design, finance, unrelated domains).

Titles (JSON array, {count} items):
{titles_json}

Respond with JSON matching the schema exactly: one {{"title": ..., "label": ...}} per input \
title, same order, same count.
"""


def gather_distinct_titles(pilot_db_path: Path) -> list[dict]:
    # init_db, not a raw sqlite3.connect -- applies any migrations this pre-existing pilot
    # database predates (e.g. migration 0015_thinking_tokens.sql, added mid-session; a bare
    # connect() bypasses the migration runner entirely and this exact gap caused a real
    # `no such column: thinking_tokens` failure the first time this script ran, 2026-09-12).
    conn = init_db(pilot_db_path)
    rows = conn.execute("SELECT DISTINCT ats_platform, company_slug FROM known_company_boards").fetchall()
    conn.close()

    seen = set()
    postings = []
    for row in rows:
        fetcher = getattr(job_boards, board_sourcing._FETCHER_NAMES[row["ats_platform"]])
        listings = fetcher(row["company_slug"])
        for listing in listings:
            title = (listing.get("title") or "").strip()
            if title and title not in seen:
                seen.add(title)
                postings.append({"company": row["company_slug"], "title": title})
    return postings


CHUNK_SIZE = 150
MAX_LIVE_CALLS_PER_RUN = 10
PURPOSE = "title_eval_labeling"


def _live_calls(conn: sqlite3.Connection) -> int:
    """Ledger rows for this purpose; a cache hit writes none."""
    return conn.execute("SELECT COUNT(*) FROM headless_calls WHERE purpose = ?", (PURPOSE,)).fetchone()[0]


def _label_chunk(
    conn: sqlite3.Connection, taxonomy, titles: list[str], cache_conn: sqlite3.Connection,
) -> list[dict]:
    prompt = LABEL_PROMPT_TEMPLATE.format(
        primary_role_family=taxonomy.primary_role_family,
        closely_related_titles=", ".join(taxonomy.closely_related_titles),
        excluded_role_families="\n".join(f"- {f['family']}: {f['reason']}" for f in taxonomy.excluded_role_families),
        count=len(titles),
        titles_json=json.dumps(titles),
    )
    result_text = call_model(
        conn, prompt, purpose=PURPOSE, json_schema=LABEL_SCHEMA, timeout_seconds=180, cache_conn=cache_conn,
    )
    parsed = json.loads(result_text)
    return parsed["labels"]


def label_titles(conn: sqlite3.Connection, titles: list[str]) -> list[dict]:
    """A single 1,073-title call reliably timed out even at 480s (confirmed live,
    2026-09-12) -- too much structured output for one turn. Chunked into CHUNK_SIZE-title
    calls instead; still "titles only," still the one authorized labeling task for this eval
    set, just split across multiple bounded calls rather than one oversized one."""
    taxonomy = role_taxonomy.load_taxonomy()
    if taxonomy is None or not taxonomy.approved:
        raise RuntimeError("no approved role taxonomy found -- run this only after one is persisted and approved")

    os.environ["AGENT_USE_LIVE_CLAUDE"] = "1"
    all_labels: list[dict] = []
    calls_before = _live_calls(conn)
    cache_conn = pipeline_cache.get_connection()
    try:
        for i in range(0, len(titles), CHUNK_SIZE):
            if _live_calls(conn) - calls_before >= MAX_LIVE_CALLS_PER_RUN:
                raise HeadlessCallFailed(
                    f"stopped at the {MAX_LIVE_CALLS_PER_RUN}-call cap after {i} of {len(titles)} titles; "
                    "nothing written. Finished chunks are cached -- rerun to continue."
                )
            chunk = titles[i:i + CHUNK_SIZE]
            print(f"  labeling titles {i+1}-{i+len(chunk)} of {len(titles)}...")
            all_labels.extend(_label_chunk(conn, taxonomy, chunk, cache_conn))
    finally:
        cache_conn.close()
    return all_labels


def main() -> None:
    print(f"(reading known companies from {PILOT_DB_PATH} -- data/agent.db is never touched)")
    postings = gather_distinct_titles(PILOT_DB_PATH)
    print(f"distinct titles collected: {len(postings)}")

    titles = [p["title"] for p in postings]
    conn = init_db(PILOT_DB_PATH)
    try:
        labels = label_titles(conn, titles)
    except HeadlessCallFailed as exc:
        print(f"labeling call failed: {exc}")
        return
    finally:
        conn.close()

    if len(labels) != len(titles):
        print(f"WARNING: model returned {len(labels)} labels for {len(titles)} titles -- writing what came back, by title text match")

    label_by_title = {entry["title"]: entry["label"] for entry in labels}
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w") as f:
        for posting in postings:
            label = label_by_title.get(posting["title"], "unlabeled")
            f.write(json.dumps({"company": posting["company"], "title": posting["title"], "label": label}) + "\n")

    counts = {"in_family": 0, "adjacent": 0, "out": 0, "unlabeled": 0}
    for posting in postings:
        counts[label_by_title.get(posting["title"], "unlabeled")] += 1
    print(f"wrote {len(postings)} labeled titles to {OUTPUT_PATH}")
    print(f"label counts: {counts}")


if __name__ == "__main__":
    main()
