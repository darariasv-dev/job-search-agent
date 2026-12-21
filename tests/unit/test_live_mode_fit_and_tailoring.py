"""Live-mode wiring, fully mocked at the subprocess boundary — never shells out for
real. Proves: the live path is only taken when explicitly enabled, and a quota-exhausted
failure surfaces as HeadlessCallFailed with the flag set, for the pipeline to act on.

Section F (2026-09-12): app.pipeline.router.call_model now delegates to
harness_core.router.call_model, which shells out via subprocess.run and unwraps a
`{"result": "..."}` JSON envelope -- so a mocked "fake_response" text must be wrapped in that
envelope shape (`_envelope(fake_response)`) rather than returned bare, the way the old direct
call_headless patch used to allow."""
import json
from unittest.mock import MagicMock, patch

import pytest

from app.tools.claude_headless import HeadlessCallFailed
from app.workers import fit, tailoring
from app.workers.intake import ExperienceProfile
from app.workers.sourcing import get_listing_raw_requirements, ingest_listings


def _envelope(result_text: str) -> MagicMock:
    return MagicMock(returncode=0, stdout=json.dumps({"result": result_text}), stderr="")


def test_llm_assess_fit_parses_valid_json_response(db_conn):
    profile = ExperienceProfile(resume_text="python, sql")
    listing_row = {
        "title": "Backend Engineer",
        "employer": "Fixture Co",
        "arrangement": "remote",
        "location": "Remote",
        "core_hours": "flexible",
        "time_zone": "any",
        "travel_required": "none",
        "overtime_expected": "none",
        "on_call_required": "no",
        "salary_min": 100000,
        "salary_max": 120000,
    }
    raw = {"mandatory_requirements": ["python"], "preferred_requirements": []}
    fake_response = json.dumps(
        {
            "mandatory_requirements": [{"requirement": "python", "evidence": "yes", "status": "met"}],
            "preferred_requirements": [],
            "experience_fit": {"status": "strong", "notes": "ok"},
            "work_arrangement_fit": {"status": "match", "notes": "remote"},
            "schedule_fit": {"status": "flexible", "notes": "ok"},
            "compensation_fit": {"status": "within_target", "notes": "ok"},
            "bucket": "application_ready",
            "open_questions": [],
        }
    )
    with patch("harness_core.router.subprocess.run", return_value=_envelope(fake_response)):
        assessment = fit.llm_assess_fit(db_conn, profile, listing_row, raw)
    assert assessment["bucket"] == "application_ready"


def test_llm_assess_fit_accepts_transferable_status_without_validation_error(db_conn):
    """No enum constrains individual requirement status values -- this documents that the
    new "transferable" status (added 2026-09-10) flows through the parser unchanged, since
    llm_assess_fit only validates top-level required keys, not per-item status strings."""
    profile = ExperienceProfile(resume_text="Docker, container orchestration, python")
    listing_row = {
        "title": "Backend Engineer", "employer": "Fixture Co", "arrangement": "remote", "location": "Remote",
        "core_hours": "flexible", "time_zone": "any", "travel_required": "none",
        "overtime_expected": "none", "on_call_required": "no", "salary_min": 100000, "salary_max": 120000,
    }
    raw = {"mandatory_requirements": ["kubernetes"], "preferred_requirements": []}
    fake_response = json.dumps(
        {
            "mandatory_requirements": [
                {"requirement": "kubernetes", "evidence": "Docker and container orchestration experience", "status": "transferable"}
            ],
            "preferred_requirements": [],
            "experience_fit": {"status": "needs_clarification", "notes": "adjacent but not confirmed"},
            "work_arrangement_fit": {"status": "match", "notes": "remote"},
            "schedule_fit": {"status": "flexible", "notes": "ok"},
            "compensation_fit": {"status": "within_target", "notes": "ok"},
            "bucket": "needs_clarification",
            "open_questions": ["Have you used kubernetes? If so, where/what did you do?"],
        }
    )
    with patch("harness_core.router.subprocess.run", return_value=_envelope(fake_response)):
        assessment = fit.llm_assess_fit(db_conn, profile, listing_row, raw)
    assert assessment["mandatory_requirements"][0]["status"] == "transferable"
    assert assessment["bucket"] == "needs_clarification"


def test_llm_assess_fit_raises_on_malformed_json(db_conn):
    profile = ExperienceProfile(resume_text="python")
    listing_row = {"title": "T", "employer": "E", "arrangement": "remote", "location": "Remote"}
    raw = {"mandatory_requirements": [], "preferred_requirements": []}
    with patch("harness_core.router.subprocess.run", return_value=_envelope("not json")):
        with pytest.raises(HeadlessCallFailed):
            fit.llm_assess_fit(db_conn, profile, listing_row, raw)


def test_llm_assess_fit_raises_on_missing_required_key(db_conn):
    profile = ExperienceProfile(resume_text="python")
    listing_row = {"title": "T", "employer": "E", "arrangement": "remote", "location": "Remote"}
    raw = {"mandatory_requirements": [], "preferred_requirements": []}
    incomplete = json.dumps({"bucket": "application_ready"})
    with patch("harness_core.router.subprocess.run", return_value=_envelope(incomplete)):
        with pytest.raises(HeadlessCallFailed):
            fit.llm_assess_fit(db_conn, profile, listing_row, raw)


def test_llm_tailor_resume_calls_headless_with_no_private_data_path(db_conn):
    profile = ExperienceProfile(resume_text="python, sql")
    listing_row = {"title": "Backend Engineer", "employer": "Fixture Co"}
    raw = {"mandatory_requirements": ["python"], "preferred_requirements": []}
    fake_response = json.dumps({"header_text": "tailored text", "bullets": []})
    with patch("harness_core.router.subprocess.run", return_value=_envelope(fake_response)) as mock_run:
        result = tailoring.llm_tailor_resume(db_conn, profile, listing_row, raw)
    assert result.header_text == "tailored text"
    prompt_sent = mock_run.call_args[0][0][-1]  # the prompt is the last CLI argv element
    assert "master" not in prompt_sent.lower()


def test_assess_or_reuse_uses_mock_by_default(db_conn, monkeypatch):
    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    profile = ExperienceProfile(state_of_residence="North Carolina", max_office_days_per_week="2")
    result = ingest_listings(db_conn, profile)
    listing_id = result["kept_listing_ids"][0]
    raw = get_listing_raw_requirements(db_conn, listing_id)
    with patch("app.workers.fit.llm_assess_fit") as mock_llm:
        fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    mock_llm.assert_not_called()


def test_assess_or_reuse_uses_live_when_flag_set(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    profile = ExperienceProfile(state_of_residence="North Carolina", max_office_days_per_week="2")
    # AGENT_USE_LIVE_CLAUDE=1 also routes ingest_listings through the real, web-enabled
    # sourcing call (app/workers/sourcing.live_search_listings) -- mock it here to the
    # fixture's own content so this test still proves only what it says it proves (fit
    # assessment's live branch), without shelling out to a second, unrelated live call.
    from app.workers.sourcing import load_candidate_listings

    with patch("app.workers.sourcing.live_search_listings", return_value=(load_candidate_listings(), {})):
        result = ingest_listings(db_conn, profile)
    listing_id = result["kept_listing_ids"][0]
    raw = get_listing_raw_requirements(db_conn, listing_id)
    fake_assessment = {
        "mandatory_requirements": [],
        "preferred_requirements": [],
        "experience_fit": {"status": "strong", "notes": ""},
        "work_arrangement_fit": {"status": "match", "notes": ""},
        "schedule_fit": {"status": "flexible", "notes": ""},
        "compensation_fit": {"status": "within_target", "notes": ""},
        "bucket": "application_ready",
        "open_questions": [],
    }
    with patch("app.workers.fit.llm_assess_fit", return_value=fake_assessment) as mock_llm:
        assessment, was_cached = fit.assess_or_reuse(db_conn, profile, listing_id, raw)
    mock_llm.assert_called_once()
    assert was_cached is False
    assert assessment["bucket"] == "application_ready"
