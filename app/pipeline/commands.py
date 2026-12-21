"""Per-listing commands: `assess <link>` and `draft <link>`.

The `search` command produces rows identified by their official link; before this module
the only way to act on one was `--live --assess-first "Employer|Title"`, which rediscovers
every registered board and takes the top N -- a search row was a dead end. These functions
apply the FULL gates (screen -> fetch -> assess_live -> draft) to exactly one listing, reusing
app.pipeline.stages end to end: the only model call is the single assess_live call, made only
when AGENT_USE_LIVE_CLAUDE=1. Never imports form_filler/submission/browser_automation --
everything here stops before any fill.
"""
from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Optional

from harness_core import ledger as harness_ledger

from app.pipeline import boards_registry, cache as cache_module, funnel, loaders, stages
from app.pipeline.records import ListingRef
from app.pipeline.scoring import STATUS_APPLY_WITH_GAPS, STATUS_ELIGIBLE
from app.tools import candidate_profile, job_boards, role_taxonomy
from app.workers.intake import ExperienceProfile

STATUS_REFUSED_NO_LIVE_CLAUDE = "refused_no_live_claude"
STATUS_LISTING_NOT_FOUND = "listing_not_found"
STATUS_NOT_ASSESSED = "not_assessed"
STATUS_DRAFT_REQUIRES_USER_DECISION = "draft_requires_user_decision"
STATUS_DRAFTED = "drafted"
STATUS_NOT_DRAFTABLE = "not_draftable"

SCORING_POLICY_PATH = Path("policy/scoring_policy.v4.json")

_GREENHOUSE_RE = re.compile(r"greenhouse\.io/([^/]+)/jobs/\d+")
_LEVER_RE = re.compile(r"jobs\.lever\.co/([^/]+)/")
_ASHBY_RE = re.compile(r"jobs\.ashbyhq\.com/([^/]+)/")
_WORKDAY_RE = re.compile(r"https?://(([^./]+)\.wd\d+\.myworkdayjobs\.com)/en-US/([^/]+)/")


def parse_listing_url(canonical_url: str) -> Optional[tuple[str, str]]:
    """(provider, board_token) as registered in data/boards.yaml, from a listing's official
    link -- Workday's token is the full `<host>/<tenant>/<site>` form the registry uses."""
    url = canonical_url or ""
    m = _GREENHOUSE_RE.search(url)
    if m:
        return "greenhouse", m.group(1)
    m = _LEVER_RE.search(url)
    if m:
        return "lever", m.group(1)
    m = _ASHBY_RE.search(url)
    if m:
        return "ashby", m.group(1)
    m = _WORKDAY_RE.search(url)
    if m:
        host, tenant, site = m.group(1), m.group(2), m.group(3)
        return "workday", f"{host}/{tenant}/{site}"
    return None


def _find_in_cached_boards(canonical_url: str, cache_conn) -> Optional[ListingRef]:
    """The ListingRef whose canonical link is exactly `canonical_url`, from any board the
    `search` command has cached (any age -- this only identifies the listing; assess
    re-checks it live). None if no cached board carries it."""
    rows = cache_conn.execute("SELECT provider, board_token, listings_json FROM board_cache").fetchall()
    for row in rows:
        for ref in stages._raw_listings_to_refs(json.loads(row["listings_json"]), row["board_token"], provider=row["provider"]):
            if ref.canonical_url == canonical_url:
                return ref
    return None


def resolve_listing(canonical_url: str, cache_conn, fetch_if_uncached: bool = True) -> Optional[ListingRef]:
    """Finds the ListingRef for one official link from the `search` command's board cache
    (app.pipeline.search_cache); on a cache miss fetches ONLY that one board live. Never
    rediscovers the whole registry."""
    from app.pipeline import search_cache

    parsed = parse_listing_url(canonical_url)
    if parsed is None:
        # A link on the employer's own careers site (e.g. Cloudworks's ?gh_jid= pages) names
        # no board -- find it among the boards `search` already cached instead.
        return _find_in_cached_boards(canonical_url, cache_conn)
    provider, token = parsed
    cached = search_cache.get_cached_board(cache_conn, provider, token)
    if cached is not None:
        listings = cached[2]
    elif fetch_if_uncached:
        fetcher_name = stages._PROVIDER_STATUS_FETCHERS.get(provider)
        if fetcher_name is None:
            return None
        result = getattr(job_boards, fetcher_name)(token)
        search_cache.save_cached_board(cache_conn, provider, token, result.status, result.http_status, result.listings)
        listings = result.listings
    else:
        return None
    for ref in stages._raw_listings_to_refs(listings, token, provider=provider):
        if ref.canonical_url == canonical_url:
            return ref
    # A board registered under a search-scoped token (e.g. Workday "...?q=Product Manager")
    # is cached under that token, not the bare one the link parses to.
    return _find_in_cached_boards(canonical_url, cache_conn)


def build_context_for_listing(run_dir: Path, ref: ListingRef) -> Optional[dict]:
    """Everything scripts/run_pipeline.py::_build_live_context sets up (real profile seed,
    per-run ledger with real facts + confirmed gaps seeded, taxonomy hash, scoring policy v3)
    WITHOUT the 66-board discovery pass -- screens exactly [ref] instead."""
    from app.db.connection import init_db
    from app.tools.confirmed_gaps_seed import confirmed_gaps_hash as _confirmed_gaps_hash
    from app.tools.confirmed_gaps_seed import seed_pilot_gaps
    from app.tools.experience_seed import seed_pilot_facts
    from app.workers import confirmed_gaps as confirmed_gaps_module
    from app.workers import experience_facts

    profile_seed = candidate_profile.load_profile_seed()
    if profile_seed is None:
        return None
    profile = ExperienceProfile(
        resume_text=profile_seed["resume_text"],
        state_of_residence=profile_seed["state_of_residence"],
        max_office_days_per_week=profile_seed["max_office_days_per_week"],
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    ledger_conn = init_db(run_dir / "ledger.db")
    seed_pilot_facts(ledger_conn)
    facts = experience_facts.get_approved_facts(ledger_conn)
    seed_pilot_gaps(ledger_conn)
    gaps = confirmed_gaps_module.get_confirmed_gaps(ledger_conn)

    taxonomy = role_taxonomy.load_taxonomy()
    screened = stages.screen([ref], profile, ai_native_map=boards_registry.load_ai_native_map())
    return {
        "profile": profile,
        "ledger_conn": ledger_conn,
        "facts_by_id": loaders.facts_by_id_from_fixture(facts),
        "real_facts_hash": loaders.facts_hash(facts),
        "real_confirmed_gaps_hash": _confirmed_gaps_hash(gaps),
        "taxonomy_hash": taxonomy.content_hash if taxonomy else "",
        "scoring_policy": json.loads(SCORING_POLICY_PATH.read_text()),
        "screened": screened[0],
    }


def _persist(cache_conn, canonical_url: str, result: dict) -> dict:
    """Store a result (including a not_assessed one, with its reject_reason) so the app's
    match panel can say WHY nothing was assessed instead of showing "Not assessed yet"."""
    from app.pipeline import search_cache

    result["assessment_id"] = search_cache.save_assessment_result(cache_conn, canonical_url, result)
    return result


def _question_for(requirement_text: str) -> str:
    text = requirement_text.strip().rstrip(".")
    return f"Do you have {text[0].lower() + text[1:]}?"


def _write_jsonl(path: Path, records: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for r in records:
            f.write(json.dumps(dataclasses.asdict(r), default=str) + "\n")


# Only these prove a posting is gone. harness_core.evidence.check_open_status calls ANY
# non-200 "closed" -- right for draft()'s last-moment gate, too strict here: a 403 bot block,
# 429 rate limit or 5xx outage is "can't tell", never "closed" (review finding, 2026-09-28).
_PROOF_OF_CLOSURE_HTTP = (404, 410)


def _classify_pre_assess_evidence(evidence):
    """Closed only on 404/410 or the error-redirect marker; any other non-200 -> unknown."""
    if evidence.open_status != stages.OPEN_STATUS_CLOSED:
        return evidence
    redirected_to_error = any(stages._ERROR_REDIRECT_MARKER in (hop or "") for hop in (evidence.redirect_chain or [evidence.final_url]))
    if evidence.http_status in _PROOF_OF_CLOSURE_HTTP or redirected_to_error:
        return evidence
    return dataclasses.replace(evidence, open_status=stages.OPEN_STATUS_UNKNOWN)


def _pre_assess_liveness(canonical_url: str):
    """Seam for assess_listing's live re-check -- the offline suite's conftest replaces it
    so no test ever makes a real request."""
    return _classify_pre_assess_evidence(stages.reverify_open_status(canonical_url))


def assess_listing(canonical_url: str, run_dir: Path, cache_conn, _ctx_out: Optional[dict] = None) -> dict:
    """Full gates on ONE listing. Returns a dict with keys: status, canonical_url, employer,
    title, score, screen_decision, reject_reason, gates, requirements, questions
    (undocumented mandatory requirements as plain questions for the user), call_failures,
    skipped_unresolved_eligibility, demotions, assessment (the Assessment as a dict, or None).
    `_ctx_out`, when given, receives the built context under "ctx" so draft_listing can reuse
    the same ledger/facts instead of re-resolving and re-seeding a second copy."""
    from app.tools.live_mode import use_live_claude

    base = {"canonical_url": canonical_url, "questions": [], "gates": [], "requirements": [],
            "call_failures": [], "skipped_unresolved_eligibility": [], "demotions": [], "assessment": None,
            "score": None, "employer": None, "title": None, "screen_decision": None, "reject_reason": None}
    if not use_live_claude():
        return {**base, "status": STATUS_REFUSED_NO_LIVE_CLAUDE}
    ref = resolve_listing(canonical_url, cache_conn)
    if ref is None:
        return {**base, "status": STATUS_LISTING_NOT_FOUND}
    ctx = build_context_for_listing(run_dir, ref)
    if ctx is None:
        return {**base, "status": "no_profile_seed", "employer": ref.employer, "title": ref.title}
    if _ctx_out is not None:
        _ctx_out["ctx"] = ctx
    screened = ctx["screened"]
    base.update(employer=ref.employer, title=ref.title, screen_decision=screened.screen_decision,
                reject_reason=screened.reject_reason)
    if screened.screen_decision == "reject":
        return _persist(cache_conn, canonical_url, {**base, "status": STATUS_NOT_ASSESSED})

    # Liveness before spend (2026-09-28, career-ops port): a live, uncached status/redirect
    # re-check of the posting BEFORE the fetch and the model call, not only before draft().
    # Zero tokens. Closed -> stop here; unknown -> proceed with a warning (never asserted
    # either way). Posting age needs nothing here: screen() above already rejects a posting
    # older than verification.max_posting_age_days().
    evidence = _pre_assess_liveness(canonical_url)
    base["open_status"] = evidence.open_status
    base["warnings"] = []
    if evidence.open_status == stages.OPEN_STATUS_CLOSED:
        # Never let a closed posting's funnel row bury a submission or a recorded outcome
        # (it would become the latest state and suppress follow-ups / the outcome report).
        funnel_conn = funnel.get_connection()
        latest = funnel.latest_state(funnel_conn, ref.employer, ref.title)
        if latest is None or latest["to_state"] not in ("submitted", *funnel.OUTCOME_STATES):
            funnel.record_transition(
                funnel_conn, ref.employer, ref.title, to_state="closed_on_reverify",
                from_state="discovered", provider=ref.provider, board_token=ref.board_token,
            )
        base.update(screen_decision="closed", reject_reason=(
            f"posting closed on live re-check (http {evidence.http_status}, final url {evidence.final_url})"))
        return _persist(cache_conn, canonical_url, {**base, "status": STATUS_NOT_ASSESSED})
    if evidence.open_status != stages.OPEN_STATUS_OPEN:
        base["warnings"].append("could not confirm the posting is still open (live re-check inconclusive)")

    fetched = stages.fetch_live([screened])
    provider_report: dict = {}
    assessments, demotions, call_failures, skipped = stages.assess_live(
        ctx["ledger_conn"], fetched, ctx["profile"], ctx["facts_by_id"], ctx["scoring_policy"],
        scoring_policy_version=ctx["scoring_policy"]["version"], taxonomy_hash=ctx["taxonomy_hash"],
        facts_hash=ctx["real_facts_hash"], confirmed_gaps_hash=ctx["real_confirmed_gaps_hash"],
        # The assessment cache is app.pipeline.cache's own db -- `cache_conn` here is the
        # SEARCH cache (listing resolution only), never reused for assessments.
        cache_conn=cache_module.get_connection(),
        max_assessments=1,
        report=provider_report,
    )
    _write_jsonl(run_dir / "assessments.jsonl", assessments)
    base.update(call_failures=call_failures, skipped_unresolved_eligibility=skipped, demotions=demotions,
                route=provider_report.get("route"), provider_escalation=provider_report.get("provider_escalation"),
                provider_demotion_rates=provider_report.get("provider_demotion_rates") or [],
                usage_by_provider=harness_ledger.usage_by_provider(ctx["ledger_conn"]))
    if not assessments:
        fetched_job = fetched[0] if fetched else None
        if fetched_job is not None and fetched_job.screen_decision == "reject":
            base.update(screen_decision="reject", reject_reason=fetched_job.reject_reason)
        return _persist(cache_conn, canonical_url, {**base, "status": STATUS_NOT_ASSESSED})
    a = assessments[0]
    a_dict = dataclasses.asdict(a)
    questions = [_question_for(r.text) for r in a.requirements if r.kind == "must" and r.state == "undocumented"]
    funnel.record_transition(
        funnel.get_connection(), a.employer, a.title, to_state=f"assessed_{a.status}",
        from_state="discovered", provider=a.provider, board_token=a.board_token,
    )
    result = {**base, "status": a.status, "score": a.score, "gates": a_dict["gates"],
              "requirements": a_dict["requirements"], "questions": questions, "assessment": a_dict}
    # Release 2 (S2.1/S2.2): persist the result in the search state db so the app's match
    # panel can render it, `answer <id> <n>` can find its questions, and a re-assess can be
    # diffed against it. `cache_conn` IS the search state db.
    from app.pipeline import search_cache

    result["assessment_id"] = search_cache.save_assessment_result(cache_conn, canonical_url, result)
    return result


def draft_listing(canonical_url: str, run_dir: Path, cache_conn, allow_with_gaps: bool = False) -> dict:
    """assess_listing, then draft ONLY for exactly STATUS_ELIGIBLE. STATUS_APPLY_WITH_GAPS
    returns status "draft_requires_user_decision" with `gaps` listed and drafts nothing
    unless allow_with_gaps=True; band_unclear/needs_input/ineligible are never drafted.
    Adds keys: draft_status, gaps, draft_package (DraftPackage as a dict, or None). Stops
    before any form fill."""
    ctx_holder: dict = {}
    result = assess_listing(canonical_url, run_dir, cache_conn, _ctx_out=ctx_holder)
    result.update(draft_status=STATUS_NOT_DRAFTABLE, gaps=[], draft_package=None)
    status = result["status"]
    gaps = [r["text"] for r in result["requirements"] if r["kind"] == "must" and r["state"] == "undocumented"]
    result["gaps"] = gaps
    if status == STATUS_APPLY_WITH_GAPS and not allow_with_gaps:
        result["draft_status"] = STATUS_DRAFT_REQUIRES_USER_DECISION
        return result
    # Release 3 (2026-09-13): a band_unclear listing is draftable ONLY with a recorded
    # per-listing user override (app.pipeline.overrides) -- never by default.
    from app.pipeline import overrides
    from app.pipeline.scoring import STATUS_BAND_UNCLEAR, STATUS_SKIP_RECOMMENDED
    result["override"] = overrides.get(canonical_url, overrides.KIND_YEARS_GATE)
    band_unclear_overridden = status == STATUS_BAND_UNCLEAR and result["override"] is not None
    # Scoring policy v4: skip_recommended is draftable ONLY with the user's own recorded
    # per-listing override, same shape as band_unclear above.
    skip_override = overrides.get(canonical_url, overrides.KIND_SKIP_RECOMMENDED) if status == STATUS_SKIP_RECOMMENDED else None
    if skip_override is not None:
        result["override"] = skip_override
    if status not in (STATUS_ELIGIBLE, STATUS_APPLY_WITH_GAPS) and not band_unclear_overridden and skip_override is None:
        return result

    # Reuse the context the assessment was built on -- re-resolving and re-seeding would
    # write a second copy of every fact/gap into the same run ledger.
    ctx = ctx_holder.get("ctx")
    if ctx is None or result.get("assessment") is None:
        return result
    assessment = stages._assessment_from_dict(result["assessment"])
    package = stages.draft(ctx["ledger_conn"], assessment, ctx["facts_by_id"])
    _write_jsonl(run_dir / "draft.jsonl", [package])
    package_dict = dataclasses.asdict(package)
    result["render"] = _render_docx(ctx, package, package_dict)
    package_dict["quality_checklist"] = _quality_checklist(ctx, assessment, package_dict)
    package_dict["answers"] = {**(package_dict.get("answers") or {}), **_package_extras(cache_conn, canonical_url)}
    funnel.record_transition(
        funnel.get_connection(), package.employer, package.title, to_state="drafted",
        from_state=f"assessed_{status}", provider=package.provider, board_token=package.board_token,
    )
    result.update(draft_status=STATUS_DRAFTED, draft_package=package_dict)
    # Persist the drafted result as the listing's latest stored assessment so the app's
    # match panel can show the package (bullets, lint, open-status, .docx path).
    from app.pipeline import search_cache

    result["assessment_id"] = search_cache.save_assessment_result(cache_conn, canonical_url, result)
    return result


def _quality_checklist(ctx: dict, assessment, package_dict: dict) -> dict:
    """User spec 2026-09-13: deterministic resume quality checklist on the rendered draft --
    ATS structure, requirement-keyword alignment, company-signal terms, bullet craft. Zero
    model calls; flags only, never edits content. Runs even when the render was skipped or
    blocked (structural checks then report 'no rendered file')."""
    from app.pipeline import docx_render, quality_checklist

    resume_path = package_dict.get("resume_path")
    return quality_checklist.run_checklist(
        Path(resume_path) if resume_path else None, docx_render.BASE_RESUME_PATH,
        [dataclasses.asdict(r) for r in assessment.requirements], package_dict.get("bullet_provenance") or [],
        ctx["facts_by_id"], assessment.description_text or "",
    )


def _package_extras(cache_conn, canonical_url: str) -> dict:
    """Release 2 (S2.5): what the package carries besides the resume -- the route and the
    user's to-dos for this posting (from the search snapshot row) and the answer-library
    values on file (read-only from data/agent.db; missing db -> empty). Never a model call."""
    import sqlite3

    from app.pipeline import onboarding, search_cache

    route, todos = "", []
    try:
        rows, _meta = search_cache.load_feed_snapshot(cache_conn)
        for r in rows:
            if r.canonical_url == canonical_url:
                route, todos = r.route, list(r.todos or [])
                break
    except Exception:
        pass
    library: dict = {}
    db = Path("data/agent.db")
    if db.exists():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            library = {k: v for k, v in onboarding.current_answers(conn).items() if v}
            conn.close()
        except sqlite3.Error:
            library = {}
    return {"route": route, "todos": todos, "answers_library": library,
            "answers_library_count": f"{len(library)}/{len(onboarding.FIELDS)}"}


def _render_docx(ctx: dict, package, package_dict: dict) -> dict:
    """Release 2 (S2.4): write the draft into the user's own resume layout when
    profile/resume_base.docx exists. The rendered TEXT is denylist-scanned; a hit deletes the
    file and marks the package BLOCKED (never a silently-shipped disclosure). Zero model calls.
    Returns a small dict for the caller's output; sets package_dict["resume_path"] on success."""
    from app.pipeline import docx_render
    from app.tools import redaction

    base = docx_render.BASE_RESUME_PATH
    if not base.exists():
        return {"skipped": f"no {base} -- upload it on the Profile page; the draft's bullets are in draft.jsonl"}
    rendered = docx_render.render_draft_docx(
        base, package_dict.get("bullet_provenance") or [], ctx["facts_by_id"], package.employer, package.title,
        out_dir=docx_render.DRAFTS_DIR,  # resolved at call time, never an import-bound default
    )
    text = docx_render.rendered_text(rendered.path)
    try:
        redaction.scan_and_raise(ctx["ledger_conn"], text, "rendered resume")
    except redaction.ConfidentialityDisclosureDetected as exc:
        rendered.path.unlink(missing_ok=True)
        package_dict["lint_result"] = f"BLOCKED: rendered resume hit the confidentiality denylist -- {exc}"
        return {"blocked": str(exc), "layout_preserved": rendered.layout_preserved}
    package_dict["resume_path"] = str(rendered.path)
    return {"path": str(rendered.path), "layout_preserved": rendered.layout_preserved,
            "bullets_placed": rendered.bullets_placed, "bullets_appended_to_summary": rendered.bullets_appended_to_summary,
            "roles_seen": rendered.roles_seen, "notes": rendered.notes}
