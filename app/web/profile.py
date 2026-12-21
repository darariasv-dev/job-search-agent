"""Profile page (Release 2, DECIDE): the user's own inputs in one place -- the resume file,
the approved facts (approve / edit / strike), pending candidate facts, and the seven
answer-library fields with the ones required before any submission marked first.

Write paths, and only these: profile/resume_base.docx (the upload), data/approved_experience_
facts.json and data/approved_experience_facts.candidates.json via app.tools.experience_seed,
and data/agent.db's approved_answers via app.pipeline.onboarding -> answer_library.save_answer.
Every free-text value is denylist-scanned before it is stored. Nothing here renders the resume
text or any secret.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.pipeline import onboarding
from app.tools import experience_seed

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
router = APIRouter()

RESUME_PATH = Path("profile/resume_base.docx")
CANDIDATES_PATH = Path("data/approved_experience_facts.candidates.json")
MAX_RESUME_BYTES = 5 * 1024 * 1024
_DOCX_MAGIC = b"PK\x03\x04"


def _agent_conn():
    from app.db.connection import init_db

    return init_db()


def _scan(text: str) -> None:
    from app.pipeline import answers

    answers._scan_denylist(text)


def resume_info(path: Optional[Path] = None) -> dict:
    path = path if path is not None else RESUME_PATH
    label = f"profile/{path.name}"  # never the absolute path -- the page shows where in the repo it lives
    if not path.exists():
        return {"present": False, "path": label}
    st = path.stat()
    return {"present": True, "path": label, "bytes": st.st_size,
            "modified": date.fromtimestamp(st.st_mtime).isoformat()}


def _facts_view(path: Optional[Path] = None) -> list[dict]:
    facts = experience_seed.load_seed_facts(path if path is not None else experience_seed.DEFAULT_PATH)
    return [{"index": i, "display_id": f"EXP-{i + 1:03d}", "fact": f} for i, f in enumerate(facts)]


def _candidates(path: Optional[Path] = None) -> list[dict]:
    path = path if path is not None else CANDIDATES_PATH
    if not path.exists():
        return []
    facts = experience_seed.load_seed_facts(path)
    return [{"index": i, "fact": f} for i, f in enumerate(facts)]


def _context(request: Request, note: str = "", errors: Optional[dict] = None) -> dict:
    conn = _agent_conn()
    try:
        answers = onboarding.current_answers(conn)
        status = onboarding.status(conn)
    finally:
        conn.close()
    fields = [{"field": f, "value": answers.get(f.meaning) or "",
               "missing_required": f.required_for_submission and not answers.get(f.meaning),
               "error": (errors or {}).get(f.meaning, "")} for f in onboarding.FIELDS]
    return {"request": request, "resume": resume_info(), "fields": fields, "status": status,
            "facts": _facts_view(), "candidates": _candidates(), "note": note}


@router.get("/profile", response_class=HTMLResponse)
def profile_index(request: Request, note: str = ""):
    return templates.TemplateResponse(request, "profile/index.html", _context(request, note=note))


@router.post("/profile/resume")
async def profile_resume(file: UploadFile = File(...)):
    name = (file.filename or "").lower()
    data = await file.read()
    if not name.endswith(".docx") or not data.startswith(_DOCX_MAGIC):
        return RedirectResponse("/profile?note=Not+saved%3A+the+resume+must+be+a+.docx+file", status_code=303)
    if len(data) > MAX_RESUME_BYTES:
        return RedirectResponse("/profile?note=Not+saved%3A+file+larger+than+5+MB", status_code=303)
    RESUME_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESUME_PATH.write_bytes(data)
    return RedirectResponse("/profile?note=Resume+saved+to+profile%2Fresume_base.docx", status_code=303)


@router.post("/profile/answers", response_class=HTMLResponse)
async def profile_answers(request: Request):
    form = await request.form()
    conn = _agent_conn()
    errors: dict[str, str] = {}
    saved = 0
    try:
        for f in onboarding.FIELDS:
            raw = str(form.get(f.meaning) or "").strip()
            if not raw:
                continue
            try:
                onboarding.save(conn, f.meaning, raw)
                saved += 1
            except ValueError as exc:
                errors[f.meaning] = f"Please enter {exc}."
            except Exception as exc:  # denylist hit inside save_answer
                errors[f.meaning] = f"Not saved: {type(exc).__name__}"
    finally:
        conn.close()
    note = f"Saved {saved} answer(s)." + (" Some fields need a fix below." if errors else "")
    return templates.TemplateResponse(request, "profile/index.html", _context(request, note=note, errors=errors))


@router.post("/profile/facts/strike")
def profile_fact_strike(index: int = Form(...)):
    facts = experience_seed.load_seed_facts(experience_seed.DEFAULT_PATH)
    if 0 <= index < len(facts):
        struck = facts.pop(index)
        experience_seed.save_seed_facts(facts, experience_seed.DEFAULT_PATH)
        note = f"Struck fact EXP-{index + 1:03d} ({struck.fact_type}). Fact IDs after it shift by one."
    else:
        note = "No such fact."
    return RedirectResponse(f"/profile?note={_q(note)}", status_code=303)


@router.post("/profile/facts/edit")
def profile_fact_edit(index: int = Form(...), statement: str = Form(...)):
    statement = statement.strip()
    facts = experience_seed.load_seed_facts(experience_seed.DEFAULT_PATH)
    if not statement or not 0 <= index < len(facts):
        return RedirectResponse(f"/profile?note={_q('Not saved: empty statement or no such fact')}", status_code=303)
    try:
        _scan(statement)
    except Exception as exc:
        return RedirectResponse(f"/profile?note={_q('Not saved: ' + type(exc).__name__)}", status_code=303)
    f = facts[index]
    facts[index] = experience_seed.SeedFact(
        fact_type=f.fact_type, statement=statement, employer=f.employer, role=f.role,
        start_date=f.start_date, end_date=f.end_date,
        evidence=f"{f.evidence or ''} | edited by user {date.today().isoformat()}".strip(" |"),
        tags=list(f.tags),
    )
    experience_seed.save_seed_facts(facts, experience_seed.DEFAULT_PATH)
    return RedirectResponse(f"/profile?note={_q(f'Updated EXP-{index + 1:03d}')}", status_code=303)


@router.post("/profile/candidates/approve")
def profile_candidate_approve(index: int = Form(...)):
    candidates = experience_seed.load_seed_facts(CANDIDATES_PATH)
    if not 0 <= index < len(candidates):
        return RedirectResponse(f"/profile?note={_q('No such candidate')}", status_code=303)
    fact = candidates.pop(index)
    facts = experience_seed.load_seed_facts(experience_seed.DEFAULT_PATH)
    facts.append(fact)
    experience_seed.save_seed_facts(facts, experience_seed.DEFAULT_PATH)
    experience_seed.save_seed_facts(candidates, CANDIDATES_PATH)
    return RedirectResponse(f"/profile?note={_q(f'Approved as EXP-{len(facts):03d}')}", status_code=303)


@router.post("/profile/candidates/reject")
def profile_candidate_reject(index: int = Form(...)):
    candidates = experience_seed.load_seed_facts(CANDIDATES_PATH)
    if 0 <= index < len(candidates):
        candidates.pop(index)
        experience_seed.save_seed_facts(candidates, CANDIDATES_PATH)
    return RedirectResponse(f"/profile?note={_q('Candidate removed')}", status_code=303)


def _q(text: str) -> str:
    from urllib.parse import quote

    return quote(text, safe="")
