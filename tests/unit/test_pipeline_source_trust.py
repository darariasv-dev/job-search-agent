from unittest.mock import patch

from app.pipeline import stages
from app.tools import job_boards


def test_known_aggregator_slug_yields_zero_refs():
    """Section B0.4 (2026-09-12): "jobgether" (a real, confirmed job-matching aggregator that
    republishes third-party roles through its own Lever company slug -- 4,128 listings
    spanning unrelated roles/countries) must never become a source, even though its links
    pass source_trust.classify_source's host check cleanly (lever.co is a verified ATS
    domain)."""
    raw_listings = [{"employer": "jobgether", "title": "Product Manager", "application_link": "https://jobs.lever.co/jobgether/1"}]
    refs = stages._raw_listings_to_refs(raw_listings, "jobgether", provider="lever")
    assert refs == []


def test_source_trust_rejects_a_raw_aggregator_domain_link():
    raw_listings = [{"employer": "Acme", "title": "Product Manager", "application_link": "https://www.linkedin.com/jobs/view/123"}]
    refs = stages._raw_listings_to_refs(raw_listings, "acme", provider="greenhouse")
    assert refs == []


def test_source_trust_keeps_a_verified_ats_link():
    raw_listings = [{"employer": "Acme", "title": "Product Manager", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"}]
    refs = stages._raw_listings_to_refs(raw_listings, "acme", provider="greenhouse")
    assert len(refs) == 1


def test_discover_live_multi_spans_greenhouse_and_lever_with_correct_provider_labels():
    gh_result = job_boards.BoardFetchResult(
        status="ok", http_status=200,
        listings=[{"employer": "Acme", "title": "AI Product Manager", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"}],
    )
    lever_result = job_boards.BoardFetchResult(
        status="ok", http_status=200,
        listings=[{"employer": "beta", "title": "AI Product Manager", "application_link": "https://jobs.lever.co/beta/1"}],
    )
    with patch.object(job_boards, "fetch_greenhouse_board_status", return_value=gh_result), \
         patch.object(job_boards, "fetch_lever_board_status", return_value=lever_result):
        refs, board_results = stages.discover_live_multi([("greenhouse", "acme"), ("lever", "beta")])

    assert len(refs) == 2
    by_provider = {r.provider: r for r in refs}
    assert by_provider["greenhouse"].employer == "Acme"
    assert by_provider["lever"].employer == "beta"
    assert board_results[("greenhouse", "acme")].status == "ok"
    assert board_results[("lever", "beta")].status == "ok"


def test_discover_live_multi_excludes_the_known_aggregator_slug():
    lever_result = job_boards.BoardFetchResult(
        status="ok", http_status=200,
        listings=[{"employer": "jobgether", "title": "Product Manager", "application_link": "https://jobs.lever.co/jobgether/1"}],
    )
    with patch.object(job_boards, "fetch_lever_board_status", return_value=lever_result):
        refs, _ = stages.discover_live_multi([("lever", "jobgether")])
    assert refs == []


def test_discover_live_multi_spans_workday_too():
    workday_result = job_boards.BoardFetchResult(
        status="ok", http_status=200,
        listings=[{
            "employer": "learnco", "title": "Principal Solutions Portfolio Lead, AI",
            "application_link": "https://learnco.wd1.myworkdayjobs.com/en-US/Careers/job/1",
        }],
    )
    with patch.object(job_boards, "fetch_workday_board_status", return_value=workday_result):
        refs, board_results = stages.discover_live_multi([
            ("workday", "learnco.wd1.myworkdayjobs.com/learnco/Careers"),
        ])
    assert len(refs) == 1
    assert refs[0].provider == "workday"
    assert refs[0].employer == "learnco"
    assert board_results[("workday", "learnco.wd1.myworkdayjobs.com/learnco/Careers")].status == "ok"


def test_discover_live_multi_spans_ashby_too():
    ashby_result = job_boards.BoardFetchResult(
        status="ok", http_status=200,
        listings=[{"employer": "lawco", "title": "Associate Product Manager (AI)", "application_link": "https://jobs.ashbyhq.com/lawco/1/application"}],
    )
    with patch.object(job_boards, "fetch_ashby_board_status", return_value=ashby_result):
        refs, board_results = stages.discover_live_multi([("ashby", "lawco")])
    assert len(refs) == 1
    assert refs[0].provider == "ashby"
    assert refs[0].employer == "lawco"
    assert board_results[("ashby", "lawco")].status == "ok"
