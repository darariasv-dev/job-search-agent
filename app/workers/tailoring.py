"""Resume tailoring. The structural guarantee that matters, mock or real: this module's
functions have no path to the private preferences table (docs/security.md) — they cannot
leak a private note into an employer-facing document because they never receive
it. `llm_tailor_resume`'s prompt also explicitly forbids fabrication and disclosure, matching
the project rules (CLAUDE.md), on top of that structural guarantee.

Every bullet a generator produces carries the fact ID(s) (app/workers/experience_facts.py) it
was built from (2026-09-10 repair) -- app/tools/fabrication_lint.py is the mandatory
post-generation gate that rejects any bullet with no traceable fact, called by both callers
of these generators (tailor_on_demand below, and app/workers/pipeline.py), never embedded
inside the generators themselves.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from app.pipeline.router import call_model
from app.tasks.models import new_id, now_iso
from app.tools import fabrication_lint, redaction
from app.tools.claude_headless import HeadlessCallFailed
from app.tools.live_mode import use_live_claude
from app.workers import applications, experience_facts, intake, sourcing, verification
from app.workers.intake import ExperienceProfile


@dataclass
class TailoredBullet:
    text: str
    fact_ids: list[str] = field(default_factory=list)


@dataclass
class TailoredResume:
    bullets: list[TailoredBullet]
    header_text: str
    rendered_text: str


TAILORING_PROMPT_TEMPLATE = """{cheat_sheet_rules}

Tailor this resume for a specific job application. You may \
reorder sections and bullets, improve clarity and concision, and use terminology from the \
job description where it accurately describes the candidate's real work. You may NOT invent \
or inflate titles, employers, dates, degrees, certifications, tools, years of experience, \
accomplishments, or numerical results, and you may NOT present adjacent experience as direct \
experience. Do not add a salary expectation. Do not mention any education plans, \
availability constraints, or scheduling reasons not present in the resume below — the only \
source of truth is the resume text and structured facts given here.

Every bullet you write MUST cite the fact_ids of the structured fact(s) below it is built \
from. If you cannot find a structured fact backing a piece of experience, base the bullet on \
the resume text instead and leave fact_ids empty for that bullet — do NOT invent a fact_id, \
and do NOT state a specific number, tool, or employer name that isn't present verbatim in \
either the resume text or a cited fact's statement.

Every bullet must pass all four cheat-sheet questions above -- code checks each bullet after \
you answer and rejects the whole result if any bullet has jargon, sounds like the old job, \
leans on a title, lacks a real number, or uses a vague word.

Formatting: the result must fit on ONE PAGE. Follow standard industry-best-practice resume \
conventions — concise bullet points starting with strong action verbs, reverse-chronological \
order, consistent formatting, no dense paragraphs, no filler. Cut length by tightening \
wording and dropping the least-relevant-to-this-role bullets first, never by shrinking to an \
unreadable font or margin — the constraint is real content editing, not visual compression.

Job: {title} at {employer}
Relevant requirements: {requirements}

Structured, approved facts (cite by ID when a bullet is built from one):
{facts_block}

Original resume:
---
{resume_text}
---

Respond with JSON matching the required schema exactly: a header_text string (name/contact/
summary lines, not fact-bound) and a bullets array, each item a {{"text": ..., "fact_ids": \
[...]}} object.
"""

TAILORING_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "header_text": {"type": "string"},
        "bullets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "fact_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["text", "fact_ids"],
            },
        },
    },
    "required": ["header_text", "bullets"],
}


def _find_fact_for_requirement(facts: list[dict], requirement: str) -> Optional[dict]:
    req_lower = requirement.lower()
    for fact in facts:
        if req_lower in fact["statement"].lower():
            return fact
        if any(req_lower in tag.lower() for tag in fact.get("tags", [])):
            return fact
    return None


def mock_tailor_resume(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    listing_row: dict,
    raw: dict,
    facts: Optional[list[dict]] = None,
) -> TailoredResume:
    facts = facts or []
    matched = [
        req
        for req in (raw.get("mandatory_requirements", []) + raw.get("preferred_requirements", []))
        if req.lower() in (profile.resume_text or "").lower()
    ]
    bullets = []
    for req in matched:
        fact = _find_fact_for_requirement(facts, req)
        bullets.append(
            TailoredBullet(text=f"- Experience with {req}", fact_ids=[fact["display_id"]] if fact else [])
        )
    header_text = (
        f"Tailored for: {listing_row['title']} at {listing_row['employer']}\n"
        f"(Phase 2 mock tailoring — reordering only, no rewording yet.)"
    )
    highlight = "\n".join(b.text for b in bullets)
    result_text = (
        f"{header_text}\n\n"
        f"Relevant experience highlighted for this role:\n{highlight}\n\n"
        f"--- Original resume content follows, unmodified ---\n{profile.resume_text or ''}"
    )
    redaction.scan_and_raise(
        conn, result_text, f"tailored resume for {listing_row['title']} at {listing_row['employer']}"
    )
    return TailoredResume(bullets=bullets, header_text=header_text, rendered_text=result_text)


def llm_tailor_resume(
    conn: sqlite3.Connection,
    profile: ExperienceProfile,
    listing_row: dict,
    raw: dict,
    facts: Optional[list[dict]] = None,
    task_id: Optional[str] = None,
) -> TailoredResume:
    """Real tailoring via headless Claude. Raises HeadlessCallFailed on failure — same
    caller-decides policy as app/workers/fit.py."""
    requirements = raw.get("mandatory_requirements", []) + raw.get("preferred_requirements", [])
    from app.pipeline import cheat_sheet

    prompt = TAILORING_PROMPT_TEMPLATE.format(
        cheat_sheet_rules=cheat_sheet.RULES_TEXT,
        title=listing_row.get("title"),
        employer=listing_row.get("employer"),
        requirements=", ".join(requirements),
        facts_block=experience_facts.format_facts_for_prompt(facts or []),
        resume_text=profile.resume_text or "",
    )
    # Fully on the harness router now (user-approved, closing the "Release 3 bridge"
    # gap docs/gaps intended to close later -- call_model resolves model tier/pin
    # internally from purpose, no separate resolve_model call needed).
    result_text = call_model(
        conn, prompt, purpose="resume_tailoring", task_id=task_id, json_schema=TAILORING_JSON_SCHEMA
    )
    try:
        parsed = json.loads(result_text)
    except json.JSONDecodeError as exc:
        raise HeadlessCallFailed(f"tailoring did not return valid JSON: {result_text[:300]}") from exc
    for key in TAILORING_JSON_SCHEMA["required"]:
        if key not in parsed:
            raise HeadlessCallFailed(f"tailoring response missing required key: {key}")

    bullets = [TailoredBullet(text=b["text"], fact_ids=b.get("fact_ids", [])) for b in parsed["bullets"]]
    # The Resume Cheat Sheet (2026-09-14): enforced in code on the generated bullets, not just
    # asked for in the prompt. Raises CheatSheetViolation (a FabricationDetected) -- callers
    # already treat that as "reject this tailoring, a human looks at it".
    cheat_sheet.enforce(cheat_sheet.check_bullets(
        bullets, listing_row.get("description_text") or listing_row.get("description") or "", requirements,
        facts_by_id={f["display_id"]: f for f in (facts or []) if f.get("display_id")},
    ))
    header_text = parsed["header_text"]
    rendered_text = header_text + "\n\n" + "\n".join(b.text for b in bullets)
    redaction.scan_and_raise(
        conn, rendered_text, f"tailored resume for {listing_row.get('title')} at {listing_row.get('employer')}"
    )
    return TailoredResume(bullets=bullets, header_text=header_text, rendered_text=rendered_text)


def save_resume_version(conn: sqlite3.Connection, listing_id: str, content: str) -> str:
    version_id = new_id()
    existing_count = conn.execute(
        "SELECT COUNT(*) AS c FROM resume_versions WHERE listing_id = ?", (listing_id,)
    ).fetchone()["c"]
    version_label = f"v{existing_count + 1}"
    conn.execute(
        "INSERT INTO resume_versions (id, listing_id, version_label, content, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (version_id, listing_id, version_label, content, now_iso()),
    )
    conn.commit()
    return version_label


def tailor_on_demand(conn: sqlite3.Connection, application_id: str, task_id: Optional[str] = None) -> str:
    """Economy mode (2026-09-10): the ONLY place a needs_clarification-bucket listing gets
    tailored -- deliberately NOT automatic. pipeline.run_once creates such an application at
    applications.STATUS_NEEDS_CLARIFICATION with no resume_version, specifically so a Claude
    call is never spent tailoring a listing the user hasn't yet reviewed (e.g. rejected an
    unacceptable on-call requirement or an above-target salary range shown in the fit
    assessment). This function is the explicit-selection trigger: called only by
    POST /applications/{id}/generate-tailored-resume, never by a worker or the pipeline.
    Raises HeadlessCallFailed on failure (same caller-decides policy as fit/sourcing);
    ValueError if the application isn't at STATUS_NEEDS_CLARIFICATION."""
    app = applications.get_application(conn, application_id)
    if app is None:
        raise ValueError(f"no application record {application_id}")
    if app["status"] != applications.STATUS_NEEDS_CLARIFICATION:
        raise ValueError(
            f"application {application_id} is at status {app['status']!r}, not "
            f"{applications.STATUS_NEEDS_CLARIFICATION!r} -- nothing to tailor on demand"
        )
    listing_row = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (app["listing_id"],)).fetchone())
    raw = sourcing.get_listing_raw_requirements(conn, listing_row["id"]) or {}
    profile = intake.get_profile(conn)

    # Re-verify open status immediately before spending a tailoring call (gap-register G8) --
    # a needs_clarification listing may have sat unreviewed for a while before the user
    # explicitly requested tailoring here.
    verify_result = verification.verify_listing(listing_row["application_link"])
    verification.record_verification(conn, listing_row["id"], verify_result)
    if verify_result.status == verification.STATUS_VERIFIED_CLOSED:
        raise ValueError(
            f"listing {listing_row['id']} is confirmed closed ({verify_result.evidence}) -- "
            "nothing to tailor"
        )

    facts = experience_facts.get_approved_facts(conn)
    facts_by_id = {f["display_id"]: f for f in facts}
    if use_live_claude():
        tailored = llm_tailor_resume(conn, profile, listing_row, raw, facts=facts, task_id=task_id)
    else:
        tailored = mock_tailor_resume(conn, profile, listing_row, raw, facts=facts)
    # Raises fabrication_lint.FabricationDetected, let uncaught -- this is a single,
    # explicit, user-triggered action (never the pipeline), so the caller/route surfaces the
    # error rather than this function swallowing it.
    fabrication_lint.lint_tailored_resume(conn, facts_by_id, tailored)
    version_label = save_resume_version(conn, listing_row["id"], tailored.rendered_text)
    applications.mark_prepared_after_tailoring(conn, application_id, version_label)
    return version_label
