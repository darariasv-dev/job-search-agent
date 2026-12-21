"""Real job sourcing via a live, web-enabled headless Claude call (app/tools/claude_headless
.call_headless_web) -- the one deliberate exception to that module's --restricted default.

One module, not a web_search.py/web_fetch.py split: search-then-fetch happens inside a
single `claude -p` invocation's own internal tool loop (the CLI decides when to call
WebSearch vs. WebFetch), not as two separate Python-level subprocess calls this codebase
orchestrates -- there's nothing for two Python wrapper files to divide, the same way
app/workers/fit.py's single llm_assess_fit call isn't split per reasoning step.

Everything this module returns is still just data (docs/security.md "Untrusted content"):
downstream code (app/workers/sourcing.deterministic_filter and
app/workers/source_trust.classify_source) treats every field, especially application_link,
as untrusted until code-checked -- nothing returned here can bypass a filter just because the
model said it was fine.

NOTE (2026-09-11): not reachable from any default control path as of this date -- a real call
spent ~10 minutes and 11,316 output tokens and returned nothing (see
app/workers/sourcing.py's docstring). app/workers/pipeline.run_once now sources live listings
via app/workers/board_sourcing.py's deterministic Greenhouse/Lever polling instead. This
module is kept, fully tested, for direct/manual invocation only -- not deleted, since it still
works and may be useful again if board-based sourcing is ever blocked."""
from __future__ import annotations

import json
import os
import sqlite3
from typing import Optional

from app.tools.claude_headless import HeadlessCallFailed, call_headless_web
from app.workers.intake import ExperienceProfile

LISTING_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "employer": {"type": "string"},
        "title": {"type": "string"},
        "requisition_id": {"type": ["string", "null"]},
        "application_link": {"type": "string"},
        "location": {"type": ["string", "null"]},
        "remote_eligible_locations": {"type": "array", "items": {"type": "string"}},
        "arrangement": {"type": "string", "enum": ["remote", "hybrid", "on-site"]},
        "office_days_per_week": {"type": ["integer", "null"]},
        "core_hours": {"type": ["string", "null"]},
        "time_zone": {"type": ["string", "null"]},
        "travel_required": {"type": ["string", "null"]},
        "overtime_expected": {"type": ["string", "null"]},
        "on_call_required": {"type": ["string", "null"]},
        "salary_min": {"type": ["integer", "null"]},
        "salary_max": {"type": ["integer", "null"]},
        "posted_at": {"type": ["string", "null"]},
        "application_deadline": {"type": ["string", "null"]},
        "mandatory_requirements": {"type": "array", "items": {"type": "string"}},
        "preferred_requirements": {"type": "array", "items": {"type": "string"}},
        "description": {"type": "string"},
        "source_note": {"type": "string"},
    },
    "required": ["employer", "title", "application_link", "arrangement", "source_note"],
}
# The Anthropic API's --json-schema constraint requires a top-level "object" schema (live
# call confirmed: a bare {"type": "array", ...} top-level schema is rejected with "API Error:
# 400 tools.0.custom.input_schema.type: Input should be 'object'") -- unlike app/workers/fit
# .py's FIT_JSON_SCHEMA, which is already object-shaped at the top level and unaffected. Wrap
# the array in a "listings" key instead of returning it directly.
SEARCH_COVERAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "title_variants_searched": {"type": "array", "items": {"type": "string"}},
        "candidates_considered_per_variant": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title_variant": {"type": "string"},
                    "candidates_considered": {"type": "integer"},
                },
                "required": ["title_variant", "candidates_considered"],
            },
        },
        "source_types_checked": {
            "type": "array",
            "items": {"type": "string", "enum": ["official_career_page", "ats_feed", "general_search_fallback"]},
        },
    },
    "required": ["title_variants_searched", "candidates_considered_per_variant", "source_types_checked"],
}
LISTING_SCHEMA = {
    "type": "object",
    "properties": {
        "listings": {"type": "array", "items": LISTING_ITEM_SCHEMA},
        "search_coverage": SEARCH_COVERAGE_SCHEMA,
    },
    "required": ["listings", "search_coverage"],
}

SEARCH_PROMPT_TEMPLATE = """You are sourcing real, currently active job openings using web \
search and page fetches. Only report roles you actually found via search/fetch just now -- \
never invent a listing from general knowledge, and never guess at a salary or requirement \
that wasn't stated on the page you read.

Candidate search brief:
- Target titles: {target_titles}
- Industries: {industries}
- Seniority: {seniority}
- Roles to avoid: {roles_to_avoid}
- Employment type: {employment_type}
- State of residence (for remote-eligibility matching): {state_of_residence}
- Target on-site/hybrid metro areas: Raleigh NC, Charlotte NC, Washington DC (and \
reasonable commuting distance, if stated: {commute_tolerance_miles} miles)
- Target base salary range: ${target_salary_min:,} - ${target_salary_max:,} USD
- Maximum office days/week for a hybrid role: {max_office_days_per_week}

Source preference, in this order -- follow it strictly:
1. The employer's own official careers page.
2. A public ATS JSON feed for that employer (Greenhouse boards-api.greenhouse.io, Lever \
api.lever.co, Workday myworkdayjobs.com, iCIMS, SmartRecruiters, Ashby, etc.) -- these are \
reliable, structured, and preferred over scraping HTML.
3. General web search only to discover *which* employer or ATS to check next -- never as \
the final source of an application_link itself.

Do NOT return any listing whose application_link points to a job board or aggregator site \
-- specifically: linkedin.com, indeed.com, ziprecruiter.com, glassdoor.com, monster.com, \
simplyhired.com, careerbuilder.com, dice.com, wellfound.com/angel.co. If a role is only \
discoverable through one of these, do not include it.

Do NOT attempt to access any login-walled or CAPTCHA-walled page. Skip it entirely rather \
than trying to get past it.

For every listing you return, set source_note to exactly where and how you found it (e.g. \
"Greenhouse JSON API at boards-api.greenhouse.io/v1/boards/acme/jobs" or "Acme Corp's \
official careers page at acme.com/careers, job id 4821").

Return up to 15 candidate listings as a JSON array matching the required schema. It is fine \
to return fewer, or zero, if that's genuinely what you found -- never pad the list.

Before returning results, also report your search coverage in `search_coverage`:
- `title_variants_searched`: each distinct title (or close synonym you tried) from the target \
titles list above, one entry per variant you actually searched for -- not a restatement of \
the input list, the variants you genuinely queried.
- `candidates_considered_per_variant`: for each variant, roughly how many postings you looked \
at (from search results or an ATS feed) before filtering any out -- a rough count, not exact.
- `source_types_checked`: which of official_career_page / ats_feed / general_search_fallback \
you actually used this search. Keep this brief -- a few fields, not narrative prose.
"""


def _target_salary_min() -> int:
    return int(os.environ.get("TARGET_SALARY_MIN_USD", "80000"))


def _target_salary_max() -> int:
    return int(os.environ.get("TARGET_SALARY_MAX_USD", "120000"))


def build_search_prompt(profile: ExperienceProfile) -> str:
    return SEARCH_PROMPT_TEMPLATE.format(
        target_titles=profile.target_titles or "unspecified",
        industries=profile.industries or "any",
        seniority=profile.seniority or "unspecified",
        roles_to_avoid=profile.roles_to_avoid or "none stated",
        employment_type=profile.employment_type or "unspecified",
        state_of_residence=profile.state_of_residence or "unspecified",
        commute_tolerance_miles=profile.commute_tolerance_miles or "not specified",
        max_office_days_per_week=profile.max_office_days_per_week or "not specified",
        target_salary_min=_target_salary_min(),
        target_salary_max=_target_salary_max(),
    )


def search_job_listings(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    task_id: Optional[str] = None,
) -> tuple[list[dict], dict]:
    """Real sourcing (Phase 3). Returns (listings, search_coverage) -- the coverage dict lets
    a caller with zero kept listings explain WHY (app/workers/sourcing.diagnose_empty_search)
    instead of the empty-handed, undiagnosable result this project shipped with before
    2026-09-10. Raises HeadlessCallFailed on any call failure or malformed response; callers
    decide what to do (see docs/budget-policy.md: a quota-like failure means stop for today,
    not retry)."""
    prompt = build_search_prompt(profile)
    result_text = call_headless_web(
        conn, prompt, purpose="job_sourcing_search", task_id=task_id, json_schema=LISTING_SCHEMA
    )
    try:
        envelope = json.loads(result_text)
    except json.JSONDecodeError as exc:
        raise HeadlessCallFailed(f"job search did not return valid JSON: {result_text[:300]}") from exc
    if not isinstance(envelope, dict) or not isinstance(envelope.get("listings"), list):
        raise HeadlessCallFailed(f"job search response missing a 'listings' array: {result_text[:300]}")
    if not isinstance(envelope.get("search_coverage"), dict):
        raise HeadlessCallFailed(f"job search response missing a 'search_coverage' object: {result_text[:300]}")
    return envelope["listings"], envelope["search_coverage"]
