"""app/accounting/ledger.py's usage_summary -- the relative call-size accounting added for
economy mode (2026-09-10), extended to separate measured provider-reported usage from the
chars/4 estimate fallback. Never a dollar/quota figure."""
from app.accounting import ledger


def _record(conn, purpose, success=True, prompt_chars=100, response_chars=40, usage=None):
    call_id = ledger.record_call_started(conn, None, purpose, model="claude-haiku-4-5-20251001", prompt_chars=prompt_chars)
    ledger.record_call_finished(conn, call_id, success=success, response_chars=response_chars, usage=usage)


def test_usage_summary_groups_by_purpose_and_sums_sizes(db_conn):
    _record(db_conn, "fit_assessment", prompt_chars=1000, response_chars=200)
    _record(db_conn, "fit_assessment", prompt_chars=800, response_chars=150)
    _record(db_conn, "resume_tailoring", prompt_chars=2000, response_chars=600)

    summary = {row["purpose"]: row for row in ledger.usage_summary(db_conn)}

    assert summary["fit_assessment"]["call_count"] == 2
    assert summary["fit_assessment"]["total_prompt_chars"] == 1800
    assert summary["fit_assessment"]["total_response_chars"] == 350
    assert summary["fit_assessment"]["est_prompt_tokens"] == 1800 // 4
    assert summary["resume_tailoring"]["call_count"] == 1


def test_usage_summary_tracks_success_and_failure_counts(db_conn):
    _record(db_conn, "fit_assessment", success=True)
    _record(db_conn, "fit_assessment", success=False)

    row = ledger.usage_summary(db_conn)[0]
    assert row["success_count"] == 1
    assert row["failure_count"] == 1


def test_usage_summary_empty_ledger_returns_empty_list(db_conn):
    assert ledger.usage_summary(db_conn) == []


def test_usage_summary_since_days_filters_out_old_calls(db_conn):
    call_id = ledger.record_call_started(db_conn, None, "fit_assessment", model="x", prompt_chars=100)
    ledger.record_call_finished(db_conn, call_id, success=True, response_chars=10)
    db_conn.execute("UPDATE headless_calls SET started_at = datetime('now', '-30 days')")
    db_conn.commit()

    assert ledger.usage_summary(db_conn, since_days=7) == []
    assert len(ledger.usage_summary(db_conn)) == 1


def test_usage_summary_separates_measured_from_estimated_tokens(db_conn):
    """The core of the 2026-09-10 correction: a measured sum must never blend with the
    chars/4 estimate, and must only cover rows that actually carried provider usage data."""
    _record(
        db_conn, "fit_assessment", prompt_chars=1000, response_chars=200,
        usage={"measured": True, "input_tokens": 250, "output_tokens": 50, "cache_read_input_tokens": 900,
               "cache_creation_input_tokens": 0, "total_cost_usd": 0.02, "duration_api_ms": 800},
    )
    _record(db_conn, "fit_assessment", prompt_chars=1000, response_chars=200, usage=None)  # estimated-only row

    row = ledger.usage_summary(db_conn)[0]
    assert row["call_count"] == 2
    assert row["measured_call_count"] == 1  # only one of the two rows carried real usage
    assert row["measured_input_tokens"] == 250
    assert row["measured_output_tokens"] == 50
    assert row["measured_cache_read_tokens"] == 900
    assert row["total_cost_usd"] == 0.02
    # The chars/4 estimate still covers BOTH rows' raw text volume -- it's a distinct signal,
    # not restricted to only the unmeasured rows.
    assert row["est_prompt_tokens"] == 2000 // 4


def test_usage_summary_all_estimated_reports_zero_measured_tokens(db_conn):
    _record(db_conn, "fit_assessment", usage=None)
    row = ledger.usage_summary(db_conn)[0]
    assert row["measured_call_count"] == 0
    assert row["measured_input_tokens"] == 0
    assert row["total_cost_usd"] is None  # never fabricated as 0 when nothing was ever measured


def test_usage_summary_reports_thinking_tokens_separately_from_output(db_conn):
    """Section G0.1 (2026-09-12): a real traced call showed output_tokens_details.
    thinking_tokens is a real, separate figure (reasoning tokens) already counted INSIDE
    output_tokens by the provider -- it must be visible on its own, and must never be
    subtracted from or double-counted against the output total."""
    _record(
        db_conn, "combined_extraction_and_fit_assessment", prompt_chars=1000, response_chars=500,
        usage={
            "measured": True, "input_tokens": 19, "output_tokens": 5351,
            "cache_read_input_tokens": 30962, "cache_creation_input_tokens": 10683,
            "total_cost_usd": 0.055, "duration_api_ms": 41593, "thinking_tokens": 2496,
        },
    )
    row = ledger.usage_summary(db_conn)[0]
    assert row["measured_thinking_tokens"] == 2496
    assert row["measured_output_tokens"] == 5351  # unchanged -- thinking is a subset, not subtracted


def test_usage_summary_thinking_tokens_defaults_to_zero_when_absent(db_conn):
    _record(
        db_conn, "fit_assessment", usage={"measured": True, "input_tokens": 10, "output_tokens": 20},
    )
    row = ledger.usage_summary(db_conn)[0]
    assert row["measured_thinking_tokens"] == 0
