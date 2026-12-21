"""Fact-traced SUMMARY drafting (user spec 2026-09-13, "full auto-lift" §3): the SUMMARY
paragraph is built with the SAME discipline as bullets -- every sentence is an approved
fact's own statement (verbatim, minus a leading "Project name:" label), carries its fact
ID(s), and is run through app.tools.fabrication_lint.lint_tailored_resume exactly as a
bullet is (untraceable numbers/capitalized tokens, denylist). No sentence is composed from
words that are not in a cited fact; nothing from the posting is copied; `user_statement`
facts (requirement text the user affirmed) and credentials are never used here.

Selection is deterministic and posting-aware: facts cited by SUPPORTED musts of the
assessment first (in the assessment's order), then supported preferreds, then the anchor
role fact, then an explicit `prefer` list (e.g. the newly merged governance facts) -- deduped,
capped at `max_sentences` (3-5). A sentence that fails the guard is DROPPED and reported,
never softened."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from app.tools.fabrication_lint import FabricationDetected, lint_tailored_resume
from app.workers.tailoring import TailoredBullet, TailoredResume

EXCLUDED_FACT_TYPES = frozenset({"user_statement", "credential", "education"})
_LABEL_RE = re.compile(r"^[A-Z][A-Za-z0-9 &()/'\-]{2,60}:\s+")  # "Widget Partner Setup Kit: built ..."
_LABEL_SMALL_WORDS = frozenset({"of", "and", "for", "the", "a", "an", "in", "on", "to", "&", "with", "at"})


def _is_project_label(label: str) -> bool:
    """A project label is Title Case ("Widget Partner Setup Kit"); a real clause that
    happens to end in a colon ("Owned rollout of a customer AI assistant") is not, and
    must stay in the sentence (2026-09-14: the cheat-sheet check exposed the clause loss)."""
    words = label.rstrip(":").split()
    return bool(words) and all(w[0].isupper() or w.lower() in _LABEL_SMALL_WORDS for w in words)


@dataclass
class SummarySentence:
    text: str
    fact_ids: list[str]


@dataclass
class SummaryDraft:
    sentences: list[SummarySentence]
    dropped: list[dict] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(s.text for s in self.sentences)

    def trace(self) -> list[dict]:
        return [{"sentence": s.text, "fact_ids": s.fact_ids} for s in self.sentences]


def _sentence_from_fact(fact: dict) -> str:
    text = (fact.get("statement") or "").strip()
    m = _LABEL_RE.match(text)
    if m and _is_project_label(m.group(0)):
        text = text[m.end():]  # drop a leading project label; the words after it are verbatim
    if text:
        text = text[0].upper() + text[1:]
    if text and not text.endswith((".", "!", "?")):
        text += "."
    return text


_NUM_RE = re.compile(r"\d+\+|\d[\d,.]*%?|\d+[KkMm]\+?")


def _numbers(text: str) -> set:
    return {n.lower().replace(",", "") for n in _NUM_RE.findall(text or "")}


def select_fact_ids(requirements, facts_by_id: dict, anchor_fact_id: Optional[str], prefer: list[str], max_sentences: int) -> list[str]:
    """Order: anchor -> `prefer` (the caller's emphasis, e.g. newly merged facts) -> facts
    cited by supported musts -> by supported preferreds. A fact is skipped when it repeats a
    chosen fact's numbers (two facts carrying the same metrics would read as one claim said
    twice) or when its type is excluded (user statements, credentials, education)."""
    ordered: list[str] = []
    numbers_seen: set = set()

    def add(fid: Optional[str]) -> None:
        fact = facts_by_id.get(fid) if fid else None
        if not fact or fid in ordered or fact.get("fact_type") in EXCLUDED_FACT_TYPES:
            return
        nums = _numbers(fact.get("statement") or "")
        if nums and nums <= numbers_seen:
            return  # every metric here is already in the summary
        numbers_seen.update(nums)
        ordered.append(fid)

    add(anchor_fact_id)
    for fid in prefer or []:
        add(fid)
    for kind in ("must", "preferred"):
        for r in requirements or []:
            r_kind = r.kind if hasattr(r, "kind") else r.get("kind")
            r_state = r.state if hasattr(r, "state") else r.get("state")
            r_ids = r.fact_ids if hasattr(r, "fact_ids") else r.get("fact_ids") or []
            if r_kind == kind and r_state == "supported":
                for fid in r_ids:
                    add(fid)
    return ordered[:max_sentences]


def draft_summary(
    conn: sqlite3.Connection,
    facts_by_id: dict,
    requirements,
    anchor_fact_id: Optional[str] = None,
    prefer: Optional[list[str]] = None,
    max_sentences: int = 5,
    min_sentences: int = 3,
    posting_text: str = "",
) -> SummaryDraft:
    """Returns the linted draft. Each candidate sentence is linted individually (as a
    one-bullet TailoredResume citing its own fact) so one failure drops one sentence."""
    chosen = select_fact_ids(requirements, facts_by_id, anchor_fact_id, prefer or [], max_sentences * 2)
    sentences: list[SummarySentence] = []
    dropped: list[dict] = []
    for fid in chosen:
        if len(sentences) >= max_sentences:
            break
        text = _sentence_from_fact(facts_by_id[fid])
        if not text:
            continue
        probe = TailoredResume(bullets=[TailoredBullet(text=text, fact_ids=[fid])], header_text="summary probe", rendered_text=text)
        try:
            lint_tailored_resume(conn, facts_by_id, probe)
        except FabricationDetected as exc:
            dropped.append({"fact_id": fid, "sentence": text, "reason": str(exc)})
            continue
        # Cheat sheet (2026-09-14): jargon, target language, and title-lean apply to a summary
        # sentence exactly as to a bullet; the number requirement does not.
        from app.pipeline import cheat_sheet
        sheet = cheat_sheet.check_bullet(text, posting_text, cheat_sheet._requirement_texts_for(fid, requirements), require_number=False, fact_id=fid)
        if not sheet.passed:
            dropped.append({"fact_id": fid, "sentence": text, "reason": "cheat sheet: " + "; ".join(sheet.failures)})
            continue
        sentences.append(SummarySentence(text=text, fact_ids=[fid]))
    if len(sentences) < min_sentences:
        dropped.append({"fact_id": None, "sentence": None, "reason": f"only {len(sentences)} sentence(s) cleared the guard; minimum is {min_sentences}"})
    return SummaryDraft(sentences=sentences, dropped=dropped)


def lint_whole(conn: sqlite3.Connection, facts_by_id: dict, draft: SummaryDraft) -> None:
    """The assembled paragraph, linted once more as a single multi-sentence bullet citing
    every fact it uses -- raises FabricationDetected on any untraceable token."""
    all_ids = sorted({fid for s in draft.sentences for fid in s.fact_ids})
    whole = TailoredResume(bullets=[TailoredBullet(text=draft.text, fact_ids=all_ids)], header_text="summary", rendered_text=draft.text)
    lint_tailored_resume(conn, facts_by_id, whole)
