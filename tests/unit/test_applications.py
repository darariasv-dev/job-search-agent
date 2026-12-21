import pytest

from app.tasks import approval_gates
from app.tasks.models import new_id, now_iso
from app.workers import applications


def _approve_withdraw(conn, app_id):
    approval_gates.record_approval(conn, "delete_or_withdraw_application", scope_type="application", scope_id=app_id)


def make_application(conn, status="prepared"):
    listing_id = "listing-1"
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status) "
        "VALUES (?, 'E', 'T', 'http://x', 'hash1', datetime('now'), 'unverified')",
        (listing_id,),
    )
    app_id = "app-1"
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, created_at, updated_at) "
        "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
        (app_id, listing_id, status),
    )
    conn.commit()
    return app_id, listing_id


def make_package(conn, app_id, listing_id, package_hash="hash-abc"):
    package_id = new_id()
    conn.execute(
        """
        INSERT INTO application_packages (
            id, application_id, listing_id, package_hash, destination_url, built_at
        ) VALUES (?, ?, ?, ?, 'http://x', ?)
        """,
        (package_id, app_id, listing_id, package_hash, now_iso()),
    )
    conn.commit()
    return package_id


def test_mark_prepared_after_tailoring_moves_needs_clarification_to_prepared(db_conn):
    app_id, _ = make_application(db_conn, status="needs_clarification")
    result = applications.mark_prepared_after_tailoring(db_conn, app_id, "v1")
    assert result["status"] == "prepared"
    assert result["resume_version"] == "v1"


def test_mark_prepared_after_tailoring_invalid_from_other_statuses(db_conn):
    app_id, _ = make_application(db_conn, status="prepared")
    with pytest.raises(applications.InvalidApplicationTransition):
        applications.mark_prepared_after_tailoring(db_conn, app_id, "v1")


def test_needs_clarification_can_be_withdrawn_directly(db_conn):
    app_id, _ = make_application(db_conn, status="needs_clarification")
    _approve_withdraw(db_conn, app_id)
    result = applications.reject(db_conn, app_id)
    assert result["status"] == "withdrawn"


def test_cannot_approve_without_a_matching_built_package(db_conn):
    app_id, listing_id = make_application(db_conn, status="awaiting_approval")
    with pytest.raises(applications.PackageApprovalMismatch):
        applications.approve(db_conn, app_id, "nonexistent-package")


def test_approve_requires_exact_latest_package_id(db_conn):
    app_id, listing_id = make_application(db_conn, status="awaiting_approval")
    old_package = make_package(db_conn, app_id, listing_id, package_hash="old-hash")
    new_package = make_package(db_conn, app_id, listing_id, package_hash="new-hash")
    with pytest.raises(applications.PackageApprovalMismatch):
        applications.approve(db_conn, app_id, old_package)
    result = applications.approve(db_conn, app_id, new_package)
    assert result["status"] == "approved"
    assert result["approved_package_id"] == new_package
    assert result["approved_package_hash"] == "new-hash"


def test_full_flow_prepared_to_submitted_confirmed(db_conn):
    app_id, listing_id = make_application(db_conn, status="prepared")
    package_id = make_package(db_conn, app_id, listing_id)
    applications.mark_awaiting_approval(db_conn, app_id, package_id)
    approved = applications.approve(db_conn, app_id, package_id)
    assert approved["status"] == "approved"
    submitting = applications.begin_submission(db_conn, app_id)
    assert submitting["status"] == "submitting"
    confirmed = applications.mark_submitted_confirmed(db_conn, app_id, {"matched_marker": "thank you"})
    assert confirmed["status"] == "submitted_confirmed"
    assert confirmed["submitted_at"] is not None
    assert "thank you" in confirmed["submitted_evidence"]


def test_submitted_confirmed_is_terminal(db_conn):
    app_id, listing_id = make_application(db_conn, status="submitting")
    applications.mark_submitted_confirmed(db_conn, app_id, {"matched_marker": "x"})
    with pytest.raises(applications.InvalidApplicationTransition):
        applications.begin_submission(db_conn, app_id)


def test_submission_outcome_unknown_never_auto_resolves(db_conn):
    app_id, listing_id = make_application(db_conn, status="submitting")
    result = applications.mark_submission_outcome_unknown(db_conn, app_id, "no confirmation marker matched")
    assert result["status"] == "submission_outcome_unknown"
    # only manual resolution routes are valid from here, never a direct re-submit
    with pytest.raises(applications.InvalidApplicationTransition):
        applications.begin_submission(db_conn, app_id)


def test_waiting_for_user_means_no_click_occurred(db_conn):
    app_id, listing_id = make_application(db_conn, status="submitting")
    result = applications.mark_waiting_for_user(db_conn, app_id, "login required")
    assert result["status"] == "waiting_for_user"
    assert "login required" in result["next_action"]


def test_invalidate_approval_sends_back_to_awaiting_approval(db_conn):
    app_id, listing_id = make_application(db_conn, status="approved")
    result = applications.invalidate_approval(db_conn, app_id, "package content changed since approval")
    assert result["status"] == "awaiting_approval"


def test_retry_from_failure_reapproves_when_hash_unchanged(db_conn):
    app_id, listing_id = make_application(db_conn, status="submission_failed")
    package_id = make_package(db_conn, app_id, listing_id, package_hash="same-hash")
    db_conn.execute(
        "UPDATE application_records SET approved_package_hash = ? WHERE id = ?", ("same-hash", app_id)
    )
    db_conn.commit()
    result = applications.retry_from_failure(db_conn, app_id)
    assert result["status"] == "approved"


def test_retry_from_failure_requires_rebuild_when_hash_changed(db_conn):
    app_id, listing_id = make_application(db_conn, status="submission_failed")
    make_package(db_conn, app_id, listing_id, package_hash="new-hash")
    db_conn.execute(
        "UPDATE application_records SET approved_package_hash = ? WHERE id = ?", ("old-hash", app_id)
    )
    db_conn.commit()
    result = applications.retry_from_failure(db_conn, app_id)
    assert result["status"] == "prepared"


def test_reject_withdraws_from_awaiting_approval(db_conn):
    app_id, listing_id = make_application(db_conn, status="awaiting_approval")
    _approve_withdraw(db_conn, app_id)
    result = applications.reject(db_conn, app_id)
    assert result["status"] == "withdrawn"


def test_withdrawn_is_terminal(db_conn):
    app_id, listing_id = make_application(db_conn, status="withdrawn")
    _approve_withdraw(db_conn, app_id)
    with pytest.raises(applications.InvalidApplicationTransition):
        applications.reject(db_conn, app_id)


def test_reject_without_prior_approval_raises(db_conn):
    app_id, listing_id = make_application(db_conn, status="prepared")
    with pytest.raises(approval_gates.ApprovalRequired):
        applications.reject(db_conn, app_id)
