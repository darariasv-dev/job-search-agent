#!/usr/bin/env python3
"""Model-routing agreement study, D5 methodology.
Replaces the earlier 1-posting toy version -- see app/pipeline/routing_eval.py's module
docstring for the full methodology (outcome agreement, not verbatim-text agreement) and the
>=0.90 / 0.75-0.90 / <0.75 decision rule.

    # cheap (Haiku) vs strong (Sonnet), 2 real calls per fixture per task:
    python scripts/eval_routing.py --tasks fit_assessment combined_extraction_and_fit_assessment

    # free (local Ollama) vs the strong reference ALREADY ON DISK -- 1 local call per fixture,
    # 0 strong-tier calls (router extension, 2026-09-13):
    python scripts/eval_routing.py --provider ollama --tasks fit_assessment
    python scripts/eval_routing.py --provider ollama --apply-flips   # flip only tasks >= 0.90

Requires AGENT_USE_LIVE_CLAUDE=1 (it gates every real model call in this project, local
ones included -- one switch, no exceptions). Never writes data/agent.db; results persist under
data/pipeline/routing_eval/<task>[--<tier>]/ (per-fixture spot-check files + summary.json),
and the real evidence is written into policy/model_routing.v1.yaml itself.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.pipeline import router, routing_eval
from app.tools import candidate_profile
from app.tools.experience_seed import seed_pilot_facts
from app.tools.live_mode import use_live_claude
from app.workers.intake import ExperienceProfile

DEFAULT_TASKS = ["fit_assessment", "combined_extraction_and_fit_assessment"]
LOCAL_CALL_TIMEOUT_SECONDS = 900  # a 4B model reading a ~27k-token prompt takes minutes, not seconds


def _candidate_tier_for(policy: dict, provider_name: str) -> str:
    for tier_name, spec in (policy.get("tiers") or {}).items():
        if isinstance(spec, dict) and spec.get("provider") == provider_name:
            return tier_name
    raise SystemExit(f"no tier in policy/model_routing.v1.yaml uses provider {provider_name!r}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", nargs="+", default=DEFAULT_TASKS)
    parser.add_argument("--max-fixtures", type=int, default=None, help="cap the fixture count (default: all recorded fixtures)")
    parser.add_argument("--provider", default=None, help="evaluate the tier backed by this provider (e.g. ollama) against the strong reference")
    parser.add_argument("--tier", default=None, help="candidate tier name (default: the tier using --provider, else cheap)")
    parser.add_argument("--apply-flips", action="store_true", help="move tasks that reach >= 0.90 agreement to the candidate tier (never pinned purposes)")
    parser.add_argument("--timeout", type=int, default=None, help="per-call timeout in seconds (default 900 for a local provider)")
    parser.add_argument("--no-reference-reuse", action="store_true", help="re-call the strong tier instead of reusing on-disk reference outputs")
    args = parser.parse_args()

    if not use_live_claude():
        print("AGENT_USE_LIVE_CLAUDE is not set to 1 -- refusing to make real model calls.")
        return

    from app.db.connection import init_db
    from app.workers import experience_facts

    policy = router.load_routing_policy()
    candidate_tier = args.tier or (_candidate_tier_for(policy, args.provider) if args.provider else "cheap")
    reference_tier = "strong"
    providers = router.build_providers(policy)
    timeout = args.timeout or (LOCAL_CALL_TIMEOUT_SECONDS if args.provider else None)

    if args.provider:
        provider = providers.get(args.provider)
        if provider is None:
            raise SystemExit(f"provider {args.provider!r} is not enabled in policy/model_routing.v1.yaml")
        if hasattr(provider, "is_available") and not provider.is_available():
            raise SystemExit(f"{args.provider} is not reachable at {getattr(provider, 'base_url', '?')} -- {provider.start_hint()}")
        route = router.resolve_route("fit_assessment", policy, tier_override=candidate_tier)
        print(f"candidate tier {candidate_tier!r}: {route.provider} / {route.model}; reference tier {reference_tier!r}: "
              f"{router.resolve_route('fit_assessment', policy, tier_override=reference_tier).model}")

    profile_seed = candidate_profile.load_profile_seed()
    if profile_seed is None:
        print("No real candidate profile seed at data/candidate_profile.json.")
        return
    profile = ExperienceProfile(
        resume_text=profile_seed["resume_text"], state_of_residence=profile_seed["state_of_residence"],
        max_office_days_per_week=profile_seed["max_office_days_per_week"],
    )

    ledger_conn = init_db(Path("data/pipeline/routing_eval/ledger.db"))
    seed_pilot_facts(ledger_conn)
    facts = experience_facts.get_approved_facts(ledger_conn)

    fixtures = routing_eval.load_fixtures()
    if args.max_fixtures:
        fixtures = fixtures[: args.max_fixtures]
    print(f"Loaded {len(fixtures)} real recorded fixtures from {routing_eval.FIXTURES_DIR}")

    for task in args.tasks:
        if router.is_pinned_strong(task):
            print(f"\n=== {task}: pinned to strong in code (app.pipeline.router.EMPLOYER_FACING_STRONG) -- not evaluated ===")
            continue
        reference_outputs = {} if args.no_reference_reuse else routing_eval.load_reference_outputs(task, routing_eval.RESULTS_DIR, reference_tier)
        reference_outputs = {i: o for i, o in reference_outputs.items() if i <= len(fixtures)}
        expected_calls = len(fixtures) + (len(fixtures) - len(reference_outputs))
        print(f"\n=== Evaluating task: {task} -- {candidate_tier} vs {reference_tier}; {len(fixtures)} fixtures, "
              f"{len(reference_outputs)} reference outputs reused, up to {expected_calls} real calls ===")

        def progress(record: dict, _tier=candidate_tier) -> None:
            if "agree" in record:
                print(f"  fixture {record['index']:>3}: agree={record['agree']} ({record.get(f'{_tier}_seconds', '?')}s)", flush=True)
            else:
                print(f"  fixture {record['index']:>3}: FAILED {record.get('failure_class')} -- {str(record.get('error'))[:120]}", flush=True)

        summary = routing_eval.run_task_eval(
            ledger_conn, task, fixtures, profile, facts, routing_eval.RESULTS_DIR,
            tiers=(candidate_tier, reference_tier), reference_outputs=reference_outputs,
            providers=providers, pinned_tiers=router.PINNED_TIERS, timeout_seconds=timeout, on_fixture=progress,
        )
        print(f"  compared={summary['compared']}/{summary['fixtures_total']} "
              f"call_failures={summary['call_failures']} "
              f"agreement_rate={summary['agreement_rate']} decision={summary['decision']}")
        if candidate_tier == "cheap":
            routing_eval.apply_to_policy(summary)
            print(f"  policy/model_routing.v1.yaml updated: tasks[{task!r}] eval_status recorded.")
        else:
            flipped = routing_eval.apply_tier_result(summary, flip=args.apply_flips)
            state = f"tasks[{task!r}] -> {candidate_tier!r}" if flipped else f"tasks[{task!r}] unchanged"
            print(f"  policy/model_routing.v1.yaml updated: eval_status_by_tier[{task!r}][{candidate_tier!r}] recorded; {state}.")

    from harness_core import ledger as harness_ledger
    print("\nusage by provider (data/pipeline/routing_eval/ledger.db, this and earlier studies):")
    for row in harness_ledger.usage_by_provider(ledger_conn):
        print(f"  {row['provider']:<12} {row['model'][:28]:<28} {row['purpose'][:40]:<40} calls={row['call_count']:>4} "
              f"ok={row['success_count']:>4} in={row['measured_input_tokens']:>9} out={row['measured_output_tokens']:>7} "
              f"ms={row['measured_duration_ms']:>10}")


if __name__ == "__main__":
    main()
