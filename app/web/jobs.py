"""Background job runner for the local app (Release 1 app surface). One job kind so far:
"refresh", which runs the exact same `scripts/run_pipeline.py search ...` command the
terminal uses, as a subprocess in a thread -- so the uvicorn log shows the underlying command
and the page never blocks on a 66-board discovery. State lives in data/pipeline/web_jobs.db
(its own small sqlite file, never data/agent.db). Only one refresh runs at a time.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PATH = Path("data/pipeline/web_jobs.db")
TEMPLATES_DIR = Path(__file__).parent / "templates"

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
router = APIRouter(prefix="/jobs")

_LOCK = threading.Lock()


def _db_path(path: Optional[Path]) -> Path:
    return path if path is not None else DEFAULT_PATH


def get_connection(path: Optional[Path] = None) -> sqlite3.Connection:
    path = _db_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS web_jobs ("
        "id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT, "
        "finished_at TEXT, command TEXT, log TEXT)"
    )
    conn.commit()
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_job(job_id: str, path: Optional[Path] = None) -> Optional[dict]:
    conn = get_connection(path)
    row = conn.execute("SELECT * FROM web_jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def running_job(kind: str = "refresh", path: Optional[Path] = None) -> Optional[dict]:
    conn = get_connection(path)
    row = conn.execute(
        "SELECT * FROM web_jobs WHERE kind = ? AND status IN (?, ?) ORDER BY started_at DESC LIMIT 1",
        (kind, STATUS_QUEUED, STATUS_RUNNING),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def _update(job_id: str, path: Optional[Path], **fields) -> None:
    conn = get_connection(path)
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE web_jobs SET {sets} WHERE id = ?", (*fields.values(), job_id))
    conn.commit()
    conn.close()


def _search_command() -> list[str]:
    """The exact terminal command, built from the user's saved rules when present."""
    saved: dict = {}
    try:
        from app.tools import policy_files
        loader = getattr(policy_files, "load_search_filters", None)
        if loader is not None:
            saved = loader() or {}
    except Exception:
        saved = {}
    family = saved.get("family") or "both"
    metro = saved.get("metro") or "all"
    max_age = saved.get("max_age_days") or 45
    cmd = [sys.executable, "scripts/run_pipeline.py", "search", "--family", str(family),
           "--metro", str(metro), "--max-age-days", str(max_age)]
    if saved.get("min_salary"):
        cmd += ["--min-salary", str(saved["min_salary"])]
    return cmd


def _run(job_id: str, command: list[str], path: Optional[Path], env: Optional[dict] = None) -> None:
    _update(job_id, path, status=STATUS_RUNNING, started_at=_now())
    try:
        proc = subprocess.run(
            command, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=1800,
            env=env if env is not None else None,
        )
        log = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        status = STATUS_DONE if proc.returncode == 0 else STATUS_FAILED
    except Exception as exc:  # timeout, missing interpreter -- surfaced, never swallowed
        log, status = f"{type(exc).__name__}: {exc}", STATUS_FAILED
    _update(job_id, path, status=status, finished_at=_now(), log=log[-20000:])


def start_job(kind: str, command: list[str], path: Optional[Path] = None, env: Optional[dict] = None) -> str:
    """Starts one job of `kind` (or returns the id of the one already running -- one job per
    kind at a time). `path` is resolved at call time so tests (and a relocated data dir) can
    point it elsewhere. `env` is the subprocess environment; None inherits the server's."""
    path = _db_path(path)
    with _LOCK:
        existing = running_job(kind, path)
        if existing:
            return existing["id"]
        job_id = uuid.uuid4().hex[:12]
        conn = get_connection(path)
        conn.execute(
            "INSERT INTO web_jobs (id, kind, status, started_at, finished_at, command, log) VALUES (?, ?, ?, ?, NULL, ?, '')",
            (job_id, kind, STATUS_QUEUED, _now(), " ".join(command)),
        )
        conn.commit()
        conn.close()
    print(f"[jobs] {kind} {job_id} -> {' '.join(command)}", flush=True)
    threading.Thread(target=_run, args=(job_id, command, path, env), daemon=True).start()
    return job_id


def start_refresh_job(path: Optional[Path] = None, command: Optional[list[str]] = None) -> str:
    return start_job("refresh", command or _search_command(), path=path)


def _assess_command(link: str) -> list[str]:
    return [sys.executable, "scripts/run_pipeline.py", "assess", link]


def start_assess_job(link: str, path: Optional[Path] = None) -> str:
    """Release 2 (S2.1): one real model call for ONE listing -- the same `assess <link>` verb
    the terminal runs. Live mode is switched on for this subprocess only (AGENT_USE_LIVE_
    CLAUDE=1); the server process itself stays in offline mode."""
    env = {**os.environ, "AGENT_USE_LIVE_CLAUDE": "1"}
    return start_job("assess", _assess_command(link), path=path, env=env)


def _fill_command(link: str) -> list[str]:
    return [sys.executable, "scripts/run_pipeline.py", "fill", link, "--agent"]


def start_fill_job(link: str, path: Optional[Path] = None) -> str:
    """Release 3 (user policy 2026-09-13): the agent-attended `fill <link> --agent` verb as a
    background job -- a VISIBLE browser on this machine, no stdin pause (there is no terminal
    here), one strong-tier field-classification call, never a submit. Blocks and hands off on
    any visible CAPTCHA challenge or login wall; requires `jobs apply` to have bridged the
    listing first (the verb itself refuses otherwise)."""
    env = {**os.environ, "AGENT_USE_LIVE_CLAUDE": "1"}
    return start_job("fill", _fill_command(link), path=path, env=env)


def start_draft_job(link: str, allow_with_gaps: bool = False, path: Optional[Path] = None) -> str:
    """Release 2 (S2.4): the `draft <link>` verb as a background job -- assess (a cache hit
    when nothing changed, else one model call), then the deterministic draft + .docx render.
    `allow_with_gaps` is the user's explicit decision to draft an apply_with_gaps listing."""
    command = [sys.executable, "scripts/run_pipeline.py", "draft", link] + (["--allow-with-gaps"] if allow_with_gaps else [])
    env = {**os.environ, "AGENT_USE_LIVE_CLAUDE": "1"}
    return start_job("draft", command, path=path, env=env)


def humanize_age(iso: Optional[str], now: Optional[datetime] = None) -> str:
    if not iso:
        return "never"
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return "unknown"
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    seconds = int(((now or datetime.now(timezone.utc)) - then).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _job_context(job: dict) -> dict:
    log_lines = [l for l in (job.get("log") or "").splitlines() if l.strip()]
    started = job.get("started_at")
    ended = job.get("finished_at") or _now()
    elapsed = ""
    try:
        elapsed = f"{int((datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds())}s"
    except (TypeError, ValueError):
        pass
    return {"job": job, "log_tail": log_lines[-5:], "elapsed": elapsed,
            "running": job["status"] in (STATUS_QUEUED, STATUS_RUNNING)}


def _render_job(request: Request, job: dict) -> HTMLResponse:
    response = templates.TemplateResponse(request, "jobs/job.html", _job_context(job))
    if job["status"] == STATUS_DONE:
        # The feed listens for refresh-done (reload #rows); the match panel for assess-done.
        response.headers["HX-Trigger"] = f"{job['kind']}-done"
    return response


@router.post("/refresh", response_class=HTMLResponse)
def post_refresh(request: Request):
    job_id = start_refresh_job()
    return _render_job(request, get_job(job_id))


@router.post("/assess", response_class=HTMLResponse)
def post_assess(request: Request, link: str = Form(...)):
    """Release 2 (S2.1): one real model call for one listing, as a background job."""
    job_id = start_assess_job(link)
    return _render_job(request, get_job(job_id))


@router.post("/draft", response_class=HTMLResponse)
def post_draft(request: Request, link: str = Form(...), allow_with_gaps: str = Form("false")):
    """Release 2 (S2.4): assess (cache hit when unchanged) + deterministic draft + .docx."""
    job_id = start_draft_job(link, allow_with_gaps=allow_with_gaps.lower() == "true")
    return _render_job(request, get_job(job_id))


@router.post("/fill", response_class=HTMLResponse)
def post_fill(request: Request, link: str = Form(...)):
    """Release 3: agent-attended fill of the bridged application (see start_fill_job)."""
    job_id = start_fill_job(link)
    return _render_job(request, get_job(job_id))


@router.get("/latest", response_class=HTMLResponse)
def get_latest(request: Request):
    from app.pipeline import search_cache

    _rows, meta = search_cache.load_feed_snapshot(search_cache.get_connection())
    return templates.TemplateResponse(request, "jobs/summary.html", {
        "meta": meta,
        "boards_failed": meta.get("boards_failed") or [],
        "last_refresh": humanize_age(meta.get("run_at")),
        "job": running_job("refresh"),
    })


@router.get("/{job_id}", response_class=HTMLResponse)
def get_job_view(request: Request, job_id: str):
    job = get_job(job_id)
    if job is None:
        return HTMLResponse(f"<span class='text-red-600'>no job {job_id}</span>", status_code=404)
    return _render_job(request, job)
