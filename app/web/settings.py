"""Settings page (Release 2, DECIDE): a read-only view of the rules the pipeline runs on --
families and bands (app.tools.title_matching), metros and localities (policy/locations.yaml),
the salary floor and age limit (policy/search_filters.yaml and the AI-signal floor), and model
routing (policy/model_routing.v1.yaml with each task's last eval agreement). Rules that the
user edits live in the Feed filter bar and Profile; this page only shows where each one
comes from. No secrets are read or rendered.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
router = APIRouter()


def settings_context() -> dict:
    from app.pipeline import stages
    from app.tools import policy_files, title_matching

    try:
        filters = policy_files.load_search_filters()
    except Exception:
        filters = {}
    try:
        routing, _hash = policy_files.load_yaml_policy(Path("policy/model_routing.v1.yaml"))
    except Exception:
        routing = {}
    return {
        "family_a": list(title_matching._FAMILY_A_CORE_ROLE_TOKENS) + list(title_matching._FAMILY_A_CORE_ROLE_WORD_TOKENS),
        "family_b": list(title_matching._FAMILY_B_CORE_ROLE_TOKENS),
        "family_b_adjacent": list(getattr(title_matching, "_FAMILY_B_ADJACENT_TOKENS", ())),
        "bands": {
            "common closed": list(title_matching._CLOSED_SENIORITY_WORDS_COMMON),
            "family A closed": list(title_matching._FAMILY_A_CLOSED_WORDS),
            "family A unclear": list(title_matching._FAMILY_A_UNCLEAR_PHRASES),
            "family B closed": list(title_matching._FAMILY_B_CLOSED_WORDS),
            "family B unclear": list(title_matching._FAMILY_B_UNCLEAR_WORDS),
        },
        "localities": policy_files.load_metro_localities(),
        "filters": filters,
        "ai_signal_floor": getattr(stages, "AI_SIGNAL_PREFERRED_SALARY_FLOOR", None),
        "routing": routing,
    }


@router.get("/settings", response_class=HTMLResponse)
def settings_index(request: Request):
    ctx = settings_context()
    ctx["request"] = request
    return templates.TemplateResponse(request, "settings/index.html", ctx)
