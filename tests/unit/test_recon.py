"""app/workers/recon.py -- the pre-submission pattern-recognition pass. board_sourcing's
poll_known_boards/discover_new_companies and requirement_discovery.discover_requirements are
mocked at the function boundary; this file must never launch a real browser, make a real HTTP
request, or spend a real Claude call."""
import json
from unittest.mock import patch

from app.tasks.models import new_id, now_iso
from app.workers import recon
from app.workers.intake import ExperienceProfile

_NO_POLL = {"kept_listing_ids": [], "excluded": [], "companies_polled": 0, "title_matched_postings": 0}
_NO_DISCOVERY = {"new_companies": [], "queries_run": 0, "blocked": False}

PROFILE = ExperienceProfile(resume_text="python, sql", target_titles="Backend Engineer")


def _insert_listing(conn, listing_id=None, application_link="https://boards.greenhouse.io/acme/jobs/1"):
    listing_id = listing_id or new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at) "
        "VALUES (?, 'Acme', 'Engineer', ?, ?, ?)",
        (listing_id, application_link, new_id(), now_iso()),
    )
    conn.commit()
    return listing_id


def _insert_discovery_row(conn, application_link, requires_account=0, requires_captcha=0, has_assessment=0, labels=None, blocked_reason=None):
    listing_id = _insert_listing(conn, application_link=application_link)
    conn.execute(
        """
        INSERT INTO requirement_discovery (
            id, listing_id, application_link, listing_content_hash, submission_method_supported,
            required_documents_json, required_fields_json, requires_account, requires_captcha,
            has_assessment_or_declaration, blocked_reason, discovered_at
        ) VALUES (?, ?, ?, ?, 1, '[]', ?, ?, ?, ?, ?, ?)
        """,
        (
            new_id(), listing_id, application_link, new_id(),
            json.dumps([{"name": n, "label": n, "field_type": "text"} for n in (labels or [])]),
            requires_account, requires_captcha, has_assessment, blocked_reason, now_iso(),
        ),
    )
    conn.commit()


def test_run_recon_batch_sources_and_inspects_new_listings(db_conn):
    listing_id = _insert_listing(db_conn)
    with patch(
        "app.workers.recon.board_sourcing.poll_known_boards",
        return_value={**_NO_POLL, "kept_listing_ids": [listing_id]},
    ), patch("app.workers.recon.board_sourcing.discover_new_companies", return_value=_NO_DISCOVERY), \
       patch("app.workers.recon.requirement_discovery.get_cached_discovery", return_value=None), \
       patch("app.workers.recon.requirement_discovery.discover_requirements") as mock_discover:
        result = recon.run_recon_batch(db_conn, PROFILE)
    mock_discover.assert_called_once()
    assert result["new_listings_sourced"] == 1
    assert result["new_discoveries"] == 1


def test_run_recon_batch_skips_already_discovered_listings(db_conn):
    listing_id = _insert_listing(db_conn)
    with patch(
        "app.workers.recon.board_sourcing.poll_known_boards",
        return_value={**_NO_POLL, "kept_listing_ids": [listing_id]},
    ), patch("app.workers.recon.board_sourcing.discover_new_companies", return_value=_NO_DISCOVERY), \
       patch("app.workers.recon.requirement_discovery.get_cached_discovery", return_value={"already": "cached"}), \
       patch("app.workers.recon.requirement_discovery.discover_requirements") as mock_discover:
        result = recon.run_recon_batch(db_conn, PROFILE)
    mock_discover.assert_not_called()
    assert result["new_discoveries"] == 0


def test_run_recon_batch_reports_zero_result_signals_without_a_claude_search_coverage_concept(db_conn):
    """Regression for a real 2026-09-11 run: the OLD claude-tool-loop search spent ~10 minutes
    and real subscription usage but returned zero kept listings with no explanation. The new
    deterministic path replaces that with its own self-explanatory signals: companies_polled,
    search_queries_run, search_blocked, new_companies_discovered -- never silent about why."""
    with patch("app.workers.recon.board_sourcing.poll_known_boards", return_value=_NO_POLL), \
         patch(
             "app.workers.recon.board_sourcing.discover_new_companies",
             return_value={"new_companies": [], "queries_run": 2, "blocked": True},
         ):
        result = recon.run_recon_batch(db_conn, PROFILE)
    assert result["new_listings_sourced"] == 0
    assert result["companies_polled"] == 0
    assert result["search_queries_run"] == 2
    assert result["search_blocked"] is True


def test_run_recon_batch_reports_progress_toward_target(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_RECON_TARGET_COUNT", "5")
    _insert_discovery_row(db_conn, "https://a.example.invalid")
    _insert_discovery_row(db_conn, "https://b.example.invalid")
    with patch("app.workers.recon.board_sourcing.poll_known_boards", return_value=_NO_POLL), \
         patch("app.workers.recon.board_sourcing.discover_new_companies", return_value=_NO_DISCOVERY):
        result = recon.run_recon_batch(db_conn, PROFILE)
    assert result["corpus_total"] == 2
    assert result["target"] == 5
    assert result["remaining"] == 3


def test_recon_module_never_imports_fit_tailoring_or_submission():
    """Structural guard, not a prompted promise: this pass must never be able to reach fit
    assessment, tailoring, or submission -- if a future edit ever adds one of those imports,
    this test catches it immediately."""
    import app.workers.recon as recon_module

    module_globals = vars(recon_module)
    for forbidden in ("fit", "tailoring", "submission", "browser_automation"):
        assert forbidden not in module_globals, f"recon.py must never import {forbidden!r}"


def test_corpus_size_counts_all_discovery_rows(db_conn):
    assert recon.corpus_size(db_conn) == 0
    _insert_discovery_row(db_conn, "https://a.example.invalid")
    _insert_discovery_row(db_conn, "https://b.example.invalid")
    assert recon.corpus_size(db_conn) == 2


def test_pattern_report_empty_corpus(db_conn):
    report = recon.pattern_report(db_conn)
    assert report["total_inspected"] == 0
    assert report["top_field_labels"] == []


def test_pattern_report_aggregates_real_data(db_conn):
    _insert_discovery_row(
        db_conn, "https://boards.greenhouse.io/acme/jobs/1",
        requires_account=0, requires_captcha=0, has_assessment=0,
        labels=["Email", "First Name", "Resume"],
    )
    _insert_discovery_row(
        db_conn, "https://jobs.lever.co/other/2",
        requires_account=1, requires_captcha=0, has_assessment=1,
        labels=["Email", "Veteran Status"],
    )
    report = recon.pattern_report(db_conn)
    assert report["total_inspected"] == 2
    assert report["distinct_domains"] == 2
    assert report["pct_requires_account"] == 50.0
    assert report["pct_has_assessment_or_declaration"] == 50.0
    assert report["pct_requires_captcha"] == 0.0
    top_labels = dict(report["top_field_labels"])
    assert top_labels["Email"] == 2  # appeared in both listings
    assert top_labels["Veteran Status"] == 1


def test_pattern_report_tracks_blocked_reasons(db_conn):
    _insert_discovery_row(db_conn, "https://a.example.invalid", blocked_reason="login required: x")
    _insert_discovery_row(db_conn, "https://b.example.invalid", blocked_reason="login required: x")
    _insert_discovery_row(db_conn, "https://c.example.invalid", blocked_reason="CAPTCHA present: y")
    report = recon.pattern_report(db_conn)
    assert report["blocked_reasons"] == {"login required: x": 2, "CAPTCHA present: y": 1}
