"""Inspects a listing's actual application form BEFORE tailoring spends any usage on it.
Read-only inspection, cached by listing so a stable listing is never
redundantly re-inspected -- same cache-key pattern as app/workers/fit.py's content-hash
caching.

Never raises outward: a blocked listing (login wall, CAPTCHA, any browser failure) becomes
blocked_reason rather than halting the whole pipeline run, same "don't crash the run over one
bad listing" pattern already used in app/workers/form_filler.py's _save_blocked_record.

2026-09-11: for Greenhouse listings specifically, this now prefers
app/tools/job_boards.fetch_greenhouse_job_questions -- Greenhouse's OWN public API for the
exact fields their application form renders -- over launching a browser at all. This is NOT a
CAPTCHA workaround: it's a different legitimate, intentionally-public data source that makes a
CAPTCHA-protected page irrelevant to visit in the first place, confirmed live 2026-09-11 after
job-boards.greenhouse.io was found to CAPTCHA-challenge automated Playwright visits (in both
headless and headed mode -- not a fingerprinting artifact, real bot protection this project's
own "no CAPTCHA-solving automation" rule correctly refuses to defeat). Playwright remains the
path for every other ATS/employer domain, unchanged.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Optional

from app.tasks.models import new_id, now_iso
from app.tools import browser_automation, job_boards
from app.workers import credentials as credentials_worker, source_trust

_DECLARATION_KEYWORDS = ("certify", "attest", "signature", "electronic signature")
_ASSESSMENT_KEYWORDS = ("assessment", "quiz", "test your", "coding challenge", "skills test")


def get_cached_discovery(
    conn: sqlite3.Connection, listing_id: str, application_link: str, listing_content_hash: str
) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM requirement_discovery WHERE listing_id = ? AND application_link = ? "
        "AND listing_content_hash = ? ORDER BY discovered_at DESC LIMIT 1",
        (listing_id, application_link, listing_content_hash),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["required_documents_json"] = json.loads(result["required_documents_json"])
    result["required_fields_json"] = json.loads(result["required_fields_json"])
    return result


def save_discovery(
    conn: sqlite3.Connection,
    listing_id: str,
    application_link: str,
    listing_content_hash: str,
    submission_method_supported: bool,
    required_fields: Optional[list] = None,
    requires_account: Optional[bool] = None,
    requires_captcha: Optional[bool] = None,
    has_assessment_or_declaration: Optional[bool] = None,
    blocked_reason: Optional[str] = None,
    screenshot_path: Optional[str] = None,
) -> str:
    discovery_id = new_id()
    conn.execute(
        """
        INSERT INTO requirement_discovery (
            id, listing_id, application_link, listing_content_hash, submission_method_supported,
            required_documents_json, required_fields_json, requires_account, requires_captcha,
            has_assessment_or_declaration, blocked_reason, screenshot_path, discovered_at
        ) VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            discovery_id,
            listing_id,
            application_link,
            listing_content_hash,
            int(submission_method_supported),
            json.dumps([asdict(f) for f in required_fields] if required_fields else []),
            None if requires_account is None else int(requires_account),
            None if requires_captcha is None else int(requires_captcha),
            None if has_assessment_or_declaration is None else int(has_assessment_or_declaration),
            blocked_reason,
            screenshot_path,
            now_iso(),
        ),
    )
    conn.commit()
    return discovery_id


def _classify_and_save_success(
    conn: sqlite3.Connection, listing_id: str, application_link: str, content_hash: str,
    fields: list, screenshot_path: Optional[str] = None,
) -> None:
    """Shared by both discovery paths (Greenhouse JSON API and Playwright): the same
    declaration/assessment keyword classification, applied identically regardless of where
    the field list came from."""
    labels_lower = " ".join((f.label or "").lower() for f in fields)
    has_declaration = any(k in labels_lower for k in _DECLARATION_KEYWORDS)
    has_assessment = any(k in labels_lower for k in _ASSESSMENT_KEYWORDS)
    save_discovery(
        conn, listing_id, application_link, content_hash,
        submission_method_supported=True,
        required_fields=fields,
        requires_account=False,
        requires_captcha=False,
        has_assessment_or_declaration=has_declaration or has_assessment,
        screenshot_path=screenshot_path,
    )


def _try_greenhouse_api(conn: sqlite3.Connection, listing_id: str, application_link: str, content_hash: str) -> bool:
    """Returns True if Greenhouse's own public API supplied the form structure -- in which
    case no browser was ever launched, and Greenhouse's job-boards.greenhouse.io CAPTCHA never
    entered the picture at all. Returns False (not raises) for anything not a Greenhouse URL,
    or if the API call itself fails, so the caller falls back to Playwright."""
    parsed = job_boards.parse_greenhouse_job_url(application_link)
    if parsed is None:
        return False
    raw_fields = job_boards.fetch_greenhouse_job_questions(*parsed)
    if raw_fields is None:
        return False
    fields = [
        browser_automation.FormField(name=f["name"], label=f["label"], field_type=f["field_type"])
        for f in raw_fields
    ]
    _classify_and_save_success(conn, listing_id, application_link, content_hash, fields)
    return True


def discover_requirements(conn: sqlite3.Connection, listing_row: dict) -> dict:
    listing_id = listing_row["id"]
    application_link = listing_row["application_link"]
    content_hash = listing_row["content_hash"]

    cached = get_cached_discovery(conn, listing_id, application_link, content_hash)
    if cached is not None:
        return cached

    if _try_greenhouse_api(conn, listing_id, application_link, content_hash):
        return get_cached_discovery(conn, listing_id, application_link, content_hash)

    host = source_trust.host_of(application_link) or "unknown"
    creds = credentials_worker.get_credentials_for_domain(conn, host)

    try:
        snapshot = browser_automation.extract_form_structure(application_link, headless=True, credentials=creds)
    except browser_automation.LoginWallDetected as exc:
        save_discovery(
            conn, listing_id, application_link, content_hash,
            submission_method_supported=False, requires_account=True, blocked_reason=f"login required: {exc}",
        )
    except browser_automation.CaptchaDetected as exc:
        save_discovery(
            conn, listing_id, application_link, content_hash,
            submission_method_supported=False, requires_captcha=True, blocked_reason=f"CAPTCHA present: {exc}",
        )
    except browser_automation.BrowserAutomationFailed as exc:
        save_discovery(
            conn, listing_id, application_link, content_hash,
            submission_method_supported=False, blocked_reason=str(exc),
        )
    else:
        _classify_and_save_success(conn, listing_id, application_link, content_hash, snapshot.fields, snapshot.screenshot_path)

    return get_cached_discovery(conn, listing_id, application_link, content_hash)
