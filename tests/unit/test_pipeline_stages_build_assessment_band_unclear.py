"""Policy v2: app.pipeline.stages._build_assessment must never
report a plain "eligible" status on the strength of years_gate.py's band_unclear special case
alone (years_required==3, candidate's effective computed years==2) -- the gate clears (so the
posting still reaches a real assessment and gets scored), but the FINAL status is overridden
to "band_unclear" whenever it would otherwise have come out eligible."""
from app.pipeline import stages
from app.pipeline.records import EligibilityInfo, FetchedJob, SalaryInfo, UsageRecord
from app.pipeline.scoring import STATUS_BAND_UNCLEAR, STATUS_ELIGIBLE

SCORING_POLICY = {
    "version": "v2", "mandatory_weight": 1.0, "preferred_weight": 0.4,
    "supported_direct_credit": 1.0, "supported_transferable_credit": 0.5,
    "undocumented_credit": 0.0, "confirmed_absent_credit": 0.0,
    "undocumented_mandatory_ratio_cap": 0.20, "eligible_score_threshold": 0.80,
}

FACTS_BY_ID = {
    "EXP-001": {
        "id": "EXP-001", "display_id": "EXP-001", "fact_type": "responsibility",
        "employer": "Initech", "role": "Solutions Engineer",
        "start_date": "2020", "end_date": "2022",
        "statement": "Built AI-powered product surfaces.", "approved": True,
    },
}


def _job(title="Solutions Engineer"):
    return FetchedJob(
        employer="Examplesoft", provider="greenhouse", board_token="examplesoft2", provider_job_id="1",
        source_url="https://job-boards.greenhouse.io/examplesoft2/jobs/1",
        canonical_url="https://job-boards.greenhouse.io/examplesoft2/jobs/1",
        title=title, location_raw="Remote", retrieved_at="2026-09-12T00:00:00Z",
        listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]},
        workplace_type="remote", eligibility=EligibilityInfo(status="eligible"),
        salary=SalaryInfo(max=95000, confidence="explicit"),
        screen_decision="pass", description_text="Full posting text.",
        content_hash="content-hash-1",
    )


def _raw_all_supported():
    return {
        "mandatory_requirements": [
            {"requirement": "3+ years of experience in a customer-facing, technical role", "status": "undocumented"},
            {"requirement": "Strong communication skills", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
        ],
        "preferred_requirements": [],
    }


def test_band_unclear_years_gate_overrides_an_otherwise_eligible_status():
    job = _job()
    assessment, demotions = stages._build_assessment(
        job, _raw_all_supported(), FACTS_BY_ID, SCORING_POLICY,
        scoring_policy_version="v2", taxonomy_hash="tax-1", facts_hash="facts-1",
        usage=UsageRecord(),
    )
    years_gates = [g for g in assessment.gates if "3+ years" in g.name]
    assert len(years_gates) == 1
    assert years_gates[0].passed is True
    assert "band_unclear" in years_gates[0].evidence
    assert assessment.status == STATUS_BAND_UNCLEAR
    assert assessment.status != STATUS_ELIGIBLE


def test_band_unclear_never_fires_when_another_gate_already_fails():
    """The override only ever pulls a result back from "eligible" -- an independent hard
    failure (e.g. a confirmed_absent mandatory requirement) is left exactly as scored, never
    masked by the band_unclear machinery."""
    job = _job()
    raw = _raw_all_supported()
    raw["mandatory_requirements"].append(
        {"requirement": "Active security clearance", "status": "confirmed_absent"}
    )
    assessment, _ = stages._build_assessment(
        job, raw, FACTS_BY_ID, SCORING_POLICY,
        scoring_policy_version="v2", taxonomy_hash="tax-1", facts_hash="facts-1",
        usage=UsageRecord(),
    )
    assert assessment.status == "ineligible"


# Release 1 / S1.6: eligibility_gates is called from assess -- a clearance/citizenship read of
# the posting becomes an undocumented must (a question), never a silent reject.
from app.pipeline import eligibility_gates as _eg


def test_build_assessment_appends_eligibility_derived_requirements(monkeypatch):
    def fake_derive(description_text, facts_by_id):
        return [{"requirement": "Active Top Secret clearance (must currently hold)", "status": "undocumented", "evidence": None, "source": "clearance"}]
    monkeypatch.setattr(_eg, "derive_requirements", fake_derive, raising=False)
    assessment, _ = stages._build_assessment(
        _job(), _raw_all_supported(), FACTS_BY_ID, SCORING_POLICY,
        scoring_policy_version="v3", taxonomy_hash="tax-1", facts_hash="facts-1", usage=UsageRecord(),
    )
    texts = [r.text for r in assessment.requirements if r.kind == "must"]
    assert "Active Top Secret clearance (must currently hold)" in texts
    assert assessment.status != STATUS_ELIGIBLE


def test_build_assessment_skips_derived_item_when_model_already_listed_it(monkeypatch):
    def fake_derive(description_text, facts_by_id):
        return [{"requirement": "Active Top Secret clearance", "status": "undocumented", "evidence": None, "source": "clearance"}]
    monkeypatch.setattr(_eg, "derive_requirements", fake_derive, raising=False)
    raw = _raw_all_supported()
    raw["mandatory_requirements"].append({"requirement": "Must hold an active security clearance", "status": "undocumented"})
    assessment, _ = stages._build_assessment(
        _job(), raw, FACTS_BY_ID, SCORING_POLICY,
        scoring_policy_version="v3", taxonomy_hash="tax-1", facts_hash="facts-1", usage=UsageRecord(),
    )
    clearance_items = [r for r in assessment.requirements if "clearance" in r.text.lower()]
    assert len(clearance_items) == 1


def test_build_assessment_unchanged_when_no_eligibility_markers(monkeypatch):
    monkeypatch.setattr(_eg, "derive_requirements", lambda d, f: [], raising=False)
    assessment, _ = stages._build_assessment(
        _job(), _raw_all_supported(), FACTS_BY_ID, SCORING_POLICY,
        scoring_policy_version="v3", taxonomy_hash="tax-1", facts_hash="facts-1", usage=UsageRecord(),
    )
    assert len([r for r in assessment.requirements if r.kind == "must"]) == 1
