"""submission.py's one-time recon-corpus bootstrap gate (2026-09-10): before the FIRST
application ever reaches submitted_confirmed, submit_application must refuse to proceed
unless the recon pattern corpus (app/workers/recon.py) has reached the target size. After the
first submitted_confirmed application, the gate must never block again. All browser_automation
and verification calls are mocked; never launches a real browser."""
from unittest.mock import patch

from app.tasks.models import new_id, now_iso
from app.tools import browser_automation
from app.workers import applications, submission, verification

_ACTIVE = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "HTTP 200", now_iso())


def _make_approved_application(conn, requisition_key="REQ-1"):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, requisition_id, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'Acme', 'Engineer', ?, 'https://boards.greenhouse.io/acme/jobs/1', ?, ?, '{}', 'verified_ats')",
        (listing_id, requisition_key, new_id(), now_iso()),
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
    return app_id


def _fake_outcome():
    return browser_automation.SubmissionOutcome(
        submitted=True, ambiguous=False, evidence_text="matched 'thank you for applying'",
        matched_marker="thank you for applying", screenshot_path="", final_url="https://boards.greenhouse.io/acme/jobs/1/confirmation",
    )


def test_submit_blocked_when_corpus_below_target(db_conn):
    app_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.recon.corpus_size", return_value=0):
        result = submission.submit_application(db_conn, app_id)
    # 2026-09-13 policy (docs/submission_policy.md): blocked because THIS employer has no
    # approved supervised fill AND the corpus (secondary signal) is below target.
    assert result["status"] == "first_fill_not_supervised"
    assert result["employer"] == "Acme" and result["employer_supervised_fills"] == 0
    assert result["corpus_size"] == 0 and result["required_corpus"] == 100
    # Nothing was built, verified, locked, or attempted -- status untouched.
    assert applications.get_application(db_conn, app_id)["status"] == "approved"


def test_submit_blocked_reports_actual_corpus_size(db_conn):
    app_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.recon.corpus_size", return_value=42):
        result = submission.submit_application(db_conn, app_id)
    assert result["corpus_size"] == 42
    assert result["required_corpus"] == 100


def test_submit_proceeds_when_corpus_meets_target(db_conn):
    app_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.recon.corpus_size", return_value=100), \
         patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=_fake_outcome()):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "submitted_confirmed"


def test_gate_respects_custom_target_via_env(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_RECON_TARGET_COUNT", "5")
    app_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.recon.corpus_size", return_value=5), \
         patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=_fake_outcome()):
        result = submission.submit_application(db_conn, app_id)
    assert result["status"] == "submitted_confirmed"


def test_gate_never_blocks_again_after_first_confirmed_submission(db_conn):
    """The core one-time-ness guarantee: once ANY application has reached
    submitted_confirmed, a second application must be allowed through even with an empty
    recon corpus -- no separate flag/table, derived purely from existing submission history."""
    first_app_id = _make_approved_application(db_conn, requisition_key="REQ-1")
    with patch("app.workers.submission.recon.corpus_size", return_value=100), \
         patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=_fake_outcome()):
        first_result = submission.submit_application(db_conn, first_app_id)
    assert first_result["status"] == "submitted_confirmed"

    second_app_id = _make_approved_application(db_conn, requisition_key="REQ-2")
    with patch("app.workers.submission.recon.corpus_size", return_value=0), \
         patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=_fake_outcome()):
        second_result = submission.submit_application(db_conn, second_app_id)
    assert second_result["status"] == "submitted_confirmed"  # not blocked, despite corpus_size == 0


def test_any_submission_ever_confirmed_false_when_none_exist(db_conn):
    assert submission.any_submission_ever_confirmed(db_conn) is False


def test_any_submission_ever_confirmed_true_after_one(db_conn):
    app_id = _make_approved_application(db_conn)
    with patch("app.workers.submission.recon.corpus_size", return_value=100), \
         patch("app.workers.submission.verification.verify_listing", return_value=_ACTIVE), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=_fake_outcome()):
        submission.submit_application(db_conn, app_id)
    assert submission.any_submission_ever_confirmed(db_conn) is True
