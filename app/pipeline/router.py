"""Single model-calling entry point (Section D, 2026-09-12): every model-touching stage in
this project goes through `call_model`, never a raw subprocess call. Resolves which model
tier a named task ("purpose", the same string recorded in the ledger and used as the
routing-policy lookup key) should use from policy/model_routing.v1.yaml.

Section F (2026-09-12): migrated onto harness_core.router -- the actual provider/ledger
mechanics live there, generalized. This module is the project-specific wrapper: it loads
THIS project's policy/model_routing.v1.yaml automatically (harness_core.router.call_model
itself takes a routing_policy dict explicitly, with no opinion about where it comes from) and
passes this project's own lean + safety flags (`_RESTRICTED_FLAGS`: no tools, a minimal
system prompt, no settings/CLAUDE.md/MCP, `--restricted`) to the `claude` CLI provider
explicitly.

Router extension: the policy's `providers:` block adds a
free/local tier (a loopback-only Ollama server; an optional, default-disabled hosted
OpenAI-compatible endpoint whose key comes from `.env` and is never logged). Two project
rules live HERE, in code, not in the policy file:

1. `EMPLOYER_FACING_STRONG` -- purposes that produce or shape text an employer reads are
   pinned to the strong tier; no `tasks:` mapping, `default_tier`, eval `tier_override` or
   future policy edit can move them. The spec's names (`resolve_ambiguity`, `tailor_resume`,
   `draft_answers`) are reserved here even though no code emits them yet; the codebase's
   real employer-facing purposes are `resume_tailoring` (app/workers/tailoring.py) and
   `form_fill_mapping` (app/workers/form_filler.py) -- both fully migrated onto this router
   (user-approved, closing the "Release 3 bridge" gap this docstring used to disclose as
   open); neither calls app.tools.claude_headless.call_headless directly anymore.
2. `provider_hash_for` -- feeds app.pipeline.cache's `provider_hash` key field with the
   EFFECTIVE provider+model for a purpose (including a runtime escalation override), so a
   cached assessment is never reused across backends.

Deliberate, disclosed tradeoff (unchanged): app.tools.claude_headless.call_headless's opt-in
AGENT_TRACE_HEADLESS_CALLS tracing does NOT carry over to this path.

Migrated onto this: app.workers.fit.llm_assess_fit / llm_extract_and_assess_fit,
app.pipeline.stages.assess_live, app.workers.tailoring.llm_tailor_resume /
app.workers.form_filler.llm_map_form_fields, and (2026-12-20) the last two call_headless
callers: app.workers.profile_builder and scripts/build_title_eval_set.py.
The only still-separate call path is app.tools.claude_headless.call_headless_web (real
WebSearch/WebFetch tool access this router's fixed --restricted flags don't allow)."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from harness_core import router as harness_router
from harness_core.policy import load_yaml_policy

DEFAULT_ROUTING_POLICY_PATH = Path("policy/model_routing.v1.yaml")

# Lean flags for a narrow, self-contained generation call: no tools, a one-line system
# prompt, no settings/CLAUDE.md/MCP/skills, plus `--restricted` as defense in depth.
# `--restricted --strict-mcp-config` alone still shipped Claude Code's default system prompt,
# file-tool schemas and CLAUDE.md on every call: measured 2026-09-23 at ~14,300 input tokens
# of overhead for a one-line prompt vs 422 with this set (the routing_eval ledger averaged
# ~20k tokens/call against ~3k of actual prompt). The lean set is harness_core's own
# LEAN_CLI_FLAGS (>=0.3.0).
_RESTRICTED_FLAGS = [*harness_router.LEAN_CLI_FLAGS, "--restricted"]

STRONG_TIER = "strong"

# Hard-pinned in code -- see module docstring, rule 1. Frozen: adding a name here is a code
# change with a test, never a policy edit.
EMPLOYER_FACING_STRONG = frozenset({
    "resolve_ambiguity", "tailor_resume", "draft_answers",   # the spec's names, reserved
    "resume_tailoring", "form_fill_mapping",                 # this codebase's real purposes
})
PINNED_TIERS = {purpose: STRONG_TIER for purpose in EMPLOYER_FACING_STRONG}

_FALLBACK_MODEL = harness_router._FALLBACK_MODEL
_FALLBACK_TIER = harness_router._FALLBACK_TIER

HeadlessCallFailed = harness_router.HeadlessCallFailed
ProviderConfigError = harness_router.ProviderConfigError
Route = harness_router.Route


def load_routing_policy(path: Path = DEFAULT_ROUTING_POLICY_PATH) -> dict:
    return load_yaml_policy(path)[0]


def routing_policy_hash(path: Path = DEFAULT_ROUTING_POLICY_PATH) -> str:
    """Feeds app.pipeline.cache's reserved routing_hash cache-key field."""
    return load_yaml_policy(path)[1]


def build_providers(routing_policy: Optional[dict] = None) -> dict:
    """Every enabled provider in the policy, with this project's restricted flags applied to
    the `claude` CLI provider only (they are CLI arguments; other backends have no such
    flags)."""
    policy = routing_policy if routing_policy is not None else load_routing_policy()
    return harness_router.build_providers(policy, extra_flags=_RESTRICTED_FLAGS)


def resolve_route(purpose: str, routing_policy: Optional[dict] = None, tier_override: Optional[str] = None) -> Route:
    """(provider, model, tier) for a purpose under this project's policy AND its in-code
    pins. `routing_policy` defaults to policy/model_routing.v1.yaml when omitted."""
    policy = routing_policy if routing_policy is not None else load_routing_policy()
    return harness_router.resolve_route(purpose, policy, tier_override=tier_override, pinned_tiers=PINNED_TIERS)


def resolve_model(purpose: str, routing_policy: Optional[dict] = None, tier_override: Optional[str] = None) -> tuple[str, str]:
    """Returns (model_id, tier_name). See harness_core.router.resolve_route for the fallback
    behavior when the policy or purpose isn't found."""
    route = resolve_route(purpose, routing_policy, tier_override=tier_override)
    return route.model, route.tier


def provider_hash_for(purpose: str, routing_policy: Optional[dict] = None, tier_override: Optional[str] = None) -> str:
    """sha256("provider:model") of the EFFECTIVE route for `purpose` -- module docstring rule 2."""
    return resolve_route(purpose, routing_policy, tier_override=tier_override).provider_hash


def is_pinned_strong(purpose: str) -> bool:
    return purpose in EMPLOYER_FACING_STRONG


def call_model(
    conn: sqlite3.Connection,
    prompt: str,
    purpose: str,
    task_id: Optional[str] = None,
    json_schema: Optional[dict] = None,
    timeout_seconds: Optional[int] = None,
    routing_policy: Optional[dict] = None,
    tier_override: Optional[str] = None,
    providers: Optional[dict] = None,
    cache_conn: Optional[sqlite3.Connection] = None,
) -> str:
    """The one entry point every model-touching pipeline stage goes through. `purpose` is
    both the ledger's `purpose` column value AND the routing-policy task-lookup key -- one
    string names both, so a usage report and policy/model_routing.v1.yaml always agree on
    what a given row was for. `routing_policy` defaults to this project's own
    policy/model_routing.v1.yaml when omitted; `providers` defaults to that policy's enabled
    providers (built per call -- cheap, and it means a policy edit takes effect immediately).
    `cache_conn` (app.pipeline.cache.get_connection()) makes an identical call cost nothing;
    never pass it for a call whose answer holds personal data -- that stays in data/agent.db."""
    policy = routing_policy if routing_policy is not None else load_routing_policy()
    provider_map = providers if providers is not None else build_providers(policy)
    return harness_router.call_model(
        conn, prompt, purpose, policy, task_id=task_id, json_schema=json_schema,
        timeout_seconds=timeout_seconds, tier_override=tier_override,
        extra_flags=_RESTRICTED_FLAGS, providers=provider_map, pinned_tiers=PINNED_TIERS,
        cache_conn=cache_conn,
    )
