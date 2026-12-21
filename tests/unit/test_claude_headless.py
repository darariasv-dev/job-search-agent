"""All subprocess calls are mocked here — this test file must never shell out to a real
`claude` process. That's the whole point: prove the wrapper's contract offline."""
import json
import subprocess
from unittest.mock import patch

import pytest

from app.tools.claude_headless import HeadlessCallFailed, _extract_usage, call_headless, call_headless_web


def test_extract_usage_measured_when_envelope_has_usage_object():
    envelope = json.dumps({"usage": {"input_tokens": 10, "output_tokens": 2}, "total_cost_usd": 0.01})
    usage = _extract_usage(envelope)
    assert usage["measured"] is True
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] == 2
    assert usage["total_cost_usd"] == 0.01


def test_extract_usage_not_measured_when_no_usage_key():
    usage = _extract_usage('{"result": "ok"}')
    assert usage["measured"] is False
    assert usage["input_tokens"] is None


def test_extract_usage_not_measured_when_not_valid_json():
    usage = _extract_usage("plain text, not an envelope at all")
    assert usage["measured"] is False


def test_extract_usage_zero_input_tokens_still_counts_as_measured():
    """A call genuinely reporting 0 tokens is real provider data, not an absence of data."""
    usage = _extract_usage(json.dumps({"usage": {"input_tokens": 0, "output_tokens": 0}}))
    assert usage["measured"] is True
    assert usage["input_tokens"] == 0


def test_extract_usage_parses_thinking_tokens_when_present():
    """Real envelope shape confirmed live 2026-09-12 (diagnostics trace): thinking tokens are
    nested under usage.output_tokens_details.thinking_tokens, a subset already counted inside
    output_tokens -- must be surfaced separately, never subtracted from output_tokens."""
    envelope = json.dumps({
        "usage": {"input_tokens": 19, "output_tokens": 5351, "output_tokens_details": {"thinking_tokens": 2496}}
    })
    usage = _extract_usage(envelope)
    assert usage["thinking_tokens"] == 2496
    assert usage["output_tokens"] == 5351


def test_extract_usage_thinking_tokens_none_when_details_absent():
    usage = _extract_usage(json.dumps({"usage": {"input_tokens": 10, "output_tokens": 20}}))
    assert usage["thinking_tokens"] is None


def make_completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_successful_call_records_ledger_and_returns_result(db_conn):
    envelope = '{"result": "the answer", "total_cost_usd": 0}'
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, envelope)):
        result = call_headless(db_conn, "prompt", purpose="test")
    assert result == "the answer"
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["success"] == 1
    assert row["purpose"] == "test"


def test_successful_call_records_model_and_char_counts(db_conn):
    envelope = '{"result": "the answer", "total_cost_usd": 0}'
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, envelope)):
        call_headless(db_conn, "a six word prompt here", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["model"] == "claude-haiku-4-5-20251001"
    assert row["prompt_chars"] == len("a six word prompt here")
    assert row["response_chars"] == len("the answer")  # extracted result text, not raw envelope


def test_failed_call_still_records_response_chars(db_conn):
    with patch(
        "app.tools.claude_headless.subprocess.run",
        return_value=make_completed(1, "", "something broke"),
    ):
        with pytest.raises(HeadlessCallFailed):
            call_headless(db_conn, "prompt", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["response_chars"] == 0  # empty stdout on this failure path


def test_successful_call_records_measured_provider_usage_when_envelope_has_it(db_conn):
    envelope = json.dumps(
        {
            "result": "the answer",
            "total_cost_usd": 0,
            "duration_api_ms": 1200,
            "usage": {"input_tokens": 340, "output_tokens": 55, "cache_read_input_tokens": 900},
        }
    )
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, envelope)):
        call_headless(db_conn, "prompt", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["usage_source"] == "measured"
    assert row["input_tokens"] == 340
    assert row["output_tokens"] == 55
    assert row["cache_read_input_tokens"] == 900
    assert row["duration_api_ms"] == 1200


def test_call_without_usage_object_recorded_as_estimated_not_measured(db_conn):
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, '{"result": "the answer"}')):
        call_headless(db_conn, "prompt", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["usage_source"] == "estimated"
    assert row["input_tokens"] is None  # never fabricated from the char count


def test_failed_call_still_captures_measured_usage_from_envelope(db_conn):
    """Live-confirmed 2026-09-10: a failed call's envelope still carries a real usage block."""
    envelope = json.dumps(
        {
            "is_error": True, "result": "API Error: 400 bad request", "total_cost_usd": 0,
            "usage": {"input_tokens": 500, "output_tokens": 0, "cache_read_input_tokens": 1200},
        }
    )
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(1, envelope, "")):
        with pytest.raises(HeadlessCallFailed):
            call_headless(db_conn, "prompt", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["usage_source"] == "measured"
    assert row["input_tokens"] == 500


def test_model_overridable_by_env_and_recorded(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_HEADLESS_MODEL", "claude-opus-5")
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, '{"result": "ok"}')):
        call_headless(db_conn, "prompt", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["model"] == "claude-opus-5"


def test_nonzero_exit_raises_and_records_failure(db_conn):
    with patch(
        "app.tools.claude_headless.subprocess.run",
        return_value=make_completed(1, "", "something broke"),
    ):
        with pytest.raises(HeadlessCallFailed):
            call_headless(db_conn, "prompt", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert row["success"] == 0
    assert "something broke" in row["error"]


def test_rate_limit_error_flagged_as_quota_exhausted(db_conn):
    with patch(
        "app.tools.claude_headless.subprocess.run",
        return_value=make_completed(1, "", "Error: rate limit exceeded, try again later"),
    ):
        with pytest.raises(HeadlessCallFailed) as exc_info:
            call_headless(db_conn, "prompt", purpose="test")
    assert exc_info.value.likely_quota_exhausted is True


def test_generic_failure_not_flagged_as_quota_exhausted(db_conn):
    with patch(
        "app.tools.claude_headless.subprocess.run",
        return_value=make_completed(1, "", "invalid prompt argument"),
    ):
        with pytest.raises(HeadlessCallFailed) as exc_info:
            call_headless(db_conn, "prompt", purpose="test")
    assert exc_info.value.likely_quota_exhausted is False


def test_timeout_raises_headless_call_failed(db_conn):
    with patch(
        "app.tools.claude_headless.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="claude", timeout=120),
    ):
        with pytest.raises(HeadlessCallFailed):
            call_headless(db_conn, "prompt", purpose="test")


def test_non_json_envelope_falls_back_to_raw_stdout(db_conn):
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, "plain text answer")):
        result = call_headless(db_conn, "prompt", purpose="test")
    assert result == "plain text answer"


def test_json_schema_passed_as_cli_argument(db_conn):
    captured_args = {}

    def fake_run(args, **kwargs):
        captured_args["args"] = args
        return make_completed(0, '{"result": "{}"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless(db_conn, "prompt", purpose="test", json_schema={"type": "object"})
    assert "--json-schema" in captured_args["args"]
    assert "--restricted" in captured_args["args"]
    assert "--strict-mcp-config" in captured_args["args"]


def test_call_headless_web_omits_restricted_but_scopes_tools(db_conn):
    captured_args = {}

    def fake_run(args, **kwargs):
        captured_args["args"] = args
        return make_completed(0, '{"result": "[]"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless_web(db_conn, "prompt", purpose="job_sourcing_search")
    args = captured_args["args"]
    assert "--restricted" not in args
    assert "--tools" in args
    assert args[args.index("--tools") + 1] == "WebSearch,WebFetch"
    assert "--strict-mcp-config" in args


def test_call_headless_web_uses_permission_mode_bypass_since_not_restricted(db_conn):
    captured_args = {}

    def fake_run(args, **kwargs):
        captured_args["args"] = args
        return make_completed(0, '{"result": "[]"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless_web(db_conn, "prompt", purpose="job_sourcing_search")
    args = captured_args["args"]
    assert "--permission-mode" in args
    assert args[args.index("--permission-mode") + 1] == "bypassPermissions"


def test_call_headless_web_default_timeout_is_longer_than_call_headless(db_conn, monkeypatch):
    monkeypatch.delenv("AGENT_WEB_SOURCING_TIMEOUT_SECONDS", raising=False)
    captured_kwargs = {}

    def fake_run(args, **kwargs):
        captured_kwargs.update(kwargs)
        return make_completed(0, '{"result": "[]"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless_web(db_conn, "prompt", purpose="job_sourcing_search")
    assert captured_kwargs["timeout"] == 300


def test_call_headless_web_timeout_overridable_by_env(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_WEB_SOURCING_TIMEOUT_SECONDS", "60")
    captured_kwargs = {}

    def fake_run(args, **kwargs):
        captured_kwargs.update(kwargs)
        return make_completed(0, '{"result": "[]"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless_web(db_conn, "prompt", purpose="job_sourcing_search")
    assert captured_kwargs["timeout"] == 60


def test_call_headless_web_reuses_quota_detection(db_conn):
    with patch(
        "app.tools.claude_headless.subprocess.run",
        return_value=make_completed(1, "", "Error: rate limit exceeded, try again later"),
    ):
        with pytest.raises(HeadlessCallFailed) as exc_info:
            call_headless_web(db_conn, "prompt", purpose="job_sourcing_search")
    assert exc_info.value.likely_quota_exhausted is True


def test_nonzero_exit_with_json_envelope_extracts_result_field_not_raw_envelope(db_conn):
    """Regression guard for the bug confirmed live 2026-09-10: a failed call's envelope puts
    a large `usage` accounting block BEFORE `result`, so a raw slice of stdout discarded the
    one field that explained the failure."""
    envelope = json.dumps(
        {
            "duration_api_ms": 4213,
            "stop_reason": "error",
            "session_id": "abc",
            "total_cost_usd": 0,
            "usage": {"input_tokens": 500, "output_tokens": 0, "cache_read_input_tokens": 1200},
            "is_error": True,
            "result": "API Error: 400 the model produced invalid tool output",
            "type": "result",
        }
    )
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(1, envelope, "")):
        with pytest.raises(HeadlessCallFailed) as exc_info:
            call_headless(db_conn, "prompt", purpose="test")
    assert "API Error: 400 the model produced invalid tool output" in str(exc_info.value)
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert "API Error: 400" in row["error"]
    assert "usage" not in row["error"]


def test_nonzero_exit_with_non_json_stdout_falls_back_to_raw_stderr(db_conn):
    with patch(
        "app.tools.claude_headless.subprocess.run",
        return_value=make_completed(1, "", "plain CLI error"),
    ):
        with pytest.raises(HeadlessCallFailed):
            call_headless(db_conn, "prompt", purpose="test")
    row = db_conn.execute("SELECT * FROM headless_calls").fetchone()
    assert "plain CLI error" in row["error"]


def test_max_budget_usd_passed_as_cli_argument_when_given(db_conn):
    captured_args = {}

    def fake_run(args, **kwargs):
        captured_args["args"] = args
        return make_completed(0, '{"result": "ok"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless(db_conn, "prompt", purpose="test", max_budget_usd=0.5)
    assert "--max-budget-usd" in captured_args["args"]
    idx = captured_args["args"].index("--max-budget-usd")
    assert captured_args["args"][idx + 1] == "0.5"


def test_max_budget_usd_omitted_by_default(db_conn):
    captured_args = {}

    def fake_run(args, **kwargs):
        captured_args["args"] = args
        return make_completed(0, '{"result": "ok"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless(db_conn, "prompt", purpose="test")
    assert "--max-budget-usd" not in captured_args["args"]


def test_timeout_seconds_override_is_passed_to_subprocess_run(db_conn):
    captured_kwargs = {}

    def fake_run(args, **kwargs):
        captured_kwargs.update(kwargs)
        return make_completed(0, '{"result": "ok"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless(db_conn, "prompt", purpose="test", timeout_seconds=60)
    assert captured_kwargs["timeout"] == 60


def test_timeout_seconds_defaults_when_not_given(db_conn):
    import app.tools.claude_headless as claude_headless_module

    captured_kwargs = {}

    def fake_run(args, **kwargs):
        captured_kwargs.update(kwargs)
        return make_completed(0, '{"result": "ok"}')

    with patch("app.tools.claude_headless.subprocess.run", side_effect=fake_run):
        call_headless(db_conn, "prompt", purpose="test")
    assert captured_kwargs["timeout"] == claude_headless_module.TIMEOUT_SECONDS


def test_tracing_disabled_by_default_writes_no_trace_file(db_conn, tmp_path, monkeypatch):
    import app.tools.claude_headless as claude_headless_module

    monkeypatch.delenv("AGENT_TRACE_HEADLESS_CALLS", raising=False)
    monkeypatch.setattr(claude_headless_module, "TRACE_DIR", tmp_path / "diagnostics")
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, '{"result": "ok"}')):
        call_headless(db_conn, "prompt", purpose="test")
    assert not (tmp_path / "diagnostics").exists()


def test_tracing_enabled_writes_full_raw_request_and_response(db_conn, tmp_path, monkeypatch):
    import app.tools.claude_headless as claude_headless_module

    monkeypatch.setenv("AGENT_TRACE_HEADLESS_CALLS", "1")
    monkeypatch.setattr(claude_headless_module, "TRACE_DIR", tmp_path / "diagnostics")
    envelope = json.dumps({"result": "ok", "usage": {"input_tokens": 5, "output_tokens": 10}})
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(0, envelope)):
        call_headless(db_conn, "a real prompt with resume content", purpose="test")

    trace_files = list((tmp_path / "diagnostics").glob("trace_*.json"))
    assert len(trace_files) == 1
    trace = json.loads(trace_files[0].read_text())
    assert trace["stdout"] == envelope
    assert trace["returncode"] == 0
    assert "a real prompt with resume content" in trace["args"]


def test_tracing_also_captures_a_failed_call(db_conn, tmp_path, monkeypatch):
    import app.tools.claude_headless as claude_headless_module

    monkeypatch.setenv("AGENT_TRACE_HEADLESS_CALLS", "1")
    monkeypatch.setattr(claude_headless_module, "TRACE_DIR", tmp_path / "diagnostics")
    with patch("app.tools.claude_headless.subprocess.run", return_value=make_completed(1, "", "boom")):
        with pytest.raises(HeadlessCallFailed):
            call_headless(db_conn, "prompt", purpose="test")

    trace_files = list((tmp_path / "diagnostics").glob("trace_*.json"))
    assert len(trace_files) == 1
    trace = json.loads(trace_files[0].read_text())
    assert trace["returncode"] == 1
    assert trace["stderr"] == "boom"
