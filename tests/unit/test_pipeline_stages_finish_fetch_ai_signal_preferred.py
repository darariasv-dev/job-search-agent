"""Policy v2: AI/ML/agentic domain signal becomes a ranking
PREFERENCE, not a hard gate, for a family A/B core-role title at $80k+ base salary -- a real
"Product Manager"/"Solutions Engineer"-shaped role at that compensation band is worth a real
look even when the posting's own text never uses an AI/ML/agentic/llm word. Below the floor
(or salary unresolved), domain signal remains a hard requirement, unchanged from policy v1."""
from app.pipeline import stages
from app.pipeline.records import EligibilityInfo, SalaryInfo, ScreenedListing


def _unresolved_listing(title, salary_max=None, employer="Acme"):
    return ScreenedListing(
        employer=employer, provider="greenhouse", board_token="acme", provider_job_id="1",
        source_url="https://job-boards.greenhouse.io/acme/jobs/1",
        canonical_url="https://job-boards.greenhouse.io/acme/jobs/1",
        title=title, location_raw="Remote", retrieved_at="2026-09-12T00:00:00Z",
        listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]},
        matcher_score=0.5, matcher_reasons=["no domain signal in title -- needs description check"],
        workplace_type="remote", eligibility=EligibilityInfo(status="eligible"),
        salary=SalaryInfo(max=salary_max, confidence="explicit" if salary_max else "unresolved"),
        screen_decision="unresolved",
        reject_reason="title passes core-role/seniority but needs a description-level domain-signal check",
    )


def test_family_b_title_at_80k_plus_passes_without_any_domain_signal():
    listing = _unresolved_listing("Solutions Engineer", salary_max=95000)
    job = stages._finish_fetch(listing, "A plain description about scheduling customer calls and filing expense reports, nothing more.")
    assert job.screen_decision == "pass"
    assert job.reject_reason is None
    assert job.has_domain_signal is False


def test_family_b_title_below_80k_still_hard_rejects_without_domain_signal():
    listing = _unresolved_listing("Solutions Engineer", salary_max=70000)
    job = stages._finish_fetch(listing, "A plain description about scheduling customer calls and filing expense reports, nothing more.")
    assert job.screen_decision == "reject"
    assert "domain signal" in job.reject_reason


def test_family_b_title_with_unresolved_salary_still_hard_rejects_without_domain_signal():
    listing = _unresolved_listing("Solutions Engineer", salary_max=None)
    job = stages._finish_fetch(listing, "A plain description about scheduling customer calls and filing expense reports, nothing more.")
    assert job.screen_decision == "reject"


def test_non_family_title_at_80k_plus_still_hard_rejects_without_domain_signal():
    """The $80k+ exception is scoped to family A/B core-role titles only -- an unrelated
    title reaching this code path (unlikely via screen(), but never trusted implicitly)
    still gets no waiver."""
    listing = _unresolved_listing("Warehouse Associate", salary_max=95000)
    job = stages._finish_fetch(listing, "A plain description about scheduling customer calls and filing expense reports, nothing more.")
    assert job.screen_decision == "reject"


def test_real_domain_signal_in_description_still_passes_regardless_of_salary():
    """The $80k+ exception only matters when NO domain signal is found -- a real signal in
    the description snippet passes exactly as it always has, salary aside."""
    listing = _unresolved_listing("Solutions Engineer", salary_max=None)
    job = stages._finish_fetch(listing, "We build agentic AI systems for enterprise customers.")
    assert job.screen_decision == "pass"
    assert job.has_domain_signal is True
