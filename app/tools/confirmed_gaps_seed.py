"""Persisted, user-confirmed gaps seed -- the confirmed_gaps
analog of app.tools.experience_seed.py. Before this module existed, app.workers.
confirmed_gaps.py was wired ONLY into the offline fixture path (app.pipeline.loaders.
load_confirmed_gaps_fixture) -- a real --live run never seeded any confirmed gap into its
per-run ledger.db, so a user-confirmed gap recorded in one run would vanish at the next run's
fresh init_db(). This module closes that gap the same way experience_seed.py already closed
it for approved facts: one durable, user-confirmed list, persisted at data/confirmed_gaps.json
(blanket data/ gitignore -- personal career content, same boundary as the resume and the
approved-facts file), that every live run loads into its own fresh per-run database via
`app.workers.confirmed_gaps.create_confirmed_gap`, instead of starting empty every time.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

DEFAULT_PATH = Path("data/confirmed_gaps.json")


@dataclass
class GapSeed:
    requirement_text: str
    reason: Optional[str] = None


def load_seed_gaps(path: Path = DEFAULT_PATH) -> list[GapSeed]:
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    return [GapSeed(**item) for item in data]


def save_seed_gaps(gaps: list[GapSeed], path: Path = DEFAULT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(g) for g in gaps], indent=2))


def seed_pilot_gaps(conn, gaps: Optional[list[GapSeed]] = None) -> list[dict]:
    """Loads the persisted seed (or the given list) into `conn`'s confirmed_gaps table.
    Intended for a fresh per-run database only -- never data/agent.db."""
    from app.workers import confirmed_gaps as confirmed_gaps_module

    gaps = gaps if gaps is not None else load_seed_gaps(DEFAULT_PATH)
    return [confirmed_gaps_module.create_confirmed_gap(conn, g.requirement_text, reason=g.reason) for g in gaps]


def confirmed_gaps_hash(gaps: list[dict]) -> str:
    """Mirrors app.pipeline.loaders.facts_hash's shape -- stable across key ordering, changes
    whenever the confirmed set (by requirement_text + reason) changes."""
    import hashlib

    state = sorted((g["requirement_text"].lower(), g.get("reason") or "") for g in gaps)
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
