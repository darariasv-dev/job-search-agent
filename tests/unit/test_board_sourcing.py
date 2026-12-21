"""app/workers/board_sourcing.py -- app.tools.job_boards is mocked at the function boundary
everywhere (never a real network request); time.sleep is also mocked so pacing tests run
instantly offline."""
from unittest.mock import patch

import pytest

from app.tools import job_boards
from app.workers import board_sourcing
from app.workers.intake import ExperienceProfile

PROFILE = ExperienceProfile(resume_text="python", target_titles="Product Manager, Data Analyst")


def test_manual_add_company_inserts_and_is_idempotent(db_conn):
    first_id = board_sourcing.manual_add_company(db_conn, "greenhouse", "acme")
    second_id = board_sourcing.manual_add_company(db_conn, "greenhouse", "acme")
    assert first_id == second_id
    count = db_conn.execute("SELECT COUNT(*) AS c FROM known_company_boards").fetchone()["c"]
    assert count == 1


def test_manual_add_company_rejects_unknown_platform(db_conn):
    import pytest

    with pytest.raises(ValueError):
        board_sourcing.manual_add_company(db_conn, "not-a-real-ats", "acme")


def test_discover_new_companies_caps_query_count(db_conn):
    with patch("app.workers.board_sourcing.job_boards.search_company_slugs", return_value=[]) as mock_search, \
         patch("app.workers.board_sourcing.time.sleep") as mock_sleep:
        result = board_sourcing.discover_new_companies(db_conn, PROFILE, max_queries=2)
    assert result["queries_run"] == 2
    assert mock_search.call_count == 2
    assert mock_sleep.call_count == 1  # delay BETWEEN queries, not before the first one


def test_discover_new_companies_persists_new_slugs(db_conn):
    with patch(
        "app.workers.board_sourcing.job_boards.search_company_slugs",
        return_value=[job_boards.DiscoveredCompany(ats_platform="greenhouse", company_slug="botworks")],
    ), patch("app.workers.board_sourcing.time.sleep"):
        result = board_sourcing.discover_new_companies(db_conn, PROFILE, max_queries=1)
    assert {"ats_platform": "greenhouse", "company_slug": "botworks"} in result["new_companies"]
    row = db_conn.execute("SELECT * FROM known_company_boards WHERE company_slug = 'botworks'").fetchone()
    assert row["discovered_via"] == "search"


def test_discover_new_companies_never_re_adds_already_known_slug(db_conn):
    board_sourcing.manual_add_company(db_conn, "greenhouse", "botworks")
    with patch(
        "app.workers.board_sourcing.job_boards.search_company_slugs",
        return_value=[job_boards.DiscoveredCompany(ats_platform="greenhouse", company_slug="botworks")],
    ), patch("app.workers.board_sourcing.time.sleep"):
        result = board_sourcing.discover_new_companies(db_conn, PROFILE, max_queries=1)
    assert result["new_companies"] == []  # already known -- not reported as newly discovered
    count = db_conn.execute("SELECT COUNT(*) AS c FROM known_company_boards WHERE company_slug = 'botworks'").fetchone()["c"]
    assert count == 1


def test_discover_new_companies_stops_and_reports_blocked_on_search_blocked(db_conn):
    with patch("app.workers.board_sourcing.job_boards.search_company_slugs", side_effect=job_boards.SearchBlocked("blocked")), \
         patch("app.workers.board_sourcing.time.sleep"):
        result = board_sourcing.discover_new_companies(db_conn, PROFILE, max_queries=5)
    assert result["blocked"] is True
    assert result["queries_run"] < 5  # stopped early, never retried into the block


def test_poll_known_boards_filters_by_title_and_ingests(db_conn):
    """Section G1.1 (2026-09-12), retargeted by taxonomy v2: title matching is the two-phase
    app.tools.title_matching matcher -- a title needs a core-role token, no exclusion token,
    an open (or unclear) seniority band, AND a domain signal. "Senior" is now CLOSED band
    (v2 retargets to the example candidate's ~1-3 years of experience), so the passing example
    here is an unqualified "AI Product Manager" title, not "Senior AI Product Manager"."""
    board_sourcing.manual_add_company(db_conn, "greenhouse", "botworks")
    fake_listings = [
        {"employer": "Botworks", "title": "AI Product Manager", "application_link": "https://job-boards.greenhouse.io/botworks/jobs/1",
         "arrangement": "remote", "remote_eligible_locations": ["any"], "location": "Remote"},
        {"employer": "Botworks", "title": "Warehouse Associate", "application_link": "https://job-boards.greenhouse.io/botworks/jobs/2",
         "arrangement": "on-site", "remote_eligible_locations": [], "location": "SF"},
    ]
    with patch("app.workers.board_sourcing.job_boards.fetch_greenhouse_board", return_value=fake_listings):
        result = board_sourcing.poll_known_boards(db_conn, PROFILE)
    assert result["companies_polled"] == 1
    assert result["title_matched_postings"] == 1  # only the AI Product Manager posting matches
    assert len(result["kept_listing_ids"]) == 1

    row = db_conn.execute("SELECT last_polled_at FROM known_company_boards WHERE company_slug = 'botworks'").fetchone()
    assert row["last_polled_at"] is not None


def test_poll_known_boards_with_no_known_companies_does_nothing(db_conn):
    result = board_sourcing.poll_known_boards(db_conn, PROFILE)
    assert result["companies_polled"] == 0
    assert result["kept_listing_ids"] == []


def test_run_daily_sourcing_triggers_discovery_when_known_count_is_low(db_conn):
    with patch("app.workers.board_sourcing.job_boards.search_company_slugs", return_value=[]) as mock_search, \
         patch("app.workers.board_sourcing.time.sleep"):
        result = board_sourcing.run_daily_sourcing(db_conn, PROFILE, max_discovery_queries=1, min_known_companies=5)
    assert result["known_companies_before_run"] == 0
    assert mock_search.called
    assert result["search_queries_run"] == 1


def test_run_daily_sourcing_skips_discovery_when_known_count_is_high(db_conn):
    for i in range(5):
        board_sourcing.manual_add_company(db_conn, "greenhouse", f"company-{i}")
    with patch("app.workers.board_sourcing.job_boards.search_company_slugs") as mock_search, \
         patch("app.workers.board_sourcing.job_boards.fetch_greenhouse_board", return_value=[]):
        result = board_sourcing.run_daily_sourcing(db_conn, PROFILE, min_known_companies=5)
    mock_search.assert_not_called()
    assert result["known_companies_before_run"] == 5
    assert result["search_queries_run"] == 0


def test_run_daily_sourcing_result_shape_matches_ingest_raw_listings(db_conn):
    with patch("app.workers.board_sourcing.job_boards.search_company_slugs", return_value=[]), \
         patch("app.workers.board_sourcing.time.sleep"):
        result = board_sourcing.run_daily_sourcing(db_conn, PROFILE)
    assert "kept_listing_ids" in result
    assert "excluded" in result
    assert "companies_polled" in result
    assert "new_companies_discovered" in result
    assert "search_blocked" in result


def test_diagnose_empty_poll_no_known_companies_and_search_blocked():
    result = {
        "kept_listing_ids": [], "excluded": [], "companies_polled": 0, "title_matched_postings": 0,
        "known_companies_before_run": 0, "new_companies_discovered": [], "search_blocked": True,
    }
    diagnosis = board_sourcing.diagnose_empty_poll(result)
    assert "blocked" in diagnosis
    assert "manual_add_company" in diagnosis


def test_diagnose_empty_poll_no_known_companies_search_ran_clean():
    result = {
        "kept_listing_ids": [], "excluded": [], "companies_polled": 0, "title_matched_postings": 0,
        "known_companies_before_run": 0, "new_companies_discovered": [], "search_blocked": False,
    }
    diagnosis = board_sourcing.diagnose_empty_poll(result)
    assert "found none for your target titles" in diagnosis


def test_diagnose_empty_poll_companies_polled_but_no_title_match():
    result = {
        "kept_listing_ids": [], "excluded": [], "companies_polled": 3, "title_matched_postings": 0,
        "known_companies_before_run": 3, "new_companies_discovered": [], "search_blocked": False,
    }
    diagnosis = board_sourcing.diagnose_empty_poll(result)
    assert "title-mismatch" in diagnosis


def test_diagnose_empty_poll_everything_excluded_by_filter():
    result = {
        "kept_listing_ids": [], "excluded": [{"employer": "Acme", "title": "T", "reason": "on-site not yet authorized"}],
        "companies_polled": 3, "title_matched_postings": 2, "known_companies_before_run": 3,
        "new_companies_discovered": [], "search_blocked": False,
    }
    diagnosis = board_sourcing.diagnose_empty_poll(result)
    assert "on-site not yet authorized" in diagnosis


def test_manual_add_listing_ingests_a_real_shaped_greenhouse_job(db_conn):
    """Section A5 (2026-09-12): a manually-supplied listing URL goes through the same
    ingest_raw_listings path as every other source -- fixes how Brokerly entered the first
    pilot's report via prose, outside every check."""
    raw_job = {
        "title": "AI Product Manager", "company_name": "Acme", "id": 999,
        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/999",
        "location": {"name": "Remote - US"}, "requisition_id": "REQ-999",
        "updated_at": "2026-09-01T00:00:00Z",
    }
    with patch("app.workers.board_sourcing.job_boards.fetch_greenhouse_job_raw", return_value=raw_job):
        result = board_sourcing.manual_add_listing(db_conn, PROFILE, "https://job-boards.greenhouse.io/acme/jobs/999")
    assert len(result["kept_listing_ids"]) == 1

    row = db_conn.execute("SELECT * FROM listings WHERE id = ?", (result["kept_listing_ids"][0],)).fetchone()
    assert row["employer"] == "Acme"
    assert row["title"] == "AI Product Manager"


def test_manual_add_listing_raises_for_a_non_greenhouse_url(db_conn):
    with pytest.raises(board_sourcing.UnsupportedListingUrl):
        board_sourcing.manual_add_listing(db_conn, PROFILE, "https://jobs.lever.co/acme/999")


def test_manual_add_listing_raises_when_fetch_fails(db_conn):
    with patch("app.workers.board_sourcing.job_boards.fetch_greenhouse_job_raw", return_value=None):
        with pytest.raises(board_sourcing.UnsupportedListingUrl):
            board_sourcing.manual_add_listing(db_conn, PROFILE, "https://job-boards.greenhouse.io/acme/jobs/999")


def test_manual_add_listing_is_idempotent_by_content_hash(db_conn):
    raw_job = {
        "title": "AI Product Manager", "company_name": "Acme", "id": 999,
        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/999",
        "location": {"name": "Remote - US"}, "requisition_id": "REQ-999",
        "updated_at": "2026-09-01T00:00:00Z",
    }
    with patch("app.workers.board_sourcing.job_boards.fetch_greenhouse_job_raw", return_value=raw_job):
        first = board_sourcing.manual_add_listing(db_conn, PROFILE, "https://job-boards.greenhouse.io/acme/jobs/999")
        second = board_sourcing.manual_add_listing(db_conn, PROFILE, "https://job-boards.greenhouse.io/acme/jobs/999")
    assert first["kept_listing_ids"] == second["kept_listing_ids"]
    count = db_conn.execute("SELECT COUNT(*) AS c FROM listings").fetchone()["c"]
    assert count == 1
