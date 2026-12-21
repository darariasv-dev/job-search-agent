from app.pipeline import route_taxonomy
from app.workers import source_trust


def test_verified_ats_supported_provider_routes_to_playwright_form_fill():
    route, reason = route_taxonomy.classify_route("greenhouse", source_trust.SOURCE_VERIFIED_ATS)
    assert route == route_taxonomy.ROUTE_PLAYWRIGHT_FORM_FILL


def test_lever_and_ashby_route_to_playwright_form_fill():
    for provider in ("lever", "ashby"):
        route, _ = route_taxonomy.classify_route(provider, source_trust.SOURCE_VERIFIED_ATS)
        assert route == route_taxonomy.ROUTE_PLAYWRIGHT_FORM_FILL


def test_workday_routes_to_requires_account_not_playwright_form_fill():
    """Section C item 3 (2026-09-12): Workday structurally requires an applicant account --
    a distinct funnel state from the generic automated form-fill route, even though Workday
    has a real, tested fetch adapter (app/tools/job_boards.py's workday_* functions)."""
    route, reason = route_taxonomy.classify_route("workday", source_trust.SOURCE_VERIFIED_ATS)
    assert route == route_taxonomy.ROUTE_REQUIRES_ACCOUNT
    assert "account" in reason.lower()


def test_icims_and_taleo_have_no_adapter_so_route_unsupported_not_requires_account():
    """iCIMS/Taleo are named in ACCOUNT_REQUIRED_PROVIDERS for documentation, but neither has
    a real fetch adapter -- classify_route must check adapter support BEFORE account-gating,
    so these still land on ROUTE_UNSUPPORTED_PROVIDER, never a false ROUTE_REQUIRES_ACCOUNT
    implying automation capability that doesn't exist."""
    for provider in ("icims", "taleo"):
        route, _ = route_taxonomy.classify_route(provider, source_trust.SOURCE_VERIFIED_ATS)
        assert route == route_taxonomy.ROUTE_UNSUPPORTED_PROVIDER


def test_workday_with_rejected_source_still_routes_manual_not_requires_account():
    """Source-trust rejection outranks account-gating -- never surface "create an account"
    for a link that shouldn't be trusted as a real source at all."""
    route, _ = route_taxonomy.classify_route("workday", source_trust.SOURCE_REJECTED)
    assert route == route_taxonomy.ROUTE_MANUAL_ONLY


def test_rejected_source_always_routes_manual_regardless_of_provider():
    route, reason = route_taxonomy.classify_route("greenhouse", source_trust.SOURCE_REJECTED)
    assert route == route_taxonomy.ROUTE_MANUAL_ONLY
    assert "rejected" in reason.lower()


def test_unverified_employer_domain_routes_manual_even_on_a_supported_provider():
    route, reason = route_taxonomy.classify_route("greenhouse", source_trust.SOURCE_EMPLOYER_UNVERIFIED)
    assert route == route_taxonomy.ROUTE_MANUAL_ONLY
    assert "verified_ats" in reason


def test_unsupported_provider_routes_unsupported_even_with_verified_source():
    route, reason = route_taxonomy.classify_route("manual", source_trust.SOURCE_VERIFIED_ATS)
    assert route == route_taxonomy.ROUTE_UNSUPPORTED_PROVIDER
    assert "manual" in reason


def test_classify_route_for_listing_derives_confidence_from_application_link():
    listing = {"provider": "greenhouse", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"}
    route, _ = route_taxonomy.classify_route_for_listing(listing)
    assert route == route_taxonomy.ROUTE_PLAYWRIGHT_FORM_FILL


def test_classify_route_for_listing_rejects_an_aggregator_link():
    listing = {"provider": "greenhouse", "application_link": "https://www.linkedin.com/jobs/view/123"}
    route, _ = route_taxonomy.classify_route_for_listing(listing)
    assert route == route_taxonomy.ROUTE_MANUAL_ONLY


def test_classify_route_for_listing_flags_a_real_workday_link_as_requires_account():
    listing = {"provider": "workday", "application_link": "https://learnco.wd1.myworkdayjobs.com/en-US/Careers/job/1"}
    route, _ = route_taxonomy.classify_route_for_listing(listing)
    assert route == route_taxonomy.ROUTE_REQUIRES_ACCOUNT


def test_batch_account_creation_actions_groups_by_employer_not_by_listing():
    listings = [
        {"provider": "workday", "employer": "learnco", "title": "PM A",
         "application_link": "https://learnco.wd1.myworkdayjobs.com/en-US/Careers/job/1"},
        {"provider": "workday", "employer": "learnco", "title": "PM B",
         "application_link": "https://learnco.wd1.myworkdayjobs.com/en-US/Careers/job/2"},
        {"provider": "greenhouse", "employer": "acme", "title": "PM C",
         "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
    ]
    actions = route_taxonomy.batch_account_creation_actions(listings)
    assert len(actions) == 1
    assert actions[0]["employer"] == "learnco"
    assert actions[0]["provider"] == "workday"
    assert sorted(actions[0]["listing_titles"]) == ["PM A", "PM B"]


def test_batch_account_creation_actions_excludes_non_account_gated_listings():
    listings = [{"provider": "greenhouse", "employer": "acme", "title": "PM",
                 "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"}]
    assert route_taxonomy.batch_account_creation_actions(listings) == []


def test_batch_account_creation_actions_sorted_deterministically():
    listings = [
        {"provider": "workday", "employer": "zeta", "title": "X",
         "application_link": "https://zeta.wd1.myworkdayjobs.com/en-US/Careers/job/1"},
        {"provider": "workday", "employer": "alpha", "title": "Y",
         "application_link": "https://alpha.wd1.myworkdayjobs.com/en-US/Careers/job/1"},
    ]
    actions = route_taxonomy.batch_account_creation_actions(listings)
    assert [a["employer"] for a in actions] == ["alpha", "zeta"]
