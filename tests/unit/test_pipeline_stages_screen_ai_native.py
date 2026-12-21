"""Section B0.2 (2026-09-12): an unqualified core-role title (e.g. bare "Product Manager")
at a KNOWN ai_native employer should pass the domain-signal check without a title/snippet
domain word, per data/boards.yaml's ai_native tag -- but only for employers actually
registered as such. That is the exact real case that exposed this need ("Product Manager -
Canvasly Weave" -- a generic PM title on an employer NOT tagged ai_native here, so it still needs
a real domain signal, which it lacks within a plain title)."""
from app.pipeline import stages
from app.pipeline.records import ListingRef
from app.workers.intake import ExperienceProfile


def _profile():
    return ExperienceProfile(resume_text="", state_of_residence="CA", max_office_days_per_week=5)


def _ref(title, provider="greenhouse", board_token="acme"):
    return ListingRef(
        employer="Acme", provider=provider, board_token=board_token, provider_job_id="1",
        source_url="https://job-boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://job-boards.greenhouse.io/acme/jobs/1",
        title=title, location_raw="Remote", retrieved_at="2026-09-12T00:00:00Z",
        listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]},
    )


def test_unqualified_title_passes_domain_check_at_registered_ai_native_employer():
    ai_native_map = {("greenhouse", "genaico"): True}
    ref = _ref("Product Manager", board_token="genaico")
    [screened] = stages.screen([ref], _profile(), ai_native_map=ai_native_map)
    assert screened.matcher_score == 1.0
    assert any("ai_native" in r for r in screened.matcher_reasons)


def test_unqualified_title_still_needs_domain_signal_at_a_company_which_is_not_registered_ai_native():
    ai_native_map = {("greenhouse", "canvasly"): False}
    ref = _ref("Product Manager - Canvasly Weave", board_token="canvasly")
    [screened] = stages.screen([ref], _profile(), ai_native_map=ai_native_map)
    assert screened.screen_decision == "unresolved"
    assert screened.matcher_score == 0.5


def test_no_ai_native_map_never_grants_a_waiver():
    ref = _ref("Product Manager", board_token="genaico")
    [screened] = stages.screen([ref], _profile())
    assert screened.screen_decision == "unresolved"
