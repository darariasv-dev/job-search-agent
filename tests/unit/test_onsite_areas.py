"""app.pipeline.onsite_areas: the user's standing on-site agreement by area. Offline; the
file is redirected to tmp_path by conftest."""
import pytest

from app.pipeline import onsite_areas
from app.workers.intake import ExperienceProfile
from app.workers.sourcing import deterministic_filter

ALL = ["raleigh", "charlotte", "washington_dc", "new_jersey", "new_york_city"]


@pytest.mark.parametrize("location,area", [
    ("Raleigh, NC", "raleigh"), ("Chapel Hill, North Carolina", "raleigh"),
    ("Concord, NC", "charlotte"), ("Washington, D.C.", "washington_dc"), ("McLean, VA", "washington_dc"),
    ("Livingston, NJ / New York, NY", "new_jersey"), ("New York, NY", "new_york_city"), ("New York City", "new_york_city"),
    ("San Francisco, CA", None), ("Seattle, WA", None), ("", None), ("Washington State", None),
])
def test_area_matching(location, area):
    onsite_areas.save(ALL)
    assert onsite_areas.agreed_area_for(location) == area


def test_nothing_matches_until_the_user_saves_areas():
    assert onsite_areas.agreed_area_for("Raleigh, NC") is None


def test_an_onsite_role_in_an_agreed_area_passes_and_elsewhere_still_needs_per_role_agreement():
    onsite_areas.save(["new_jersey"])
    profile = ExperienceProfile(state_of_residence="North Carolina")
    assert deterministic_filter(profile, {"arrangement": "on-site", "location": "Livingston, NJ", "application_link": "a"})[0] is True
    keep, reason = deterministic_filter(profile, {"arrangement": "on-site", "location": "Austin, TX", "application_link": "b"})
    assert keep is False and "--kind onsite" in reason


def test_save_rejects_an_unknown_area():
    with pytest.raises(ValueError):
        onsite_areas.save(["boston"])


def test_examplecable_style_nyc_location_matches():
    onsite_areas.save(["new_york_city"])
    assert onsite_areas.agreed_area_for("NY - New York 100 Example Ave Floor 12") == "new_york_city"
    assert onsite_areas.agreed_area_for("NY - Rochester") is None
