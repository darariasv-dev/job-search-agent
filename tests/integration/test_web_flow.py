import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.db.connection import init_db
from app.tasks.models import now_iso
from app.tools import browser_automation
from app.workers import experience_facts, verification

_ACTIVE = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "HTTP 200", now_iso())
_FAKE_DISCOVERY = {
    "submission_method_supported": 1, "required_fields_json": [], "blocked_reason": None,
    "requires_account": 0, "requires_captcha": 0, "has_assessment_or_declaration": 0,
}


def make_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    from app.web.main import app

    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _mock_requirement_discovery():
    """pipeline.run_once inspects each kept listing's real application form before
    tailoring -- mock it here so this offline suite never launches a real browser against
    the fixture's example.invalid URLs."""
    with patch("app.workers.pipeline.requirement_discovery.discover_requirements", return_value=_FAKE_DISCOVERY):
        yield


@pytest.fixture(autouse=True)
def _recon_gate_satisfied():
    """These tests exercise the submission flow itself, not the one-time recon-corpus
    bootstrap gate (2026-09-10, see app/workers/submission.py) -- satisfy it by default."""
    with patch("app.workers.submission.recon.corpus_size", return_value=100):
        yield


@pytest.fixture(autouse=True)
def _mock_pipeline_verification():
    """pipeline.run_once now re-verifies a listing immediately before tailoring
    (gap-register G8) -- mock it here so this offline suite never makes a real HTTP request
    against the fixture's example.invalid URLs during /run."""
    with patch("app.workers.pipeline.verification.verify_listing", return_value=_ACTIVE):
        yield


def test_dashboard_prompts_for_intake_when_incomplete(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    response = client.get("/")
    assert response.status_code == 200
    assert "intake profile isn&#39;t complete" in response.text or "isn't complete" in response.text.replace("&#39;", "'")


def _seed_experience_facts(tmp_path):
    """A real user is expected to also build a fact corpus (app/workers/experience_facts.py)
    backing their resume -- app/tools/fabrication_lint.py correctly refuses to auto-tailor
    without one. Seed a corpus matching these tests' resume_text so the flow tests exercise
    the realistic, fully-configured scenario."""
    conn = init_db(tmp_path / "agent.db")
    for tag, statement in [
        ("python", "Built backend services in Python for five years."),
        ("sql", "Wrote and optimized SQL queries against production databases."),
        ("rest apis", "Designed and maintained REST APIs for internal and external clients."),
        ("distributed systems", "Worked on distributed systems handling high request volume."),
        ("remote team collaboration", "Collaborated effectively with fully remote, distributed teams."),
    ]:
        fact = experience_facts.create_fact(conn, "tool", statement, tags=[tag])
        experience_facts.approve_fact(conn, fact["id"])
    conn.close()


def _find_ready_app_id(client) -> str:
    applications_page = client.get("/applications")
    app_ids = re.findall(r"/applications/([0-9a-f]{32})", applications_page.text)
    assert app_ids
    for app_id in set(app_ids):
        detail = client.get(f"/applications/{app_id}")
        assert "Tue/Thu" not in detail.text  # private note never leaks into any view
        if "Build review package" in detail.text:
            return app_id
    raise AssertionError("no application at 'prepared' status found")


def test_full_flow_intake_run_prepare_approve_submit(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)

    intake_answers = {
        "resume_text": "Experienced backend engineer skilled in python, sql, rest apis, "
        "distributed systems, and remote team collaboration.",
        "target_titles": "Backend Engineer",
        "seniority": "senior",
        "employment_type": "full-time",
        "state_of_residence": "North Carolina",
        "max_office_days_per_week": "2",
        "availability_hours": "standard business hours, flexible",
        "work_authorization": "US citizen, no sponsorship needed",
        "confidential_note": "need Tue/Thu afternoons free",
    }
    response = client.post("/intake", data=intake_answers, follow_redirects=True)
    assert response.status_code == 200
    _seed_experience_facts(tmp_path)

    response = client.post("/run", follow_redirects=True)
    assert response.status_code == 200

    listings_page = client.get("/listings")
    assert "application_ready" in listings_page.text

    app_id = _find_ready_app_id(client)

    build_resp = client.post(f"/applications/{app_id}/build-package", follow_redirects=True)
    assert build_resp.status_code == 200
    assert "Tue/Thu" not in build_resp.text
    assert "Approve this exact package" in build_resp.text

    package_id_match = re.search(r'name="package_id" value="([0-9a-f]{32})"', build_resp.text)
    assert package_id_match
    package_id = package_id_match.group(1)

    approve_resp = client.post(f"/applications/{app_id}/approve", data={"package_id": package_id}, follow_redirects=True)
    assert approve_resp.status_code == 200
    assert "Submit now" in approve_resp.text

    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch(
             "app.workers.submission.browser_automation.submit_form",
             return_value=browser_automation.SubmissionOutcome(
                 submitted=True, ambiguous=False, evidence_text="matched 'thank you for applying'",
                 matched_marker="thank you for applying", screenshot_path="", final_url="https://example.invalid/confirm",
             ),
         ):
        submit_resp = client.post(f"/applications/{app_id}/submit", follow_redirects=True)
    assert submit_resp.status_code == 200
    assert "Submitted and confirmed" in submit_resp.text


def test_approved_application_shows_recon_gate_notice_instead_of_submit_when_corpus_insufficient(tmp_path, monkeypatch):
    """Regression for the one-time recon-corpus bootstrap gate (2026-09-10): an approved
    application must show why it can't be submitted yet, not just silently do nothing."""
    client = make_client(tmp_path, monkeypatch)
    client.post(
        "/intake",
        data={
            "resume_text": "Experienced backend engineer skilled in python, sql, rest apis, "
            "distributed systems, and remote team collaboration.",
            "target_titles": "Backend Engineer",
            "seniority": "senior",
            "employment_type": "full-time",
            "state_of_residence": "North Carolina",
            "max_office_days_per_week": "2",
            "availability_hours": "standard business hours, flexible",
            "work_authorization": "US citizen, no sponsorship needed",
        },
        follow_redirects=True,
    )
    _seed_experience_facts(tmp_path)
    client.post("/run", follow_redirects=True)
    app_id = _find_ready_app_id(client)
    build_resp = client.post(f"/applications/{app_id}/build-package", follow_redirects=True)
    package_id = re.search(r'name="package_id" value="([0-9a-f]{32})"', build_resp.text).group(1)

    with patch("app.workers.submission.recon.corpus_size", return_value=3):
        approve_resp = client.post(f"/applications/{app_id}/approve", data={"package_id": package_id}, follow_redirects=True)
    assert approve_resp.status_code == 200
    assert "pre-submission pattern-recognition pass incomplete" in approve_resp.text
    assert "3 / 100" in approve_resp.text
    assert "Submit now" not in approve_resp.text


def test_needs_clarification_listing_is_not_tailored_until_explicitly_requested(tmp_path, monkeypatch):
    """Economy mode (2026-09-10): a needs_clarification listing must show no tailored resume
    and no fill option until the user explicitly requests tailoring -- proven end-to-end
    through the real web routes, not just the underlying worker function."""
    client = make_client(tmp_path, monkeypatch)
    intake_answers = {
        "resume_text": "Experienced backend engineer skilled in python, sql, rest apis, "
        "distributed systems, and remote team collaboration.",
        "target_titles": "Backend Engineer",
        "seniority": "senior",
        "employment_type": "full-time",
        "state_of_residence": "North Carolina",
        "max_office_days_per_week": "2",
        "availability_hours": "standard business hours, flexible",
        "work_authorization": "US citizen, no sponsorship needed",
    }
    client.post("/intake", data=intake_answers, follow_redirects=True)
    _seed_experience_facts(tmp_path)
    client.post("/run", follow_redirects=True)

    applications_page = client.get("/applications")
    app_ids = re.findall(r"/applications/([0-9a-f]{32})", applications_page.text)
    clarify_app_id = None
    for app_id in set(app_ids):
        detail = client.get(f"/applications/{app_id}")
        if "Generate tailored resume" in detail.text:
            clarify_app_id = app_id
            break
    assert clarify_app_id, "no needs_clarification application found"

    detail = client.get(f"/applications/{clarify_app_id}")
    assert "Fill this application" not in detail.text  # nothing to fill -- not tailored yet
    assert "Tailored resume" not in detail.text

    generate_resp = client.post(f"/applications/{clarify_app_id}/generate-tailored-resume", follow_redirects=True)
    assert generate_resp.status_code == 200
    assert "Fill this application" in generate_resp.text  # now prepared, ready to fill
    assert "Tailored resume" in generate_resp.text


def test_stuck_submitting_application_reconciles_on_page_view_without_a_pipeline_run(tmp_path, monkeypatch):
    """Regression for the submission-readiness review (2026-09-10): a process interrupted
    mid-submit used to leave an application stuck showing 'Submission in progress...'
    indefinitely, because reconcile_interrupted_attempts only ran as the first step of
    pipeline.run_once -- so viewing the stuck application (without also re-running the full,
    quota-spending daily search) never unstuck it. Both GET /applications and
    GET /applications/{id} now reconcile on their own."""
    from app.tasks.models import new_id
    from app.workers import applications, submission

    client = make_client(tmp_path, monkeypatch)
    from app.db.connection import init_db

    conn = init_db()
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, requisition_id, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'Acme', 'Engineer', 'REQ-1', 'https://boards.greenhouse.io/acme/jobs/1', ?, ?, '{}', 'verified_ats')",
        (listing_id, new_id(), now_iso()),
    )
    app_id = new_id()
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, created_at, updated_at) VALUES (?, ?, 'prepared', ?, ?)",
        (app_id, listing_id, now_iso(), now_iso()),
    )
    conn.execute(
        "INSERT INTO resume_versions (id, listing_id, version_label, content, created_at) VALUES (?, ?, 'v1', 'resume text', ?)",
        (new_id(), listing_id, now_iso()),
    )
    conn.commit()
    package_id = submission.build_and_present_package(conn, app_id)
    applications.approve(conn, app_id, package_id)
    conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at) "
        "VALUES (?, ?, ?, 'REQ-1', 'in_progress', '2020-01-01T00:00:00+00:00')",
        (new_id(), app_id, package_id),
    )
    conn.execute("UPDATE application_records SET status = 'submitting' WHERE id = ?", (app_id,))
    conn.commit()
    conn.close()

    # No POST /run anywhere in this test -- viewing the page alone must resolve the stale lock.
    detail_resp = client.get(f"/applications/{app_id}")
    assert detail_resp.status_code == 200
    assert "Outcome uncertain" in detail_resp.text

    conn = init_db()
    assert applications.get_application(conn, app_id)["status"] == "submission_outcome_unknown"
    conn.close()


def test_fresh_submitting_application_is_not_prematurely_resolved_on_page_view(tmp_path, monkeypatch):
    """Complements the regression above: reconciliation on page view must only resolve
    attempts old enough to genuinely be interrupted (AGENT_SUBMISSION_STALE_MINUTES, default
    15) -- a real submit_application call never legitimately stays in_progress that long
    (submit_form fails closed immediately on any login/attestation/wizard obstacle rather than
    blocking on human input), so this margin is safe, but the web-route wiring itself must
    still be proven to respect it and never touch a genuinely active attempt just because
    someone loaded the page."""
    from app.tasks.models import new_id
    from app.workers import applications, submission
    from app.db.connection import init_db

    client = make_client(tmp_path, monkeypatch)
    conn = init_db()
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, requisition_id, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'Acme', 'Engineer', 'REQ-1', 'https://boards.greenhouse.io/acme/jobs/1', ?, ?, '{}', 'verified_ats')",
        (listing_id, new_id(), now_iso()),
    )
    app_id = new_id()
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, created_at, updated_at) VALUES (?, ?, 'prepared', ?, ?)",
        (app_id, listing_id, now_iso(), now_iso()),
    )
    conn.execute(
        "INSERT INTO resume_versions (id, listing_id, version_label, content, created_at) VALUES (?, ?, 'v1', 'resume text', ?)",
        (new_id(), listing_id, now_iso()),
    )
    conn.commit()
    package_id = submission.build_and_present_package(conn, app_id)
    applications.approve(conn, app_id, package_id)
    conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at) "
        "VALUES (?, ?, ?, 'REQ-1', 'in_progress', ?)",
        (new_id(), app_id, package_id, now_iso()),  # started RIGHT NOW -- genuinely active
    )
    conn.execute("UPDATE application_records SET status = 'submitting' WHERE id = ?", (app_id,))
    conn.commit()
    conn.close()

    detail_resp = client.get(f"/applications/{app_id}")
    assert detail_resp.status_code == 200
    assert "Submission in progress" in detail_resp.text
    assert "Outcome uncertain" not in detail_resp.text

    conn = init_db()
    assert applications.get_application(conn, app_id)["status"] == "submitting"  # untouched
    row = conn.execute("SELECT status FROM submission_attempts WHERE application_id = ?", (app_id,)).fetchone()
    assert row["status"] == "in_progress"  # lock still held, not released early
    conn.close()


def test_cannot_approve_without_a_built_package(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    client.post(
        "/intake",
        data={
            "resume_text": "python, sql, rest apis, distributed systems, remote team collaboration",
            "target_titles": "Backend Engineer",
            "seniority": "senior",
            "employment_type": "full-time",
            "state_of_residence": "North Carolina",
            "max_office_days_per_week": "2",
            "availability_hours": "flexible",
            "work_authorization": "US citizen",
        },
    )
    client.post("/run")
    applications_page = client.get("/applications")
    app_ids = re.findall(r"/applications/([0-9a-f]{32})", applications_page.text)
    app_id = app_ids[0]

    # skip building a package, go straight to approve with a made-up package id -- must fail
    response = client.post(f"/applications/{app_id}/approve", data={"package_id": "nonexistent"})
    assert response.status_code == 500
