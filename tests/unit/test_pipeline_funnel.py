"""Section C3: "stages write timestamped state transitions to the
tracking export; follow-up surfaced at 10 business days, never sent." One test per behavior,
plus supporting round-trip/ordering tests."""
from datetime import datetime, timedelta, timezone

from app.pipeline import funnel


def make_conn(tmp_path):
    return funnel.get_connection(tmp_path / "funnel.db")


def test_stages_write_timestamped_state_transitions(tmp_path):
    """The core C3 requirement: a stage records a transition with employer/title/state/a real
    timestamp, and it's retrievable afterward -- this is what "writes to the tracking export"
    means at the storage layer."""
    conn = make_conn(tmp_path)
    funnel.record_transition(conn, "Acme", "AI PM", to_state="screened", provider="greenhouse", board_token="acme")
    funnel.record_transition(conn, "Acme", "AI PM", from_state="screened", to_state="fetched")
    transitions = funnel.get_transitions(conn, "Acme", "AI PM")
    assert len(transitions) == 2
    assert transitions[0]["to_state"] == "screened"
    assert transitions[1]["to_state"] == "fetched"
    assert transitions[1]["from_state"] == "screened"
    assert all(t["transitioned_at"] for t in transitions)


def test_transitions_ordered_oldest_first_regardless_of_insert_order(tmp_path):
    conn = make_conn(tmp_path)
    funnel.record_transition(conn, "Acme", "AI PM", to_state="drafted", transitioned_at="2026-09-03T00:00:00+00:00")
    funnel.record_transition(conn, "Acme", "AI PM", to_state="screened", transitioned_at="2026-09-01T00:00:00+00:00")
    funnel.record_transition(conn, "Acme", "AI PM", to_state="fetched", transitioned_at="2026-09-02T00:00:00+00:00")
    transitions = funnel.get_transitions(conn, "Acme", "AI PM")
    assert [t["to_state"] for t in transitions] == ["screened", "fetched", "drafted"]


def test_latest_state_returns_the_most_recent_transition(tmp_path):
    conn = make_conn(tmp_path)
    funnel.record_transition(conn, "Acme", "AI PM", to_state="screened", transitioned_at="2026-09-01T00:00:00+00:00")
    funnel.record_transition(conn, "Acme", "AI PM", to_state="submitted", transitioned_at="2026-09-05T00:00:00+00:00")
    latest = funnel.latest_state(conn, "Acme", "AI PM")
    assert latest["to_state"] == "submitted"


def test_all_latest_states_one_row_per_listing(tmp_path):
    conn = make_conn(tmp_path)
    funnel.record_transition(conn, "Acme", "AI PM", to_state="screened", transitioned_at="2026-09-01T00:00:00+00:00")
    funnel.record_transition(conn, "Acme", "AI PM", to_state="fetched", transitioned_at="2026-09-02T00:00:00+00:00")
    funnel.record_transition(conn, "Beta", "Solutions Engineer", to_state="screened", transitioned_at="2026-09-01T00:00:00+00:00")
    latest_rows = funnel.all_latest_states(conn)
    assert len(latest_rows) == 2
    by_employer = {r["employer"]: r["to_state"] for r in latest_rows}
    assert by_employer["Acme"] == "fetched"
    assert by_employer["Beta"] == "screened"


def test_followup_surfaced_at_10_business_days(tmp_path):
    """Friday 2026-09-04 + 10 business days = Friday 2026-09-18 (2 full weekends skipped).
    Before that point, not due; at or after, due."""
    conn = make_conn(tmp_path)
    submitted_at = "2026-09-04T00:00:00+00:00"  # a Friday
    funnel.record_transition(conn, "Acme", "AI PM", to_state="submitted", transitioned_at=submitted_at)

    just_under = datetime(2026, 9, 17, tzinfo=timezone.utc)  # 9 business days later
    just_at = datetime(2026, 9, 18, tzinfo=timezone.utc)  # exactly 10 business days later

    assert funnel.is_followup_due(conn, "Acme", "AI PM", as_of=just_under) is False
    assert funnel.is_followup_due(conn, "Acme", "AI PM", as_of=just_at) is True


def test_followup_not_due_once_a_later_transition_has_happened(tmp_path):
    """If the listing has already moved past "submitted" (a reply, a rejection, an interview
    scheduled), no follow-up is due regardless of elapsed time -- it's no longer waiting."""
    conn = make_conn(tmp_path)
    funnel.record_transition(conn, "Acme", "AI PM", to_state="submitted", transitioned_at="2026-08-01T00:00:00+00:00")
    funnel.record_transition(conn, "Acme", "AI PM", to_state="interview_scheduled", transitioned_at="2026-08-05T00:00:00+00:00")
    far_future = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert funnel.is_followup_due(conn, "Acme", "AI PM", as_of=far_future) is False


def test_followup_is_surfaced_never_sent(tmp_path):
    """Structural guarantee: is_followup_due is a pure query with no side effects -- calling
    it never adds a transition, never touches any messaging/email module, and the module
    itself defines no send-style function at all."""
    conn = make_conn(tmp_path)
    funnel.record_transition(conn, "Acme", "AI PM", to_state="submitted", transitioned_at="2026-01-01T00:00:00+00:00")
    before = funnel.get_transitions(conn, "Acme", "AI PM")

    result = funnel.is_followup_due(conn, "Acme", "AI PM", as_of=datetime(2026, 6, 1, tzinfo=timezone.utc))

    after = funnel.get_transitions(conn, "Acme", "AI PM")
    assert isinstance(result, bool)
    assert before == after  # no new transition was written just from checking
    assert not any(name.startswith("send") or "message" in name.lower() or "email" in name.lower() for name in dir(funnel))


def test_business_days_between_skips_weekends():
    start = datetime(2026, 9, 4, tzinfo=timezone.utc)  # Friday
    end = datetime(2026, 9, 7, tzinfo=timezone.utc)  # following Monday
    # Sat 9/5 and Sun 9/6 don't count -> only Monday 9/7 counts as 1 business day
    assert funnel.business_days_between(start, end) == 1


# --- Post-submission outcomes (career-ops port, 2026-09-28) ---

import sqlite3 as _sqlite3

import pytest as _pytest


def test_record_outcome_appends_after_the_latest_state_with_a_note(tmp_path):
    conn = funnel.get_connection(tmp_path / "f.db")
    funnel.record_transition(conn, "Acme", "PM", to_state="submitted", provider="ashby", board_token="acme")
    funnel.record_outcome(conn, "Acme", "PM", "interview", note="phone screen 10/2")
    latest = funnel.latest_state(conn, "Acme", "PM")
    assert (latest["from_state"], latest["to_state"], latest["provider"], latest["note"]) == ("submitted", "interview", "ashby", "phone screen 10/2")


def test_record_outcome_rejects_an_unknown_state(tmp_path):
    conn = funnel.get_connection(tmp_path / "f.db")
    with _pytest.raises(ValueError):
        funnel.record_outcome(conn, "Acme", "PM", "hired_probably")


def test_get_connection_adds_the_note_column_to_an_existing_db(tmp_path):
    path = tmp_path / "old.db"
    old = _sqlite3.connect(path)
    old.execute("CREATE TABLE funnel_transitions (id TEXT PRIMARY KEY, employer TEXT NOT NULL, title TEXT NOT NULL, "
                "provider TEXT, board_token TEXT, from_state TEXT, to_state TEXT NOT NULL, transitioned_at TEXT NOT NULL)")
    old.commit()
    old.close()
    conn = funnel.get_connection(path)
    assert "note" in {r[1] for r in conn.execute("PRAGMA table_info(funnel_transitions)")}


def test_followup_still_due_after_a_later_repost_or_recheck_row(tmp_path):
    conn = funnel.get_connection(tmp_path / "f.db")
    funnel.record_transition(conn, "Acme", "PM", to_state="submitted", transitioned_at="2026-09-01T00:00:00+00:00")
    funnel.record_transition(conn, "Acme", "PM", to_state="repost_suspect", transitioned_at="2026-09-20T00:00:00+00:00")
    as_of = datetime(2026, 9, 28, tzinfo=timezone.utc)
    assert funnel.is_followup_due(conn, "Acme", "PM", as_of=as_of)
    assert [r["to_state"] for r in funnel.awaiting_reply(conn)] == ["submitted"]
    funnel.record_outcome(conn, "Acme", "PM", "screen_rejected")
    assert not funnel.is_followup_due(conn, "Acme", "PM", as_of=as_of)
    assert funnel.awaiting_reply(conn) == []
