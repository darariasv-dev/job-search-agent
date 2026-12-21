"""Release 2 (DECIDE), S2.2: record the user's answer to an assessment question as an
approved fact or a confirmed gap. This is the ONLY write path for both files from the app
and the `answer` verb -- no free-form JSON editing anywhere. A "That's true" answer appends
to data/approved_experience_facts.json with evidence "user statement <date>"; "I don't have
this" appends to data/confirmed_gaps.json. Both files are seeded into every later
assessment, so facts_hash / confirmed_gaps_hash change and the next assess is a cache miss by
construction (see app.pipeline.cache's key). The statement is denylist-scanned before it is
stored, so nothing that must never reach an employer-facing artifact can enter the corpus.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Optional

from app.pipeline import search_cache
from app.tools import confirmed_gaps_seed, experience_seed

FACT_TYPE_USER_STATEMENT = "user_statement"


def resolve_assessment(conn, id_or_link: str) -> Optional[dict]:
    """A stored assessment by its short id, else the latest one for a listing link."""
    record = search_cache.load_assessment_by_id(conn, id_or_link)
    if record is None:
        record = search_cache.load_latest_assessment(conn, id_or_link)
    return record


def open_questions(record: dict) -> list[dict]:
    """The undocumented mandatory requirements of a stored assessment, numbered from 1 in
    the order the assessment listed them -- the same numbering `assess` prints."""
    reqs = [
        r for r in (record.get("result") or {}).get("requirements", [])
        if r.get("kind") == "must" and r.get("state") == "undocumented"
    ]
    return [{"n": i, "text": r["text"]} for i, r in enumerate(reqs, start=1)]


def question_requirement(record: dict, n: int) -> str:
    questions = open_questions(record)
    if not 1 <= n <= len(questions):
        raise ValueError(f"question {n} does not exist; this assessment has {len(questions)} open question(s)")
    return questions[n - 1]["text"]


def fact_statements_by_display_id(path: Optional[Path] = None) -> dict[str, str]:
    """display_id -> statement, using the same sequential EXP-NNN numbering seed_pilot_facts
    assigns when it loads the file in order."""
    facts = experience_seed.load_seed_facts(path if path is not None else experience_seed.DEFAULT_PATH)
    return {f"EXP-{i:03d}": f.statement for i, f in enumerate(facts, start=1)}


def _scan_denylist(text: str) -> None:
    from app.db.connection import init_db
    from app.tools import redaction

    conn = init_db(Path(":memory:"))
    redaction.scan_and_raise(conn, text, "assessment answer")


def record_answer(
    conn,
    id_or_link: str,
    n: int,
    text: str,
    gap: bool = False,
    when: Optional[date] = None,
    facts_path: Optional[Path] = None,
    gaps_path: Optional[Path] = None,
) -> dict:
    """Returns {"recorded": "fact"|"gap", "requirement", "assessment_id", "canonical_url",
    "question"}. Raises LookupError (no such assessment), ValueError (bad question number or
    an empty "That's true" statement), or redaction.ConfidentialityDisclosureDetected."""
    record = resolve_assessment(conn, id_or_link)
    if record is None:
        raise LookupError(f"no stored assessment for {id_or_link!r}")
    requirement = question_requirement(record, n)
    text = (text or "").strip()
    today = (when or date.today()).isoformat()

    if gap:
        if text:
            _scan_denylist(text)
        path = gaps_path or confirmed_gaps_seed.DEFAULT_PATH
        gaps = confirmed_gaps_seed.load_seed_gaps(path)
        reason = f"user statement {today}: I don't have this" + (f" -- {text}" if text else "")
        gaps.append(confirmed_gaps_seed.GapSeed(requirement_text=requirement, reason=reason))
        confirmed_gaps_seed.save_seed_gaps(gaps, path)
        kind = "gap"
    else:
        if not text:
            raise ValueError("'That's true' needs the statement that makes it true")
        _scan_denylist(text)
        path = facts_path or experience_seed.DEFAULT_PATH
        facts = experience_seed.load_seed_facts(path)
        facts.append(experience_seed.SeedFact(
            fact_type=FACT_TYPE_USER_STATEMENT,
            statement=text,
            evidence=f"user statement {today} -- answers: {requirement}",
            tags=["user-statement"],
        ))
        experience_seed.save_seed_facts(facts, path)
        kind = "fact"

    return {
        "recorded": kind,
        "requirement": requirement,
        "assessment_id": record["id"],
        "canonical_url": record["canonical_url"],
        "question": n,
    }
