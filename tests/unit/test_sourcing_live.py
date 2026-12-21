"""Kept separate from tests/unit/test_sourcing.py so that file's diff stays genuinely empty
-- the untouched deterministic_filter contract is the regression guard there. This file
covers the new live-sourcing wiring: raw_json persistence, source-trust gating at ingest,
and the live/fixture branch. Mocks app.workers.sourcing.live_search_listings directly, so no
real subprocess call happens here."""
from unittest.mock import patch

from app.workers.intake import ExperienceProfile
from app.workers.sourcing import diagnose_empty_search, get_listing_raw_requirements, ingest_listings


def make_profile(**overrides) -> ExperienceProfile:
    defaults = dict(state_of_residence="North Carolina", max_office_days_per_week="2")
    defaults.update(overrides)
    return ExperienceProfile(**defaults)


LIVE_LISTING = {
    "employer": "Acme Corp",
    "title": "Backend Engineer",
    "application_link": "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1",
    "arrangement": "remote",
    "remote_eligible_locations": ["any"],
    "salary_max": 120000,
    "mandatory_requirements": ["python"],
    "preferred_requirements": [],
    "description": "A real role.",
    "source_note": "Greenhouse JSON API",
}

AGGREGATOR_LISTING = {
    "employer": "Widgets Inc",
    "title": "Frontend Engineer",
    "application_link": "https://www.linkedin.com/jobs/view/999",
    "arrangement": "remote",
    "remote_eligible_locations": ["any"],
    "salary_max": 120000,
    "source_note": "found via general search",
}


def test_get_listing_raw_requirements_reads_from_raw_json_column(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    with patch("app.workers.sourcing.live_search_listings", return_value=([LIVE_LISTING], {})):
        result = ingest_listings(db_conn, make_profile())
    listing_id = result["kept_listing_ids"][0]
    raw = get_listing_raw_requirements(db_conn, listing_id)
    assert raw["mandatory_requirements"] == ["python"]
    assert raw["description"] == "A real role."


def test_ingest_listings_rejects_aggregator_domain_listing(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    with patch("app.workers.sourcing.live_search_listings", return_value=([AGGREGATOR_LISTING], {})):
        result = ingest_listings(db_conn, make_profile())
    assert result["kept_listing_ids"] == []
    assert any("linkedin.com" in e["reason"] for e in result["excluded"])
    assert db_conn.execute("SELECT COUNT(*) AS c FROM listings").fetchone()["c"] == 0


def test_ingest_listings_stores_source_confidence_and_raw_json(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    with patch("app.workers.sourcing.live_search_listings", return_value=([LIVE_LISTING], {})):
        result = ingest_listings(db_conn, make_profile())
    listing_id = result["kept_listing_ids"][0]
    row = db_conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
    assert row["source_confidence"] == "verified_ats"
    assert row["raw_json"] is not None


def test_ingest_listings_uses_live_search_listings_when_flag_set(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    with patch("app.workers.sourcing.live_search_listings", return_value=([LIVE_LISTING], {})) as mock_live:
        with patch("app.workers.sourcing.load_candidate_listings", side_effect=AssertionError("should not be called")):
            ingest_listings(db_conn, make_profile())
    mock_live.assert_called_once()


def test_ingest_listings_uses_fixture_when_flag_unset(db_conn, monkeypatch):
    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    with patch("app.workers.sourcing.live_search_listings", side_effect=AssertionError("should not be called")):
        result = ingest_listings(db_conn, make_profile())
    assert len(result["kept_listing_ids"]) > 0


def test_ingest_listings_skips_malformed_raw_listing_missing_required_key(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    malformed = {
        "title": "Missing Employer",
        "application_link": "https://boards-api.greenhouse.io/v1/boards/broken/jobs/1",
        "arrangement": "remote",
    }
    with patch("app.workers.sourcing.live_search_listings", return_value=([malformed], {})):
        result = ingest_listings(db_conn, make_profile())
    assert result["kept_listing_ids"] == []
    assert len(result["excluded"]) == 1
    assert "missing" in result["excluded"][0]["reason"]


def test_ingest_listings_returns_search_coverage_from_live_search(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    coverage = {"title_variants_searched": ["Backend Engineer"], "candidates_considered_per_variant": [], "source_types_checked": []}
    with patch("app.workers.sourcing.live_search_listings", return_value=([LIVE_LISTING], coverage)):
        result = ingest_listings(db_conn, make_profile())
    assert result["search_coverage"] == coverage


def test_ingest_listings_search_coverage_empty_on_fixture_path(db_conn, monkeypatch):
    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    result = ingest_listings(db_conn, make_profile())
    assert result["search_coverage"] == {}


def test_diagnose_empty_search_missing_coverage_flags_likely_bug():
    diagnosis = diagnose_empty_search({}, [])
    assert "bug in the sourcing call" in diagnosis


def test_diagnose_empty_search_zero_candidates_considered_is_quiet_market():
    coverage = {
        "title_variants_searched": ["Backend Engineer", "Data Analyst"],
        "candidates_considered_per_variant": [
            {"title_variant": "Backend Engineer", "candidates_considered": 0},
            {"title_variant": "Data Analyst", "candidates_considered": 0},
        ],
        "source_types_checked": ["ats_feed"],
    }
    diagnosis = diagnose_empty_search(coverage, [])
    assert "genuinely quiet market" in diagnosis
    assert "Backend Engineer" in diagnosis


def test_diagnose_empty_search_all_aggregator_rejections():
    coverage = {
        "title_variants_searched": ["Backend Engineer"],
        "candidates_considered_per_variant": [{"title_variant": "Backend Engineer", "candidates_considered": 5}],
        "source_types_checked": ["general_search_fallback"],
    }
    excluded = [
        {"employer": "A", "title": "T", "reason": "'linkedin.com' is a known job board/aggregator, not an official source"},
        {"employer": "B", "title": "T", "reason": "'indeed.com' is a known job board/aggregator, not an official source"},
    ]
    diagnosis = diagnose_empty_search(coverage, excluded)
    assert "skewed toward blocked sources" in diagnosis


def test_diagnose_empty_search_mixed_exclusion_reasons():
    coverage = {
        "title_variants_searched": ["Backend Engineer"],
        "candidates_considered_per_variant": [{"title_variant": "Backend Engineer", "candidates_considered": 5}],
        "source_types_checked": ["ats_feed"],
    }
    excluded = [
        {"employer": "A", "title": "T", "reason": "maximum salary $60,000 is below your target minimum $80,000"},
    ]
    diagnosis = diagnose_empty_search(coverage, excluded)
    assert "mostly irrelevant to your stated criteria" in diagnosis
    assert "below your target minimum" in diagnosis


def test_diagnose_empty_search_considered_but_none_excluded_yet_none_kept():
    coverage = {
        "title_variants_searched": ["Backend Engineer"],
        "candidates_considered_per_variant": [{"title_variant": "Backend Engineer", "candidates_considered": 3}],
        "source_types_checked": ["ats_feed"],
    }
    diagnosis = diagnose_empty_search(coverage, [])
    assert "likely a bug in ingest_listings" in diagnosis
