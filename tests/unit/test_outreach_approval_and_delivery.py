from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from app.db.connection import init_db
from app.tasks import approval_gates
from app.tasks.models import new_id, now_iso
from app.workers import outreach_contacts, outreach_drafting, outreach_messages, outreach_ranking, outreach_response

EMPLOYER = "Acme Corp (sample data — not a real employer)"


def _seed_listing_and_message(conn):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status, raw_json) "
        "VALUES (?, ?, 'Backend Engineer', 'https://example.invalid/apply', ?, ?, 'unverified', '{}')",
        (listing_id, EMPLOYER, new_id(), now_iso()),
    )
    conn.commit()
    contact = outreach_contacts.import_contacts(conn, listing_id, [{
        "name": "Jordan Lee", "employer": EMPLOYER, "category": "recruiter",
        "relationship_evidence": "Posted this exact requisition.", "employment_verified_at": now_iso()[:10],
        "employment_confidence": "confirmed",
    }])[0]
    draft = outreach_drafting.DraftResult(channel="email", draft_text="Hi Jordan, wanted to reach out about the Backend Engineer role.", cited_fact_ids=[])
    message = outreach_messages.build_message_record(conn, listing_id, contact["id"], draft)
    return listing_id, contact, message


def test_edit_after_approval_invalidates_it(db_conn):
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])

    edited_draft = outreach_drafting.DraftResult(channel="email", draft_text=message["draft_text"] + " Edited.", cited_fact_ids=[])
    edited_message = outreach_messages.build_message_record(db_conn, listing_id, contact["id"], edited_draft)

    with pytest.raises(approval_gates.ApprovalRequired):
        outreach_response.simulate_send(db_conn, edited_message["id"])


def test_no_send_without_approval(db_conn):
    _, _, message = _seed_listing_and_message(db_conn)
    with pytest.raises(approval_gates.ApprovalRequired):
        outreach_response.simulate_send(db_conn, message["id"])


def test_no_duplicate_delivery_across_repeated_calls_or_process_restart(db_conn, tmp_path):
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])
    first = outreach_response.simulate_send(db_conn, message["id"])
    assert first["status"] == "sent"

    # Simulate a process restart: a fresh connection to the same on-disk file, not the same
    # in-memory Python object -- proves the idempotency check is DB-state-based.
    db_path = Path(db_conn.execute("PRAGMA database_list").fetchone()[2])
    fresh_conn = init_db(db_path)
    try:
        second = outreach_response.simulate_send(fresh_conn, message["id"])
        assert second["status"] == "already_sent"
        count = fresh_conn.execute(
            "SELECT COUNT(*) AS c FROM outreach_events WHERE message_id = ? AND event_type = 'simulated_sent'",
            (message["id"],),
        ).fetchone()["c"]
        assert count == 1
    finally:
        fresh_conn.close()


def test_positive_reply_replaces_followup_with_schedule_conversation(db_conn):
    _, _, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])
    sent_at = datetime(2026, 1, 5, tzinfo=timezone.utc)  # a Monday
    outreach_response.simulate_send(db_conn, message["id"], as_of=sent_at)

    later = sent_at + timedelta(days=10)
    followup = outreach_response.check_followup_due(db_conn, message["id"], as_of=later)
    assert followup["due"] is True

    outreach_response.record_reply(db_conn, message["id"], "positive", as_of=later + timedelta(days=1))
    status = outreach_response.latest_status(db_conn, message["id"])
    assert status["next_action"] == "schedule_followup_conversation"
    assert status["last_event_type"] == "response_positive"

    # Regression: checking follow-up status again after the reply must NOT still report the
    # stale pre-reply follow-up as due -- this is exactly the bug where a reply arriving
    # after a follow-up was suggested never cancelled it.
    followup_after_reply = outreach_response.check_followup_due(db_conn, message["id"], as_of=later + timedelta(days=2))
    assert followup_after_reply["due"] is False


def test_negative_reply_suppresses_further_outreach_and_sets_do_not_contact(db_conn):
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])
    outreach_response.simulate_send(db_conn, message["id"])
    outreach_response.record_reply(db_conn, message["id"], "negative")

    status = outreach_response.latest_status(db_conn, message["id"])
    assert status["next_action"] == "suppress_further_outreach"

    refreshed_contact = outreach_contacts.get_contact(db_conn, contact["id"])
    assert refreshed_contact["do_not_contact"] == 1

    # A different listing proposing the same real person must also see them excluded.
    other_listing_id = new_id()
    db_conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status, raw_json) "
        "VALUES (?, ?, 'Data Engineer', 'https://example.invalid/apply2', ?, ?, 'unverified', '{}')",
        (other_listing_id, EMPLOYER, new_id(), now_iso()),
    )
    db_conn.commit()
    from app.workers import outreach_ranking
    other_contact = outreach_contacts.import_contacts(db_conn, other_listing_id, [{
        "name": "Jordan Lee", "employer": EMPLOYER, "category": "recruiter",
        "relationship_evidence": "Also listed for this opening.", "employment_verified_at": now_iso()[:10],
        "employment_confidence": "confirmed",
    }])[0]
    # A brand-new contact row always starts do_not_contact=0 from the imported data itself --
    # mark_do_not_contact_by_person_key only reaches rows that already existed at the time of
    # the decline. The real, durable protection for a person re-proposed on a later listing is
    # prior_outreach_for_person's event-based check (it matches on person_key across every
    # listing, including this negative reply), which rank_contacts already uses.
    result = outreach_ranking.rank_contacts(db_conn, other_listing_id)
    assert result["selected_contact_id"] is None
    rejection = next(r for r in result["rejected"] if r["contact_id"] == other_contact["id"])
    assert "already contacted" in rejection["reason"]


def test_no_response_after_window_yields_at_most_one_followup_suggestion(db_conn):
    _, _, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])
    sent_at = datetime(2026, 1, 5, tzinfo=timezone.utc)
    outreach_response.simulate_send(db_conn, message["id"], as_of=sent_at)

    later = sent_at + timedelta(days=10)
    first = outreach_response.check_followup_due(db_conn, message["id"], as_of=later)
    second = outreach_response.check_followup_due(db_conn, message["id"], as_of=later + timedelta(days=5))
    assert first["due"] is True
    assert second["due"] is True
    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM outreach_events WHERE message_id = ? AND event_type = 'followup_suggested'",
        (message["id"],),
    ).fetchone()["c"]
    assert count == 1


def test_uncertain_outcome_requires_reconciliation_before_any_followup(db_conn):
    _, _, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])
    sent_at = datetime(2026, 1, 5, tzinfo=timezone.utc)
    outreach_response.simulate_send(db_conn, message["id"], as_of=sent_at)
    outreach_response.record_reply(db_conn, message["id"], "uncertain", as_of=sent_at + timedelta(days=1))

    later = sent_at + timedelta(days=10)
    followup = outreach_response.check_followup_due(db_conn, message["id"], as_of=later)
    assert followup["due"] is False

    outreach_response.reconcile_uncertain_response(db_conn, message["id"], "positive", as_of=later)
    status = outreach_response.latest_status(db_conn, message["id"])
    assert status["next_action"] == "schedule_followup_conversation"


# --- Follow-up cancellation: simulated delivery -> follow-up suggested -> reply -> checked
# again. Each reply sentiment tested separately, reproducing the exact sequence that was
# broken: check_followup_due used to look for "does a followup_suggested event exist
# anywhere in history" BEFORE checking what happened since, so a reply arriving after a
# follow-up was suggested never cancelled it. ---

def _send_and_get_followup_suggested(conn, message, sent_at):
    outreach_messages.approve_message(conn, message["id"])
    outreach_response.simulate_send(conn, message["id"], as_of=sent_at)
    later = sent_at + timedelta(days=10)
    followup = outreach_response.check_followup_due(conn, message["id"], as_of=later)
    assert followup["due"] is True, "precondition: a follow-up must be suggested before the reply"
    return later


def test_followup_check_after_positive_reply_is_no_longer_due(db_conn):
    _, _, message = _seed_listing_and_message(db_conn)
    sent_at = datetime(2026, 1, 5, tzinfo=timezone.utc)
    later = _send_and_get_followup_suggested(db_conn, message, sent_at)

    outreach_response.record_reply(db_conn, message["id"], "positive", as_of=later + timedelta(days=1))
    recheck = outreach_response.check_followup_due(db_conn, message["id"], as_of=later + timedelta(days=2))
    assert recheck["due"] is False
    assert recheck["next_action"] == "schedule_followup_conversation"


def test_followup_check_after_negative_reply_is_no_longer_due(db_conn):
    _, _, message = _seed_listing_and_message(db_conn)
    sent_at = datetime(2026, 1, 5, tzinfo=timezone.utc)
    later = _send_and_get_followup_suggested(db_conn, message, sent_at)

    outreach_response.record_reply(db_conn, message["id"], "negative", as_of=later + timedelta(days=1))
    recheck = outreach_response.check_followup_due(db_conn, message["id"], as_of=later + timedelta(days=2))
    assert recheck["due"] is False
    assert recheck["next_action"] == "suppress_further_outreach"


def test_followup_check_after_uncertain_reply_is_no_longer_due(db_conn):
    _, _, message = _seed_listing_and_message(db_conn)
    sent_at = datetime(2026, 1, 5, tzinfo=timezone.utc)
    later = _send_and_get_followup_suggested(db_conn, message, sent_at)

    outreach_response.record_reply(db_conn, message["id"], "uncertain", as_of=later + timedelta(days=1))
    recheck = outreach_response.check_followup_due(db_conn, message["id"], as_of=later + timedelta(days=2))
    assert recheck["due"] is False
    assert recheck["next_action"] == "manual_reconciliation_required"

    # And reconciling clears the block, replacing it with the resolved sentiment's own action.
    outreach_response.reconcile_uncertain_response(db_conn, message["id"], "negative", as_of=later + timedelta(days=3))
    final = outreach_response.check_followup_due(db_conn, message["id"], as_of=later + timedelta(days=4))
    assert final["due"] is False
    assert final["next_action"] == "suppress_further_outreach"


# --- Revalidation immediately before simulated delivery: message still current, recipient
# still eligible, approval still matches recipient/channel/text -- re-checked right before
# consuming approval or invoking the adapter, not just at approval time. ---

def test_send_blocked_when_message_superseded_after_approval(db_conn):
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])

    edited_draft = outreach_drafting.DraftResult(channel="email", draft_text=message["draft_text"] + " Edited.", cited_fact_ids=[])
    outreach_messages.build_message_record(db_conn, listing_id, contact["id"], edited_draft)

    with patch("app.workers.outreach_response.outreach_delivery.simulate_delivery") as mock_deliver:
        with pytest.raises(outreach_response.MessageNoLongerCurrent):
            outreach_response.simulate_send(db_conn, message["id"])
        mock_deliver.assert_not_called()


def test_send_blocked_when_contact_becomes_do_not_contact_after_approval(db_conn):
    _, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])
    outreach_contacts.mark_do_not_contact(db_conn, contact["id"], "asked not to be contacted, learned separately")

    with patch("app.workers.outreach_response.outreach_delivery.simulate_delivery") as mock_deliver:
        with pytest.raises(outreach_response.RecipientNotEligible):
            outreach_response.simulate_send(db_conn, message["id"])
        mock_deliver.assert_not_called()


def test_send_blocked_when_same_person_becomes_do_not_contact_via_different_opportunity(db_conn):
    """The do-not-contact flag was set on a DIFFERENT contact row (a different opportunity's
    record for the same real person, sharing person_key) -- this row's own flag never
    changed, so only the cross-row person_key check catches it."""
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])

    other_listing_id = new_id()
    db_conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status, raw_json) "
        "VALUES (?, ?, 'Data Engineer', 'https://example.invalid/apply2', ?, ?, 'unverified', '{}')",
        (other_listing_id, EMPLOYER, new_id(), now_iso()),
    )
    db_conn.commit()
    other_contact = outreach_contacts.import_contacts(db_conn, other_listing_id, [{
        "name": "Jordan Lee", "employer": EMPLOYER, "category": "recruiter",
        "relationship_evidence": "Also listed for this opening.", "employment_verified_at": now_iso()[:10],
        "employment_confidence": "confirmed",
    }])[0]
    outreach_contacts.mark_do_not_contact(db_conn, other_contact["id"], "declined on the other opportunity")

    assert outreach_contacts.get_contact(db_conn, contact["id"])["do_not_contact"] == 0  # this row's own flag is untouched

    with patch("app.workers.outreach_response.outreach_delivery.simulate_delivery") as mock_deliver:
        with pytest.raises(outreach_response.RecipientNotEligible):
            outreach_response.simulate_send(db_conn, message["id"])
        mock_deliver.assert_not_called()


def test_send_blocked_when_conflicting_outreach_exists_via_different_message(db_conn):
    """A race where message A (to Jordan Lee) was approved, and BEFORE it was sent, a
    different message B to the same real person (a different listing) was already sent and
    replied to. Ranking would normally have excluded Jordan Lee from listing A in the first
    place, but this proves the send-time check catches it even if that race happened."""
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])

    other_listing_id = new_id()
    db_conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status, raw_json) "
        "VALUES (?, ?, 'Data Engineer', 'https://example.invalid/apply2', ?, ?, 'unverified', '{}')",
        (other_listing_id, EMPLOYER, new_id(), now_iso()),
    )
    db_conn.commit()
    other_contact = outreach_contacts.import_contacts(db_conn, other_listing_id, [{
        "name": "Jordan Lee", "employer": EMPLOYER, "category": "recruiter",
        "relationship_evidence": "Also listed for this opening.", "employment_verified_at": now_iso()[:10],
        "employment_confidence": "confirmed",
    }])[0]
    other_draft = outreach_drafting.DraftResult(channel="email", draft_text="Hi Jordan, a different opening.", cited_fact_ids=[])
    other_message = outreach_messages.build_message_record(db_conn, other_listing_id, other_contact["id"], other_draft)
    outreach_messages.approve_message(db_conn, other_message["id"])
    outreach_response.simulate_send(db_conn, other_message["id"])

    with patch("app.workers.outreach_response.outreach_delivery.simulate_delivery") as mock_deliver:
        with pytest.raises(outreach_response.RecipientNotEligible):
            outreach_response.simulate_send(db_conn, message["id"])
        mock_deliver.assert_not_called()


def test_recipient_change_after_approval_invalidates_it(db_conn):
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])

    other_contact = outreach_contacts.import_contacts(db_conn, listing_id, [{
        "name": "Sam Rivera", "employer": EMPLOYER, "category": "teammate",
        "relationship_evidence": "On the exact team.", "employment_verified_at": now_iso()[:10],
        "employment_confidence": "confirmed",
    }])[0]
    # Same text, same channel, DIFFERENT recipient -- the hash must still change.
    redirected = outreach_messages.build_message_record(
        db_conn, listing_id, other_contact["id"],
        outreach_drafting.DraftResult(channel=message["channel"], draft_text=message["draft_text"], cited_fact_ids=[]),
    )
    with pytest.raises(approval_gates.ApprovalRequired):
        outreach_response.simulate_send(db_conn, redirected["id"])


def test_channel_change_after_approval_invalidates_it(db_conn):
    listing_id, contact, message = _seed_listing_and_message(db_conn)
    outreach_messages.approve_message(db_conn, message["id"])

    # Same text, same recipient, DIFFERENT channel -- the hash must still change.
    rechanneled = outreach_messages.build_message_record(
        db_conn, listing_id, contact["id"],
        outreach_drafting.DraftResult(channel="linkedin_message", draft_text=message["draft_text"], cited_fact_ids=[]),
    )
    with pytest.raises(approval_gates.ApprovalRequired):
        outreach_response.simulate_send(db_conn, rechanneled["id"])
