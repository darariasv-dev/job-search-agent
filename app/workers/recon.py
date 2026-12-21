"""Pre-submission pattern-recognition pass (2026-09-10):
before the agent ever performs a real submission, it should visit ~100 real, relevant job
postings, go through each application process to extract its structure, and NEVER submit any
of them -- since application flows are usually alike, a corpus of
how real application flows work should exist before the first live submission is attempted.

Sourcing (2026-09-11, rewritten): NOT the opaque claude-tool-loop search anymore -- see
app/tools/job_boards.py and app/workers/board_sourcing.py's module docstrings for why (a real
call spent ~10 minutes and 11,316 output tokens and returned nothing). Each batch now: (1) polls every already-known company's own
public JSON board API directly -- zero search, zero bot-detection risk, safe to run freely;
(2) runs a small, capped, paced number of real searches ONLY to discover NEW company slugs to
add to that known list for future batches, never a burst.

Structurally incapable of submitting anything: this module calls only
app/workers/board_sourcing.py (source + trust-check + deterministic-filter, zero
fit-assessment call) and app/workers/requirement_discovery.discover_requirements (read-only
Playwright inspection -- calls browser_automation.extract_form_structure, never fill_form or
submit_form). Neither app/workers/submission.py nor browser_automation.submit_form is
imported here at all -- not a prompted promise, a structural fact.

One-time bootstrap, not a recurring cost: app/workers/submission.py's submit_application
checks corpus_size() only until the FIRST application ever reaches submitted_confirmed: see
that module's gate for the exact logic. This module doesn't know or care about that gate --
it just builds and reports on the corpus.

Deliberately paced, not a single 100-listing burst: reaching a 100-listing corpus takes
multiple calls across multiple sessions by design, so it stays slow and polite -- there is no code path here that tries to reach 100 in one
invocation.
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter
from typing import Optional

from app.workers import board_sourcing, requirement_discovery, source_trust
from app.workers.intake import ExperienceProfile

DEFAULT_TARGET_COUNT = 100


def run_recon_batch(conn: sqlite3.Connection, profile: ExperienceProfile, task_id: Optional[str] = None) -> dict:
    """One bounded batch: poll every known company's board directly (safe, unlimited), then a
    small capped/paced search to discover a few new companies for future batches, then inspect
    the real application form of every newly kept listing that hasn't been inspected yet.
    Never calls fit.assess_or_reuse, tailoring.*, or anything in submission.py."""
    poll_result = board_sourcing.poll_known_boards(conn, profile)
    discovery_result = board_sourcing.discover_new_companies(conn, profile)

    kept_ids = poll_result["kept_listing_ids"]
    new_discoveries = 0
    for listing_id in kept_ids:
        row = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
        if row is None:
            continue
        listing_row = dict(row)
        already = requirement_discovery.get_cached_discovery(
            conn, listing_row["id"], listing_row["application_link"], listing_row["content_hash"]
        )
        if already is not None:
            continue
        requirement_discovery.discover_requirements(conn, listing_row)
        new_discoveries += 1

    total = corpus_size(conn)
    target = target_count()
    return {
        "companies_polled": poll_result["companies_polled"],
        "title_matched_postings": poll_result["title_matched_postings"],
        "new_listings_sourced": len(kept_ids),
        "excluded": poll_result.get("excluded", []),
        "new_companies_discovered": discovery_result["new_companies"],
        "search_queries_run": discovery_result["queries_run"],
        "search_blocked": discovery_result["blocked"],
        "new_discoveries": new_discoveries,
        "corpus_total": total,
        "target": target,
        "remaining": max(0, target - total),
    }


def corpus_size(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS c FROM requirement_discovery").fetchone()["c"]


def target_count() -> int:
    return int(os.environ.get("AGENT_RECON_TARGET_COUNT", str(DEFAULT_TARGET_COUNT)))


GATE_PASSED_EMPLOYER_SUPERVISED_FILL = "employer_supervised_fill_on_record"
GATE_PASSED_CORPUS = "recon_corpus_meets_target"
GATE_BLOCKED = "first_fill_not_supervised"


def employer_attended_fill_count(conn: sqlite3.Connection, employer: str) -> int:
    """User-APPROVED attended fills on record for listings of this employer (case-insensitive
    exact employer name): mode supervised (human at the keyboard) or agent_attended (agent
    fills in a visible browser, user policy 2026-09-13) -- in both, the human element is the
    user's review and approval of the filled form. pending_review / rejected / blocked_* rows
    and unattended fills never count."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS c
        FROM form_fill_records f JOIN listings l ON l.id = f.listing_id
        WHERE f.mode IN ('supervised', 'agent_attended') AND f.status = 'approved' AND lower(l.employer) = lower(?)
        """,
        (employer,),
    ).fetchone()
    return int(row["c"])


employer_supervised_fill_count = employer_attended_fill_count  # earlier name, kept for callers/tests


def first_submission_gate(conn: sqlite3.Connection, employer: str) -> dict:
    """docs/submission_policy.md (2026-09-13): supervised-first-fill-per-employer. Passes when
    this employer has >= 1 approved supervised fill on record (primary), OR the corpus-wide
    recon count meets the target (secondary signal, never the sole requirement). Returns the
    evidence either way so the caller can report exactly why. Callers apply this only until
    the first application ever reaches submitted_confirmed (see submission.py)."""
    fills = employer_attended_fill_count(conn, employer)
    corpus = corpus_size(conn)
    target = target_count()
    if fills >= 1:
        return {"passed": True, "reason": GATE_PASSED_EMPLOYER_SUPERVISED_FILL, "employer": employer,
                "employer_supervised_fills": fills, "corpus_size": corpus, "required_corpus": target}
    if corpus >= target:
        return {"passed": True, "reason": GATE_PASSED_CORPUS, "employer": employer,
                "employer_supervised_fills": fills, "corpus_size": corpus, "required_corpus": target}
    return {"passed": False, "reason": GATE_BLOCKED, "employer": employer,
            "employer_supervised_fills": fills, "corpus_size": corpus, "required_corpus": target,
            "how_to_clear": "complete and approve one supervised fill for this employer (jobs fill -> review -> approve in the app)"}


def pattern_report(conn: sqlite3.Connection) -> dict:
    """Aggregates every requirement_discovery row into human-readable pattern statistics.
    Pure read/aggregate over existing data -- no new table."""
    rows = [dict(r) for r in conn.execute("SELECT * FROM requirement_discovery").fetchall()]
    total = len(rows)
    if total == 0:
        return {
            "total_inspected": 0, "distinct_domains": 0, "pct_requires_account": None,
            "pct_requires_captcha": None, "pct_has_assessment_or_declaration": None,
            "top_field_labels": [], "blocked_reasons": {},
        }

    domains = Counter()
    label_counter = Counter()
    blocked_reasons = Counter()
    requires_account_count = 0
    requires_captcha_count = 0
    has_assessment_count = 0

    for row in rows:
        host = source_trust.host_of(row["application_link"])
        if host:
            domains[host] += 1
        if row.get("requires_account"):
            requires_account_count += 1
        if row.get("requires_captcha"):
            requires_captcha_count += 1
        if row.get("has_assessment_or_declaration"):
            has_assessment_count += 1
        if row.get("blocked_reason"):
            blocked_reasons[row["blocked_reason"]] += 1
        try:
            fields = json.loads(row.get("required_fields_json") or "[]")
        except json.JSONDecodeError:
            fields = []
        for field in fields:
            label = (field or {}).get("label")
            if label:
                label_counter[label] += 1

    return {
        "total_inspected": total,
        "distinct_domains": len(domains),
        "pct_requires_account": round(100 * requires_account_count / total, 1),
        "pct_requires_captcha": round(100 * requires_captcha_count / total, 1),
        "pct_has_assessment_or_declaration": round(100 * has_assessment_count / total, 1),
        "top_field_labels": label_counter.most_common(20),
        "blocked_reasons": dict(blocked_reasons),
    }
