"""Local-only FastAPI app: dashboard, intake form, listings, application review/approval.

Binds to 127.0.0.1 only (see docs/runbook.md) — enforced by how uvicorn is invoked, not
by this module, so this module stays testable without a real network binding.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.accounting.ledger import calls_today_count, usage_summary
from app.db.connection import init_db
from app.tasks import approval_gates
from app.tasks.models import list_tasks
from app.workers import (
    applications,
    credentials as credentials_worker,
    form_filler,
    intake,
    profile_builder,
    recon,
    submission,
    tailoring,
    verification,
)
from app.workers.pipeline import run_once

IDENTITY_FIELDS = [
    ("legal_first_name", "Legal first name"),
    ("legal_last_name", "Legal last name"),
    ("preferred_name", "Preferred name"),
    ("email", "Email"),
    ("phone", "Phone"),
    ("address_line1", "Address line 1"),
    ("address_line2", "Address line 2"),
    ("city", "City"),
    ("state", "State"),
    ("postal_code", "Postal code"),
    ("country", "Country"),
    ("linkedin_url", "LinkedIn URL"),
    ("portfolio_url", "Portfolio URL"),
    ("github_url", "GitHub URL"),
    ("other_url", "Other URL"),
    ("work_authorized_us", "Authorized to work in the US? (1/0)"),
    ("requires_sponsorship", "Requires sponsorship? (1/0)"),
    ("desired_salary_amount", "Pre-approved desired salary (exact figure; leave blank to always ask you)"),
    ("earliest_start_date", "Earliest start date"),
    ("relocation_willing", "Willing to relocate? (1/0)"),
    ("notice_period_days", "Notice period (days)"),
]

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="agent-system")

from fastapi.staticfiles import StaticFiles  # noqa: E402

from app.web import feed as _feed  # noqa: E402
from app.web import filters as _filters  # noqa: E402
from app.web import jobs as _jobs  # noqa: E402
from app.web import profile as _profile  # noqa: E402
from app.web import settings as _settings  # noqa: E402

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.include_router(_feed.router)
app.include_router(_filters.router)
app.include_router(_jobs.router)
app.include_router(_profile.router)
app.include_router(_settings.router)


@app.get("/")
def dashboard(request: Request):
    conn = init_db()
    try:
        tasks = list_tasks(conn)
        pending_questions = [t for t in tasks if t.state == "waiting_for_user"]
        calls_today = calls_today_count(conn)
        usage_last_7_days = usage_summary(conn, since_days=7)
        profile_complete = intake.is_profile_complete(conn)
        app_rows = conn.execute(
            "SELECT status, COUNT(*) AS c FROM application_records GROUP BY status"
        ).fetchall()
        app_counts = {row["status"]: row["c"] for row in app_rows}
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "tasks": tasks,
            "pending_questions": pending_questions,
            "calls_today": calls_today,
            "usage_last_7_days": usage_last_7_days,
            "profile_complete": profile_complete,
            "app_counts": app_counts,
        },
    )


@app.post("/run")
def run_pipeline():
    conn = init_db()
    try:
        run_once(conn)
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


@app.get("/intake")
def intake_form(request: Request):
    conn = init_db()
    try:
        missing = intake.missing_required_fields(conn)
        all_fields = intake.INTAKE_FIELDS
        profile = intake.get_profile(conn)
        current_values = {k: getattr(profile, k, None) for k in profile.__dataclass_fields__}
        current_values["confidential_note"] = intake.get_private_note(conn)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "intake.html",
        {"fields": all_fields, "missing_keys": {f["key"] for f in missing}, "values": current_values},
    )


@app.post("/intake")
async def intake_submit(request: Request):
    form = await request.form()
    answers = {k: v for k, v in form.items()}
    conn = init_db()
    try:
        intake.save_answers(conn, answers)
    finally:
        conn.close()
    return RedirectResponse("/intake", status_code=303)


@app.get("/listings")
def listings_view(request: Request):
    conn = init_db()
    try:
        rows = conn.execute("SELECT * FROM listings ORDER BY created_at DESC").fetchall()
        listings = []
        for row in rows:
            assessment_row = conn.execute(
                "SELECT bucket FROM fit_assessments WHERE listing_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            listings.append({
                **dict(row),
                "bucket": assessment_row["bucket"] if assessment_row else None,
                # Gap-register G8: a listing that's stayed "open" well past the discovery-time
                # max-age cutover is worth a visible flag, not an automatic exclusion -- pure,
                # computed at display time, no extra query or stored column needed.
                "freshness": verification.classify_freshness(row["posted_at"]),
            })
    finally:
        conn.close()
    return templates.TemplateResponse(request, "listings.html", {"listings": listings})


@app.get("/applications")
def applications_view(request: Request):
    conn = init_db()
    try:
        # Cheap, no-Claude-call, idempotent: resolves any submission attempt an interrupted
        # process left mid-flight, so an application isn't stuck showing "submitting" forever
        # just because the user hasn't re-run the full daily search since the interruption.
        submission.reconcile_interrupted_attempts(conn)
        rows = conn.execute(
            """
            SELECT ar.*, l.employer, l.title
            FROM application_records ar
            JOIN listings l ON l.id = ar.listing_id
            ORDER BY ar.created_at DESC
            """
        ).fetchall()
        apps = [dict(r) for r in rows]
    finally:
        conn.close()
    return templates.TemplateResponse(request, "applications.html", {"apps": apps})


@app.get("/applications/{app_id}")
def application_detail(request: Request, app_id: str):
    conn = init_db()
    try:
        # Same reconciliation as the /applications list route -- viewing a single stuck
        # application must not require a full pipeline run to unstick it.
        submission.reconcile_interrupted_attempts(conn)
        app_row = applications.get_application(conn, app_id)
        listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (app_row["listing_id"],)).fetchone())
        assessment_row = conn.execute(
            "SELECT * FROM fit_assessments WHERE listing_id = ? ORDER BY created_at DESC LIMIT 1",
            (listing["id"],),
        ).fetchone()
        assessment = dict(assessment_row) if assessment_row else None
        if assessment:
            for key in (
                "mandatory_requirements",
                "preferred_requirements",
                "experience_fit",
                "work_arrangement_fit",
                "schedule_fit",
                "compensation_fit",
                "open_questions",
            ):
                assessment[key] = json.loads(assessment[key])
        resume_row = conn.execute(
            "SELECT * FROM resume_versions WHERE listing_id = ? ORDER BY created_at DESC LIMIT 1",
            (listing["id"],),
        ).fetchone()
        form_fill = form_filler.get_latest_form_fill_record(conn, app_id)
        package = submission.get_latest_package(conn, app_id)
        recon_gate = None
        if app_row["status"] == applications.STATUS_APPROVED and not submission.any_submission_ever_confirmed(conn):
            corpus = recon.corpus_size(conn)
            target = recon.target_count()
            if corpus < target:
                recon_gate = {"corpus": corpus, "target": target}
    finally:
        conn.close()
    raw = json.loads(listing["raw_json"]) if listing.get("raw_json") else {}
    source_domain = urlparse(listing["application_link"]).netloc or None
    return templates.TemplateResponse(
        request,
        "application_detail.html",
        {
            "app": app_row,
            "listing": listing,
            "assessment": assessment,
            "resume": dict(resume_row) if resume_row else None,
            "source_domain": source_domain,
            "source_note": raw.get("source_note"),
            "form_fill": form_fill,
            "package": package,
            "recon_gate": recon_gate,
        },
    )


@app.post("/applications/{app_id}/generate-tailored-resume")
def application_generate_tailored_resume(app_id: str):
    """Economy mode (2026-09-10): the explicit user action that spends a real tailoring call
    on a needs_clarification listing -- see tailoring.tailor_on_demand's docstring. Never
    triggered automatically by /run."""
    conn = init_db()
    try:
        tailoring.tailor_on_demand(conn, app_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/build-package")
def application_build_package(app_id: str):
    conn = init_db()
    try:
        submission.build_and_present_package(conn, app_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/submit")
def application_submit(app_id: str):
    conn = init_db()
    try:
        submission.submit_application(conn, app_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/mark-submitted-confirmed")
def application_mark_submitted_confirmed(app_id: str):
    conn = init_db()
    try:
        applications.mark_submitted_confirmed(conn, app_id, {"matched_marker": None, "source": "user_confirmed_manually"})
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/mark-submission-failed")
def application_mark_submission_failed(app_id: str):
    conn = init_db()
    try:
        applications.mark_submission_failed(conn, app_id, "user confirmed this did not go through")
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/retry-submission")
def application_retry_submission(app_id: str):
    conn = init_db()
    try:
        applications.retry_from_failure(conn, app_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/verify")
def application_verify(app_id: str):
    conn = init_db()
    try:
        app_row = applications.get_application(conn, app_id)
        listing = conn.execute("SELECT id, application_link FROM listings WHERE id = ?", (app_row["listing_id"],)).fetchone()
        result = verification.verify_listing(listing["application_link"])
        verification.record_verification(conn, listing["id"], result)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/fill")
def application_fill(app_id: str):
    conn = init_db()
    try:
        form_filler.fill_application(conn, app_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/fill/{record_id}/approve")
def application_fill_approve(app_id: str, record_id: str):
    conn = init_db()
    try:
        form_filler.approve_fill(conn, record_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/fill/{record_id}/reject")
def application_fill_reject(app_id: str, record_id: str):
    conn = init_db()
    try:
        form_filler.reject_fill(conn, record_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.get("/applications/{app_id}/fill/{record_id}/screenshot")
def application_fill_screenshot(app_id: str, record_id: str):
    conn = init_db()
    try:
        record = form_filler.get_form_fill_record(conn, record_id)
    finally:
        conn.close()
    if record is None or record["application_id"] != app_id or not record["screenshot_path"]:
        return RedirectResponse(f"/applications/{app_id}", status_code=303)
    return FileResponse(record["screenshot_path"])


@app.post("/applications/{app_id}/approve")
async def application_approve(request: Request, app_id: str):
    form = await request.form()
    package_id = form.get("package_id", "")
    conn = init_db()
    try:
        applications.approve(conn, app_id, package_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.post("/applications/{app_id}/reject")
def application_reject(app_id: str):
    conn = init_db()
    try:
        # This route call IS the user's real, in-the-moment click -- record the approval and
        # consume it in the same request, unlike submission's separate review-then-approve
        # step (there's no intermediate review package for a withdrawal to bind to).
        approval_gates.record_approval(conn, "delete_or_withdraw_application", scope_type="application", scope_id=app_id)
        applications.reject(conn, app_id)
    finally:
        conn.close()
    return RedirectResponse(f"/applications/{app_id}", status_code=303)


@app.get("/profile-builder")
def profile_builder_view(request: Request):
    conn = init_db()
    try:
        identity = profile_builder.get_identity(conn)
        missing = set(profile_builder.missing_identity_fields(conn))
        work_history = profile_builder.list_work_history(conn)
        education_history = profile_builder.list_education_history(conn)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "profile_builder.html",
        {
            "identity": identity,
            "missing": missing,
            "identity_fields": IDENTITY_FIELDS,
            "work_history": work_history,
            "education_history": education_history,
        },
    )


@app.post("/profile-builder/identity")
async def profile_builder_identity_submit(request: Request):
    form = await request.form()
    answers = {k: v for k, v in form.items()}
    conn = init_db()
    try:
        profile_builder.save_identity(conn, answers)
    finally:
        conn.close()
    return RedirectResponse("/profile-builder", status_code=303)


@app.post("/profile-builder/extract-draft")
def profile_builder_extract():
    conn = init_db()
    try:
        profile_builder.build_or_reuse_draft(conn)
    finally:
        conn.close()
    return RedirectResponse("/profile-builder", status_code=303)


@app.post("/profile-builder/work/{entry_id}/confirm")
def profile_builder_confirm_work(entry_id: str):
    conn = init_db()
    try:
        profile_builder.confirm_work_entry(conn, entry_id)
    finally:
        conn.close()
    return RedirectResponse("/profile-builder", status_code=303)


@app.post("/profile-builder/education/{entry_id}/confirm")
def profile_builder_confirm_education(entry_id: str):
    conn = init_db()
    try:
        profile_builder.confirm_education_entry(conn, entry_id)
    finally:
        conn.close()
    return RedirectResponse("/profile-builder", status_code=303)


@app.get("/credentials")
def credentials_view(request: Request):
    conn = init_db()
    try:
        linked = credentials_worker.list_credentials(conn)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "credentials.html", {"credentials": linked})


@app.post("/credentials")
async def credentials_submit(request: Request):
    form = await request.form()
    platform_domain = form.get("platform_domain", "").strip()
    username = form.get("username", "").strip()
    password = form.get("password", "")
    conn = init_db()
    try:
        if platform_domain and username and password:
            credentials_worker.link_account(conn, platform_domain, username, username, password)
    finally:
        conn.close()
    return RedirectResponse("/credentials", status_code=303)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
