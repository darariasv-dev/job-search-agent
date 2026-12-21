from app.workers.source_trust import (
    SOURCE_EMPLOYER_UNVERIFIED,
    SOURCE_REJECTED,
    SOURCE_VERIFIED_ATS,
    classify_source,
)


def test_greenhouse_domain_is_verified_ats():
    tier, _ = classify_source("https://boards-api.greenhouse.io/v1/boards/acme/jobs/123")
    assert tier == SOURCE_VERIFIED_ATS


def test_lever_domain_is_verified_ats():
    tier, _ = classify_source("https://jobs.lever.co/acme/abc123")
    assert tier == SOURCE_VERIFIED_ATS


def test_workday_domain_is_verified_ats():
    tier, _ = classify_source("https://acme.myworkdayjobs.com/careers/job/123")
    assert tier == SOURCE_VERIFIED_ATS


def test_linkedin_is_rejected():
    tier, reason = classify_source("https://www.linkedin.com/jobs/view/123")
    assert tier == SOURCE_REJECTED
    assert "linkedin.com" in reason


def test_indeed_is_rejected():
    tier, _ = classify_source("https://www.indeed.com/viewjob?jk=abc")
    assert tier == SOURCE_REJECTED


def test_subdomain_of_aggregator_is_still_rejected():
    tier, _ = classify_source("https://jobs.indeed.com/some-role")
    assert tier == SOURCE_REJECTED


def test_unknown_domain_is_employer_unverified():
    tier, reason = classify_source("https://careers.acmewidgets.com/job/123")
    assert tier == SOURCE_EMPLOYER_UNVERIFIED
    assert "acmewidgets.com" in reason


def test_missing_link_is_rejected():
    tier, _ = classify_source("")
    assert tier == SOURCE_REJECTED


def test_malformed_link_is_rejected():
    tier, _ = classify_source("not-a-url")
    assert tier == SOURCE_REJECTED


def test_example_invalid_fixture_domain_is_unverified_not_rejected():
    """Regression guard: the Phase 2 fixture listings all use example.invalid links
    (app/workers/fixtures/mock_listings.json) -- classify_source must never reject them, or
    ingest_listings would silently start excluding every fixture listing."""
    tier, _ = classify_source("https://example.invalid/careers/fix-001")
    assert tier == SOURCE_EMPLOYER_UNVERIFIED
