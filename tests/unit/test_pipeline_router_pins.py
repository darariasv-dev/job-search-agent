"""Router extension (2026-09-13): this project's in-code rules over harness_core.router --
employer-facing purposes are pinned to the strong tier no matter what the policy says, the
real policy file parses into provider-qualified tiers, and provider_hash tracks the effective
backend. Offline; no subprocess, no network."""
import json
from unittest.mock import MagicMock, patch

import pytest

from app.pipeline import cache, router

FREE_EVERYTHING_POLICY = {
    "providers": {"claude_cli": {"type": "claude_cli"}, "ollama": {"type": "ollama", "base_url": "http://127.0.0.1:11434"}},
    "tiers": {
        "free": {"provider": "ollama", "model": "local-model"},
        "cheap": {"provider": "claude_cli", "model": "claude-haiku-4-5-20251001"},
        "strong": {"provider": "claude_cli", "model": "claude-sonnet-5"},
    },
    "tasks": {purpose: "free" for purpose in router.EMPLOYER_FACING_STRONG} | {"fit_assessment": "free"},
    "default_tier": "free",
}


@pytest.mark.parametrize("purpose", sorted(router.EMPLOYER_FACING_STRONG))
def test_employer_facing_purposes_resolve_strong_despite_policy_and_override(purpose):
    assert router.resolve_route(purpose, FREE_EVERYTHING_POLICY).tier == "strong"
    assert router.resolve_route(purpose, FREE_EVERYTHING_POLICY, tier_override="free").tier == "strong"
    assert router.resolve_route(purpose, FREE_EVERYTHING_POLICY, tier_override="cheap").tier == "strong"
    model, tier = router.resolve_model(purpose, FREE_EVERYTHING_POLICY, tier_override="free")
    assert (model, tier) == ("claude-sonnet-5", "strong")
    assert router.is_pinned_strong(purpose)


def test_the_pin_set_names_both_the_spec_and_this_codebase():
    assert {"resolve_ambiguity", "tailor_resume", "draft_answers"} <= router.EMPLOYER_FACING_STRONG
    assert {"resume_tailoring", "form_fill_mapping"} <= router.EMPLOYER_FACING_STRONG
    assert "fit_assessment" not in router.EMPLOYER_FACING_STRONG


def test_unpinned_purposes_still_follow_the_policy():
    route = router.resolve_route("fit_assessment", FREE_EVERYTHING_POLICY)
    assert (route.provider, route.tier) == ("ollama", "free")
    assert router.resolve_route("fit_assessment", FREE_EVERYTHING_POLICY, tier_override="strong").tier == "strong"


def test_call_model_on_a_pinned_purpose_uses_the_strong_provider_and_model(db_conn):
    fake_cli = MagicMock()
    fake_cli.name = "claude_cli"
    fake_cli.complete.return_value = router.harness_router.ProviderResult(text="ok")
    fake_ollama = MagicMock()
    fake_ollama.name = "ollama"
    router.call_model(db_conn, "p", purpose="resume_tailoring", routing_policy=FREE_EVERYTHING_POLICY, tier_override="free",
                      providers={"claude_cli": fake_cli, "ollama": fake_ollama})
    fake_ollama.complete.assert_not_called()
    assert fake_cli.complete.call_args.args[1] == "claude-sonnet-5"
    row = db_conn.execute("SELECT provider, model FROM headless_calls").fetchone()
    assert (row["provider"], row["model"]) == ("claude_cli", "claude-sonnet-5")


def test_real_policy_has_provider_qualified_tiers_and_a_free_tier():
    policy = router.load_routing_policy()
    assert policy["version"] == "v2"
    assert policy["tiers"]["free"]["provider"] == "ollama"
    assert policy["tiers"]["cheap"] == {"provider": "claude_cli", "model": "claude-haiku-4-5-20251001"}
    assert policy["tiers"]["strong"] == {"provider": "claude_cli", "model": "claude-sonnet-5"}
    assert policy["providers"]["ollama"]["base_url"].startswith("http://127.0.0.1")
    assert policy["providers"]["ollama"]["num_ctx"] >= 32768
    assert policy["providers"]["hosted_free"]["enabled"] is False
    # The user's decisions stand: tasks unchanged until the eval flips them.
    assert policy["tasks"] == {"fit_assessment": "cheap", "combined_extraction_and_fit_assessment": "strong"}


def test_real_policy_builds_enabled_providers_only_with_restricted_flags_on_the_cli():
    built = router.build_providers()
    assert set(built) == {"claude_cli", "ollama"}
    flags = built["claude_cli"].extra_flags
    assert flags[flags.index("--tools") + 1] == ""
    assert flags[flags.index("--setting-sources") + 1] == ""
    assert "--system-prompt" in flags
    assert "--restricted" in flags and "--strict-mcp-config" in flags
    assert built["ollama"].num_ctx == 32768 and built["ollama"].think is False


def test_call_model_with_the_real_policy_still_shells_out_with_restricted_flags(db_conn):
    completed = MagicMock(returncode=0, stdout=json.dumps({"result": "ok"}), stderr="")
    with patch("harness_core.router.subprocess.run", return_value=completed) as mock_run:
        router.call_model(db_conn, "prompt", purpose="fit_assessment")
    args = mock_run.call_args[0][0]
    assert "--restricted" in args and "--strict-mcp-config" in args and "claude-haiku-4-5-20251001" in args
    assert db_conn.execute("SELECT provider FROM headless_calls").fetchone()["provider"] == "claude_cli"


def test_provider_hash_for_tracks_the_effective_route():
    base = router.provider_hash_for("combined_extraction_and_fit_assessment", FREE_EVERYTHING_POLICY)
    escalated = router.provider_hash_for("combined_extraction_and_fit_assessment", FREE_EVERYTHING_POLICY, tier_override="strong")
    assert base != escalated
    assert escalated == router.provider_hash_for("resume_tailoring", FREE_EVERYTHING_POLICY)  # both strong/claude_cli/sonnet


def test_cache_key_includes_provider_hash_and_only_that_changes_it():
    base = cache.compute_cache_key("c", "f", "g", "t", "v", prompt_hash="p", routing_hash="r")
    assert cache.compute_cache_key("c", "f", "g", "t", "v", prompt_hash="p", routing_hash="r", provider_hash="") == base
    assert cache.compute_cache_key("c", "f", "g", "t", "v", prompt_hash="p", routing_hash="r", provider_hash="x") != base
