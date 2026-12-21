"""Router extension (2026-09-13): per-provider demotion logging and the auto-escalation rule
on the assess_live path. Offline -- fit.llm_extract_and_assess_fit is stubbed; the policy
is the real file (read-only); the demotion log is a tmp file via conftest."""
import json
from unittest.mock import patch

from app.db.connection import init_db
from app.pipeline import cache as cache_module
from app.pipeline import provider_demotions, router, stages
from app.pipeline.records import EligibilityInfo, FetchedJob
from app.tasks.models import now_iso
from app.workers.intake import ExperienceProfile

# Keyed by display id: stages._fact_ids_in_evidence matches EXP-nnn and _build_assessment
# validates those against facts_by_id's KEYS.
FACTS_BY_ID = {"EXP-001": {"id": "EXP-001", "display_id": "EXP-001", "fact_type": "experience", "employer": "Acme",
                          "role": "Solutions Engineer", "start_date": "2020-01-01", "end_date": "2022-01-01",
                          "statement": "Built AI-powered product surfaces.", "approved": True}}
POLICY = {"version": "v3", "mandatory_weight": 1.0, "preferred_weight": 0.4, "supported_direct_credit": 1.0,
          "supported_transferable_credit": 0.5, "undocumented_credit": 0.0, "confirmed_absent_credit": 0.0,
          "undocumented_mandatory_ratio_cap": 0.20, "eligible_score_threshold": 0.80}
PROFILE = ExperienceProfile(resume_text="x", state_of_residence="NC", max_office_days_per_week="4")
PURPOSE = "combined_extraction_and_fit_assessment"

# A policy that routes the combined task to the free tier -- the shape a post-eval flip would
# produce -- so the escalation rule has somewhere to escalate FROM.
FREE_POLICY = {
    "providers": {"claude_cli": {"type": "claude_cli"}, "ollama": {"type": "ollama", "base_url": "http://127.0.0.1:11434"}},
    "tiers": {"free": {"provider": "ollama", "model": "qwen3:4b"},
              "cheap": {"provider": "claude_cli", "model": "claude-haiku-4-5-20251001"},
              "strong": {"provider": "claude_cli", "model": "claude-sonnet-5"}},
    "tasks": {PURPOSE: "free", "fit_assessment": "cheap"}, "default_tier": "cheap",
}


def _job(n=1):
    return FetchedJob(employer="Acme", provider="greenhouse", board_token="acme", provider_job_id=str(n),
                      source_url=f"https://job-boards.greenhouse.io/acme/jobs/{n}",
                      canonical_url=f"https://job-boards.greenhouse.io/acme/jobs/{n}",
                      title="Solutions Engineer", location_raw="Remote", retrieved_at=now_iso(),
                      listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]},
                      screen_decision="pass", description_text="Posting.", content_hash=f"c{n}",
                      eligibility=EligibilityInfo(status="eligible"))


def _raw(supported_with_ids=2, fabricated=0):
    items = [{"requirement": f"Real skill {i}", "status": "supported", "evidence": "EXP-001", "confidence": "direct"}
             for i in range(supported_with_ids)]
    items += [{"requirement": f"Made-up skill {i}", "status": "supported", "evidence": "none"} for i in range(fabricated)]
    return {"mandatory_requirements": items, "preferred_requirements": []}


def _run(tmp_path, raw, policy=FREE_POLICY, job=None):
    conn = init_db(tmp_path / f"ledger-{job.content_hash if job else 'x'}.db")
    cache_conn = cache_module.get_connection(tmp_path / "assessments.db")
    seen = {}

    def fake_llm(conn_arg, profile, listing_row, description_text, facts=None, task_id=None, **kwargs):
        seen.update(kwargs)
        return raw

    report: dict = {}
    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm), \
         patch.object(router, "load_routing_policy", return_value=policy):
        assessments, demotions, failures, _ = stages.assess_live(
            conn, [job or _job()], PROFILE, FACTS_BY_ID, POLICY, scoring_policy_version="v3", taxonomy_hash="t",
            facts_hash="f", cache_conn=cache_conn, report=report,
        )
    assert failures == []
    return assessments, demotions, seen, report


def test_each_live_assessment_appends_a_provider_record_with_claims_and_demotions(tmp_path):
    _, demotions, seen, report = _run(tmp_path, _raw(supported_with_ids=3, fabricated=1))
    records = provider_demotions.read_records()
    assert len(records) == 1
    assert records[0]["provider"] == "ollama" and records[0]["model"] == "qwen3:4b" and records[0]["purpose"] == PURPOSE
    assert records[0]["supported_claims"] == 4 and records[0]["demoted"] == 1
    assert len(demotions) == 1
    assert seen == {}  # no escalation -> policy route, no tier_override passed
    assert report["route"] == {"provider": "ollama", "model": "qwen3:4b", "tier": "free"}
    assert report["provider_escalation"] is None
    assert report["provider_demotion_rates"][0]["rate"] == 0.25


def test_rate_above_015_over_at_least_5_records_escalates_this_run_to_strong(tmp_path):
    for _ in range(5):
        provider_demotions.record("ollama", "qwen3:4b", PURPOSE, supported_claims=4, demoted=1)  # 5/20 = 0.25
    assessments, _, seen, report = _run(tmp_path, _raw(supported_with_ids=2), job=_job(9))
    assert seen == {"tier_override": "strong"}
    assert report["route"] == {"provider": "claude_cli", "model": "claude-sonnet-5", "tier": "strong"}
    esc = report["provider_escalation"]
    assert esc["from"]["provider"] == "ollama" and esc["to"]["tier"] == "strong" and esc["rate"] == 0.25 and esc["n"] == 5
    events = provider_demotions.escalation_events()
    assert len(events) == 1 and events[0]["action"] == "escalated_to_strong"
    # The assessment made under escalation is logged against the provider that ANSWERED.
    last = provider_demotions.read_records()[-1]
    assert last["provider"] == "claude_cli" and last["model"] == "claude-sonnet-5"


def test_exactly_015_or_too_few_records_does_not_escalate(tmp_path):
    for _ in range(5):
        provider_demotions.record("ollama", "qwen3:4b", PURPOSE, supported_claims=20, demoted=3)  # 15/100 = 0.15 exactly
    assert provider_demotions.should_escalate("ollama") is None
    provider_demotions.LOG_PATH.unlink()
    for _ in range(4):
        provider_demotions.record("ollama", "qwen3:4b", PURPOSE, supported_claims=1, demoted=1)  # 1.0 but n=4
    assert provider_demotions.should_escalate("ollama") is None
    _, _, seen, report = _run(tmp_path, _raw())
    assert seen == {} and report["provider_escalation"] is None


def test_window_is_the_last_20_records_per_provider(tmp_path):
    for _ in range(20):
        provider_demotions.record("ollama", "qwen3:4b", PURPOSE, supported_claims=1, demoted=1)
    for _ in range(20):
        provider_demotions.record("ollama", "qwen3:4b", PURPOSE, supported_claims=1, demoted=0)
    provider_demotions.record("claude_cli", "claude-sonnet-5", PURPOSE, supported_claims=1, demoted=1)
    assert provider_demotions.window_stats("ollama")["rate"] == 0.0
    assert provider_demotions.window_stats("claude_cli")["n"] == 1
    assert provider_demotions.should_escalate("ollama") is None


def test_a_task_already_on_strong_never_consults_the_rule(tmp_path):
    for _ in range(10):
        provider_demotions.record("claude_cli", "claude-sonnet-5", PURPOSE, supported_claims=1, demoted=1)
    real_policy = router.load_routing_policy()  # combined task is strong in the real file
    _, _, seen, report = _run(tmp_path, _raw(), policy=real_policy)
    assert seen == {} and report["provider_escalation"] is None
    assert report["route"]["tier"] == "strong"
    assert provider_demotions.escalation_events() == []


def test_provider_hash_separates_cache_entries_across_backends(tmp_path):
    job = _job(3)
    a1, *_ = _run(tmp_path, _raw(), policy=FREE_POLICY, job=job)
    # Same content, same policy FILE hash (patched loader), different effective backend -> a
    # second live call, not a cache hit: the log gets a second record.
    strong_policy = {**FREE_POLICY, "tasks": {PURPOSE: "strong"}}
    a2, *_ = _run(tmp_path, _raw(), policy=strong_policy, job=job)
    assert len(provider_demotions.read_records()) == 2
    assert a1[0].content_hash == a2[0].content_hash


def test_torn_log_lines_are_skipped(tmp_path):
    provider_demotions.record("ollama", "m", PURPOSE, 2, 0)
    with provider_demotions.LOG_PATH.open("a") as fh:
        fh.write('{"provider": "ollama", "supported_cl\n')
    assert len(provider_demotions.read_records()) == 1
    assert json.loads(provider_demotions.LOG_PATH.read_text().splitlines()[0])["provider"] == "ollama"
