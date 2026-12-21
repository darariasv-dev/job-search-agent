from app.tools.title_matching import (
    has_domain_signal,
    is_core_role_match,
    matched_family,
    matches_role_family,
    normalize_title,
    passes_title_and_seniority_filter,
    seniority_band,
    seniority_band_open,
)


def test_normalize_title_expands_abbreviations_and_strips_punctuation():
    assert normalize_title("Sr. PM, AI Platform") == "senior product manager ai platform"


def test_normalize_title_handles_none_and_empty():
    assert normalize_title(None) == ""
    assert normalize_title("") == ""


def test_is_core_role_match_true_for_product_manager():
    assert is_core_role_match(normalize_title("Senior Product Manager, Agentic AI")) is True


def test_is_core_role_match_false_when_exclusion_token_present():
    """The exact failure mode the comma bug caused: an AI-adjacent but non-PM title must not
    match, regardless of how strong the domain signal is."""
    assert is_core_role_match(normalize_title("AI Sales Engineer, US")) is False
    assert is_core_role_match(normalize_title("AI Solutions Manager, Digital Native")) is False


def test_is_core_role_match_false_for_non_pm_titles():
    assert is_core_role_match(normalize_title("Staff AI Platform Engineer")) is False
    assert is_core_role_match(normalize_title("Data Scientist, ML")) is False


def test_is_core_role_match_true_for_product_owner_and_product_lead():
    assert is_core_role_match(normalize_title("Product Owner - Platform")) is True
    assert is_core_role_match(normalize_title("Product Lead, Growth")) is True


def test_seniority_band_closed_for_intern_director_vp_and_senior_levels():
    """Taxonomy v2 (2026-09-12): retargeted to the example candidate's ~1-3 years of experience
    -- Senior/Staff/Principal/Lead/Head of are now CLOSED (too senior), inverted from the
    earlier PM-II/Senior-targeted taxonomy."""
    assert seniority_band_open("Product Manager Intern") is False
    assert seniority_band_open("Director, Product Management") is False
    assert seniority_band_open("VP of Product") is False
    assert seniority_band_open("Senior Product Manager") is False
    assert seniority_band_open("Staff Product Manager") is False
    assert seniority_band_open("Principal Product Manager") is False
    assert seniority_band_open("Lead Product Manager") is False
    assert seniority_band_open("Head of Product") is False
    assert seniority_band_open("Forward Deployed AI Product Manager") is False


def test_seniority_band_open_for_associate_and_entry_titles():
    """Taxonomy v2: Associate Product Manager, unqualified Product Manager, Product Owner,
    Junior PM, Technical PM, Product Analyst, AI Product Analyst, and APM-program titles are
    now the target band."""
    assert seniority_band_open("Associate Product Manager") is True
    assert seniority_band_open("Product Manager") is True
    assert seniority_band_open("Product Manager I") is True
    assert seniority_band_open("Product Owner") is True
    assert seniority_band_open("Junior Product Manager") is True
    assert seniority_band_open("Technical Product Manager") is True
    assert seniority_band_open("Product Analyst") is True
    assert seniority_band_open("AI Product Analyst") is True
    assert seniority_band_open("APM Program 2027") is True


def test_seniority_band_unclear_for_product_manager_ii():
    assert seniority_band("Product Manager II") == "unclear"
    assert seniority_band_open("Product Manager II") is False  # unclear is not open


def test_seniority_band_can_be_opened_explicitly():
    assert seniority_band_open("Director, Product Management", allow_senior_leadership=True) is True


def test_has_domain_signal_from_title():
    assert has_domain_signal("AI Product Manager") is True


def test_has_domain_signal_from_description_only():
    assert has_domain_signal("Product Manager, Growth", "We build agentic AI tooling for enterprises.") is True


def test_has_domain_signal_false_when_neither_mentions_domain():
    assert has_domain_signal("Product Manager, Store Experience", "Own the in-store layout.") is False


def test_has_domain_signal_does_not_false_positive_on_html():
    """'ml' must be a real word-boundary match, not a substring of 'html'."""
    assert has_domain_signal("Product Manager", "We use HTML templates.") is False


def test_passes_title_and_seniority_filter_rejects_the_comma_bug_false_positives():
    passed, reason = passes_title_and_seniority_filter("AI Sales Engineer, US")
    assert passed is False
    passed, reason = passes_title_and_seniority_filter("AI Solutions Manager, Digital Native")
    assert passed is False


def test_passes_title_and_seniority_filter_accepts_a_real_target_title():
    """Taxonomy v2: an unqualified/Associate-level AI PM title is now in-band; the earlier
    'Senior' example from v1 is now correctly excluded -- see the closed-band test above."""
    passed, _ = passes_title_and_seniority_filter("AI Product Manager, Observability")
    assert passed is True


def test_seniority_band_classifier_closed_for_intern_director_vp_and_senior_levels():
    assert seniority_band("Product Manager Intern") == "closed"
    assert seniority_band("Director, Product Management") == "closed"
    assert seniority_band("VP of Product") == "closed"
    assert seniority_band("Senior Product Manager") == "closed"


def test_seniority_band_classifier_closed_for_avp_rvp_svp():
    """A3-minor (2026-09-12): real eval-set titles like 'AVP, Agentic Transformation Advisor'
    and 'SVP, Global Data Center Operations' fell through to 'open' before this fix."""
    assert seniority_band("AVP, Agentic Transformation Advisor") == "closed"
    assert seniority_band("RVP, Client Sales, MidMarket") == "closed"
    assert seniority_band("SVP, Global Data Center Operations") == "closed"


def test_seniority_band_classifier_closed_for_principal_staff_head_of_lead_forward_deployed():
    """Taxonomy v2 (2026-09-12): retargeted to ~1-3 years of experience -- Principal/Staff/
    Head of/Lead/Forward Deployed are now CLOSED, not the earlier 'unclear'."""
    assert seniority_band("Principal Product Manager") == "closed"
    assert seniority_band("Staff Product Manager") == "closed"
    assert seniority_band("Head of Product") == "closed"
    assert seniority_band("Lead Product Manager") == "closed"
    assert seniority_band("Forward Deployed AI Product Manager") == "closed"


def test_seniority_band_classifier_open_for_associate_and_entry_titles():
    assert seniority_band("Product Manager") == "open"
    assert seniority_band("Associate Product Manager") == "open"
    assert seniority_band("Product Manager I") == "open"
    assert seniority_band("Product Owner") == "open"
    assert seniority_band("Product Analyst") == "open"
    assert seniority_band("AI Product Analyst") == "open"


def test_seniority_band_classifier_can_be_opened_explicitly():
    assert seniority_band("Director, Product Management", allow_senior_leadership=True) == "open"


def test_platform_enterprise_would_regress_precision_even_gated_on_core_role():
    """Section A2 (2026-09-12): the request to restore 'platform'/'enterprise' "gated on
    co-occurrence with a core-role token" doesn't help -- matches_role_family already only
    calls has_domain_signal after passes_title_and_seniority_filter passed, so that gate is
    trivially satisfied by every one of the real titles that caused the original precision
    drop (they're all real Product Manager titles). Demonstrates this directly: with
    'platform' added back, these titles would match core-role-and-seniority AND carry
    'platform' -- i.e. the co-occurrence condition is already true here, proving it doesn't
    discriminate anything."""
    # Taxonomy v2 note: three of these four are now ALSO excluded on seniority alone
    # (Principal/Senior are closed) -- this test's point is specifically about the domain-
    # signal mechanism, so it checks is_core_role_match + has_domain_signal directly rather
    # than the full passes_title_and_seniority_filter gate, which now has an unrelated
    # seniority reason to reject most of these too.
    regressing_titles = [
        "Principal Product Manager, Security and Identity Platform",
        "Product Manager, Developer Platform",
        "Senior Product Manager, Cloud Platform Services",
        "Senior Product Manager, Platform",
    ]
    for title in regressing_titles:
        assert is_core_role_match(normalize_title(title)) is True  # core-role gate satisfied
        assert "platform" in normalize_title(title)  # the co-occurrence condition is trivially true
        # and none of these carry a strict ai/ml/agentic/llm signal -- confirming they're
        # correctly excluded today, and would incorrectly match if "platform" were restored
        # under a co-occurrence rule that's already guaranteed to hold.
        assert has_domain_signal(title) is False


def test_matches_role_family_requires_all_three_conditions():
    matched, _ = matches_role_family("AI Product Manager, Observability", "Own our observability platform.")
    assert matched is True

    # core role + seniority open, but no domain signal anywhere
    matched, reason = matches_role_family("Product Manager, Store Experience", "Own the in-store layout.")
    assert matched is False
    assert "domain" in reason

    # domain signal present but not a core role
    matched, reason = matches_role_family("AI Sales Engineer, US", "Sell our AI observability platform.")
    assert matched is False


# ---------------------------------------------------------------------------
# Taxonomy v3 (2026-09-12): Family B -- AI Product Engineer / Forward Deployed /
# Solutions Engineer
# ---------------------------------------------------------------------------


def test_matched_family_identifies_family_b_titles():
    for title in [
        "AI Product Engineer", "Forward Deployed Engineer", "Forward Deployed AI Engineer",
        "Solutions Engineer", "AI Solutions Engineer", "Applied AI Engineer",
        "AI Implementation Engineer",
    ]:
        assert matched_family(normalize_title(title)) == "B", title


def test_matched_family_identifies_family_a_titles():
    for title in ["Product Manager", "Associate Product Manager", "Product Owner"]:
        assert matched_family(normalize_title(title)) == "A", title


def test_matched_family_none_for_unrelated_titles():
    assert matched_family(normalize_title("Senior Software Engineer")) is None
    assert matched_family(normalize_title("Data Analyst")) is None


def test_family_b_core_role_not_excluded_by_generic_engineer_token():
    """The precedence fix: family-B titles all contain 'engineer', which is also a family-A
    exclusion token -- family-B core-role matching must win before that exclusion ever
    applies."""
    for title in ["AI Product Engineer", "Forward Deployed Engineer", "Solutions Engineer"]:
        assert is_core_role_match(normalize_title(title)) is True, title


def test_family_b_seniority_band_open_for_unqualified_and_junior_titles():
    for title in ["AI Product Engineer", "Associate AI Product Engineer", "Solutions Engineer I", "Solutions Engineer II"]:
        assert seniority_band(title, family="B") == "open", title


def test_family_b_seniority_band_unclear_for_senior_and_level_iii():
    """Taxonomy v3's own reasoning: AI startups commonly title 2-3-year engineer/FDE/SE roles
    'Senior' -- unlike family A, this is UNCLEAR here, never auto-closed; let the years gate
    decide."""
    assert seniority_band("Senior AI Product Engineer", family="B") == "unclear"
    assert seniority_band("Solutions Engineer III", family="B") == "unclear"


def test_family_b_seniority_band_closed_for_staff_principal_lead_head_of_director():
    for title in [
        "Staff AI Product Engineer", "Principal Solutions Engineer", "Lead Forward Deployed Engineer",
        "Head of Forward Deployed Engineering", "Director, Solutions Engineering",
    ]:
        assert seniority_band(title, family="B") == "closed", title


def test_passes_title_and_seniority_filter_infers_family_b_automatically():
    passed, reason = passes_title_and_seniority_filter("AI Product Engineer")
    assert passed is True
    assert "family B" in reason

    passed, _ = passes_title_and_seniority_filter("Staff AI Product Engineer")
    assert passed is False  # family B closed band


def test_matches_role_family_works_for_family_b_with_domain_signal():
    matched, _ = matches_role_family("AI Product Engineer", "Building agentic AI products.")
    assert matched is True


# Real Lever/Greenhouse titles from the 2026-09-12 search run that matched family A because
# "pm" expanded to "product manager" unconditionally -- "(PM Shift)" is a clock designation.
_REAL_PM_SHIFT_TITLES = [
    "Cookie Delivery Driver (PM Shift)",
    "Car Delivery Driver (PM Availability)",  # caught live 2026-09-13: "availability" is a time-context word; "driver" excluded
    "Shift Leader (PM Shift)",
    "Service Technician, Service Operations, Labs (PM Shift)",
    "Senior Service Technician, Service Operations, Labs (PM Shift)",
    "Associate Operations Manager, Service, Labs (PM Shift)",
]


def test_pm_next_to_shift_is_not_expanded_to_product_manager():
    for title in _REAL_PM_SHIFT_TITLES:
        normalized = normalize_title(title)
        assert "product manager" not in normalized, title
        assert matched_family(normalized) is None, title
        assert is_core_role_match(normalized) is False, title


def test_am_pm_time_words_are_not_expanded():
    assert "product manager" not in normalize_title("Warehouse Associate, AM/PM Shifts")
    assert "product manager" not in normalize_title("Overnight PM Crew")
    assert "product manager" not in normalize_title("PM Hours Available")


def test_pm_as_a_role_abbreviation_still_expands():
    assert normalize_title("Sr. PM, AI Platform") == "senior product manager ai platform"
    assert matched_family(normalize_title("PM, AI Capabilities")) == "A"
    assert matched_family(normalize_title("Senior PM - Remote Build")) == "A"


def test_shift_and_service_titles_match_no_family_through_any_token():
    for title in ("Senior Service Technician", "Cookie Delivery Driver", "Shift Leader"):
        assert matched_family(normalize_title(title)) is None, title


# Release 1 / S1.2: adjacent family-B titles are surfaced by search only.
import pytest as _pytest
from app.tools.title_matching import matched_family_or_adjacent as _mfa, normalize_title as _norm


@_pytest.mark.parametrize("title, expected", [
    ("Technical Program Manager, AI Platforms", ("B", True)),
    ("Technical Program Manager", (None, False)),
    ("AI Engineer", ("B", True)),
    ("Senior Applied AI Engineer", ("B", False)),
    ("Implementation Consultant", ("B", True)),
    ("Customer Engineer", ("B", True)),
    ("Product Operations Manager, AI", ("B", True)),
    ("Product Operations Manager", (None, False)),
    ("Cookie Delivery Driver (PM Shift)", (None, False)),
    ("Product Manager", ("A", False)),
])
def test_matched_family_or_adjacent(title, expected):
    assert _mfa(_norm(title), title) == expected


import pytest as _pytest


@_pytest.mark.parametrize("title,family", [
    ("PM Grill Cook (Full-Time) Example Main Hospital", None),
    ("Registered Nurse, Coordinator of Patient Care Services - MICU PCU - 3pm - 11 pm", None),
    ("Cookie Delivery Driver (PM Shift)", None),
    ("Technical PM, Payments", "A"),
    ("Senior PM - Growth", "A"),
    ("Product Manager", "A"),
])
def test_pm_is_product_manager_only_in_an_office_role_title(title, family):
    from app.tools import title_matching
    n = title_matching.normalize_title(title)
    assert title_matching.matched_family_or_adjacent(n, title)[0] == family


def test_payments_vocabulary_is_a_domain_signal_but_health_or_media_is_not():
    from app.tools import title_matching
    assert title_matching.has_domain_signal("Product Manager, Payments")
    assert title_matching.has_domain_signal("Product Manager", "You'll own money movement and payouts for our merchants.")
    assert title_matching.has_domain_signal("Product Manager - Issuance, Bridge", "stablecoin card issuing")
    assert not title_matching.has_domain_signal("Product Manager, Provider Data Products", "health plan members and providers")
    assert not title_matching.has_domain_signal("Product Manager, Optimization", "media streaming customers")
