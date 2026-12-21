"""app.pipeline.eligibility_gates.clearance_screen: the owner's clearance rule (2026-11-18).
Synthetic text modelled on real posting wording (no company names). Offline, deterministic."""
import pytest

from app.pipeline.eligibility_gates import (CATEGORY_ACTIVE, CATEGORY_NONE, CATEGORY_PUBLIC_TRUST, CATEGORY_SPONSOR,
                                            CATEGORY_UNKNOWN, ELIGIBLE, INELIGIBLE, NEEDS_VERIFICATION,
                                            clearance_screen)

INELIGIBLE_TEXT = [
    "Clearance: Must hold an active Secret clearance (minimum) with the ability to upgrade to TS/SCI.",
    "Required Qualifications Onsite 5 days a week. Active Secret Clearance (or the ability to maintain one) is required;"
    " Interim Secret will not be considered.",
    "Clearance Requirement: Active TS/SCI with Polygraph",
    "Must-Have: Active TOP SECRET security clearance (TS/SCI eligibility preferred). 6+ years in product management.",
    "Candidates must currently hold a Top Secret clearance.",
    "This role is open to previously cleared personnel only.",
    "You must have an active clearance that is maintained from day one.",
]
SPONSOR_TEXT = [
    "Must be able to obtain a Secret Clearance. Willing to travel up to 50% of the time.",
    "What We Require: Active US Security clearance or eligibility and willingness to obtain a US Security clearance.",
    "Remote (DC area preferred) | Active Security Clearance or Security Clearance Eligibility | HQ: CA",
    "US Citizenship Required / No Active Clearance Required. You must be a US citizen and eligible to obtain a"
    " US Government security clearance.",
    "Some positions may also require eligibility to obtain and maintain a US Government security clearance."
    " Any active clearance requirement will be listed in the role.",
    "We will sponsor your security clearance after a conditional offer.",
]
VERIFY_TEXT = [
    "This position may require an active TS/SCI Clearance. Current clearance holders are strongly encouraged to"
    " apply. If you don't currently hold a clearance, we still want to hear from you.",
    "What Would be Nice to Have\nActive security clearance\nApplicable experience across Cloud environments.",
    "Clearance: Active Secret clearance is strongly preferred; TS/SCI and polygraph a plus.",
    "Clearance Requirements: Active Secret or TS/SCI eligible.",
    "Security clearance.",
]


@pytest.mark.parametrize("text", INELIGIBLE_TEXT)
def test_existing_or_active_clearance_is_ineligible(text):
    r = clearance_screen(text)
    assert r["decision"] == INELIGIBLE and r["category"] == CATEGORY_ACTIVE and r["existing_mandatory"] == "Yes"
    assert r["quotes"]


@pytest.mark.parametrize("text", SPONSOR_TEXT)
def test_able_to_obtain_or_either_or_is_sponsorship_possible(text):
    r = clearance_screen(text)
    assert r["decision"] == ELIGIBLE and r["category"] == CATEGORY_SPONSOR and r["sponsorship"] == "Yes"


@pytest.mark.parametrize("text", VERIFY_TEXT)
def test_conditional_preferred_or_bare_wording_needs_verification(text):
    r = clearance_screen(text)
    assert r["decision"] == NEEDS_VERIFICATION and r["category"] == CATEGORY_UNKNOWN


def test_nice_to_have_heading_in_flattened_html_still_counts_as_preferred():
    text = ("planning artifacts What You Must Have Ability to obtain TS/SCI 5+ years of agile experience "
            "What Would be Nice to Have Active security clearance Applicable experience across Cloud development")
    assert clearance_screen(text)["decision"] == NEEDS_VERIFICATION


def test_public_trust_is_not_a_classified_clearance():
    r = clearance_screen("Selected candidates must be able to obtain a Public Trust determination.")
    assert r["decision"] == ELIGIBLE and r["category"] == CATEGORY_PUBLIC_TRUST
    r = clearance_screen("Must hold an active Public Trust.")
    assert r["decision"] == NEEDS_VERIFICATION   # existing Public Trust: owner decides


def test_no_clearance_wording_depends_on_government_signals():
    plain = "We build payroll software for small businesses. Requirements: 2+ years of product experience."
    assert clearance_screen(plain)["category"].startswith(CATEGORY_NONE)
    assert clearance_screen(plain, title="Product Manager, Federal Programs")["decision"] == NEEDS_VERIFICATION
    assert clearance_screen(plain, employer="Acme Defense", gov_employers=("acme defense",))["decision"] == NEEDS_VERIFICATION
    assert clearance_screen(plain, title="Artificial Intelligence Specialist")["category"].startswith(CATEGORY_NONE)


def test_hr_boilerplate_is_not_a_government_signal():
    text = ("Product analyst for consumer apps. We participate in E-Verify with the Department of Homeland Security. "
            "DoD SkillBridge participants are not eligible. We comply with applicable federal, state and local laws.")
    assert clearance_screen(text)["category"].startswith(CATEGORY_NONE)


def test_non_security_uses_of_clearance_are_ignored():
    text = "Handle trademark strategy, asset and font clearance, rights of publicity."
    assert clearance_screen(text)["category"].startswith(CATEGORY_NONE)


def test_html_entities_and_tags_are_read_as_text():
    text = "<p>Clearance:&nbsp;<strong>Must hold an active&nbsp;Secret clearance</strong></p>"
    assert clearance_screen(text)["decision"] == INELIGIBLE
