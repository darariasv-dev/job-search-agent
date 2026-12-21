"""End-to-end offline pipeline test: intake -> sourcing -> fit -> tailoring -> application
records, entirely against the fixture listings, zero network, zero live Claude calls, zero
real browser launches."""
from unittest.mock import patch

import pytest

from app.workers import experience_facts, fit, intake, pipeline, verification


SAMPLE_RESUME = (
    "Experienced backend engineer skilled in python, sql, rest apis, distributed systems, "
    "and remote team collaboration."
)


@pytest.fixture(autouse=True)
def _mock_requirement_discovery():
    """pipeline.run_once now inspects each kept listing's real application form
    (app/workers/requirement_discovery.py) before tailoring -- mock it here so this offline
    fixture-based suite never launches a real Playwright browser against the fixture's
    example.invalid URLs."""
    fake_discovery = {
        "submission_method_supported": 1, "required_fields_json": [], "blocked_reason": None,
        "requires_account": 0, "requires_captcha": 0, "has_assessment_or_declaration": 0,
    }
    with patch("app.workers.pipeline.requirement_discovery.discover_requirements", return_value=fake_discovery):
        yield


@pytest.fixture(autouse=True)
def _mock_verification():
    """pipeline.run_once now re-verifies a listing immediately before tailoring
    (app/workers/verification.py, gap-register G8) -- mock it here so this offline suite never
    makes a real HTTP request against the fixture's example.invalid URLs. A real DNS lookup
    against a reserved .invalid domain is NOT guaranteed to fail fast on every machine."""
    fake_result = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "mocked", "2026-01-01T00:00:00+00:00")
    with patch("app.workers.pipeline.verification.verify_listing", return_value=fake_result):
        yield


def complete_profile(conn):
    intake.save_answers(
        conn,
        {
            "resume_text": SAMPLE_RESUME,
            "target_titles": "Backend Engineer",
            "seniority": "senior",
            "employment_type": "full-time",
            "state_of_residence": "North Carolina",
            "max_office_days_per_week": "2",
            "availability_hours": "standard business hours, flexible",
            "work_authorization": "US citizen, no sponsorship needed",
        },
    )
    # A real user is expected to also build a fact corpus (app/workers/experience_facts.py)
    # backing their resume -- without it, tailoring's fabrication linter correctly refuses to
    # produce uncited bullets (tested separately in test_tailoring_with_empty_fact_corpus). A
    # populated corpus mirroring SAMPLE_RESUME is the realistic scenario these pipeline tests
    # exercise.
    for tag, statement in [
        ("python", "Built backend services in Python for five years."),
        ("sql", "Wrote and optimized SQL queries against production databases."),
        ("rest apis", "Designed and maintained REST APIs for internal and external clients."),
        ("distributed systems", "Worked on distributed systems handling high request volume."),
        ("remote team collaboration", "Collaborated effectively with fully remote, distributed teams."),
    ]:
        fact = experience_facts.create_fact(conn, "tool", statement, tags=[tag])
        experience_facts.approve_fact(conn, fact["id"])


def test_pipeline_waits_for_intake_before_doing_anything(db_conn):
    summary = pipeline.run_once(db_conn)
    assert summary["status"] == "waiting_for_intake"
    assert db_conn.execute("SELECT COUNT(*) AS c FROM listings").fetchone()["c"] == 0


def test_pipeline_produces_expected_buckets_against_fixtures(db_conn):
    complete_profile(db_conn)
    summary = pipeline.run_once(db_conn)

    assert summary["status"] == "ran"
    assert len(summary["application_ready"]) == 1
    # Evidence-state correction (2026-09-12): FIX-007's "kubernetes" requirement is absent
    # from the sample resume, which is now "undocumented" (routes to needs_clarification),
    # never "excluded" -- an unconfirmed gap is not proof of absence. Previously this fixture
    # was hard-excluded; that was exactly the bug the correction fixes.
    assert len(summary["needs_clarification"]) == 4
    assert len(summary["excluded_after_assessment"]) == 0
    assert len(summary["excluded_by_filter"]) == 2

    # every application-ready or needs-clarification listing got an application record
    app_count = db_conn.execute("SELECT COUNT(*) AS c FROM application_records").fetchone()["c"]
    assert app_count == 5


def test_needs_clarification_listings_are_not_auto_tailored(db_conn):
    """Economy mode (2026-09-10): a tailoring call is a real Claude call and the user hasn't
    reviewed the open question that put a listing in needs_clarification yet -- it must not
    be spent automatically. application_ready listings are unaffected."""
    complete_profile(db_conn)
    summary = pipeline.run_once(db_conn)

    ready_id = summary["application_ready"][0]
    ready_row = db_conn.execute(
        "SELECT status, resume_version FROM application_records WHERE listing_id = ?", (ready_id,)
    ).fetchone()
    assert ready_row["status"] == "prepared"
    assert ready_row["resume_version"] is not None

    for clarify_id in summary["needs_clarification"]:
        row = db_conn.execute(
            "SELECT status, resume_version FROM application_records WHERE listing_id = ?", (clarify_id,)
        ).fetchone()
        assert row["status"] == "needs_clarification"
        assert row["resume_version"] is None  # no tailoring call spent yet
    assert db_conn.execute("SELECT COUNT(*) AS c FROM resume_versions").fetchone()["c"] == 1


def test_second_run_does_not_retroactively_tailor_needs_clarification_listings(db_conn):
    """A needs_clarification listing must stay un-tailored across repeated pipeline runs --
    only the user's explicit action moves it forward, never a re-run."""
    complete_profile(db_conn)
    pipeline.run_once(db_conn)
    pipeline.run_once(db_conn)
    still_untailored = db_conn.execute(
        "SELECT COUNT(*) AS c FROM application_records WHERE status = 'needs_clarification' AND resume_version IS NOT NULL"
    ).fetchone()["c"]
    assert still_untailored == 0
    assert db_conn.execute("SELECT COUNT(*) AS c FROM resume_versions").fetchone()["c"] == 1


def test_second_run_reuses_cached_assessments_and_does_not_duplicate_applications(db_conn):
    complete_profile(db_conn)
    pipeline.run_once(db_conn)
    app_count_after_first = db_conn.execute("SELECT COUNT(*) AS c FROM application_records").fetchone()["c"]

    summary_2 = pipeline.run_once(db_conn)

    assert summary_2["cache_hits"] == 5  # all 5 assessed listings are unchanged
    app_count_after_second = db_conn.execute("SELECT COUNT(*) AS c FROM application_records").fetchone()["c"]
    assert app_count_after_second == app_count_after_first  # no duplicates


def test_application_ready_listing_is_skipped_gracefully_with_empty_fact_corpus(db_conn):
    """Without an approved fact corpus, mock_tailor_resume's highlight bullets legitimately
    carry no fact IDs -- the fabrication linter correctly refuses them, and pipeline.run_once
    must treat that as a per-listing skip (recorded, diagnosable), never a crash and never a
    silently-created application with unbacked claims."""
    intake.save_answers(
        db_conn,
        {
            "resume_text": SAMPLE_RESUME,
            "target_titles": "Backend Engineer",
            "seniority": "senior",
            "employment_type": "full-time",
            "state_of_residence": "North Carolina",
            "max_office_days_per_week": "2",
            "availability_hours": "standard business hours, flexible",
            "work_authorization": "US citizen, no sponsorship needed",
        },
    )
    summary = pipeline.run_once(db_conn)
    assert summary["status"] == "ran"
    assert len(summary["application_ready"]) == 0
    assert len(summary["skipped_due_to_error"]) == 1


def test_application_ready_listing_confirmed_closed_is_skipped_not_tailored(db_conn):
    """Re-verification immediately before tailoring (gap-register G8): a listing confirmed
    closed since ingest must never get a tailoring call spent on it or an application record
    created."""
    complete_profile(db_conn)
    closed = verification.VerificationResult(verification.STATUS_VERIFIED_CLOSED, "matched 'job not found'", "2026-01-01T00:00:00+00:00")
    with patch("app.workers.pipeline.verification.verify_listing", return_value=closed):
        summary = pipeline.run_once(db_conn)

    assert summary["status"] == "ran"
    assert len(summary["application_ready"]) == 0
    assert len(summary["listing_closed_before_tailoring"]) == 1
    assert db_conn.execute("SELECT COUNT(*) AS c FROM resume_versions").fetchone()["c"] == 0
    closed_listing_id = summary["listing_closed_before_tailoring"][0]["listing_id"]
    app_count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM application_records WHERE listing_id = ?", (closed_listing_id,)
    ).fetchone()["c"]
    assert app_count == 0


def test_application_ready_listing_has_no_missing_mandatory_requirement(db_conn):
    complete_profile(db_conn)
    pipeline.run_once(db_conn)
    ready_id = db_conn.execute(
        "SELECT listing_id FROM fit_assessments WHERE bucket = ?", (fit.BUCKET_READY,)
    ).fetchone()["listing_id"]
    import json

    row = db_conn.execute(
        "SELECT mandatory_requirements FROM fit_assessments WHERE listing_id = ? AND bucket = ?",
        (ready_id, fit.BUCKET_READY),
    ).fetchone()
    mandatory = json.loads(row["mandatory_requirements"])
    assert all(r["status"] == "supported" for r in mandatory)
