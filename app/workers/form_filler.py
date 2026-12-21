"""Fills a real job-application form for an application that has already been fit-assessed
and tailored (app/workers/pipeline.py leaves it at 'prepared'). Ties together
app/tools/browser_automation.py (the Playwright wrapper), app/workers/source_trust.py (which
domain the listing came from), app/workers/credentials.py (login for accounts the user
already created), app/workers/profile_builder.py (what to fill in with), and
app/workers/answer_library.py (reusable, meaning-keyed answers for open-ended questions).

Graduated trust: the first ~AGENT_FORM_FILL_SUPERVISED_THRESHOLD user-approved supervised
fills on verified_ats listings unlock unattended (headless) filling for future verified_ats
listings. employer_domain_unverified listings always fill supervised, regardless of the
counter. This ONLY affects
whether a human watches the FILL step and is UNRELATED to submission approval, which is a
separate concern owned by app/workers/submission.py: filling can graduate to unattended,
submitting never does, no matter how many prior submissions succeeded. Approving a fill here
never transitions application_records.status.
"""
from __future__ import annotations

import json
import os
import sqlite3
from typing import Optional

from app.tasks.models import Message, Task, new_id, now_iso
from app.tasks.state_machine import transition
from app.tools import browser_automation, credentials as credentials_tools
from app.pipeline.router import call_model
from app.tools.claude_headless import HeadlessCallFailed
from app.tools.live_mode import use_live_claude
from app.workers import (
    answer_library,
    applications,
    credentials as credentials_worker,
    knockouts,
    profile_builder,
    source_trust,
    verification,
)

MODE_SUPERVISED = "supervised"
MODE_UNATTENDED = "unattended"
# User policy 2026-09-13 (docs/submission_policy.md): the agent fills on the user's behalf
# in a VISIBLE browser while the machine is on and active -- no person at the keyboard, no
# stdin pause; proceeds past a CAPTCHA marker only when no challenge is visible, otherwise
# blocks and hands off. Result is pending_review, exactly like supervised. Does NOT count
# toward unattended graduation (should_run_unattended counts supervised only).
MODE_AGENT_ATTENDED = "agent_attended"
ATTENDED_MODES = (MODE_SUPERVISED, MODE_AGENT_ATTENDED)

STATUS_PENDING_REVIEW = "pending_review"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_BLOCKED_LOGIN = "blocked_login_required"
STATUS_BLOCKED_CAPTCHA = "blocked_captcha"
STATUS_BLOCKED_CLOSED = "blocked_closed"
STATUS_FAILED = "failed"

VALID_FORM_FILL_TRANSITIONS = {
    STATUS_PENDING_REVIEW: {STATUS_APPROVED, STATUS_REJECTED},
    STATUS_APPROVED: set(),
    STATUS_REJECTED: set(),
    STATUS_BLOCKED_LOGIN: set(),
    STATUS_BLOCKED_CAPTCHA: set(),
    STATUS_BLOCKED_CLOSED: set(),
    STATUS_FAILED: set(),
}
# Blocked/failed rows are terminal per-attempt; a retry calls fill_application() again, which
# creates a NEW form_fill_records row -- never mutates a blocked one. Same "new row per
# attempt, never overwrite" ethos as fit_assessments.

FIELD_OUTCOME_AUTO_FILLED = "auto_filled"
FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER = "needs_exact_user_answer"
FIELD_OUTCOME_NEEDS_USER_ONLY = "needs_user_only"
FIELD_OUTCOME_REUSED_APPROVED_ANSWER = "reused_approved_answer"

DEFAULT_SUPERVISED_THRESHOLD = 30

FORM_MAPPING_SCHEMA = {
    "type": "object",
    "properties": {
        "field_mappings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field_name": {"type": "string"},
                    "field_label": {"type": "string"},
                    "outcome": {
                        "type": "string",
                        "enum": [
                            FIELD_OUTCOME_AUTO_FILLED,
                            FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER,
                            FIELD_OUTCOME_NEEDS_USER_ONLY,
                        ],
                    },
                    "value": {"type": ["string", "null"]},
                    "reason": {"type": "string"},
                    "question_meaning": {
                        "type": ["string", "null"],
                        "enum": list(answer_library.QUESTION_MEANINGS) + [None],
                    },
                },
                "required": ["field_name", "field_label", "outcome", "reason"],
            },
        }
    },
    "required": ["field_mappings"],
}

FORM_FILL_PROMPT_TEMPLATE = """You are mapping a candidate's profile onto a real job \
application form's fields. For EACH field below, classify it into exactly one outcome:
- auto_filled: routine identity/contact/work-history/standard yes-no eligibility fields \
where the profile already contains the exact answer. Provide the exact value.
- needs_exact_user_answer: salary expectation, availability/start-date statement, or \
education-in-progress disclosure. NEVER invent a value -- leave value null. If the field \
clearly matches one of these known meanings, set question_meaning: current_residence_city_state, \
planned_residence_city_state, planned_move_date, work_location_availability, \
desired_salary_amount, earliest_start_date, notice_period_days. Set question_meaning ONLY \
when confident of the exact semantic match -- null otherwise. Never guess a meaning just \
because two questions share keywords; current residence, planned residence, and move date \
are always distinct meanings, never interchangeable.
- needs_user_only: EEO/demographic/disability/veteran-status questions, legal declarations, \
attestations, or signatures. NEVER attempt these -- leave value null and question_meaning null.
If in doubt between auto_filled and a needs_* category, choose needs_* -- under-filling is \
always safer than guessing.

Candidate profile:
{profile_json}

Form fields:
{fields_json}

Respond with JSON matching the required schema exactly.
"""

_NEEDS_USER_ONLY_KEYWORDS = (
    "veteran", "disability", "race", "ethnicity", "gender", "sex", "orientation",
    "pronoun", "ssn", "social security", "eeo", "certify", "attest", "signature", "consent",
)
_NEEDS_EXACT_ANSWER_KEYWORDS = (
    "salary", "compensation", "pay expectation", "availability", "start date",
    "currently enrolled", "education status",
)


def _supervised_threshold() -> int:
    return int(os.environ.get("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", str(DEFAULT_SUPERVISED_THRESHOLD)))


def should_run_unattended(conn: sqlite3.Connection) -> bool:
    """Read-only, deterministic given DB state. Only counts fills whose listing was
    verified_ats at fill time (the listing_source_confidence snapshot on the fill record) --
    employer_domain_unverified fills never accrue toward, or benefit from, graduation,
    regardless of the flat global count."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM form_fill_records "
        "WHERE mode = ? AND status = ? AND listing_source_confidence = ?",
        (MODE_SUPERVISED, STATUS_APPROVED, source_trust.SOURCE_VERIFIED_ATS),
    ).fetchone()
    return row["c"] >= _supervised_threshold()


def _mapping(f, outcome: str, value, reason: str) -> dict:
    return {"field_name": f.name, "field_label": f.label, "outcome": outcome, "value": value, "reason": reason}


def mock_map_form_fields(profile_json: dict, fields: list) -> list[dict]:
    """Deterministic, fail-closed heuristic: an unrecognized field defaults to
    needs_user_only, never auto_filled. Used whenever AGENT_USE_LIVE_CLAUDE is off, and
    directly unit-testable without any LLM call."""
    identity = profile_json.get("application_identity", {})
    out = []
    for f in fields:
        label_lower = (f.label or "").lower()
        if any(k in label_lower for k in _NEEDS_USER_ONLY_KEYWORDS):
            out.append(_mapping(f, FIELD_OUTCOME_NEEDS_USER_ONLY, None, "matches a legal/EEO keyword"))
        elif any(k in label_lower for k in _NEEDS_EXACT_ANSWER_KEYWORDS):
            out.append(_mapping(f, FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER, None, "requires your exact answer"))
        elif "email" in label_lower and identity.get("email"):
            out.append(_mapping(f, FIELD_OUTCOME_AUTO_FILLED, identity["email"], "matched identity.email"))
        elif "phone" in label_lower and identity.get("phone"):
            out.append(_mapping(f, FIELD_OUTCOME_AUTO_FILLED, identity["phone"], "matched identity.phone"))
        elif "first name" in label_lower and identity.get("legal_first_name"):
            out.append(_mapping(f, FIELD_OUTCOME_AUTO_FILLED, identity["legal_first_name"], "matched identity.legal_first_name"))
        elif "last name" in label_lower and identity.get("legal_last_name"):
            out.append(_mapping(f, FIELD_OUTCOME_AUTO_FILLED, identity["legal_last_name"], "matched identity.legal_last_name"))
        else:
            out.append(_mapping(f, FIELD_OUTCOME_NEEDS_USER_ONLY, None, "no confident automatic match"))
    return out


def llm_map_form_fields(conn: sqlite3.Connection, profile_json: dict, fields: list, task_id: Optional[str] = None) -> list[dict]:
    prompt = FORM_FILL_PROMPT_TEMPLATE.format(
        profile_json=json.dumps(profile_json),
        fields_json=json.dumps([f.__dict__ for f in fields]),
    )
    # Fully on the harness router now (user-approved, closing the "Release 3 bridge"
    # gap docs/gaps intended to close later) -- call_model resolves the in-code
    # employer-facing pin (app.pipeline.router.EMPLOYER_FACING_STRONG) internally
    # from purpose, so form_fill_mapping still runs on the strong tier, never the
    # cheap default; no separate resolve_model call needed.
    result_text = call_model(
        conn, prompt, purpose="form_fill_mapping", task_id=task_id, json_schema=FORM_MAPPING_SCHEMA
    )
    try:
        envelope = json.loads(result_text)
    except json.JSONDecodeError as exc:
        raise HeadlessCallFailed(f"form-field mapping did not return valid JSON: {result_text[:300]}") from exc
    if "field_mappings" not in envelope:
        raise HeadlessCallFailed("form-field mapping response missing 'field_mappings'")
    return envelope["field_mappings"]


def _apply_answer_library(conn: sqlite3.Connection, mappings: list[dict]) -> list[dict]:
    """Downgrades a needs_exact_user_answer mapping to reused_approved_answer when its
    question_meaning has a current, unexpired approved answer -- never for needs_user_only
    (those never carry a question_meaning to begin with) and never by keyword guessing, only
    by exact meaning match via app/workers/answer_library.get_approved_answer."""
    for mapping in mappings:
        if mapping.get("outcome") != FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER:
            continue
        meaning = mapping.get("question_meaning")
        if not meaning:
            continue
        approved = answer_library.get_approved_answer(conn, meaning)
        if approved is None:
            continue
        mapping["outcome"] = FIELD_OUTCOME_REUSED_APPROVED_ANSWER
        mapping["value"] = approved["answer_value"]
        mapping["reason"] = f"reused approved answer (source: {approved['source']}, approved {approved['approved_at'][:10]})"
    return mappings


def classify_form_fields(conn: sqlite3.Connection, profile_json: dict, fields: list, task_id: Optional[str] = None) -> list[dict]:
    mappings = (
        llm_map_form_fields(conn, profile_json, fields, task_id=task_id)
        if use_live_claude()
        else mock_map_form_fields(profile_json, fields)
    )
    mappings = _apply_answer_library(conn, mappings)
    # Knock-out pre-scan (2026-09-28, career-ops port): deterministic, runs on every mapper's
    # output before any value can reach fill_form -- see app/workers/knockouts.py.
    return knockouts.apply_knockout_prescan(conn, mappings, protected_keywords=_NEEDS_USER_ONLY_KEYWORDS)


def _save_record(conn, application_id, listing, host, mode, status, filled_fields, unresolved, screenshot_path=None, error=None) -> str:
    record_id = new_id()
    conn.execute(
        """
        INSERT INTO form_fill_records (
            id, application_id, listing_id, platform_domain, listing_source_confidence,
            mode, status, filled_fields, unresolved_fields, screenshot_path, error, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record_id, application_id, listing["id"], host, listing["source_confidence"],
            mode, status, json.dumps(filled_fields), json.dumps(unresolved), screenshot_path,
            error, now_iso(),
        ),
    )
    conn.commit()
    return record_id


def _save_blocked_record(conn, application_id, listing, host, mode, status, error, snapshot=None) -> dict:
    """A blocked fill still records what the page showed when `snapshot` (a FormSnapshot taken
    before the wall) is available: every field as unresolved with reason 'blocked', plus the
    screenshot -- so a blocked_captcha row is diagnosable, not empty (2026-09-13)."""
    unresolved = [
        {"field_name": f.name, "field_label": f.label, "reason_category": "blocked", "question": error}
        for f in (snapshot.fields if snapshot is not None else [])
    ]
    record_id = _save_record(conn, application_id, listing, host, mode, status, {}, unresolved,
                             screenshot_path=getattr(snapshot, "screenshot_path", None), error=error)
    return {"form_fill_record_id": record_id, "mode": mode, "status": status, "unresolved_count": len(unresolved),
            "screenshot_path": getattr(snapshot, "screenshot_path", None)}


def record_user_answers(conn: sqlite3.Connection, record_id: str, answers: dict) -> dict:
    """The declared writer for the USER's own answers to a fill record's unresolved fields
    (Release 3, 2026-09-13): `answers` maps field_name (or exact field_label) -> value, typed
    by the user, never by a model. Each answered field moves from unresolved_fields into
    filled_fields (label -> value, as the fill itself records) so the next package build binds
    it; the record keeps its status. Unknown names are reported, not guessed. Because the
    package content changes, any earlier package approval becomes stale by construction (the
    hash no longer matches) and must be redone."""
    rec = get_form_fill_record(conn, record_id)
    if rec is None:
        raise ValueError(f"no form fill record {record_id}")
    filled = dict(rec.get("filled_fields") or {})
    unresolved = list(rec.get("unresolved_fields") or [])
    applied, unknown = [], []
    for key, value in answers.items():
        if value in (None, ""):
            continue
        hit = next((u for u in unresolved if u.get("field_name") == key or u.get("field_label") == key), None)
        if hit is None:
            # A re-answer for a field already in filled_fields, addressed by its exact label
            # -- the user correcting an earlier value. Anything else is unknown, never guessed.
            if key in filled:
                filled[key] = value
                applied.append({"field_name": None, "field_label": key, "value": value, "source": "user", "replaced": True})
            else:
                unknown.append(key)
            continue
        label = hit.get("field_label") or hit.get("field_name") or key
        filled[label] = value
        unresolved = [u for u in unresolved if u is not hit]
        applied.append({"field_name": hit.get("field_name"), "field_label": label, "value": value, "source": "user"})
    conn.execute(
        "UPDATE form_fill_records SET filled_fields = ?, unresolved_fields = ? WHERE id = ?",
        (json.dumps(filled), json.dumps(unresolved), record_id),
    )
    conn.commit()
    return {"record_id": record_id, "applied": applied, "unknown": unknown, "unresolved_left": len(unresolved)}


def _create_waiting_for_user_task(conn, application_id: str, record_id: str, unresolved: list[dict]) -> None:
    task = Task(
        owner="user",
        goal=f"Answer required fields for application {application_id}'s form fill",
        expected_deliverable="answers for every field the form-filler could not fill on its own",
        acceptance_criteria=["every needs_exact_user_answer/needs_user_only field has an answer"],
        priority=5,
    )
    task.insert(conn)
    task = transition(conn, task, "ready")
    task = transition(conn, task, "running")
    task = transition(conn, task, "waiting_for_user")
    questions = "; ".join(f"{f['field_label']} ({f['reason_category']})" for f in unresolved)
    Message(
        task_id=task.id,
        sender="coordinator",
        recipient="user",
        message_type="question",
        content=f"This application's form has fields I can't fill on my own: {questions}. "
        f"Review and answer them on the application page (form fill {record_id}).",
        idempotency_key=f"form-fill-unresolved-{record_id}",
    ).insert(conn)


def fill_application(conn: sqlite3.Connection, application_id: str, task_id: Optional[str] = None, wait_for_input=None,
                     attended_by_agent: bool = False) -> dict:
    app = applications.get_application(conn, application_id)
    if app is None:
        raise ValueError(f"no application record {application_id}")
    if app["status"] != applications.STATUS_PREPARED:
        raise ValueError(
            f"application {application_id} is at status {app['status']!r}, not "
            f"{applications.STATUS_PREPARED!r} -- fit-assessment and tailoring "
            "(app/workers/pipeline.py) must complete first"
        )
    listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (app["listing_id"],)).fetchone())
    host = source_trust.host_of(listing["application_link"]) or "unknown"

    verify_result = verification.verify_listing(listing["application_link"])
    verification.record_verification(conn, listing["id"], verify_result)
    if verify_result.status == verification.STATUS_VERIFIED_CLOSED:
        # Cheaper and faster than discovering staleness via a full browser launch (confirmed
        # live 2026-09-10) -- skip Playwright entirely once closure is positively confirmed.
        # inaccessible/parse_failure do NOT block here: can't-confirm is not confirmed-closed.
        return _save_blocked_record(
            conn, application_id, listing, host, MODE_SUPERVISED, STATUS_BLOCKED_CLOSED, verify_result.evidence
        )

    mode = MODE_SUPERVISED
    if attended_by_agent:
        from app.tools import machine_state

        awake, why = machine_state.machine_is_awake()
        if not awake:
            return _save_blocked_record(conn, application_id, listing, host, MODE_AGENT_ATTENDED, STATUS_FAILED,
                                        f"machine_not_active: {why}")
        mode = MODE_AGENT_ATTENDED
        wait_for_input = browser_automation.agent_confirms
    elif listing["source_confidence"] == source_trust.SOURCE_VERIFIED_ATS and should_run_unattended(conn):
        mode = MODE_UNATTENDED
    headless = mode == MODE_UNATTENDED

    creds = credentials_worker.get_credentials_for_domain(conn, host)
    profile_json = profile_builder.get_confirmed_profile_json(conn)
    mappings: list[dict] = []

    def _classify(snapshot) -> dict:
        mappings.extend(classify_form_fields(conn, profile_json, snapshot.fields, task_id=task_id))
        return {m["field_name"]: m["value"] for m in mappings if m["outcome"] == FIELD_OUTCOME_AUTO_FILLED and m.get("value")}

    try:
        if mode in ATTENDED_MODES and wait_for_input is not None:
            # Release 3 (2026-09-13): a supervised fill WITH a human channel (`wait_for_input`,
            # supplied only by the user's own `jobs fill` run) uses ONE visible page -- the
            # human clears any login wall / CAPTCHA themselves (never the agent), and
            # extraction and filling happen on that same page (a second browser context
            # would meet the wall again). Without a human channel -- every automated caller
            # -- the fail-closed two-call path below is unchanged: a wall blocks the fill.
            _snapshot, filled_snapshot = browser_automation.extract_and_fill_supervised(
                listing["application_link"], _classify, creds, wait_for_input=wait_for_input,
                human_present=(mode == MODE_SUPERVISED),
            )
        else:
            snapshot = browser_automation.extract_form_structure(listing["application_link"], headless, creds)
            values = _classify(snapshot)
            filled_snapshot = browser_automation.fill_form(listing["application_link"], headless, values, creds)
    except browser_automation.LoginWallDetected as exc:
        return _save_blocked_record(conn, application_id, listing, host, mode, STATUS_BLOCKED_LOGIN, str(exc), snapshot=getattr(exc, "snapshot", None))
    except browser_automation.CaptchaDetected as exc:
        return _save_blocked_record(conn, application_id, listing, host, mode, STATUS_BLOCKED_CAPTCHA, str(exc), snapshot=getattr(exc, "snapshot", None))
    except browser_automation.BrowserAutomationFailed as exc:
        return _save_blocked_record(conn, application_id, listing, host, mode, STATUS_FAILED, str(exc), snapshot=getattr(exc, "snapshot", None))

    filled_fields = {m["field_label"]: m["value"] for m in mappings if m["outcome"] == FIELD_OUTCOME_AUTO_FILLED}
    unresolved = [
        {
            "field_name": m["field_name"],
            "field_label": m["field_label"],
            "reason_category": m["outcome"],
            "question": m["reason"],
        }
        for m in mappings
        if m["outcome"] != FIELD_OUTCOME_AUTO_FILLED
    ]

    record_id = _save_record(
        conn, application_id, listing, host, mode, STATUS_PENDING_REVIEW,
        filled_fields, unresolved, filled_snapshot.screenshot_path,
    )
    if unresolved:
        _create_waiting_for_user_task(conn, application_id, record_id, unresolved)
    return {"form_fill_record_id": record_id, "mode": mode, "status": STATUS_PENDING_REVIEW, "unresolved_count": len(unresolved)}


def get_form_fill_record(conn: sqlite3.Connection, record_id: str) -> Optional[dict]:
    row = conn.execute("SELECT * FROM form_fill_records WHERE id = ?", (record_id,)).fetchone()
    if not row:
        return None
    record = dict(row)
    record["filled_fields"] = json.loads(record["filled_fields"])
    record["unresolved_fields"] = json.loads(record["unresolved_fields"])
    return record


def get_latest_form_fill_record(conn: sqlite3.Connection, application_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT id FROM form_fill_records WHERE application_id = ? ORDER BY created_at DESC LIMIT 1",
        (application_id,),
    ).fetchone()
    return get_form_fill_record(conn, row["id"]) if row else None


def _transition(conn: sqlite3.Connection, record_id: str, current_status: str, new_status: str) -> dict:
    allowed = VALID_FORM_FILL_TRANSITIONS.get(current_status, set())
    if new_status not in allowed:
        raise ValueError(f"cannot move form fill {record_id} from {current_status!r} to {new_status!r}")
    conn.execute("UPDATE form_fill_records SET status = ? WHERE id = ?", (new_status, record_id))
    conn.commit()
    return get_form_fill_record(conn, record_id)


def approve_fill(conn: sqlite3.Connection, record_id: str) -> dict:
    """A SEPARATE, additional gate from applications.approve/confirm_submitted, which are
    UNCHANGED -- this function never transitions application_records.status. Marking a fill
    'approved' is exactly what makes it count toward should_run_unattended's graduation
    query -- no separate counter to keep in sync."""
    record = get_form_fill_record(conn, record_id)
    if record is None:
        raise ValueError(f"no form fill record {record_id}")
    result = _transition(conn, record_id, record["status"], STATUS_APPROVED)
    conn.execute("UPDATE form_fill_records SET approved_at = ? WHERE id = ?", (now_iso(), record_id))
    conn.commit()
    return get_form_fill_record(conn, record_id)


def reject_fill(conn: sqlite3.Connection, record_id: str) -> dict:
    record = get_form_fill_record(conn, record_id)
    if record is None:
        raise ValueError(f"no form fill record {record_id}")
    return _transition(conn, record_id, record["status"], STATUS_REJECTED)
