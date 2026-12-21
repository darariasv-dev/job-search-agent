"""All calls are mocked at the call_headless_web boundary -- this file must never shell out
to a real `claude` process, same convention as tests/unit/test_live_mode_fit_and_tailoring.py."""
import json
from unittest.mock import patch

import pytest

from app.tools.claude_headless import HeadlessCallFailed
from app.tools.web_sourcing import build_search_prompt, search_job_listings
from app.workers.intake import ExperienceProfile


def make_profile(**overrides) -> ExperienceProfile:
    defaults = dict(
        target_titles="Backend Engineer",
        industries="fintech",
        seniority="senior",
        roles_to_avoid="on-call heavy roles",
        employment_type="full-time",
        state_of_residence="North Carolina",
        commute_tolerance_miles="25",
        max_office_days_per_week="2",
    )
    defaults.update(overrides)
    return ExperienceProfile(**defaults)


SAMPLE_COVERAGE = {
    "title_variants_searched": ["Backend Engineer"],
    "candidates_considered_per_variant": [{"title_variant": "Backend Engineer", "candidates_considered": 8}],
    "source_types_checked": ["ats_feed"],
}


def test_search_job_listings_parses_valid_json_envelope(db_conn):
    listings = [
        {
            "employer": "Acme Corp",
            "title": "Backend Engineer",
            "application_link": "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1",
            "arrangement": "remote",
            "source_note": "Greenhouse JSON API",
        }
    ]
    envelope = json.dumps({"listings": listings, "search_coverage": SAMPLE_COVERAGE})
    with patch("app.tools.web_sourcing.call_headless_web", return_value=envelope):
        result_listings, result_coverage = search_job_listings(db_conn, make_profile())
    assert result_listings == listings
    assert result_coverage == SAMPLE_COVERAGE


def test_search_job_listings_raises_on_missing_listings_key(db_conn):
    with patch("app.tools.web_sourcing.call_headless_web", return_value='{"not":"listings"}'):
        with pytest.raises(HeadlessCallFailed):
            search_job_listings(db_conn, make_profile())


def test_search_job_listings_raises_on_missing_search_coverage_key(db_conn):
    envelope = json.dumps({"listings": []})
    with patch("app.tools.web_sourcing.call_headless_web", return_value=envelope):
        with pytest.raises(HeadlessCallFailed):
            search_job_listings(db_conn, make_profile())


def test_search_job_listings_raises_on_bare_array_json(db_conn):
    """Regression guard: the API's --json-schema requires a top-level object (confirmed via
    a live call, 2026-09-10 -- see docs/architecture.md), so a bare array response must be
    treated as malformed, not silently accepted."""
    with patch("app.tools.web_sourcing.call_headless_web", return_value="[]"):
        with pytest.raises(HeadlessCallFailed):
            search_job_listings(db_conn, make_profile())


def test_search_job_listings_raises_on_malformed_json(db_conn):
    with patch("app.tools.web_sourcing.call_headless_web", return_value="not json"):
        with pytest.raises(HeadlessCallFailed):
            search_job_listings(db_conn, make_profile())


def test_build_search_prompt_includes_profile_and_denylist(monkeypatch):
    monkeypatch.setenv("TARGET_SALARY_MIN_USD", "80000")
    monkeypatch.setenv("TARGET_SALARY_MAX_USD", "120000")
    prompt = build_search_prompt(make_profile())
    assert "Backend Engineer" in prompt
    assert "linkedin.com" in prompt
    assert "greenhouse" in prompt.lower()
    assert "$80,000" in prompt
    assert "$120,000" in prompt
    assert "Raleigh" in prompt
    assert "Charlotte" in prompt
    assert "Washington" in prompt


def test_search_job_listings_passes_purpose_and_schema(db_conn):
    captured = {}

    def fake_call(conn, prompt, purpose, task_id=None, json_schema=None):
        captured["purpose"] = purpose
        captured["json_schema"] = json_schema
        return json.dumps({"listings": [], "search_coverage": SAMPLE_COVERAGE})

    with patch("app.tools.web_sourcing.call_headless_web", side_effect=fake_call):
        result_listings, result_coverage = search_job_listings(db_conn, make_profile())
    assert result_listings == []
    assert result_coverage == SAMPLE_COVERAGE
    assert captured["purpose"] == "job_sourcing_search"
    assert captured["json_schema"]["type"] == "object"
