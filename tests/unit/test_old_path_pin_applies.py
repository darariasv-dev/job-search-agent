"""The old path's two employer-facing model calls (resume_tailoring, form_fill_mapping) are
fully on app.pipeline.router.call_model now -- EMPLOYER_FACING_STRONG applies to them the
same way it does to every other pinned purpose, so they run on the strong tier regardless of
the cheap default. call_model itself is stubbed; no real model call."""
import json
from unittest.mock import patch

from app.db.connection import init_db
from app.pipeline import router
from app.workers import form_filler, tailoring
from app.workers.intake import ExperienceProfile


def test_form_fill_mapping_is_routed_to_the_strong_tier(tmp_path):
    conn = init_db(tmp_path / "a.db")
    assert router.resolve_route("form_fill_mapping").tier == "strong"
    assert router.resolve_route("form_fill_mapping").model == "claude-sonnet-5"
    with patch("app.workers.form_filler.call_model", return_value=json.dumps({"field_mappings": []})) as mock_call:
        form_filler.llm_map_form_fields(conn, {"identity": {}}, [])
    assert mock_call.call_args.kwargs["purpose"] == "form_fill_mapping"
    # No explicit model kwarg anymore -- call_model resolves the tier internally from
    # purpose, verified above via router.resolve_route directly.
    assert "model" not in mock_call.call_args.kwargs


def test_resume_tailoring_is_routed_to_the_strong_tier(tmp_path):
    conn = init_db(tmp_path / "a.db")
    assert router.resolve_route("resume_tailoring").tier == "strong"
    assert router.resolve_route("resume_tailoring").model == "claude-sonnet-5"
    fake = json.dumps({"header_text": "h", "bullets": [], "rendered_text": ""})
    # Only the routing is under test: pin the prompt template to a constant so formatting of
    # the (unrelated) listing/raw inputs cannot fail before the call.
    with patch("app.workers.tailoring.call_model", return_value=fake) as mock_call, \
         patch("app.workers.tailoring.TAILORING_PROMPT_TEMPLATE", "constant prompt"):
        try:
            tailoring.llm_tailor_resume(conn, ExperienceProfile(resume_text="x", state_of_residence="CO", max_office_days_per_week="2"),
                                        {"title": "t", "employer": "e"}, {"mandatory_requirements": [], "preferred_requirements": []}, facts=[])
        except Exception:
            pass  # the parsed-shape handling is not under test here; only the routed call is
    assert mock_call.called
    assert mock_call.call_args.kwargs["purpose"] == "resume_tailoring"
    assert "model" not in mock_call.call_args.kwargs
