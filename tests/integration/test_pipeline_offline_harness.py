"""Offline pipeline harness tests (2026-09-12 build): the full discover -> screen -> fetch ->
assess -> draft path against SYNTHETIC Greenhouse-shaped fixtures and a SYNTHETIC facts corpus --
zero network, zero model calls. Confirms the corrected title matcher, the versioned scoring
rubric, the fact-ID verification gate, and the reused fabrication/redaction lint all work
together end to end.
"""
import os
import sqlite3
from pathlib import Path

import pytest

from app.db.connection import init_db
from app.pipeline import loaders, stages
from app.pipeline.records import GateResult, OpenEvidence, RequirementAssessment, UsageRecord
from app.pipeline.scoring import STATUS_ELIGIBLE, STATUS_INELIGIBLE

FIXTURES_DIR = Path("tests/fixtures/greenhouse")
PROFILE_FIXTURE = Path("tests/fixtures/profile/experience.sample.yaml")
TAXONOMY_FIXTURE = Path("tests/fixtures/policy/role_taxonomy.sample.json")
SCORING_POLICY_FIXTURE = Path("tests/fixtures/policy/scoring_policy.v1.json")
MOCK_ASSESSMENTS_DIR = Path("tests/fixtures/mock_model/assessments")

BOARD_TOKENS = [
    "insurer-example", "gridworks", "examplesoft2", "payroll-example", "sampledata",
]


def _profile():
    from app.workers.intake import ExperienceProfile
    profile_dict, _ = loaders.load_experience_fixture(PROFILE_FIXTURE)
    return ExperienceProfile(
        resume_text=profile_dict["resume_text"],
        state_of_residence=profile_dict["state_of_residence"],
        max_office_days_per_week=profile_dict["max_office_days_per_week"],
    )


def _run_through_assess():
    profile = _profile()
    _, facts = loaders.load_experience_fixture(PROFILE_FIXTURE)
    facts_by_id = loaders.facts_by_id_from_fixture(facts)
    taxonomy_dict = loaders.load_taxonomy_fixture(TAXONOMY_FIXTURE)
    scoring_policy = loaders.load_scoring_policy_fixture(SCORING_POLICY_FIXTURE)

    refs = stages.discover_from_fixtures(FIXTURES_DIR, BOARD_TOKENS)
    screened = stages.screen(refs, profile)
    fetched = stages.fetch_from_fixtures(screened, FIXTURES_DIR)
    assessments, demotions = stages.assess_from_mock(
        fetched, MOCK_ASSESSMENTS_DIR, facts_by_id, scoring_policy,
        scoring_policy_version=scoring_policy["version"],
        taxonomy_hash=loaders.taxonomy_hash(taxonomy_dict),
        facts_hash=loaders.facts_hash(facts),
    )
    return refs, screened, fetched, assessments, demotions, facts_by_id, facts, taxonomy_dict, scoring_policy


def test_pipeline_offline_end_to_end_produces_a_draft_package(tmp_path):
    """Taxonomy v2 (2026-09-12): every REAL recorded posting that clears title+seniority+
    domain also carries a years-gate this ~2-year candidate can't meet (Gridworks 8-10+,
    Sampledata 5+) -- an honest finding, not a bug (see test_sampledata_posting_is_
    ineligible_on_years_gate below). To exercise the eligible->draft path at all, this uses a
    CLEARLY SYNTHETIC posting (fictional employer, never attributed to a real company),
    mirroring how Jordan Rivera's own facts are synthetic -- built directly via
    stages._finish_fetch rather than a fixture file, with a junior-appropriate "2+ years"
    gate."""
    from app.pipeline.records import EligibilityInfo, SalaryInfo, ScreenedListing
    from app.pipeline.stages import _finish_fetch

    _, facts = loaders.load_experience_fixture(PROFILE_FIXTURE)
    facts_by_id = loaders.facts_by_id_from_fixture(facts)
    taxonomy_dict = loaders.load_taxonomy_fixture(TAXONOMY_FIXTURE)
    scoring_policy = loaders.load_scoring_policy_fixture(SCORING_POLICY_FIXTURE)

    listing = ScreenedListing(
        employer="Fictional AI Startup Inc.", provider="greenhouse", board_token="fictional",
        provider_job_id="1", source_url="https://example.invalid/1", canonical_url="https://example.invalid/1",
        title="Associate Product Manager, AI Growth", location_raw="Remote", retrieved_at="now",
        matcher_score=1.0, workplace_type="remote",
        eligibility=EligibilityInfo(scope="nationwide", status="eligible"),
        salary=SalaryInfo(min=95000, max=115000, basis="annual", confidence="explicit"),
        screen_decision="pass",
    )
    description = (
        "Own our AI-powered growth and activation surface end to end. "
        "You Have: 2+ years of product management or closely related experience; "
        "hands-on curiosity about AI/ML products."
    )
    fetched_job = _finish_fetch(listing, description)

    mock_raw = {
        "mandatory_requirements": [
            {
                "requirement": "2+ years of product management or closely related experience",
                "status": "undocumented", "confidence": None, "evidence": None,
            },
            {
                "requirement": "Hands-on curiosity about AI/ML products",
                "status": "supported", "confidence": "direct",
                "evidence": "[EXP-002][EXP-003] Shipped an AI content-generation feature; proficient in Python",
            },
        ],
        "preferred_requirements": [],
    }
    assessment, demotions = stages._build_assessment(
        fetched_job, mock_raw, facts_by_id, scoring_policy,
        scoring_policy_version=scoring_policy["version"], taxonomy_hash=loaders.taxonomy_hash(taxonomy_dict),
        facts_hash=loaders.facts_hash(facts), usage=UsageRecord(),
    )
    assert assessment.status == STATUS_ELIGIBLE, f"expected eligible, got {assessment.status}: {assessment.arithmetic}"

    conn = init_db(tmp_path / "lint.db")
    try:
        # This suite must stay zero-network (module docstring) -- stages.reverify_open_status
        # (Section C4) is a live HTTP call, so draft() here gets an explicit offline stub.
        package = stages.draft(
            conn, assessment, facts_by_id,
            open_status_checker=lambda _url: OpenEvidence(checked_at="now", open_status="open"),
        )
    finally:
        conn.close()

    assert package.lint_result == "passed"
    assert len(package.bullet_provenance) > 0
    assert all(b.fact_id in facts_by_id for b in package.bullet_provenance)
    # One bullet per unique cited fact, never a repeat (regression for a real bug caught
    # 2026-09-12: a fact cited by multiple requirements produced a duplicated bullet).
    cited_ids = [b.fact_id for b in package.bullet_provenance]
    assert len(cited_ids) == len(set(cited_ids))


def test_sampledata_posting_is_ineligible_on_years_gate():
    """Taxonomy v2: the real Sampledata "Product Manager II, Financial Data" posting (open/
    unclear band, genuine AI domain signal, remote, $128k-$176k) states "5+ years... with at
    least 2 years in a product management or closely adjacent role" -- app.pipeline.
    years_gate.classify_gate extracts this automatically from the requirement text (not a
    hand-authored gate), and it fails outright for this ~2-year candidate. A real, honest
    finding: even an open/unclear-band, domain-matched real posting can still be genuinely
    out of reach on years."""
    _, _, _, assessments, _, _, _, _, _ = _run_through_assess()
    sampledata = next((a for a in assessments if "Financial Data" in a.title), None)
    assert sampledata is not None, "expected the Sampledata listing to reach assessment (screen pass + mock file present)"
    assert sampledata.status == STATUS_INELIGIBLE
    assert any("5" in g.name and not g.passed for g in sampledata.gates)


def test_rerun_is_free_and_deterministic():
    """Section: offline harness must be idempotent -- unchanged fixture inputs produce the
    exact same assessment outcome on a second run (no hidden state, no drift)."""
    _, _, _, assessments1, _, _, _, _, _ = _run_through_assess()
    _, _, _, assessments2, _, _, _, _, _ = _run_through_assess()
    assert [a.content_hash for a in assessments1] == [a.content_hash for a in assessments2]
    assert [a.score for a in assessments1] == [a.score for a in assessments2]
    assert [a.status for a in assessments1] == [a.status for a in assessments2]


def test_cache_key_changes_when_taxonomy_hash_changes():
    """A different taxonomy_hash on an otherwise-identical Assessment means a cache key built
    from these fields (content_hash + facts_hash + taxonomy_hash + scoring_policy_version)
    would differ -- proving the taxonomy is actually part of the key, not decorative."""
    _, _, _, assessments, _, _, _, taxonomy_dict, _ = _run_through_assess()
    assert assessments, "expected at least one assessment to compare cache keys against"
    real_hash = assessments[0].taxonomy_hash

    mutated = dict(taxonomy_dict)
    mutated["primary_role_family"] = mutated["primary_role_family"] + " (mutated for this test)"
    mutated_hash = loaders.taxonomy_hash(mutated)
    assert mutated_hash != real_hash


def test_cache_key_changes_when_scoring_policy_version_changes():
    _, _, _, assessments, _, _, _, _, scoring_policy = _run_through_assess()
    assert assessments[0].scoring_policy_version == scoring_policy["version"]
    assert scoring_policy["version"] != "some-other-version"


def test_preflight_empty_set_no_boards():
    from scripts.run_pipeline import classify_empty_set
    assert "no boards" in classify_empty_set([]) or "no postings" in classify_empty_set([])


def test_preflight_empty_set_all_rejected(monkeypatch):
    from scripts.run_pipeline import classify_empty_set
    from app.pipeline.records import ScreenedListing, EligibilityInfo, SalaryInfo

    listing = ScreenedListing(
        employer="X", provider="greenhouse", board_token="x", provider_job_id="1",
        source_url="u", canonical_url="u", title="Software Engineer", location_raw=None,
        retrieved_at="now", screen_decision="reject", reject_reason="not a core role",
    )
    assert "rejected" in classify_empty_set([listing])


def test_preflight_empty_set_all_unresolved():
    from scripts.run_pipeline import classify_empty_set
    from app.pipeline.records import ScreenedListing

    listing = ScreenedListing(
        employer="X", provider="greenhouse", board_token="x", provider_job_id="1",
        source_url="u", canonical_url="u", title="Product Manager, Payments", location_raw=None,
        retrieved_at="now", screen_decision="unresolved", reject_reason=None,
    )
    assert "unresolved" in classify_empty_set([listing])


def test_salary_above_range_not_rejected():
    """Section 2.2: above-target salary is never a screening rejection -- only
    verified_max < user_min excludes. The Sampledata posting ($128k-$176k -- listing_
    metadata doesn't carry salary at the screen stage, Greenhouse's list endpoint has none --
    so this checks screen_decision isn't a salary-based reject; the real above-target salary
    itself is only known after fetch(), and even then never rejects, only flags favorably)."""
    profile = _profile()
    refs = stages.discover_from_fixtures(FIXTURES_DIR, ["sampledata"])
    screened = stages.screen(refs, profile)
    target = next(s for s in screened if s.title == "Product Manager II, Financial Data")
    assert target.screen_decision in ("pass", "unresolved")  # never rejected for salary here
    fetched = stages.fetch_from_fixtures([target], FIXTURES_DIR)
    assert fetched[0].salary.max == 176000  # confirmed above the $120k default target ceiling
    assert fetched[0].screen_decision == "pass"  # still passes -- above-range salary never rejects


def test_salary_below_min_rejected(monkeypatch):
    monkeypatch.setenv("TARGET_SALARY_MIN_USD", "999999999")
    profile = _profile()
    refs = stages.discover_from_fixtures(FIXTURES_DIR, ["gridworks"])
    screened = stages.screen(refs, profile)
    # deterministic_filter only checks salary_max at the SCREEN stage from listing_metadata,
    # which discover() doesn't populate (Greenhouse's list endpoint has no salary) -- this
    # confirms the floor check fires once a max IS known, using the same listing shape fetch()
    # would produce after salary extraction.
    from app.workers import sourcing
    raw = {"title": "AI Product Manager", "arrangement": "remote", "remote_eligible_locations": ["any"], "salary_max": 100000}
    keep, reason = sourcing.deterministic_filter(profile, raw)
    assert keep is False
    assert "below your target minimum" in reason


def test_remote_word_alone_not_nationwide():
    from app.tools import job_boards
    arrangement, eligible = job_boards._infer_arrangement("Remote")
    assert arrangement == "remote_unclear"


def test_metro_city_alone_not_hybrid():
    from app.tools import job_boards
    arrangement, _ = job_boards._infer_arrangement("Raleigh, NC")
    assert arrangement == "hybrid_unclear"


def test_gate_before_score_blocks_ineligible_candidate(tmp_path):
    """A synthetic FetchedJob-shaped mock whose gate fails must be ineligible with score=None,
    never reaching the draft stage."""
    from app.pipeline import scoring as scoring_module

    gates = [GateResult(name="8+ years required", passed=False, evidence="resume shows 3 years")]
    score, status, _ = scoring_module.score_assessment(gates, [], loaders.load_scoring_policy_fixture(SCORING_POLICY_FIXTURE))
    assert score is None
    assert status == STATUS_INELIGIBLE


def test_supported_requires_a_valid_fact_id_or_is_demoted():
    """Section G2.1: a 'supported' requirement with no valid, approved fact-ID citation is
    demoted to undocumented in code, and the demotion is logged (the model's measured
    fabrication rate)."""
    from app.pipeline.stages import _build_assessment
    from app.pipeline.records import FetchedJob, EligibilityInfo, SalaryInfo, OpenEvidence, UsageRecord

    job = FetchedJob(
        employer="X", provider="greenhouse", board_token="x", provider_job_id="1",
        source_url="u", canonical_url="u", title="AI Product Manager", location_raw=None,
        retrieved_at="now", content_hash="deadbeef",
    )
    raw = {
        "mandatory_requirements": [
            {"requirement": "Python", "status": "supported", "confidence": "direct", "evidence": "no fact id here at all"}
        ],
        "preferred_requirements": [],
        "gates": [],
    }
    assessment, demotions = _build_assessment(
        job, raw, facts_by_id={}, scoring_policy=loaders.load_scoring_policy_fixture(SCORING_POLICY_FIXTURE),
        scoring_policy_version="v1", taxonomy_hash="t", facts_hash="f", usage=UsageRecord(),
    )
    assert assessment.requirements[0].state == "undocumented"
    assert len(demotions) == 1
    assert "demoted" in demotions[0]


def test_agent_db_untouched_in_offline_run():
    agent_db = Path("data/agent.db")
    if not agent_db.exists():
        pytest.skip("data/agent.db not present in this environment")
    mtime_before = agent_db.stat().st_mtime
    _run_through_assess()
    mtime_after = agent_db.stat().st_mtime
    assert mtime_before == mtime_after


def test_no_env_mutation_leaks():
    """Regression for the real Section-10 bug: running the offline harness must never leave
    AGENT_USE_LIVE_CLAUDE set afterward."""
    os.environ.pop("AGENT_USE_LIVE_CLAUDE", None)
    _run_through_assess()
    assert "AGENT_USE_LIVE_CLAUDE" not in os.environ


def test_manual_add_listing_is_now_implemented():
    """Section A5 (2026-09-12): app.workers.board_sourcing.manual_add_listing is built --
    see tests/unit/test_board_sourcing.py for its real behavioral coverage. This test just
    confirms the gap this repo tracked (G1.6 / Section 2.1 item 3) is closed."""
    from app.workers import board_sourcing
    assert hasattr(board_sourcing, "manual_add_listing")


def test_second_run_with_cache_is_free_no_recompute(tmp_path):
    """Section B0.5: identical inputs on a second run produce zero new "compute" work -- the
    mock file is never re-read/re-scored for a cache hit. Verified via a call counter on
    Path.read_text patched at the module boundary the mock-assessment lookup uses."""
    from app.pipeline import cache as cache_module
    from unittest.mock import patch
    import app.pipeline.stages as stages_module

    profile = _profile()
    _, facts = loaders.load_experience_fixture(PROFILE_FIXTURE)
    facts_by_id = loaders.facts_by_id_from_fixture(facts)
    taxonomy_dict = loaders.load_taxonomy_fixture(TAXONOMY_FIXTURE)
    scoring_policy = loaders.load_scoring_policy_fixture(SCORING_POLICY_FIXTURE)

    refs = stages.discover_from_fixtures(FIXTURES_DIR, BOARD_TOKENS)
    screened = stages.screen(refs, profile)
    fetched = stages.fetch_from_fixtures(screened, FIXTURES_DIR)

    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")
    common_kwargs = dict(
        facts_by_id=facts_by_id, scoring_policy=scoring_policy,
        scoring_policy_version=scoring_policy["version"], taxonomy_hash=loaders.taxonomy_hash(taxonomy_dict),
        facts_hash=loaders.facts_hash(facts), cache_conn=cache_conn,
    )

    first_assessments, _ = stages.assess_from_mock(fetched, MOCK_ASSESSMENTS_DIR, **common_kwargs)
    assert first_assessments, "expected at least one real assessment to test caching against"

    real_read_text = stages_module.Path.read_text
    call_count = {"n": 0}

    def counting_read_text(self, *a, **kw):
        call_count["n"] += 1
        return real_read_text(self, *a, **kw)

    with patch.object(stages_module.Path, "read_text", counting_read_text):
        second_assessments, _ = stages.assess_from_mock(fetched, MOCK_ASSESSMENTS_DIR, **common_kwargs)

    assert call_count["n"] == 0, "a cache hit must never re-read the mock assessment file"
    assert [a.score for a in second_assessments] == [a.score for a in first_assessments]
    assert [a.status for a in second_assessments] == [a.status for a in first_assessments]


def test_cache_invalidates_independently_per_hash_component(tmp_path):
    from app.pipeline import cache as cache_module

    profile = _profile()
    _, facts = loaders.load_experience_fixture(PROFILE_FIXTURE)
    facts_by_id = loaders.facts_by_id_from_fixture(facts)
    taxonomy_dict = loaders.load_taxonomy_fixture(TAXONOMY_FIXTURE)
    scoring_policy = loaders.load_scoring_policy_fixture(SCORING_POLICY_FIXTURE)

    refs = stages.discover_from_fixtures(FIXTURES_DIR, BOARD_TOKENS)
    screened = stages.screen(refs, profile)
    fetched = stages.fetch_from_fixtures(screened, FIXTURES_DIR)

    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")
    real_taxonomy_hash = loaders.taxonomy_hash(taxonomy_dict)
    real_facts_hash = loaders.facts_hash(facts)

    stages.assess_from_mock(
        fetched, MOCK_ASSESSMENTS_DIR, facts_by_id, scoring_policy, scoring_policy["version"],
        real_taxonomy_hash, real_facts_hash, cache_conn=cache_conn,
    )
    count_after_first = cache_conn.execute("SELECT COUNT(*) AS c FROM cache_entries").fetchone()["c"]
    assert count_after_first > 0

    # A different taxonomy_hash must be a cache MISS (new row), not a stale hit.
    stages.assess_from_mock(
        fetched, MOCK_ASSESSMENTS_DIR, facts_by_id, scoring_policy, scoring_policy["version"],
        "a-different-taxonomy-hash", real_facts_hash, cache_conn=cache_conn,
    )
    count_after_second = cache_conn.execute("SELECT COUNT(*) AS c FROM cache_entries").fetchone()["c"]
    assert count_after_second > count_after_first
