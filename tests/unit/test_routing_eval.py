"""app/pipeline/routing_eval.py -- pure logic only, no live model calls. run_task_eval's live
behavior is covered separately with a mocked router.call_model."""
import json
from unittest.mock import patch

import pytest
import yaml

from app.pipeline import routing_eval


def test_outcomes_agree_when_bucket_and_counts_match():
    cheap = {"bucket": "needs_clarification", "mandatory_count": 5, "supported_count": 3, "supported_ratio": 0.6}
    strong = {"bucket": "needs_clarification", "mandatory_count": 5, "supported_count": 3, "supported_ratio": 0.6}
    assert routing_eval._outcomes_agree(cheap, strong) is True


def test_outcomes_disagree_on_different_bucket():
    cheap = {"bucket": "application_ready", "mandatory_count": 5, "supported_count": 5, "supported_ratio": 1.0}
    strong = {"bucket": "needs_clarification", "mandatory_count": 5, "supported_count": 4, "supported_ratio": 0.8}
    assert routing_eval._outcomes_agree(cheap, strong) is False


def test_outcomes_agree_despite_paraphrase_differences_within_tolerance():
    """The exact real-world case the earlier 1-posting eval got wrong: cheap and strong
    extract slightly different phrasing but land on the same practical outcome."""
    cheap = {"bucket": "needs_clarification", "mandatory_count": 7, "supported_count": 3, "supported_ratio": 3 / 7}
    strong = {"bucket": "needs_clarification", "mandatory_count": 7, "supported_count": 3, "supported_ratio": 3 / 7}
    assert routing_eval._outcomes_agree(cheap, strong) is True


def test_outcomes_disagree_when_mandatory_count_differs_by_more_than_one():
    cheap = {"bucket": "needs_clarification", "mandatory_count": 3, "supported_count": 1, "supported_ratio": 1 / 3}
    strong = {"bucket": "needs_clarification", "mandatory_count": 6, "supported_count": 2, "supported_ratio": 1 / 3}
    assert routing_eval._outcomes_agree(cheap, strong) is False


def test_outcomes_disagree_when_supported_ratio_differs_too_much():
    cheap = {"bucket": "needs_clarification", "mandatory_count": 10, "supported_count": 1, "supported_ratio": 0.1}
    strong = {"bucket": "needs_clarification", "mandatory_count": 10, "supported_count": 6, "supported_ratio": 0.6}
    assert routing_eval._outcomes_agree(cheap, strong) is False


def test_decide_tier_proven_at_or_above_090():
    assert routing_eval.decide_tier(0.90) == ("cheap", "proven")
    assert routing_eval.decide_tier(0.95) == ("cheap", "proven")


def test_decide_tier_borderline_between_075_and_090():
    assert routing_eval.decide_tier(0.80) == ("cheap", "borderline")
    assert routing_eval.decide_tier(0.75) == ("cheap", "borderline")


def test_decide_tier_escalated_below_075():
    assert routing_eval.decide_tier(0.74) == ("strong", "escalated")
    assert routing_eval.decide_tier(0.0) == ("strong", "escalated")


def test_decide_tier_escalated_when_no_evidence_at_all():
    """Absence of any successful comparison is never treated as proof cheap is fine."""
    assert routing_eval.decide_tier(None) == ("strong", "escalated")


def test_load_fixtures_reads_the_shipped_sample_postings():
    fixtures = routing_eval.load_fixtures()
    assert len(fixtures) == 3  # synthetic samples; record 30-50 real ones for a live study
    for f in fixtures:
        assert f["employer"]
        assert f["title"]
        assert f["description_text"]


def test_apply_to_policy_escalates_task_and_preserves_header_comments(tmp_path):
    path = tmp_path / "model_routing.v1.yaml"
    path.write_text(
        "# A comment header.\n# Second line.\nversion: v1\n"
        "tiers:\n  cheap: haiku\n  strong: sonnet\n"
        "tasks:\n  fit_assessment: cheap\n"
        "default_tier: cheap\n"
    )
    summary = {
        "task": "fit_assessment", "agreement_rate": 0.5, "decision": "escalated",
        "compared": 30, "fixtures_total": 35, "evaluated_at": "2026-09-12T00:00:00Z",
    }
    routing_eval.apply_to_policy(summary, policy_path=path)

    text = path.read_text()
    assert "# A comment header." in text
    assert "# Second line." in text
    reloaded = yaml.safe_load(text)
    assert reloaded["tasks"]["fit_assessment"] == "strong"
    assert reloaded["eval_status"]["fit_assessment"]["decision"] == "escalated"
    assert reloaded["eval_status"]["fit_assessment"]["agreement_rate"] == 0.5


def test_apply_to_policy_never_downgrades_on_proven_or_borderline(tmp_path):
    path = tmp_path / "model_routing.v1.yaml"
    path.write_text("tasks:\n  fit_assessment: strong\n")
    summary = {
        "task": "fit_assessment", "agreement_rate": 0.95, "decision": "proven",
        "compared": 30, "fixtures_total": 30, "evaluated_at": "2026-09-12T00:00:00Z",
    }
    routing_eval.apply_to_policy(summary, policy_path=path)
    reloaded = yaml.safe_load(path.read_text())
    # "proven" never auto-downgrades an already-strong task back to cheap.
    assert reloaded["tasks"]["fit_assessment"] == "strong"
    assert reloaded["eval_status"]["fit_assessment"]["decision"] == "proven"


class _FakeProfile:
    resume_text = "Solutions Engineer, ~2 years."


def _fake_response(bucket="needs_clarification", mandatory_count=4, supported_count=2):
    mandatory = [
        {"requirement": f"req {i}", "status": "supported" if i < supported_count else "undocumented", "confidence": "direct" if i < supported_count else None}
        for i in range(mandatory_count)
    ]
    return json.dumps({
        "mandatory_requirements": mandatory, "preferred_requirements": [],
        "experience_fit": {"status": "n/a", "notes": "n/a"},
        "work_arrangement_fit": {"status": "n/a", "notes": "n/a"},
        "schedule_fit": {"status": "n/a", "notes": "n/a"},
        "compensation_fit": {"status": "n/a", "notes": "n/a"},
        "bucket": bucket, "open_questions": [],
    })


def test_run_task_eval_persists_spot_check_files_and_summary(tmp_path, db_conn):
    fixtures = [
        {"employer": "Acme", "title": "AI PM", "provider": "greenhouse", "arrangement": "remote",
         "location": "Remote", "description_text": "Real posting text " * 50},
        {"employer": "Beta", "title": "AI Engineer", "provider": "lever", "arrangement": "remote",
         "location": "Remote", "description_text": "Another real posting " * 50},
    ]
    with patch("harness_core.evals.router_module.call_model", return_value=_fake_response()):
        summary = routing_eval.run_task_eval(
            db_conn, "combined_extraction_and_fit_assessment", fixtures, _FakeProfile(), [], tmp_path,
        )

    assert summary["compared"] == 2
    assert summary["call_failures"] == 0
    assert summary["agreement_rate"] == 1.0
    assert summary["decision"] == "proven"

    task_dir = tmp_path / "combined_extraction_and_fit_assessment"
    assert (task_dir / "spot_check_001.json").exists()
    assert (task_dir / "spot_check_002.json").exists()
    assert (task_dir / "summary.json").exists()
    spot_check = json.loads((task_dir / "spot_check_001.json").read_text())
    assert spot_check["agree"] is True
    assert "cheap_output" in spot_check and "strong_output" in spot_check


def test_run_task_eval_resumes_from_disk_without_re_calling(tmp_path, db_conn):
    """Confirmed necessary live 2026-09-12: a background run was killed by the OS partway
    through -- already-completed comparisons must not be re-paid for on a subsequent run."""
    fixtures = [
        {"employer": "Acme", "title": "AI PM", "provider": "greenhouse", "arrangement": "remote",
         "location": "Remote", "description_text": "Real posting text " * 50},
    ]
    call_count = {"n": 0}

    def counting_call_model(conn, prompt, purpose, routing_policy=None, json_schema=None, tier_override=None):
        call_count["n"] += 1
        return _fake_response()

    with patch("harness_core.evals.router_module.call_model", side_effect=counting_call_model):
        routing_eval.run_task_eval(db_conn, "fit_assessment", fixtures, _FakeProfile(), [], tmp_path)
    assert call_count["n"] == 2  # cheap + strong

    with patch("harness_core.evals.router_module.call_model", side_effect=counting_call_model):
        summary = routing_eval.run_task_eval(db_conn, "fit_assessment", fixtures, _FakeProfile(), [], tmp_path)
    assert call_count["n"] == 2  # unchanged -- resumed from disk, no new calls
    assert summary["compared"] == 1


def test_run_task_eval_resume_false_always_recalls(tmp_path, db_conn):
    fixtures = [
        {"employer": "Acme", "title": "AI PM", "provider": "greenhouse", "arrangement": "remote",
         "location": "Remote", "description_text": "Real posting text " * 50},
    ]
    call_count = {"n": 0}

    def counting_call_model(conn, prompt, purpose, routing_policy=None, json_schema=None, tier_override=None):
        call_count["n"] += 1
        return _fake_response()

    with patch("harness_core.evals.router_module.call_model", side_effect=counting_call_model):
        routing_eval.run_task_eval(db_conn, "fit_assessment", fixtures, _FakeProfile(), [], tmp_path, resume=False)
        routing_eval.run_task_eval(db_conn, "fit_assessment", fixtures, _FakeProfile(), [], tmp_path, resume=False)
    assert call_count["n"] == 4


def test_run_task_eval_survives_a_call_failure_and_excludes_it_from_agreement(tmp_path, db_conn):
    from app.pipeline.router import HeadlessCallFailed

    fixtures = [
        {"employer": "Acme", "title": "AI PM", "provider": "greenhouse", "arrangement": "remote",
         "location": "Remote", "description_text": "Real posting text " * 50},
        {"employer": "Beta", "title": "AI Engineer", "provider": "lever", "arrangement": "remote",
         "location": "Remote", "description_text": "Another real posting " * 50},
    ]
    call_count = {"n": 0}

    def flaky_call_model(conn, prompt, purpose, routing_policy=None, json_schema=None, tier_override=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise HeadlessCallFailed("headless call timed out")
        return _fake_response()

    with patch("harness_core.evals.router_module.call_model", side_effect=flaky_call_model):
        summary = routing_eval.run_task_eval(
            db_conn, "combined_extraction_and_fit_assessment", fixtures, _FakeProfile(), [], tmp_path,
        )

    assert summary["call_failures"] == 1
    assert summary["compared"] == 1
    assert summary["agreement_rate"] == 1.0  # only the successful comparison counts


# --- Router extension (2026-09-13): candidate tier vs the on-disk strong reference -----------

_FIXTURE = {"employer": "Acme", "title": "AI PM", "provider": "greenhouse", "arrangement": "remote",
            "location": "Remote", "description_text": "Real posting text " * 50}


def test_free_tier_eval_reuses_reference_outputs_and_calls_only_the_candidate(tmp_path, db_conn):
    # An earlier cheap-vs-strong study left its spot-check files behind.
    earlier = tmp_path / "fit_assessment"
    earlier.mkdir()
    (earlier / "spot_check_001.json").write_text(json.dumps({"index": 1, "cheap_output": {}, "strong_output": json.loads(_fake_response()), "agree": True}))
    (earlier / "spot_check_002.json").write_text(json.dumps({"index": 2, "failure_class": "timeout", "error": "x"}))
    reference = routing_eval.load_reference_outputs("fit_assessment", tmp_path)
    assert set(reference) == {1}

    calls = []

    def recording_call_model(conn, prompt, purpose, routing_policy=None, json_schema=None, tier_override=None, **kwargs):
        calls.append((tier_override, kwargs.get("timeout_seconds")))
        return _fake_response()

    with patch("harness_core.evals.router_module.call_model", side_effect=recording_call_model):
        summary = routing_eval.run_task_eval(db_conn, "fit_assessment", [_FIXTURE, _FIXTURE], _FakeProfile(), [], tmp_path,
                                             tiers=("free", "strong"), reference_outputs=reference, timeout_seconds=900)
    # fixture 1: free only (reference reused); fixture 2: free + strong (no reference on disk).
    assert calls == [("free", 900), ("free", 900), ("strong", 900)]
    assert summary["candidate_tier"] == "free" and summary["reference_tier"] == "strong"
    assert summary["compared"] == 2 and summary["decision"] == "proven" and summary["tier"] == "free"
    task_dir = tmp_path / "fit_assessment--free"
    record = json.loads((task_dir / "spot_check_001.json").read_text())
    assert record["strong_source"] == "reference" and "free_output" in record and "free_seconds" in record
    assert (earlier / "spot_check_001.json").exists()  # the earlier study is untouched


def test_apply_tier_result_records_always_and_flips_only_on_proven(tmp_path):
    path = tmp_path / "routing.yaml"
    path.write_text("# Header.\nversion: v2\ntiers:\n  free: {provider: ollama, model: m}\n  cheap: {provider: claude_cli, model: h}\n"
                    "  strong: {provider: claude_cli, model: s}\ntasks:\n  fit_assessment: cheap\n  combined_extraction_and_fit_assessment: strong\n"
                    "default_tier: cheap\n")
    base = {"task": "fit_assessment", "compared": 35, "fixtures_total": 35, "call_failures": 0,
            "candidate_tier": "free", "reference_tier": "strong", "evaluated_at": "now"}

    borderline = {**base, "agreement_rate": 0.8, "decision": "borderline"}
    assert routing_eval.apply_tier_result(borderline, flip=True, policy_path=path) is False
    policy = yaml.safe_load(path.read_text())
    assert policy["tasks"]["fit_assessment"] == "cheap"
    assert policy["eval_status_by_tier"]["fit_assessment"]["free"]["agreement_rate"] == 0.8

    proven = {**base, "agreement_rate": 0.914, "decision": "proven"}
    assert routing_eval.apply_tier_result(proven, flip=False, policy_path=path) is False
    assert yaml.safe_load(path.read_text())["tasks"]["fit_assessment"] == "cheap"
    assert routing_eval.apply_tier_result(proven, flip=True, policy_path=path) is True
    policy = yaml.safe_load(path.read_text())
    assert policy["tasks"]["fit_assessment"] == "free"
    assert policy["tasks"]["combined_extraction_and_fit_assessment"] == "strong"
    assert path.read_text().startswith("# Header.")


def test_apply_tier_result_never_flips_a_pinned_purpose(tmp_path):
    from app.pipeline import router
    path = tmp_path / "routing.yaml"
    path.write_text("tasks:\n  resume_tailoring: strong\n")
    proven = {"task": "resume_tailoring", "agreement_rate": 1.0, "decision": "proven", "compared": 35, "fixtures_total": 35,
              "call_failures": 0, "candidate_tier": "free", "reference_tier": "strong", "evaluated_at": "now"}
    assert "resume_tailoring" in router.EMPLOYER_FACING_STRONG
    assert routing_eval.apply_tier_result(proven, flip=True, policy_path=path) is False
    policy = yaml.safe_load(path.read_text())
    assert policy["tasks"]["resume_tailoring"] == "strong"
    assert policy["eval_status_by_tier"]["resume_tailoring"]["free"]["decision"] == "proven"  # measured, recorded, not applied


def test_tier_dir_name_keeps_the_cheap_study_where_it_is():
    assert routing_eval.tier_dir_name("fit_assessment", "cheap") == "fit_assessment"
    assert routing_eval.tier_dir_name("fit_assessment", "free") == "fit_assessment--free"


def test_real_reference_outputs_exist_for_the_recorded_study():
    """The 2026-09-12 study's spot-check files are the reference a free-tier run reuses."""
    reference = routing_eval.load_reference_outputs("fit_assessment")
    if not reference:
        pytest.skip("no persisted study on this machine")
    assert len(reference) >= 30
    assert all("mandatory_requirements" in o for o in reference.values())
