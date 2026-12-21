"""CLI entry point: `python scripts/run_recon_batch.py`.

Runs ONE bounded batch of the pre-submission pattern-recognition pass (app/workers/recon.py):
polls every already-known company's own public JSON board API (Greenhouse/Lever -- no search,
safe to run freely), then a small capped/paced real search (app/workers/board_sourcing.py) to
discover a couple of NEW companies for future batches, then a read-only Playwright inspection
of whatever new listings were kept. Never fit-assesses, tailors, or submits anything.

2026-09-11: this replaced the previous claude-tool-loop search (a real call spent ~10 minutes
and 11,316 output tokens and returned nothing, with no visibility into why). See
app/tools/job_boards.py's module docstring for the full story.

Deliberately run manually, once per session -- reaching the ~100-listing corpus takes
multiple runs across multiple sessions by design (deliberate pacing), not a single automated burst. Not wired into launchd.

To seed a company directly (fastest way to grow the known-company list, no search needed):
    python -c "from app.db.connection import init_db; from app.workers import board_sourcing; \
    conn = init_db(); board_sourcing.manual_add_company(conn, 'greenhouse', '<slug>')"
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.db.connection import init_db
from app.workers import intake, recon


def main() -> None:
    conn = init_db()
    try:
        if not intake.is_profile_complete(conn):
            print("Intake profile isn't complete yet -- finish it before running recon.")
            return
        profile = intake.get_profile(conn)
        result = recon.run_recon_batch(conn, profile)
        report = recon.pattern_report(conn)
    finally:
        conn.close()

    print(json.dumps(result, indent=2))
    print()
    print(f"Corpus progress: {result['corpus_total']}/{result['target']} "
          f"({result['remaining']} remaining before the one-time submission gate clears)")
    print(f"Companies polled directly: {result['companies_polled']} | "
          f"title-matched postings: {result['title_matched_postings']}")
    if result["search_blocked"]:
        print("\nSearch was bot-detected/blocked this run -- stopped early rather than "
              "retrying into it. Known companies were still polled normally above. "
              "Consider seeding a company directly (see this script's docstring) instead of "
              "waiting on search.")
    elif result["search_queries_run"]:
        print(f"\nDiscovery search: {result['search_queries_run']} quer{'y' if result['search_queries_run'] == 1 else 'ies'} run, "
              f"{len(result['new_companies_discovered'])} new compan{'y' if len(result['new_companies_discovered']) == 1 else 'ies'} found: "
              + ", ".join(f"{c['ats_platform']}/{c['company_slug']}" for c in result["new_companies_discovered"]))
    if result.get("excluded"):
        print(f"\nExcluded ({len(result['excluded'])}):")
        for item in result["excluded"][:20]:
            print(f"  - {item.get('employer', '?')} / {item.get('title', '?')}: {item.get('reason', '?')}")
    if report["total_inspected"]:
        print(f"\nDistinct ATS/employer domains inspected: {report['distinct_domains']}")
        print(f"Requires account creation: {report['pct_requires_account']}% | "
              f"CAPTCHA: {report['pct_requires_captcha']}% | "
              f"Assessment/declaration present: {report['pct_has_assessment_or_declaration']}%")
        if report["top_field_labels"]:
            top = ", ".join(f"{label} ({count})" for label, count in report["top_field_labels"][:10])
            print(f"Most common field labels so far: {top}")


if __name__ == "__main__":
    main()
