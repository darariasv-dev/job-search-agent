"""Feed filters (Release 1 / app surface, 2026-09-13): the user's own rules for what the Feed
shows, persisted in policy/search_filters.yaml and edited from the filter bar.

HTMX contract with the Feed (app/web/feed.py, built separately):
- GET  /filters        -> the filter bar partial (templates/filters/form.html). The form posts
                          with `hx-post="/filters"`.
- POST /filters        -> saves the submitted rules, returns an EMPTY 204 body with the header
                          `HX-Trigger: filters-changed`. It never redirects and never renders
                          rows itself. The Feed's rows container is expected to carry
                          `hx-get="/feed/rows" hx-trigger="filters-changed from:body"`, so the
                          rows re-render from the saved rules after every change.
- apply_filters(...)   -> the pure function the Feed calls to turn saved rules into the visible
                          row set. Every exclusion here is a RULE the user set (a fact about
                          the job -- unknown salary, unknown age -- never hides a row).
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates

from app.pipeline.records import SearchResult
from app.tools import policy_files

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(prefix="/filters")

# The CLI's --metro choice "dc" is boards_registry's/stages' metro tag "washington".
_METRO_FLAG_TO_TAG = {"dc": "washington"}


def _is_remote_like(result: SearchResult) -> bool:
    return (result.workplace_type or "").startswith("remote")


def apply_filters(results: list[SearchResult], filters: dict) -> list[SearchResult]:
    """Pure. Rules and what each one excludes:
    family      A | B | both -- a `B+adj` (is_adjacent) row counts as B.
    metro       all -> nothing; else the row's metro tag must match ("dc" == "washington"), but a
                remote / remote-unclear row always passes (same rule stages.search_listings uses).
    remote_only workplace_type must start with "remote".
    min_salary  excludes only when salary_max is KNOWN and below the floor.
    max_age_days excludes only when age_days is KNOWN and above the limit.
    hide_no_signal excludes rows with has_domain_signal False AND description_available True;
                a "?" row (no description ever obtained) stays -- unknown is not "no".
    hide_adjacent excludes is_adjacent rows."""
    f = policy_files.normalize_search_filters(filters)
    metro_tag = _METRO_FLAG_TO_TAG.get(f["metro"], f["metro"])
    kept: list[SearchResult] = []
    for r in results:
        if f["family"] != "both":
            row_family = "B" if r.is_adjacent else (r.family or "")
            if row_family != f["family"]:
                continue
        if metro_tag != "all" and not _is_remote_like(r) and (r.metro or "") != metro_tag:
            continue
        if f["remote_only"] and not _is_remote_like(r):
            continue
        if f["min_salary"] is not None and r.salary_max is not None and r.salary_max < f["min_salary"]:
            continue
        if r.age_days is not None and r.age_days > f["max_age_days"]:
            continue
        if f["hide_no_signal"] and (not r.has_domain_signal) and r.description_available:
            continue
        if f["hide_adjacent"] and r.is_adjacent:
            continue
        kept.append(r)
    return kept


def _form_to_filters(form) -> dict:
    """Checkboxes are absent from a form post when unchecked, so absence means False here --
    unlike the YAML loader, where absence means the default."""
    def _int_or_none(value):
        value = (value or "").strip()
        return None if value == "" else value

    return {
        "family": form.get("family") or policy_files.SEARCH_FILTER_DEFAULTS["family"],
        "metro": form.get("metro") or policy_files.SEARCH_FILTER_DEFAULTS["metro"],
        "remote_only": form.get("remote_only") is not None,
        "min_salary": _int_or_none(form.get("min_salary")),
        "max_age_days": _int_or_none(form.get("max_age_days")) or policy_files.SEARCH_FILTER_DEFAULTS["max_age_days"],
        "hide_no_signal": form.get("hide_no_signal") is not None,
        "hide_adjacent": form.get("hide_adjacent") is not None,
    }


@router.get("", response_class=Response)
def get_filter_bar(request: Request):
    return templates.TemplateResponse(
        request,
        "filters/form.html",
        {
            "filters": policy_files.load_search_filters(),
            "family_choices": policy_files.SEARCH_FILTER_FAMILY_CHOICES,
            "metro_choices": policy_files.SEARCH_FILTER_METRO_CHOICES,
            "error": None,
        },
    )


@router.post("", response_class=Response)
async def post_filters(request: Request):
    form = await request.form()
    try:
        filters = policy_files.normalize_search_filters(_form_to_filters(form))
    except ValueError as exc:
        # Re-render the bar with the error; nothing is saved, rows are not re-triggered.
        return templates.TemplateResponse(
            request,
            "filters/form.html",
            {
                "filters": policy_files.load_search_filters(),
                "family_choices": policy_files.SEARCH_FILTER_FAMILY_CHOICES,
                "metro_choices": policy_files.SEARCH_FILTER_METRO_CHOICES,
                "error": str(exc),
            },
            status_code=422,
        )
    policy_files.save_search_filters(filters)
    return Response(status_code=204, headers={"HX-Trigger": "filters-changed"})
