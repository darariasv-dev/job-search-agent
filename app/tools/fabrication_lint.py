"""Fabrication linter (2026-09-10 repair) -- the missing mechanical enforcement behind
app/workers/tailoring.py's prompt-only "don't fabricate" instruction. A live LLM tailoring
call can still hallucinate a number, tool, or employer despite the prompt forbidding it; this
module is the post-generation, pure-code gate that catches it before anything is saved. It's a
heuristic, not a perfect fact-checker -- documented as such below -- but a fail-closed one:
every bullet must trace back to an approved fact, or the whole tailoring attempt is rejected.

Reuses app/tools/redaction.py's denylist scanner rather than re-implementing a second
denylist check -- a fabricated-sounding bullet and a confidentiality leak are different
failure modes, but this module checks for both in one pass so tailoring has exactly one
mandatory post-generation gate, not two independently-maintained ones.
"""
from __future__ import annotations

import re
import sqlite3

from app.tools import redaction

_NUMBER_TOKEN_RE = re.compile(r"\b\d[\d,%.$kK+]*\b")


class FabricationDetected(Exception):
    """Fail-closed -- raised, never silently downgraded to a warning. Carries every
    violation found across every bullet, not just the first."""

    def __init__(self, violations: list[str]):
        self.violations = violations
        super().__init__(f"{len(violations)} fabrication/confidentiality violation(s): {violations}")


def untraceable_tokens(text: str, grounding_text: str) -> list[str]:
    """Heuristic, not exhaustive: requires every number-like token and every capitalized,
    non-sentence-start word in `text` to also appear in `grounding_text`. Deliberately
    simple -- it will occasionally flag a legitimate word (e.g. a capitalized common noun) or
    miss a subtly altered claim, but a false rejection here just means a human reviews one
    line, whereas a false pass could let an invented figure or tool reach an employer-facing
    document. `grounding_text` is whatever the caller considers a legitimate source for a
    claim -- for resume bullets that's the cited facts' statements (see
    `lint_tailored_resume` below); a caller with other legitimate sources (e.g.
    `app/tools/outreach_lint.py`, which also allows the opportunity's own posting fields and
    the recipient's own name) builds a wider grounding string instead.

    "Sentence start" tracks real sentence boundaries (a period/!/?/: ends one), not just
    index 0 of the whole string -- a single-line bullet has exactly one sentence, so this is
    unchanged for that case, but a multi-sentence message (an outreach draft) needs every
    sentence's first word exempted, not only the message's very first word."""
    grounding_lower = grounding_text.lower()
    untraceable = []

    for match in _NUMBER_TOKEN_RE.finditer(text):
        token = match.group()
        if token.lower() not in grounding_lower:
            untraceable.append(token)

    sentence_start = True
    for raw_word in text.split():
        # Strip leading/trailing bullet markers and punctuation, so a marker like "-"
        # occupying its own token never itself counts as (or consumes) the sentence-start
        # exemption -- only a real word can.
        cleaned = raw_word.strip(".,;:()\"'-*•")
        ends_sentence = raw_word.rstrip(")\"'").endswith((".", "!", "?", ":"))
        if not cleaned:
            if ends_sentence:
                sentence_start = True
            continue
        is_sentence_start = sentence_start
        sentence_start = ends_sentence
        if is_sentence_start or len(cleaned) < 3 or not cleaned.isalpha() or not cleaned[0].isupper():
            continue
        if cleaned.lower() not in grounding_lower:
            untraceable.append(cleaned)

    return untraceable


def lint_tailored_resume(conn: sqlite3.Connection, facts_by_id: dict, tailored) -> None:
    """Raises FabricationDetected, collecting every violation across every bullet before
    raising -- not just the first. `tailored` is a tailoring.TailoredResume. `facts_by_id`
    maps display_id -> fact dict; pass ONLY approved facts (e.g.
    {f["display_id"]: f for f in experience_facts.get_approved_facts(conn)}) so a bullet
    citing an unapproved or nonexistent id is rejected as untraceable, never trusted."""
    denylist = redaction.load_denylist(conn)
    violations: list[str] = []

    for i, bullet in enumerate(tailored.bullets):
        if not bullet.fact_ids:
            violations.append(f"bullet {i} ({bullet.text!r}) cites no fact IDs")
            continue

        cited_facts = []
        for fact_id in bullet.fact_ids:
            fact = facts_by_id.get(fact_id)
            if fact is None:
                violations.append(f"bullet {i} ({bullet.text!r}) cites unknown or unapproved fact {fact_id!r}")
                continue
            cited_facts.append(fact)
        if not cited_facts:
            continue

        grounding_text = " ".join(f["statement"] for f in cited_facts)
        untraceable = untraceable_tokens(bullet.text, grounding_text)
        if untraceable:
            violations.append(f"bullet {i} ({bullet.text!r}) has untraceable claim(s): {untraceable}")

        hits = redaction.scan_for_disclosure(bullet.text, denylist)
        if hits:
            violations.append(f"bullet {i} ({bullet.text!r}) hit confidentiality denylist: {[h.term for h in hits]}")

    if violations:
        raise FabricationDetected(violations)
