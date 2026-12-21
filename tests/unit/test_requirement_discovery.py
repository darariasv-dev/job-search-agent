"""Never launches a real browser or makes a real HTTP request -- browser_automation.extract_
form_structure and job_boards.fetch_greenhouse_job_questions are mocked at the function
boundary in every test here."""
from unittest.mock import patch

import pytest

from app.tasks.models import new_id, now_iso
from app.tools import browser_automation
from app.workers import requirement_discovery


@pytest.fixture(autouse=True)
def _no_greenhouse_api_by_default():
    """Every fixture listing here uses a boards.greenhouse.io URL (matching real ATS shape),
    which would otherwise make requirement_discovery try the real Greenhouse questions API --
    a genuine offline-discipline violation caught live 2026-09-11 (these tests ran in 1.1s
    instead of ~0.1s, a real network round-trip). Default to 'API unavailable, fall back to
    Playwright' so every existing Playwright-path test stays offline; the dedicated Greenhouse-
    API tests below override this."""
    with patch("app.workers.requirement_discovery.job_boards.fetch_greenhouse_job_questions", return_value=None):
        yield


def _make_listing(conn, application_link="https://boards.greenhouse.io/acme/jobs/1", content_hash="hash1"):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'Acme', 'Engineer', ?, ?, ?, '{}', 'verified_ats')",
        (listing_id, application_link, content_hash, now_iso()),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())


def _fake_snapshot():
    return browser_automation.FormSnapshot(
        url="https://boards.greenhouse.io/acme/jobs/1",
        fields=[
            browser_automation.FormField(name="email", label="Email", field_type="email"),
            browser_automation.FormField(name="resume", label="Resume", field_type="file"),
        ],
        screenshot_path="data/screenshots/discovery.png",
    )


def test_discover_requirements_stores_and_returns_fields(db_conn):
    listing = _make_listing(db_conn)
    with patch("app.workers.requirement_discovery.browser_automation.extract_form_structure", return_value=_fake_snapshot()):
        result = requirement_discovery.discover_requirements(db_conn, listing)
    assert result["submission_method_supported"] == 1
    assert len(result["required_fields_json"]) == 2


def test_discover_requirements_reuses_cache_on_unchanged_listing(db_conn):
    listing = _make_listing(db_conn)
    with patch(
        "app.workers.requirement_discovery.browser_automation.extract_form_structure", return_value=_fake_snapshot()
    ) as mock_extract:
        requirement_discovery.discover_requirements(db_conn, listing)
        requirement_discovery.discover_requirements(db_conn, listing)
    mock_extract.assert_called_once()


def test_discover_requirements_reinspects_on_changed_content_hash(db_conn):
    listing = _make_listing(db_conn, content_hash="hash1")
    with patch(
        "app.workers.requirement_discovery.browser_automation.extract_form_structure", return_value=_fake_snapshot()
    ) as mock_extract:
        requirement_discovery.discover_requirements(db_conn, listing)
        listing["content_hash"] = "hash2"
        requirement_discovery.discover_requirements(db_conn, listing)
    assert mock_extract.call_count == 2


def test_discover_requirements_login_wall_sets_blocked_reason_no_crash(db_conn):
    listing = _make_listing(db_conn)
    with patch(
        "app.workers.requirement_discovery.browser_automation.extract_form_structure",
        side_effect=browser_automation.LoginWallDetected("needs login", domain="boards.greenhouse.io"),
    ):
        result = requirement_discovery.discover_requirements(db_conn, listing)
    assert result["submission_method_supported"] == 0
    assert result["requires_account"] == 1
    assert "login" in result["blocked_reason"]


def test_discover_requirements_captcha_sets_blocked_reason(db_conn):
    listing = _make_listing(db_conn)
    with patch(
        "app.workers.requirement_discovery.browser_automation.extract_form_structure",
        side_effect=browser_automation.CaptchaDetected("captcha present"),
    ):
        result = requirement_discovery.discover_requirements(db_conn, listing)
    assert result["submission_method_supported"] == 0
    assert result["requires_captcha"] == 1


def test_discover_requirements_detects_declaration_keyword(db_conn):
    listing = _make_listing(db_conn)
    snapshot = browser_automation.FormSnapshot(
        url="x",
        fields=[browser_automation.FormField(name="cert", label="I certify this is accurate", field_type="checkbox")],
        screenshot_path="",
    )
    with patch("app.workers.requirement_discovery.browser_automation.extract_form_structure", return_value=snapshot):
        result = requirement_discovery.discover_requirements(db_conn, listing)
    assert result["has_assessment_or_declaration"] == 1


# --- Greenhouse public-API path (2026-09-11): avoids the CAPTCHA-protected page entirely ---

def test_discover_requirements_prefers_greenhouse_api_never_launches_browser(db_conn):
    listing = _make_listing(db_conn, application_link="https://job-boards.greenhouse.io/botworks/jobs/123")
    raw_fields = [
        {"name": "first_name", "label": "First Name", "field_type": "text", "required": True},
        {"name": "resume", "label": "Resume/CV", "field_type": "file", "required": True},
    ]
    with patch("app.workers.requirement_discovery.job_boards.fetch_greenhouse_job_questions", return_value=raw_fields), \
         patch("app.workers.requirement_discovery.browser_automation.extract_form_structure") as mock_extract:
        result = requirement_discovery.discover_requirements(db_conn, listing)
    mock_extract.assert_not_called()  # never touched the CAPTCHA-protected page
    assert result["submission_method_supported"] == 1
    assert len(result["required_fields_json"]) == 2
    assert result["requires_captcha"] == 0


def test_discover_requirements_falls_back_to_playwright_when_greenhouse_api_unavailable(db_conn):
    listing = _make_listing(db_conn, application_link="https://job-boards.greenhouse.io/botworks/jobs/123")
    with patch("app.workers.requirement_discovery.job_boards.fetch_greenhouse_job_questions", return_value=None), \
         patch("app.workers.requirement_discovery.browser_automation.extract_form_structure", return_value=_fake_snapshot()) as mock_extract:
        result = requirement_discovery.discover_requirements(db_conn, listing)
    mock_extract.assert_called_once()
    assert result["submission_method_supported"] == 1


def test_discover_requirements_greenhouse_api_detects_declaration_keyword(db_conn):
    listing = _make_listing(db_conn, application_link="https://job-boards.greenhouse.io/botworks/jobs/123")
    raw_fields = [{"name": "cert", "label": "I certify this is accurate", "field_type": "text", "required": True}]
    with patch("app.workers.requirement_discovery.job_boards.fetch_greenhouse_job_questions", return_value=raw_fields):
        result = requirement_discovery.discover_requirements(db_conn, listing)
    assert result["has_assessment_or_declaration"] == 1


def test_discover_requirements_non_greenhouse_url_never_calls_greenhouse_api(db_conn):
    listing = _make_listing(db_conn, application_link="https://jobs.lever.co/acme/456")
    with patch("app.workers.requirement_discovery.job_boards.fetch_greenhouse_job_questions") as mock_gh_api, \
         patch("app.workers.requirement_discovery.browser_automation.extract_form_structure", return_value=_fake_snapshot()):
        requirement_discovery.discover_requirements(db_conn, listing)
    mock_gh_api.assert_not_called()
