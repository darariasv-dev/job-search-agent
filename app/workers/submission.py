"""Agent-performed submission, gated on a fresh, package-specific, hash-verified approval
every time -- never blanket/autonomous, no matter how many prior submissions succeeded. This
is a deliberate policy change from the earlier "user always clicks submit" design; see
docs/architecture.md's "Application submission" section.

Two halves: package building (this file, functions below) assembles and hashes exactly what
the user is asked to approve; execution (submit_application, added once
app/tools/browser_automation.submit_form exists) is the only caller of that one narrow,
code-enforced exception to the "never click submit" rule.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
import json
import os
import sqlite3
from typing import Optional

from app.tasks import approval_gates
from app.tasks.decisions import log_decision
from app.tasks.models import new_id, now_iso
from app.tools import browser_automation, redaction
from app.workers import applications, credentials as credentials_worker, profile_builder, recon, source_trust, verification

DEFAULT_STALE_AFTER_MINUTES = 15


_RESUME_HEADER_RE = re.compile(r"^Rendered from (?P<path>\S+\.docx) \(sha256 (?P<sha>[0-9a-f]{64})\)")
_UPLOAD_FIELD_NAMES = ("resume", "resume_file", "cv")


class ResumeFileMismatch(Exception):
    """The bound resume file is missing or its bytes changed since the package was built."""


def resume_uploads_for_package(conn: sqlite3.Connection, current: dict, application_id: str) -> dict:
    """{upload_field_name: local .docx path} for the approved fill's resume upload field(s),
    or {} when the form has no such field or the resume version carries no file header (the
    old path's text-only resumes). The file's sha256 must equal the header's; otherwise
    ResumeFileMismatch -- never upload a file other than the one the package was built on."""
    rv_id = current.get("resume_version_id")
    if not rv_id:
        return {}
    row = conn.execute("SELECT content FROM resume_versions WHERE id = ?", (rv_id,)).fetchone()
    if row is None or not row["content"]:
        return {}
    match = _RESUME_HEADER_RE.match(row["content"].splitlines()[0])
    if not match:
        return {}
    path = Path(match.group("path"))
    if not path.exists():
        raise ResumeFileMismatch(f"bound resume file is missing: {path}")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != match.group("sha"):
        raise ResumeFileMismatch(f"bound resume file changed since the package was built ({actual[:12]} != {match.group('sha')[:12]})")
    fill = conn.execute(
        "SELECT unresolved_fields FROM form_fill_records WHERE application_id = ? AND status = 'approved' ORDER BY created_at DESC LIMIT 1",
        (application_id,),
    ).fetchone()
    if fill is None:
        return {}
    upload_fields = [f.get("field_name") for f in json.loads(fill["unresolved_fields"] or "[]") if (f.get("field_name") or "").lower() in _UPLOAD_FIELD_NAMES]
    return {name: str(path) for name in upload_fields}


def any_submission_ever_confirmed(conn: sqlite3.Connection) -> bool:
    """True once ANY application has ever reached STATUS_SUBMITTED_CONFIRMED -- makes the
    recon-corpus bootstrap gate in submit_application genuinely one-time by construction: it
    can only be True after the very first submission this gate itself allowed through, so it
    never re-blocks after that. No separate flag/table needed."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM application_records WHERE status = ?",
        (applications.STATUS_SUBMITTED_CONFIRMED,),
    ).fetchone()
    return row["c"] > 0


def _canonical_package_dict(
    employer: str,
    title: str,
    requisition_id: Optional[str],
    destination_url: str,
    resume_content: Optional[str],
    cover_letter_content: Optional[str],
    answers: list,
    disclosures: list,
    consents: list,
) -> dict:
    """Assembles exactly the SEMANTIC content approval is bound to. Deliberately EXCLUDES raw
    page HTML, screenshot paths, and timestamps -- so an irrelevant page-layout change never
    invalidates approval, but a different destination, answer, attachment, or consent decision
    always does. Sorted for a stable, reproducible hash."""
    return {
        "employer": employer,
        "title": title,
        "requisition_id": requisition_id,
        "destination_url": destination_url,
        "resume_content": resume_content,
        "cover_letter_content": cover_letter_content,
        "answers": sorted(answers, key=lambda a: a.get("field_name", "")),
        "disclosures": sorted(disclosures, key=lambda d: d.get("field", "")),
        "consents": sorted(consents, key=lambda c: c.get("question", "")),
    }


def compute_package_hash(package_dict: dict) -> str:
    stable = json.dumps(package_dict, sort_keys=True)
    return hashlib.sha256(stable.encode()).hexdigest()


def build_package_dict(conn: sqlite3.Connection, application_id: str) -> dict:
    """Re-derives the CURRENT canonical dict fresh from live state -- never cached, so a
    material change is always detected by re-running this and comparing hashes."""
    app = applications.get_application(conn, application_id)
    if app is None:
        raise ValueError(f"no application record {application_id}")
    listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (app["listing_id"],)).fetchone())

    resume_row = conn.execute(
        "SELECT * FROM resume_versions WHERE listing_id = ? ORDER BY created_at DESC LIMIT 1", (listing["id"],)
    ).fetchone()
    resume_content = resume_row["content"] if resume_row else None

    fill_row = conn.execute(
        "SELECT * FROM form_fill_records WHERE application_id = ? AND status = 'approved' "
        "ORDER BY created_at DESC LIMIT 1",
        (application_id,),
    ).fetchone()
    filled_fields = json.loads(fill_row["filled_fields"]) if fill_row else {}
    unresolved_fields = json.loads(fill_row["unresolved_fields"]) if fill_row else []

    answers = [{"field_name": label, "field_label": label, "value": value} for label, value in filled_fields.items()]
    consents = [
        {"question": f["field_label"], "decision": None}
        for f in unresolved_fields
        if f.get("reason_category") == "needs_user_only"
    ]
    unresolved_items = [f for f in unresolved_fields if f.get("reason_category") != "needs_user_only"]

    identity = profile_builder.get_identity(conn)
    disclosures = [
        {"field": key, "value": value}
        for key, value in identity.items()
        if key not in ("id", "updated_at") and value not in (None, "")
    ]

    fit_row = conn.execute(
        "SELECT * FROM fit_assessments WHERE listing_id = ? ORDER BY created_at DESC LIMIT 1", (listing["id"],)
    ).fetchone()
    fit_summary = {"bucket": fit_row["bucket"]} if fit_row else {}

    canonical = _canonical_package_dict(
        employer=listing["employer"],
        title=listing["title"],
        requisition_id=listing.get("requisition_id"),
        destination_url=listing["application_link"],
        resume_content=resume_content,
        cover_letter_content=None,
        answers=answers,
        disclosures=disclosures,
        consents=consents,
    )

    # Mandatory, fail-closed, last-line confidentiality gate -- defense in depth per
    # CLAUDE.md's non-negotiable confidentiality boundary. Blocks
    # a review package from ever being built even if an upstream generator (tailoring.py,
    # answer_library.py) already checked and somehow missed something, or was bypassed.
    scan_text = "\n".join(
        str(v)
        for v in [
            canonical["resume_content"],
            canonical["cover_letter_content"],
            *(a.get("value") for a in canonical["answers"]),
            *(d.get("value") for d in canonical["disclosures"]),
        ]
        if v
    )
    redaction.scan_and_raise(conn, scan_text, f"review package for application {application_id}")

    return {
        "canonical": canonical,
        "listing_id": listing["id"],
        "resume_version_id": resume_row["id"] if resume_row else None,
        "unresolved_items": unresolved_items,
        "fit_summary": fit_summary,
    }


def build_and_present_package(conn: sqlite3.Connection, application_id: str, task_id: Optional[str] = None) -> str:
    """Builds a NEW application_packages row from current state. If the application is
    currently 'approved', invalidates that approval first (content changed since it was
    approved). Triggered only by an explicit 'Build review package' action -- never
    auto-triggered by re-running the pipeline or by form_filler.approve_fill, which
    (unchanged) never transitions application_records.status."""
    app = applications.get_application(conn, application_id)
    if app is None:
        raise ValueError(f"no application record {application_id}")
    original_status = app["status"]

    built = build_package_dict(conn, application_id)
    package_hash = compute_package_hash(built["canonical"])

    if original_status == applications.STATUS_APPROVED:
        applications.invalidate_approval(conn, application_id, "a new package was built")

    package_id = new_id()
    conn.execute(
        """
        INSERT INTO application_packages (
            id, application_id, listing_id, package_hash, destination_url, resume_version_id,
            cover_letter_version, answers_json, disclosures_json, consents_json,
            fit_summary_json, unresolved_items_json, status, built_at
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 'built', ?)
        """,
        (
            package_id,
            application_id,
            built["listing_id"],
            package_hash,
            built["canonical"]["destination_url"],
            built["resume_version_id"],
            json.dumps(built["canonical"]["answers"]),
            json.dumps(built["canonical"]["disclosures"]),
            json.dumps(built["canonical"]["consents"]),
            json.dumps(built["fit_summary"]),
            json.dumps(built["unresolved_items"]),
            now_iso(),
        ),
    )
    conn.commit()

    if original_status == applications.STATUS_PREPARED:
        # prepared -> awaiting_approval, a real transition.
        applications.mark_awaiting_approval(conn, application_id, package_id)
    else:
        # Already at (or just invalidated back to) awaiting_approval -- no state transition
        # needed, just repoint approved_package_id at the newer package.
        conn.execute(
            "UPDATE application_records SET approved_package_id = ?, updated_at = ? WHERE id = ?",
            (package_id, now_iso(), application_id),
        )
        conn.commit()
    return package_id


def get_package(conn: sqlite3.Connection, package_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM application_packages WHERE id = ?", (package_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    for key in ("answers_json", "disclosures_json", "consents_json", "fit_summary_json", "unresolved_items_json"):
        result[key] = json.loads(result[key])
    return result


def get_latest_package(conn: sqlite3.Connection, application_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT id FROM application_packages WHERE application_id = ? ORDER BY built_at DESC LIMIT 1",
        (application_id,),
    ).fetchone()
    return get_package(conn, row["id"]) if row else None


def _requisition_key(listing: dict) -> str:
    return listing.get("requisition_id") or listing["id"]


def _start_attempt(conn: sqlite3.Connection, application_id: str, package_id: str, requisition_key: str) -> str:
    """The duplicate-submission guard: a partial unique index on
    submission_attempts(requisition_key) WHERE status='in_progress' means a second concurrent
    attempt for the same requisition raises sqlite3.IntegrityError here, which the caller
    catches explicitly."""
    attempt_id = new_id()
    conn.execute(
        "INSERT INTO submission_attempts (id, application_id, package_id, requisition_key, status, started_at, pid) "
        "VALUES (?, ?, ?, ?, 'in_progress', ?, ?)",
        (attempt_id, application_id, package_id, requisition_key, now_iso(), os.getpid()),
    )
    conn.commit()
    return attempt_id


def _finish_attempt(conn: sqlite3.Connection, attempt_id: str, status: str, evidence_json=None, screenshot_path=None, error=None) -> None:
    conn.execute(
        "UPDATE submission_attempts SET status = ?, finished_at = ?, evidence_json = ?, screenshot_path = ?, error = ? WHERE id = ?",
        (status, now_iso(), evidence_json, screenshot_path, error, attempt_id),
    )
    conn.commit()


def clearance_block(conn: sqlite3.Connection, listing_id: str) -> Optional[dict]:
    """None when the listing may proceed; otherwise the blocked result submit_application returns.
    "blocked_clearance" for an existing/active clearance requirement, "needs_verification" for
    preferred/conditional/unclear wording or a government role with no wording."""
    from app.pipeline.eligibility_gates import INELIGIBLE, NEEDS_VERIFICATION, clearance_screen

    row = conn.execute("SELECT employer, title, raw_json FROM listings WHERE id = ?", (listing_id,)).fetchone()
    if row is None:
        return None
    raw = row["raw_json"] or ""
    try:
        data = json.loads(raw) if raw else {}
        text = " ".join(str(data.get(k) or "") for k in ("description", "content", "description_text", "descriptionPlain")) \
            if isinstance(data, dict) else ""
    except ValueError:
        text = ""
    screen = clearance_screen(text or raw, employer=row["employer"] or "", title=row["title"] or "")
    if screen["decision"] == INELIGIBLE:
        return {"status": "blocked_clearance", "reason": "existing/active security clearance required",
                "quotes": screen["quotes"]}
    if screen["decision"] == NEEDS_VERIFICATION:
        return {"status": "needs_verification", "reason": "clearance requirement unclear; owner decides",
                "quotes": screen["quotes"]}
    return None


def submit_application(conn: sqlite3.Connection, application_id: str, task_id: Optional[str] = None) -> dict:
    """THE narrow, approval-gate-checked entry point -- the ONLY caller of
    browser_automation.submit_form anywhere in this codebase. No web route or other worker
    calls submit_form directly."""
    app = applications.get_application(conn, application_id)
    if app is None:
        raise ValueError(f"no application record {application_id}")
    if app["status"] != applications.STATUS_APPROVED:
        raise ValueError(f"application {application_id} is at status {app['status']!r}, not 'approved'")

    # Last line for the user's do-not-apply list (app.pipeline.do_not_apply): even an
    # approved package is never submitted to an employer on it.
    from app.pipeline import do_not_apply

    dna_listing = conn.execute("SELECT employer FROM listings WHERE id = ?", (app["listing_id"],)).fetchone()
    blocked = do_not_apply.blocked_reason(dna_listing["employer"] if dna_listing else None)
    if blocked:
        return {"status": "blocked_do_not_apply", "reason": blocked}

    # Rule: never submit to a posting that needs an existing/active security
    # clearance, whatever the fit score; unclear or government-flavoured clearance wording waits for
    # the owner. Deterministic (app.pipeline.eligibility_gates.clearance_screen), no override here.
    clearance = clearance_block(conn, app["listing_id"])
    if clearance:
        return clearance

    # One-time bootstrap gate, checked ONLY until an application first reaches
    # STATUS_SUBMITTED_CONFIRMED (after that always false, by construction, no flag to keep
    # in sync). Checked before any package rebuild, verification, or lock acquisition --
    # nothing is built, verified, or attempted if this blocks.
    #
    # 2026-09-10: the gate was the raw recon corpus count (AGENT_RECON_TARGET_COUNT, default
    # 100 inspected-never-submitted forms). 2026-09-13 policy change
    # (docs/submission_policy.md): supervised-first-fill-per-employer -- THIS employer must
    # have >= 1 user-approved supervised fill on record; the corpus count remains a secondary
    # signal that can also satisfy the gate, never the sole requirement.
    if not any_submission_ever_confirmed(conn):
        gate_listing = conn.execute("SELECT employer FROM listings WHERE id = ?", (app["listing_id"],)).fetchone()
        gate = recon.first_submission_gate(conn, gate_listing["employer"] if gate_listing else "")
        if not gate["passed"]:
            return {"status": recon.GATE_BLOCKED, **{k: v for k, v in gate.items() if k != "passed"}}

    current = build_package_dict(conn, application_id)
    current_hash = compute_package_hash(current["canonical"])
    if current_hash != app["approved_package_hash"]:
        applications.invalidate_approval(conn, application_id, "package content changed since approval")
        if task_id:
            log_decision(
                conn, task_id, "submission_worker",
                action="Abort submission: approval stale",
                evidence="rebuilt package hash no longer matches the approved hash",
                expected_deliverable="a fresh, rebuilt, re-approved package",
            )
        return {"status": "aborted_stale_approval"}

    # The real, DB-backed approval-gate check (app/tasks/approval_gates.py) -- a genuine
    # runtime lookup keyed by the exact, just-reconfirmed content hash, not the old tautological
    # assert. approve() recorded this approval; this call consumes it (one-shot).
    approval_gates.enforce_gate(
        conn, "submit_application", scope_type="application", scope_id=application_id, content_hash=current_hash
    )

    listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (current["listing_id"],)).fetchone())

    verify_result = verification.verify_listing(listing["application_link"])
    verification.record_verification(conn, listing["id"], verify_result)
    if verify_result.status == verification.STATUS_VERIFIED_CLOSED:
        applications.mark_submission_failed(conn, application_id, f"listing confirmed closed before submission: {verify_result.evidence}")
        return {"status": "submission_failed", "reason": "listing_closed"}

    try:
        attempt_id = _start_attempt(conn, application_id, app["approved_package_id"], _requisition_key(listing))
    except sqlite3.IntegrityError:
        return {"status": "already_in_progress"}

    applications.begin_submission(conn, application_id)
    host = source_trust.host_of(listing["application_link"]) or "unknown"
    creds = credentials_worker.get_credentials_for_domain(conn, host)

    answers = {a["field_name"]: a["value"] for a in current["canonical"]["answers"] if a.get("value")}

    # Release 3 (2026-09-13): the approved package's resume FILE is attached at submit time --
    # the pipeline draft's .docx, located and sha256-verified from the bound resume version's
    # header line; a missing or changed file fails the submission BEFORE any click.
    try:
        required_uploads = resume_uploads_for_package(conn, current, application_id)
    except ResumeFileMismatch as exc:
        _finish_attempt(conn, attempt_id, "failed", error=str(exc))
        applications.mark_submission_failed(conn, application_id, str(exc))
        return {"status": "submission_failed", "reason": "resume_file_mismatch", "detail": str(exc)}

    def _stop_waiting_for_user(reason_kind: str, exc: Exception) -> dict:
        _finish_attempt(conn, attempt_id, "failed", error=str(exc))
        applications.mark_waiting_for_user(conn, application_id, f"{reason_kind}: {exc}")
        if task_id:
            log_decision(
                conn, task_id, "submission_worker",
                action=f"Stop submission: {reason_kind}",
                evidence=str(exc),
                expected_deliverable="your direct participation before submission can proceed",
                uncertainty="submission NOT attempted; no click occurred",
            )
        return {"status": "waiting_for_user", "reason": reason_kind}

    try:
        # Post-click behavior: keep re-scanning for a confirmation,
        # then keep the window OPEN so the user can verify on screen before it closes.
        outcome = browser_automation.submit_form(
            listing["application_link"], headless=False, field_values=answers, credentials=creds,
            required_uploads=required_uploads or None,
            confirmation_wait_seconds=int(os.environ.get("AGENT_SUBMIT_CONFIRMATION_WAIT_SECONDS", str(browser_automation.CONFIRMATION_WAIT_SECONDS))),
            hold_open_seconds=int(os.environ.get("AGENT_SUBMIT_HOLD_OPEN_SECONDS", str(browser_automation.HOLD_OPEN_SECONDS))),
        )
    except browser_automation.LoginWallDetected as exc:
        return _stop_waiting_for_user("login_required", exc)
    except browser_automation.CaptchaDetected as exc:
        return _stop_waiting_for_user("captcha_detected", exc)
    except browser_automation.AttestationRequiresUser as exc:
        return _stop_waiting_for_user("attestation_requires_user", exc)
    except browser_automation.UnsupportedSubmissionInteraction as exc:
        return _stop_waiting_for_user("unsupported_interaction", exc)
    except browser_automation.SubmitControlNotFound as exc:
        return _stop_waiting_for_user("submit_control_ambiguous", exc)
    except browser_automation.UploadFailed as exc:
        _finish_attempt(conn, attempt_id, "failed", error=str(exc))
        applications.mark_submission_failed(conn, application_id, str(exc))
        return {"status": "submission_failed", "reason": "upload_failed"}
    except browser_automation.FieldFillVerificationFailed as exc:
        # Page structure changed since the package was built (a field disappeared or a fill
        # didn't verifiably take) -- discovered before any click, same fail-closed treatment
        # as UploadFailed, not the pre-flight hash check's job (that only detects OUR OWN
        # stored answers changing, not the live page silently drifting from what they describe).
        _finish_attempt(conn, attempt_id, "failed", error=str(exc))
        applications.mark_submission_failed(conn, application_id, str(exc))
        return {"status": "submission_failed", "reason": "field_verification_failed"}
    except browser_automation.BrowserAutomationFailed as exc:
        _finish_attempt(conn, attempt_id, "failed", error=str(exc))
        applications.mark_submission_failed(conn, application_id, str(exc))
        return {"status": "submission_failed"}

    evidence = {
        "matched_marker": outcome.matched_marker, "evidence_text": outcome.evidence_text,
        "final_url": outcome.final_url, "checked_at": now_iso(), "source": "submit_form_page_scan",
    }
    if outcome.submitted:
        _finish_attempt(conn, attempt_id, "confirmed", evidence_json=json.dumps(evidence), screenshot_path=outcome.screenshot_path)
        applications.mark_submitted_confirmed(conn, application_id, evidence)
        if task_id:
            log_decision(
                conn, task_id, "submission_worker",
                action="Submit application",
                evidence=f"matched confirmation marker: {outcome.matched_marker!r}",
                expected_deliverable="submitted_confirmed application with stored evidence",
            )
        return {"status": "submitted_confirmed"}
    else:
        _finish_attempt(conn, attempt_id, "outcome_unknown", evidence_json=json.dumps(evidence), screenshot_path=outcome.screenshot_path)
        applications.mark_submission_outcome_unknown(conn, application_id, "submit clicked, no confirmation marker matched")
        if task_id:
            log_decision(
                conn, task_id, "submission_worker",
                action="Submission outcome uncertain",
                evidence=outcome.evidence_text[:500],
                expected_deliverable="manual confirmation",
                uncertainty="click occurred; outcome not positively confirmed -- do not retry automatically",
            )
        return {"status": "submission_outcome_unknown"}


def _stale_after_minutes() -> int:
    return int(os.environ.get("AGENT_SUBMISSION_STALE_MINUTES", str(DEFAULT_STALE_AFTER_MINUTES)))


def reconcile_interrupted_attempts(conn: sqlite3.Connection, stale_after_minutes: Optional[int] = None) -> list[dict]:
    """Called first thing in pipeline.run_once, before anything else. Finds every
    submission_attempts row still 'in_progress' whose started_at exceeds the staleness
    window -- meaning the process that started it (crashed, was killed, timed out) never
    finished it, and its actual outcome is genuinely unknown to this system.

    Deliberately does NOT attempt to re-navigate and re-check the confirmation page: a
    post-submission confirmation page is typically session/cookie-gated from the specific
    browser context the submission happened in, which this process has no reliable way to
    reconstruct statelessly. Guessing "probably submitted" or "probably failed" from a fresh,
    unauthenticated request would be exactly the kind of assumption this whole feature is
    built to avoid. Every stale attempt resolves to submission_outcome_unknown, releasing the
    duplicate-submission lock (so a fresh, properly-approved retry can proceed) while leaving
    the true outcome for the user to confirm via the two manual-resolution routes
    (application_detail.html's "mark submitted"/"mark failed" actions) -- NEVER automatically
    assumed either way, and NEVER retried by calling browser_automation.submit_form again on
    its own."""
    from datetime import datetime, timedelta, timezone

    threshold_minutes = stale_after_minutes if stale_after_minutes is not None else _stale_after_minutes()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=threshold_minutes)).isoformat()

    stale_rows = conn.execute(
        "SELECT * FROM submission_attempts WHERE status = 'in_progress' AND started_at < ?", (cutoff,)
    ).fetchall()

    resolved = []
    for row in stale_rows:
        app = applications.get_application(conn, row["application_id"])
        if app is None:
            continue
        _finish_attempt(
            conn, row["id"], "outcome_unknown",
            error="submission attempt was interrupted before this process could confirm the outcome",
        )
        applications.mark_submission_outcome_unknown(
            conn, row["application_id"],
            "a submission attempt was interrupted (process restart) and could not be automatically confirmed -- check the employer's site or your email, then use the manual resolution buttons",
        )
        resolved.append({"attempt_id": row["id"], "status": "submission_outcome_unknown"})

    return resolved
