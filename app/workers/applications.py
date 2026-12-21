"""Application-record lifecycle. Submission is now agent-performed
(app/workers/submission.py), gated on a fresh, package-specific, hash-verified approval every
time -- never blanket/autonomous, no matter how many prior submissions succeeded. This is a
deliberate policy change from the earlier "user always clicks submit" design; see
docs/architecture.md's "Application submission" section and CLAUDE.md's non-negotiable-
boundaries entry for the current statement of the rule.

`approve()` approves the EXACT application_packages row by id, not blanket future
submissions -- the whole point of binding approval to a content hash
(app/workers/submission.compute_package_hash) is that a later change to the package
invalidates it, forcing a fresh look, never a silent resubmission of something different from
what was shown.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Optional

from app.tasks import approval_gates
from app.tasks.models import now_iso

STATUS_NEEDS_CLARIFICATION = "needs_clarification"
STATUS_PREPARED = "prepared"
STATUS_AWAITING_APPROVAL = "awaiting_approval"
STATUS_APPROVED = "approved"
STATUS_SUBMITTING = "submitting"
STATUS_SUBMITTED_CONFIRMED = "submitted_confirmed"
STATUS_SUBMISSION_FAILED = "submission_failed"
STATUS_SUBMISSION_OUTCOME_UNKNOWN = "submission_outcome_unknown"
STATUS_WAITING_FOR_USER = "waiting_for_user"
STATUS_WITHDRAWN = "withdrawn"

VALID_APP_TRANSITIONS = {
    # A fit-assessment bucket of needs_clarification is deliberately NOT auto-tailored
    # (economy mode, 2026-09-10: tailoring is a real Claude call and the user hasn't yet
    # reviewed the open question that put the listing here -- e.g. an unacceptable on-call
    # requirement, an above-target salary range -- so tailoring it immediately could be spent
    # on a listing the user rejects on sight). Moves to 'prepared' only via an explicit user
    # action (tailoring.tailor_on_demand), never automatically by re-running the pipeline.
    STATUS_NEEDS_CLARIFICATION: {STATUS_PREPARED, STATUS_WITHDRAWN},
    STATUS_PREPARED: {STATUS_AWAITING_APPROVAL, STATUS_WITHDRAWN},
    STATUS_AWAITING_APPROVAL: {STATUS_APPROVED, STATUS_WITHDRAWN},
    # STATUS_SUBMISSION_FAILED is reachable directly from STATUS_APPROVED for pre-flight
    # failures discovered BEFORE an attempt lock is acquired (e.g. the listing is confirmed
    # closed during the pre-submission recheck) -- STATUS_SUBMITTING is reserved for once a
    # submission_attempts lock row actually exists, so a stale lock always implies the
    # application really was 'submitting', never a state reconciliation has to guess at.
    STATUS_APPROVED: {STATUS_SUBMITTING, STATUS_AWAITING_APPROVAL, STATUS_SUBMISSION_FAILED, STATUS_WITHDRAWN},
    STATUS_SUBMITTING: {
        STATUS_SUBMITTED_CONFIRMED,
        STATUS_SUBMISSION_FAILED,
        STATUS_SUBMISSION_OUTCOME_UNKNOWN,
        STATUS_WAITING_FOR_USER,
    },
    STATUS_SUBMISSION_FAILED: {STATUS_APPROVED, STATUS_PREPARED, STATUS_WITHDRAWN},
    STATUS_SUBMISSION_OUTCOME_UNKNOWN: {STATUS_SUBMITTED_CONFIRMED, STATUS_SUBMISSION_FAILED, STATUS_WITHDRAWN},
    STATUS_WAITING_FOR_USER: {STATUS_APPROVED, STATUS_PREPARED, STATUS_WITHDRAWN},
    STATUS_SUBMITTED_CONFIRMED: set(),
    STATUS_WITHDRAWN: set(),
}


class InvalidApplicationTransition(ValueError):
    pass


class PackageApprovalMismatch(ValueError):
    """Raised by approve() when package_id isn't the application's latest built package --
    guards against approving a stale package left open in an old browser tab after a newer
    one was built."""


def get_application(conn: sqlite3.Connection, app_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM application_records WHERE id = ?", (app_id,)).fetchone()
    return dict(row) if row else None


def get_application_for_listing(conn: sqlite3.Connection, listing_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM application_records WHERE listing_id = ? ORDER BY created_at DESC LIMIT 1", (listing_id,)
    ).fetchone()
    return dict(row) if row else None


def create_prepared_application(
    conn: sqlite3.Connection,
    listing_id: str,
    resume_version: str,
    next_action: str = "Awaiting your review and approval before any submission.",
) -> dict:
    """The declared writer for a new `prepared` application record (Release 3 bridge,
    2026-09-13) -- the same row app/workers/pipeline.py's run_once inserts after tailoring,
    now callable by the new pipeline's bridge without a raw INSERT elsewhere. `prepared` is
    the status form_filler.fill_application requires; nothing here approves or submits."""
    from app.tasks.models import new_id

    app_id = new_id()
    conn.execute(
        """
        INSERT INTO application_records (
            id, listing_id, status, resume_version, next_action, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (app_id, listing_id, STATUS_PREPARED, resume_version, next_action, now_iso(), now_iso()),
    )
    conn.commit()
    return get_application(conn, app_id)


def _transition(conn: sqlite3.Connection, app_id: str, new_status: str, next_action: str) -> dict:
    app = get_application(conn, app_id)
    if app is None:
        raise ValueError(f"no application record {app_id}")
    allowed = VALID_APP_TRANSITIONS.get(app["status"], set())
    if new_status not in allowed:
        raise InvalidApplicationTransition(
            f"cannot move application {app_id} from {app['status']!r} to {new_status!r}"
        )
    conn.execute(
        "UPDATE application_records SET status = ?, next_action = ?, updated_at = ? WHERE id = ?",
        (new_status, next_action, now_iso(), app_id),
    )
    conn.commit()
    return get_application(conn, app_id)


def mark_prepared_after_tailoring(conn: sqlite3.Connection, app_id: str, resume_version: str) -> dict:
    """needs_clarification -> prepared, called ONLY by tailoring.tailor_on_demand once the
    user has explicitly requested a tailored resume for a listing that needed clarification.
    Never called automatically by the pipeline."""
    conn.execute(
        "UPDATE application_records SET resume_version = ?, updated_at = ? WHERE id = ?",
        (resume_version, now_iso(), app_id),
    )
    conn.commit()
    return _transition(conn, app_id, STATUS_PREPARED, "Tailored resume ready. Review and fill the application when ready.")


def mark_awaiting_approval(conn: sqlite3.Connection, app_id: str, package_id: str) -> dict:
    """prepared -> awaiting_approval, called by submission.build_and_present_package once a
    fresh review package has been built."""
    conn.execute(
        "UPDATE application_records SET approved_package_id = ?, updated_at = ? WHERE id = ?",
        (package_id, now_iso(), app_id),
    )
    conn.commit()
    return _transition(conn, app_id, STATUS_AWAITING_APPROVAL, "Review the package and approve it before it can be submitted.")


def approve(conn: sqlite3.Connection, app_id: str, package_id: str) -> dict:
    """`approve()` IS the human approval act for the `submit_application` gate
    (app/tasks/approval_gates.py) -- the route calling this is itself the user's click, so it
    only records the approval (approval_gates.record_approval); it does not also consume one.
    `submission.submit_application` is the consumer (approval_gates.enforce_gate). Approves
    the EXACT package by id; raises PackageApprovalMismatch if package_id isn't the
    application's current latest built package."""
    app = get_application(conn, app_id)
    if app is None:
        raise ValueError(f"no application record {app_id}")
    row = conn.execute(
        "SELECT id, package_hash FROM application_packages WHERE application_id = ? ORDER BY built_at DESC LIMIT 1",
        (app_id,),
    ).fetchone()
    if row is None or row["id"] != package_id:
        raise PackageApprovalMismatch(
            f"package {package_id!r} is not application {app_id}'s latest built package"
        )
    approval_gates.record_approval(
        conn, "submit_application", scope_type="application", scope_id=app_id, content_hash=row["package_hash"]
    )
    conn.execute(
        "UPDATE application_records SET approved_package_id = ?, approved_package_hash = ?, updated_at = ? WHERE id = ?",
        (package_id, row["package_hash"], now_iso(), app_id),
    )
    conn.execute(
        "UPDATE application_packages SET status = 'approved', approved_at = ? WHERE id = ?",
        (now_iso(), package_id),
    )
    conn.commit()
    return _transition(
        conn, app_id, STATUS_APPROVED,
        "Approved for this exact package. The agent will submit it and verify the outcome.",
    )


def invalidate_approval(conn: sqlite3.Connection, app_id: str, reason: str) -> dict:
    """approved -> awaiting_approval: the pre-submission material-change guard. Called when a
    rebuilt package hash no longer matches what was approved -- never submit stale content."""
    return _transition(conn, app_id, STATUS_AWAITING_APPROVAL, f"Approval invalidated: {reason}. Review and re-approve.")


def begin_submission(conn: sqlite3.Connection, app_id: str) -> dict:
    """approved -> submitting, the lock state. Called ONLY by
    app/workers/submission.submit_application -- never by a web route directly."""
    return _transition(conn, app_id, STATUS_SUBMITTING, "Submission in progress.")


def mark_submitted_confirmed(conn: sqlite3.Connection, app_id: str, evidence: dict) -> dict:
    """Only call after positive confirmation evidence was found on the resulting page (never
    from a click alone) -- see app/tools/browser_automation.submit_form. Replaces the old
    confirm_submitted's "human tells us it happened" meaning; now the agent tells us, with
    stored evidence, after actually performing and verifying the submission."""
    conn.execute(
        "UPDATE application_records SET submitted_at = ?, submitted_evidence = ?, updated_at = ? WHERE id = ?",
        (now_iso(), json.dumps(evidence), now_iso(), app_id),
    )
    conn.commit()
    return _transition(
        conn, app_id, STATUS_SUBMITTED_CONFIRMED,
        "Submitted and confirmed. Tracked; no further action needed unless the employer responds.",
    )


def mark_submission_failed(conn: sqlite3.Connection, app_id: str, error: str) -> dict:
    return _transition(conn, app_id, STATUS_SUBMISSION_FAILED, f"Submission failed: {error}")


def mark_submission_outcome_unknown(conn: sqlite3.Connection, app_id: str, detail: str) -> dict:
    """The submit control was clicked but no confirmation evidence was found -- never guessed
    either way. Requires manual resolution (see app/workers/submission.py's two manual-
    reconciliation routes) rather than an automatic retry."""
    return _transition(conn, app_id, STATUS_SUBMISSION_OUTCOME_UNKNOWN, f"Outcome uncertain: {detail}. Needs manual confirmation.")


def mark_waiting_for_user(conn: sqlite3.Connection, app_id: str, reason: str) -> dict:
    """A submission attempt stopped before any click occurred (login wall, CAPTCHA,
    attestation, unsupported interaction) -- the user's direct participation is needed."""
    return _transition(conn, app_id, STATUS_WAITING_FOR_USER, f"Needs you: {reason}")


def retry_from_failure(conn: sqlite3.Connection, app_id: str) -> dict:
    """From submission_failed/waiting_for_user. Compares the current latest
    application_packages row's hash to approved_package_hash: equal -> back to 'approved' (a
    safe retry -- the user already approved this exact content, no new click needed from
    them); different -> back to 'prepared' (nothing valid to retry; must rebuild and
    re-approve)."""
    app = get_application(conn, app_id)
    if app is None:
        raise ValueError(f"no application record {app_id}")
    row = conn.execute(
        "SELECT package_hash FROM application_packages WHERE application_id = ? ORDER BY built_at DESC LIMIT 1",
        (app_id,),
    ).fetchone()
    if row is not None and row["package_hash"] == app["approved_package_hash"]:
        return _transition(conn, app_id, STATUS_APPROVED, "Retrying the same approved package.")
    return _transition(conn, app_id, STATUS_PREPARED, "Package changed since approval -- rebuild and re-approve before retrying.")


def reject(conn: sqlite3.Connection, app_id: str) -> dict:
    """The `delete_or_withdraw_application` approval gate is enforced here (the consumer
    side) -- the caller (a web route, itself a real user click) must have already called
    `approval_gates.record_approval` for this exact application immediately before calling
    this function; see app/web/main.py's reject route."""
    approval_gates.enforce_gate(conn, "delete_or_withdraw_application", scope_type="application", scope_id=app_id)
    return _transition(conn, app_id, STATUS_WITHDRAWN, "Withdrawn by user before submission.")
