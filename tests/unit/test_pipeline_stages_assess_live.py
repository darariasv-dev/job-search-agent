"""Section B1 (2026-09-12): assess_live wires the real production combined-assessment call
(app.workers.fit.llm_extract_and_assess_fit) into the pipeline harness, through the SAME
cache/years-gate/fact-ID-verification gates assess_from_mock already proved offline. These
tests patch llm_extract_and_assess_fit itself (never a live subprocess) and simulate the
ledger row it would have written, so the suite stays fully offline while still proving
assess_live reads real per-call usage back out of the ledger rather than inventing it."""
from unittest.mock import patch

from app.db.connection import init_db
from app.pipeline import cache as cache_module
from app.pipeline import stages
from app.pipeline.records import EligibilityInfo, FetchedJob
from app.tasks.models import now_iso
from app.workers.intake import ExperienceProfile

FACTS_BY_ID = {
    "fact-1": {
        "id": "fact-1", "fact_type": "experience", "employer": "Acme",
        "role": "Solutions Engineer", "start_date": "2020-01-01", "end_date": "2022-01-01",
        "statement": "Built AI-powered product surfaces.", "approved": True,
    },
}
SCORING_POLICY = {
    "version": "v1", "mandatory_weight": 1.0, "preferred_weight": 0.4,
    "supported_direct_credit": 1.0, "supported_transferable_credit": 0.5,
    "undocumented_credit": 0.0, "confirmed_absent_credit": 0.0,
    "undocumented_mandatory_ratio_cap": 0.20, "eligible_score_threshold": 0.80,
}


def _fetched_job(title="AI Rollout Advisor, Solutions Engineer", employer="Examplesoft", eligibility_status="eligible"):
    return FetchedJob(
        employer=employer, provider="greenhouse", board_token="examplesoft2", provider_job_id="1",
        source_url="https://job-boards.greenhouse.io/examplesoft2/jobs/1",
        canonical_url="https://job-boards.greenhouse.io/examplesoft2/jobs/1",
        title=title, location_raw="Remote", retrieved_at=now_iso(),
        listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]},
        screen_decision="pass", description_text="Full posting text.",
        content_hash="content-hash-1",
        eligibility=EligibilityInfo(status=eligibility_status),
    )


def _profile():
    return ExperienceProfile(resume_text="Solutions Engineer, ~2 years.", state_of_residence="CO", max_office_days_per_week="2")


def _fake_raw_assessment():
    return {
        "mandatory_requirements": [
            {"requirement": "2+ years related experience", "status": "supported", "evidence": "fact-1", "confidence": "direct"},
        ],
        "preferred_requirements": [],
    }


def _insert_fake_ledger_row(conn, call_id):
    conn.execute(
        "INSERT INTO headless_calls (id, task_id, purpose, started_at, finished_at, success, "
        "input_tokens, cache_creation_input_tokens, cache_read_input_tokens, output_tokens) "
        "VALUES (?, NULL, 'combined_extraction_and_fit_assessment', ?, ?, 1, ?, ?, ?, ?)",
        (call_id, now_iso(), now_iso(), 1200, 300, 0, 450),
    )
    conn.commit()


def test_assess_live_calls_the_real_combined_assessment_and_reads_ledger_usage(tmp_path):
    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")

    def fake_llm_call(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        _insert_fake_ledger_row(conn_arg, "call-1")
        return _fake_raw_assessment()

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm_call):
        assessments, demotions, call_failures, skipped_unresolved_eligibility = stages.assess_live(
            conn, [_fetched_job()], _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn,
        )

    assert len(assessments) == 1
    assessment = assessments[0]
    assert assessment.usage.input == 1200
    assert assessment.usage.cache_creation == 300
    assert assessment.usage.cache_read == 0
    assert assessment.usage.output == 450
    assert demotions == []


def test_assess_live_second_call_is_a_cache_hit_with_zero_model_calls(tmp_path):
    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")
    call_count = 0

    def fake_llm_call(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        nonlocal call_count
        call_count += 1
        _insert_fake_ledger_row(conn_arg, f"call-{call_count}")
        return _fake_raw_assessment()

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm_call):
        stages.assess_live(
            conn, [_fetched_job()], _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn,
        )
        stages.assess_live(
            conn, [_fetched_job()], _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn,
        )

    assert call_count == 1


def test_assess_live_respects_max_assessments_bound(tmp_path):
    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")
    call_count = 0

    def fake_llm_call(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        nonlocal call_count
        call_count += 1
        _insert_fake_ledger_row(conn_arg, f"call-{call_count}")
        return _fake_raw_assessment()

    jobs = [
        _fetched_job(title="AI Rollout Advisor, Solutions Engineer", employer="Examplesoft"),
        _fetched_job(title="Forward Deployed Builder", employer="builderco"),
        _fetched_job(title="Product Manager", employer="builderco"),
    ]
    for i, job in enumerate(jobs):
        job.content_hash = f"content-hash-{i}"

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm_call):
        assessments, _, _call_failures, _skipped = stages.assess_live(
            conn, jobs, _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn, max_assessments=2,
        )

    assert call_count == 2
    assert len(assessments) == 2


def test_assess_live_survives_a_headless_timeout_instead_of_crashing(tmp_path):
    """Section D (2026-09-12): confirmed live against "builderco | Forward Deployed Builder" -- a
    real >120s CLI timeout previously propagated as an uncaught HeadlessCallFailed and crashed
    the whole run. Now caught, classified, and recorded in call_failures; the run continues to
    any remaining candidates instead of dying."""
    from app.tools.claude_headless import HeadlessCallFailed

    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")

    def fake_llm_call(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        raise HeadlessCallFailed("headless call timed out")

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm_call):
        assessments, demotions, call_failures, skipped_unresolved_eligibility = stages.assess_live(
            conn, [_fetched_job()], _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn,
        )

    assert assessments == []
    assert len(call_failures) == 1
    assert call_failures[0]["employer"] == "Examplesoft"
    assert call_failures[0]["failure_class"] == "timeout"


def test_assess_live_continues_past_a_failed_call_to_the_next_candidate(tmp_path):
    from app.tools.claude_headless import HeadlessCallFailed

    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")
    call_log = []

    def fake_llm_call(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        call_log.append(listing_row["employer"])
        if listing_row["employer"] == "Examplesoft":
            raise HeadlessCallFailed("headless call timed out")
        _insert_fake_ledger_row(conn_arg, f"call-{len(call_log)}")
        return _fake_raw_assessment()

    jobs = [
        _fetched_job(title="AI Rollout Advisor, Solutions Engineer", employer="Examplesoft"),
        _fetched_job(title="Forward Deployed Builder", employer="builderco"),
    ]
    for i, job in enumerate(jobs):
        job.content_hash = f"content-hash-{i}"

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm_call):
        assessments, demotions, call_failures, skipped_unresolved_eligibility = stages.assess_live(
            conn, jobs, _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn, max_assessments=2,
        )

    assert len(call_failures) == 1
    assert len(assessments) == 1
    assert assessments[0].employer == "builderco"


def test_assess_live_skips_unresolved_eligibility_without_spending(tmp_path):
    """Real gap caught 2026-09-12: screen_decision=='pass' only ever meant the domain check
    resolved -- a listing with workplace_type "remote_unclear" can reach 'pass' while
    eligibility.status stays 'unresolved' (never assumed nationwide from an ambiguous
    string). assess_live must never spend a real model call on such a listing."""
    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")
    call_count = {"n": 0}

    def fake_llm_call(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        call_count["n"] += 1
        return _fake_raw_assessment()

    job = _fetched_job(eligibility_status="unresolved")
    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm_call):
        assessments, demotions, call_failures, skipped = stages.assess_live(
            conn, [job], _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn,
        )

    assert call_count["n"] == 0
    assert assessments == []
    assert len(skipped) == 1
    assert skipped[0]["employer"] == "Examplesoft"
    assert skipped[0]["eligibility_status"] == "unresolved"


def test_assess_live_continues_past_unresolved_eligibility_to_the_next_candidate(tmp_path):
    conn = init_db(tmp_path / "ledger.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")

    def fake_llm_call(conn_arg, profile, listing_row, description_text, facts=None, task_id=None):
        return _fake_raw_assessment()

    jobs = [
        _fetched_job(title="Ambiguous Remote Role", employer="Acme", eligibility_status="unresolved"),
        _fetched_job(title="Confirmed Remote Role", employer="Beta", eligibility_status="eligible"),
    ]
    for i, job in enumerate(jobs):
        job.content_hash = f"content-hash-{i}"

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm_call):
        assessments, demotions, call_failures, skipped = stages.assess_live(
            conn, jobs, _profile(), FACTS_BY_ID, SCORING_POLICY,
            scoring_policy_version="v1", taxonomy_hash="tax-1", facts_hash="facts-1",
            cache_conn=cache_conn, max_assessments=2,
        )

    assert len(skipped) == 1
    assert skipped[0]["employer"] == "Acme"
    assert len(assessments) == 1
    assert assessments[0].employer == "Beta"
