"""The Resume Cheat Sheet, enforced (design rule: "make this strictly the way you
tailor the resume"). Four questions on every bullet, as deterministic code:

  Q1 jargon          Do I have any acronyms or internal tool/program names only my old team
                     would recognize?  (ALL-CAPS tokens must be universally known or appear
                     in the posting; policy `internal_terms` are banned outright; other
                     capitalized names not in the posting or `public_tools` are reported so
                     the user confirms they travel.)
  Q2 target_language Does this sound like the job I want next, or the job I already had?
                     (The bullet must share a key term with the requirement it supports, or
                     with the posting.)
  Q3 skill_not_title Am I naming the capability, or leaning on a title?  ("as a Product
                     Manager ..." / a bullet that opens with a title instead of a verb fails.)
  Q4 specificity     Is there a real number here, or am I hiding behind a vague word?  (A
                     percent, dollar amount, count, or timeline is required; the cheat
                     sheet's vague words -- improved, supported, helped ... -- fail.)

A bullet fails when any question fails. The draft stage BLOCKS the package on any failing
bullet (app.pipeline.stages.draft); the fix is a translation (app.pipeline.translate), never
a softened rule. Summary sentences run the same questions minus the number requirement.
Zero model calls here; the policy lists live in policy/resume_style.v1.yaml."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from harness_core.policy import load_yaml_policy

from app.pipeline.quality_checklist import ACTION_VERBS, STOPWORDS, _present, key_terms
from app.tools.fabrication_lint import FabricationDetected

POLICY_PATH = Path("policy/resume_style.v1.yaml")

QUESTIONS = {
    "jargon": "Do I have any acronyms or internal tool/program names only my old team would recognize?",
    "target_language": "Does this sound like the job I want next, or the job I already had?",
    "skill_not_title": "Am I naming the capability underneath the work, or leaning on a title?",
    "specificity": "Is there a real number here, or am I hiding behind a vague word like 'improved' or 'supported'?",
}

RULES_TEXT = """THE RESUME CHEAT SHEET -- every bullet must pass all four:
1. Kill the jargon: no acronyms or internal tool/program/team names a recruiter outside the old team would have to look up. Spell it out or generalize it.
2. Rewrite toward where you're going, not where you've been: mirror the target posting's own language so the bullet sounds like it already belongs on that team.
3. Translate the skill, don't lean on the title: name the actual capability underneath the work (influencing without authority, running ambiguous 0-to-1 projects, managing cross-functional stakeholders) -- never a job title.
4. Specificity is what makes it believable: keep the real number -- the percent, the dollar amount, the headcount, the timeline -- and never hide behind vague words (improved, supported, helped, assisted, enhanced, contributed, participated)."""

# Fact types that are skills/credentials lines, not accomplishment bullets: the number
# requirement (Q4) does not apply to them; jargon, title-lean, and vague words still do.
# `user_statement` ("yes, I have this") stays strict -- it is exactly the unproven claim the
# cheat sheet targets; re-answer with the real number.
NUMBER_EXEMPT_FACT_TYPES = frozenset({"tool", "credential", "education"})

DEFAULTS: dict = {
    "known_acronyms": ["AI", "API", "APIs", "SQL", "CRM", "SaaS", "LLM", "LLMs", "ML", "KPI", "KPIs", "ROI", "B2B", "UX", "UI", "US"],
    "internal_terms": [],
    "public_tools": [],
    "vague_words": ["improved", "improving", "improve", "supported", "supporting", "helped", "helping", "assisted", "assisting",
                    "enhanced", "enhancing", "contributed", "contributing", "participated", "participating", "involved in",
                    "handled", "handling", "worked on", "responsible for", "tasked with", "duties included"],
    "title_words": ["Manager", "Engineer", "Director", "Lead", "Analyst", "Consultant", "Strategist", "Specialist", "Associate",
                    "Coordinator", "Intern", "Architect", "Developer", "Officer", "Head", "Owner", "Scientist"],
    "max_bullet_chars": 220,
}

_ACRONYM_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,5}(?:[&/][A-Z0-9]{1,5})*\b")
_METRIC_RE = re.compile(r"\$\s?\d[\d,.]*[KkMmBb]?\+?|\d[\d,.]*\s?%|\b\d[\d,.]*[KkMmBb]?\+?\b")
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")
_TIMELINE_RE = re.compile(r"\b(\d+\s*(?:days?|weeks?|months?|quarters?|years?|hours?))\b|\b(daily|weekly|monthly|quarterly)\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#./&-]*")


class CheatSheetViolation(FabricationDetected):
    """A generated resume that fails the cheat sheet is rejected exactly like a fabricated
    one: fail-closed, every failing bullet listed, never softened to a warning."""


def load_style_policy(path: Path = POLICY_PATH) -> tuple[dict, str]:
    data, content_hash = load_yaml_policy(path)
    return {**DEFAULTS, **(data or {})}, content_hash


@dataclass
class BulletCheck:
    text: str
    fact_id: Optional[str] = None
    jargon: list = field(default_factory=list)          # Q1: acronyms / internal terms (fail)
    unknown_names: list = field(default_factory=list)   # Q1: capitalized names to confirm (report)
    target_terms: list = field(default_factory=list)    # Q2: key terms shared with the target
    sounds_like_target: Optional[bool] = None           # Q2: None when nothing to compare against
    title_lean: Optional[str] = None                    # Q3: the title phrase, if any
    metrics: list = field(default_factory=list)         # Q4: numbers / timelines found
    vague: list = field(default_factory=list)           # Q4: vague words found
    number_required: bool = True
    too_long: bool = False

    @property
    def failures(self) -> list:
        out = []
        if self.jargon:
            out.append(f"Q1 jargon: {self.jargon} -- not a universally known acronym / a team-only term; spell it out or drop it")
        if self.sounds_like_target is False:
            out.append("Q2 target language: shares no key term with the requirement it supports or the posting -- rewrite toward the target role")
        if self.title_lean:
            out.append(f"Q3 skill not title: leans on the title {self.title_lean!r} -- name the capability instead")
        if self.number_required and not self.metrics:
            out.append("Q4 specificity: no real number (percent, dollar amount, headcount, timeline) -- a user_statement fact needs re-answering with the number")
        if self.vague:
            out.append(f"Q4 specificity: vague word(s) {self.vague} -- replace with what actually happened and the number")
        if self.too_long:
            out.append(f"length: {len(self.text)} chars (> max)")
        return out

    @property
    def passed(self) -> bool:
        return not self.failures

    def as_dict(self) -> dict:
        return {"fact_id": self.fact_id, "text": self.text, "passed": self.passed, "failures": self.failures,
                "jargon": self.jargon, "unknown_names": self.unknown_names, "target_terms": self.target_terms,
                "sounds_like_target": self.sounds_like_target, "title_lean": self.title_lean,
                "metrics": self.metrics, "vague": self.vague}


def _sentence_start_words(text: str) -> set:
    starts = set()
    for sentence in re.split(r"[.!?:]\s+", text):
        words = _WORD_RE.findall(sentence)
        if words:
            starts.add(words[0])
    return starts


def _in_posting(term: str, posting_lower: str) -> bool:
    return bool(posting_lower) and re.search(r"\b" + re.escape(term.lower()) + r"\b", posting_lower) is not None


def _target_terms(requirement_text: str) -> list:
    """Key terms of a requirement, plus its short all-caps acronyms ("AI", "ML", "UX") that the
    generic key_terms drops for length -- in this domain they are the vocabulary."""
    terms = key_terms(requirement_text)
    for token in _ACRONYM_RE.findall(requirement_text or ""):
        for part in re.split(r"[&/]", token):   # "AI/ML" -> "ai", "ml"
            if part and part.lower() not in terms:
                terms.append(part.lower())
    return terms


def _term_present(term: str, haystack_lower: str) -> bool:
    if len(term) <= 3:
        return re.search(r"\b" + re.escape(term) + r"\b", haystack_lower) is not None
    return _present(term, haystack_lower)


def _title_regex(title_words: list) -> re.Pattern:
    alts = "|".join(re.escape(w) for w in title_words)
    return re.compile(r"\b(?:as|served as|acted as|acting as|role of|title of|position of)\s+(?:a|an|the)?\s*(?:[a-z][\w-]*\s+){0,2}((?:[A-Z][\w-]*\s+){0,3}(?:%s))\b" % alts)


def check_bullet(text: str, posting_text: str = "", requirement_texts: Optional[list] = None,
                 policy: Optional[dict] = None, require_number: bool = True, fact_id: Optional[str] = None) -> BulletCheck:
    policy = policy or load_style_policy()[0]
    text = (text or "").strip()
    lower = text.lower()
    posting_lower = (posting_text or "").lower()
    check = BulletCheck(text=text, fact_id=fact_id, number_required=require_number)
    known = {a.upper() for a in policy.get("known_acronyms") or []}
    public = {t.lower() for t in policy.get("public_tools") or []}

    # Q1 -- acronyms and internal terms
    for token in _ACRONYM_RE.findall(text):
        parts = [p for p in re.split(r"[&/]", token) if p]   # "CI/CD" is known when CI and CD are
        if token.upper() in known or all(p.upper() in known for p in parts) or _in_posting(token, posting_lower) or token in check.jargon:
            continue
        if _METRIC_RE.fullmatch(token):
            continue
        check.jargon.append(token)
    for term in policy.get("internal_terms") or []:
        if term and re.search(r"\b" + re.escape(term.lower()) + r"\b", lower):
            check.jargon.append(term)
    starts = _sentence_start_words(text)
    for word in _WORD_RE.findall(text):
        if word in starts or len(word) < 3 or not word[0].isupper() or word.isupper() or not word.isalpha():
            continue
        if word.lower() in public or _in_posting(word, posting_lower) or word.lower() in STOPWORDS:
            continue
        if word not in check.unknown_names:
            check.unknown_names.append(word)

    # Q2 -- target language
    terms: list = []
    for req in requirement_texts or []:
        for t in _target_terms(req):
            if t not in terms:
                terms.append(t)
    if terms:
        check.target_terms = [t for t in terms if _term_present(t, lower)]
        check.sounds_like_target = bool(check.target_terms)
    elif posting_lower:
        posting_terms = {t for t in key_terms(posting_text) if len(t) >= 6}
        check.target_terms = sorted(t for t in posting_terms if _term_present(t, lower))[:8]
        check.sounds_like_target = len(check.target_terms) >= 2
    else:
        check.sounds_like_target = None

    # Q3 -- title lean
    title_words = policy.get("title_words") or []
    m = _title_regex(title_words).search(text)
    if m:
        check.title_lean = m.group(1).strip()
    else:
        words = _WORD_RE.findall(text)[:4]
        first = re.sub(r"[^a-z]", "", words[0].lower()) if words else ""
        opens_with_verb = first in ACTION_VERBS or (first.endswith("ed") and len(first) > 3)
        if not opens_with_verb:
            hit = next((w for w in words if w in title_words), None)
            if hit:
                check.title_lean = " ".join(words[: words.index(hit) + 1])

    # Q4 -- specificity
    metrics = [m for m in _METRIC_RE.findall(text) if not _YEAR_RE.match(m.strip())]
    metrics += [m[0] or m[1] for m in _TIMELINE_RE.findall(text)]
    check.metrics = [m.strip() for m in metrics if m and m.strip()]
    for phrase in policy.get("vague_words") or []:
        # A hyphenated compound ("AI-assisted", "well-supported") is an adjective, not the verb.
        if re.search(r"(?<![\w-])" + re.escape(phrase.lower()) + r"\b", lower):
            check.vague.append(phrase)
    check.too_long = len(text) > int(policy.get("max_bullet_chars") or 220)
    return check


def _req_field(req, name: str):
    return getattr(req, name) if hasattr(req, name) else (req.get(name) if isinstance(req, dict) else None)


def _requirement_texts_for(fact_id: Optional[str], requirements) -> list:
    """Texts of supported requirements citing this fact; if none cite it, every supported
    requirement (the bullet still has to sound like SOME part of the target)."""
    reqs = list(requirements or [])
    if reqs and isinstance(reqs[0], str):
        return reqs
    cited = [_req_field(r, "text") for r in reqs if _req_field(r, "state") == "supported" and fact_id in (_req_field(r, "fact_ids") or [])]
    if cited:
        return [t for t in cited if t]
    return [t for t in (_req_field(r, "text") for r in reqs if _req_field(r, "state") == "supported") if t]


def number_required_for(fact_id: Optional[str], facts_by_id: Optional[dict], require_number: bool = True) -> bool:
    fact = (facts_by_id or {}).get(fact_id) or {}
    return require_number and fact.get("fact_type") not in NUMBER_EXEMPT_FACT_TYPES


def check_bullets(bullets: list, posting_text: str = "", requirements=None, policy: Optional[dict] = None,
                  require_number: bool = True, facts_by_id: Optional[dict] = None) -> dict:
    """`bullets`: [{"bullet": text, "fact_id": id}] (BulletProvenance dicts) or TailoredBullet-like
    objects with .text/.fact_ids. `facts_by_id` lets a skills/credential fact skip the number
    requirement (NUMBER_EXEMPT_FACT_TYPES). Returns rows, flat failures, counts per question."""
    policy = policy or load_style_policy()[0]
    rows = []
    for b in bullets or []:
        if isinstance(b, dict):
            text, fid = b.get("bullet") or b.get("text") or "", b.get("fact_id") or (b.get("fact_ids") or [None])[0]
        else:
            text, fid = getattr(b, "text", ""), (getattr(b, "fact_ids", None) or [None])[0]
        rows.append(check_bullet(text, posting_text, _requirement_texts_for(fid, requirements), policy,
                                 number_required_for(fid, facts_by_id, require_number), fact_id=fid))
    failures = [f"{r.fact_id or '?'}: {f}" for r in rows for f in r.failures]
    by_question = {
        "jargon": sum(1 for r in rows if r.jargon),
        "target_language": sum(1 for r in rows if r.sounds_like_target is False),
        "skill_not_title": sum(1 for r in rows if r.title_lean),
        "specificity": sum(1 for r in rows if (r.number_required and not r.metrics) or r.vague),
    }
    return {
        "questions": QUESTIONS,
        "rows": [r.as_dict() for r in rows],
        "failures": failures,
        "names_to_confirm": sorted({n for r in rows for n in r.unknown_names}),
        "summary": {"bullets": len(rows), "passed": sum(1 for r in rows if r.passed), "failed": sum(1 for r in rows if not r.passed),
                    "by_question": by_question, "policy_version": policy.get("version")},
    }


def enforce(result: dict) -> None:
    if result.get("failures"):
        raise CheatSheetViolation(list(result["failures"]))


def format_report(result: dict) -> list:
    s = result["summary"]
    q = s["by_question"]
    lines = [f"resume cheat sheet: {s['passed']}/{s['bullets']} bullets pass all four questions"
             f" · jargon {q['jargon']} · not target language {q['target_language']} · title lean {q['skill_not_title']} · not specific {q['specificity']}"]
    for r in result["rows"]:
        mark = "pass" if r["passed"] else "FAIL"
        lines.append(f"    [{mark}] {r['fact_id']}: {r['text'][:90]}")
        for f in r["failures"]:
            lines.append(f"          {f}")
    if result.get("names_to_confirm"):
        lines.append(f"    confirm these names travel outside your old team (not flagged, just check): {', '.join(result['names_to_confirm'][:12])}")
    return lines
