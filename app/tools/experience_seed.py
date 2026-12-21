"""Persisted, user-approved experience-fact seed (Section 3, 2026-09-12 correction pass).

The first pilot asked the user to retype 3-5 real experience statements by hand because no
persistent facts existed outside a disposable per-run pilot database. That's exactly the kind
of already-settled work Section 2 says not to repeat. This module holds one durable,
user-approved seed list -- grounded in the real resume read read-only from data/agent.db and
in the user's direct answers to clarifying questions -- that every future pilot run loads into
its own fresh pilot database via `app.workers.experience_facts.create_fact` +`approve_fact`,
instead of re-asking.

Lives at data/approved_experience_facts.json (blanket data/ gitignore -- this is personal
career content, same boundary as the resume itself).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

DEFAULT_PATH = Path("data/approved_experience_facts.json")


@dataclass
class SeedFact:
    fact_type: str
    statement: str
    employer: Optional[str] = None
    role: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    evidence: Optional[str] = None
    tags: list[str] = field(default_factory=list)


# Deliberately EMPTY (2026-09-12, reviewer finding): the real, user-approved facts live only
# in data/approved_experience_facts.json (gitignored). A hardcoded copy here would put
# resume content -- employer, title, dates, metrics -- into a git-tracked file, which
# CLAUDE.md's personal-data boundary forbids. seed_pilot_facts is file-only; with no file it
# seeds nothing rather than falling back to anything in code.
DEFAULT_SEED_FACTS: list[SeedFact] = []


def load_seed_facts(path: Path = DEFAULT_PATH) -> list[SeedFact]:
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    return [SeedFact(**item) for item in data]


def save_seed_facts(facts: list[SeedFact], path: Path = DEFAULT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(f) for f in facts], indent=2))


def seed_pilot_facts(conn, facts: Optional[list[SeedFact]] = None) -> list[dict]:
    """Loads the persisted seed (or the given list) into `conn`'s experience_facts table as
    already-approved facts. Intended for a fresh pilot database only -- never for
    data/agent.db."""
    from app.workers import experience_facts

    facts = facts if facts is not None else load_seed_facts(DEFAULT_PATH)
    created = []
    for seed in facts:
        fact = experience_facts.create_fact(
            conn, seed.fact_type, seed.statement, employer=seed.employer, role=seed.role,
            start_date=seed.start_date, end_date=seed.end_date, evidence=seed.evidence,
            tags=seed.tags,
        )
        created.append(experience_facts.approve_fact(conn, fact["id"]))
    return created
