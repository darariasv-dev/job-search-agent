"""Facts-hash change detector: "B2 runs when
approved facts land in data/approved_experience_facts.json -- detect via facts_hash change at
the start of any later phase and run B2 before continuing."

`current_real_facts_hash()` seeds the real approved-facts file into a fresh, throwaway
in-memory sqlite db (never data/agent.db) via the exact same seed_pilot_facts ->
get_approved_facts -> loaders.facts_by_id_from_fixture path scripts/run_pipeline.py --live
already uses, so the hash it produces is EXACTLY the facts_hash a live run would use -- not a
separate, possibly-diverging computation.

The last-seen hash is persisted at data/pipeline/last_facts_hash.txt (gitignored, under the
data/ personal-data boundary, since even a hash derived from personal facts stays out of git
here). `check_and_get_status()` is the one entry point every later phase's start should call:
returns "unchanged" (nothing to do), "first_run" (no baseline existed -- current hash recorded
as the new baseline, nothing to do), or "changed" (facts were edited since the baseline --
caller must run B2 before continuing, then call `record_baseline()` with the new hash)."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from app.pipeline import loaders

BASELINE_PATH = Path("data/pipeline/last_facts_hash.txt")


def current_real_facts_hash() -> str:
    from pathlib import Path as _Path

    from app.db.connection import init_db
    from app.tools.experience_seed import seed_pilot_facts
    from app.workers import experience_facts

    conn = init_db(_Path(":memory:"))
    seed_pilot_facts(conn)
    facts = experience_facts.get_approved_facts(conn)
    return loaders.facts_hash(facts)


def read_baseline(path: Path = BASELINE_PATH) -> Optional[str]:
    if not path.exists():
        return None
    return path.read_text().strip() or None


def record_baseline(facts_hash: str, path: Path = BASELINE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(facts_hash)


def check_and_get_status(path: Path = BASELINE_PATH) -> tuple[str, str]:
    """Returns (status, current_hash). status is "first_run" (baseline just recorded, no B2
    needed), "unchanged" (matches baseline, no B2 needed), or "changed" (caller must run B2,
    then call record_baseline(current_hash))."""
    current = current_real_facts_hash()
    baseline = read_baseline(path)
    if baseline is None:
        record_baseline(current, path)
        return "first_run", current
    if baseline == current:
        return "unchanged", current
    return "changed", current
