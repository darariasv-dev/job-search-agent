"""Thin wrapper around `claude -p` headless invocation, authenticated via the user's
existing Claude Code subscription login — no separate API key (docs/budget-policy.md).

Every call is logged to the accounting ledger before and after it runs. A failure —
including anything that looks like a rate-limit/quota exhaustion — is surfaced as
`HeadlessCallFailed` and is never retried automatically by this module; callers decide what
to do (docs/budget-policy.md says: stop for today, resume tomorrow).

Runs with `--restricted --strict-mcp-config`: this is a narrow, self-contained generation
call (all context is in the prompt) that should never need a tool, so these flags remove the
ones we don't want it reaching for anyway (Bash, WebFetch, code execution, other connectors).
`--permission-mode bypassPermissions` is NOT combined with `--restricted` — the CLI rejects
that combination outright (confirmed live, 2026-09-09: "bypassPermissions not supported in
restricted mode"); `--restricted` on its own does not appear to prompt for the remaining
tools in non-interactive `-p` mode.

`call_headless_web` is the one deliberate exception to `--restricted` (docs/security.md "Web
sourcing constraints"): real job sourcing needs WebSearch/WebFetch, which `--restricted`
specifically removes. It drops `--restricted` but stays scoped via `--tools WebSearch,WebFetch`
(the CLI's own `--restricted` help text notes it strips WebFetch "unless --tools names it") —
so this call still cannot reach Bash, the filesystem, or any other built-in/MCP tool.
`--permission-mode bypassPermissions` is safe here specifically because `--restricted` is
absent (the CLI only rejects that pair together). Both entry points share the same subprocess
mechanics, ledger logging, and error handling via `_invoke_cli`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sqlite3
from pathlib import Path
from typing import Optional

from harness_core.providers import HeadlessCallFailed  # noqa: F401 (re-exported below)

from app.accounting.ledger import record_call_finished, record_call_started

TRACE_DIR = Path("diagnostics")


def _tracing_enabled() -> bool:
    return os.environ.get("AGENT_TRACE_HEADLESS_CALLS") == "1"


def _write_trace(call_id: str, args: list[str], result: "subprocess.CompletedProcess[str]") -> None:
    """Opt-in, off by default (Section G0.1, 2026-09-12): persists the FULL raw request/
    response for one call, unlike _extract_usage which only keeps the `usage` sub-object.
    Exists to answer, with evidence rather than a guess, what the CLI's large
    cache_read_input_tokens figure actually represents. Gitignored like data/ -- a traced
    prompt carries real resume/facts content."""
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "call_id": call_id,
        "args": args,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    (TRACE_DIR / f"trace_{call_id}.json").write_text(json.dumps(payload, indent=2))

CLAUDE_BINARY = "claude"
TIMEOUT_SECONDS = 120

# Cheapest current model (per this environment's own model roster) — these are narrow,
# structured, single-purpose generation calls (fit assessment, resume tailoring), not
# open-ended reasoning, so the cheapest tier is the right default per the optimization
# order in docs/budget-policy.md. Override with AGENT_HEADLESS_MODEL if a task's real-world
# quality turns out to need escalating (docs/evaluation.md should record why, if so).
DEFAULT_MODEL = "claude-haiku-4-5-20251001"

# call_headless's single-shot, tool-free generation calls are calibrated for 120s. A web
# sourcing call plausibly runs several WebSearch queries and WebFetch page loads inside one
# CLI turn before returning -- no real timing data exists yet for this project (same
# "hasn't been observed from a real call" caveat _extract_result_text already carries), so
# this is a conservative starting bound, not a measured one. Revisit after the first live
# smoke test. Overridable via AGENT_WEB_SOURCING_TIMEOUT_SECONDS.
WEB_TIMEOUT_SECONDS = 300

_QUOTA_ERROR_MARKERS = (
    "rate limit",
    "usage limit",
    "quota",
    "try again later",
    "429",
    "overloaded",
)


# HeadlessCallFailed is imported above, not defined here: app.pipeline.router (the
# harness-routed call path, Section F 2026-09-12) raises harness_core.providers.
# HeadlessCallFailed on failure. This module used to define its OWN separate class
# with an identical shape -- every `except HeadlessCallFailed` site importing from
# HERE (app/workers/pipeline.py's central dispatcher included) would silently fail
# to catch a harness-routed call's real failure (a genuine rate-limit/quota
# exhaustion, the exact case docs/budget-policy.md cares about most), since Python
# catches by class identity, not by name. One class, used by both call paths,
# closes that gap for every existing and future caller.


def _looks_like_quota_error(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _QUOTA_ERROR_MARKERS)


def _extract_result_text(stdout: str) -> str:
    """`--output-format json` wraps the answer in an envelope. Parse defensively (the CLI
    doesn't publish a formal schema for this shape — `claude -p --help` documents only that
    `--output-format json` returns "a single result", not its fields) and don't assume a
    specific key beyond the documented `result` field; fall back to raw stdout if the envelope
    shape doesn't match."""
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout
    if isinstance(envelope, dict) and "result" in envelope:
        return envelope["result"]
    return stdout


def _extract_usage(stdout: str) -> dict:
    """Parses the CLI's own provider-reported usage from the envelope, when present --
    confirmed live 2026-09-09/2026-09-10 to carry a `usage` object with `input_tokens`/
    `output_tokens`/`cache_read_input_tokens`/`cache_creation_input_tokens`, plus top-level
    `total_cost_usd` and `duration_api_ms`. `measured` is True only when the envelope's own
    `usage` object was found — a call reporting `input_tokens: 0` is still measured, not
    estimated. Callers must fall back to the chars/4 estimate (app/accounting/ledger.py) only
    when `measured` is False, and must never sum measured and estimated figures together.

    `thinking_tokens` (from `usage.output_tokens_details.thinking_tokens`) is parsed
    separately, per a real traced call (2026-09-12) that showed 2,496 of one call's 5,351 `output_tokens` were extended-thinking
    tokens, not the structured answer -- this must never be folded back into `output_tokens`.

    See docs/architecture.md's "Headless call usage accounting" for what the SAME trace
    established about `cache_read_input_tokens` vs `cache_creation_input_tokens` vs
    `input_tokens` -- summarized: this project's `cache_read_input_tokens` figure (consistently
    ~31k across every traced/logged call regardless of prompt content) is the CLI's own fixed
    `--restricted`-mode system-prompt/tool-schema overhead, held in Anthropic's 1-hour
    ephemeral cache and shared across ANY `claude -p` invocation within that rolling window --
    not this project's prompt content. `cache_creation_input_tokens` varies with prompt length
    and IS this call's own prompt being freshly cached. `input_tokens` is a small remainder
    neither bucket claims. The fair "what did WE cost this call" figure is
    `input_tokens + cache_creation_input_tokens`, reported alongside (never merged with)
    `cache_read_input_tokens`."""
    empty = {
        "measured": False, "input_tokens": None, "output_tokens": None,
        "cache_creation_input_tokens": None, "cache_read_input_tokens": None,
        "total_cost_usd": None, "duration_api_ms": None, "thinking_tokens": None,
    }
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        return empty
    if not isinstance(envelope, dict):
        return empty
    usage = envelope.get("usage")
    if not isinstance(usage, dict):
        return {**empty, "total_cost_usd": envelope.get("total_cost_usd"), "duration_api_ms": envelope.get("duration_api_ms")}
    output_tokens_details = usage.get("output_tokens_details")
    thinking_tokens = output_tokens_details.get("thinking_tokens") if isinstance(output_tokens_details, dict) else None
    return {
        "measured": True,
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        "total_cost_usd": envelope.get("total_cost_usd"),
        "duration_api_ms": envelope.get("duration_api_ms"),
        "thinking_tokens": thinking_tokens,
    }


def _extract_error_text(stderr: str, stdout: str, limit: int = 1500) -> str:
    """On a non-zero exit, prefer the JSON envelope's `result` field (the actual API-side
    error message) over a raw slice of stdout/stderr -- mirrors _extract_result_text's
    success-path parsing so failures get the same treatment. Live-confirmed 2026-09-10: a
    failed call's envelope puts a large `usage` accounting block BEFORE `result`, so blindly
    slicing raw stdout to a few hundred characters discarded the one field that explained the
    failure. Falls back to raw stderr/stdout when stdout isn't a JSON envelope or has no
    `result` (e.g. the CLI itself failed to start, never reaching the API)."""
    if stdout:
        try:
            envelope = json.loads(stdout)
        except json.JSONDecodeError:
            envelope = None
        if isinstance(envelope, dict) and isinstance(envelope.get("result"), str) and envelope["result"]:
            return envelope["result"].strip()[:limit]
    return (stderr or stdout or "").strip()[:limit]


def _invoke_cli(
    conn: sqlite3.Connection,
    prompt: str,
    purpose: str,
    task_id: Optional[str],
    extra_flags: list[str],
    json_schema: Optional[dict],
    timeout_seconds: int,
    max_budget_usd: Optional[float] = None,
    model: Optional[str] = None,
) -> str:
    """Shared mechanics for every headless call: subprocess invocation, ledger logging,
    timeout/quota/envelope handling. `call_headless` and `call_headless_web` differ only in
    which flags they pass -- this keeps app/tools/claude_headless.py the one place that shells
    out to `claude -p` (docs/architecture.md), even with two entry points.

    `max_budget_usd`, when given, is passed as the CLI's own `--max-budget-usd` -- the closest
    real lever this CLI version exposes for bounding a call's cost; there is no `--max-tokens`
    / output-length flag (checked live against `claude -p --help`, CLI 2.1.269, 2026-09-12).

    `model`, when given, overrides both AGENT_HEADLESS_MODEL and DEFAULT_MODEL -- Section D
    (2026-09-12): app.pipeline.router.call_model is the one caller that ever passes this
    explicitly (per-call, policy-resolved tier), so routing never depends on a process-wide
    env var. Every other existing caller keeps the exact same env-var/default behavior."""
    model = model or os.environ.get("AGENT_HEADLESS_MODEL", DEFAULT_MODEL)
    call_id = record_call_started(conn, task_id, purpose, model=model, prompt_chars=len(prompt))

    args = [CLAUDE_BINARY, "-p", *extra_flags, "--model", model, "--output-format", "json"]
    if json_schema is not None:
        args += ["--json-schema", json.dumps(json_schema)]
    if max_budget_usd is not None:
        args += ["--max-budget-usd", str(max_budget_usd)]
    args.append(prompt)

    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        record_call_finished(conn, call_id, success=False, error="timeout")
        raise HeadlessCallFailed("headless call timed out") from exc
    except FileNotFoundError as exc:
        record_call_finished(conn, call_id, success=False, error="claude binary not found")
        raise HeadlessCallFailed("claude binary not found on PATH") from exc

    if _tracing_enabled():
        _write_trace(call_id, args, result)

    if result.returncode != 0:
        error_text = _extract_error_text(result.stderr, result.stdout)
        quota_like = _looks_like_quota_error(error_text)
        usage = _extract_usage(result.stdout)
        record_call_finished(
            conn, call_id, success=False, error=error_text, response_chars=len(result.stdout or ""), usage=usage
        )
        raise HeadlessCallFailed(error_text or "headless call failed", likely_quota_exhausted=quota_like)

    usage = _extract_usage(result.stdout)
    result_text = _extract_result_text(result.stdout)
    record_call_finished(conn, call_id, success=True, response_chars=len(result_text), usage=usage)
    return result_text


def call_headless(
    conn: sqlite3.Connection,
    prompt: str,
    purpose: str,
    task_id: Optional[str] = None,
    json_schema: Optional[dict] = None,
    timeout_seconds: Optional[int] = None,
    max_budget_usd: Optional[float] = None,
    model: Optional[str] = None,
) -> str:
    """Runs `claude -p <prompt>` restricted to no tools and returns the extracted result
    text. Raises HeadlessCallFailed on any failure; callers must not retry automatically.
    `timeout_seconds` overrides the default TIMEOUT_SECONDS (mirrors call_headless_web's
    existing override pattern) -- added for Section G3.1's per-call timeout policy.
    `max_budget_usd`, when given, passes `--max-budget-usd` through to the CLI. `model`, when
    given, overrides the env-var/default resolution -- see _invoke_cli's docstring."""
    return _invoke_cli(
        conn,
        prompt,
        purpose,
        task_id,
        extra_flags=["--restricted", "--strict-mcp-config"],
        json_schema=json_schema,
        timeout_seconds=timeout_seconds or TIMEOUT_SECONDS,
        max_budget_usd=max_budget_usd,
        model=model,
    )


def call_headless_web(
    conn: sqlite3.Connection,
    prompt: str,
    purpose: str,
    task_id: Optional[str] = None,
    json_schema: Optional[dict] = None,
    timeout_seconds: Optional[int] = None,
) -> str:
    """Runs `claude -p <prompt>` scoped to exactly WebSearch/WebFetch (see module docstring)
    and returns the extracted result text. Raises HeadlessCallFailed on any failure; callers
    must not retry automatically."""
    timeout = timeout_seconds or int(
        os.environ.get("AGENT_WEB_SOURCING_TIMEOUT_SECONDS", str(WEB_TIMEOUT_SECONDS))
    )
    return _invoke_cli(
        conn,
        prompt,
        purpose,
        task_id,
        extra_flags=[
            "--tools",
            "WebSearch,WebFetch",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--permission-mode",
            "bypassPermissions",
        ],
        json_schema=json_schema,
        timeout_seconds=timeout,
    )
