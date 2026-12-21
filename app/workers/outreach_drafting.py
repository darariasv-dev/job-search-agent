"""Deterministic message drafting (2026-09-11, outreach workflow MVP). Templates only in this
phase -- no model call anywhere in this module, so there is no free-text generation slot for
anything to be invented into. Every interpolated value comes from either an approved
experience fact's own `statement`, or the opportunity's own listing/fit-assessment fields.

`strategy` is the deliberately unbuilt seam for a future live drafter: any value other than
"template" raises NotImplementedError rather than silently falling back, so a future
live-drafting path can be added later without this MVP's behavior changing underneath it.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from app.tools import outreach_lint
from app.workers import experience_facts

DRAFT_STRATEGY = "template"
_FACT_ID_RE = re.compile(r"\[(EXP-\d+)\]")


@dataclass
class DraftResult:
    channel: str
    draft_text: str
    cited_fact_ids: list[str] = field(default_factory=list)
    cited_opportunity_fields: list[str] = field(default_factory=list)
    clarification_questions: list[str] = field(default_factory=list)


def _load_fit_assessment(conn: sqlite3.Connection, listing_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM fit_assessments WHERE listing_id = ? ORDER BY created_at DESC LIMIT 1", (listing_id,)
    ).fetchone()
    if row is None:
        return None
    return {
        "mandatory_requirements": json.loads(row["mandatory_requirements"]),
        "preferred_requirements": json.loads(row["preferred_requirements"]),
        "bucket": row["bucket"],
        "open_questions": json.loads(row["open_questions"]),
    }


def select_grounding_fact(fit_assessment: dict, facts_by_id: dict) -> Optional[dict]:
    """The first mandatory requirement marked 'supported' whose evidence cites an approved
    fact -- the natural 'most relevant fact for this opportunity' signal fit.py already
    produces. None if no such requirement exists -- the drafter asks a clarification
    question instead of filling the gap with something unverified."""
    for req in fit_assessment.get("mandatory_requirements", []):
        if req.get("status") != "supported" or not req.get("evidence"):
            continue
        match = _FACT_ID_RE.search(req["evidence"])
        if match and match.group(1) in facts_by_id:
            return facts_by_id[match.group(1)]
    return None


def _reason_for_contacting(category: str) -> str:
    return {
        "recruiter": "I understand you're the point of contact for this opening, so I wanted to introduce myself directly.",
        "hiring_manager": "I believe you lead the team this role reports into, and wanted to reach out directly.",
        "teammate": "I saw you're on the team this role would join, and thought you'd have useful context.",
        "existing_connection": "Since we're connected, I thought I'd reach out directly about this one.",
    }.get(category, "I wanted to reach out directly about this opening.")


def _closing_question(category: str, fit_assessment: dict) -> str:
    mandatory = fit_assessment.get("mandatory_requirements", [])
    open_questions = fit_assessment.get("open_questions", [])
    if category == "recruiter":
        return "Could you share what's driving this specific opening and what you're prioritizing in a candidate?"
    if category == "hiring_manager":
        priority = mandatory[0]["requirement"] if mandatory else "the role's top priority"
        return f"I'd love to hear how {priority} shows up in the day-to-day for this role."
    if category == "teammate":
        if open_questions:
            return open_questions[0]
        req_text = mandatory[0]["requirement"] if mandatory else "the work"
        return f"What's the team's biggest current challenge around {req_text}?"
    if category == "existing_connection":
        return "Would you be up for sharing a bit of team context, or would an introduction make sense?"
    return "Would you be open to sharing more about this opening?"


def draft_message(
    conn: sqlite3.Connection, listing_id: str, contact: dict, strategy: str = DRAFT_STRATEGY, task_id: Optional[str] = None
) -> DraftResult:
    if strategy != DRAFT_STRATEGY:
        raise NotImplementedError(
            f"drafting strategy {strategy!r} is not implemented in this MVP -- only {DRAFT_STRATEGY!r} exists"
        )

    listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
    fit_assessment = _load_fit_assessment(conn, listing_id) or {}
    facts_by_id = {f["display_id"]: f for f in experience_facts.get_approved_facts(conn)}

    grounding_fact = select_grounding_fact(fit_assessment, facts_by_id)
    clarification_questions: list[str] = []
    cited_fact_ids: list[str] = []
    contact_display_name = contact["name"].split(" (")[0]
    contact_first_name = contact_display_name.split()[0] if contact_display_name else contact_display_name

    if grounding_fact:
        cited_fact_ids = [grounding_fact["display_id"]]
        experience_line = f"I have direct experience here: {grounding_fact['statement']}"
    else:
        clarification_questions.append(
            f"Could you tell me more about what the {listing['title']} role actually involves day to day? "
            "I don't yet have a specific, verified example of my own to point to for it."
        )
        experience_line = clarification_questions[0]

    body_lines = [
        f"Hi {contact_first_name},",
        "",
        f"I saw the {listing['title']} opening at {listing['employer']} and wanted to reach out.",
        experience_line,
        _reason_for_contacting(contact["category"]),
        _closing_question(contact["category"], fit_assessment),
    ]
    draft_text = "\n".join(body_lines)

    # The recipient's own name is legitimate to address them by -- not a "claim" that needs
    # fact-tracing -- so it's part of the grounding text alongside the opportunity's own
    # fields, the same way the contact's name is data the drafter itself was given, not
    # something generated.
    opportunity_grounding_text = outreach_lint.build_opportunity_grounding_text(listing, fit_assessment) + " " + contact["name"]
    outreach_lint.lint_outreach_draft(
        conn, draft_text, cited_fact_ids, facts_by_id, opportunity_grounding_text,
        requires_citation=grounding_fact is not None,
    )

    return DraftResult(
        channel="email",
        draft_text=draft_text,
        cited_fact_ids=cited_fact_ids,
        cited_opportunity_fields=["title", "employer"],
        clarification_questions=clarification_questions,
    )
