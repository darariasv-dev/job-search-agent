"""End-to-end through TestClient, mirroring test_web_flow.py's style. browser_automation
calls are monkeypatched at the function boundary -- never launches a real browser."""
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


def _complete_intake(client):
    return client.post(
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
            "confidential_note": "need Tue/Thu afternoons free",
        },
        follow_redirects=True,
    )


def _seed_experience_facts(tmp_path):
    """A real user is expected to also build a fact corpus (app/workers/experience_facts.py)
    backing their resume -- app/tools/fabrication_lint.py correctly refuses to auto-tailor
    without one. Seed a corpus matching _complete_intake's resume_text so these end-to-end
    flow tests exercise the realistic, fully-configured scenario."""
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


def _find_prepared_app_id(client) -> str:
    applications_page = client.get("/applications")
    app_ids = re.findall(r"/applications/([0-9a-f]{32})", applications_page.text)
    assert app_ids
    for app_id in set(app_ids):
        detail = client.get(f"/applications/{app_id}")
        if "Fill this application" in detail.text:
            return app_id
    raise AssertionError("no application at 'prepared' status found")


def _fake_snapshot():
    return browser_automation.FormSnapshot(
        url="https://boards.greenhouse.io/acme/jobs/1",
        fields=[
            browser_automation.FormField(name="email", label="Email", field_type="email"),
            browser_automation.FormField(name="desired_salary", label="Desired Salary", field_type="text"),
            browser_automation.FormField(name="veteran_status", label="Veteran Status", field_type="text"),
        ],
        screenshot_path="",  # empty on purpose -- avoids writing a real file during the test
    )


def test_fill_build_package_approve_submit_full_flow(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _complete_intake(client)
    _seed_experience_facts(tmp_path)
    client.post(
        "/profile-builder/identity",
        data={"legal_first_name": "Ada", "legal_last_name": "Example", "email": "d@example.com", "phone": "555-1234"},
        follow_redirects=True,
    )
    client.post("/run", follow_redirects=True)

    app_id = _find_prepared_app_id(client)

    with patch("app.workers.form_filler.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        fill_resp = client.post(f"/applications/{app_id}/fill", follow_redirects=True)
    assert fill_resp.status_code == 200
    assert "Form fill" in fill_resp.text
    assert "supervised" in fill_resp.text
    assert "Email" in fill_resp.text  # filled field shown
    assert "Desired Salary" in fill_resp.text  # unresolved field shown
    assert "Approve this fill" in fill_resp.text
    assert "Tue/Thu" not in fill_resp.text  # private note never leaks into any view

    record_match = re.search(r"/applications/[0-9a-f]{32}/fill/([0-9a-f]{32})/approve", fill_resp.text)
    assert record_match
    record_id = record_match.group(1)

    approve_fill_resp = client.post(f"/applications/{app_id}/fill/{record_id}/approve", follow_redirects=True)
    assert approve_fill_resp.status_code == 200
    assert "approved" in approve_fill_resp.text

    # Build the review package -- pulls in the just-approved fill's answers.
    build_resp = client.post(f"/applications/{app_id}/build-package", follow_redirects=True)
    assert build_resp.status_code == 200
    assert "Approve this exact package" in build_resp.text
    assert "Tue/Thu" not in build_resp.text
    package_id = re.search(r'name="package_id" value="([0-9a-f]{32})"', build_resp.text).group(1)

    approve_resp = client.post(f"/applications/{app_id}/approve", data={"package_id": package_id}, follow_redirects=True)
    assert approve_resp.status_code == 200
    assert "Submit now" in approve_resp.text

    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch(
             "app.workers.submission.browser_automation.submit_form",
             return_value=browser_automation.SubmissionOutcome(
                 submitted=True, ambiguous=False, evidence_text="matched 'thank you for applying'",
                 matched_marker="thank you for applying", screenshot_path="", final_url="https://boards.greenhouse.io/confirm",
             ),
         ):
        submit_resp = client.post(f"/applications/{app_id}/submit", follow_redirects=True)
    assert submit_resp.status_code == 200
    assert "Submitted and confirmed" in submit_resp.text


def test_fill_login_wall_shows_blocked_status(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _complete_intake(client)
    _seed_experience_facts(tmp_path)
    client.post("/run", follow_redirects=True)
    app_id = _find_prepared_app_id(client)

    with patch("app.workers.form_filler.verification.verify_listing", return_value=_ACTIVE), \
         patch(
        "app.workers.form_filler.browser_automation.extract_form_structure",
        side_effect=browser_automation.LoginWallDetected("needs login", domain="boards.greenhouse.io"),
    ):
        fill_resp = client.post(f"/applications/{app_id}/fill", follow_redirects=True)
    assert fill_resp.status_code == 200
    assert "blocked_login_required" in fill_resp.text
    assert "handle this part yourself" in fill_resp.text


def test_submission_outcome_unknown_offers_manual_resolution(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _complete_intake(client)
    _seed_experience_facts(tmp_path)
    client.post("/run", follow_redirects=True)
    app_id = _find_prepared_app_id(client)

    build_resp = client.post(f"/applications/{app_id}/build-package", follow_redirects=True)
    package_id = re.search(r'name="package_id" value="([0-9a-f]{32})"', build_resp.text).group(1)
    client.post(f"/applications/{app_id}/approve", data={"package_id": package_id}, follow_redirects=True)

    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch(
             "app.workers.submission.browser_automation.submit_form",
             return_value=browser_automation.SubmissionOutcome(
                 submitted=False, ambiguous=True, evidence_text="no marker matched",
                 matched_marker=None, screenshot_path="", final_url="https://boards.greenhouse.io/apply",
             ),
         ):
        submit_resp = client.post(f"/applications/{app_id}/submit", follow_redirects=True)
    assert "Outcome uncertain" in submit_resp.text
    assert "mark submitted" in submit_resp.text.lower()

    confirmed_resp = client.post(f"/applications/{app_id}/mark-submitted-confirmed", follow_redirects=True)
    assert "Submitted and confirmed" in confirmed_resp.text
