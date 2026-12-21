"""Recruiter path for one search row: named contacts a posting
itself names, LinkedIn people-search URLs the user opens by hand, and a 3-sentence draft
that goes through the same outreach lint every other outreach draft does.

Nothing here makes a network request or a model call, and nothing is ever sent. A contact
is only ever something the posting's own text names -- `evidence` is a verbatim substring
of the input -- never an inferred person; an empty contact list is the expected, correct
result for most ATS postings, which name a generic recruiting@ inbox at best.
"""
from __future__ import annotations

import re
import sqlite3
import urllib.parse
from typing import Optional

from app.tools import outreach_lint, title_matching

_GENERIC_EMAIL_LOCALPARTS = (
    "recruiting", "recruiter", "recruiters", "careers", "career", "jobs", "job", "talent",
    "talentacquisition", "hr", "people", "hiring", "accommodation", "accommodations",
    "accessibility", "noreply", "no-reply", "info", "support", "security", "privacy",
)
_BOILERPLATE_MARKERS = (
    "fraudulent", "scam", "impersonat", "phishing", "accommodation", "disability",
    "equal opportunity", "e-verify",
)

_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_NAME = r"([A-Z][a-z]+(?:\s[A-Z][a-z]+){1,2})"
_RECRUITER_RE = re.compile(
    r"\b(?:recruiter|talent partner|talent acquisition partner|recruiting partner)\s*[:,\-]?\s*(?:is\s+)?" + _NAME
)
_RECRUITER_TRAILING_RE = re.compile(_NAME + r",?\s+(?:our|the|your)?\s*(?:recruiter|talent partner)\b")
_HIRING_MANAGER_RE = re.compile(r"\bhiring manager\s*[:,\-]?\s*(?:is\s+)?" + _NAME)
_HIRING_MANAGER_TRAILING_RE = re.compile(_NAME + r",?\s+(?:our|the)?\s*hiring manager\b")
_REACH_OUT_RE = re.compile(r"\b(?:reach out to|contact|email|message)\s+" + _NAME + r"\b")
_TEAM_RE = re.compile(r"\b((?:[A-Z][A-Za-z&/-]+\s){1,3}(?:team|Team|Vertical|Labs|Group|organization|Organization))\b")
_TEAM_STOPWORDS = ("Our", "The", "This", "Your", "A", "An", "Join")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _sentence_containing(text: str, start: int) -> str:
    """The exact sentence of `text` that contains offset `start` -- returned verbatim so a
    contact's evidence is always a real substring of the posting."""
    left = max(text.rfind(".", 0, start), text.rfind("!", 0, start), text.rfind("?", 0, start), text.rfind("\n", 0, start))
    right_candidates = [i for i in (text.find(".", start), text.find("!", start), text.find("?", start), text.find("\n", start)) if i != -1]
    right = min(right_candidates) + 1 if right_candidates else len(text)
    return text[left + 1:right].strip()


def _is_boilerplate(sentence: str) -> bool:
    lowered = sentence.lower()
    return any(marker in lowered for marker in _BOILERPLATE_MARKERS)


def extract_named_contacts(description_text: str) -> list[dict]:
    """Named recruiters / hiring managers / teams / non-generic emails the posting itself
    names. Each item: {"kind": "recruiter"|"hiring_manager"|"team"|"email", "value", "evidence"}
    with `evidence` a verbatim sentence from the input. Generic inboxes (recruiting@,
    careers@, hr@, accommodation@ ...) and fraud/accommodation/EEO boilerplate sentences are
    skipped. Empty for a plain posting -- the common, correct case."""
    text = description_text or ""
    if not text.strip():
        return []
    contacts: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str, start: int) -> None:
        sentence = _sentence_containing(text, start)
        if _is_boilerplate(sentence):
            return
        key = (kind, value.lower())
        if key in seen:
            return
        seen.add(key)
        contacts.append({"kind": kind, "value": value, "evidence": sentence})

    for pattern in (_RECRUITER_RE, _RECRUITER_TRAILING_RE):
        for m in pattern.finditer(text):
            add("recruiter", m.group(1), m.start())
    for pattern in (_HIRING_MANAGER_RE, _HIRING_MANAGER_TRAILING_RE):
        for m in pattern.finditer(text):
            add("hiring_manager", m.group(1), m.start())
    for m in _REACH_OUT_RE.finditer(text):
        name = m.group(1)
        if ("recruiter", name.lower()) in seen or ("hiring_manager", name.lower()) in seen:
            continue
        add("recruiter", name, m.start())
    for m in _EMAIL_RE.finditer(text):
        local = m.group(1).lower().replace(".", "").replace("-", "").replace("_", "")
        if any(local.startswith(g.replace("-", "")) for g in _GENERIC_EMAIL_LOCALPARTS):
            continue
        add("email", m.group(0), m.start())
    for m in _TEAM_RE.finditer(text):
        value = m.group(1).strip()
        first = value.split()[0]
        if first in _TEAM_STOPWORDS:
            value = " ".join(value.split()[1:])
            if len(value.split()) < 2:
                continue
        add("team", value, m.start())
    return contacts


def _core_role_words(title: str) -> str:
    normalized = title_matching.normalize_title(title)
    family = title_matching.matched_family(normalized)
    tokens = title_matching._FAMILY_A_CORE_ROLE_TOKENS if family == "A" else title_matching._FAMILY_B_CORE_ROLE_TOKENS
    for token in tokens:
        if token in normalized:
            return token
    return normalized


def linkedin_people_search_urls(employer: str, title: str, teams: list[str]) -> list[dict]:
    """Plain LinkedIn people-search URLs for the user to open by hand -- constructed only,
    never requested. One each for recruiter, talent acquisition, the title's core role
    words, and a hiring-manager search per named team."""
    def url(keywords: str) -> str:
        return "https://www.linkedin.com/search/results/people/?keywords=" + urllib.parse.quote(keywords)

    out = [
        {"label": "recruiter", "keywords": f"{employer} recruiter", "url": url(f"{employer} recruiter")},
        {"label": "talent acquisition", "keywords": f"{employer} talent acquisition", "url": url(f"{employer} talent acquisition")},
    ]
    role_words = _core_role_words(title)
    out.append({"label": "role peers", "keywords": f"{employer} {role_words}", "url": url(f"{employer} {role_words}")})
    for team in teams:
        kw = f"{employer} {team} hiring manager"
        out.append({"label": f"hiring manager ({team})", "keywords": kw, "url": url(kw)})
    return out


_PARENTHETICAL_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")


def _compose(employer: str, title_ref: str, grounding_fact: Optional[dict]) -> str:
    if grounding_fact:
        # Neutral lead-in: the overlap-selected fact may be a project, credential, or an
        # earlier role, so "direct experience" would be a claim the fact itself doesn't make.
        middle = f"Relevant background: {grounding_fact['statement']}"
    else:
        middle = "I'd welcome the chance to share more about my background as it relates to this specific role."
    return (
        f"I came across the {title_ref} opening at {employer} and wanted to reach out directly. "
        f"{middle} "
        "Would you be able to share whether the team is still actively reviewing candidates for this role?"
    )


def draft_recruiter_message(
    conn: sqlite3.Connection, employer: str, title: str, canonical_url: str,
    facts_by_id: dict, grounding_fact: Optional[dict],
) -> dict:
    """Three sentences -- the posting, ONE cited approved fact's own statement verbatim (or a
    clarification sentence when no grounding fact exists), one question -- linted with the
    same outreach_lint every other outreach draft passes through. If the lint fails only
    because of the title's parenthetical suffix (e.g. "(PRJ-1234)" tripping the project-code
    denylist pattern), the reference is retried once without that suffix; the lint itself is
    never weakened. Returns {"text", "cited_fact_ids", "lint", "title_reference",
    "retried_without_parenthetical"}."""
    cited = [grounding_fact["display_id"]] if grounding_fact else []
    listing = {"title": title, "employer": employer}
    fit_assessment: dict = {"mandatory_requirements": [], "preferred_requirements": []}
    grounding_text = outreach_lint.build_opportunity_grounding_text(listing, fit_assessment)

    def attempt(title_ref: str) -> tuple[str, Optional[str]]:
        text = _compose(employer, title_ref, grounding_fact)
        try:
            outreach_lint.lint_outreach_draft(conn, text, cited, facts_by_id, grounding_text, requires_citation=bool(cited))
            return text, None
        except outreach_lint.OutreachFabricationDetected as exc:
            return text, str(exc)

    text, error = attempt(title)
    retried = False
    title_ref = title
    if error is not None:
        stripped = _PARENTHETICAL_SUFFIX_RE.sub("", title).strip()
        if stripped and stripped != title:
            retried = True
            title_ref = stripped
            text, error = attempt(stripped)
    return {
        "text": text,
        "cited_fact_ids": cited,
        "lint": "PASS" if error is None else error,
        "title_reference": title_ref,
        "retried_without_parenthetical": retried,
        "canonical_url": canonical_url,
    }


_WORD_RE = re.compile(r"[a-z0-9]{3,}")


def select_grounding_fact(facts_by_id: dict, title: str, description_text: str) -> Optional[dict]:
    """Deterministic: the approved fact whose statement shares the most distinct words with
    the title + description; ties broken by display_id order. None when nothing overlaps."""
    target = set(_WORD_RE.findall(f"{title} {description_text}".lower()))
    best: Optional[dict] = None
    best_score = 0
    for display_id in sorted(facts_by_id):
        fact = facts_by_id[display_id]
        words = set(_WORD_RE.findall((fact.get("statement") or "").lower()))
        score = len(words & target)
        if score > best_score:
            best, best_score = fact, score
    return best


def recruiter_pack_for_listing(conn: sqlite3.Connection, result_like, description_text: str, facts_by_id: dict) -> dict:
    """Everything the recruiter path produces for one search row: named contacts the posting
    itself names, LinkedIn search URLs to open by hand, and a linted draft. Keys:
    "employer", "title", "canonical_url", "contacts", "search_urls", "grounding_fact_id",
    "draft"."""
    contacts = extract_named_contacts(description_text)
    teams = [c["value"] for c in contacts if c["kind"] == "team"]
    grounding_fact = select_grounding_fact(facts_by_id, result_like.title, description_text)
    draft = draft_recruiter_message(
        conn, result_like.employer, result_like.title, result_like.canonical_url, facts_by_id, grounding_fact,
    )
    return {
        "employer": result_like.employer,
        "title": result_like.title,
        "canonical_url": result_like.canonical_url,
        "contacts": contacts,
        "search_urls": linkedin_people_search_urls(result_like.employer, result_like.title, teams),
        "grounding_fact_id": grounding_fact["display_id"] if grounding_fact else None,
        "draft": draft,
    }
