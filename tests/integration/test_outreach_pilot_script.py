"""Fully offline exercise of scripts/run_outreach_pilot.py's corrected flow (Section 7/8,
2026-09-12) -- no real network, no real headless Claude call. Confirms the fixes actually
work end to end: role-taxonomy title override, persisted fact seeding, diversified/rotated
sourcing recorded in a persistent coverage ledger, and -- the required pre-live proof -- that
repeated execution against unchanged inputs causes ZERO additional combined-assessment model
calls.
"""
import json
import sqlite3
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from app.db.connection import init_db
from app.tools import job_boards, role_taxonomy, source_coverage
from app.workers import intake
from scripts import run_outreach_pilot as pilot


def make_fake_prod_db(tmp_path):
    prod_path = tmp_path / "fake_agent.db"
    conn = init_db(prod_path)
    intake.save_answers(conn, {
        "resume_text": "5+ years of Python. AWS experience. Built agentic AI products.",
        "target_titles": "Solutions Engineer, AI Platform Engineer, Product Manager",
        "state_of_residence": "North Carolina",
        "max_office_days_per_week": "2",
        "work_authorization": "US Citizen",
    })
    for slug in ("acme", "botworks", "beta-corp"):
        conn.execute(
            "INSERT INTO known_company_boards (id, ats_platform, company_slug, discovered_via, added_at) "
            "VALUES (?, 'greenhouse', ?, 'manual', ?)",
            (f"row-{slug}", slug, "2026-09-01T00:00:00Z"),
        )
    conn.commit()
    conn.close()
    return prod_path


def make_approved_taxonomy(path):
    taxonomy = role_taxonomy.RoleTaxonomy(
        version="test-v1",
        primary_role_family="AI Product Manager",
        closely_related_titles=["AI Product Manager", "Senior AI Product Manager"],
        excluded_role_families=[
            {"family": "AI Platform Engineer", "match_keywords": ["platform engineer"], "reason": "infra role"}
        ],
        approved=True,
        approved_at="2026-09-12T00:00:00Z",
    )
    role_taxonomy.save_taxonomy(taxonomy, path)
    return taxonomy


FAKE_JOB = {
    # This is fetch_greenhouse_board's own OUTPUT shape (that function is patched wholesale
    # below, so this must already look like its return value, not a raw Greenhouse API job).
    "employer": "Acme",
    "title": "AI Product Manager",
    "application_link": "https://job-boards.greenhouse.io/acme/jobs/1",
    "requisition_id": "1",
    "location": "Remote - US",
    "arrangement": "remote",
    "remote_eligible_locations": ["any"],
    "posted_at": datetime.now(timezone.utc).date().isoformat(),
    "source_note": "Greenhouse public board API",
}

FAKE_DESCRIPTION = (
    "<p>About the role: build agentic AI products.</p>"
    "<ul><li>5+ years of Python required</li><li>AWS experience required</li>"
    "<li>Kubernetes experience preferred</li></ul>"
    "<p>Compensation: $110,000 - $140,000</p>"
)

FAKE_COMBINED_RESPONSE = json.dumps({
    "mandatory_requirements": [
        {"requirement": "5+ years of Python required", "evidence": "resume mentions Python", "status": "supported", "confidence": "direct"},
        {"requirement": "AWS experience required", "evidence": "resume mentions AWS", "status": "supported", "confidence": "direct"},
    ],
    "preferred_requirements": [
        {"requirement": "Kubernetes experience preferred", "evidence": None, "status": "undocumented", "confidence": None},
    ],
    "experience_fit": {"status": "strong", "notes": "all mandatory requirements supported"},
    "work_arrangement_fit": {"status": "match", "notes": "remote, nationwide eligible"},
    "schedule_fit": {"status": "flexible", "notes": "n/a"},
    "compensation_fit": {"status": "within_target", "notes": "within range"},
    "bucket": "application_ready",
    "open_questions": [],
})


def test_pilot_script_end_to_end_offline_with_diversification_and_zero_repeat_calls(tmp_path, monkeypatch):
    prod_path = make_fake_prod_db(tmp_path)
    taxonomy_path = tmp_path / "role_taxonomy.json"
    make_approved_taxonomy(taxonomy_path)
    monkeypatch.setattr(role_taxonomy, "DEFAULT_PATH", taxonomy_path)
    coverage_path = tmp_path / "source_coverage.db"
    monkeypatch.setattr(source_coverage, "DEFAULT_PATH", coverage_path)
    pilot_db_path = tmp_path / "pilot.db"

    with patch.object(job_boards, "fetch_greenhouse_board", return_value=[FAKE_JOB]), \
         patch.object(job_boards, "fetch_lever_board", return_value=[]), \
         patch.object(job_boards, "search_company_slugs", return_value=[]), \
         patch.object(job_boards, "fetch_greenhouse_job_description", return_value=FAKE_DESCRIPTION), \
         patch("app.workers.verification.verify_listing") as mock_verify:
        from app.workers.verification import VerificationResult, STATUS_VERIFIED_ACTIVE

        mock_verify.return_value = VerificationResult(
            status=STATUS_VERIFIED_ACTIVE, evidence="mocked open", checked_at=datetime.now(timezone.utc).isoformat()
        )

        extracted = pilot.extract_from_production(prod_path)
        conn = pilot.setup_pilot_db(pilot_db_path, extracted)
        coverage_conn = source_coverage.get_connection(coverage_path)

        # Section 4: target_titles must be overridden by the approved taxonomy's own titles.
        profile = intake.get_profile(conn)
        assert profile.target_titles == "AI Product Manager, Senior AI Product Manager"

        sourcing_result = pilot.run_diversified_sourcing(conn, coverage_conn, profile, discovery_delay_seconds=0)
        assert sourcing_result["companies_polled"] == 3
        # All 3 fake companies return the byte-identical fixture listing in this test, so
        # content-hash dedup collapses them to one real underlying row (fetched from 3
        # different companies, same content_hash -> same listing id each time).
        assert len(set(sourcing_result["kept_listing_ids"])) == 1

        # Section 5: every known board is now tracked in the persistent ledger.
        summary = source_coverage.coverage_summary(coverage_conn)
        assert summary["total_sources"] == 3

        call_count = {"n": 0}

        def fake_subprocess_run(*args, **kwargs):
            call_count["n"] += 1
            return MagicMock(returncode=0, stdout=json.dumps({"result": FAKE_COMBINED_RESPONSE}), stderr="")

        monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")  # main() does this; scoped here via monkeypatch, never a raw os.environ mutation
        with patch("harness_core.router.subprocess.run", side_effect=fake_subprocess_run):
            fit_results = pilot.run_combined_fit_assessments(conn, sourcing_result["kept_listing_ids"])
            assert len(fit_results) == 1
            assert call_count["n"] == 1

            pilot.verify_open_status(conn, fit_results)
            selected, reasons = pilot.choose_opportunity(fit_results)
            assert selected is not None
            assert selected["match_percent"] >= pilot.MIN_MATCH_PERCENT

            # Required pre-live proof: repeating the exact same assessment call makes ZERO
            # additional model calls (cache hit).
            fit_results_repeat = pilot.run_combined_fit_assessments(conn, sourcing_result["kept_listing_ids"])
            assert call_count["n"] == 1
            assert fit_results_repeat[0]["was_cached"] is True

            pilot.print_report(conn, sourcing_result, coverage_conn, fit_results, reasons, selected)

        conn.close()
        coverage_conn.close()


def test_run_combined_fit_assessments_never_mutates_the_real_environment(tmp_path, monkeypatch):
    """Regression test for a real bug caught 2026-09-12: a prior version of this function set
    AGENT_USE_LIVE_CLAUDE via a raw os.environ[...] = "1" that was never restored, silently
    forcing every later test in the same pytest process into live mode (it hung the suite on
    a real headless-Claude/network call). The env var must be left exactly as the caller set
    it -- this function must never write to os.environ itself."""
    import os

    prod_path = make_fake_prod_db(tmp_path)
    monkeypatch.setattr(role_taxonomy, "DEFAULT_PATH", tmp_path / "no_taxonomy.json")
    monkeypatch.setattr(source_coverage, "DEFAULT_PATH", tmp_path / "source_coverage.db")
    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)

    with patch.object(job_boards, "fetch_greenhouse_board", return_value=[]), \
         patch.object(job_boards, "fetch_lever_board", return_value=[]), \
         patch.object(job_boards, "search_company_slugs", return_value=[]):
        extracted = pilot.extract_from_production(prod_path)
        conn = pilot.setup_pilot_db(tmp_path / "pilot.db", extracted)
        pilot.run_combined_fit_assessments(conn, [])
        conn.close()

    assert "AGENT_USE_LIVE_CLAUDE" not in os.environ


def test_rotation_prefers_unpolled_companies_on_a_second_run(tmp_path, monkeypatch):
    """Section 5: a second pilot run must not re-poll the exact same companies from scratch
    when other known companies haven't been tried yet."""
    prod_path = make_fake_prod_db(tmp_path)
    coverage_path = tmp_path / "source_coverage.db"
    monkeypatch.setattr(source_coverage, "DEFAULT_PATH", coverage_path)
    monkeypatch.setattr(role_taxonomy, "DEFAULT_PATH", tmp_path / "no_taxonomy.json")

    polled_slugs_by_run = []

    def fake_fetch(company_slug):
        polled_slugs_by_run.append(company_slug)
        return []

    with patch.object(job_boards, "fetch_greenhouse_board", side_effect=fake_fetch), \
         patch.object(job_boards, "fetch_lever_board", return_value=[]), \
         patch.object(job_boards, "search_company_slugs", return_value=[]):
        extracted = pilot.extract_from_production(prod_path)

        conn1 = pilot.setup_pilot_db(tmp_path / "pilot1.db", extracted)
        coverage_conn = source_coverage.get_connection(coverage_path)
        profile = intake.get_profile(conn1)
        monkeypatch.setattr(pilot, "MAX_EMPLOYERS_TO_POLL", 2)
        pilot.run_diversified_sourcing(conn1, coverage_conn, profile, discovery_delay_seconds=0)
        first_run_slugs = set(polled_slugs_by_run)
        assert len(first_run_slugs) == 2

        polled_slugs_by_run.clear()
        conn2 = pilot.setup_pilot_db(tmp_path / "pilot2.db", extracted)
        pilot.run_diversified_sourcing(conn2, coverage_conn, profile, discovery_delay_seconds=0)
        second_run_slugs = set(polled_slugs_by_run)
        assert len(second_run_slugs) == 2

        # The one company left over from run 1 must be polled first in run 2.
        assert len(first_run_slugs & second_run_slugs) <= 1

        conn1.close()
        conn2.close()
        coverage_conn.close()
