"""Headless-call ledger. Per docs/budget-policy.md: a call count and outcome log, never a
dollar or quota-percentage figure, because no programmatic quota check exists on a
subscription plan.

Since 2026-09-10 the ledger records THREE separate, never-summed-together kinds of usage
signal per call, none of them presented as an actual token total:

1. **Raw text volume** (`prompt_chars`/`response_chars`) — always available (it's just
   `len()` of what was sent/returned), a rough proxy for size, never called "tokens."
2. **Measured, provider-reported usage** (`input_tokens`/`output_tokens`/
   `cache_read_input_tokens`/`cache_creation_input_tokens`/`total_cost_usd`/
   `duration_api_ms`) — parsed from the `claude -p --output-format json` envelope's own
   `usage` object when present (app/tools/claude_headless._extract_usage). This is the CLI's
   own accounting, not a derived estimate.
3. **A chars/4 estimate** (`est_prompt_tokens`/`est_response_tokens` in `usage_summary`) — used
   ONLY as a fallback signal for calls where measured usage wasn't available (an older row
   predating this migration, or a stdout that wasn't a parseable JSON envelope). Always
   labeled "estimated," never merged into the measured totals.

`usage_source` on each row is 'measured' or 'estimated' — `usage_summary` sums measured and
estimated token figures into separate fields so a per-purpose report never silently blends
real provider numbers with a rough guess.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from app.tasks.models import new_id, now_iso

CHARS_PER_TOKEN_ESTIMATE = 4

USAGE_SOURCE_MEASURED = "measured"
USAGE_SOURCE_ESTIMATED = "estimated"


def record_call_started(
    conn: sqlite3.Connection,
    task_id: Optional[str],
    purpose: str,
    model: Optional[str] = None,
    prompt_chars: Optional[int] = None,
) -> str:
    call_id = new_id()
    conn.execute(
        "INSERT INTO headless_calls (id, task_id, purpose, started_at, model, prompt_chars) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (call_id, task_id, purpose, now_iso(), model, prompt_chars),
    )
    conn.commit()
    return call_id


def record_call_finished(
    conn: sqlite3.Connection,
    call_id: str,
    success: bool,
    error: Optional[str] = None,
    response_chars: Optional[int] = None,
    usage: Optional[dict] = None,
) -> None:
    """`usage`, when given, is the dict shape returned by
    app/tools/claude_headless._extract_usage: {"measured": bool, "input_tokens", "output_tokens",
    "cache_creation_input_tokens", "cache_read_input_tokens", "total_cost_usd",
    "duration_api_ms", "thinking_tokens"}. When `usage["measured"]` is False (or `usage` is
    omitted entirely, e.g. by a caller/test that predates this), `usage_source` is recorded as
    'estimated' and every provider-reported column stays NULL -- callers fall back to the
    chars/4 estimate in usage_summary for that row.

    `thinking_tokens` (added 2026-09-12, migration 0015) is a SUBSET already counted inside
    `output_tokens` by the provider -- it is stored for separate reporting only, never
    subtracted from or added to `output_tokens`."""
    usage = usage or {}
    measured = bool(usage.get("measured"))
    conn.execute(
        """
        UPDATE headless_calls SET
            success = ?, error = ?, finished_at = ?, response_chars = ?,
            input_tokens = ?, output_tokens = ?, cache_creation_input_tokens = ?,
            cache_read_input_tokens = ?, total_cost_usd = ?, duration_api_ms = ?,
            usage_source = ?, thinking_tokens = ?
        WHERE id = ?
        """,
        (
            int(success), error, now_iso(), response_chars,
            usage.get("input_tokens"), usage.get("output_tokens"),
            usage.get("cache_creation_input_tokens"), usage.get("cache_read_input_tokens"),
            usage.get("total_cost_usd"), usage.get("duration_api_ms"),
            USAGE_SOURCE_MEASURED if measured else USAGE_SOURCE_ESTIMATED,
            usage.get("thinking_tokens"),
            call_id,
        ),
    )
    conn.commit()


def calls_today_count(conn: sqlite3.Connection) -> int:
    """Best-effort visibility only — not an admission-control check. See budget-policy.md."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM headless_calls WHERE date(started_at) = date('now')"
    ).fetchone()
    return row["c"]


def usage_summary(conn: sqlite3.Connection, since_days: Optional[int] = None) -> list[dict]:
    """Per-purpose usage summary, grouped by `purpose`. Each row separates:
    - call/success/failure counts,
    - raw text volume (`total_prompt_chars`/`total_response_chars`, always available),
    - MEASURED provider-reported tokens (`measured_input_tokens`/`measured_output_tokens`/
      `measured_cache_read_tokens`/`measured_cache_creation_tokens`/`measured_thinking_tokens`,
      summed only over rows where `usage_source = 'measured'`, plus `measured_call_count` so
      the reader can see how much of the row's total call_count that measured sum actually
      covers). `measured_thinking_tokens` is a SUBSET already included in
      `measured_output_tokens` -- report both, never subtract one from the other.
    - `total_cost_usd` summed over measured rows (a model-priced estimate the CLI itself
      reports -- informational only, never an actual charge on a subscription plan), and
    - a chars/4 ESTIMATE (`est_prompt_tokens`/`est_response_tokens`, computed over ALL rows'
      raw char counts) kept separate specifically so it's never mistaken for the measured sum.
    `since_days` restricts to calls started in the last N days; omit for an all-time summary.
    Never returns a dollar figure framed as an actual charge, or a percentage of any quota."""
    where = ""
    params: tuple = ()
    if since_days is not None:
        where = "WHERE started_at >= datetime('now', ?)"
        params = (f"-{since_days} days",)
    rows = conn.execute(
        f"""
        SELECT
            purpose,
            COUNT(*) AS call_count,
            SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS success_count,
            SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failure_count,
            COALESCE(SUM(prompt_chars), 0) AS total_prompt_chars,
            COALESCE(SUM(response_chars), 0) AS total_response_chars,
            SUM(CASE WHEN usage_source = 'measured' THEN 1 ELSE 0 END) AS measured_call_count,
            COALESCE(SUM(CASE WHEN usage_source = 'measured' THEN input_tokens END), 0) AS measured_input_tokens,
            COALESCE(SUM(CASE WHEN usage_source = 'measured' THEN output_tokens END), 0) AS measured_output_tokens,
            COALESCE(SUM(CASE WHEN usage_source = 'measured' THEN cache_read_input_tokens END), 0) AS measured_cache_read_tokens,
            COALESCE(SUM(CASE WHEN usage_source = 'measured' THEN cache_creation_input_tokens END), 0) AS measured_cache_creation_tokens,
            COALESCE(SUM(CASE WHEN usage_source = 'measured' THEN thinking_tokens END), 0) AS measured_thinking_tokens,
            SUM(CASE WHEN usage_source = 'measured' THEN total_cost_usd END) AS total_cost_usd
        FROM headless_calls
        {where}
        GROUP BY purpose
        ORDER BY call_count DESC
        """,
        params,
    ).fetchall()
    summary = []
    for row in rows:
        d = dict(row)
        d["est_prompt_tokens"] = d["total_prompt_chars"] // CHARS_PER_TOKEN_ESTIMATE
        d["est_response_tokens"] = d["total_response_chars"] // CHARS_PER_TOKEN_ESTIMATE
        summary.append(d)
    return summary
