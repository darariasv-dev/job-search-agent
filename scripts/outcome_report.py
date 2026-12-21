"""CLI entry point: `python scripts/outcome_report.py`.

Rejection-pattern and calibration report (2026-09-28, idea ported from career-ops's
analyze-patterns/calibrate). Joins the user's recorded post-submission outcomes
(app.pipeline.funnel.OUTCOME_STATES, set only via `jobs outcome`) with each listing's stored
assessment (status, score, provider) and repost flag, and prints advance rates per group.

Advisory only: zero model calls, zero network, and it never edits policy/scoring_policy --
a threshold change stays a deliberate, versioned policy decision. Below MIN_OUTCOMES it says
so instead of printing rates that would look more meaningful than they are.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.pipeline import funnel, search_cache

MIN_OUTCOMES = 10
# An outcome "advanced" if the employer moved the application past the first screen.
ADVANCED = {"interview", "offer", "rejected_after_interview"}
SCORE_BANDS = ((0.8, "0.80+"), (0.6, "0.60-0.79"), (0.45, "0.45-0.59"), (0.0, "<0.45"))


def _score_band(score: Optional[float]) -> str:
    if score is None:
        return "no score"
    for floor, label in SCORE_BANDS:
        if score >= floor:
            return label
    return "<0.45"


def _latest_assessment_by_listing(cache_conn) -> dict[tuple[str, str], dict]:
    search_cache._ensure_assessment_table(cache_conn)
    rows = cache_conn.execute("SELECT canonical_url, assessed_at, result_json FROM assessment_results ORDER BY assessed_at").fetchall()
    import json

    latest: dict[tuple[str, str], dict] = {}
    for row in rows:
        result = json.loads(row["result_json"])
        if not (result.get("employer") and result.get("title")):
            continue
        key = (result["employer"], result["title"])
        scored = result.get("score") is not None and result.get("status") != "not_assessed"
        # Later rows overwrite earlier -- except an unscored row (e.g. a re-check after the
        # posting closed) never replaces a scored one.
        if scored or key not in latest or latest[key].get("score") is None:
            latest[key] = result
    return latest


def build_report(funnel_conn, cache_conn) -> dict:
    assessments = _latest_assessment_by_listing(cache_conn)
    rows = []
    for any_latest in funnel.all_latest_states(funnel_conn):
        key = (any_latest["employer"], any_latest["title"])
        transitions = funnel.get_transitions(funnel_conn, *key)
        # The latest OUTCOME, not the latest transition: a later repost_suspect / re-check
        # row for the same employer+title must not hide a recorded result.
        outcomes = [t for t in transitions if t["to_state"] in funnel.OUTCOME_STATES]
        if not outcomes:
            continue
        latest = outcomes[-1]
        history = {t["to_state"] for t in transitions}
        a = assessments.get(key) or {}
        rows.append({
            "employer": key[0], "title": key[1], "outcome": latest["to_state"],
            "advanced": latest["to_state"] in ADVANCED,
            "assess_status": a.get("status") or "unknown",
            "score_band": _score_band(a.get("score")),
            "provider": latest.get("provider") or "unknown",
            "repost_flagged": "repost_suspect" in history,
        })

    def rates(field: str) -> dict:
        groups: dict = {}
        for r in rows:
            g = groups.setdefault(r[field], {"n": 0, "advanced": 0})
            g["n"] += 1
            g["advanced"] += int(r["advanced"])
        return groups

    return {
        "n": len(rows),
        "sufficient": len(rows) >= MIN_OUTCOMES,
        "rows": rows,
        "by_outcome": rates("outcome"),
        "by_assess_status": rates("assess_status"),
        "by_score_band": rates("score_band"),
        "by_provider": rates("provider"),
        "by_repost_flag": rates("repost_flagged"),
    }


def print_report(report: dict) -> None:
    print(f"Recorded outcomes: {report['n']}")
    if not report["sufficient"]:
        print(f"Insufficient data for patterns: {report['n']} of the {MIN_OUTCOMES} outcomes needed. "
              f"Record each result with `jobs outcome <link> <state>`.")
    for row in report["rows"]:
        print(f"  {row['outcome']:<26} {row['employer']} | {row['title']}  (assessed {row['assess_status']}, {row['score_band']})")
    if not report["sufficient"]:
        return
    for title, key in (("Assess status", "by_assess_status"), ("Score band", "by_score_band"),
                       ("ATS provider", "by_provider"), ("Repost-flagged", "by_repost_flag")):
        print(f"\n{title}: advanced past screen / total")
        for group, g in sorted(report[key].items(), key=lambda kv: str(kv[0])):
            print(f"  {str(group):<20} {g['advanced']}/{g['n']}  ({g['advanced'] / g['n']:.0%})")
    print("\nAdvisory only -- nothing here changes the scoring policy.")


def main() -> None:
    print_report(build_report(funnel.get_connection(), search_cache.get_connection()))


if __name__ == "__main__":
    main()
