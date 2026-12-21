"""Deterministic, code-driven job discovery (2026-09-11) -- see app/tools/job_boards.py's
module docstring for the full rationale (the previous claude-tool-loop search spent ~10
minutes and 11,316 output tokens and returned nothing; DuckDuckGo bot-detects after only a
handful of rapid queries; RemoteOK-style aggregators point back to themselves, not the real
employer).

Two operations, kept deliberately separate:
- `discover_new_companies`: the ONLY place search happens. Capped (max_queries) and paced
  (a real delay between queries) -- treats search as scarce, never looped tightly. Every
  discovered slug is persisted to `known_company_boards` so it is NEVER searched for again.
- `poll_known_boards`: hits each known company's OWN public JSON API directly -- no search,
  no bot-detection risk, safe to run as often as wanted. This is what most of a recon batch's
  real listing volume should come from once a handful of companies are known.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Optional

from app.tasks.models import new_id, now_iso
from app.tools import job_boards, title_matching
from app.workers import sourcing
from app.workers.intake import ExperienceProfile

DEFAULT_MAX_DISCOVERY_QUERIES = 2
DEFAULT_DISCOVERY_DELAY_SECONDS = 5
DEFAULT_MIN_KNOWN_COMPANIES_BEFORE_SKIPPING_DISCOVERY = 5

_ATS_PLATFORMS = {
    "greenhouse": "greenhouse.io",
    "lever": "lever.co",
    "ashby": "ashbyhq.com",
}
_FETCHER_NAMES = {
    "greenhouse": "fetch_greenhouse_board",
    "lever": "fetch_lever_board",
    "ashby": "fetch_ashby_board",
}


def manual_add_company(conn: sqlite3.Connection, ats_platform: str, company_slug: str) -> str:
    """Seed a known company directly, bypassing search entirely -- the fastest, most reliable
    way to grow the known-company list when the user already knows real companies to check."""
    if ats_platform not in _ATS_PLATFORMS:
        raise ValueError(f"unknown ats_platform {ats_platform!r}, expected one of {list(_ATS_PLATFORMS)}")
    existing = conn.execute(
        "SELECT id FROM known_company_boards WHERE ats_platform = ? AND company_slug = ?",
        (ats_platform, company_slug),
    ).fetchone()
    if existing:
        return existing["id"]
    row_id = new_id()
    conn.execute(
        "INSERT INTO known_company_boards (id, ats_platform, company_slug, discovered_via, added_at) "
        "VALUES (?, ?, ?, 'manual', ?)",
        (row_id, ats_platform, company_slug, now_iso()),
    )
    conn.commit()
    return row_id


class UnsupportedListingUrl(ValueError):
    pass


def manual_add_listing(conn: sqlite3.Connection, profile: ExperienceProfile, application_url: str) -> dict:
    """Section A5, 2026-09-12: a manually-supplied listing URL goes through the EXACT same
    canonicalize/dedup/deterministic-filter/taxonomy-exclusion path as every other source
    (sourcing.ingest_raw_listings) -- fixes the gap that let a listing (Brokerly, first pilot)
    enter a report via prose, bypassing every check. Only Greenhouse URLs are supported today
    (the only provider with both a list AND a per-job detail public endpoint already wired in
    this codebase); raises UnsupportedListingUrl for anything else rather than silently
    no-op'ing. Returns the same dict shape as sourcing.ingest_raw_listings."""
    parsed = job_boards.parse_greenhouse_job_url(application_url)
    if parsed is None:
        raise UnsupportedListingUrl(
            f"{application_url!r} is not a recognized Greenhouse job URL -- no manual-add path "
            "exists yet for other providers"
        )
    company_slug, job_id = parsed
    raw_job = job_boards.fetch_greenhouse_job_raw(company_slug, job_id)
    if raw_job is None:
        raise UnsupportedListingUrl(f"could not fetch job detail for {application_url!r} (network error or non-200)")
    raw_listings = job_boards.greenhouse_jobs_to_listings([raw_job], company_slug)
    return sourcing.ingest_raw_listings(conn, profile, raw_listings)


def _known_slugs(conn: sqlite3.Connection, ats_platform: str) -> set[str]:
    rows = conn.execute(
        "SELECT company_slug FROM known_company_boards WHERE ats_platform = ?", (ats_platform,)
    ).fetchall()
    return {r["company_slug"] for r in rows}


def discover_new_companies(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    max_queries: int = DEFAULT_MAX_DISCOVERY_QUERIES,
    delay_seconds: float = DEFAULT_DISCOVERY_DELAY_SECONDS,
) -> dict:
    """At most `max_queries` real search queries total (across all ATS platforms combined),
    with a real delay between each -- never a burst. Stops early and reports `blocked: True`
    the moment DuckDuckGo returns a bot-detection challenge, rather than retrying into it."""
    title_variants = [t.strip() for t in (profile.target_titles or "").split(",") if t.strip()]
    queries_run = 0
    new_companies = []
    blocked = False

    for ats_platform, domain in _ATS_PLATFORMS.items():
        if queries_run >= max_queries:
            break
        for title in title_variants:
            if queries_run >= max_queries:
                break
            if queries_run > 0:
                time.sleep(delay_seconds)
            try:
                discovered = job_boards.search_company_slugs(title, ats_platform, domain)
            except job_boards.SearchBlocked:
                blocked = True
                break
            queries_run += 1
            for company in discovered:
                if company.company_slug in _known_slugs(conn, ats_platform):
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO known_company_boards (id, ats_platform, company_slug, discovered_via, added_at) "
                    "VALUES (?, ?, ?, 'search', ?)",
                    (new_id(), ats_platform, company.company_slug, now_iso()),
                )
                conn.commit()
                new_companies.append({"ats_platform": ats_platform, "company_slug": company.company_slug})
        if blocked:
            break

    return {"queries_run": queries_run, "new_companies": new_companies, "blocked": blocked}


def _title_matches(listing_title: str, target_titles: str) -> bool:
    """DEPRECATED (Section G1.1, 2026-09-12) -- kept only as a fallback for any external
    caller that still passes a bare comma-separated `target_titles` string with no taxonomy
    context. Substring matching on that string is exactly what let a bare "ai" fragment (from
    a taxonomy title's own internal comma) match almost any AI-adjacent posting -- confirmed
    live: 136 false-positive matches out of ~1,337 real postings across 18 companies. Prefer
    `_title_and_seniority_match`/`title_matching.matches_role_family` for anything new."""
    if not listing_title or not target_titles:
        return False
    listing_lower = listing_title.lower()
    variants = [t.strip().lower() for t in target_titles.split(",") if t.strip()]
    return any(variant in listing_lower for variant in variants)


def _description_snippet(listing: dict) -> str:
    """Phase B of title_matching's two-phase match (Section G1.1): a short description
    snippet, free when the source already includes one (Lever's list endpoint), else one
    bounded fetch per Phase-A survivor (Greenhouse's list endpoint has no description at
    all -- confirmed earlier this session, hence job_boards.fetch_greenhouse_job_description).
    Never fetches for a listing that already failed Phase A -- that's the whole cost saving."""
    if listing.get("description_snippet"):
        return listing["description_snippet"]
    parsed = job_boards.parse_greenhouse_job_url(listing.get("application_link") or "")
    if not parsed:
        return ""
    description = job_boards.fetch_greenhouse_job_description(*parsed)
    return job_boards.strip_html(description)[:600] if description else ""


def title_and_domain_match(listing: dict) -> bool:
    """The shared two-phase matcher (Section G1.1): Phase A (free, title only) then Phase B
    (domain signal, checked against the title first -- free -- then a description snippet
    only if the title alone didn't already have one). Used by both poll_known_boards below
    and scripts/run_outreach_pilot.py's own diversified sourcing, so the two never drift."""
    title = listing.get("title") or ""
    passed, _ = title_matching.passes_title_and_seniority_filter(title)
    if not passed:
        return False
    if title_matching.has_domain_signal(title):
        return True
    return title_matching.has_domain_signal(title, _description_snippet(listing))


def poll_known_boards(conn: sqlite3.Connection, profile: ExperienceProfile) -> dict:
    """Polls every known company's own public JSON API directly -- no search, safe to run
    freely. Filters to postings that plausibly match the target role family BEFORE handing
    anything to sourcing.ingest_raw_listings (which then applies the same source-trust +
    deterministic_filter + upsert pipeline every other sourcing path uses).

    Section G1.1 (2026-09-12): title matching is now two-phase, not a single substring check
    against the whole comma-joined target_titles string -- Phase A (free, title text only:
    core-role token present, no exclusion token, seniority band open) runs against every
    posting; Phase B (a description snippet -- free for Lever, one bounded fetch per Phase-A
    survivor for Greenhouse) only runs for Phase-A survivors, checking for an AI/ML/platform/
    agentic/enterprise domain signal in the title or that snippet. This bounds the extra
    fetch cost to the (typically small) Phase-A survivor set, not every posting seen."""
    rows = conn.execute("SELECT * FROM known_company_boards").fetchall()
    raw_listings = []
    polled_companies = 0
    for row in rows:
        fetcher_name = _FETCHER_NAMES.get(row["ats_platform"])
        if fetcher_name is None:
            continue
        # Looked up dynamically (not via a module-level dict of bound function references) so
        # a test patching job_boards.fetch_greenhouse_board/fetch_lever_board at the module
        # boundary actually takes effect here.
        listings = getattr(job_boards, fetcher_name)(row["company_slug"])
        polled_companies += 1
        conn.execute(
            "UPDATE known_company_boards SET last_polled_at = ? WHERE id = ?", (now_iso(), row["id"])
        )
        for listing in listings:
            if title_and_domain_match(listing):
                raw_listings.append(listing)
    conn.commit()

    ingest_result = sourcing.ingest_raw_listings(conn, profile, raw_listings)
    return {
        "companies_polled": polled_companies,
        "title_matched_postings": len(raw_listings),
        **ingest_result,
    }


def run_daily_sourcing(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    max_discovery_queries: int = DEFAULT_MAX_DISCOVERY_QUERIES,
    discovery_delay_seconds: float = DEFAULT_DISCOVERY_DELAY_SECONDS,
    min_known_companies: int = DEFAULT_MIN_KNOWN_COMPANIES_BEFORE_SKIPPING_DISCOVERY,
) -> dict:
    """The daily pipeline's primary sourcing entry point in live mode (2026-09-11 repair):
    before this function, the well-tested, free, deterministic sourcing in this module fed
    ONLY app/workers/recon.py's read-only pattern-recognition corpus -- the real daily
    pipeline (app/workers/pipeline.run_once) still called app/workers/sourcing.ingest_listings,
    whose live branch is the deprecated claude-tool-loop web search (see that module's
    docstring: a real run spent ~10 minutes and 11,316 output tokens and returned nothing).

    Polls every known board first (safe, unlimited, zero search cost), THEN runs a small
    capped/paced discovery batch ONLY if the known-company set is still small -- bootstraps a
    fresh install without ever turning the daily pipeline into an unbounded search loop (at
    most max_discovery_queries real queries per run, the same budget-respecting cap
    discover_new_companies already enforces for recon). Returns a dict shaped like
    sourcing.ingest_raw_listings's result (kept_listing_ids, excluded) plus diagnostic fields,
    so pipeline.run_once's existing per-listing loop needs no further changes."""
    poll_result = poll_known_boards(conn, profile)
    known_count = conn.execute("SELECT COUNT(*) AS c FROM known_company_boards").fetchone()["c"]

    discovery_result = {"new_companies": [], "queries_run": 0, "blocked": False}
    if known_count < min_known_companies:
        discovery_result = discover_new_companies(
            conn, profile, max_queries=max_discovery_queries, delay_seconds=discovery_delay_seconds
        )

    return {
        "kept_listing_ids": poll_result["kept_listing_ids"],
        "excluded": poll_result.get("excluded", []),
        "companies_polled": poll_result["companies_polled"],
        "title_matched_postings": poll_result["title_matched_postings"],
        "known_companies_before_run": known_count,
        "new_companies_discovered": discovery_result["new_companies"],
        "search_queries_run": discovery_result["queries_run"],
        "search_blocked": discovery_result["blocked"],
    }


def diagnose_empty_poll(result: dict) -> str:
    """Pure, deterministic -- no search, no Claude call. Mirrors
    sourcing.diagnose_empty_search's philosophy: given zero kept listings, inspect data
    already produced by run_daily_sourcing and return one concrete hypothesis, never a bare
    silent zero."""
    if result["known_companies_before_run"] == 0 and not result["new_companies_discovered"]:
        if result["search_blocked"]:
            return (
                "No companies were known yet and the bootstrap discovery search was blocked "
                "(bot-detection challenge) before finding any -- this is a genuinely empty "
                "start, not a filtering problem. Consider app/workers/board_sourcing.py's "
                "manual_add_company to seed known employers directly, bypassing search."
            )
        return (
            "No companies were known yet and the bootstrap discovery search ran but found "
            "none for your target titles -- consider broadening target_titles or seeding "
            "known employers directly via manual_add_company."
        )
    if result["companies_polled"] > 0 and result["title_matched_postings"] == 0:
        return (
            f"{result['companies_polled']} known compan(y/ies) were polled directly but none "
            "of their open postings matched your target titles -- this looks like a genuine "
            "title-mismatch, not a search-coverage gap. Consider broadening target_titles."
        )
    if result["title_matched_postings"] > 0 and not result["kept_listing_ids"]:
        top_reasons = ", ".join(sorted({e["reason"] for e in result["excluded"]})) or "no reasons recorded"
        return (
            f"{result['title_matched_postings']} title-matched posting(s) were found but all "
            f"were excluded by the deterministic filter -- reasons: {top_reasons}. Consider "
            "whether salary/arrangement/location criteria are too narrow for what's currently "
            "posted at these known employers."
        )
    return (
        "Zero listings were kept despite known companies being polled and results matching "
        "target titles with none excluded -- this is unexpected and likely a bug in "
        "run_daily_sourcing; investigate before retrying."
    )
