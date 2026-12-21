import json

from app.workers import confirmed_gaps, experience_facts, fit
from app.workers.intake import ExperienceProfile


def make_profile(resume_text: str) -> ExperienceProfile:
    return ExperienceProfile(resume_text=resume_text)


BASE_LISTING = {
    "arrangement": "remote", "office_days_per_week": None, "core_hours": "flexible",
    "time_zone": "any", "travel_required": "none", "overtime_expected": "none",
    "on_call_required": "no", "salary_min": 100000, "salary_max": 120000,
}


def test_undocumented_mandatory_requirement_routes_to_needs_clarification_not_excluded():
    """Evidence-state correction (2026-09-12): a requirement absent from the resume is
    "undocumented," not a negative finding, and must never exclude the opportunity on its
    own -- only a confirmed_absent requirement (see below) may do that."""
    profile = make_profile("python, sql, rest apis, distributed systems")
    raw = {"mandatory_requirements": ["python", "kubernetes"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(profile, BASE_LISTING, raw)
    kubernetes = next(r for r in assessment["mandatory_requirements"] if r["requirement"] == "kubernetes")
    assert kubernetes["status"] == fit.STATUS_UNDOCUMENTED
    assert assessment["bucket"] == fit.BUCKET_CLARIFY
    assert assessment["experience_fit"]["status"] == "needs_clarification"
    assert any("kubernetes" in q.lower() for q in assessment["open_questions"])


def test_confirmed_absent_requirement_excludes_via_deterministic_override(db_conn):
    """The ONLY path to exclusion: a requirement matching a confirmed_gaps entry, applied by
    _apply_evidence_overrides -- never mock_assess_fit/llm_assess_fit's own output."""
    profile = make_profile("python, sql, rest apis")
    confirmed_gaps.create_confirmed_gap(db_conn, "kubernetes", reason="Never worked with Kubernetes.")
    gaps = confirmed_gaps.get_confirmed_gaps(db_conn)

    raw = {"mandatory_requirements": ["python", "kubernetes"], "preferred_requirements": []}
    raw_assessment = fit.mock_assess_fit(profile, BASE_LISTING, raw)
    # mock_assess_fit itself never excludes -- confirm the pre-override state is undocumented.
    kubernetes = next(r for r in raw_assessment["mandatory_requirements"] if r["requirement"] == "kubernetes")
    assert kubernetes["status"] == fit.STATUS_UNDOCUMENTED
    assert raw_assessment["bucket"] != fit.BUCKET_EXCLUDED

    overridden = fit._apply_evidence_overrides(raw_assessment, gaps)
    kubernetes = next(r for r in overridden["mandatory_requirements"] if r["requirement"] == "kubernetes")
    assert kubernetes["status"] == fit.STATUS_CONFIRMED_ABSENT
    assert overridden["bucket"] == fit.BUCKET_EXCLUDED
    assert overridden["experience_fit"]["status"] == "weak"


def test_supported_requirement_from_approved_fact(db_conn):
    fact = experience_facts.create_fact(
        db_conn, "tool", "Built production REST APIs in Python for five years.", tags=["python"], approved=True
    )
    raw = {"mandatory_requirements": ["python"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(make_profile("python, sql, rest apis"), BASE_LISTING, raw, facts=[fact])
    mandatory = assessment["mandatory_requirements"][0]
    assert mandatory["status"] == fit.STATUS_SUPPORTED
    assert fact["display_id"] in mandatory["evidence"]


def test_evidence_override_never_downgrades_a_supported_requirement(db_conn):
    """A confirmed gap for a DIFFERENT requirement must never touch an unrelated supported
    requirement."""
    fact = experience_facts.create_fact(db_conn, "tool", "Built REST APIs in Python.", tags=["python"], approved=True)
    confirmed_gaps.create_confirmed_gap(db_conn, "kubernetes")
    gaps = confirmed_gaps.get_confirmed_gaps(db_conn)
    raw = {"mandatory_requirements": ["python", "kubernetes"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(make_profile("python"), BASE_LISTING, raw, facts=[fact])
    overridden = fit._apply_evidence_overrides(assessment, gaps)
    python_req = next(r for r in overridden["mandatory_requirements"] if r["requirement"] == "python")
    assert python_req["status"] == fit.STATUS_SUPPORTED


def test_model_setting_excluded_on_its_own_is_corrected_to_needs_clarification():
    """Defense in depth: even if mock/llm ever set bucket=excluded without a confirmed_absent
    requirement (should never happen given the new prompt/mock design, but never trusted
    blindly), _apply_evidence_overrides fails closed toward the SOFTER state."""
    assessment = {
        "mandatory_requirements": [{"requirement": "x", "status": fit.STATUS_UNDOCUMENTED, "evidence": None, "confidence": None}],
        "preferred_requirements": [],
        "experience_fit": {"status": "weak", "notes": "n/a"},
        "bucket": fit.BUCKET_EXCLUDED,
    }
    corrected = fit._apply_evidence_overrides(assessment, [])
    assert corrected["bucket"] == fit.BUCKET_CLARIFY


def test_unclear_remote_arrangement_routes_to_needs_clarification_with_a_question():
    """Corrected 2026-09-12: an unclear work arrangement is never silently accepted as a
    match -- it produces an explicit clarification question and routes to needs_clarification."""
    profile = make_profile("python, sql, rest apis")
    listing_row = {**BASE_LISTING, "arrangement": "remote_unclear"}
    raw = {"mandatory_requirements": ["python", "sql", "rest apis"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(profile, listing_row, raw)
    assert assessment["bucket"] == fit.BUCKET_CLARIFY
    assert assessment["work_arrangement_fit"]["status"] == "needs_clarification"
    assert any("clarify" in q.lower() for q in assessment["open_questions"])


def test_unclear_hybrid_arrangement_routes_to_needs_clarification_with_a_question():
    profile = make_profile("python, sql, rest apis")
    listing_row = {**BASE_LISTING, "arrangement": "hybrid_unclear"}
    raw = {"mandatory_requirements": ["python", "sql", "rest apis"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(profile, listing_row, raw)
    assert assessment["bucket"] == fit.BUCKET_CLARIFY
    assert assessment["work_arrangement_fit"]["status"] == "needs_clarification"


def test_unverified_salary_routes_to_needs_clarification_not_excluded():
    profile = make_profile("python, sql, rest apis")
    listing_row = {**BASE_LISTING, "salary_min": None, "salary_max": None}
    raw = {"mandatory_requirements": ["python", "sql", "rest apis"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(profile, listing_row, raw)
    assert assessment["bucket"] == fit.BUCKET_CLARIFY
    assert assessment["compensation_fit"]["status"] == "unverified"


def test_mock_assess_fit_with_empty_facts_list_matches_facts_none_exactly():
    """Non-regression: facts=[] (the default when a fresh install has no approved facts
    yet) must produce byte-identical results to omitting the parameter entirely."""
    profile = make_profile("python, sql, rest apis")
    raw = {"mandatory_requirements": ["python", "sql", "rest apis"], "preferred_requirements": []}
    without_param = fit.mock_assess_fit(profile, BASE_LISTING, raw)
    with_empty_facts = fit.mock_assess_fit(profile, BASE_LISTING, raw, facts=[])
    assert without_param == with_empty_facts


def test_above_target_salary_is_flagged_not_auto_excluded(monkeypatch):
    monkeypatch.setenv("TARGET_SALARY_MAX_USD", "120000")
    profile = make_profile("python, sql, rest apis")
    listing_row = {**BASE_LISTING, "salary_min": 145000, "salary_max": 170000}
    raw = {"mandatory_requirements": ["python", "sql", "rest apis"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(profile, listing_row, raw)
    assert assessment["bucket"] == fit.BUCKET_CLARIFY  # flagged for review, not excluded
    assert assessment["compensation_fit"]["status"] == "above_target_flag_for_review"


def test_all_dimensions_present_and_never_collapsed_into_one_score():
    profile = make_profile("python, sql, rest apis")
    raw = {"mandatory_requirements": ["python", "sql", "rest apis"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(profile, BASE_LISTING, raw)
    for dimension in ("experience_fit", "work_arrangement_fit", "schedule_fit", "compensation_fit"):
        assert dimension in assessment
        assert "status" in assessment[dimension]
    assert "score" not in assessment  # no single combined score field exists
    assert assessment["bucket"] == fit.BUCKET_READY


def test_mock_assess_fit_never_emits_a_third_status():
    """Regression guard: mock_assess_fit is structurally incapable of emitting anything but
    supported/undocumented -- confirmed_absent only ever comes from _apply_evidence_overrides."""
    profile = make_profile("Docker, container orchestration, python, sql")
    raw = {"mandatory_requirements": ["kubernetes"], "preferred_requirements": []}
    assessment = fit.mock_assess_fit(profile, BASE_LISTING, raw)
    statuses = {r["status"] for r in assessment["mandatory_requirements"]}
    assert statuses == {fit.STATUS_UNDOCUMENTED}


def test_assess_or_reuse_caches_by_content_hash(db_conn):
    from app.workers.intake import ExperienceProfile as EP
    from app.workers.sourcing import get_listing_raw_requirements, ingest_listings

    profile = EP(state_of_residence="North Carolina", max_office_days_per_week="2")
    result = ingest_listings(db_conn, profile)
    listing_id = result["kept_listing_ids"][0]
    raw = get_listing_raw_requirements(db_conn, listing_id)

    _, cached_first = fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    _, cached_second = fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    assert cached_first is False
    assert cached_second is True

    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM fit_assessments WHERE listing_id = ?", (listing_id,)
    ).fetchone()["c"]
    assert count == 1


def test_new_confirmed_gap_invalidates_the_cache_for_free(db_conn):
    """Section 3's "invalidate the applicable assessment cache" requirement: adding a
    confirmed gap changes the experience_state_hash, so the next assess_or_reuse call is a
    cache MISS and recomputes -- no separate manual invalidation call needed."""
    from app.workers.intake import ExperienceProfile as EP
    from app.workers.sourcing import get_listing_raw_requirements, ingest_listings

    profile = EP(state_of_residence="North Carolina", max_office_days_per_week="2")
    result = ingest_listings(db_conn, profile)
    listing_id = result["kept_listing_ids"][0]
    raw = get_listing_raw_requirements(db_conn, listing_id)

    _, cached_first = fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    assert cached_first is False

    confirmed_gaps.create_confirmed_gap(db_conn, "some brand new requirement never seen before")

    _, cached_after_gap = fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    assert cached_after_gap is False  # cache miss -- recomputed under the new experience state

    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM fit_assessments WHERE listing_id = ?", (listing_id,)
    ).fetchone()["c"]
    assert count == 2  # old cached row untouched, a new one added under the new cache key


def test_new_approved_fact_also_invalidates_the_cache(db_conn):
    from app.workers.intake import ExperienceProfile as EP
    from app.workers.sourcing import get_listing_raw_requirements, ingest_listings

    profile = EP(state_of_residence="North Carolina", max_office_days_per_week="2")
    result = ingest_listings(db_conn, profile)
    listing_id = result["kept_listing_ids"][0]
    raw = get_listing_raw_requirements(db_conn, listing_id)

    fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    fact = experience_facts.create_fact(db_conn, "tool", "Some brand new statement.")
    experience_facts.approve_fact(db_conn, fact["id"])

    _, cached_after_fact = fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    assert cached_after_fact is False


SAMPLE_DESCRIPTION = """
About the role: build agentic AI products.

Requirements:
- 5+ years of Python required
- AWS experience required
- Kubernetes experience preferred
- GraphQL is a plus

Compensation: $100,000 - $120,000
"""


def test_heuristic_extract_requirements_splits_mandatory_and_preferred():
    mandatory, preferred = fit._heuristic_extract_requirements(SAMPLE_DESCRIPTION)
    assert any("python" in m.lower() for m in mandatory)
    assert any("aws" in m.lower() for m in mandatory)
    assert any("kubernetes" in p.lower() for p in preferred)
    assert any("graphql" in p.lower() for p in preferred)


def test_mock_extract_and_assess_fit_produces_a_valid_assessment():
    fact = {"display_id": "EXP-001", "statement": "5+ years of Python required.", "tags": ["python"]}
    profile = make_profile("some other unrelated resume text")
    assessment = fit.mock_extract_and_assess_fit(profile, BASE_LISTING, SAMPLE_DESCRIPTION, facts=[fact])
    for key in fit.FIT_JSON_SCHEMA["required"]:
        assert key in assessment
    python_req = next(r for r in assessment["mandatory_requirements"] if "python" in r["requirement"].lower())
    assert python_req["status"] == fit.STATUS_SUPPORTED
    assert "EXP-001" in python_req["evidence"]


def test_assess_or_reuse_combined_makes_exactly_one_call_and_zero_on_repeat(db_conn, monkeypatch):
    """Section 7's required offline proof, before any live run: repeated execution against an
    unchanged listing and unchanged experience state causes ZERO additional model calls."""
    from app.workers.intake import ExperienceProfile as EP
    from app.workers.sourcing import ingest_listings

    profile = EP(state_of_residence="North Carolina", max_office_days_per_week="2")
    result = ingest_listings(db_conn, profile)  # offline fixture path -- live mode not set yet
    listing_id = result["kept_listing_ids"][0]

    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    call_count = {"n": 0}

    def fake_subprocess_run(*args, **kwargs):
        call_count["n"] += 1
        result_text = json.dumps({
            "mandatory_requirements": [{"requirement": "python", "evidence": None, "status": "undocumented", "confidence": None}],
            "preferred_requirements": [],
            "experience_fit": {"status": "needs_clarification", "notes": "n/a"},
            "work_arrangement_fit": {"status": "match", "notes": "n/a"},
            "schedule_fit": {"status": "unknown", "notes": "n/a"},
            "compensation_fit": {"status": "unverified", "notes": "n/a"},
            "bucket": "needs_clarification",
            "open_questions": ["Have you used python? If so, where/what did you do?"],
        })
        from unittest.mock import MagicMock
        return MagicMock(returncode=0, stdout=json.dumps({"result": result_text}), stderr="")

    monkeypatch.setattr("harness_core.router.subprocess.run", fake_subprocess_run)

    _, cached_first = fit.assess_or_reuse_combined(db_conn, profile, listing_id, SAMPLE_DESCRIPTION)
    assert cached_first is False
    assert call_count["n"] == 1

    for _ in range(3):
        _, cached_repeat = fit.assess_or_reuse_combined(db_conn, profile, listing_id, SAMPLE_DESCRIPTION)
        assert cached_repeat is True
    assert call_count["n"] == 1  # zero additional calls across 3 repeat invocations


def test_assess_or_reuse_combined_uses_a_separate_cache_from_assess_or_reuse(db_conn):
    """The combined flow's cache key folds in SEARCH_POLICY_VERSION -- it must never collide
    with (or be satisfied by) a cache row written by the non-combined assess_or_reuse, and
    vice versa, since they represent different assessment inputs (a raw requirement list vs. a
    full description)."""
    from app.workers.intake import ExperienceProfile as EP
    from app.workers.sourcing import get_listing_raw_requirements, ingest_listings

    profile = EP(state_of_residence="North Carolina", max_office_days_per_week="2")
    result = ingest_listings(db_conn, profile)
    listing_id = result["kept_listing_ids"][0]
    raw = get_listing_raw_requirements(db_conn, listing_id)

    fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    _, cached_combined = fit.assess_or_reuse_combined(db_conn, profile, listing_id, SAMPLE_DESCRIPTION)
    assert cached_combined is False  # not satisfied by assess_or_reuse's cache row

    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM fit_assessments WHERE listing_id = ?", (listing_id,)
    ).fetchone()["c"]
    assert count == 2
