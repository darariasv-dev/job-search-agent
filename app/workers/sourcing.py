"""Job sourcing + the deterministic filter that runs before any Claude call.

Phase 2 used a fixture file (`fixtures/mock_listings.json`, clearly fake — see the "sample
data" labels in every entry) standing in for real sourcing. Phase 3 (this module) sources
real listings via `app/tools/web_sourcing.search_job_listings` (a live, web-enabled headless
Claude call) when `AGENT_USE_LIVE_CLAUDE=1`, and still falls back to the fixture otherwise —
tests and casual local runs never spend real usage by accident (app/tools/live_mode.py).

Every raw listing, from either path, passes through `app/workers/source_trust.classify_source`
before `deterministic_filter`: a hard, code-enforced provenance gate (never a job board or
aggregator link — docs/security.md "Web sourcing constraints") that runs first and fails
closed. `deterministic_filter` itself is unchanged from Phase 2 — it only reads fields that
are identical in shape between the fixture and the live schema
(app/tools/web_sourcing.LISTING_ITEM_SCHEMA).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Optional

from app.tasks.models import new_id, now_iso
from app.tools.live_mode import use_live_claude
from app.tools import job_boards, policy_files, role_taxonomy, web_sourcing
from app.workers import source_trust, verification
from app.workers.intake import ExperienceProfile

FIXTURES_PATH = Path(__file__).parent / "fixtures" / "mock_listings.json"


def _target_metros() -> tuple[str, ...]:
    """Section C (2026-09-12): sourced from policy/locations.yaml, the one place this list
    now lives (previously an identical hardcoded tuple duplicated here and in
    app/tools/job_boards.py). A function, not a module-level constant, so a policy-file edit
    is picked up without a process restart."""
    return policy_files.load_target_metros()


def load_candidate_listings() -> list[dict]:
    return json.loads(FIXTURES_PATH.read_text())


def live_search_listings(
    conn: sqlite3.Connection, profile: ExperienceProfile, task_id: Optional[str] = None
) -> tuple[list[dict], dict]:
    """Real sourcing (Phase 3). Thin delegator to app/tools/web_sourcing.py — the actual
    non-restricted, web-enabled call and its mechanics live in app/tools, per
    docs/architecture.md's module boundary (workers issue bounded calls through app/tools).
    Mirrors app/workers/fit.py's llm_assess_fit / mock_assess_fit split so ingest_listings can
    branch on live_mode.use_live_claude() the same way fit.assess_or_reuse already does.
    Returns (listings, search_coverage) — see web_sourcing.search_job_listings."""
    return web_sourcing.search_job_listings(conn, profile, task_id=task_id)


def _content_hash(listing: dict) -> str:
    stable = json.dumps(listing, sort_keys=True)
    return hashlib.sha256(stable.encode()).hexdigest()


def _target_salary_min() -> int:
    return int(os.environ.get("TARGET_SALARY_MIN_USD", "80000"))


def deterministic_filter(profile: ExperienceProfile, listing: dict) -> tuple[bool, str]:
    """Plain-code eligibility checks — no Claude call. Returns (keep, reason)."""
    arrangement = listing.get("arrangement")

    # The user's do-not-apply employers (app.pipeline.do_not_apply) come first: nothing else
    # about the posting matters.
    from app.pipeline import do_not_apply

    blocked = do_not_apply.blocked_reason(listing.get("employer"))
    if blocked:
        return False, blocked

    # Obvious title-family exclusion (Section 7, 2026-09-12): a cheap, deterministic
    # early-exit against the approved role taxonomy (app/tools/role_taxonomy.py) -- e.g. "AI
    # Platform Engineer" (infra-engineering) is excluded even though it shares words with the
    # approved "AI Platform Product Manager" family. Never used to positively confirm a match,
    # and a missing/unapproved taxonomy file is a no-op (never excludes anything on its own).
    taxonomy = role_taxonomy.load_taxonomy()
    if taxonomy is not None and taxonomy.approved:
        excluded, exclusion_reason = role_taxonomy.is_excluded_title(listing.get("title"), taxonomy)
        if excluded:
            return False, f"title family excluded by your approved role taxonomy — {exclusion_reason}"

    # Freshness/ghost-job policy (gap-register G8): reject a listing posted more than
    # verification.max_posting_age_days() ago. A missing/unparseable posted_at is never
    # rejected on this basis alone -- unknown age isn't stale age.
    if verification.is_too_old_for_discovery(listing.get("posted_at")):
        age = verification.posting_age_days(listing.get("posted_at"))
        return False, f"posted {age} days ago, older than the {verification.max_posting_age_days()}-day max age"

    if arrangement == "on-site":
        # Tier 4 needs the user's explicit agreement -- given per role, never as a blanket
        # rule: `jobs override <link> --kind onsite --reason "..."` (app.pipeline.overrides).
        from app.pipeline import overrides

        from app.pipeline import onsite_areas

        if (overrides.get(listing.get("application_link") or "", overrides.KIND_ONSITE) is None
                and onsite_areas.agreed_area_for(listing.get("location")) is None):
            return False, ("on-site not yet authorized (tier 4 requires your explicit agreement -- "
                           "per role: jobs override <link> --kind onsite --reason \"...\")")

    salary_max = listing.get("salary_max")
    if salary_max is not None and salary_max < _target_salary_min():
        return False, f"maximum salary ${salary_max:,} is below your target minimum ${_target_salary_min():,}"

    # Corrected 2026-09-12: an unclear work arrangement is a candidate for clarification, not
    # an automatic accept (the old bug: inferring nationwide remote eligibility from the bare
    # word "remote", or hybrid from a city name alone) and not an automatic exclude either --
    # "unknown arrangements remain candidates for clarification unless another verified rule
    # excludes them." Kept here (True); app/workers/fit.py's work_arrangement_fit dimension
    # is what actually surfaces the open question at assessment time.
    if arrangement == "remote_unclear":
        return True, "remote scope needs clarification — posting doesn't state a specific state or explicit nationwide eligibility"
    if arrangement == "hybrid_unclear":
        return True, "work arrangement needs clarification — location suggests a target metro but on-site/hybrid status isn't confirmed by the posting"

    if arrangement == "remote":
        eligible = listing.get("remote_eligible_locations") or []
        if eligible and "any" not in eligible and profile.state_of_residence:
            if not job_boards.state_eligible(profile.state_of_residence, eligible):
                return False, "remote role is not eligible for your state of residence"
        return True, "eligible remote role"

    if arrangement == "hybrid":
        location = (listing.get("location") or "").lower()
        # 2026-11-10: a hybrid role in one of the user's standing on-site areas is in range too -- on-site there
        # is already agreed, so hybrid there cannot be stricter.
        from app.pipeline import onsite_areas

        if (not any(metro in location for metro in _target_metros())
                and onsite_areas.agreed_area_for(listing.get("location")) is None):
            return False, "hybrid role is outside your target metro areas"
        office_days = listing.get("office_days_per_week")
        max_days = profile.max_office_days_per_week
        if office_days is not None and max_days:
            try:
                if int(office_days) > int(max_days):
                    return False, f"requires {office_days} office days/week, more than your stated maximum of {max_days}"
            except ValueError:
                pass
        return True, "hybrid role within target metro and office-day tolerance"

    if arrangement == "on-site":
        # Only reachable with the user's agreement -- per role, or by area (checked above); salary and the
        # other rules above still applied. The office-day limit isn't re-applied here -- the
        # agreement to this specific on-site role is the user's own override of it.
        return True, "on-site role you agreed to (per-role override or your standing on-site areas)"

    return False, f"unrecognized arrangement: {arrangement!r}"


def _filter_and_upsert(conn: sqlite3.Connection, profile: ExperienceProfile, raw_listings: list[dict]) -> tuple[list[str], list[dict]]:
    """The code-enforced source-trust gate + deterministic filter + upsert-by-content-hash
    logic, shared by every raw-listing source (the live-Claude search below,
    app/workers/board_sourcing.py's deterministic Greenhouse/Lever JSON-API path, and the
    offline fixture). Nothing about trust/eligibility/dedup differs by where the raw listing
    came from."""
    kept, excluded = [], []
    for raw in raw_listings:
        employer = raw.get("employer", "(unknown employer)")
        title = raw.get("title", "(unknown title)")

        # Defensive: a live LLM call's JSON-schema conformance is a request, not a compiler
        # guarantee (unlike the hand-authored fixture). Skip just this one malformed listing
        # rather than crashing the whole ingest.
        missing_required = [k for k in ("employer", "title", "application_link") if k not in raw]
        if missing_required:
            excluded.append(
                {"employer": employer, "title": title, "reason": f"malformed listing, missing {missing_required}"}
            )
            continue

        confidence, trust_reason = source_trust.classify_source(raw["application_link"])
        if confidence == source_trust.SOURCE_REJECTED:
            excluded.append({"employer": employer, "title": title, "reason": trust_reason})
            continue

        keep, reason = deterministic_filter(profile, raw)
        if not keep:
            excluded.append({"employer": employer, "title": title, "reason": reason})
            continue

        content_hash = _content_hash(raw)
        existing = conn.execute(
            "SELECT id FROM listings WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        if existing:
            kept.append(existing["id"])
            continue

        listing_id = new_id()
        conn.execute(
            """
            INSERT INTO listings (
                id, employer, title, requisition_id, application_link, location,
                remote_eligible_locations, arrangement, core_hours, time_zone,
                travel_required, overtime_expected, on_call_required, salary_min,
                salary_max, compensation_status, posted_at, last_verified_at,
                application_deadline, content_hash, office_days_per_week, created_at,
                raw_json, source_confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                listing_id,
                raw["employer"],
                raw["title"],
                raw.get("requisition_id"),
                raw["application_link"],
                raw.get("location"),
                json.dumps(raw.get("remote_eligible_locations") or []),
                raw.get("arrangement"),
                raw.get("core_hours"),
                raw.get("time_zone"),
                raw.get("travel_required"),
                raw.get("overtime_expected"),
                raw.get("on_call_required"),
                raw.get("salary_min"),
                raw.get("salary_max"),
                "unverified" if raw.get("salary_max") is None else "confirmed",
                raw.get("posted_at"),
                None,  # last_verified_at: not an ingest-time stamp -- set only by
                       # app/workers/verification.verify_listing when a real check runs
                raw.get("application_deadline"),
                content_hash,
                raw.get("office_days_per_week"),
                now_iso(),
                json.dumps(raw),
                confidence,
            ),
        )
        kept.append(listing_id)
    conn.commit()
    return kept, excluded


def ingest_listings(
    conn: sqlite3.Connection, profile: ExperienceProfile, task_id: Optional[str] = None
) -> dict:
    """Sources listings (live search or fixture, per live_mode.use_live_claude()), runs the
    code-enforced source-trust gate then the deterministic filter over each, and upserts the
    ones that pass into the `listings` table, keyed by content hash so an unchanged listing
    is never reprocessed (docs/budget-policy.md).

    NOTE (2026-09-11): the live-Claude path (`live_search_listings`, an opaque `claude -p
    --tools WebSearch,WebFetch` agentic loop) is kept for compatibility but is no longer the
    recommended way to source real listings -- a real call spent ~10 minutes and 11,316 output
    tokens and returned nothing, with no visibility into why. See
    `app/workers/board_sourcing.py` for the deterministic, code-driven replacement
    (Greenhouse/Lever public JSON APIs + paced, capped search only to discover new company
    slugs) that `app/workers/recon.py` uses, and that `app/workers/pipeline.run_once` now
    calls directly (`board_sourcing.run_daily_sourcing`) instead of this function's live
    branch as of the same date. `ingest_listings` remains available for direct/manual
    invocation and its own tests, and is still what the pipeline calls when live mode is
    off (the offline fixture path)."""
    if use_live_claude():
        raw_listings, search_coverage = live_search_listings(conn, profile, task_id=task_id)
    else:
        raw_listings, search_coverage = load_candidate_listings(), {}
    kept, excluded = _filter_and_upsert(conn, profile, raw_listings)
    return {"kept_listing_ids": kept, "excluded": excluded, "search_coverage": search_coverage}


def ingest_raw_listings(conn: sqlite3.Connection, profile: ExperienceProfile, raw_listings: list[dict]) -> dict:
    """Same trust/filter/upsert pipeline as ingest_listings, for a raw-listing source that
    isn't the live-Claude search -- used by app/workers/board_sourcing.py's deterministic
    Greenhouse/Lever polling. No search_coverage (there was no single 'search call' whose
    coverage to report; board_sourcing.py's own discovery summary covers that instead)."""
    kept, excluded = _filter_and_upsert(conn, profile, raw_listings)
    return {"kept_listing_ids": kept, "excluded": excluded}


def diagnose_empty_search(search_coverage: dict, excluded: list[dict]) -> str:
    """Pure, deterministic -- no Claude call. Given zero kept listings, inspects data already
    produced by that same run (coverage + exclusion reasons) and returns one concrete
    hypothesis, not a generic restatement. Directly replaces the silent "zero results, no
    explanation" behavior this project shipped with before 2026-09-10."""
    variants = search_coverage.get("title_variants_searched") or []
    counts = search_coverage.get("candidates_considered_per_variant") or []
    source_types = set(search_coverage.get("source_types_checked") or [])

    if not variants or not source_types:
        return (
            "Search coverage was not reported (empty or missing search_coverage) -- this "
            "looks like a bug in the sourcing call itself, not a genuinely empty market. "
            "Check the raw response before retrying."
        )

    total_considered = sum(c.get("candidates_considered", 0) for c in counts)
    if total_considered == 0:
        return (
            f"Zero candidates were considered across all {len(variants)} title variant(s) "
            f"searched ({', '.join(variants)}) using {', '.join(sorted(source_types))}. This "
            "looks like a genuinely quiet market for these titles right now, not a filtering "
            "problem -- consider trying a broader title synonym or waiting for the next run "
            "rather than immediately retrying the same search."
        )

    rejected_aggregator_count = sum(1 for e in excluded if "job board/aggregator" in e.get("reason", ""))
    if excluded and rejected_aggregator_count == len(excluded):
        return (
            f"{total_considered} candidate(s) were considered but all {len(excluded)} were "
            "rejected as job-board/aggregator sources, none kept. Source coverage this run "
            "skewed toward blocked sources -- consider narrowing target employers to ones "
            "with known ATS platforms, since general search fallback is surfacing mostly "
            "aggregator links right now."
        )

    if excluded:
        top_reasons = ", ".join(sorted({e["reason"] for e in excluded}))
        return (
            f"{total_considered} candidate(s) considered, {len(excluded)} excluded by the "
            f"deterministic filter -- reasons: {top_reasons}. Results were mostly irrelevant "
            "to your stated criteria (salary/arrangement/location), not a search-coverage gap "
            "-- consider whether target_titles or salary range is too narrow for what's "
            "currently posted."
        )

    return (
        f"{total_considered} candidate(s) were considered across {len(variants)} variant(s) "
        "and none were excluded, but zero were kept -- this is unexpected and likely a bug "
        "in ingest_listings; investigate before retrying."
    )


def get_listing_raw_requirements(conn: sqlite3.Connection, listing_id: str) -> Optional[dict]:
    """Reads the full raw listing dict straight from the `raw_json` column populated at
    ingest time — works identically for the fixture and live paths, no more re-scanning the
    fixture file (which never contained live listings anyway)."""
    row = conn.execute("SELECT raw_json FROM listings WHERE id = ?", (listing_id,)).fetchone()
    if not row or not row["raw_json"]:
        return None
    return json.loads(row["raw_json"])
