import pytest

from app.tasks.approval_gates import APPROVAL_GATED_ACTIONS, ApprovalRequired, enforce_gate, record_approval, requires_approval


def test_submission_and_disclosure_actions_are_gated():
    assert requires_approval("submit_application") is True
    assert requires_approval("disclose_confidential_information") is True
    assert requires_approval("communicate_or_negotiate_compensation") is True


def test_search_and_draft_actions_are_not_gated():
    assert requires_approval("search_listings") is False
    assert requires_approval("draft_resume_tailoring") is False


def test_enforce_gate_raises_without_approval(db_conn):
    with pytest.raises(ApprovalRequired):
        enforce_gate(db_conn, "send_message_to_recruiter_or_employer", scope_type="application", scope_id="app-1")


def test_enforce_gate_succeeds_with_matching_approval(db_conn):
    record_approval(db_conn, "send_message_to_recruiter_or_employer", scope_type="application", scope_id="app-1", content_hash="abc")
    approval_id = enforce_gate(db_conn, "send_message_to_recruiter_or_employer", scope_type="application", scope_id="app-1", content_hash="abc")
    assert approval_id


def test_enforce_gate_rejects_stale_content_hash(db_conn):
    record_approval(db_conn, "communicate_or_negotiate_compensation", scope_type="application", scope_id="app-1", content_hash="old-hash")
    with pytest.raises(ApprovalRequired):
        enforce_gate(db_conn, "communicate_or_negotiate_compensation", scope_type="application", scope_id="app-1", content_hash="new-hash")


def test_enforce_gate_is_one_shot(db_conn):
    record_approval(db_conn, "book_interview_or_commit_availability", scope_type="application", scope_id="app-1")
    enforce_gate(db_conn, "book_interview_or_commit_availability", scope_type="application", scope_id="app-1")
    with pytest.raises(ApprovalRequired):
        enforce_gate(db_conn, "book_interview_or_commit_availability", scope_type="application", scope_id="app-1")


def test_enforce_gate_rejects_ungated_action(db_conn):
    with pytest.raises(ValueError):
        enforce_gate(db_conn, "search_listings", scope_type="global")


def test_record_approval_rejects_ungated_action(db_conn):
    with pytest.raises(ValueError):
        record_approval(db_conn, "search_listings", scope_type="global")


def test_enforce_gate_scoped_by_scope_id(db_conn):
    """An approval for one application must never cover a different one."""
    record_approval(db_conn, "pay_fee_or_purchase_service", scope_type="application", scope_id="app-1")
    with pytest.raises(ApprovalRequired):
        enforce_gate(db_conn, "pay_fee_or_purchase_service", scope_type="application", scope_id="app-2")


@pytest.mark.parametrize("action", sorted(APPROVAL_GATED_ACTIONS))
def test_enforce_gate_works_uniformly_for_every_gated_action(db_conn, action):
    """Proves the primitive works for all 9 gates, even the 8 with no consuming worker yet."""
    with pytest.raises(ApprovalRequired):
        enforce_gate(db_conn, action, scope_type="global")
    record_approval(db_conn, action, scope_type="global")
    enforce_gate(db_conn, action, scope_type="global")
    with pytest.raises(ApprovalRequired):
        enforce_gate(db_conn, action, scope_type="global")
