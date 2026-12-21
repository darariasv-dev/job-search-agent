"""Feed screen (Release 1 app surface, 2026-09-13): the `jobs search` result rendered as a
one-person job board. Reads ONLY the persisted search snapshot + per-row flags in the
search state db (app.pipeline.search_cache) -- never data/agent.db, never a live board fetch
(Refresh is a background job owned by app.web.jobs). Every value shown is a field of the
search row itself; no profile or resume data reaches these templates.

The snapshot/flag/filter helpers live in sibling modules; they are resolved lazily and, when a
sibling hasn't landed yet, degrade to an empty feed / in-memory flags / identity filter so the
screen always renders.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.pipeline.records import SearchResult

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter()

TARGET_METROS = ("raleigh", "charlotte", "washington")

ROUTE_LABELS = {
    "native_form": "Apply on site",
    "requires_account": "Needs account",
    "login_walled": "Needs account",
    "email": "Email",
    "redirect": "Redirect",
}

# Degraded-mode flag store, used only while app.pipeline.search_cache lacks the sibling's
# get_feed_flags/set_feed_flag; process-local, never persisted.
_FALLBACK_FLAGS: dict[str, str] = {}


def _state_conn():
    from app.pipeline import search_cache

    return search_cache.get_connection()


def _snapshot(conn) -> tuple[list[SearchResult], dict]:
    from app.pipeline import search_cache

    loader = getattr(search_cache, "load_feed_snapshot", None)
    if loader is None:
        return [], {}
    rows, meta = loader(conn)
    return list(rows or []), dict(meta or {})


def _flags(conn) -> dict[str, str]:
    from app.pipeline import search_cache

    getter = getattr(search_cache, "get_feed_flags", None)
    if getter is None:
        return dict(_FALLBACK_FLAGS)
    return dict(getter(conn) or {})


def _set_flag(conn, canonical_url: str, flag: Optional[str]) -> None:
    from app.pipeline import search_cache

    setter = getattr(search_cache, "set_feed_flag", None)
    if setter is None:
        if flag is None:
            _FALLBACK_FLAGS.pop(canonical_url, None)
        else:
            _FALLBACK_FLAGS[canonical_url] = flag
        return
    setter(conn, canonical_url, flag)


def _load_filters() -> dict:
    try:
        from app.tools import policy_files

        loader = getattr(policy_files, "load_search_filters", None)
        return dict(loader() or {}) if loader else {}
    except Exception:
        return {}


def _apply_filters(rows: list[SearchResult], filters: dict) -> list[SearchResult]:
    try:
        from app.web import filters as filters_module

        apply = getattr(filters_module, "apply_filters", None)
        return list(apply(rows, filters)) if apply else rows
    except Exception:
        return rows


def _description(conn, row: SearchResult) -> Optional[str]:
    if row.description_text:
        return row.description_text
    from app.pipeline import search_cache

    return search_cache.get_cached_job_detail(conn, row.canonical_url, ttl_hours=10**6)


def route_label(route: str) -> str:
    return ROUTE_LABELS.get(route or "", "Route ?")


def signal_label(row: SearchResult) -> str:
    if row.has_domain_signal:
        return "AI"
    if row.is_ai_native:
        return "AI-native"
    return "no-signal" if row.description_available else "?"


def family_label(row: SearchResult) -> str:
    return f"{row.family}+adj" if row.is_adjacent else (row.family or "?")


def salary_label(row: SearchResult) -> str:
    if row.salary_min or row.salary_max:
        return f"${row.salary_min or 0:,}-${row.salary_max or 0:,}"
    return "not listed"


def posted_label(row: SearchResult) -> str:
    if row.posted_at:
        return row.posted_at[:10]
    if row.age_days is not None:
        if row.age_is_approximate and row.age_days > 30:
            return "30+d ago"
        return f"~{row.age_days}d ago" if row.age_is_approximate else f"{row.age_days}d ago"
    return "date unknown"


def is_local(row: SearchResult) -> bool:
    return (row.metro or "") in TARGET_METROS and not (row.location_label or "").lower().startswith("remote")


def _sort_newest_first(rows: list[SearchResult]) -> list[SearchResult]:
    return sorted(rows, key=lambda r: (r.age_days is None, r.age_days if r.age_days is not None else 0))


def visible_rows(conn) -> tuple[list[SearchResult], dict, dict[str, str]]:
    rows, meta = _snapshot(conn)
    flags = _flags(conn)
    rows = [r for r in rows if flags.get(r.canonical_url) != "hidden"]
    rows = _apply_filters(rows, _load_filters())
    return _sort_newest_first(rows), meta, flags


def _row_view(row: SearchResult, flags: dict[str, str]) -> dict:
    return {
        "row": row,
        "family": family_label(row),
        "signal": signal_label(row),
        "route": route_label(row.route),
        "salary": salary_label(row),
        "posted": posted_label(row),
        "location": row.location_label or row.metro or "",
        "saved": flags.get(row.canonical_url) == "saved",
        "link_q": quote(row.canonical_url, safe=""),
    }


def _rows_context(request: Request, conn) -> dict:
    rows, meta, flags = visible_rows(conn)
    local_present = any(is_local(r) for r in rows)
    return {
        "request": request,
        "cards": [_row_view(r, flags) for r in rows],
        "meta": meta,
        "row_count": len(rows),
        "local_present": local_present,
        "local_top_titles": list(meta.get("local_top_titles") or []),
    }


@router.get("/feed", response_class=HTMLResponse)
def feed_index(request: Request):
    conn = _state_conn()
    try:
        ctx = _rows_context(request, conn)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "feed/index.html", ctx)


@router.get("/feed/rows", response_class=HTMLResponse)
def feed_rows(request: Request):
    conn = _state_conn()
    try:
        ctx = _rows_context(request, conn)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "feed/rows.html", ctx)


def _find_row(conn, link: str) -> Optional[SearchResult]:
    rows, _meta = _snapshot(conn)
    for r in rows:
        if r.canonical_url == link:
            return r
    return None


@router.get("/feed/posting", response_class=HTMLResponse)
def feed_posting(request: Request, link: str = Query(...)):
    conn = _state_conn()
    try:
        row = _find_row(conn, link)
        if row is None:
            return templates.TemplateResponse(
                request, "feed/posting.html", {"request": request, "view": None, "link": link}, status_code=404
            )
        flags = _flags(conn)
        view = _row_view(row, flags)
        view["description"] = _description(conn, row)
        view["todos"] = list(row.todos or [])
        view["hidden"] = flags.get(row.canonical_url) == "hidden"
    finally:
        conn.close()
    return templates.TemplateResponse(request, "feed/posting.html", {"request": request, "view": view, "link": link})


@router.post("/feed/hide", response_class=HTMLResponse)
def feed_hide(request: Request, link: str = Form(...)):
    conn = _state_conn()
    try:
        _set_flag(conn, link, "hidden")
        ctx = _rows_context(request, conn)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "feed/rows.html", ctx)


@router.post("/feed/save", response_class=HTMLResponse)
def feed_save(request: Request, link: str = Form(...)):
    conn = _state_conn()
    try:
        flags = _flags(conn)
        _set_flag(conn, link, None if flags.get(link) == "saved" else "saved")
        ctx = _rows_context(request, conn)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "feed/rows.html", ctx)


# ---------------------------------------------------------------------------
# Release 2 (DECIDE) -- S2.1 match panel, S2.2 answers
# ---------------------------------------------------------------------------

def _overridden_for_draft(result: dict) -> bool:
    """A band_unclear or skip_recommended result the user recorded a per-listing override for
    (`jobs override`) is draftable from the app too -- same rule as commands.draft_listing."""
    from app.pipeline import overrides

    kind = {"band_unclear": overrides.KIND_YEARS_GATE, "skip_recommended": overrides.KIND_SKIP_RECOMMENDED}.get(result.get("status"))
    return bool(kind and result.get("canonical_url") and overrides.get(result["canonical_url"], kind))


STATUS_LABELS = {
    "eligible": ("Eligible", "bg-green-100 text-green-800"),
    "apply_with_gaps": ("Apply with gaps", "bg-amber-100 text-amber-800"),
    "needs_input": ("Needs your input", "bg-blue-100 text-blue-800"),
    "needs_clarification": ("Needs your input", "bg-blue-100 text-blue-800"),
    "band_unclear": ("Needs your input", "bg-blue-100 text-blue-800"),
    "skip_recommended": ("Skip recommended", "bg-orange-100 text-orange-800"),
    "ineligible": ("Not eligible", "bg-red-100 text-red-800"),
    "not_assessed": ("Not assessed", "bg-gray-100 text-gray-700"),
    "listing_not_found": ("Listing not found", "bg-gray-100 text-gray-700"),
    "refused_no_live_claude": ("Assess refused (live mode off)", "bg-gray-100 text-gray-700"),
}

STATE_CLASSES = {
    "supported": "bg-green-100 text-green-800",
    "undocumented": "bg-amber-100 text-amber-800",
    "confirmed_absent": "bg-red-100 text-red-800",
}


def _requirement_diff(latest: dict, previous: Optional[dict]) -> list[dict]:
    """What moved between the two most recent stored assessments: status, score, each gate's
    pass/fail, and every requirement whose state changed (matched by text)."""
    if not previous:
        return []
    new, old = latest.get("result") or {}, previous.get("result") or {}
    moved = []
    if old.get("status") != new.get("status"):
        moved.append({"text": "status", "before": old.get("status"), "after": new.get("status")})
    if old.get("score") != new.get("score"):
        moved.append({"text": "score", "before": old.get("score"), "after": new.get("score")})
    old_gates = {g["name"]: g.get("passed") for g in old.get("gates", [])}
    for g in new.get("gates", []):
        if g["name"] in old_gates and old_gates[g["name"]] != g.get("passed"):
            moved.append({"text": f"gate: {g['name']}", "before": "pass" if old_gates[g["name"]] else "FAIL",
                          "after": "pass" if g.get("passed") else "FAIL"})
    # Requirement texts are model paraphrases that drift between runs ("skills /" vs "skills
    # and"); compare on normalized text so a re-assess diff shows real state moves, not
    # rewording.
    from app.pipeline.stages import _normalize_gap_text as _norm

    before = {_norm(r["text"]): r["state"] for r in old.get("requirements", [])}
    for r in new.get("requirements", []):
        prior = before.get(_norm(r["text"]))
        if prior is not None and prior != r["state"]:
            moved.append({"text": r["text"], "before": prior, "after": r["state"]})
    return moved


def match_context(conn, row: SearchResult) -> dict:
    from app.pipeline import answers as answers_module
    from app.pipeline import search_cache

    latest = search_cache.load_assessment_by_link(conn, row.canonical_url)
    previous = search_cache.load_previous_assessment(conn, row.canonical_url) if latest else None
    fact_text = answers_module.fact_statements_by_display_id()
    ctx: dict = {"latest": latest, "hard_gate_failed": False, "gates": [], "requirements": [],
                 "questions": [], "moved": [], "status_label": "", "status_class": "",
                 "score": None, "arithmetic": "", "assessment_id": None, "assessed_at": None}
    if not latest:
        return ctx
    result = latest.get("result") or {}
    assessment = result.get("assessment") or {}
    gates = result.get("gates") or []
    ctx.update(
        assessment_id=latest["id"],
        assessed_at=latest["assessed_at"],
        hard_gate_failed=any(not g.get("passed") for g in gates),
        gates=gates,
        requirements=[{**r, "state_class": STATE_CLASSES.get(r.get("state"), ""),
                       "facts": [{"id": fid, "text": fact_text.get(fid, "")} for fid in (r.get("fact_ids") or [])]}
                      for r in result.get("requirements") or []],
        questions=answers_module.open_questions(latest),
        moved=_requirement_diff(latest, previous),
        score=result.get("score"),
        arithmetic=assessment.get("arithmetic") or "",
    )
    label, klass = STATUS_LABELS.get(result.get("status") or "", (result.get("status") or "?", "bg-gray-100 text-gray-700"))
    ctx.update(status_label=label, status_class=klass, status=result.get("status"))
    # Release 2 (S2.4): a drafted package rides on the same stored result.
    package = result.get("draft_package") or None
    ctx.update(
        can_draft=result.get("status") in ("eligible", "apply_with_gaps") or _overridden_for_draft(result),
        draft_allow_flag=result.get("status") == "apply_with_gaps",
        draft_status=result.get("draft_status"),
        draft_package=package,
        render=result.get("render") or {},
        draft_download=(quote(package["resume_path"], safe="") if package and package.get("resume_path") else None),
    )
    return ctx


@router.get("/feed/draft/download")
def feed_draft_download(path: str = Query(...)):
    """Serves a rendered draft .docx -- only from data/pipeline/drafts/, never an arbitrary path."""
    from fastapi.responses import FileResponse

    from app.pipeline import docx_render

    target = Path(path).resolve()
    root = docx_render.DRAFTS_DIR.resolve()
    if root not in target.parents or not target.is_file() or target.suffix != ".docx":
        return HTMLResponse("not a draft file", status_code=404)
    return FileResponse(str(target), filename=target.name,
                        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


@router.get("/feed/match", response_class=HTMLResponse)
def feed_match(request: Request, link: str = Query(...), note: str = Query("")):
    from app.web import jobs as jobs_module

    conn = _state_conn()
    try:
        row = _find_row(conn, link)
        if row is None:
            return HTMLResponse("<div class='text-sm text-gray-500'>Posting not in the current feed.</div>", status_code=404)
        ctx = match_context(conn, row)
    finally:
        conn.close()
    ctx.update(request=request, link=link, link_q=quote(link, safe=""), note=note,
               running=jobs_module.running_job("assess"))
    return templates.TemplateResponse(request, "feed/match.html", ctx)


@router.post("/feed/answer", response_class=HTMLResponse)
def feed_answer(request: Request, link: str = Form(...), n: int = Form(...), text: str = Form(""),
                action: str = Form(...)):
    """The only two actions on a question box: "true" records an approved fact, "gap" a
    confirmed gap. Re-renders the match panel with a note; the score changes only after
    Re-assess (one model call), never here."""
    from app.pipeline import answers as answers_module

    conn = _state_conn()
    try:
        try:
            outcome = answers_module.record_answer(conn, link, n, text, gap=(action == "gap"))
            note = ("Recorded as an approved fact" if outcome["recorded"] == "fact" else "Recorded as a confirmed gap") \
                + f" for question {n}. Re-assess to see what moved."
        except (LookupError, ValueError) as exc:
            note = f"Not recorded: {exc}"
        except Exception as exc:  # denylist hit -- never stored, said plainly
            note = f"Not recorded: {type(exc).__name__}"
        row = _find_row(conn, link)
        ctx = match_context(conn, row) if row else {}
    finally:
        conn.close()
    from app.web import jobs as jobs_module

    ctx.update(request=request, link=link, link_q=quote(link, safe=""), note=note,
               running=jobs_module.running_job("assess"))
    return templates.TemplateResponse(request, "feed/match.html", ctx)
