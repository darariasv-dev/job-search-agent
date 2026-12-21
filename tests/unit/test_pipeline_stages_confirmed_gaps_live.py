"""Release 2 fix (2026-09-13, caught live on Gridworks): a confirmed gap the user recorded
must flip the matching requirement to confirmed_absent on the assess_live path -- the
combined fit call returns the raw model output without the override, so assess_live applies
it before scoring. A confirmed_absent mandatory requirement makes the listing ineligible."""
from pathlib import Path
from unittest.mock import patch

from app.db.connection import init_db
from app.pipeline import cache as cache_module
from app.pipeline import stages
from app.pipeline.records import EligibilityInfo, FetchedJob
from app.tasks.models import now_iso
from app.workers import confirmed_gaps
from app.workers.intake import ExperienceProfile

FACTS_BY_ID = {"fact-1": {"id": "fact-1", "display_id": "EXP-001", "fact_type": "experience", "employer": "Acme",
                          "role": "Solutions Engineer", "start_date": "2020-01-01", "end_date": "2022-01-01",
                          "statement": "Built AI-powered product surfaces.", "approved": True}}
POLICY = {"version": "v3", "mandatory_weight": 1.0, "preferred_weight": 0.4, "supported_direct_credit": 1.0,
          "supported_transferable_credit": 0.5, "undocumented_credit": 0.0, "confirmed_absent_credit": 0.0,
          "undocumented_mandatory_ratio_cap": 0.20, "eligible_score_threshold": 0.80}


def _job():
    return FetchedJob(employer="Gridworks", provider="greenhouse", board_token="gridworks", provider_job_id="1",
                      source_url="https://job-boards.greenhouse.io/gridworks/jobs/1",
                      canonical_url="https://job-boards.greenhouse.io/gridworks/jobs/1",
                      title="Commercial Solutions Engineer", location_raw="Remote", retrieved_at=now_iso(),
                      listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]},
                      screen_decision="pass", description_text="Full posting text.", content_hash="c1",
                      eligibility=EligibilityInfo(status="eligible"))


def test_confirmed_gap_flips_the_requirement_to_confirmed_absent_and_the_listing_to_ineligible(tmp_path):
    conn = init_db(tmp_path / "ledger.db")
    confirmed_gaps.create_confirmed_gap(conn, "Proven track record managing vendors across several regions",
                                        reason="user statement 2026-01-01: I don't have this")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")

    def fake_llm(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        return {"mandatory_requirements": [
            {"requirement": "Critical thinking", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
            {"requirement": "Proven track record managing vendors across several regions", "status": "undocumented"},
        ], "preferred_requirements": []}

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm):
        assessments, _demotions, failures, _skipped = stages.assess_live(
            conn, [_job()], ExperienceProfile(resume_text="x", state_of_residence="NC", max_office_days_per_week="4"),
            FACTS_BY_ID, POLICY, scoring_policy_version="v3", taxonomy_hash="t", facts_hash="f",
            cache_conn=cache_conn, confirmed_gaps_hash="g1",
        )
    assert failures == [] and len(assessments) == 1
    a = assessments[0]
    states = {r.text: r.state for r in a.requirements}
    assert states["Proven track record managing vendors across several regions"] == "confirmed_absent"
    assert a.status == "ineligible"
    assert "confirmed_absent" in a.arithmetic


def test_without_a_matching_gap_the_requirement_stays_undocumented(tmp_path):
    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")

    def fake_llm(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        return {"mandatory_requirements": [
            {"requirement": "Proven track record managing vendors across several regions", "status": "undocumented"},
        ], "preferred_requirements": []}

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm):
        assessments, *_ = stages.assess_live(
            conn, [_job()], ExperienceProfile(resume_text="x", state_of_residence="NC", max_office_days_per_week="4"),
            FACTS_BY_ID, POLICY, scoring_policy_version="v3", taxonomy_hash="t", facts_hash="f", cache_conn=cache_conn,
        )
    assert assessments[0].requirements[0].state == "undocumented"


def test_confirmed_gap_matches_a_paraphrased_requirement(tmp_path):
    """Caught live: the model wrote 'running & documenting AI pilots' where the gap was recorded as
    'running and documenting AI pilots' -- the exact-substring matcher missed it."""
    conn = init_db(tmp_path / "ledger.db")
    confirmed_gaps.create_confirmed_gap(conn, "Experience running and documenting AI pilots with customers",
                                        reason="user statement 2026-01-01: I don't have this")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")

    def fake_llm(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        return {"mandatory_requirements": [
            {"requirement": "Experience running & documenting AI pilots with customers", "status": "undocumented"},
            {"requirement": "Experience with AI", "status": "undocumented"},  # too little overlap -- must NOT match
        ], "preferred_requirements": []}

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm):
        assessments, *_ = stages.assess_live(
            conn, [_job()], ExperienceProfile(resume_text="x", state_of_residence="NC", max_office_days_per_week="4"),
            FACTS_BY_ID, POLICY, scoring_policy_version="v3", taxonomy_hash="t", facts_hash="f", cache_conn=cache_conn,
        )
    states = {r.text: r.state for r in assessments[0].requirements}
    assert states["Experience running & documenting AI pilots with customers"] == "confirmed_absent"
    assert states["Experience with AI"] == "undocumented"
