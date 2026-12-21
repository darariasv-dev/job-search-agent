"""Proves pipeline.run_once's live-mode sourcing branch calls the deterministic
board_sourcing.run_daily_sourcing (2026-09-11 repair), never
sourcing.ingest_listings/live_search_listings's deprecated claude-tool-loop web search --
mocked at the board_sourcing boundary, never a real network call. fit.assess_or_reuse is
short-circuited (quota-exhausted) in every test here so the run stops before reaching a real
`claude -p` subprocess call at the fit/tailoring stage -- these tests are about sourcing
routing only, not fit/tailoring behavior."""
from unittest.mock import patch

from app.tools.claude_headless import HeadlessCallFailed
from app.workers import intake, pipeline, sourcing, verification

_FAKE_DISCOVERY = {
    "submission_method_supported": 1, "required_fields_json": [], "blocked_reason": None,
    "requires_account": 0, "requires_captcha": 0, "has_assessment_or_declaration": 0,
}
_FAKE_VERIFICATION = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "mocked", "2026-01-01T00:00:00+00:00")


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


def _fake_run_daily_sourcing(conn, profile):
    return sourcing.ingest_raw_listings(conn, profile, sourcing.load_candidate_listings())


def test_pipeline_calls_board_sourcing_in_live_mode_not_ingest_listings(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    complete_profile(db_conn)

    with patch(
        "app.workers.pipeline.board_sourcing.run_daily_sourcing", side_effect=_fake_run_daily_sourcing
    ) as mock_daily, patch("app.workers.sourcing.live_search_listings") as mock_live_search, patch(
        "app.workers.pipeline.fit.assess_or_reuse",
        side_effect=HeadlessCallFailed("rate limit exceeded", likely_quota_exhausted=True),
    ):
        summary = pipeline.run_once(db_conn)

    assert mock_daily.called
    mock_live_search.assert_not_called()
    assert summary["status"] == "stopped_quota_exhausted"
    # sourcing itself succeeded and persisted real listing rows before fit assessment stopped
    # the run -- proves board_sourcing.run_daily_sourcing, not the deprecated live search, is
    # what's actually wired into the pipeline.
    assert db_conn.execute("SELECT COUNT(*) AS c FROM listings").fetchone()["c"] > 0


def test_pipeline_uses_fixture_path_when_live_mode_off(db_conn, monkeypatch):
    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    complete_profile(db_conn)

    with patch("app.workers.pipeline.board_sourcing.run_daily_sourcing") as mock_daily, patch(
        "app.workers.pipeline.requirement_discovery.discover_requirements", return_value=_FAKE_DISCOVERY
    ), patch("app.workers.pipeline.verification.verify_listing", return_value=_FAKE_VERIFICATION):
        summary = pipeline.run_once(db_conn)

    mock_daily.assert_not_called()
    assert summary["status"] == "ran"


def test_pipeline_kept_listing_ids_and_excluded_thread_through_from_board_sourcing(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    complete_profile(db_conn)

    with patch(
        "app.workers.pipeline.board_sourcing.run_daily_sourcing", side_effect=_fake_run_daily_sourcing
    ), patch(
        "app.workers.pipeline.fit.assess_or_reuse",
        side_effect=HeadlessCallFailed("rate limit exceeded", likely_quota_exhausted=True),
    ):
        summary = pipeline.run_once(db_conn)

    # excluded_by_filter is recorded from the sourcing step itself, before any per-listing fit
    # assessment runs -- same fixture as the offline path, so the deterministic-filter
    # exclusion count matches test_pipeline.py's non-live expectations (2 excluded).
    assert len(summary["excluded_by_filter"]) == 2
