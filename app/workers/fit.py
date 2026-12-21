"""Fit assessment — Phase 2 uses a deterministic keyword-overlap mock standing in for the
real Claude-based rubric that Phase 3 will add behind the same interface. The point of this
module in Phase 2 is to prove the pipeline (four separate dimensions, never collapsed into
one hiding score; mandatory-requirement failure always excludes; cache by content hash) —
not to be a good fit assessor yet. See docs/architecture.md and the user's own rubric spec
in CLAUDE.md.

**Evidence-state correction (2026-09-12)**: the first real pilot exposed a real bug -- a
requirement simply absent from the resume was marked "missing" and that alone forced
bucket="excluded". That conflates two very different situations: "the model/mock found no
evidence" (which proves nothing about whether the candidate actually has the skill) and "the
candidate has explicitly confirmed they don't have it" (which is real disqualifying
evidence). Only the second may ever exclude an opportunity. Concretely:

- Every requirement's status is now exactly one of `supported` (evidence exists -- a
  `confidence` of "direct" or "transferable" says how strong), or `undocumented` (no
  evidence found, proves nothing either way). Neither mock_assess_fit nor llm_assess_fit
  ever emits a third state -- **the model/mock is structurally incapable of concluding
  "confirmed_absent"**, by design, matching "never treat a model inference as confirmation."
- `confirmed_absent` exists only as a deterministic, code-applied override
  (`_apply_evidence_overrides`, called once in `assess_or_reuse`, after mock/llm produce
  their raw supported/undocumented assessment) driven entirely by
  `app/workers/confirmed_gaps.py` -- a table the user explicitly writes to, never the model.
- The mandatory-requirement exclusion gate now fires ONLY on `confirmed_absent`. An
  `undocumented` mandatory requirement routes to `needs_clarification`, never `excluded` --
  enforced in code here, not left to the prompt's discretion, exactly like every other
  approval-style gate in this codebase.
- Caching now keys on (`listing_content_hash`, `experience_state_hash`,
  `ASSESSMENT_SCHEMA_VERSION`) instead of `listing_content_hash` alone.
  `experience_state_hash` is a hash of the current approved-facts and confirmed-gaps id
  sets, so adding a fact or a confirmed gap automatically produces a cache MISS for every
  listing that cites the affected requirement -- "invalidate the applicable assessment
  cache" happens for free, without a separate manual invalidation call.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from typing import Optional

from app.pipeline.prompts import load_prompt
from app.pipeline.router import call_model
from app.tasks.models import new_id, now_iso
from app.tools.claude_headless import HeadlessCallFailed
from app.tools.live_mode import use_live_claude
from app.workers import confirmed_gaps as confirmed_gaps_module
from app.workers import experience_facts
from app.workers.intake import ExperienceProfile

BUCKET_READY = "application_ready"
BUCKET_CLARIFY = "needs_clarification"
BUCKET_EXCLUDED = "excluded"

STATUS_SUPPORTED = "supported"
STATUS_UNDOCUMENTED = "undocumented"
STATUS_CONFIRMED_ABSENT = "confirmed_absent"

ASSESSMENT_SCHEMA_VERSION = "2026-09-12-evidence-states"

# Section 7 (2026-09-12): the first pilot made two model calls per listing -- one to extract
# requirements from the full description, one to assess fit against those requirements. This
# folds both into ONE call (see llm_extract_and_assess_fit below). SEARCH_POLICY_VERSION is
# folded into the combined flow's own cache key only (never assess_or_reuse's), so a change to
# the combined prompt/extraction policy invalidates just that cache, without touching the
# cache keys every other assess_or_reuse caller already relies on.
SEARCH_POLICY_VERSION = "2026-09-12-combined-call-v1"

REQUIREMENT_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "requirement": {"type": "string"},
            "evidence": {"type": ["string", "null"]},
            "status": {"type": "string", "enum": [STATUS_SUPPORTED, STATUS_UNDOCUMENTED]},
            "confidence": {"type": ["string", "null"]},
        },
        "required": ["requirement", "status"],
    },
}

FIT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "mandatory_requirements": REQUIREMENT_SCHEMA,
        "preferred_requirements": REQUIREMENT_SCHEMA,
        "experience_fit": {
            "type": "object",
            "properties": {"status": {"type": "string"}, "notes": {"type": "string"}},
            "required": ["status", "notes"],
        },
        "work_arrangement_fit": {
            "type": "object",
            "properties": {"status": {"type": "string"}, "notes": {"type": "string"}},
            "required": ["status", "notes"],
        },
        "schedule_fit": {
            "type": "object",
            "properties": {"status": {"type": "string"}, "notes": {"type": "string"}},
            "required": ["status", "notes"],
        },
        "compensation_fit": {
            "type": "object",
            "properties": {"status": {"type": "string"}, "notes": {"type": "string"}},
            "required": ["status", "notes"],
        },
        "bucket": {
            "type": "string",
            "enum": [BUCKET_READY, BUCKET_CLARIFY, BUCKET_EXCLUDED],
        },
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "mandatory_requirements",
        "preferred_requirements",
        "experience_fit",
        "work_arrangement_fit",
        "schedule_fit",
        "compensation_fit",
        "bucket",
        "open_questions",
    ],
}

# Section D (2026-09-12): loaded from prompts/fit_assessment.v1.md via
# app.pipeline.prompts.load_prompt -- extracted from this same inline string, diffed
# byte-identical at extraction time, so the production prompt now has ONE source of truth
# instead of a copy embedded in Python. The hash is exposed for app.pipeline.router.call_model
# to fold into a cache key (app.pipeline.cache's reserved prompt_hash field).
FIT_ASSESSMENT_PROMPT_TEMPLATE, FIT_ASSESSMENT_PROMPT_HASH = load_prompt("fit_assessment")


def _target_salary_max() -> int:
    return int(os.environ.get("TARGET_SALARY_MAX_USD", "120000"))


def _target_salary_min() -> int:
    return int(os.environ.get("TARGET_SALARY_MIN_USD", "80000"))


def _mentions(resume_text: str, requirement: str) -> bool:
    resume_lower = (resume_text or "").lower()
    return requirement.lower() in resume_lower


def _mentions_fact(facts: list[dict], requirement: str) -> Optional[dict]:
    """Returns the first approved fact whose statement or tags mention the requirement
    (case-insensitive substring), or None. Structured facts take priority over the raw
    resume-text fallback in _assess_requirements, but an empty fact corpus degrades exactly
    to today's behavior -- non-regression for a fresh install."""
    req_lower = requirement.lower()
    for fact in facts:
        if req_lower in fact["statement"].lower():
            return fact
        if any(req_lower in tag.lower() for tag in fact.get("tags", [])):
            return fact
    return None


def _assess_requirements(resume_text: str, facts: list[dict], requirements: list[str]) -> list[dict]:
    """Only ever emits STATUS_SUPPORTED or STATUS_UNDOCUMENTED -- never confirmed_absent.
    An unmatched requirement is "undocumented," not a negative finding."""
    result = []
    for req in requirements:
        fact = _mentions_fact(facts, req)
        if fact is not None:
            result.append({
                "requirement": req,
                "evidence": f"[{fact['display_id']}] {fact['statement']}",
                "status": STATUS_SUPPORTED,
                "confidence": "direct",
            })
            continue
        if _mentions(resume_text, req):
            result.append({
                "requirement": req,
                "evidence": f"resume mentions '{req}'",
                "status": STATUS_SUPPORTED,
                "confidence": "direct",
            })
            continue
        result.append({"requirement": req, "evidence": None, "status": STATUS_UNDOCUMENTED, "confidence": None})
    return result


def mock_assess_fit(profile: ExperienceProfile, listing_row: dict, raw: dict, facts: Optional[list[dict]] = None) -> dict:
    """Deterministic keyword-overlap mock. Like llm_assess_fit, only ever emits
    supported/undocumented per requirement -- never confirmed_absent; bucket is never
    "excluded" from this function alone (see assess_or_reuse's _apply_evidence_overrides,
    the sole path to exclusion)."""
    resume_text = profile.resume_text or ""
    facts = facts or []

    mandatory = _assess_requirements(resume_text, facts, raw.get("mandatory_requirements", []))
    preferred = _assess_requirements(resume_text, facts, raw.get("preferred_requirements", []))

    any_mandatory_undocumented = any(r["status"] == STATUS_UNDOCUMENTED for r in mandatory)
    experience_fit = {
        "status": "needs_clarification" if any_mandatory_undocumented else "strong",
        "notes": "one or more mandatory requirements are not documented in your profile -- this is not a negative finding"
        if any_mandatory_undocumented
        else "all mandatory requirements are documented in your profile",
    }

    arrangement = listing_row["arrangement"]
    work_arrangement_needs_clarification = False
    if arrangement == "hybrid":
        work_arrangement_fit = {
            "status": "match",
            "notes": f"hybrid, {listing_row['office_days_per_week']} office day(s)/week in target metro",
        }
    elif arrangement == "remote_unclear":
        work_arrangement_fit = {
            "status": "needs_clarification",
            "notes": "posting says 'remote' but does not state a specific state or explicit nationwide eligibility -- not assumed either way",
        }
        work_arrangement_needs_clarification = True
    elif arrangement == "hybrid_unclear":
        work_arrangement_fit = {
            "status": "needs_clarification",
            "notes": "location mentions a target metro, but the posting doesn't confirm on-site vs. hybrid or an office-day expectation",
        }
        work_arrangement_needs_clarification = True
    else:
        work_arrangement_fit = {"status": "match", "notes": f"{arrangement} role"}

    core_hours = (listing_row.get("core_hours") or "").lower()
    if "flexible" in core_hours:
        schedule_status = "flexible"
    elif core_hours:
        schedule_status = "fixed_hours"
    else:
        schedule_status = "unknown"
    on_call = listing_row.get("on_call_required")
    on_call_notable = bool(on_call) and str(on_call).lower() not in ("no", "none", "")
    schedule_fit = {
        "status": schedule_status,
        "notes": (
            f"core hours: {listing_row.get('core_hours') or 'unknown'}; "
            f"time zone: {listing_row.get('time_zone') or 'unknown'}; "
            f"travel: {listing_row.get('travel_required') or 'unknown'}; "
            f"overtime: {listing_row.get('overtime_expected') or 'unknown'}; "
            f"on-call: {listing_row.get('on_call_required') or 'unknown'}"
        ),
    }

    salary_min, salary_max = listing_row.get("salary_min"), listing_row.get("salary_max")
    if salary_min is None and salary_max is None:
        compensation_fit = {"status": "unverified", "notes": "no salary disclosed by employer"}
    elif salary_max is not None and salary_max > _target_salary_max():
        compensation_fit = {
            "status": "above_target_flag_for_review",
            "notes": f"disclosed range up to ${salary_max:,} exceeds your target — not auto-excluded, flagged for your review",
        }
    else:
        compensation_fit = {
            "status": "within_target",
            "notes": f"disclosed range ${salary_min or 0:,}-${salary_max or 0:,} overlaps your target",
        }

    open_questions = []
    for req in mandatory:
        if req["status"] == STATUS_UNDOCUMENTED:
            open_questions.append(f"Have you used {req['requirement']}? If so, where/what did you do?")
    if compensation_fit["status"] == "unverified":
        open_questions.append("Employer hasn't disclosed salary — ask before proceeding, or approve proceeding despite uncertainty.")
    if compensation_fit["status"] == "above_target_flag_for_review":
        open_questions.append("Salary range exceeds your stated target — confirm you still want this considered.")
    if on_call_notable:
        open_questions.append(f"On-call requirement ('{on_call}') not yet confirmed as acceptable.")
    if work_arrangement_needs_clarification:
        open_questions.append(work_arrangement_fit["notes"] + " — please clarify.")

    if (
        any_mandatory_undocumented
        or compensation_fit["status"] in ("unverified", "above_target_flag_for_review")
        or on_call_notable
        or work_arrangement_needs_clarification
    ):
        bucket = BUCKET_CLARIFY
    else:
        bucket = BUCKET_READY

    return {
        "mandatory_requirements": mandatory,
        "preferred_requirements": preferred,
        "experience_fit": experience_fit,
        "work_arrangement_fit": work_arrangement_fit,
        "schedule_fit": schedule_fit,
        "compensation_fit": compensation_fit,
        "bucket": bucket,
        "open_questions": open_questions,
    }


def llm_assess_fit(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    listing_row: dict,
    raw: dict,
    facts: Optional[list[dict]] = None,
    task_id: Optional[str] = None,
) -> dict:
    """Real assessment via headless Claude (docs/architecture.md). Raises
    HeadlessCallFailed on any call failure — callers decide what to do (see
    docs/budget-policy.md: a quota-like failure means stop for today, not retry)."""
    prompt = FIT_ASSESSMENT_PROMPT_TEMPLATE.format(
        resume_text=profile.resume_text or "",
        facts_block=experience_facts.format_facts_for_prompt(facts or []),
        title=listing_row.get("title"),
        employer=listing_row.get("employer"),
        arrangement=listing_row.get("arrangement"),
        location=listing_row.get("location"),
        core_hours=listing_row.get("core_hours") or "unknown",
        time_zone=listing_row.get("time_zone") or "unknown",
        travel_required=listing_row.get("travel_required") or "unknown",
        overtime_expected=listing_row.get("overtime_expected") or "unknown",
        on_call_required=listing_row.get("on_call_required") or "unknown",
        salary_min=listing_row.get("salary_min") or "not disclosed",
        salary_max=listing_row.get("salary_max") or "not disclosed",
        mandatory_requirements=json.dumps(raw.get("mandatory_requirements", [])),
        preferred_requirements=json.dumps(raw.get("preferred_requirements", [])),
        target_salary_min=_target_salary_min(),
        target_salary_max=_target_salary_max(),
    )
    result_text = call_model(
        conn, prompt, purpose="fit_assessment", task_id=task_id, json_schema=FIT_JSON_SCHEMA
    )
    try:
        assessment = json.loads(result_text)
    except json.JSONDecodeError as exc:
        raise HeadlessCallFailed(f"fit assessment did not return valid JSON: {result_text[:300]}") from exc

    for key in FIT_JSON_SCHEMA["required"]:
        if key not in assessment:
            raise HeadlessCallFailed(f"fit assessment response missing required key: {key}")
    return assessment


def _apply_evidence_overrides(assessment: dict, gaps: list[dict]) -> dict:
    """The ONLY path to STATUS_CONFIRMED_ABSENT, and the ONLY path to bucket=BUCKET_EXCLUDED.
    Called once, uniformly, after mock_assess_fit/llm_assess_fit produce their raw
    supported/undocumented assessment -- neither of those functions can exclude an
    opportunity on their own. A requirement matching a user-recorded confirmed_gaps entry is
    overridden to confirmed_absent regardless of what the model/mock concluded; this is the
    only way a "confirmed absent" conclusion is ever reached, matching "never treat a model
    inference as confirmation." """
    any_confirmed_absent_mandatory = False
    for req in assessment["mandatory_requirements"]:
        gap = confirmed_gaps_module.matches_confirmed_gap(gaps, req["requirement"])
        if gap:
            req["status"] = STATUS_CONFIRMED_ABSENT
            req["evidence"] = gap.get("reason") or "confirmed absent"
            req["confidence"] = None
            any_confirmed_absent_mandatory = True
    for req in assessment["preferred_requirements"]:
        gap = confirmed_gaps_module.matches_confirmed_gap(gaps, req["requirement"])
        if gap:
            req["status"] = STATUS_CONFIRMED_ABSENT
            req["evidence"] = gap.get("reason") or "confirmed absent"
            req["confidence"] = None

    any_mandatory_undocumented = any(r["status"] == STATUS_UNDOCUMENTED for r in assessment["mandatory_requirements"])

    if any_confirmed_absent_mandatory:
        assessment["bucket"] = BUCKET_EXCLUDED
        assessment["experience_fit"] = {
            "status": "weak",
            "notes": "one or more mandatory requirements are confirmed absent",
        }
    elif assessment["bucket"] == BUCKET_EXCLUDED:
        # Neither mock nor llm should ever set this on their own now, but never trust it
        # blindly -- fail closed toward the SOFTER state, not the harder one, since only a
        # confirmed_absent requirement (handled above) may exclude.
        assessment["bucket"] = BUCKET_CLARIFY if any_mandatory_undocumented else BUCKET_READY

    return assessment


def _experience_state_hash(conn: sqlite3.Connection) -> str:
    """Changes whenever the approved-facts or confirmed-gaps set changes -- this is what
    makes "invalidate the applicable assessment cache" happen for free: a listing's cache
    key includes this hash, so a new fact or confirmed gap naturally produces a cache MISS
    for every affected listing without a separate manual invalidation step."""
    facts = experience_facts.get_approved_facts(conn)
    gaps = confirmed_gaps_module.get_confirmed_gaps(conn)
    state = {"fact_ids": sorted(f["id"] for f in facts), "gap_ids": sorted(g["id"] for g in gaps)}
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def compute_cache_key(listing_content_hash: str, experience_state_hash: str, schema_version: str = ASSESSMENT_SCHEMA_VERSION) -> str:
    return hashlib.sha256(f"{listing_content_hash}:{experience_state_hash}:{schema_version}".encode()).hexdigest()


def get_cached_assessment(conn: sqlite3.Connection, listing_id: str, cache_key: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM fit_assessments WHERE listing_id = ? AND listing_content_hash = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (listing_id, cache_key),
    ).fetchone()
    return dict(row) if row else None


def _hydrate_cached_assessment(cached: dict) -> dict:
    return {
        "mandatory_requirements": json.loads(cached["mandatory_requirements"]),
        "preferred_requirements": json.loads(cached["preferred_requirements"]),
        "experience_fit": json.loads(cached["experience_fit"]),
        "work_arrangement_fit": json.loads(cached["work_arrangement_fit"]),
        "schedule_fit": json.loads(cached["schedule_fit"]),
        "compensation_fit": json.loads(cached["compensation_fit"]),
        "bucket": cached["bucket"],
        "open_questions": json.loads(cached["open_questions"]),
    }


def save_assessment(conn: sqlite3.Connection, listing_id: str, cache_key: str, assessment: dict) -> str:
    assessment_id = new_id()
    conn.execute(
        """
        INSERT INTO fit_assessments (
            id, listing_id, listing_content_hash, mandatory_requirements,
            preferred_requirements, experience_fit, work_arrangement_fit, schedule_fit,
            compensation_fit, bucket, open_questions, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            assessment_id,
            listing_id,
            cache_key,
            json.dumps(assessment["mandatory_requirements"]),
            json.dumps(assessment["preferred_requirements"]),
            json.dumps(assessment["experience_fit"]),
            json.dumps(assessment["work_arrangement_fit"]),
            json.dumps(assessment["schedule_fit"]),
            json.dumps(assessment["compensation_fit"]),
            assessment["bucket"],
            json.dumps(assessment["open_questions"]),
            now_iso(),
        ),
    )
    conn.commit()
    return assessment_id


def assess_or_reuse(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    listing_id: str,
    raw: dict,
    task_id: Optional[str] = None,
) -> tuple[dict, bool]:
    """Returns (assessment_dict, was_cached). Cache key is (listing_content_hash,
    experience_state_hash, ASSESSMENT_SCHEMA_VERSION) -- never re-runs assessment for an
    unchanged listing AND an unchanged experience state (docs/budget-policy.md), but a new
    approved fact or confirmed gap naturally invalidates the cache for every listing that
    cites the affected requirement. Raises HeadlessCallFailed if live mode is on and the
    call fails; callers decide whether to stop the run (quota-like) or skip just this
    listing (docs/budget-policy.md)."""
    listing_row = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
    cache_key = compute_cache_key(listing_row["content_hash"], _experience_state_hash(conn))
    cached = get_cached_assessment(conn, listing_id, cache_key)
    if cached:
        return _hydrate_cached_assessment(cached), True
    facts = experience_facts.get_approved_facts(conn)
    gaps = confirmed_gaps_module.get_confirmed_gaps(conn)
    if use_live_claude():
        assessment = llm_assess_fit(conn, profile, listing_row, raw, facts=facts, task_id=task_id)
    else:
        assessment = mock_assess_fit(profile, listing_row, raw, facts=facts)
    assessment = _apply_evidence_overrides(assessment, gaps)
    save_assessment(conn, listing_id, cache_key, assessment)
    return assessment, False


# Section D (2026-09-12): loaded from prompts/combined_extraction_and_assessment.v1.md via
# app.pipeline.prompts.load_prompt -- same rationale as FIT_ASSESSMENT_PROMPT_TEMPLATE above.
COMBINED_ASSESSMENT_PROMPT_TEMPLATE, COMBINED_ASSESSMENT_PROMPT_HASH = load_prompt("combined_extraction_and_assessment")


def llm_extract_and_assess_fit(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    listing_row: dict,
    description_text: str,
    facts: Optional[list[dict]] = None,
    task_id: Optional[str] = None,
    tier_override: Optional[str] = None,
) -> dict:
    """The Section 7 combined call: ONE headless call does extraction AND assessment,
    replacing a separate extraction call feeding a separate assessment call. Returns the same
    shape as llm_assess_fit -- reuses FIT_JSON_SCHEMA as-is, since a requirement's shape
    (requirement/evidence/status/confidence) doesn't care whether it was given to the model or
    identified by it."""
    prompt = COMBINED_ASSESSMENT_PROMPT_TEMPLATE.format(
        resume_text=profile.resume_text or "",
        facts_block=experience_facts.format_facts_for_prompt(facts or []),
        title=listing_row.get("title"),
        employer=listing_row.get("employer"),
        arrangement=listing_row.get("arrangement"),
        location=listing_row.get("location"),
        core_hours=listing_row.get("core_hours") or "unknown",
        time_zone=listing_row.get("time_zone") or "unknown",
        travel_required=listing_row.get("travel_required") or "unknown",
        overtime_expected=listing_row.get("overtime_expected") or "unknown",
        on_call_required=listing_row.get("on_call_required") or "unknown",
        description=(description_text or "")[:12000],
        target_salary_min=_target_salary_min(),
        target_salary_max=_target_salary_max(),
    )
    # `tier_override` is only ever set by app.pipeline.stages.assess_live's per-provider
    # demotion escalation (app.pipeline.provider_demotions); None means "follow the policy".
    result_text = call_model(
        conn, prompt, purpose="combined_extraction_and_fit_assessment", task_id=task_id, json_schema=FIT_JSON_SCHEMA,
        tier_override=tier_override,
    )
    try:
        assessment = json.loads(result_text)
    except json.JSONDecodeError as exc:
        raise HeadlessCallFailed(f"combined assessment did not return valid JSON: {result_text[:300]}") from exc

    for key in FIT_JSON_SCHEMA["required"]:
        if key not in assessment:
            raise HeadlessCallFailed(f"combined assessment response missing required key: {key}")
    return assessment


def _heuristic_extract_requirements(description_text: str) -> tuple[list[str], list[str]]:
    """Deterministic, non-model extraction for offline/mock mode only -- splits bullet-like
    lines into mandatory vs. preferred buckets using explicit signal words. Not a substitute
    for the real combined call; exists so mock_extract_and_assess_fit can run fully offline in
    tests without a live call."""
    mandatory: list[str] = []
    preferred: list[str] = []
    preferred_signals = ("preferred", "nice to have", "nice-to-have", "a plus", "bonus")
    mandatory_signals = ("required", "must have", "minimum", "years of", "years' experience")
    for raw_line in (description_text or "").splitlines():
        line = raw_line.strip("-•*\t ").strip()
        if not line or len(line) > 160:
            continue
        lower = line.lower()
        if any(s in lower for s in preferred_signals):
            preferred.append(line)
        elif any(s in lower for s in mandatory_signals):
            mandatory.append(line)
    return mandatory, preferred


def mock_extract_and_assess_fit(
    profile: ExperienceProfile, listing_row: dict, description_text: str, facts: Optional[list[dict]] = None
) -> dict:
    """Offline counterpart to llm_extract_and_assess_fit -- heuristic extraction (no model
    call) feeding the same mock_assess_fit used by the non-combined path, so offline tests can
    exercise the combined cache/flow without a live call."""
    mandatory_reqs, preferred_reqs = _heuristic_extract_requirements(description_text)
    raw = {"mandatory_requirements": mandatory_reqs, "preferred_requirements": preferred_reqs}
    return mock_assess_fit(profile, listing_row, raw, facts=facts)


def assess_or_reuse_combined(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    listing_id: str,
    description_text: str,
    task_id: Optional[str] = None,
) -> tuple[dict, bool]:
    """Pilot-only entry point (Section 7, 2026-09-12): ONE model call does extraction AND
    assessment together, instead of a separate extraction call feeding assess_or_reuse's
    separate assessment call. Returns (assessment_dict, was_cached), same contract as
    assess_or_reuse. Cache key folds SEARCH_POLICY_VERSION into the schema-version component,
    so a change to the combined prompt/extraction policy invalidates only this cache, never
    assess_or_reuse's. Raises HeadlessCallFailed on any call failure -- callers decide whether
    to stop the run (quota-like) or skip just this listing."""
    listing_row = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
    schema_version = f"{ASSESSMENT_SCHEMA_VERSION}:{SEARCH_POLICY_VERSION}"
    cache_key = compute_cache_key(listing_row["content_hash"], _experience_state_hash(conn), schema_version=schema_version)
    cached = get_cached_assessment(conn, listing_id, cache_key)
    if cached:
        return _hydrate_cached_assessment(cached), True
    facts = experience_facts.get_approved_facts(conn)
    gaps = confirmed_gaps_module.get_confirmed_gaps(conn)
    if use_live_claude():
        assessment = llm_extract_and_assess_fit(conn, profile, listing_row, description_text, facts=facts, task_id=task_id)
    else:
        assessment = mock_extract_and_assess_fit(profile, listing_row, description_text, facts=facts)
    assessment = _apply_evidence_overrides(assessment, gaps)
    save_assessment(conn, listing_id, cache_key, assessment)
    return assessment, False
