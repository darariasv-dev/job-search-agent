"""Truthfulness guard for outreach drafts (2026-09-11, outreach workflow MVP), generalized
from app/tools/fabrication_lint.py: an outreach message legitimately references the
opportunity's own text (job title, employer, a stated requirement) in addition to any cited
experience fact, so the untraceable-token check's grounding text must include both -- a draft
mentioning the listing's own title would otherwise be falsely flagged as an invented claim.

Imports ONLY app.tools.fabrication_lint and app.tools.redaction -- never
fit/tailoring/submission/browser_automation (see tests/unit/test_outreach_isolation.py).
"""
from __future__ import annotations

import sqlite3

from app.tools import fabrication_lint, redaction


class OutreachFabricationDetected(Exception):
    """Fail-closed, same style as fabrication_lint.FabricationDetected -- raised, never
    silently downgraded to a warning. Carries every violation found, not just the first."""

    def __init__(self, violations: list[str]):
        self.violations = violations
        super().__init__(f"{len(violations)} outreach draft violation(s): {violations}")


def build_opportunity_grounding_text(listing: dict, fit_assessment: dict) -> str:
    """Legitimate non-fact grounding for an outreach draft: the opportunity's own title,
    employer, arrangement, location, and every mandatory/preferred requirement's own
    `requirement` string. Deliberately excludes each requirement's `evidence`/`notes` fields
    -- those could themselves carry something not meant for an outreach draft -- so only the
    requirement label itself is fair game to reference."""
    parts = [
        listing.get("title") or "",
        listing.get("employer") or "",
        listing.get("arrangement") or "",
        listing.get("location") or "",
    ]
    requirements = fit_assessment.get("mandatory_requirements", []) + fit_assessment.get("preferred_requirements", [])
    for req in requirements:
        parts.append(req.get("requirement") or "")
    return " ".join(p for p in parts if p)


def lint_outreach_draft(
    conn: sqlite3.Connection,
    draft_text: str,
    cited_fact_ids: list[str],
    facts_by_id: dict,
    opportunity_grounding_text: str,
    requires_citation: bool = True,
) -> None:
    """Raises OutreachFabricationDetected, collecting every violation before raising --  not
    just the first. `requires_citation=False` is set ONLY by the drafter for a pure
    clarification message that makes no experience claim at all -- never a silent default
    that could let a claim-bearing draft skip citation by accident."""
    violations: list[str] = []

    if requires_citation and not cited_fact_ids:
        violations.append("draft cites no fact IDs but requires_citation is True")

    cited_facts = []
    for fact_id in cited_fact_ids:
        fact = facts_by_id.get(fact_id)
        if fact is None:
            violations.append(f"draft cites unknown or unapproved fact {fact_id!r}")
            continue
        cited_facts.append(fact)

    fact_grounding = " ".join(f["statement"] for f in cited_facts)
    grounding_text = f"{fact_grounding} {opportunity_grounding_text}".strip()

    untraceable = fabrication_lint.untraceable_tokens(draft_text, grounding_text)
    if untraceable:
        violations.append(f"draft has untraceable claim(s): {untraceable}")

    denylist = redaction.load_denylist(conn)
    hits = redaction.scan_for_disclosure(draft_text, denylist)
    if hits:
        violations.append(f"draft hit confidentiality denylist: {[h.term for h in hits]}")

    if violations:
        raise OutreachFabricationDetected(violations)
