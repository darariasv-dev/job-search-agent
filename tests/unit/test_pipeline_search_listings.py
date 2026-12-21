"""The `search` command's own filter: discovery + screen only,
zero model calls, deliberately NOT stages.screen() -- search wants family A/B "any band"
(open/unclear/closed all included) and a broader remote-eligibility check (unresolved/
ambiguous remote is INCLUDED, never excluded) since it's a discovery tool, not a real-spend
gate."""
from datetime import datetime, timedelta, timezone

from app.pipeline import stages
from app.pipeline.records import ListingRef

# Relative to today: a fixed date silently aged past max_age_days as the calendar moved
# (this suite started failing on 2026-10-01 for exactly that reason).
_RECENT = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()


def _ref(title, employer="Acme", provider="greenhouse", board_token="acme", location="Remote",
         arrangement="remote", remote_eligible_locations=None, posted_at=_RECENT,
         full_description_plain="", country=None):
    return ListingRef(
        employer=employer, provider=provider, board_token=board_token, provider_job_id="1",
        source_url="https://job-boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://job-boards.greenhouse.io/acme/jobs/1",
        title=title, location_raw=location, retrieved_at="2026-09-12T00:00:00Z",
        published_at=posted_at,
        listing_metadata={
            "arrangement": arrangement,
            "remote_eligible_locations": remote_eligible_locations if remote_eligible_locations is not None else ["any"],
            "full_description_plain": full_description_plain,
            "country": country,
        },
    )


METRO_MAP = {("greenhouse", "acme"): "remote"}
AI_NATIVE_MAP = {}


def test_closed_band_title_is_included_unlike_screen():
    ref = _ref("Principal Solutions Engineer")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert len(results) == 1
    assert results[0].family == "B"
    assert results[0].band == "closed"


def test_non_family_title_is_excluded():
    ref = _ref("Warehouse Associate")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert results == []


def test_non_us_country_is_excluded():
    ref = _ref("Solutions Engineer", location="Remote - Germany", country="Germany")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert results == []


def test_family_filter_restricts_to_requested_family():
    refs = [_ref("Solutions Engineer"), _ref("Product Manager")]
    results = stages.search_listings(refs, METRO_MAP, AI_NATIVE_MAP, "North Carolina", families=("A",))
    assert len(results) == 1
    assert results[0].family == "A"


def test_remote_unresolved_is_included_never_excluded():
    """An ambiguous "Remote" string with no explicit scope is deliberately INCLUDED for
    search -- unlike assess_live's eligibility gate, which correctly leaves it unresolved and
    never spends a real call on it. search is a discovery tool, not a spend gate."""
    ref = _ref("Solutions Engineer", arrangement="remote_unclear", remote_eligible_locations=[])
    results = stages.search_listings(refs=[ref], metro_map={}, ai_native_map=AI_NATIVE_MAP, candidate_state="North Carolina", metros={"raleigh"})
    assert len(results) == 1


def test_state_scoped_remote_excluding_candidate_state_is_excluded_when_metro_also_excludes():
    ref = _ref("Solutions Engineer", remote_eligible_locations=["California", "New York"])
    results = stages.search_listings([ref], {}, AI_NATIVE_MAP, "North Carolina", metros={"raleigh"})
    assert results == []


def test_state_scoped_remote_including_candidate_state_is_included():
    ref = _ref("Solutions Engineer", remote_eligible_locations=["North Carolina", "Ohio"])
    results = stages.search_listings([ref], {}, AI_NATIVE_MAP, "North Carolina", metros={"raleigh"})
    assert len(results) == 1


def test_metro_match_includes_regardless_of_remote_scope():
    ref = _ref("Solutions Engineer", arrangement="onsite", remote_eligible_locations=[])
    results = stages.search_listings([ref], {("greenhouse", "acme"): "raleigh"}, AI_NATIVE_MAP, "North Carolina", metros={"raleigh"})
    assert len(results) == 1


def test_metro_all_includes_every_metro():
    ref = _ref("Solutions Engineer", arrangement="onsite", remote_eligible_locations=[])
    results = stages.search_listings([ref], {("greenhouse", "acme"): "washington"}, AI_NATIVE_MAP, "North Carolina", metros=None)
    assert len(results) == 1


def test_too_old_is_excluded():
    ref = _ref("Solutions Engineer", posted_at="2020-01-01T00:00:00+00:00")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina", max_age_days=30)
    assert results == []


def test_unknown_age_is_never_excluded():
    ref = _ref("Solutions Engineer", posted_at=None)
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina", max_age_days=30)
    assert len(results) == 1
    assert results[0].age_days is None


def test_below_salary_floor_with_known_salary_is_excluded():
    ref = _ref("Solutions Engineer", full_description_plain="This role pays $50,000 - $60,000 annually.")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina", min_salary=80000)
    assert results == []


def test_above_salary_floor_with_known_salary_is_included():
    ref = _ref("Solutions Engineer", full_description_plain="This role pays $90,000 - $120,000 annually.")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina", min_salary=80000)
    assert len(results) == 1
    assert results[0].salary_max == 120000


def test_unknown_salary_is_never_excluded_by_the_floor():
    ref = _ref("Solutions Engineer", full_description_plain="")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina", min_salary=80000)
    assert len(results) == 1
    assert results[0].salary_max is None


def test_ai_signal_and_ai_native_are_both_reported():
    ref_signal = _ref("AI Solutions Engineer")
    ref_native = _ref("Solutions Engineer", board_token="genai-co")
    results = stages.search_listings(
        [ref_signal, ref_native], {}, {("greenhouse", "genai-co"): True}, "North Carolina",
    )
    by_title = {r.title: r for r in results}
    assert by_title["AI Solutions Engineer"].has_domain_signal is True
    assert by_title["Solutions Engineer"].is_ai_native is True
    assert by_title["Solutions Engineer"].has_domain_signal is False


def test_workday_relative_age_is_used_for_the_max_age_filter_and_flagged_approximate():
    fresh = _ref("Product Manager", provider="workday", board_token="acme.wd1", posted_at=None)
    fresh.listing_metadata["age_days_approx"] = 3
    stale = _ref("Product Manager", provider="workday", board_token="acme.wd1", posted_at=None)
    stale.listing_metadata["age_days_approx"] = 45
    results = stages.search_listings([fresh, stale], {("workday", "acme.wd1"): "remote"}, AI_NATIVE_MAP, "North Carolina", max_age_days=30)
    assert len(results) == 1
    assert results[0].age_days == 3
    assert results[0].age_is_approximate is True


def test_exact_posted_at_is_never_marked_approximate():
    ref = _ref("Solutions Engineer")
    ref.listing_metadata["age_days_approx"] = 99
    [result] = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina", max_age_days=30)
    assert result.age_is_approximate is False
    assert result.age_days is not None and result.age_days < 30


def test_listing_metro_recognizes_target_cities_and_nothing_else():
    assert stages.listing_metro("NY - New York 100 Example Ave") is None
    assert stages.listing_metro("US-GA-Atlanta") is None
    assert stages.listing_metro("Raleigh, NC") == "raleigh"
    assert stages.listing_metro("Chapel Hill, North Carolina") == "raleigh"
    assert stages.listing_metro("Concord, NC") == "charlotte"
    assert stages.listing_metro("Washington, D.C.") == "washington"
    assert stages.listing_metro("Arlington, VA") == "washington"
    assert stages.listing_metro(None) is None


def test_listing_own_city_overrides_the_board_metro_tag():
    examplecable = _ref("Sr. Product Manager (Reporting)", provider="workday", board_token="examplecable",
                   location="NY - New York 100 Example Ave Floor 12", arrangement="onsite", remote_eligible_locations=[])
    examplerealty = _ref("Senior Product Manager, Lease Accounting", provider="workday", board_token="examplerealty",
                  location="US-GA-Atlanta", arrangement="onsite", remote_eligible_locations=[])
    metro_map = {("workday", "examplecable"): "raleigh", ("workday", "examplerealty"): "washington"}
    # --metro raleigh: the board says Raleigh, the posting says New York -> excluded.
    assert stages.search_listings([examplecable], metro_map, AI_NATIVE_MAP, "North Carolina", metros={"raleigh"}) == []
    assert stages.search_listings([examplerealty], metro_map, AI_NATIVE_MAP, "North Carolina", metros={"washington"}) == []
    # --metro all: still included, but the label shows the posting's own city.
    results = stages.search_listings([examplecable, examplerealty], metro_map, AI_NATIVE_MAP, "North Carolina", metros=None)
    by_board = {r.board_token: r for r in results}
    assert set(by_board) == {"examplecable", "examplerealty"}
    assert by_board["examplecable"].location_label == "onsite - NY - New York 100 Example Ave Floor 12 (board: raleigh)"
    assert by_board["examplerealty"].location_label == "onsite - US-GA-Atlanta (board: washington)"
    assert by_board["examplecable"].metro == "raleigh"  # board tag is the only metro available, shown as such


def test_names_specific_us_place_distinguishes_a_real_city_from_a_placeholder():
    assert stages.names_specific_us_place("NY - New York 100 Example Ave Floor 12") is True
    assert stages.names_specific_us_place("US-GA-Atlanta") is True
    assert stages.names_specific_us_place("Austin, Texas") is True
    assert stages.names_specific_us_place("Multiple Locations") is False
    assert stages.names_specific_us_place("") is False
    assert stages.names_specific_us_place(None) is False
    assert stages.names_specific_us_place("in the office or at home") is False  # lowercase "in"/"or" are not state codes


def test_raleigh_onsite_listing_matches_metro_raleigh_regardless_of_board_tag():
    ref = _ref("Product Manager", location="Raleigh, NC", arrangement="onsite", remote_eligible_locations=[])
    results = stages.search_listings([ref], {("greenhouse", "acme"): "remote"}, AI_NATIVE_MAP, "North Carolina", metros={"raleigh"})
    assert len(results) == 1
    assert results[0].metro == "raleigh"
    assert results[0].location_label == "onsite - Raleigh, NC"


def test_board_tag_is_only_a_fallback_when_the_listing_names_no_city():
    ref = _ref("Product Manager", location="Multiple Locations", arrangement="onsite", remote_eligible_locations=[])
    results = stages.search_listings([ref], {("greenhouse", "acme"): "charlotte"}, AI_NATIVE_MAP, "North Carolina", metros={"charlotte"})
    assert len(results) == 1
    assert results[0].metro == "charlotte"
    assert results[0].location_label == "onsite - Multiple Locations (board: charlotte)"


def test_remote_labels():
    [r1] = stages.search_listings([_ref("Product Manager", arrangement="remote")], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    [r2] = stages.search_listings([_ref("Product Manager", arrangement="remote_unclear", remote_eligible_locations=[])], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert r1.location_label == "remote"
    assert r2.location_label == "remote (unclear scope)"


def test_workday_age_is_derived_from_relative_text_when_the_cached_dict_predates_the_key():
    """A board cached before age_days_approx existed still carries Workday's own relative
    text; the ref conversion derives the age from it at read time rather than reading
    "unknown" for the rest of the cache TTL."""
    raw = [{
        "employer": "examplecable", "title": "Sr. Product Manager (Reporting)",
        "application_link": "https://examplecable.wd115.myworkdayjobs.com/en-US/ExampleCable_Careers/job/x/Sr-PM_R1",
        "location": "NY - New York", "arrangement": "onsite", "remote_eligible_locations": [],
        "posted_at": None, "posted_at_relative": "Posted Yesterday",
    }]
    [ref] = stages._raw_listings_to_refs(raw, "examplecable.wd115.myworkdayjobs.com/examplecable/ExampleCable_Careers", provider="workday")
    assert ref.listing_metadata["age_days_approx"] == 1
    results = stages.search_listings([ref], {}, {}, "North Carolina", max_age_days=30)
    assert len(results) == 1
    assert results[0].age_days == 1
    assert results[0].age_is_approximate is True


def test_missing_candidate_state_never_widens_a_state_scoped_remote_listing():
    """An empty candidate_state must not match every state string (the "" substring is in
    everything) -- a state-scoped remote listing stays excluded until the state is known."""
    ref = _ref("Solutions Engineer", remote_eligible_locations=["California", "New York"])
    results = stages.search_listings([ref], {}, AI_NATIVE_MAP, "", metros={"raleigh"})
    assert results == []


# Release 1 / S1.2, S1.3, S1.5 -----------------------------------------------------------

def test_adjacent_title_is_included_and_flagged():
    ref = _ref("Customer Engineer")
    results = stages.search_listings([ref], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert len(results) == 1
    assert results[0].is_adjacent is True
    assert results[0].family == "B"


def test_core_title_is_not_flagged_adjacent():
    [r] = stages.search_listings([_ref("Solutions Engineer")], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert r.is_adjacent is False


def test_description_text_is_kept_on_the_row_when_the_list_endpoint_had_it():
    [r] = stages.search_listings([_ref("Solutions Engineer", full_description_plain="Full posting text here.")], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert r.description_text == "Full posting text here."


def test_default_age_window_is_45_days():
    from datetime import timedelta, timezone
    from app.workers import verification  # same (test-frozen) clock search_listings ages against
    forty_days_ago = (verification.datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    [r] = stages.search_listings([_ref("Solutions Engineer", posted_at=forty_days_ago)], METRO_MAP, AI_NATIVE_MAP, "North Carolina")
    assert r.age_days == 40


def test_listing_metro_reads_policy_localities_and_matches_whole_words():
    assert stages.listing_metro("New York, NY") is None          # "York" must not fire inside "New York"
    assert stages.listing_metro("York, SC") == "charlotte"
    assert stages.listing_metro("Bowie, MD") == "washington"
    assert stages.listing_metro("Washington, DC") == "washington"
    assert stages.listing_metro("Arlington, VA") == "washington"
    assert stages.listing_metro("Chapel Hill, NC") == "raleigh"
    assert stages.listing_metro("DCA area") is None               # "DC" only as a whole word
    assert stages.listing_metro("Remote") is None


def test_load_metro_localities_reads_the_policy_file():
    from app.tools import policy_files
    loc = policy_files.load_metro_localities()
    assert set(loc) == {"raleigh", "charlotte", "washington"}
    assert "Bowie" in loc["washington"] and "Gastonia" in loc["charlotte"]
    assert policy_files.load_target_metros() == ("raleigh", "charlotte", "washington")


def test_local_coverage_report_counts_local_rows_and_top_titles():
    metro_map = {("greenhouse", "acme"): "raleigh", ("greenhouse", "rem"): "remote"}
    refs = [
        _ref("Solutions Engineer", location="Raleigh, NC", arrangement="onsite", remote_eligible_locations=[]),
        _ref("Customer Engineer", location="Durham, NC", arrangement="onsite", remote_eligible_locations=[]),
        _ref("Warehouse Associate", location="Raleigh, NC", arrangement="onsite", remote_eligible_locations=[]),
        _ref("Solutions Engineer", location="Seattle, WA", arrangement="onsite", remote_eligible_locations=[]),
        _ref("Solutions Engineer", board_token="rem"),  # remote board -- excluded from the metro report
    ]
    for i, r in enumerate(refs):
        r.canonical_url = f"https://job-boards.greenhouse.io/x/jobs/{i}"
    report = stages.local_coverage_report(refs, metro_map, {}, "North Carolina")
    assert report["metro_board_count"] == 1
    assert [r.title for r in report["local_core"]] == ["Solutions Engineer"]
    assert sorted(r.title for r in report["local_with_adjacent"]) == ["Customer Engineer", "Solutions Engineer"]
    assert report["top_titles"][0] == ["Solutions Engineer", 2]
    assert len(report["top_titles"]) <= 20


def test_non_east_us_territory_is_dropped_east_coast_only():
    """Rule: East Coast only -- a West/Central sales-territory role is out
    even when the listing says 'Remote - United States'; East-side names are not mistaken."""
    assert stages.names_non_east_territory("Associate Solutions Engineer - Mixed Industries (West)", "Remote - United States")
    assert stages.names_non_east_territory("Solutions Engineering Manager, Central", "Remote")
    assert stages.names_non_east_territory("Solutions Consultant - West Coast", None)
    assert not stages.names_non_east_territory("Forward Deployed Engineer - US East Coast", "Remote")
    assert not stages.names_non_east_territory("Product Manager", "West End, NC")
    assert not stages.names_non_east_territory("Product Manager, Central Virginia", None)
    assert not stages.names_non_east_territory("Product Manager", "Charleston, West Virginia")
