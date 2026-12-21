"""submit_application orchestration -- browser_automation, verification, and credentials are
all mocked at the function boundary; never launches a real browser or makes a real HTTP
request."""
import json
from unittest.mock import patch

import pytest

from app.tasks.models import new_id, now_iso
from app.tools import browser_automation
from app.workers import applications, submission, verification


def _make_approved_application(conn, application_link="https://boards.greenhouse.io/acme/jobs/1"):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, requisition_id, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'Acme', 'Engineer', 'REQ-1', ?, ?, ?, '{}', 'verified_ats')",
        (listing_id, application_link, new_id(), now_iso()),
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
    return app_id, listing_id, package_id


@pytest.fixture(autouse=True)
def _recon_gate_satisfied():
    """Every test in this file exercises submit_application's OTHER behavior, not the
    one-time recon-corpus bootstrap gate (2026-09-10) -- satisfy it by default here so
    existing scenarios don't need to know about it. test_submission_recon_gate.py tests the
    gate itself, with this satisfied-by-default patch NOT applied."""
    with patch("app.workers.submission.recon.corpus_size", return_value=submission.recon.target_count()):
        yield


_ACTIVE = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "HTTP 200", now_iso())


def _fake_outcome(submitted=True, ambiguous=False, marker="thank you for applying"):
    return browser_automation.SubmissionOutcome(
        submitted=submitted, ambiguous=ambiguous, evidence_text=f"matched {marker!r}" if submitted else "no marker matched",
        matched_marker=marker if submitted else None, screenshot_path="data/screenshots/sub.png",
        final_url="https://boards.greenhouse.io/acme/jobs/1/confirmation",
    )


def test_submit_application_requires_approved_status(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    db_conn.execute("UPDATE application_records SET status = 'prepared' WHERE id = ?", (app_id,))
    db_conn.commit()
    with pytest.raises(ValueError):
        submission.submit_application(db_conn, app_id)


def test_submit_application_happy_path_confirms(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=_fake_outcome()):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "submitted_confirmed"
    app = applications.get_application(db_conn, app_id)
    assert app["status"] == "submitted_confirmed"
    assert "thank you" in app["submitted_evidence"]


def test_changed_question_after_approval_invalidates_before_submit(db_conn):
    """Named scenario from the user's own spec section 8."""
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    # Simulate a material change: a new form_fill_record with different answers, changing
    # what build_package_dict would now produce.
    db_conn.execute(
        """
        INSERT INTO form_fill_records (
            id, application_id, listing_id, platform_domain, listing_source_confidence,
            mode, status, filled_fields, unresolved_fields, created_at
        ) VALUES (?, ?, ?, 'boards.greenhouse.io', 'verified_ats', 'supervised', 'approved', ?, '[]', ?)
        """,
        (new_id(), app_id, listing_id, json.dumps({"Email": "changed@example.com"}), now_iso()),
    )
    db_conn.commit()
    with patch("app.workers.submission.browser_automation.submit_form") as mock_submit:
        result = submission.submit_application(db_conn, app_id)
    mock_submit.assert_not_called()
    assert result["status"] == "aborted_stale_approval"
    app = applications.get_application(db_conn, app_id)
    assert app["status"] == "awaiting_approval"


def test_listing_confirmed_closed_blocks_before_browser_launch(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    closed = verification.VerificationResult(verification.STATUS_VERIFIED_CLOSED, "HTTP 404, matched 'job not found'", now_iso())
    with patch("app.workers.submission.verification.verify_listing", return_value=closed), \
         patch("app.workers.submission.browser_automation.submit_form") as mock_submit:
        result = submission.submit_application(db_conn, app_id)
    mock_submit.assert_not_called()
    assert result["status"] == "submission_failed"


def test_duplicate_submission_attempt_blocked(db_conn):
    """Named scenario: duplicate attempts for the same requisition must be blocked."""
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    db_conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at) "
        "VALUES (?, ?, ?, 'REQ-1', 'in_progress', ?)",
        (new_id(), app_id, package_id, now_iso()),
    )
    db_conn.commit()
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form") as mock_submit:
        result = submission.submit_application(db_conn, app_id)
    mock_submit.assert_not_called()
    assert result["status"] == "already_in_progress"


def test_failed_upload_blocks_submission(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", side_effect=browser_automation.UploadFailed("resume upload failed")):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "submission_failed"
    assert applications.get_application(db_conn, app_id)["status"] == "submission_failed"


def test_field_verification_failure_blocks_submission(db_conn):
    """A page-structure change since the package was built (a field went missing, or a fill
    didn't verifiably take) is discovered before any click -- fails closed, retryable, same
    treatment as an upload failure."""
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch(
             "app.workers.submission.browser_automation.submit_form",
             side_effect=browser_automation.FieldFillVerificationFailed("field 'email' not found on the page"),
         ):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "submission_failed"
    assert result["reason"] == "field_verification_failed"
    assert applications.get_application(db_conn, app_id)["status"] == "submission_failed"


def test_login_wall_during_submit_goes_to_waiting_for_user_no_click(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch(
             "app.workers.submission.browser_automation.submit_form",
             side_effect=browser_automation.LoginWallDetected("needs login", domain="boards.greenhouse.io"),
         ):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "waiting_for_user"
    assert applications.get_application(db_conn, app_id)["status"] == "waiting_for_user"


def test_captcha_during_submit_goes_to_waiting_for_user(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", side_effect=browser_automation.CaptchaDetected("captcha")):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "waiting_for_user"


def test_uncertain_submission_outcome_requires_manual_reconciliation(db_conn):
    """Named scenario: click occurred but no confirmation marker matched."""
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=_fake_outcome(submitted=False, ambiguous=True)):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "submission_outcome_unknown"
    app = applications.get_application(db_conn, app_id)
    assert app["status"] == "submission_outcome_unknown"
    # manual resolution routes remain reachable from here
    confirmed = applications.mark_submitted_confirmed(db_conn, app_id, {"matched_marker": "user confirmed manually"})
    assert confirmed["status"] == "submitted_confirmed"


def test_expired_approval_requires_reapproval_via_retry_from_failure(db_conn):
    """Named scenario: an expired/stale approval must not be silently reused."""
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", side_effect=browser_automation.BrowserAutomationFailed("unexpected error")):
        submission.submit_application(db_conn, app_id)
    assert applications.get_application(db_conn, app_id)["status"] == "submission_failed"
    retried = applications.retry_from_failure(db_conn, app_id)
    assert retried["status"] == "approved"  # same package, safe retry


def test_reconcile_interrupted_attempts_resolves_stale_to_outcome_unknown_never_retries(db_conn):
    """Named scenario: restart during an unfinished submission."""
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    stale_time = "2020-01-01T00:00:00+00:00"
    db_conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at) "
        "VALUES (?, ?, ?, 'REQ-1', 'in_progress', ?)",
        (new_id(), app_id, package_id, stale_time),
    )
    db_conn.execute("UPDATE application_records SET status = 'submitting' WHERE id = ?", (app_id,))
    db_conn.commit()
    with patch("app.workers.submission.browser_automation.submit_form") as mock_submit:
        resolved = submission.reconcile_interrupted_attempts(db_conn)
    mock_submit.assert_not_called()
    assert len(resolved) == 1
    assert resolved[0]["status"] == "submission_outcome_unknown"
    assert applications.get_application(db_conn, app_id)["status"] == "submission_outcome_unknown"


def test_reconcile_interrupted_attempts_ignores_recent_in_progress(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    db_conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at) "
        "VALUES (?, ?, ?, 'REQ-1', 'in_progress', ?)",
        (new_id(), app_id, package_id, now_iso()),
    )
    db_conn.commit()
    resolved = submission.reconcile_interrupted_attempts(db_conn, stale_after_minutes=15)
    assert resolved == []


def test_reconcile_is_idempotent_across_repeated_calls(db_conn):
    """Reading a page (which triggers reconcile as a side effect) may happen many times --
    e.g. a user refreshing the detail page repeatedly. The second and later calls must be
    pure no-ops on an already-resolved attempt: no re-transition, no error, no double
    resolution of the same row."""
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    stale_time = "2020-01-01T00:00:00+00:00"
    db_conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at) "
        "VALUES (?, ?, ?, 'REQ-1', 'in_progress', ?)",
        (new_id(), app_id, package_id, stale_time),
    )
    db_conn.execute("UPDATE application_records SET status = 'submitting' WHERE id = ?", (app_id,))
    db_conn.commit()

    first = submission.reconcile_interrupted_attempts(db_conn)
    assert len(first) == 1

    second = submission.reconcile_interrupted_attempts(db_conn)
    assert second == []  # nothing left to resolve -- not re-resolved, not an error
    assert applications.get_application(db_conn, app_id)["status"] == "submission_outcome_unknown"


def test_reconcile_releases_lock_so_a_fresh_attempt_can_proceed(db_conn):
    app_id, listing_id, package_id = _make_approved_application(db_conn)
    stale_time = "2020-01-01T00:00:00+00:00"
    db_conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at) "
        "VALUES (?, ?, ?, 'REQ-1', 'in_progress', ?)",
        (new_id(), app_id, package_id, stale_time),
    )
    db_conn.execute("UPDATE application_records SET status = 'submitting' WHERE id = ?", (app_id,))
    db_conn.commit()
    submission.reconcile_interrupted_attempts(db_conn)
    # a fresh insert for the same requisition_key must now succeed (no lingering lock)
    submission._start_attempt(db_conn, app_id, package_id, "REQ-1")
    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM submission_attempts WHERE requisition_key = 'REQ-1' AND status = 'in_progress'"
    ).fetchone()["c"]
    assert count == 1
