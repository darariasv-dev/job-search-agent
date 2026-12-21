"""Proves the pipeline's budget-exhaustion policy end to end at the pipeline level, mocking
only the headless-call boundary — never a real subprocess, and (2026-09-11) never a real
network call either: since pipeline.run_once now sources live listings via
app/workers/board_sourcing.py's deterministic Greenhouse/Lever polling rather than the
deprecated claude-tool-loop web search, these tests mock board_sourcing.run_daily_sourcing
directly rather than app.workers.sourcing.live_search_listings (which the pipeline no longer
calls in live mode) -- patching the old boundary would silently fall through to a REAL,
un-mocked DuckDuckGo search and real time.sleep() delays, exactly the kind of offline-suite
violation this module exists to prevent.
"""
from unittest.mock import patch

from app.tools.claude_headless import HeadlessCallFailed
from app.workers import intake, pipeline, sourcing


def complete_profile(conn):
    intake.save_answers(
        conn,
        {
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


def _mock_run_daily_sourcing(conn, profile):
    """Stands in for a real board poll: reuses the same offline fixture content and the same
    trust/filter/dedup pipeline board_sourcing itself calls (ingest_raw_listings), so these
    tests still prove pipeline-level behavior against real, persisted `listings` rows."""
    return sourcing.ingest_raw_listings(conn, profile, sourcing.load_candidate_listings())


def test_quota_exhaustion_stops_the_run_and_marks_task_waiting_for_budget(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    complete_profile(db_conn)

    with patch("app.workers.pipeline.board_sourcing.run_daily_sourcing", side_effect=_mock_run_daily_sourcing):
        with patch(
            "app.workers.pipeline.fit.assess_or_reuse",
            side_effect=HeadlessCallFailed("rate limit exceeded", likely_quota_exhausted=True),
        ):
            summary = pipeline.run_once(db_conn)

    assert summary["status"] == "stopped_quota_exhausted"
    task_row = db_conn.execute("SELECT state FROM tasks WHERE id = ?", (summary["task_id"],)).fetchone()
    assert task_row["state"] == "waiting_for_budget"
    # nothing should have been left half-applied
    assert db_conn.execute("SELECT COUNT(*) AS c FROM application_records").fetchone()["c"] == 0


def test_non_quota_error_skips_one_listing_and_continues(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    complete_profile(db_conn)

    with patch("app.workers.pipeline.board_sourcing.run_daily_sourcing", side_effect=_mock_run_daily_sourcing):
        with patch(
            "app.workers.pipeline.fit.assess_or_reuse",
            side_effect=HeadlessCallFailed("malformed response", likely_quota_exhausted=False),
        ):
            summary = pipeline.run_once(db_conn)

    assert summary["status"] == "ran"
    assert len(summary["skipped_due_to_error"]) > 0
    task_row = db_conn.execute("SELECT state FROM tasks WHERE id = ?", (summary["task_id"],)).fetchone()
    assert task_row["state"] == "completed"


def test_empty_board_poll_attaches_diagnosis_before_task_completes(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    complete_profile(db_conn)

    empty_result = {
        "kept_listing_ids": [], "excluded": [], "companies_polled": 0, "title_matched_postings": 0,
        "known_companies_before_run": 0, "new_companies_discovered": [], "search_queries_run": 2,
        "search_blocked": False,
    }
    with patch("app.workers.pipeline.board_sourcing.run_daily_sourcing", return_value=empty_result):
        summary = pipeline.run_once(db_conn)

    assert summary["status"] == "ran"
    task_row = db_conn.execute("SELECT state FROM tasks WHERE id = ?", (summary["task_id"],)).fetchone()
    assert task_row["state"] == "completed"
    messages = db_conn.execute(
        "SELECT * FROM messages WHERE task_id = ? AND message_type = 'finding'", (summary["task_id"],)
    ).fetchall()
    diagnosis_messages = [m for m in messages if "bootstrap discovery search ran but found none" in m["content"]]
    assert len(diagnosis_messages) == 1
