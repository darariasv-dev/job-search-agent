"""Cheat-sheet translation of bullets toward one posting (2026-09-14). One model call on the
`tailor_resume` purpose (pinned to the strong tier in app.pipeline.router -- employer-facing
text is never cost-optimized) rewrites each draft bullet's SOURCE FACT into a bullet that
passes all four cheat-sheet questions. Every candidate is then checked in code before it can
even be suggested:

  - fabrication lint grounded in the source fact (no number, tool, employer, or capitalized
    name that is not in the fact verbatim; the posting is a vocabulary source, never a claim
    source);
  - every number in the source fact is retained;
  - confidentiality denylist;
  - the cheat sheet itself (app.pipeline.cheat_sheet.check_bullet) against the posting and
    the requirements the fact supports;
  - length.

Accepted candidates are stored UNAPPROVED (app.pipeline.translations); `jobs translate <link>
--apply` approves them and the next draft uses them. Rejected candidates are reported with
the exact reason. Offline tests pass a fake `call`."""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Callable, Optional

from app.pipeline import cheat_sheet, translations
from app.pipeline.quality_checklist import _NUMBER_RE
from app.tools import redaction
from app.tools.fabrication_lint import untraceable_tokens

PURPOSE = "tailor_resume"
MAX_POSTING_CHARS = 6000

PROMPT_TEMPLATE = """Rewrite resume bullets for a specific target role. {rules}

HARD RULES (checked by code after you answer; a violation discards the bullet):
- One bullet per source fact, at most {max_chars} characters, starting with a past-tense action verb.
- Every claim must be true to its source fact. Do not add any number, employer, product, tool, team, or date that is not in the source fact verbatim. Keep every number the fact contains, written exactly as the fact writes it.
- Use the posting only for VOCABULARY (the words the team uses for the capability); never copy a posting claim the fact does not make.
- Allowed acronyms: {known_acronyms}. Any other acronym must be spelled out.

TARGET ROLE: {title} at {employer}
REQUIREMENTS EACH FACT SUPPORTS (mirror this language):
{requirements}

POSTING TEXT (vocabulary only):
{posting}

SOURCE FACTS (rewrite each; cite its id):
{facts}

Respond with JSON matching the schema: {{"bullets": [{{"fact_id": "...", "text": "..."}}]}}"""

JSON_SCHEMA = {
    "type": "object",
    "properties": {"bullets": {"type": "array", "items": {"type": "object", "properties": {
        "fact_id": {"type": "string"}, "text": {"type": "string"}}, "required": ["fact_id", "text"]}}},
    "required": ["bullets"],
}


def build_prompt(title: str, employer: str, posting_text: str, requirements: list, facts_by_id: dict, fact_ids: list,
                 policy: Optional[dict] = None) -> str:
    policy = policy or cheat_sheet.load_style_policy()[0]
    req_lines = []
    for fid in fact_ids:
        texts = cheat_sheet._requirement_texts_for(fid, requirements)
        req_lines.append(f"- {fid}: " + ("; ".join(texts) if texts else "(general fit)"))
    fact_lines = [f"- {fid}: {facts_by_id[fid].get('statement', '')}" for fid in fact_ids if fid in facts_by_id]
    return PROMPT_TEMPLATE.format(
        rules=cheat_sheet.RULES_TEXT, max_chars=policy.get("max_bullet_chars", 220),
        known_acronyms=", ".join(policy.get("known_acronyms") or []),
        title=title, employer=employer, requirements="\n".join(req_lines) or "- (none recorded)",
        posting=(posting_text or "")[:MAX_POSTING_CHARS], facts="\n".join(fact_lines),
    )


def validate_candidate(conn: sqlite3.Connection, fact_id: str, text: str, facts_by_id: dict, posting_text: str,
                       requirements: list, policy: Optional[dict] = None) -> list:
    """Every reason this candidate is rejected; empty means accepted."""
    policy = policy or cheat_sheet.load_style_policy()[0]
    fact = facts_by_id.get(fact_id)
    if fact is None:
        return [f"{fact_id}: not one of the facts asked for"]
    statement = fact.get("statement") or ""
    reasons = []
    untraceable = untraceable_tokens(text, statement)
    if untraceable:
        reasons.append(f"untraceable token(s) not in the source fact: {untraceable}")
    lost = [n for n in _NUMBER_RE.findall(statement) if n.lower().replace(",", "") not in text.lower().replace(",", "")]
    if lost:
        reasons.append(f"number(s) from the source fact dropped: {lost}")
    hits = redaction.scan_for_disclosure(text, redaction.load_denylist(conn))
    if hits:
        reasons.append(f"confidentiality denylist: {[h.term for h in hits]}")
    check = cheat_sheet.check_bullet(text, posting_text, cheat_sheet._requirement_texts_for(fact_id, requirements), policy,
                                     cheat_sheet.number_required_for(fact_id, facts_by_id), fact_id)
    reasons.extend(check.failures)
    return reasons


def translate_bullets(conn: sqlite3.Connection, facts_by_id: dict, fact_ids: list, title: str, employer: str,
                      posting_text: str, requirements: list, link: str, call: Optional[Callable] = None,
                      policy: Optional[dict] = None, store_path=None) -> dict:
    """`call(conn, prompt, purpose, json_schema)` defaults to app.pipeline.router.call_model.
    Returns {"accepted": [...], "rejected": [...], "missing": [...]}; accepted ones are stored
    as unapproved suggestions for `link`."""
    policy = policy or cheat_sheet.load_style_policy()[0]
    if call is None:
        from app.pipeline import router

        def call(c, prompt, purpose, json_schema):  # noqa: E306
            return router.call_model(c, prompt, purpose=purpose, json_schema=json_schema)

    prompt = build_prompt(title, employer, posting_text, requirements, facts_by_id, fact_ids, policy)
    raw = call(conn, prompt, PURPOSE, JSON_SCHEMA)
    parsed = json.loads(raw)
    returned = {b.get("fact_id"): (b.get("text") or "").strip() for b in parsed.get("bullets", []) if isinstance(b, dict)}
    accepted, rejected = [], []
    for fid in fact_ids:
        text = re.sub(r"^[-•*]\s*", "", returned.get(fid) or "")
        if not text:
            continue
        reasons = validate_candidate(conn, fid, text, facts_by_id, posting_text, requirements, policy)
        if reasons:
            rejected.append({"fact_id": fid, "text": text, "reasons": reasons})
        else:
            translations.add(fid, text, link=link, source="model", approved=False, path=store_path)
            accepted.append({"fact_id": fid, "text": text, "source_fact": facts_by_id[fid].get("statement")})
    return {"accepted": accepted, "rejected": rejected, "missing": [f for f in fact_ids if f not in returned]}
