"""Per-listing user overrides (Release 3, 2026-09-13). The first: a `years_gate_band_unclear`
override -- the user chooses to apply although a posting asks for slightly more years. Recorded HERE, for one listing, with the user's own words; never a
change to policy/scoring_policy or the years-gate rule. Read by commands.draft_listing (a
band_unclear listing with an override is draftable) and shown in the match panel.

File: data/pipeline/overrides.json (gitignored under data/). Resolved at call time."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

OVERRIDES_PATH = Path("data/pipeline/overrides.json")
KIND_YEARS_GATE = "years_gate_band_unclear"
# 2026-09-28: the user chose to pursue a listing scored skip_recommended (scoring policy v4).
KIND_SKIP_RECOMMENDED = "skip_recommended"
# 2026-09-28: the user's explicit, per-role agreement to an on-site posting (the "tier 4"
# arrangement sourcing.deterministic_filter otherwise always rejects).
KIND_ONSITE = "onsite_agreed"
KINDS = (KIND_YEARS_GATE, KIND_SKIP_RECOMMENDED, KIND_ONSITE)


def _path(path: Optional[Path]) -> Path:
    return path if path is not None else OVERRIDES_PATH


def load(path: Optional[Path] = None) -> list[dict]:
    p = _path(path)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def record(canonical_url: str, kind: str, reason: str, decided_by: str = "user", path: Optional[Path] = None,
           now: Optional[str] = None, **details) -> dict:
    entry = {"canonical_url": canonical_url, "kind": kind, "reason": reason, "decided_by": decided_by,
             "at": now or datetime.now(timezone.utc).isoformat(), **details}
    entries = [e for e in load(path) if not (e.get("canonical_url") == canonical_url and e.get("kind") == kind)]
    entries.append(entry)
    p = _path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entries, indent=2) + "\n")
    return entry


def get(canonical_url: str, kind: str, path: Optional[Path] = None) -> Optional[dict]:
    for e in load(path):
        if e.get("canonical_url") == canonical_url and e.get("kind") == kind:
            return e
    return None


def has_years_gate_override(canonical_url: str, path: Optional[Path] = None) -> bool:
    return get(canonical_url, KIND_YEARS_GATE, path) is not None
