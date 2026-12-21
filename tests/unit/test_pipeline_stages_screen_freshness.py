"""Section C4: stages.screen() surfaces
app.workers.verification.classify_freshness on every screened listing (fresh /
evergreen_suspect past 120 days / unknown_posted_date), not just at the 45-day discovery-age
reject gate (app.workers.sourcing.deterministic_filter already applies that separately)."""
from datetime import datetime, timedelta, timezone

from app.pipeline import stages
from app.workers import verification
from app.pipeline.records import ListingRef
from app.workers.intake import ExperienceProfile


def _now():
    """The clock screen() itself reads. tests/conftest.py pins verification's "now" to
    2026-09-15, so an age counted back from the real clock drifts: from 2026-12-05 on, "200
    days ago" was only 119 days before the pinned date and read as fresh."""
    return verification.datetime.now(timezone.utc)


def _profile():
    return ExperienceProfile(resume_text="", state_of_residence="CA", max_office_days_per_week=5)


def _ref(published_at):
    return ListingRef(
        employer="Acme", provider="greenhouse", board_token="acme", provider_job_id="1",
        source_url="https://job-boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://job-boards.greenhouse.io/acme/jobs/1",
        title="Product Manager", location_raw="Remote", retrieved_at="2026-09-12T00:00:00Z",
        published_at=published_at,
        listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]},
    )


def test_screen_flags_fresh_listing():
    recent = (_now() - timedelta(days=10)).isoformat()
    [screened] = stages.screen([_ref(recent)], _profile())
    assert screened.freshness == "fresh"


def test_screen_flags_evergreen_suspect_past_120_days():
    old = (_now() - timedelta(days=200)).isoformat()
    [screened] = stages.screen([_ref(old)], _profile())
    assert screened.freshness == "evergreen_suspect"


def test_screen_flags_unknown_posted_date_when_missing():
    [screened] = stages.screen([_ref(None)], _profile())
    assert screened.freshness == "unknown_posted_date"
