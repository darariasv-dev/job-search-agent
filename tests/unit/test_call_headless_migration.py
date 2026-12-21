"""The last two call_headless callers go through the harness router (2026-12-20)."""
import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.pipeline import cache as pipeline_cache
from app.pipeline.router import HeadlessCallFailed
from app.workers import profile_builder

ROOT = Path(__file__).resolve().parents[2]
RUN = "harness_core.router.subprocess.run"


def _completed(result: dict):
    return MagicMock(returncode=0, stdout=json.dumps({"result": json.dumps(result)}), stderr="")


@pytest.fixture
def script(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("build_title_eval_set", ROOT / "scripts/build_title_eval_set.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    taxonomy = SimpleNamespace(
        approved=True, primary_role_family="PM", closely_related_titles=["AI PM"], excluded_role_families=[],
    )
    monkeypatch.setattr(module.role_taxonomy, "load_taxonomy", lambda: taxonomy)
    monkeypatch.setattr(module, "CHUNK_SIZE", 1)
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "0")  # the script sets it; restored after the test
    real = pipeline_cache.get_connection
    monkeypatch.setattr(module.pipeline_cache, "get_connection", lambda: real(tmp_path / "cache.db"))
    return module


def test_profile_extraction_uses_lean_flags_and_the_ledger(db_conn):
    with patch(RUN, return_value=_completed({"work_history": [], "education_history": []})) as run:
        draft = profile_builder.llm_extract_profile_draft(db_conn, "resume")
    assert draft == {"work_history": [], "education_history": []}
    args = run.call_args[0][0]
    assert args[args.index("--setting-sources") + 1] == ""
    assert "--restricted" in args
    assert db_conn.execute("SELECT purpose FROM headless_calls").fetchone()[0] == "profile_extraction"


def test_title_labels_rerun_from_cache(db_conn, script):
    reply = _completed({"labels": [{"title": "A", "label": "out"}]})
    with patch(RUN, return_value=reply) as run:
        first = script.label_titles(db_conn, ["A", "B"])
        assert script.label_titles(db_conn, ["A", "B"]) == first
    assert run.call_count == 2


def test_title_labels_stop_at_the_cap_and_resume(db_conn, script, monkeypatch):
    monkeypatch.setattr(script, "MAX_LIVE_CALLS_PER_RUN", 2)
    with patch(RUN, return_value=_completed({"labels": []})) as run:
        with pytest.raises(HeadlessCallFailed, match="2-call cap"):
            script.label_titles(db_conn, ["A", "B", "C"])
        assert run.call_count == 2
        script.label_titles(db_conn, ["A", "B", "C"])
    assert run.call_count == 3


def test_nothing_calls_call_headless_directly():
    offenders = [
        str(p.relative_to(ROOT)) for d in ("app", "scripts") for p in (ROOT / d).rglob("*.py")
        if p.name != "claude_headless.py" and re.search(r"\bcall_headless\(|import .*\bcall_headless\b", p.read_text())
    ]
    assert offenders == []
