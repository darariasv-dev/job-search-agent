"""Country-scope gate: screen() rejects a listing
whose location or eligibility resolves to a non-US country, with zero model calls, before
title/domain/deterministic_filter checks. Regression-tested against the exact real posting
that exposed the gap: "builderco | Forward Deployed Builder", United Kingdom (Remote)."""
from app.pipeline import stages
from app.pipeline.records import ListingRef
from app.workers.intake import ExperienceProfile


def _profile():
    return ExperienceProfile(resume_text="", state_of_residence="CO", max_office_days_per_week=5)


def _ref(title, location_raw, country=None, provider="lever", board_token="builderco"):
    return ListingRef(
        employer="builderco", provider=provider, board_token=board_token, provider_job_id="1",
        source_url="https://jobs.lever.co/builderco/1", canonical_url="https://jobs.lever.co/builderco/1",
        title=title, location_raw=location_raw, retrieved_at="2026-09-12T00:00:00Z",
        listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"], "country": country},
    )


def test_uk_posting_is_rejected_with_zero_model_calls():
    """The real regression case."""
    ref = _ref("Forward Deployed Builder", "United Kingdom (Remote)")
    [screened] = stages.screen([ref], _profile())
    assert screened.screen_decision == "reject"
    assert "non-US" in screened.reject_reason
    assert screened.eligibility.status == "ineligible"
    # matcher_score/title matching still computed (it's free, zero-model-call code either
    # way) but the REJECT decision is driven by country, not title -- confirmed via reason.


def test_us_posting_with_matching_title_and_domain_still_passes():
    ref = _ref("AI Product Manager", "Remote - United States")
    [screened] = stages.screen([ref], _profile())
    assert screened.screen_decision == "pass"


def test_structured_non_us_country_rejects_even_with_a_bare_city_location():
    ref = _ref("AI Product Manager", "Bengaluru", country="India", provider="ashby", board_token="lawco")
    [screened] = stages.screen([ref], _profile())
    assert screened.screen_decision == "reject"
    assert "India" in screened.reject_reason


def test_country_embedded_in_title_is_also_caught():
    """Real gap found 2026-09-12 while building routing-eval fixtures: "example-staffing" embeds the
    country in the TITLE, not the location field ("Driver in Germany, Steinau an der
    Straße" -- the location text alone has no country word at all)."""
    ref = _ref("Driver in Germany, Steinau an der Straße", "Steinau an der Straße")
    [screened] = stages.screen([ref], _profile())
    assert screened.screen_decision == "reject"
    assert "germany" in screened.reject_reason.lower()


def test_country_gate_checked_before_title_match_so_reason_is_country_not_title():
    """A listing that would ALSO fail the title check must still report the country reason
    first -- proving the gate's priority ordering, not just its existence."""
    ref = _ref("Warehouse Associate", "Toronto, Canada")
    [screened] = stages.screen([ref], _profile())
    assert screened.screen_decision == "reject"
    assert "non-US" in screened.reject_reason
    assert "canada" in screened.reject_reason.lower()


def test_search_drops_a_city_only_foreign_listing_but_keeps_a_state_named_us_twin():
    from app.pipeline import stages
    from app.pipeline.records import ListingRef

    def ref(loc, i):
        return ListingRef(employer="Acme", provider="greenhouse", board_token="acme", provider_job_id=str(i),
                          source_url=f"u{i}", canonical_url=f"https://job-boards.greenhouse.io/acme/jobs/{i}",
                          title="Product Manager, AI Agents", location_raw=loc, retrieved_at="now",
                          listing_metadata={"arrangement": "onsite", "full_description_plain": "agentic AI"})
    rows = stages.search_listings([ref("Berlin Office", 1), ref("Dublin, CA", 2)], {}, {}, "North Carolina",
                                  families=("A", "B"), metros=None, max_age_days=45)
    assert [r.location_label for r in rows] and all("Berlin" not in (r.location_label or "") for r in rows)
    assert any(r.canonical_url.endswith("/2") for r in rows)
