import json
from unittest.mock import MagicMock, patch

from app.pipeline import router


def _fake_completed(stdout, returncode=0):
    return MagicMock(returncode=returncode, stdout=stdout, stderr="")


FIXTURE_POLICY = {
    "version": "v1",
    "tiers": {"cheap": "claude-haiku-4-5-20251001", "strong": "claude-sonnet-5"},
    "tasks": {"fit_assessment": "cheap", "hard_task": "strong"},
    "default_tier": "cheap",
}


def test_resolve_model_uses_the_mapped_tier():
    model, tier = router.resolve_model("fit_assessment", FIXTURE_POLICY)
    assert model == "claude-haiku-4-5-20251001"
    assert tier == "cheap"


def test_resolve_model_escalates_to_strong_tier():
    model, tier = router.resolve_model("hard_task", FIXTURE_POLICY)
    assert model == "claude-sonnet-5"
    assert tier == "strong"


def test_resolve_model_falls_back_to_default_tier_for_unknown_purpose():
    model, tier = router.resolve_model("some_new_task_not_in_policy", FIXTURE_POLICY)
    assert tier == "cheap"
    assert model == "claude-haiku-4-5-20251001"


def test_resolve_model_never_blocks_on_an_empty_policy():
    model, tier = router.resolve_model("anything", {})
    assert model == router._FALLBACK_MODEL
    assert tier == router._FALLBACK_TIER


def test_call_model_passes_the_resolved_model_to_the_cli(db_conn):
    with patch("harness_core.router.subprocess.run", return_value=_fake_completed(json.dumps({"result": "ok"}))) as mock_run:
        router.call_model(db_conn, "prompt text", purpose="fit_assessment", routing_policy=FIXTURE_POLICY)
    args = mock_run.call_args[0][0]
    assert "claude-haiku-4-5-20251001" in args
    assert "--restricted" in args and "--strict-mcp-config" in args


def test_resolve_model_tier_override_bypasses_the_policy_mapping():
    model, tier = router.resolve_model("fit_assessment", FIXTURE_POLICY, tier_override="strong")
    assert tier == "strong"
    assert model == "claude-sonnet-5"


def test_call_model_tier_override_is_passed_through(db_conn):
    with patch("harness_core.router.subprocess.run", return_value=_fake_completed(json.dumps({"result": "ok"}))) as mock_run:
        router.call_model(db_conn, "prompt text", purpose="fit_assessment", routing_policy=FIXTURE_POLICY, tier_override="strong")
    args = mock_run.call_args[0][0]
    assert "claude-sonnet-5" in args


def test_call_model_escalates_a_strong_task_to_sonnet(db_conn):
    with patch("harness_core.router.subprocess.run", return_value=_fake_completed(json.dumps({"result": "ok"}))) as mock_run:
        router.call_model(db_conn, "prompt text", purpose="hard_task", routing_policy=FIXTURE_POLICY)
    args = mock_run.call_args[0][0]
    assert "claude-sonnet-5" in args


def test_real_routing_policy_loads_and_routes_fit_assessment_to_cheap():
    policy = router.load_routing_policy()
    model, tier = router.resolve_model("fit_assessment", policy)
    assert tier == "cheap"
    assert model == "claude-haiku-4-5-20251001"


def test_routing_policy_hash_is_stable_and_nonempty():
    h1 = router.routing_policy_hash()
    h2 = router.routing_policy_hash()
    assert h1 == h2
    assert h1
