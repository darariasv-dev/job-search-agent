"""fill_application orchestration -- browser_automation, credentials, and the verification
pre-check are all mocked at the function boundary; never launches a real browser, touches the
real keychain, or makes a real HTTP request."""
from unittest.mock import patch

import pytest

from app.tasks.models import new_id, now_iso
from app.tools import browser_automation
from app.workers import form_filler, source_trust, verification


@pytest.fixture(autouse=True)
def _mock_verification():
    """Every test in this file exercises the fill mechanics, not the verification pre-check
    (that's tests/unit/test_verification.py plus the dedicated blocked_closed test below) --
    default every fill_application call here to a clean 'verified_active' result so the
    pre-check never makes a real HTTP request and never short-circuits these tests."""
    active = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "HTTP 200", now_iso())
    with patch("app.workers.form_filler.verification.verify_listing", return_value=active):
        yield


def _make_listing_and_application(conn, source_confidence, application_link="https://boards.greenhouse.io/acme/jobs/1"):
    listing_id = new_id()
    conn.execute(
        """
        INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, raw_json, source_confidence)
        VALUES (?, 'Acme', 'Engineer', ?, ?, ?, '{}', ?)
        """,
        (listing_id, application_link, new_id(), now_iso(), source_confidence),
    )
    app_id = new_id()
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, created_at, updated_at) VALUES (?, ?, 'prepared', ?, ?)",
        (app_id, listing_id, now_iso(), now_iso()),
    )
    conn.commit()
    return listing_id, app_id


def _fake_snapshot():
    return browser_automation.FormSnapshot(
        url="https://boards.greenhouse.io/acme/jobs/1",
        fields=[browser_automation.FormField(name="email", label="Email", field_type="email")],
        screenshot_path="data/screenshots/fake.png",
    )


def test_fill_application_requires_review_status(db_conn):
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    db_conn.execute("UPDATE application_records SET status = 'awaiting_approval' WHERE id = ?", (app_id,))
    db_conn.commit()
    with pytest.raises(ValueError):
        form_filler.fill_application(db_conn, app_id)


def test_fill_application_missing_application_raises(db_conn):
    with pytest.raises(ValueError):
        form_filler.fill_application(db_conn, "nonexistent")


def test_fill_application_verified_ats_defaults_to_supervised_before_graduation(db_conn):
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    assert result["mode"] == "supervised"
    assert result["status"] == "pending_review"


def test_fill_application_employer_unverified_always_supervised_even_after_graduation(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "0")  # graduated immediately
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_EMPLOYER_UNVERIFIED)
    with patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()) as mock_extract, \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    assert result["mode"] == "supervised"
    assert mock_extract.call_args.args[1] is False  # headless=False


def test_fill_application_login_wall_saves_blocked_record(db_conn):
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch(
        "app.workers.form_filler.browser_automation.extract_form_structure",
        side_effect=browser_automation.LoginWallDetected("needs login", domain="boards.greenhouse.io"),
    ):
        result = form_filler.fill_application(db_conn, app_id)
    assert result["status"] == "blocked_login_required"
    record = form_filler.get_form_fill_record(db_conn, result["form_fill_record_id"])
    assert record["error"] == "needs login"


def test_fill_application_captcha_saves_blocked_record(db_conn):
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch(
        "app.workers.form_filler.browser_automation.extract_form_structure",
        side_effect=browser_automation.CaptchaDetected("captcha"),
    ):
        result = form_filler.fill_application(db_conn, app_id)
    assert result["status"] == "blocked_captcha"


def test_fill_application_creates_waiting_for_user_task_when_unresolved(db_conn):
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    # mock_map_form_fields defaults an unrecognized "Email" label match to auto_filled only if
    # identity.email is set; with no identity set up, it falls to needs_user_only -> unresolved
    assert result["unresolved_count"] >= 1
    task_row = db_conn.execute(
        "SELECT * FROM tasks WHERE goal LIKE ?", (f"%{app_id}%",)
    ).fetchone()
    assert task_row is not None
    assert task_row["state"] == "waiting_for_user"


def test_approve_fill_never_touches_application_records_status(db_conn):
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    form_filler.approve_fill(db_conn, result["form_fill_record_id"])
    app_row = db_conn.execute("SELECT status FROM application_records WHERE id = ?", (app_id,)).fetchone()
    assert app_row["status"] == "prepared"  # unchanged by approve_fill


def test_approve_fill_counts_toward_graduation(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "1")
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    assert form_filler.should_run_unattended(db_conn) is False
    form_filler.approve_fill(db_conn, result["form_fill_record_id"])
    assert form_filler.should_run_unattended(db_conn) is True


def test_reject_fill_does_not_count_toward_graduation(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "1")
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    form_filler.reject_fill(db_conn, result["form_fill_record_id"])
    assert form_filler.should_run_unattended(db_conn) is False


def test_fill_application_verified_closed_skips_browser_entirely(db_conn):
    """The direct fix for the bug confirmed live 2026-09-10: a positively-confirmed-closed
    listing must never reach Playwright at all -- cheaper and faster than discovering
    staleness via a full browser launch."""
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    closed = verification.VerificationResult(verification.STATUS_VERIFIED_CLOSED, "HTTP 404, matched 'job not found'", now_iso())
    with patch("app.workers.form_filler.verification.verify_listing", return_value=closed), \
         patch("app.workers.form_filler.browser_automation.extract_form_structure") as mock_extract:
        result = form_filler.fill_application(db_conn, app_id)
    assert result["status"] == "blocked_closed"
    mock_extract.assert_not_called()
    record = form_filler.get_form_fill_record(db_conn, result["form_fill_record_id"])
    assert "job not found" in record["error"]


def test_fill_application_inaccessible_does_not_block_fill(db_conn):
    """can't-confirm is not confirmed-closed -- inaccessible must fall through to the normal
    Playwright flow, not be treated as a blocker."""
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    inaccessible = verification.VerificationResult(verification.STATUS_INACCESSIBLE, "HTTP 404, no closure marker found", now_iso())
    with patch("app.workers.form_filler.verification.verify_listing", return_value=inaccessible), \
         patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()) as mock_extract, \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    mock_extract.assert_called_once()
    assert result["status"] == "pending_review"


def test_approve_fill_invalid_transition_raises(db_conn):
    listing_id, app_id = _make_listing_and_application(db_conn, source_trust.SOURCE_VERIFIED_ATS)
    with patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=_fake_snapshot()), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=_fake_snapshot()):
        result = form_filler.fill_application(db_conn, app_id)
    form_filler.approve_fill(db_conn, result["form_fill_record_id"])
    with pytest.raises(ValueError):
        form_filler.approve_fill(db_conn, result["form_fill_record_id"])
