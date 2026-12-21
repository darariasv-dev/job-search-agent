#!/usr/bin/env python3
"""Pipeline harness orchestrator (2026-09-12): discover -> screen -> fetch -> assess -> draft,
end to end, in three modes. "No third pipeline" -- every stage in app/pipeline/stages.py wraps
an existing module; this script only sequences them and persists each stage's output.

    python scripts/run_pipeline.py --offline
    python scripts/run_pipeline.py --preflight
    python scripts/run_pipeline.py --live --max-boards 8 --max-assessments 3 --max-drafts 1
    python scripts/run_pipeline.py --live --assess-first "Gridworks|Principal Product Manager - AI Creation & Growth (Remote Eligible)"

data/agent.db is never opened by this script. Real experience facts, when used in --live mode,
come from the already-persisted data/approved_experience_facts.json seed
(app/tools/experience_seed.py) -- the same one the outreach pilot uses -- never from
data/agent.db directly.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from harness_core import ledger as harness_ledger

from app.pipeline import boards_registry, dedup, facts_watch, funnel, loaders, stages
from app.pipeline import cache as cache_module
from app.pipeline.records import DraftPackage
from app.pipeline.scoring import STATUS_APPLY_WITH_GAPS, STATUS_ELIGIBLE, STATUS_INELIGIBLE
from app.tools import candidate_profile, role_taxonomy, title_matching
from app.tools.experience_seed import DEFAULT_PATH as REAL_FACTS_PATH, load_seed_facts
from app.workers.intake import ExperienceProfile

FIXTURES_DIR = Path("tests/fixtures/greenhouse")
PROFILE_FIXTURE = Path("tests/fixtures/profile/experience.sample.yaml")
CONFIRMED_GAPS_FIXTURE = Path("tests/fixtures/profile/confirmed_gaps.sample.json")
TAXONOMY_FIXTURE = Path("tests/fixtures/policy/role_taxonomy.sample.json")
SCORING_POLICY_FIXTURE = Path("tests/fixtures/policy/scoring_policy.v1.json")
MOCK_ASSESSMENTS_DIR = Path("tests/fixtures/mock_model/assessments")

DEFAULT_BOARD_TOKENS = [
    "insurer-example", "gridworks", "examplesoft2", "payroll-example", "sampledata",
]

RUNS_DIR = Path("data/pipeline/runs")


def _new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _write_jsonl(path: Path, records: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for r in records:
            f.write(json.dumps(dataclasses.asdict(r), default=str) + "\n")


def build_profile_from_fixture() -> ExperienceProfile:
    profile_dict, _ = loaders.load_experience_fixture(PROFILE_FIXTURE)
    return ExperienceProfile(
        resume_text=profile_dict.get("resume_text"),
        state_of_residence=profile_dict.get("state_of_residence"),
        max_office_days_per_week=profile_dict.get("max_office_days_per_week"),
    )


def print_preflight_table(screened) -> None:
    print(f"{'employer':<20} {'title':<50} {'family':<7} {'band':<8} {'score':<6} {'workplace':<10} {'eligibility':<12} {'freshness':<18} {'salary'}")
    for s in screened:
        salary = f"${s.salary.min or 0:,}-${s.salary.max or 0:,}" if (s.salary.min or s.salary.max) else "unknown"
        normalized = title_matching.normalize_title(s.title)
        family = title_matching.matched_family(normalized) or "-"
        band = title_matching.seniority_band(s.title, family=family if family != "-" else None) if family != "-" else "-"
        print(f"{s.employer[:19]:<20} {s.title[:49]:<50} {family:<7} {band:<8} {s.matcher_score:<6} {s.workplace_type:<10} {s.eligibility.status:<12} {s.freshness:<18} {salary}")


def print_shortlist(assessments) -> None:
    """The 'ranked shortlist' output CLAUDE.md's own worked example specifies:
    employer, title, location eligibility, work arrangement, base salary, application link,
    and an experience-fit assessment -- one field short of that spec's list ("deadline") is
    never populated here because no board this pipeline reads exposes a close date at
    discovery; flagged explicitly below rather than fabricated. Ranked AI-signal-first (per
    policy v2), then by score -- ties broken by whichever matched a real domain signal in
    title or description over one that only cleared the $80k+ preferred-not-required
    exception."""
    print("\nShortlist (ranked: AI signal first, then score):")
    print("deadline: not tracked -- no board this pipeline reads exposes a close date at discovery.")
    ranked = sorted(
        assessments,
        key=lambda a: (bool(a.has_domain_signal), a.score or 0.0),
        reverse=True,
    )
    for a in ranked:
        salary = f"${a.salary.min or 0:,}-${a.salary.max or 0:,}" if (a.salary.min or a.salary.max) else "unknown"
        signal = "ai-signal" if a.has_domain_signal else ("ai-signal(title)" if a.has_domain_signal is None else "no-signal($80k+ exception)")
        print(
            f"  {a.employer} | {a.title}\n"
            f"    status={a.status} score={a.score} signal={signal}\n"
            f"    location_eligibility={a.eligibility.status} arrangement={a.workplace_type} salary={salary}\n"
            f"    link={a.canonical_url}"
        )
        # Policy v3: apply_with_gaps is a real shortlist tier
        # (all gates passed, score just under eligible, <=2 undocumented musts) -- the human
        # decides whether to apply, so the specific gaps are always listed here, never
        # silently folded into a single status word.
        if a.status == STATUS_APPLY_WITH_GAPS:
            gaps = [r.text for r in a.requirements if r.kind == "must" and r.state == "undocumented"]
            for g in gaps:
                print(f"      GAP: {g}")


def classify_empty_set(screened) -> str:
    if not screened:
        return "no boards / no postings retrieved"
    if all(s.screen_decision == "reject" for s in screened):
        return "all rejected by the deterministic screen gate"
    if all(s.screen_decision != "pass" for s in screened):
        return "all unresolved -- none confirmed a domain signal"
    return "unexpected: candidates exist but none printed"


DEMO_MAX_AGE_DAYS = "36500"  # the sample postings have fixed dates; never age them out of the demo


def run_offline(run_dir: Path) -> dict:
    profile = build_profile_from_fixture()
    _, facts = loaders.load_experience_fixture(PROFILE_FIXTURE)
    facts_by_id = loaders.facts_by_id_from_fixture(facts)
    taxonomy_dict = loaders.load_taxonomy_fixture(TAXONOMY_FIXTURE)
    scoring_policy = loaders.load_scoring_policy_fixture(SCORING_POLICY_FIXTURE)

    refs = stages.discover_from_fixtures(FIXTURES_DIR, DEFAULT_BOARD_TOKENS)
    previous = os.environ.get("AGENT_LISTING_MAX_AGE_DAYS")
    os.environ["AGENT_LISTING_MAX_AGE_DAYS"] = DEMO_MAX_AGE_DAYS
    try:
        screened = stages.screen(refs, profile)
    finally:
        if previous is None:
            os.environ.pop("AGENT_LISTING_MAX_AGE_DAYS", None)
        else:
            os.environ["AGENT_LISTING_MAX_AGE_DAYS"] = previous
    fetched = stages.fetch_from_fixtures(screened, FIXTURES_DIR)
    assessments, demotions = stages.assess_from_mock(
        fetched, MOCK_ASSESSMENTS_DIR, facts_by_id, scoring_policy,
        scoring_policy_version=scoring_policy["version"],
        taxonomy_hash=loaders.taxonomy_hash(taxonomy_dict),
        facts_hash=loaders.facts_hash(facts),
    )

    _write_jsonl(run_dir / "listings.jsonl", refs)
    _write_jsonl(run_dir / "screened.jsonl", screened)
    _write_jsonl(run_dir / "fetched.jsonl", fetched)
    _write_jsonl(run_dir / "assessments.jsonl", assessments)

    draft_packages: list[DraftPackage] = []
    eligible = [a for a in assessments if a.status == STATUS_ELIGIBLE]
    if eligible:
        top = max(eligible, key=lambda a: a.score or 0.0)
        import sqlite3
        from app.db.connection import init_db
        from app.pipeline.records import OpenEvidence
        from app.tasks.models import now_iso
        conn = init_db(run_dir / "lint.db")
        try:
            # --offline is zero-network, full stop -- stages.reverify_open_status (Section C4)
            # is a live HTTP call and must never run here. This stub keeps that guarantee
            # visible at the call site rather than hidden inside draft() itself.
            def _offline_open_status_stub(_url: str) -> OpenEvidence:
                return OpenEvidence(checked_at=now_iso(), open_status="unknown")

            draft_packages.append(stages.draft(conn, top, facts_by_id, open_status_checker=_offline_open_status_stub))
        finally:
            conn.close()
    if draft_packages:
        _write_jsonl(run_dir / "draft.jsonl", draft_packages)

    false_positives = [a for a in assessments if a.status == STATUS_INELIGIBLE]
    summary = {
        "mode": "offline",
        "model_calls": 0,
        "attempts": len(assessments),
        "timeouts": 0,
        "false_positives": len(false_positives),
        "usable_results": len(draft_packages),
        "demotions": demotions,
        "outcome_line": (
            f"OFFLINE RUN: {len(assessments)} attempts, 0 timeouts, "
            f"{len(false_positives)} false-positives (screened pass, gate-ineligible), "
            f"{len(draft_packages)} usable result(s)."
        ),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    print(summary["outcome_line"])
    print(f"assessments: {len(assessments)}, eligible: {len(eligible)}, drafts: {len(draft_packages)}")
    if demotions:
        print("fact-ID demotions (measured fabrication rate):")
        for d in demotions:
            print(f"  - {d}")
    return summary


def run_preflight() -> None:
    """Section B1: spans every registered board (data/boards.yaml -- Greenhouse + Ashby as of
    2026-09-12, real verified slugs only, never a guessed one) in a single live pass, not just
    the original 8 Greenhouse tokens. `ai_native_map` (Section B0.2) is threaded into screen()
    so a registered ai_native employer's unqualified core-role titles aren't held to the
    generic domain-word requirement."""
    profile = build_profile_from_fixture()
    board_specs = boards_registry.load_board_specs()
    ai_native_map = boards_registry.load_ai_native_map()
    metro_map = boards_registry.load_metro_map()
    refs, board_results = stages.discover_live_multi(board_specs)
    provider_counts = ", ".join(
        f"{sum(1 for p, _ in board_specs if p == provider)} {provider}"
        for provider in sorted({p for p, _ in board_specs})
    )
    print(f"Boards queried: {len(board_specs)} ({provider_counts})")
    metro_counts = ", ".join(
        f"{sum(1 for k in board_specs if metro_map.get(k) == metro)} {metro}"
        for metro in sorted({v for v in metro_map.values()})
    )
    print(f"Per-metro board counts (Section C item 2): {metro_counts}")
    print("Board status (Section A1: never conflate 'empty' with 'unavailable'):")
    for (provider, token), result in board_results.items():
        print(f"  {provider:<12} {token:<20} {result.status:<16} http={result.http_status} listings={len(result.listings)}")
    print()
    screened = stages.screen(refs, profile, ai_native_map=ai_native_map)
    candidates = [s for s in screened if s.screen_decision != "reject"]
    if not candidates:
        print(f"NO CANDIDATES -- {classify_empty_set(screened)}")
        return
    print_preflight_table(candidates)


def _build_live_context(run_dir: Path):
    """Shared setup for run_live and run_b2: real profile, real facts (freshly seeded into a
    per-run sqlite db, never data/agent.db), real taxonomy hash, real scoring policy, and the
    full live-discovered + screened candidate list. Returns None if the real profile seed is
    missing (caller prints why and bails)."""
    from app.db.connection import init_db
    from app.tools.confirmed_gaps_seed import confirmed_gaps_hash as _confirmed_gaps_hash
    from app.tools.confirmed_gaps_seed import seed_pilot_gaps
    from app.tools.experience_seed import seed_pilot_facts
    from app.workers import confirmed_gaps as confirmed_gaps_module
    from app.workers import experience_facts

    profile_seed = candidate_profile.load_profile_seed()
    if profile_seed is None:
        print("No real candidate profile seed at data/candidate_profile.json -- cannot run --live.")
        return None
    profile = ExperienceProfile(
        resume_text=profile_seed["resume_text"],
        state_of_residence=profile_seed["state_of_residence"],
        max_office_days_per_week=profile_seed["max_office_days_per_week"],
    )

    ledger_conn = init_db(run_dir / "ledger.db")
    seed_pilot_facts(ledger_conn)
    facts = experience_facts.get_approved_facts(ledger_conn)
    facts_by_id = loaders.facts_by_id_from_fixture(facts)
    real_facts_hash = loaders.facts_hash(facts)

    # User-directed correction (2026-09-12): before this, a real --live run never seeded any
    # confirmed_gaps into its per-run ledger.db -- confirmed_gaps.py was wired ONLY into the
    # offline fixture path, so a user-confirmed gap from a prior run would silently vanish
    # here. Same seed-from-persistent-file pattern as the facts above.
    seed_pilot_gaps(ledger_conn)
    real_confirmed_gaps = confirmed_gaps_module.get_confirmed_gaps(ledger_conn)
    real_confirmed_gaps_hash = _confirmed_gaps_hash(real_confirmed_gaps)

    taxonomy = role_taxonomy.load_taxonomy()
    taxonomy_hash = taxonomy.content_hash if taxonomy else ""
    scoring_policy = json.loads(Path("policy/scoring_policy.v4.json").read_text())

    board_specs = boards_registry.load_board_specs()
    ai_native_map = boards_registry.load_ai_native_map()
    refs, board_results = stages.discover_live_multi(board_specs)
    print(f"Boards queried: {len(board_specs)}")
    for (provider, token), result in board_results.items():
        print(f"  {provider:<12} {token:<20} {result.status:<16} http={result.http_status} listings={len(result.listings)}")

    screened = stages.screen(refs, profile, ai_native_map=ai_native_map)
    candidates = [s for s in screened if s.screen_decision != "reject"]

    return {
        "profile": profile, "ledger_conn": ledger_conn, "facts_by_id": facts_by_id,
        "real_facts_hash": real_facts_hash, "taxonomy_hash": taxonomy_hash,
        "scoring_policy": scoring_policy, "candidates": candidates,
        "real_confirmed_gaps_hash": real_confirmed_gaps_hash,
    }


def run_live(run_dir: Path, max_assessments: int, max_drafts: int, assess_first: Optional[str]) -> dict:
    """Section B1 (2026-09-12): the first real live run. Real candidate profile from
    data/candidate_profile.json (a one-time read-only derivation from data/agent.db, per
    app.tools.candidate_profile's own docstring -- this script itself never opens agent.db).
    Real facts from data/approved_experience_facts.json via app.tools.experience_seed, loaded
    into a fresh per-run sqlite db (never data/agent.db) so display_id/fact-ID citation
    matching works exactly like the offline path. `assess_first`, when given, is
    "<employer>|<title>" -- an exact match pins the one candidate to assess; a run with no
    match or no filter falls through to the top `max_assessments` screened candidates in
    discovery order."""
    from app.tools.live_mode import use_live_claude

    if not use_live_claude():
        print("AGENT_USE_LIVE_CLAUDE is not set to 1 -- refusing to make a real model call "
              "(same single switch every other live path in this project checks).")
        return {}

    ctx = _build_live_context(run_dir)
    if ctx is None:
        return {}
    candidates = ctx["candidates"]
    if not candidates:
        print("NO CANDIDATES -- no boards or postings retrieved")
        return {}

    if assess_first:
        employer, _, title = assess_first.partition("|")
        pinned = [c for c in candidates if c.employer == employer and c.title == title]
        candidates = pinned if pinned else candidates
    else:
        # Policy v2: AI-signal listings ranked first within the
        # assessment budget -- matcher_score is 1.0 when screen() already confirmed a domain
        # signal in the title, 0.5 when it's still pending the fetch-time description check
        # (see stages._finish_fetch). Real Sonnet-tier spend is finite (max_assessments), so
        # a confirmed-AI-signal listing should never lose its slot to an unresolved one
        # (which policy v2 may still admit at $80k+, but as a ranking preference, not equal
        # priority for a real assessment call).
        candidates = sorted(candidates, key=lambda c: c.matcher_score, reverse=True)
    candidates = candidates[:max_assessments]
    print(f"\nAssessing {len(candidates)} candidate(s):")
    for c in candidates:
        print(f"  {c.employer} | {c.title}")

    # Section C3: every stage from here on writes a timestamped
    # funnel transition (app/pipeline/funnel.py) -- its own small store under data/pipeline/,
    # never data/agent.db -- so a later export can show WHEN a listing moved through each
    # stage, not just its current status.
    funnel_conn = funnel.get_connection()
    for c in candidates:
        funnel.record_transition(funnel_conn, c.employer, c.title, to_state="screened", provider=c.provider, board_token=c.board_token)

    fetched = stages.fetch_live(candidates)
    for job in fetched:
        funnel.record_transition(funnel_conn, job.employer, job.title, from_state="screened", to_state="fetched", provider=job.provider, board_token=job.board_token)

    cache_conn = cache_module.get_connection()
    provider_report: dict = {}
    assessments, demotions, call_failures, skipped_unresolved_eligibility = stages.assess_live(
        ctx["ledger_conn"], fetched, ctx["profile"], ctx["facts_by_id"], ctx["scoring_policy"],
        scoring_policy_version=ctx["scoring_policy"]["version"], taxonomy_hash=ctx["taxonomy_hash"],
        facts_hash=ctx["real_facts_hash"], confirmed_gaps_hash=ctx["real_confirmed_gaps_hash"],
        cache_conn=cache_conn, max_assessments=max_assessments, report=provider_report,
    )
    _write_jsonl(run_dir / "assessments.jsonl", assessments)
    if assessments:
        print_shortlist(assessments)
    for a in assessments:
        funnel.record_transition(funnel_conn, a.employer, a.title, from_state="fetched", to_state=f"assessed_{a.status}", provider=a.provider, board_token=a.board_token)
    for cf in call_failures:
        print(f"  CALL FAILED: {cf['employer']} | {cf['title']}: {cf['failure_class']} -- {cf['error']}")
        funnel.record_transition(funnel_conn, cf["employer"], cf["title"], from_state="fetched", to_state=f"call_failed_{cf['failure_class']}")
    for sk in skipped_unresolved_eligibility:
        print(f"  SKIPPED (unresolved eligibility): {sk['employer']} | {sk['title']}: workplace={sk['workplace_type']}")
        funnel.record_transition(funnel_conn, sk["employer"], sk["title"], from_state="fetched", to_state="skipped_unresolved_eligibility")

    draft_packages: list[DraftPackage] = []
    eligible = [
        a for a in assessments
        if a.status == STATUS_ELIGIBLE and (a.score or 0.0) >= ctx["scoring_policy"]["eligible_score_threshold"]
    ]
    for a in sorted(eligible, key=lambda a: a.score or 0.0, reverse=True)[:max_drafts]:
        draft_packages.append(stages.draft(ctx["ledger_conn"], a, ctx["facts_by_id"]))
    for d in draft_packages:
        funnel.record_transition(funnel_conn, d.employer, d.title, from_state=f"assessed_{d.status}", to_state="drafted", provider=d.provider, board_token=d.board_token)
    if draft_packages:
        _write_jsonl(run_dir / "draft.jsonl", draft_packages)

    false_positives = [a for a in assessments if a.status == STATUS_INELIGIBLE]
    summary = {
        "mode": "live",
        "attempts": len(assessments),
        "call_failures": call_failures,
        "skipped_unresolved_eligibility": skipped_unresolved_eligibility,
        "false_positives": len(false_positives),
        "usable_results": len(draft_packages),
        "demotions": demotions,
        "route": provider_report.get("route"),
        "provider_escalation": provider_report.get("provider_escalation"),
        "provider_demotion_rates": provider_report.get("provider_demotion_rates") or [],
        "usage_by_provider": harness_ledger.usage_by_provider(ctx["ledger_conn"]),
        "outcome_line": (
            f"LIVE RUN: {len(assessments)} attempt(s), {len(call_failures)} call failure(s), "
            f"{len(skipped_unresolved_eligibility)} skipped (unresolved eligibility), "
            f"{len(false_positives)} ineligible, {len(draft_packages)} usable result(s)."
        ),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    print("\n" + summary["outcome_line"])
    for a in assessments:
        print(f"  {a.employer} | {a.title}: status={a.status} score={a.score} usage={a.usage}")
    if demotions:
        print("fact-ID demotions:")
        for d in demotions:
            print(f"  - {d}")
    _print_provider_report(summary)
    return summary


def _print_provider_report(result: dict) -> None:
    """Router extension (2026-09-13): which provider/model answered, per-provider usage from
    this run's ledger, the rolling demotion rate per provider, and any auto-escalation."""
    route = result.get("route")
    if route:
        print(f"\nroute: {route['provider']} / {route['model']} (tier {route['tier']})")
    escalation = result.get("provider_escalation")
    if escalation:
        print(f"  AUTO-ESCALATED: {escalation['from']['provider']} demotion rate {escalation['rate']:.2f} "
              f"over {escalation['n']} assessments (> 0.15) -> {escalation['to']['provider']} / {escalation['to']['model']}")
    usage = result.get("usage_by_provider") or []
    if usage:
        print("usage by provider (this run's ledger):")
        # `in` is the provider's uncached input count; for the claude CLI the prompt body
        # lands in cache_creation/cache_read, so `cache` is where the ~27k-token prompt shows.
        print(f"  {'provider':<12} {'model':<28} {'purpose':<40} {'calls':>5} {'ok':>3} {'in':>7} {'cache':>7} {'out':>7} {'ms':>8}")
        for row in usage:
            cache = (row.get('measured_cache_read_tokens') or 0) + (row.get('measured_cache_creation_tokens') or 0)
            print(f"  {row['provider']:<12} {row['model'][:28]:<28} {row['purpose'][:40]:<40} {row['call_count']:>5} "
                  f"{row['success_count']:>3} {row['measured_input_tokens']:>7} {cache:>7} {row['measured_output_tokens']:>7} "
                  f"{row['measured_duration_ms']:>8}")
    rates = result.get("provider_demotion_rates") or []
    if rates:
        print("demotion rate by provider (rolling window, last 20 assessments):")
        for r in rates:
            rate = "n/a" if r["rate"] is None else f"{r['rate']:.2f}"
            print(f"  {r['provider']:<12} rate={rate} demoted={r['demoted']} supported_claims={r['supported_claims']} n={r['n']}")


# Postings re-assessed whenever app.pipeline.facts_watch detects that your approved-facts file
# changed, per data/pipeline/last_facts_hash.txt.
B1_PINNED_CANDIDATES: list[str] = []  # "Employer|Exact Title" entries to re-assess when your facts change


def _find_prior_assessment(employer: str, title: str) -> Optional[dict]:
    for run_path in sorted(RUNS_DIR.glob("*/assessments.jsonl"), reverse=True):
        for line in run_path.read_text().splitlines():
            record = json.loads(line)
            if record.get("employer") == employer and record.get("title") == title:
                return record
    return None


def _requirement_states(assessment_dict: dict) -> dict[str, str]:
    return {r["text"]: r["state"] for r in (assessment_dict.get("requirements") or [])}


def run_b2(run_dir: Path, pinned_candidates: Optional[list[str]] = None) -> dict:
    """Section B2: "recompute facts_hash (cache auto-invalidates),
    re-run the same two postings' assess_live, report which specific requirements moved from
    undocumented to supported and under which new fact ID." Only ever called after
    app.pipeline.facts_watch.check_and_get_status() reports "changed" -- callers must call
    facts_watch.record_baseline(new_hash) after this returns."""
    from app.tools.live_mode import use_live_claude

    pinned_candidates = pinned_candidates or B1_PINNED_CANDIDATES

    if not use_live_claude():
        print("AGENT_USE_LIVE_CLAUDE is not set to 1 -- refusing to make a real model call.")
        return {}

    ctx = _build_live_context(run_dir)
    if ctx is None:
        return {}
    candidates_by_key = {(c.employer, c.title): c for c in ctx["candidates"]}

    to_assess = []
    missing = []
    for pin in pinned_candidates:
        employer, _, title = pin.partition("|")
        c = candidates_by_key.get((employer, title))
        if c is None:
            missing.append(pin)
        else:
            to_assess.append(c)
    if missing:
        print(f"B2: {len(missing)} pinned candidate(s) no longer discoverable (posting may have "
              f"closed since B1): {missing}")
    if not to_assess:
        print("B2: none of the pinned candidates are discoverable anymore -- nothing to re-assess.")
        return {}

    fetched = stages.fetch_live(to_assess)
    cache_conn = cache_module.get_connection()
    assessments, demotions, call_failures, skipped_unresolved_eligibility = stages.assess_live(
        ctx["ledger_conn"], fetched, ctx["profile"], ctx["facts_by_id"], ctx["scoring_policy"],
        scoring_policy_version=ctx["scoring_policy"]["version"], taxonomy_hash=ctx["taxonomy_hash"],
        facts_hash=ctx["real_facts_hash"], confirmed_gaps_hash=ctx["real_confirmed_gaps_hash"],
        cache_conn=cache_conn, max_assessments=len(to_assess),
    )
    _write_jsonl(run_dir / "assessments.jsonl", assessments)
    for cf in call_failures:
        print(f"  CALL FAILED: {cf['employer']} | {cf['title']}: {cf['failure_class']} -- {cf['error']}")
    for sk in skipped_unresolved_eligibility:
        print(f"  SKIPPED (unresolved eligibility): {sk['employer']} | {sk['title']}: workplace={sk['workplace_type']}")

    print("\nB2 re-assessment diff (requirement state moves since the prior run):")
    diffs = []
    for a in assessments:
        import dataclasses
        a_dict = dataclasses.asdict(a)
        prior = _find_prior_assessment(a.employer, a.title)
        prior_states = _requirement_states(prior) if prior else {}
        new_states = _requirement_states(a_dict)
        moved = []
        for text, new_state in new_states.items():
            old_state = prior_states.get(text)
            if old_state is not None and old_state != new_state:
                fact_ids = next((r["fact_ids"] for r in a_dict["requirements"] if r["text"] == text), [])
                moved.append((text, old_state, new_state, fact_ids))
        diffs.append({"employer": a.employer, "title": a.title, "old_status": prior.get("status") if prior else None,
                       "new_status": a.status, "old_score": prior.get("score") if prior else None, "new_score": a.score,
                       "moved_requirements": moved})
        print(f"  {a.employer} | {a.title}: status {prior.get('status') if prior else '?'} -> {a.status}, "
              f"score {prior.get('score') if prior else '?'} -> {a.score}")
        if moved:
            for text, old_state, new_state, fact_ids in moved:
                print(f"    - {text!r}: {old_state} -> {new_state} (fact_ids={fact_ids})")
        else:
            print("    - no requirement moved off its prior state")

    draft_packages: list[DraftPackage] = []
    eligible = [
        a for a in assessments
        if a.status == STATUS_ELIGIBLE and (a.score or 0.0) >= ctx["scoring_policy"]["eligible_score_threshold"]
    ]
    for a in eligible[:1]:
        draft_packages.append(stages.draft(ctx["ledger_conn"], a, ctx["facts_by_id"]))
    if draft_packages:
        _write_jsonl(run_dir / "draft.jsonl", draft_packages)

    summary = {
        "mode": "b2", "attempts": len(assessments), "call_failures": call_failures,
        "skipped_unresolved_eligibility": skipped_unresolved_eligibility, "diffs": diffs,
        "usable_results": len(draft_packages), "demotions": demotions,
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def run_facts_check_and_maybe_b2(run_dir: Path) -> str:
    """The one entry point every later phase's start should call:
    detects whether data/approved_experience_facts.json changed since B1's baseline and, if
    so, runs B2 (re-assessing the exact two B1-pinned postings) BEFORE returning -- callers
    proceed with whatever they were doing only after this returns. Returns the status string
    ("first_run"/"unchanged"/"changed") for the caller to log."""
    status, current_hash = facts_watch.check_and_get_status()
    if status == "first_run":
        print(f"facts_watch: no baseline existed -- recorded current facts_hash ({current_hash[:12]}...) as the baseline. No B2 needed.")
    elif status == "unchanged":
        print(f"facts_watch: facts_hash unchanged ({current_hash[:12]}...) -- no B2 needed.")
    else:
        print(f"facts_watch: facts_hash CHANGED (now {current_hash[:12]}...) -- running B2 before continuing.")
        run_b2(run_dir)
        facts_watch.record_baseline(current_hash)
        print("facts_watch: B2 complete, baseline updated.")
    return status


SEARCH_METRO_CHOICES = ("raleigh", "charlotte", "dc", "remote", "all")
_METRO_MAP_TO_SEARCH_FLAG = {"washington": "dc"}  # boards_registry's own metro tag differs from the CLI's "dc"
SEARCH_OUTPUT_DIR = Path("data/pipeline/search")


def _search_families(family_flag: str) -> tuple[str, ...]:
    return ("A", "B") if family_flag == "both" else (family_flag,)


def _search_metros(metro_flag: str, metro_map: dict) -> Optional[set]:
    """None means no metro filter at all (every board's metro qualifies) -- still layered
    with search_listings' own always-include-remote-eligible-or-unresolved rule, so --metro
    raleigh doesn't silently exclude a genuinely nationwide-remote posting hosted on a
    board tagged some other metro."""
    if metro_flag == "all":
        return None
    selected_raw = "washington" if metro_flag == "dc" else metro_flag
    return {selected_raw}


def _search_posted_display(r) -> str:
    if r.posted_at:
        return r.posted_at[:10]
    if r.age_days is not None:
        if r.age_is_approximate and r.age_days > 30:
            return "30+d ago"  # Workday collapses everything older than 30 days to "30+"
        return f"~{r.age_days}d ago" if r.age_is_approximate else f"{r.age_days}d ago"
    return "unknown"


def _search_family_display(r) -> str:
    return f"{r.family}+adj" if r.is_adjacent else r.family


def _search_salary_display(r) -> str:
    if r.salary_min is None and r.salary_max is None:
        return "salary?"
    return f"${r.salary_min or 0:,}-${r.salary_max or 0:,}"


def _search_signal_display(r) -> str:
    # "no-signal" only when a description was actually read and had none; "?" when no text
    # was ever obtained, so a missing signal is unknown rather than a real no.
    if r.has_domain_signal:
        return "yes"
    if r.is_ai_native:
        return "ai-native"
    return "no-signal" if r.description_available else "?"


def print_search_table(results, out) -> None:
    from app.pipeline import recruiters

    header = (
        f"{'posted':<12} {'employer':<20} {'title':<46} {'family':<7} {'band':<8} {'location':<28} "
        f"{'salary':<20} {'ai signal':<10} {'route':<17} {'my-to-dos':<28} {'link'}"
    )
    print(header)
    print(header, file=out)
    for r in results:
        posted = _search_posted_display(r)
        location = r.location_label or _METRO_MAP_TO_SEARCH_FLAG.get(r.metro, r.metro)
        route = r.route or "?"
        todos = ", ".join(r.todos) if r.todos else "-"
        new_tag = " [NEW]" if r.is_new else ""
        if r.repost_of:
            new_tag += " [REPOST?]"
        line = (
            f"{posted:<12} {r.employer[:19]:<20} {r.title[:45]:<46} {_search_family_display(r):<7} {r.band:<8} "
            f"{location[:27]:<28} {_search_salary_display(r):<20} {_search_signal_display(r):<10} {route[:16]:<17} "
            f"{todos[:27]:<28} {r.canonical_url}{new_tag}"
        )
        print(line)
        print(line, file=out)
        # The markdown file additionally carries a hand-openable recruiter search per row
        # (no request is ever made); the terminal table stays one line per listing.
        urls = recruiters.linkedin_people_search_urls(r.employer, r.title, [])
        if urls:
            print(f"    recruiters: {urls[0]['url']}", file=out)


def _local_coverage_lines(report: dict) -> list[str]:
    """S1.3: the local-coverage block, same text for terminal and markdown."""
    core = report.get("local_core") or []
    with_adj = report.get("local_with_adjacent") or []
    lines = [
        f"Local coverage: {report.get('metro_board_count', 0)} metro-tagged boards | "
        f"core matches with a PHL/HBG/DC locality: {len(core)} | with adjacent titles: {len(with_adj)}"
    ]
    for r in with_adj:
        lines.append(f"    {getattr(r, 'employer', '?')} | {getattr(r, 'title', '?')} | {getattr(r, 'location_label', '')} | {getattr(r, 'canonical_url', '')}")
    if not with_adj:
        lines.append("Top 20 titles on metro-tagged boards:")
        for title, count in (report.get("top_titles") or [])[:20]:
            lines.append(f"    {count:>4}  {title}")
    return lines


SEARCH_DEFAULTS = {"family": "both", "metro": "all", "max_age_days": 45, "min_salary": None}


def _resolve_search_args(family_flag, metro_flag, max_age_days, min_salary) -> tuple[str, str, int, Optional[int]]:
    """CLI value wins; else the user's saved rules (policy/search_filters.yaml via
    app.tools.policy_files.load_search_filters, when that exists); else SEARCH_DEFAULTS."""
    saved: dict = {}
    try:
        from app.tools import policy_files
        loader = getattr(policy_files, "load_search_filters", None)
        if loader is not None:
            saved = loader() or {}
    except Exception:
        saved = {}

    def pick(cli_value, key):
        if cli_value is not None:
            return cli_value
        if saved.get(key) is not None:
            return saved[key]
        return SEARCH_DEFAULTS[key]

    return pick(family_flag, "family"), pick(metro_flag, "metro"), int(pick(max_age_days, "max_age_days")), pick(min_salary, "min_salary")


def run_outcome(link: str, state: str, note: Optional[str] = None) -> Optional[str]:
    """`jobs outcome <link> <state> [--note]`: the listing's employer/title come from its
    stored assessment, else the cached board -- never a network call."""
    from app.pipeline import commands, search_cache

    cache_conn = search_cache.get_connection()
    stored = search_cache.load_assessment_by_link(cache_conn, link)
    employer = title = None
    if stored is not None:
        employer, title = stored["result"].get("employer"), stored["result"].get("title")
    if not (employer and title):
        ref = commands.resolve_listing(link, cache_conn, fetch_if_uncached=False)
        if ref is not None:
            employer, title = ref.employer, ref.title
    if not (employer and title):
        print(f"No stored assessment or cached listing for {link} -- nothing recorded.")
        return None
    transition_id = funnel.record_outcome(funnel.get_connection(), employer, title, state, note=note)
    print(f"Outcome recorded: {employer} | {title} -> {state}" + (f" ({note})" if note else ""))
    return transition_id


def run_override(link: str, kind: str, reason: str) -> dict:
    """Records the user's own per-listing override (app.pipeline.overrides) -- the only way a
    skip_recommended (or band_unclear) listing becomes draftable. The policy is untouched."""
    from app.pipeline import overrides, search_cache

    kind_value = {"skip": overrides.KIND_SKIP_RECOMMENDED, "years": overrides.KIND_YEARS_GATE,
                  "onsite": overrides.KIND_ONSITE}[kind]
    # Overrides match by exact link, so check it against what was actually assessed -- a typo
    # or non-canonical URL would otherwise be saved silently and never take effect.
    stored = search_cache.load_assessment_by_link(search_cache.get_connection(), link)
    expected_status = {"skip": "skip_recommended", "years": "band_unclear", "onsite": "not_assessed"}[kind]
    if stored is None:
        print(f"WARNING: no stored assessment for {link} -- check it's the exact link you assessed "
              f"(the override only applies to that exact link).")
    elif kind == "onsite" and "on-site" not in (stored["result"].get("reject_reason") or ""):
        print(f"WARNING: {link} was not held back as on-site (latest: {stored['result'].get('status')!r}) -- "
              f"this override has no effect on it.")
    elif kind != "onsite" and stored["result"].get("status") != expected_status:
        print(f"WARNING: {link} is currently {stored['result'].get('status')!r}, not {expected_status!r} -- "
              f"this override has no effect unless it becomes {expected_status!r}.")
    entry = overrides.record(link, kind_value, reason)
    next_step = f"jobs assess {link}" if kind == "onsite" else f"jobs draft {link}"
    print(f"Override recorded: {kind_value} for {link}\n  reason: {reason}\n  (next: {next_step})")
    return entry


def run_search(
    family_flag: Optional[str] = None, metro_flag: Optional[str] = None, max_age_days: Optional[int] = None,
    min_salary: Optional[int] = None, new_only: bool = False,
) -> list:
    """New primary user-facing entry point: discovery + screen
    only, zero model calls, none of assess/draft's gates (years gate, undocumented cap, 0.80
    threshold) apply here -- those stay exclusive to `assess <listing_id>`/`draft
    <listing_id>`, which this command never triggers."""
    from app.pipeline import search_cache, search_enrich

    family_flag, metro_flag, max_age_days, min_salary = _resolve_search_args(family_flag, metro_flag, max_age_days, min_salary)

    profile_seed = candidate_profile.load_profile_seed()
    candidate_state = (profile_seed or {}).get("state_of_residence") or ""

    board_specs = boards_registry.load_board_specs()
    metro_map = boards_registry.load_metro_map()
    ai_native_map = boards_registry.load_ai_native_map()

    cache_conn = search_cache.get_connection()
    refs, board_results = stages.discover_live_multi_cached(board_specs, cache_conn, ttl_hours=6)

    provider_counts = {}
    failed_boards = []
    for (provider, token), result in board_results.items():
        provider_counts[provider] = provider_counts.get(provider, 0) + 1
        if result.status not in ("ok", "empty"):
            failed_boards.append((provider, token, result.status, result.http_status))
    print(f"Boards queried: {len(board_specs)} ({', '.join(f'{v} {k}' for k, v in sorted(provider_counts.items()))})")
    if failed_boards:
        print(f"Boards FAILED ({len(failed_boards)}):")
        for provider, token, status, http_status in failed_boards:
            print(f"  {provider:<12} {token:<20} status={status} http={http_status}")
    else:
        print("Boards failed: 0")

    results = stages.search_listings(
        refs, metro_map, ai_native_map, candidate_state,
        families=_search_families(family_flag), metros=_search_metros(metro_flag, metro_map),
        max_age_days=max_age_days, min_salary=min_salary,
    )

    # Bounded per-job enrichment (plain HTTP, zero model calls) for only the rows that
    # survived the filters above -- Greenhouse/Workday list endpoints carry no description,
    # so without this 73 of 74 rows in the first real run read salary "unknown". The salary
    # floor is re-applied afterward so it acts on the enriched values, not discovery-time
    # ones; "unknown" still never excludes.
    results = search_enrich.enrich_search_results(results, cache_conn)
    # S1.4/S1.6: route + my-to-dos + clearance/citizenship read of the description text --
    # imported here so the module still imports while that sibling module is being built.
    from app.pipeline import todos
    results = todos.annotate_search_results(results, cache_conn)
    if min_salary is not None:
        results = [r for r in results if r.salary_max is None or r.salary_max >= min_salary]

    for r in results:
        r.is_new = search_cache.is_new(cache_conn, r.canonical_url)
    # Repost signal (career-ops port): read history BEFORE this run's rows are marked seen,
    # and compare against every link discovered this run, not just the filtered rows.
    # Index seen rows by cluster key once per run, not once per new row.
    seen_by_key: dict = {}
    for row in search_cache.seen_listing_rows(cache_conn):
        seen_by_key.setdefault(dedup.cluster_key(row.get("employer") or "", row.get("title") or ""), []).append(row)
    # Every link any board returned this run -- taken before de-duplication, so a still-live
    # twin that dedupe dropped can't make its sibling look like a repost.
    current_urls = {
        ref.canonical_url
        for (provider, token), res in board_results.items()
        for ref in stages._raw_listings_to_refs(res.listings, token, provider=provider)
        if ref.canonical_url
    }
    for r in results:
        if not r.is_new:
            continue
        candidates = seen_by_key.get(dedup.cluster_key(r.employer, r.title), [])
        prior = dedup.find_prior_posting(r.employer, r.title, r.canonical_url, candidates, current_urls)
        if prior is not None:
            search_cache.save_repost_flag(cache_conn, r.canonical_url, prior["canonical_url"], prior["first_seen_at"])
    # Every row -- new or not -- carries its stored flag, so the chip survives later runs.
    repost_flags = search_cache.load_repost_flags(cache_conn)
    for r in results:
        flag = repost_flags.get(r.canonical_url)
        if flag:
            r.repost_of = flag["repost_of"]
            r.repost_prior_first_seen_at = flag["prior_first_seen_at"]
    for r in results:
        search_cache.mark_seen(cache_conn, r.canonical_url, r.employer, r.title)
    # S1.7: a funnel "discovered" transition for rows first seen THIS run only -- recorded
    # before --new-only filtering so the funnel reflects discovery, not the display filter.
    funnel_conn = funnel.get_connection()
    for r in results:
        if r.is_new:
            funnel.record_transition(funnel_conn, r.employer, r.title, to_state="discovered",
                                     provider=r.provider, board_token=r.board_token)
        if r.repost_of and r.is_new:
            funnel.record_transition(funnel_conn, r.employer, r.title, to_state="repost_suspect",
                                     from_state="discovered", provider=r.provider, board_token=r.board_token)

    if new_only:
        results = [r for r in results if r.is_new]

    # Newest first by real age (Workday rows carry only an approximate age, no date), unknown
    # ages last -- sorting by posted_at alone sank every Workday row to the bottom.
    results.sort(key=lambda r: (r.age_days is None, r.age_days if r.age_days is not None else 0))

    # S1.3: local coverage on the metro-tagged boards, before (core titles) and after
    # (adjacent titles) -- and, when still empty, what those boards actually post.
    coverage = stages.local_coverage_report(refs, metro_map, ai_native_map, candidate_state)
    coverage_lines = _local_coverage_lines(coverage)

    print(f"\n{len(results)} matching listing(s) ({sum(1 for r in results if r.is_new)} new):")
    SEARCH_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    # A --new-only run gets its own file so it never clobbers the day's full results.
    suffix = "-new-only" if new_only else ""
    out_path = SEARCH_OUTPUT_DIR / f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}{suffix}.md"
    with out_path.open("w") as out:
        out.write(f"# Search results -- {datetime.now(timezone.utc).isoformat()}\n\n")
        out.write(f"family={family_flag} metro={metro_flag} max_age_days={max_age_days} min_salary={min_salary} new_only={new_only}\n\n")
        print_search_table(results, out)
        out.write("\n")
        for line in coverage_lines:
            out.write(line + "\n")
    print()
    for line in coverage_lines:
        print(line)
    print(f"\nWritten to {out_path}")

    # Feed snapshot for the local app: a --new-only run only stamps the meta -- the full
    # feed must stay intact for the Feed screen.
    run_at = datetime.now(timezone.utc).isoformat()
    if new_only:
        search_cache.update_feed_snapshot_meta(cache_conn, {"last_new_only_run_at": run_at})
    else:
        search_cache.save_feed_snapshot(cache_conn, results, {
            "run_at": run_at,
            "boards_total": len(board_specs),
            "boards_failed": [f"{p} {t} {st}" for p, t, st, _http in failed_boards],
            "new_count": sum(1 for r in results if r.is_new),
            "args": {"family": family_flag, "metro": metro_flag, "max_age_days": max_age_days,
                     "min_salary": min_salary, "new_only": new_only},
            "local_top_titles": (coverage.get("top_titles") or [])[:20],
        })
    return results


def _print_listing_command_result(result: dict) -> None:
    print(f"{result.get('employer')} | {result.get('title')}")
    print(f"  link:   {result.get('canonical_url')}")
    print(f"  status: {result.get('status')}  score: {result.get('score')}")
    if result.get("assessment_id"):
        print(f"  assessment id: {result['assessment_id']}  (use: jobs answer {result['assessment_id']} <n> \"<text>\" [--gap])")
    # The screen line only matters when screening/fetching is what stopped the assessment;
    # for an assessed listing the pre-fetch "unresolved" value is stale (the description-level
    # domain check already resolved it) and would read as a problem that isn't there.
    if result.get("status") == "not_assessed" and result.get("screen_decision"):
        print(f"  screen: {result['screen_decision']} -- {result.get('reject_reason')}")
    for w in result.get("warnings") or []:
        print(f"  WARNING: {w}")
    for g in result.get("gates") or []:
        name = g.get("name") if isinstance(g, dict) else getattr(g, "name", g)
        passed = g.get("passed") if isinstance(g, dict) else getattr(g, "passed", None)
        print(f"  gate [{'pass' if passed else 'FAIL'}]: {str(name)[:100]}")
    for r in result.get("requirements") or []:
        kind = r.get("kind") if isinstance(r, dict) else getattr(r, "kind", "")
        state = r.get("state") if isinstance(r, dict) else getattr(r, "state", "")
        text = r.get("text") if isinstance(r, dict) else getattr(r, "text", "")
        print(f"  [{kind}] {state}: {str(text)[:110]}")
    for cf in result.get("call_failures") or []:
        print(f"  CALL FAILED: {cf}")
    for sk in result.get("skipped_unresolved_eligibility") or []:
        print(f"  SKIPPED (unresolved eligibility): {sk}")
    questions = result.get("questions") or []
    if questions:
        print("\n  Questions for you (undocumented mandatory requirements):")
        for i, q in enumerate(questions, 1):
            print(f"    {i}. {q}")
    if "draft_status" in result:
        print(f"\n  draft: {result['draft_status']}")
        for g in result.get("gaps") or []:
            print(f"    GAP: {g}")
        pkg = result.get("draft_package")
        if pkg:
            resume_path = pkg.get("resume_path") if isinstance(pkg, dict) else getattr(pkg, "resume_path", None)
            lint = pkg.get("lint_result") if isinstance(pkg, dict) else getattr(pkg, "lint_result", None)
            print(f"    lint: {lint}")
            for b in (pkg.get("bullet_provenance") if isinstance(pkg, dict) else []) or []:
                print(f"    bullet [{b.get('fact_id')}]: {str(b.get('bullet'))[:110]}")
            print(f"    .docx: {resume_path or 'not rendered'}")
            extras = (pkg.get("answers") if isinstance(pkg, dict) else {}) or {}
            if extras:
                print(f"    route: {extras.get('route') or 'unknown'}  to-dos: {', '.join(extras.get('todos') or []) or '-'}  answers on file: {extras.get('answers_library_count', '0/7')}")
        render = result.get("render") or {}
        for key in ("skipped", "blocked"):
            if render.get(key):
                print(f"    render: {key} -- {render[key]}")
        if render.get("path"):
            print(f"    render: layout preserved={render.get('layout_preserved')} bullets placed={render.get('bullets_placed')}")
        for n in render.get("notes") or []:
            print(f"    render note: {n}")
        qc = (pkg.get("quality_checklist") if isinstance(pkg, dict) else None) or result.get("quality_checklist")
        if qc:
            from app.pipeline import quality_checklist
            for line in quality_checklist.format_checklist(qc):
                print(f"    {line}")
        sheet = pkg.get("cheat_sheet") if isinstance(pkg, dict) else None
        if sheet:
            from app.pipeline import cheat_sheet
            for line in cheat_sheet.format_report(sheet):
                print(f"    {line}")
    _print_provider_report(result)


def _agent_db():
    from app.db.connection import init_db
    return init_db()


def _profile_for_old_path():
    from app.tools import candidate_profile
    seed = candidate_profile.load_profile_seed()
    if seed is None:
        raise SystemExit("No candidate profile seed at data/candidate_profile.json.")
    return ExperienceProfile(resume_text=seed["resume_text"], state_of_residence=seed["state_of_residence"],
                             max_office_days_per_week=seed["max_office_days_per_week"])


def run_apply(link: str) -> dict:
    """`apply <link>` (Release 3, S3.1): bridge the stored draft package into the old path's
    application record via declared writers only. Zero model calls, zero network."""
    from app.pipeline import bridge, funnel, search_cache

    result = bridge.bridge_package(_agent_db(), link, search_cache.get_connection(), _profile_for_old_path())
    print(json.dumps(result, indent=2))
    if result.get("status") == bridge.STATUS_BRIDGED:
        stored = search_cache.load_assessment_by_link(search_cache.get_connection(), link)
        r = stored["result"] if stored else {}
        funnel.record_transition(funnel.get_connection(), r.get("employer") or "?", r.get("title") or "?",
                                 from_state="drafted", to_state="application_prepared")
        print(f"\nnext: AGENT_USE_LIVE_CLAUDE=1 ./scripts/jobs fill \"{link}\"   (supervised: a visible browser opens; nothing is submitted)")
    return result


def run_fill(link: str, agent: bool = False) -> dict:
    """`fill <link> [--agent]` (Release 3, S3.2): the old path's attended form fill on the
    bridged application -- verifies the posting is open, extracts the form, classifies fields
    (one strong-tier call), fills auto-fillable ones in a VISIBLE browser, saves a
    pending_review record. Never clicks submit. `--agent` (user policy 2026-09-13): the agent
    attends instead of a person -- no stdin pause, machine must be on and active, proceeds
    past a CAPTCHA marker only when no challenge is visible, else blocks and hands off."""
    from app.pipeline import search_cache
    from app.tools import machine_state
    from app.workers import applications, form_filler

    conn = _agent_db()
    row = conn.execute("SELECT id FROM listings WHERE application_link = ? ORDER BY created_at DESC LIMIT 1", (link,)).fetchone()
    if row is None:
        raise SystemExit("listing not bridged yet -- run: jobs apply <link>")
    app = applications.get_application_for_listing(conn, row["id"])
    if app is None:
        raise SystemExit("no application record for this listing -- run: jobs apply <link>")
    # `input` is the human channel: on a CAPTCHA or login wall the visible browser stays open
    # and this command waits for YOUR Enter -- run it from your own terminal. Without an
    # interactive stdin the pause could never be honored, so refuse BEFORE opening a browser.
    if agent:
        awake, why = machine_state.machine_is_awake()
        print(f"agent-attended fill; machine check: {'ok' if awake else 'NOT OK'} ({why})")
        with machine_state.keep_awake():
            result = form_filler.fill_application(conn, app["id"], attended_by_agent=True)
    else:
        if not sys.stdin.isatty():
            raise SystemExit("jobs fill needs an interactive terminal (stdin is not a TTY): the human step could not "
                             "wait for your Enter. Run it directly in Terminal, or use `jobs fill <link> --agent`.")
        result = form_filler.fill_application(conn, app["id"], wait_for_input=input)
    print(json.dumps(result, indent=2))
    rec = form_filler.get_latest_form_fill_record(conn, app["id"])
    if rec:
        print(f"\nform fill record {rec['id']}: status={rec['status']} mode={rec['mode']}")
        print(f"  filled: {rec.get('filled_fields')}")
        print(f"  unresolved: {rec.get('unresolved_fields')}")
        if rec.get("screenshot_path"):
            print(f"  screenshot: {rec['screenshot_path']}")
    return result


def _bridged_app(conn, link: str):
    from app.workers import applications
    row = conn.execute("SELECT id FROM listings WHERE application_link = ? ORDER BY created_at DESC LIMIT 1", (link,)).fetchone()
    app = applications.get_application_for_listing(conn, row["id"]) if row else None
    if app is None:
        raise SystemExit("no bridged application -- run: jobs apply <link>")
    return app


def run_answer_form(link: str, pairs: list[str]) -> dict:
    """`answer-form <link> "Field label or name=value" ...` (Release 3): records YOUR answers to
    the latest fill record's unresolved fields (form_filler.record_user_answers), then rebuilds
    the review package so they are bound into it. Zero model calls. The user types the
    values; nothing here infers an attestation or consent."""
    from app.workers import form_filler, submission

    conn = _agent_db()
    app = _bridged_app(conn, link)
    rec = form_filler.get_latest_form_fill_record(conn, app["id"])
    approved = conn.execute("SELECT id FROM form_fill_records WHERE application_id = ? AND status = 'approved' ORDER BY created_at DESC LIMIT 1", (app["id"],)).fetchone()
    record_id = approved["id"] if approved else (rec["id"] if rec else None)
    if record_id is None:
        raise SystemExit("no fill record to answer -- run: jobs fill <link> --agent")
    answers = {}
    for pair in pairs:
        if "=" not in pair:
            raise SystemExit(f"expected 'field=value', got {pair!r}")
        k, v = pair.split("=", 1)
        answers[k.strip()] = v.strip()
    out = form_filler.record_user_answers(conn, record_id, answers)
    print(json.dumps(out, indent=2))
    if out["applied"]:
        package_id = submission.build_and_present_package(conn, app["id"])
        pkg = submission.get_package(conn, package_id)
        print(f"\npackage rebuilt: {package_id} hash={pkg['package_hash']} (earlier approvals are now stale by construction)")
    return out


def run_approve_package(link: str) -> dict:
    """`approve-package <link>`: records the user's explicit approval of the LATEST built
    package (applications.approve -- the hash-bound, one-shot gate). Only ever run on the
    user's explicit word; never automatically."""
    from app.workers import applications, submission

    conn = _agent_db()
    app = _bridged_app(conn, link)
    pkg = submission.get_latest_package(conn, app["id"])
    if pkg is None:
        raise SystemExit("no package built -- run: jobs package <link>")
    out = applications.approve(conn, app["id"], pkg["id"])
    print(json.dumps({"application_status": out["status"], "approved_package_id": pkg["id"], "package_hash": pkg["package_hash"]}, indent=2))
    return out


def run_submit_code(code: str) -> dict:
    """`submit-code <code>`: hands the emailed security code to a submission whose window is
    being held open (browser_automation.SUBMIT_CODE_FILE). The held run types it and presses
    Submit once more, as Greenhouse instructs. The code comes from the user's own inbox."""
    from app.tools import browser_automation
    path = browser_automation.SUBMIT_CODE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code.strip() + "\n")
    print(f"security code handed to the held submission via {path}")
    return {"path": str(path)}


def run_submit(link: str) -> dict:
    """`submit <link>`: the ONE submission attempt -- submission.submit_application, which
    re-derives the package, checks the hash against the approval, consumes the approval gate,
    re-verifies the posting is open, attaches the sha-verified resume file, fills, clicks
    submit ONCE, and reports submitted_confirmed / submission_outcome_unknown / failed. Never
    retried automatically."""
    from app.workers import submission

    conn = _agent_db()
    app = _bridged_app(conn, link)
    out = submission.submit_application(conn, app["id"])
    print(json.dumps(out, indent=2, default=str))
    return out


def run_package(link: str) -> dict:
    """`package <link>` (Release 3, S3.3): build and present the hash-bound review package
    for the bridged application (submission.build_and_present_package). Presenting is not
    approving; approval happens in the app, submission only after it."""
    from app.workers import applications, submission

    conn = _agent_db()
    row = conn.execute("SELECT id FROM listings WHERE application_link = ? ORDER BY created_at DESC LIMIT 1", (link,)).fetchone()
    app = applications.get_application_for_listing(conn, row["id"]) if row else None
    if app is None:
        raise SystemExit("no bridged application -- run: jobs apply <link>")
    package_id = submission.build_and_present_package(conn, app["id"])
    pkg = submission.get_package(conn, package_id)
    print(json.dumps({k: pkg.get(k) for k in ("id", "package_hash", "status", "destination_url", "resume_version_id", "built_at")}, indent=2))
    return pkg


def run_quality(docx_path: str, link: str) -> dict:
    """`quality <docx> <link>`: the resume quality checklist against an already-rendered (or
    user-edited) .docx, using the listing's latest stored assessment for requirements and
    bullet provenance. Zero model calls, zero network."""
    from app.db.connection import init_db
    from app.pipeline import docx_render, quality_checklist, search_cache
    from app.tools.experience_seed import seed_pilot_facts
    from app.workers import experience_facts

    stored = search_cache.load_assessment_by_link(search_cache.get_connection(), link)
    if stored is None:
        print(f"no stored assessment for {link}")
        return {}
    res = stored["result"]
    pkg = res.get("draft_package") or {}
    # Same id assignment the assessment used: seed the approved-facts file into a throwaway
    # in-memory ledger (display ids are assigned at seed time, in file order).
    mem = init_db(Path(":memory:"))
    seed_pilot_facts(mem)
    facts_by_id = {f["display_id"]: f for f in experience_facts.get_approved_facts(mem)}
    if not facts_by_id:
        facts_by_id = {b["fact_id"]: {"statement": b["bullet"]} for b in pkg.get("bullet_provenance") or []}
    qc = quality_checklist.run_checklist(
        Path(docx_path), docx_render.BASE_RESUME_PATH, res.get("requirements") or [], pkg.get("bullet_provenance") or [],
        facts_by_id, (res.get("assessment") or {}).get("description_text") or "",
    )
    print(f"{res.get('employer')} | {res.get('title')} -- checklist on {docx_path}")
    for line in quality_checklist.format_checklist(qc):
        print(f"  {line}")
    from app.pipeline import cheat_sheet
    sheet = cheat_sheet.check_bullets(pkg.get("bullet_provenance") or [], (res.get("assessment") or {}).get("description_text") or "",
                                      res.get("requirements") or [], facts_by_id=facts_by_id)
    for line in cheat_sheet.format_report(sheet):
        print(f"  {line}")
    qc["cheat_sheet"] = sheet
    return qc


def _stored_draft_context(link: str):
    """(result, package, facts_by_id) for a link's latest stored assessment -- the same
    in-memory fact seeding `quality` uses. None when nothing is stored."""
    from app.db.connection import init_db
    from app.pipeline import search_cache
    from app.tools.experience_seed import seed_pilot_facts
    from app.workers import experience_facts

    stored = search_cache.load_assessment_by_link(search_cache.get_connection(), link)
    if stored is None:
        return None
    res = stored["result"]
    mem = init_db(Path(":memory:"))
    seed_pilot_facts(mem)
    facts_by_id = {f["display_id"]: f for f in experience_facts.get_approved_facts(mem)}
    return res, (res.get("draft_package") or {}), facts_by_id, mem


def run_translate(link: str, apply: bool = False, check_only: bool = False) -> dict:
    """`translate <link>`: rewrite this posting's draft bullets per the Resume Cheat Sheet --
    ONE strong-tier call -- and store the candidates that pass every code check as unapproved
    suggestions. `--apply` approves the pending suggestions for this link (the next `draft`
    uses them). `--check-only` reports the current bullets' four-question status with no
    model call."""
    from app.pipeline import cheat_sheet, translate, translations
    from app.tools.live_mode import use_live_claude

    ctx = _stored_draft_context(link)
    if ctx is None:
        print(f"no stored assessment for {link} -- run `jobs draft {link}` first")
        return {}
    res, pkg, facts_by_id, mem = ctx
    requirements = res.get("requirements") or []
    posting = (res.get("assessment") or {}).get("description_text") or ""
    provenance = pkg.get("bullet_provenance") or []
    if not provenance:
        # No draft yet (e.g. blocked before bullets existed): translate every fact cited by a supported requirement.
        cited = [fid for r in requirements if r.get("state") == "supported" for fid in (r.get("fact_ids") or [])]
        provenance = [{"bullet": facts_by_id[f]["statement"], "fact_id": f} for f in dict.fromkeys(cited) if f in facts_by_id]
    fact_ids = [b["fact_id"] for b in provenance if b.get("fact_id") in facts_by_id]

    if apply:
        approved = translations.approve(link=link)
        print(f"approved {len(approved)} translation(s) for {link}:")
        for a in approved:
            print(f"  {a['fact_id']}: {a['text']}")
        print("run `jobs draft <link>` to rebuild the package with them.")
        return {"approved": approved}

    current = [{"bullet": translations.get_for(b["fact_id"], link) or b["bullet"], "fact_id": b["fact_id"]} for b in provenance]
    sheet = cheat_sheet.check_bullets(current, posting, requirements, facts_by_id=facts_by_id)
    print(f"{res.get('employer')} | {res.get('title')} -- current bullets:")
    for line in cheat_sheet.format_report(sheet):
        print(f"  {line}")
    if check_only:
        return {"check": sheet}
    if not use_live_claude():
        print("AGENT_USE_LIVE_CLAUDE is not set to 1 -- refusing to make the translation call.")
        return {"check": sheet}
    out = translate.translate_bullets(mem, facts_by_id, fact_ids, res.get("title") or "", res.get("employer") or "", posting, requirements, link)
    print(f"\ntranslation: {len(out['accepted'])} accepted (stored unapproved), {len(out['rejected'])} rejected, {len(out['missing'])} not returned")
    for a in out["accepted"]:
        print(f"  {a['fact_id']}\n    fact:   {a['source_fact']}\n    bullet: {a['text']}")
    for r in out["rejected"]:
        print(f"  {r['fact_id']} REJECTED: {r['text']}\n    " + "\n    ".join(r["reasons"]))
    if out["accepted"]:
        print(f"\napprove with: jobs translate {link} --apply")
    return out


def run_reword(fact_id: str, text: str, link: Optional[str] = None) -> dict:
    """`reword <FACT-ID> "<bullet>" [--link <url>]`: YOUR translation of a fact, checked the
    same way a model suggestion is (fabrication lint against the fact, numbers retained,
    denylist, the four questions) and stored APPROVED on success. Zero model calls."""
    from app.db.connection import init_db
    from app.pipeline import cheat_sheet, translate, translations
    from app.tools.experience_seed import seed_pilot_facts
    from app.workers import experience_facts

    mem = init_db(Path(":memory:"))
    seed_pilot_facts(mem)
    facts_by_id = {f["display_id"]: f for f in experience_facts.get_approved_facts(mem)}
    posting, requirements = "", []
    if link:
        ctx = _stored_draft_context(link)
        if ctx:
            res = ctx[0]
            posting, requirements = (res.get("assessment") or {}).get("description_text") or "", res.get("requirements") or []
    reasons = translate.validate_candidate(mem, fact_id, text, facts_by_id, posting, requirements)
    if reasons:
        print(f"{fact_id}: NOT saved --")
        for r in reasons:
            print(f"  {r}")
        return {"saved": False, "reasons": reasons}
    entry = translations.add(fact_id, text, link=link, source="user", approved=True)
    print(f"{fact_id}: saved and approved ({'for ' + link if link else 'default for every posting'})")
    return {"saved": True, "entry": entry}


def run_omit(fact_id: str, link: str) -> dict:
    """`omit <FACT-ID> --link <url>`: YOUR decision to leave a fact out of this posting's
    resume (e.g. a bullet with no real number to give). Zero model calls."""
    from app.pipeline import translations

    entry = translations.omit(fact_id, link)
    print(f"{fact_id}: omitted for {link} -- run `jobs draft <link>` to rebuild")
    return {"saved": True, "entry": entry}


def run_assess(canonical_url: str) -> dict:
    from app.pipeline import commands, search_cache

    result = commands.assess_listing(canonical_url, RUNS_DIR / _new_run_id(), search_cache.get_connection())
    _print_listing_command_result(result)
    return result


def run_draft(canonical_url: str, allow_with_gaps: bool = False) -> dict:
    from app.pipeline import commands, search_cache

    result = commands.draft_listing(
        canonical_url, RUNS_DIR / _new_run_id(), search_cache.get_connection(), allow_with_gaps=allow_with_gaps,
    )
    _print_listing_command_result(result)
    return result


def run_recruiters(canonical_url: str) -> dict:
    """Recruiter path for ONE listing: named contacts from the posting's own text, LinkedIn
    people-search URLs the user opens themselves, and a lint-checked 3-sentence draft.
    Zero model calls, no LinkedIn requests, nothing is ever sent."""
    from app.db.connection import init_db
    from app.pipeline import commands, recruiters, search_cache, search_enrich
    from app.pipeline.records import SearchResult
    from app.tools.experience_seed import seed_pilot_facts
    from app.workers import experience_facts

    cache_conn = search_cache.get_connection()
    ref = commands.resolve_listing(canonical_url, cache_conn)
    if ref is None:
        print(f"Listing not found in any registered board: {canonical_url}")
        return {}
    row = SearchResult(
        employer=ref.employer.strip(), title=ref.title.strip(), family="", band="", provider=ref.provider,
        board_token=ref.board_token or "", metro="", workplace_type="", canonical_url=ref.canonical_url,
    )
    search_enrich.enrich_search_results([row], cache_conn)
    description_text = (
        search_cache.get_cached_job_detail(cache_conn, ref.canonical_url)
        or ref.listing_metadata.get("full_description_plain")
        or ""
    )
    conn = init_db(Path(":memory:"))
    seed_pilot_facts(conn)
    facts_by_id = {f["display_id"]: f for f in experience_facts.get_approved_facts(conn)}
    pack = recruiters.recruiter_pack_for_listing(conn, row, description_text, facts_by_id)

    print(f"{pack['employer']} | {pack['title']}")
    print(f"  link: {pack['canonical_url']}")
    contacts = pack.get("contacts") or []
    if contacts:
        print("  named contacts in the posting:")
        for c in contacts:
            print(f"    - {c['kind']}: {c['value']}  (evidence: {c['evidence'][:90]!r})")
    else:
        print("  named contacts in the posting: none (only generic inboxes/boilerplate, if any)")
    print("  LinkedIn people searches (open yourself):")
    for u in pack.get("search_urls") or []:
        print(f"    - {u['label']}: {u['url']}")
    draft = pack.get("draft") or {}
    print(f"  draft (lint={draft.get('lint')}, cited={draft.get('cited_fact_ids')}):")
    print(f"    {draft.get('text')}")
    funnel.record_transition(
        funnel.get_connection(), pack["employer"], pack["title"], to_state="recruiters_prepared",
        provider=ref.provider, board_token=ref.board_token,
    )
    return pack


def run_status() -> dict:
    """`status`: the funnel by latest state, the 20 most recent moves, and follow-ups due
    (10 business days after a `submitted` transition, per app.pipeline.funnel -- surfaced,
    never sent). Zero model calls, zero network."""
    conn = funnel.get_connection()
    latest = funnel.all_latest_states(conn)
    counts: dict[str, int] = {}
    for row in latest:
        counts[row["to_state"]] = counts.get(row["to_state"], 0) + 1
    print("Funnel (latest state per listing):")
    if not counts:
        print("  (empty)")
    for state, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"  {n:>4}  {state}")
    recent = sorted(latest, key=lambda r: r["transitioned_at"], reverse=True)[:20]
    print("\nMost recent 20:")
    for row in recent:
        print(f"  {row['transitioned_at'][:19]}  {row['to_state']:<28} {row['employer']} | {row['title']}")
    submitted = funnel.awaiting_reply(conn)
    due = [r for r in submitted if funnel.is_followup_due(conn, r["employer"], r["title"])]
    if not submitted:
        print("\nfollow-ups due: 0 (no submissions yet)")
    else:
        print(f"\nfollow-ups due: {len(due)}")
        for r in due:
            print(f"  {r['employer']} | {r['title']} (submitted {r['transitioned_at'][:10]})")
        if due:
            print("  no reply? record it yourself: jobs outcome <link> no_response")
    from app.pipeline import provider_demotions
    rates = provider_demotions.rates_by_provider()
    events = provider_demotions.escalation_events()
    if rates or events:
        print("")
        _print_provider_report({"provider_demotion_rates": rates})
        for e in events:
            print(f"  escalation {e['at'][:19]}: {e['provider']} / {e['model']} rate={e['rate']} n={e['n']} -> strong")
    return {"counts": counts, "recent": recent, "followups_due": due}


def run_answer(id_or_link: str, n: int, text: str, gap: bool = False) -> dict:
    """Release 2 (S2.2): `jobs answer <assessment_id|link> <n> "<text>" [--gap]` -- records
    the user's answer to question n of a stored assessment as an approved fact (evidence
    "user statement <date>") or, with --gap, a confirmed gap. facts_hash / confirmed_gaps_hash
    change, so the next `assess` on that listing is a cache miss. No JSON is edited by hand."""
    from app.pipeline import answers, search_cache

    try:
        outcome = answers.record_answer(search_cache.get_connection(), id_or_link, n, text, gap=gap)
    except (LookupError, ValueError) as exc:
        print(f"Not recorded: {exc}")
        return {"recorded": None, "error": str(exc)}
    what = "approved fact" if outcome["recorded"] == "fact" else "confirmed gap"
    print(f"Recorded as {what} for question {outcome['question']} of assessment {outcome['assessment_id']}:")
    print(f"  requirement: {outcome['requirement']}")
    print(f"  next: AGENT_USE_LIVE_CLAUDE=1 ./scripts/jobs assess \"{outcome['canonical_url']}\"  (1 model call; cache miss by construction)")
    return outcome


def run_onboard(input_fn=input, conn=None) -> dict:
    """Release 2 (S2.3): the seven answer-library fields, one prompt at a time. Enter keeps the
    current value; a value that doesn't fit the field's type is explained and asked again.
    Saves through app.workers.answer_library.save_answer only (data/agent.db's declared write
    path). Zero model calls."""
    from app.db.connection import init_db
    from app.pipeline import onboarding

    conn = conn or init_db()
    current = onboarding.current_answers(conn)
    print("Onboarding -- seven answers the application forms will ask for. Enter keeps the current value.\n")
    saved = {}
    for f in onboarding.FIELDS:
        tag = "required before any submission" if f.required_for_submission else "optional"
        have = current.get(f.meaning)
        print(f"{f.prompt}  [{tag}]")
        print(f"  {f.hint}" + (f"  current: {have}" if have else ""))
        while True:
            raw = input_fn("  > ").strip()
            if not raw:
                break
            try:
                saved[f.meaning] = onboarding.save(conn, f.meaning, raw)
                break
            except ValueError as exc:
                print(f"  Please enter {exc}.")
            except Exception as exc:  # denylist hit inside save_answer -- refused, said plainly
                print(f"  Not saved: {type(exc).__name__}")
                break
    st = onboarding.status(conn)
    print(f"\n{st['answered']}/{st['total']} answered; required missing: {st['missing_required'] or 'none'}")
    return {"saved": saved, **st}


def _dispatch(args, parser) -> None:
    if args.command == "search":
        run_search(args.family, args.metro, args.max_age_days, args.min_salary, args.new_only)
        return
    if args.command == "onboard":
        run_onboard()
        return
    if args.command == "assess":
        run_assess(args.link)
        return
    if args.command == "answer":
        run_answer(args.assessment, args.n, args.text, gap=args.gap)
        return
    if args.command == "draft":
        run_draft(args.link, allow_with_gaps=args.allow_with_gaps)
        return
    if args.command == "outcome":
        run_outcome(args.link, args.state, args.note)
        return
    if args.command == "override":
        run_override(args.link, args.kind, args.reason)
        return
    if args.command == "recruiters":
        run_recruiters(args.link)
        return
    if args.command == "quality":
        run_quality(args.docx, args.link)
        return
    if args.command == "translate":
        run_translate(args.link, apply=args.apply, check_only=args.check_only)
        return
    if args.command == "reword":
        run_reword(args.fact_id, args.text, link=args.link)
        return
    if args.command == "omit":
        run_omit(args.fact_id, args.link)
        return
    if args.command == "apply":
        run_apply(args.link)
        return
    if args.command == "fill":
        run_fill(args.link, agent=getattr(args, "agent", False))
        return
    if args.command == "package":
        run_package(args.link)
        return
    if args.command == "answer-form":
        run_answer_form(args.link, args.pairs)
        return
    if args.command == "approve-package":
        run_approve_package(args.link)
        return
    if args.command == "submit":
        run_submit(args.link)
        return
    if args.command == "submit-code":
        run_submit_code(args.code)
        return
    if args.command == "status":
        run_status()
        return

    run_id = _new_run_id()
    run_dir = RUNS_DIR / run_id

    if args.offline:
        run_offline(run_dir)
    elif args.preflight:
        run_preflight()
    elif args.live:
        run_live(run_dir, args.max_assessments, args.max_drafts, args.assess_first)
    elif args.check_facts:
        run_facts_check_and_maybe_b2(run_dir)
    else:
        parser.print_help()


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("status", help="funnel by state, recent moves, follow-ups due -- zero model calls")

    search_parser = subparsers.add_parser("search", help="discovery + screen only, zero model calls -- the primary user-facing entry point")
    # Defaults are None so run_search can fall back to policy/search_filters.yaml (the user's
    # saved rules from the app) and only then to the built-in defaults.
    search_parser.add_argument("--family", choices=["A", "B", "both"], default=None)
    search_parser.add_argument("--metro", choices=list(SEARCH_METRO_CHOICES), default=None)
    search_parser.add_argument("--max-age-days", type=int, default=None)
    search_parser.add_argument("--min-salary", type=int, default=None)
    search_parser.add_argument("--new-only", action="store_true")

    assess_parser = subparsers.add_parser("assess", help="full gates + one real model call for ONE listing (by its official link)")
    assess_parser.add_argument("link")

    draft_parser = subparsers.add_parser("draft", help="assess, then draft a package only for an eligible listing; stops before any fill")
    draft_parser.add_argument("link")
    draft_parser.add_argument("--allow-with-gaps", action="store_true", help="also draft an apply_with_gaps listing (your decision)")

    outcome_parser = subparsers.add_parser("outcome", help="record what happened after you applied (yours to record; never inferred) -- feeds scripts/outcome_report.py")
    outcome_parser.add_argument("link")
    outcome_parser.add_argument("state", choices=list(funnel.OUTCOME_STATES))
    outcome_parser.add_argument("--note", default=None)

    override_parser = subparsers.add_parser("override", help="record YOUR per-listing decision: pursue a skip_recommended (skip) or band_unclear (years) listing, or agree to an on-site role (onsite) -- never a policy change; zero model calls")
    override_parser.add_argument("link")
    override_parser.add_argument("--kind", choices=["skip", "years", "onsite"], required=True)
    override_parser.add_argument("--reason", required=True, help="your own words, stored with the override")

    recruiters_parser = subparsers.add_parser("recruiters", help="named contacts, LinkedIn search URLs, and a lint-checked draft for ONE listing; nothing is sent")
    recruiters_parser.add_argument("link")

    subparsers.add_parser("onboard", help="the seven answer-library fields, one prompt at a time; saved via answer_library.save_answer -- zero model calls")
    quality_parser = subparsers.add_parser("quality", help="resume quality checklist (ATS, keyword alignment, company signal, bullet craft) on a rendered or user-edited .docx -- zero model calls")
    quality_parser.add_argument("docx")
    quality_parser.add_argument("link")
    translate_parser = subparsers.add_parser("translate", help="Resume Cheat Sheet: rewrite this posting's draft bullets toward the posting (ONE strong-tier call); --apply approves the suggestions; --check-only reports without a call")
    translate_parser.add_argument("link")
    translate_parser.add_argument("--apply", action="store_true")
    translate_parser.add_argument("--check-only", action="store_true")
    reword_parser = subparsers.add_parser("reword", help="Resume Cheat Sheet: save YOUR bullet wording for a fact (checked like a model suggestion; zero model calls)")
    reword_parser.add_argument("fact_id")
    reword_parser.add_argument("text")
    reword_parser.add_argument("--link", default=None, help="posting-specific; omit for the default wording")
    omit_parser = subparsers.add_parser("omit", help="Resume Cheat Sheet: leave ONE fact out of ONE posting's resume (your decision; zero model calls)")
    omit_parser.add_argument("fact_id")
    omit_parser.add_argument("--link", required=True)
    for verb, help_text in (
        ("apply", "Release 3: bridge the stored draft package into an application record (declared writers only; zero model calls)"),
        ("fill", "Release 3: attended form fill of the bridged application in a visible browser; never submits"),
        ("package", "Release 3: build and present the hash-bound review package; presenting is not approving"),
    ):
        p = subparsers.add_parser(verb, help=help_text)
        p.add_argument("link")
        if verb == "fill":
            p.add_argument("--agent", action="store_true",
                           help="the agent attends the fill (user policy 2026-09-13): no stdin pause; machine must be on and active; "
                                "blocks and hands off on any visible CAPTCHA challenge or login wall")
    answer_form_parser = subparsers.add_parser("answer-form", help="Release 3: record YOUR answers to unresolved form fields ('Label=value' ...) and rebuild the package; zero model calls")
    answer_form_parser.add_argument("link")
    answer_form_parser.add_argument("pairs", nargs="+")
    subparsers.add_parser("approve-package", help="Release 3: record your explicit approval of the latest built package (hash-bound, one-shot)").add_argument("link")
    subparsers.add_parser("submit", help="Release 3: the ONE submission attempt against the approved package; attaches the sha-verified resume; never retries").add_argument("link")
    subparsers.add_parser("submit-code", help="hand the emailed security code to a submission whose window is held open").add_argument("code")

    answer_parser = subparsers.add_parser("answer", help="record your answer to question n of a stored assessment as an approved fact, or with --gap as a confirmed gap")
    answer_parser.add_argument("assessment", help="the assessment id printed by `assess`, or the listing link")
    answer_parser.add_argument("n", type=int, help="question number as printed by `assess`")
    answer_parser.add_argument("text", nargs="?", default="", help="your statement (required unless --gap)")
    answer_parser.add_argument("--gap", action="store_true", help="record 'I don't have this' as a confirmed gap")

    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--check-facts", action="store_true", help="detect facts_hash change and run B2 if needed")
    parser.add_argument("--max-boards", type=int, default=8)
    parser.add_argument("--max-assessments", type=int, default=2)
    parser.add_argument("--max-drafts", type=int, default=1)
    parser.add_argument("--assess-first", type=str, default=None)
    args = parser.parse_args()

    # S1.6: every verb and every legacy flag runs under the workflow lock; a held lock from
    # another live session is a hard stop, not a silent overlap. Migrated onto the shared
    # harness_core.lock (2026-09-14) -- same WorkflowLock class this module's own lock.py was
    # extracted from, now with a torn-read/TOCTOU race fix neither this project nor
    # a sibling project had exercised in practice. session_id is passed explicitly to keep
    # this run's lock-holder label exactly what it always was ("run_pipeline-<pid>"), since
    # harness_core.lock's own default omitting session_id uses a different generic prefix.
    import os

    from harness_core import lock as lock_module
    if args.command == "submit-code":
        # The handoff of an emailed security code to a submission whose window is being held
        # open: that submission HOLDS the workflow lock, so this verb must run outside it
        # (caught live 2026-09-13). It writes one small file and touches nothing else.
        _dispatch(args, parser)
        return
    with lock_module.workflow_lock(session_id=f"run_pipeline-{os.getpid()}"):
        _dispatch(args, parser)


if __name__ == "__main__":
    main()
