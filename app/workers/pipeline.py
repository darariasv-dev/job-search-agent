"""Ties the workers together into one run, per docs/architecture.md's pipeline diagram.
Real headless Claude calls (Phase 3) are used when AGENT_USE_LIVE_CLAUDE=1
(app/tools/live_mode.py); otherwise the Phase 2 deterministic mocks run, which is what the
test suite and any casual local run use by default — never spending real usage by accident.
"""
from __future__ import annotations

import sqlite3

from app.tasks.decisions import log_decision
from app.tasks.models import Message, Task, new_id, now_iso
from app.tasks.state_machine import transition
from app.tools import fabrication_lint, redaction
from app.tools.claude_headless import HeadlessCallFailed
from app.tools.live_mode import use_live_claude
from app.workers import (
    board_sourcing,
    experience_facts,
    fit,
    intake,
    requirement_discovery,
    sourcing,
    submission,
    tailoring,
    verification,
)

INTAKE_TASK_GOAL = "Collect job-search intake profile"


def _get_or_create_intake_task(conn: sqlite3.Connection) -> Task:
    row = conn.execute(
        "SELECT * FROM tasks WHERE goal = ? ORDER BY created_at DESC LIMIT 1", (INTAKE_TASK_GOAL,)
    ).fetchone()
    if row:
        return Task.from_row(row)
    task = Task(
        owner="user",
        goal=INTAKE_TASK_GOAL,
        expected_deliverable="a complete experience profile",
        acceptance_criteria=["all required intake fields answered"],
        priority=10,
    )
    task.insert(conn)
    task = transition(conn, task, "ready")
    task = transition(conn, task, "running")
    task = transition(conn, task, "waiting_for_user")
    Message(
        task_id=task.id,
        sender="coordinator",
        recipient="user",
        message_type="question",
        content="Before I can search for jobs, I need your resume and preferences. "
        "Please fill in the intake form.",
        idempotency_key=f"intake-request-{task.id}",
    ).insert(conn)
    return task


def run_once(conn: sqlite3.Connection) -> dict:
    """Runs one pipeline pass. Returns a summary dict (used by the CLI entry point and by
    tests) — never raises for expected conditions like an incomplete profile."""
    # Reconcile any submission attempt left mid-flight by a crashed/killed/timed-out previous
    # run BEFORE anything else -- including before the intake-completeness check, since a
    # stale in-progress submission lock shouldn't wait on that.
    submission.reconcile_interrupted_attempts(conn)

    if not intake.is_profile_complete(conn):
        task = _get_or_create_intake_task(conn)
        return {
            "status": "waiting_for_intake",
            "task_id": task.id,
            "missing_fields": [f["key"] for f in intake.missing_required_fields(conn)],
        }

    profile = intake.get_profile(conn)

    search_task = Task(
        owner="user",
        goal="Daily job search",
        expected_deliverable="ranked shortlist and, for strong matches, review-ready applications",
        acceptance_criteria=[
            "every listing passes the deterministic filter before any fit assessment",
            "no application-ready result hides a missing mandatory requirement",
        ],
        priority=5,
    )
    search_task.insert(conn)
    search_task = transition(conn, search_task, "ready")
    search_task = transition(conn, search_task, "running")

    log_decision(
        conn, search_task.id, "sourcing_worker",
        action="Start job search",
        evidence=f"target_titles={profile.target_titles!r}",
        expected_deliverable="ranked shortlist of eligible listings",
        idempotency_key=f"search-start-{search_task.id}",
    )

    try:
        if use_live_claude():
            # 2026-09-11 repair: the daily pipeline's live sourcing now goes through the
            # deterministic, free, well-tested Greenhouse/Lever board polling
            # (app/workers/board_sourcing.py) instead of the deprecated claude-tool-loop web
            # search (app/tools/web_sourcing.py, see its module docstring) -- that path
            # previously fed only app/workers/recon.py's read-only pattern corpus, never the
            # applications a user actually sees.
            ingest_result = board_sourcing.run_daily_sourcing(conn, profile)
        else:
            ingest_result = sourcing.ingest_listings(conn, profile, task_id=search_task.id)
    except HeadlessCallFailed as exc:
        # Unlike a single listing's fit/tailoring failure below, a sourcing failure means
        # there is nothing at all to iterate this run -- "skip this one and continue" doesn't
        # apply here the way it does per-listing.
        if exc.likely_quota_exhausted:
            transition(conn, search_task, "waiting_for_budget")
            return {"status": "stopped_quota_exhausted", "task_id": search_task.id, "error": str(exc)}
        transition(conn, search_task, "failed")
        return {"status": "stopped_sourcing_error", "task_id": search_task.id, "error": str(exc)}

    summary = {
        "status": "ran",
        "task_id": search_task.id,
        "excluded_by_filter": ingest_result["excluded"],
        "assessed": [],
        "application_ready": [],
        "needs_clarification": [],
        "excluded_after_assessment": [],
        "cache_hits": 0,
        "skipped_due_to_error": [],
        "submission_not_automatable": [],
        "listing_closed_before_tailoring": [],
    }

    if not ingest_result["kept_listing_ids"]:
        # Attach the diagnosis BEFORE the task shows completed -- replaces the silent
        # "zero results, no explanation" behavior this project shipped with before
        # 2026-09-10, which twice forced a blind retry instead of an evidence-based one.
        if use_live_claude():
            diagnosis = board_sourcing.diagnose_empty_poll(ingest_result)
        else:
            diagnosis = sourcing.diagnose_empty_search(
                ingest_result.get("search_coverage", {}), ingest_result["excluded"]
            )
        log_decision(
            conn, search_task.id, "sourcing_worker",
            action="Report empty search result",
            evidence=diagnosis,
            expected_deliverable="explanation for zero kept listings",
            idempotency_key=f"empty-search-diagnosis-{search_task.id}",
        )

    for listing_id in ingest_result["kept_listing_ids"]:
        raw = sourcing.get_listing_raw_requirements(conn, listing_id)
        try:
            assessment, was_cached = fit.assess_or_reuse(conn, profile, listing_id, raw, task_id=search_task.id)
        except HeadlessCallFailed as exc:
            if exc.likely_quota_exhausted:
                # Stop for today, per docs/budget-policy.md — do not retry into the same wall.
                transition(conn, search_task, "waiting_for_budget")
                summary["status"] = "stopped_quota_exhausted"
                return summary
            summary["skipped_due_to_error"].append({"listing_id": listing_id, "error": str(exc)})
            continue
        if was_cached:
            summary["cache_hits"] += 1
        summary["assessed"].append({"listing_id": listing_id, "bucket": assessment["bucket"]})

        if assessment["bucket"] == fit.BUCKET_EXCLUDED:
            summary["excluded_after_assessment"].append(listing_id)
            continue

        listing_row = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
        existing_app = conn.execute(
            "SELECT id FROM application_records WHERE listing_id = ?", (listing_id,)
        ).fetchone()
        if existing_app:
            continue

        # Inspect the real application route BEFORE spending usage on tailoring, per the
        # user's own instruction -- cached by listing, so a stable listing is never
        # redundantly re-inspected. Tailoring still runs even when a listing isn't
        # auto-submittable (a human can still apply manually with a good resume); this costs
        # zero extra LLM usage (a Playwright launch, not a headless-Claude call), it just
        # surfaces known blockers (login wall, CAPTCHA, unsupported interaction) sooner.
        discovery = requirement_discovery.discover_requirements(conn, listing_row)
        if not discovery["submission_method_supported"]:
            summary["submission_not_automatable"].append(
                {"listing_id": listing_id, "reason": discovery["blocked_reason"]}
            )

        # Economy mode (2026-09-10): only auto-tailor an unambiguously suitable listing
        # (BUCKET_READY). A needs_clarification listing hasn't been reviewed by the user yet
        # -- it has an open question (an unacceptable on-call requirement, an above-target
        # salary range, etc.) that could lead them to reject it outright, so a real tailoring
        # call is not spent on it automatically. It gets an application_record at
        # applications.STATUS_NEEDS_CLARIFICATION with no resume_version; tailoring happens
        # only via the user's explicit "Generate tailored resume" action
        # (tailoring.tailor_on_demand), never automatically by re-running the pipeline.
        app_id = new_id()
        if assessment["bucket"] == fit.BUCKET_READY:
            # Re-verify open status immediately before spending a tailoring call
            # (gap-register G8) -- a cheap, deterministic HTTP check, no Claude cost. A
            # listing confirmed closed since ingest is skipped entirely rather than tailored.
            verify_result = verification.verify_listing(listing_row["application_link"])
            verification.record_verification(conn, listing_id, verify_result)
            if verify_result.status == verification.STATUS_VERIFIED_CLOSED:
                summary["listing_closed_before_tailoring"].append(
                    {"listing_id": listing_id, "evidence": verify_result.evidence}
                )
                continue

            facts = experience_facts.get_approved_facts(conn)
            facts_by_id = {f["display_id"]: f for f in facts}
            try:
                if use_live_claude():
                    tailored = tailoring.llm_tailor_resume(conn, profile, listing_row, raw, facts=facts, task_id=search_task.id)
                else:
                    tailored = tailoring.mock_tailor_resume(conn, profile, listing_row, raw, facts=facts)
                fabrication_lint.lint_tailored_resume(conn, facts_by_id, tailored)
            except HeadlessCallFailed as exc:
                if exc.likely_quota_exhausted:
                    transition(conn, search_task, "waiting_for_budget")
                    summary["status"] = "stopped_quota_exhausted"
                    return summary
                summary["skipped_due_to_error"].append({"listing_id": listing_id, "error": str(exc)})
                continue
            except redaction.ConfidentialityDisclosureDetected as exc:
                # A single listing's tailored output tripping the confidentiality scanner
                # must never halt the whole run -- skip just this one, same as a per-listing
                # HeadlessCallFailed above.
                summary["skipped_due_to_error"].append({"listing_id": listing_id, "error": str(exc)})
                continue
            except fabrication_lint.FabricationDetected as exc:
                # Same treatment: a single listing failing the post-generation fabrication
                # lint must never halt the whole run.
                summary["skipped_due_to_error"].append({"listing_id": listing_id, "error": str(exc)})
                continue
            version_label = tailoring.save_resume_version(conn, listing_id, tailored.rendered_text)
            conn.execute(
                """
                INSERT INTO application_records (
                    id, listing_id, status, resume_version, next_action, created_at, updated_at
                ) VALUES (?, ?, 'prepared', ?, ?, ?, ?)
                """,
                (
                    app_id, listing_id, version_label,
                    "Awaiting your review and approval before any submission.",
                    now_iso(), now_iso(),
                ),
            )
            conn.commit()
            summary["application_ready"].append(listing_id)
        else:
            conn.execute(
                """
                INSERT INTO application_records (
                    id, listing_id, status, resume_version, next_action, created_at, updated_at
                ) VALUES (?, ?, 'needs_clarification', NULL, ?, ?, ?)
                """,
                (
                    app_id, listing_id,
                    "Review the open question(s) in the fit assessment below, then request a "
                    "tailored resume if you still want to pursue this one.",
                    now_iso(), now_iso(),
                ),
            )
            conn.commit()
            summary["needs_clarification"].append(listing_id)

    transition(conn, search_task, "review")
    transition(conn, search_task, "completed")
    return summary
