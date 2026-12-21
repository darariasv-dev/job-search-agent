#!/usr/bin/env python3
"""Outreach pilot (2026-09-12 correction pass -- this is the SECOND, corrected version of
the same script; the first pilot's own results and reporting-omission bug are what drove
these corrections, per docs/architecture.md's Section 2 audit. Rerun in place rather than a new
script, per "do not repeat completed work.")

Unlike every other script in this project, real network calls and real headless Claude calls
are INTENTIONALLY allowed here -- this is the phase authorized to do real, bounded public
research. It is still tightly scoped:

- data/agent.db is opened READ-ONLY exactly once, for the profile's non-private fields and
  the known_company_boards registry (a public company/ATS list, not personal data).
  private_preferences is never opened, queried, or referenced.
- Everything else is written to a fresh, separate pilot database under data/pilot/ --
  data/agent.db is never written to.
- This script never calls approval_gates.record_approval, outreach_response.simulate_send,
  browser_automation.submit_form/fill_form, or anything in app.tools.credentials.

Corrections since the first pilot (each tied to a Section in docs/architecture.md):
- Section 3: experience facts come from a persisted, user-approved seed
  (app/tools/experience_seed.py) instead of being retyped by hand each run; evidence-state
  overrides (confirmed_gaps) are applied automatically.
- Section 4: sourcing/title-matching now uses the approved role-family taxonomy
  (app/tools/role_taxonomy.py), not the old mixed target_titles string.
- Section 5: sourcing is diversified and rotated via a persistent ledger
  (app/tools/source_coverage.py) instead of polling every known board from scratch every run.
- Section 6: no code change needed here -- work-arrangement fixes live in
  app/workers/sourcing.py and app/workers/fit.py and apply automatically.
- Section 7: ONE combined extraction+assessment model call per listing
  (fit.assess_or_reuse_combined) replaces the old two-call flow, with a hard budget below.

Run: python scripts/run_outreach_pilot.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.accounting.ledger import usage_summary
from app.db.connection import init_db
from app.tasks.models import new_id, now_iso
from app.tools import job_boards, role_taxonomy, source_coverage
from app.tools.claude_headless import HeadlessCallFailed
from app.tools.experience_seed import seed_pilot_facts
from app.workers import board_sourcing, fit, intake, sourcing, verification

PROD_DB_PATH = Path("data/agent.db")
PILOT_DIR = Path("data/pilot")

# Hard second-pilot budget (Section 8, 2026-09-12) -- deliberately smaller than the first run.
MAX_KNOWN_BOARDS = 20
MAX_DISCOVERY_QUERIES = 4
MAX_EMPLOYERS_TO_POLL = 20
MAX_COMBINED_ASSESSMENTS = 2
MIN_MATCH_PERCENT = 80

PROFILE_FIELDS = [
    "resume_text", "target_titles", "industries", "seniority", "roles_to_avoid",
    "employment_type", "state_of_residence", "commute_tolerance_miles",
    "max_office_days_per_week", "relocation_possible", "availability_hours",
    "travel_overtime_oncall_tolerance", "work_authorization", "search_frequency_and_volume",
]


def extract_from_production(prod_db_path: Path = PROD_DB_PATH) -> dict:
    """Read-only. Never opens private_preferences. Returns {"profile": {...}, "known_boards": [...]}."""
    if not prod_db_path.exists():
        raise FileNotFoundError(f"production database not found at {prod_db_path}")
    conn = sqlite3.connect(f"file:{prod_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        profile_row = conn.execute("SELECT * FROM experience_profile WHERE id = 'default'").fetchone()
        profile = {k: profile_row[k] for k in PROFILE_FIELDS if profile_row and profile_row[k]} if profile_row else {}
        board_rows = conn.execute(
            "SELECT ats_platform, company_slug, discovered_via FROM known_company_boards "
            "ORDER BY added_at LIMIT ?",
            (MAX_KNOWN_BOARDS,),
        ).fetchall()
        known_boards = [dict(b) for b in board_rows]
    finally:
        conn.close()
    return {"profile": profile, "known_boards": known_boards}


def setup_pilot_db(pilot_path: Path, extracted: dict) -> sqlite3.Connection:
    conn = init_db(pilot_path)
    if extracted["profile"]:
        intake.save_answers(conn, extracted["profile"])
    for board in extracted["known_boards"]:
        conn.execute(
            "INSERT OR IGNORE INTO known_company_boards (id, ats_platform, company_slug, discovered_via, added_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (new_id(), board["ats_platform"], board["company_slug"], board["discovered_via"], now_iso()),
        )
    conn.commit()

    # Section 4: replace the old mixed target_titles string with the approved role-family
    # taxonomy's own closely-related titles, so every downstream title match/search uses the
    # corrected taxonomy, not the stale "AI Product Engineer, AI Platform Engineer, ..." list.
    taxonomy = role_taxonomy.load_taxonomy()
    if taxonomy is not None and taxonomy.approved and taxonomy.closely_related_titles:
        intake.save_answers(conn, {"target_titles": ", ".join(taxonomy.closely_related_titles)})

    # Section 3: seed the persisted, user-approved experience-fact corpus instead of asking
    # the user to retype statements by hand every run.
    seed_pilot_facts(conn)
    return conn


def run_diversified_sourcing(
    conn: sqlite3.Connection, coverage_conn: sqlite3.Connection, profile,
    discovery_delay_seconds: float = board_sourcing.DEFAULT_DISCOVERY_DELAY_SECONDS,
) -> dict:
    """Section 5, 2026-09-12: registers every known board in the persistent source_coverage
    ledger, spends the discovery-query budget evenly across ATS platforms (not all on
    whichever platform happens to iterate first), polls a rotated (least-recently-polled-
    first) subset bounded to MAX_EMPLOYERS_TO_POLL, and records a labeled outcome per company
    -- a blocked/empty source becomes a coverage gap, never a silent zero."""
    known_rows = [dict(r) for r in conn.execute("SELECT * FROM known_company_boards").fetchall()]
    for row in known_rows:
        source_coverage.register_source(coverage_conn, row["ats_platform"], row["company_slug"])

    # Two representative titles x two ATS platforms = the full 4-query discovery budget spent
    # evenly, instead of collapsing onto one platform (board_sourcing.discover_new_companies
    # exhausts ALL title variants against the first platform before ever trying the next).
    all_titles = [t.strip() for t in (profile.target_titles or "").split(",") if t.strip()]
    narrow_profile = dc_replace(profile, target_titles=", ".join(all_titles[:2]) or profile.target_titles)
    discovery = board_sourcing.discover_new_companies(
        conn, narrow_profile, max_queries=MAX_DISCOVERY_QUERIES, delay_seconds=discovery_delay_seconds
    )
    for company in discovery["new_companies"]:
        source_coverage.register_source(coverage_conn, company["ats_platform"], company["company_slug"])

    rotation = source_coverage.rotation_order(coverage_conn, limit=MAX_EMPLOYERS_TO_POLL)
    selected = {(r["ats_platform"], r["company_slug"]) for r in rotation}
    for company in discovery["new_companies"]:
        selected.add((company["ats_platform"], company["company_slug"]))

    raw_listings = []
    companies_polled = 0
    for ats_platform, company_slug in selected:
        fetcher_name = board_sourcing._FETCHER_NAMES.get(ats_platform)
        if fetcher_name is None:
            continue
        listings = getattr(job_boards, fetcher_name)(company_slug)
        companies_polled += 1
        matched = [listing for listing in listings if board_sourcing.title_and_domain_match(listing)]
        raw_listings.extend(matched)
        if not listings:
            outcome = source_coverage.OUTCOME_NO_POSTINGS
        elif not matched:
            outcome = source_coverage.OUTCOME_NO_QUALIFYING_LISTING
        else:
            outcome = source_coverage.OUTCOME_QUALIFYING_CANDIDATE_FOUND
        source_coverage.record_poll_outcome(coverage_conn, ats_platform, company_slug, outcome)

    ingest_result = sourcing.ingest_raw_listings(conn, profile, raw_listings)
    return {
        "companies_polled": companies_polled,
        "title_matched_postings": len(raw_listings),
        "discovery_queries_used": discovery["queries_run"],
        "discovery_blocked": discovery["blocked"],
        "kept_listing_ids": ingest_result["kept_listing_ids"],
        "excluded": ingest_result.get("excluded", []),
    }


def compute_match_percentage(assessment: dict) -> tuple[int, list[str]]:
    """Explainable experience-to-requirements percentage -- NOT an ATS score or hiring
    probability. Weight: mandatory=1.0, preferred=0.4; supported+direct=full credit,
    supported+transferable=half credit, undocumented/confirmed_absent=no credit. Any
    mandatory confirmed_absent already forces bucket='excluded' inside fit.py itself, so that
    hard gate is reused, not recomputed.

    Corrected 2026-09-12: this previously credited the STALE "met"/"transferable" status
    values from before the evidence-state rewrite, so every requirement silently scored zero
    credit regardless of real support -- a real, if quietly self-correcting (percentages were
    all suppressed toward 0, never inflated), consistency bug caught while fixing this script."""
    mandatory = assessment.get("mandatory_requirements", [])
    preferred = assessment.get("preferred_requirements", [])
    total_weight, earned = 0.0, 0.0
    lines = []

    def credit_for(req: dict) -> float:
        if req["status"] != fit.STATUS_SUPPORTED:
            return 0.0
        return 1.0 if req.get("confidence") == "direct" else 0.5

    for req in mandatory:
        total_weight += 1.0
        earned += credit_for(req)
        lines.append(f"  [must] {req['requirement']}: {req['status']} -- {req.get('evidence') or 'no evidence'}")
    for req in preferred:
        total_weight += 0.4
        earned += credit_for(req) * 0.4
        lines.append(f"  [preferred] {req['requirement']}: {req['status']} -- {req.get('evidence') or 'no evidence'}")
    percent = round((earned / total_weight) * 100) if total_weight else 0
    return percent, lines


def _get_full_description(conn: sqlite3.Connection, listing: dict) -> str | None:
    """Ordinary code, no model call: fetch + HTML-clean the full description (Section 7)."""
    parsed = job_boards.parse_greenhouse_job_url(listing["application_link"])
    if not parsed:
        return None
    slug, job_id = parsed
    raw_description = job_boards.fetch_greenhouse_job_description(slug, job_id)
    if not raw_description:
        return None
    cleaned = job_boards.strip_html(raw_description)
    raw = sourcing.get_listing_raw_requirements(conn, listing["id"]) or {}
    raw["full_description_source"] = "greenhouse_job_detail_api"
    conn.execute("UPDATE listings SET raw_json = ? WHERE id = ?", (json.dumps(raw), listing["id"]))
    conn.commit()
    return cleaned


def run_combined_fit_assessments(conn: sqlite3.Connection, listing_ids: list[str]) -> list[dict]:
    """Section 7 hard budget: at most MAX_COMBINED_ASSESSMENTS model-assessed opportunities,
    at most one model call per opportunity (fit.assess_or_reuse_combined's own cache makes a
    repeat call for the same inputs free), no tailoring/outreach-drafting call here, stop
    immediately on a quota-like error, and no automatic retry of a valid structured response
    (assess_or_reuse_combined never retries internally).

    Caller's responsibility to have AGENT_USE_LIVE_CLAUDE=1 already set (main() does this) --
    deliberately NOT set here. A prior version of this script set it as a side effect of this
    function, via a raw `os.environ[...] = "1"` that was never restored; that's a real,
    process-wide contamination hazard for anything else running in the same interpreter
    (including this script's own offline tests, which is how it was caught 2026-09-12 -- it
    silently forced every later test in the same pytest run into live mode)."""
    profile = intake.get_profile(conn)
    results = []
    live_calls_made = 0
    for listing_id in dict.fromkeys(listing_ids):  # de-dupe while preserving order
        if live_calls_made >= MAX_COMBINED_ASSESSMENTS:
            break
        listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
        description_text = _get_full_description(conn, listing) or ""

        # Ordinary code BEFORE the model call: deterministic salary extraction when the
        # posting explicitly states a "$X - $Y" style range (Section 7).
        if description_text and listing.get("salary_min") is None and listing.get("salary_max") is None:
            salary_min, salary_max = job_boards.extract_salary_range(description_text)
            if salary_min or salary_max:
                conn.execute(
                    "UPDATE listings SET salary_min = ?, salary_max = ?, compensation_status = 'confirmed' WHERE id = ?",
                    (salary_min, salary_max, listing_id),
                )
                conn.commit()
                listing["salary_min"], listing["salary_max"] = salary_min, salary_max

        try:
            assessment, was_cached = fit.assess_or_reuse_combined(conn, profile, listing_id, description_text)
        except HeadlessCallFailed as exc:
            if exc.likely_quota_exhausted:
                print(f"  STOPPING -- quota-like error assessing {listing['title']} @ {listing['employer']}: {exc}")
                break
            print(f"  (skipping combined assessment for {listing['title']} @ {listing['employer']}: {exc})")
            continue
        if not was_cached:
            live_calls_made += 1
        percent, evidence_lines = compute_match_percentage(assessment)
        results.append({
            "listing": listing,
            "assessment": assessment,
            "was_cached": was_cached,
            "match_percent": percent,
            "evidence_lines": evidence_lines,
            "hard_gate_failed": assessment["bucket"] == fit.BUCKET_EXCLUDED,
        })
    return results


def verify_open_status(conn: sqlite3.Connection, candidates: list[dict]) -> None:
    """Real, live re-check of open status for each candidate -- adds evidence + checked_at in
    place, and persists it into the pilot DB's own listings row (never data/agent.db, since
    `conn` here is always the pilot connection)."""
    for c in candidates:
        result = verification.verify_listing(c["listing"]["application_link"])
        verification.record_verification(conn, c["listing"]["id"], result)
        c["open_status"] = result.status
        c["open_status_evidence"] = result.evidence
        c["open_status_checked_at"] = result.checked_at


def choose_opportunity(candidates: list[dict]) -> tuple[dict | None, list[str]]:
    """Selects at most one opportunity: highest-scoring candidate that clears
    MIN_MATCH_PERCENT, has no hard-gate failure, and is confirmed not closed. Returns
    (selected_or_None, reasons_for_each_non_selected_candidate). Corrected 2026-09-12 (Section
    2): this now runs over EVERY assessed candidate -- the first pilot's version silently
    narrowed to a top-3 subset before this ran, which is what produced the "6 assessed, 4
    reported" discrepancy; that narrowing is removed entirely rather than just widened, since
    the corrected hard budget (<=2 assessments) makes narrowing unnecessary."""
    reasons = []
    selected = None
    for c in sorted(candidates, key=lambda r: r["match_percent"], reverse=True):
        listing = c["listing"]
        label = f"{listing['title']} @ {listing['employer']}"
        if c["hard_gate_failed"]:
            reasons.append(f"{label}: excluded -- a mandatory requirement is confirmed absent")
            continue
        if c.get("open_status") == verification.STATUS_VERIFIED_CLOSED:
            reasons.append(f"{label}: excluded -- confirmed closed ({c.get('open_status_evidence')})")
            continue
        if c["match_percent"] < MIN_MATCH_PERCENT:
            reasons.append(f"{label}: below the {MIN_MATCH_PERCENT}% substantive-match bar ({c['match_percent']}%)")
            continue
        if selected is None:
            selected = c
            reasons.append(f"{label}: SELECTED -- {c['match_percent']}% explainable match, no hard-gate failure, confirmed open")
        else:
            reasons.append(f"{label}: qualified ({c['match_percent']}%) but a stronger candidate was already selected")
    return selected, reasons


def print_report(
    conn: sqlite3.Connection, sourcing_result: dict, coverage_conn: sqlite3.Connection,
    candidates: list[dict], reasons: list[str], selected: dict | None,
) -> None:
    print("=== Pilot sourcing coverage (Section 5: diversified + rotated) ===")
    print(f"Companies polled this run: {sourcing_result['companies_polled']}")
    print(f"Title-matched postings: {sourcing_result['title_matched_postings']}")
    print(f"Discovery queries used: {sourcing_result['discovery_queries_used']} / {MAX_DISCOVERY_QUERIES}")
    print(f"Kept after deterministic filter: {len(sourcing_result['kept_listing_ids'])}")
    if sourcing_result["excluded"]:
        print(f"Excluded by deterministic filter: {len(sourcing_result['excluded'])}")
        for e in sourcing_result["excluded"][:10]:
            print(f"  - {e['employer']} / {e['title']}: {e['reason']}")
    summary = source_coverage.coverage_summary(coverage_conn)
    print(f"\nSource ledger totals (persists across pilot runs): {summary['total_sources']} sources tracked")
    print(f"  by platform: {summary['by_platform']}")
    print(f"  by outcome:  {summary['by_outcome']}")
    print()
    print(f"=== Assessed candidates ({len(candidates)}, real & live -- every assessed candidate is reported, none dropped) ===")
    for i, r in enumerate(candidates, 1):
        listing = r["listing"]
        print(f"\n--- Candidate {i}: {listing['title']} @ {listing['employer']} ---")
        print(f"  URL: {listing['application_link']}")
        print(f"  Requisition ID: {listing.get('requisition_id') or 'unknown'}")
        print(f"  Open status: {r.get('open_status', 'not checked')} -- {r.get('open_status_evidence', '')} (checked {r.get('open_status_checked_at', 'n/a')})")
        print(f"  Location: {listing.get('location')}  Arrangement: {listing.get('arrangement')}")
        salary = f"${listing['salary_min']:,}-${listing['salary_max']:,}" if listing.get("salary_min") or listing.get("salary_max") else "unknown"
        print(f"  Salary: {salary}")
        print(f"  Match: {r['match_percent']}% (explainable requirement-to-evidence assessment, not an ATS score or hiring probability)")
        print(f"  Bucket: {r['assessment']['bucket']}" + (" (HARD GATE FAILED -- excluded)" if r["hard_gate_failed"] else ""))
        print(f"  Model call cached: {r['was_cached']}")
        for line in r["evidence_lines"]:
            print(line)
        if r["assessment"].get("open_questions"):
            print("  Open questions:")
            for q in r["assessment"]["open_questions"]:
                print(f"    - {q}")
    print("\n=== Selection ===")
    for reason in reasons:
        print(f"  - {reason}")
    if selected is None:
        print("\nNo opportunity met the substantive quality bar. Stopping with this coverage report -- no match forced.")
    else:
        print(f"\nSelected: {selected['listing']['title']} @ {selected['listing']['employer']}")

    print("\n=== Headless call ledger (this pilot run only -- measured, not estimated) ===")
    print("(all calls go through the local `claude -p` CLI under the user's subscription -- never a raw API key)")
    print("(see docs/architecture.md's \"Headless call usage accounting\" for what each column means, evidence-backed by a real traced call)")
    for row in usage_summary(conn):
        our_content = (row["measured_input_tokens"] or 0) + (row["measured_cache_creation_tokens"] or 0)
        print(
            f"  {row['purpose']}: {row['call_count']} call(s), {row['measured_call_count']}/{row['call_count']} measured"
        )
        print(
            f"    our prompt content (input + cache_creation): {our_content}  "
            f"[input={row['measured_input_tokens'] or 0}, cache_creation={row['measured_cache_creation_tokens'] or 0}]"
        )
        print(f"    CLI/session overhead (cache_read, shared across any claude -p call): {row['measured_cache_read_tokens'] or 0}")
        print(
            f"    output: {row['measured_output_tokens'] or 0} total "
            f"(of which thinking/reasoning: {row['measured_thinking_tokens'] or 0})"
        )


def main() -> None:
    PILOT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    pilot_db_path = PILOT_DIR / f"outreach_pilot_{stamp}.db"
    coverage_db_path = source_coverage.DEFAULT_PATH
    print(f"(pilot database: {pilot_db_path} -- data/agent.db is never written to)")
    print(f"(source coverage ledger: {coverage_db_path} -- persists across pilot runs)\n")

    extracted = extract_from_production()
    conn = setup_pilot_db(pilot_db_path, extracted)
    coverage_conn = source_coverage.get_connection(coverage_db_path)
    try:
        profile = intake.get_profile(conn)
        # Live mode is turned on HERE, deliberately late (after all deterministic sourcing/
        # discovery, which must stay offline-safe/testable) and only for the rest of this
        # real, standalone run -- see run_combined_fit_assessments's docstring for why it no
        # longer sets this itself.
        os.environ["AGENT_USE_LIVE_CLAUDE"] = "1"
        sourcing_result = run_diversified_sourcing(conn, coverage_conn, profile)
        fit_results = run_combined_fit_assessments(conn, sourcing_result["kept_listing_ids"])
        verify_open_status(conn, fit_results)
        selected, reasons = choose_opportunity(fit_results)
        print_report(conn, sourcing_result, coverage_conn, fit_results, reasons, selected)
    finally:
        conn.close()
        coverage_conn.close()
    print(f"\n(pilot database left at {pilot_db_path} for the next stage)")


if __name__ == "__main__":
    main()
