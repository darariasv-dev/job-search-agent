"""Per-provider fact-ID demotion log and the auto-escalation rule (router extension,
2026-09-13: "per-provider demotion logging with auto-escalation at the 15%
rule").

What a "demotion" is here: app.pipeline.stages._build_assessment demotes any requirement the
model marked "supported" while citing no valid approved fact ID -- the project's measured
fabrication signal. This module records, per live assessment, how many supported claims the
model made and how many were demoted, keyed by the provider+model that answered.

The rule (defined here -- no 15% rule existed in code before this): over a provider's last
WINDOW assessment records, once at least MIN_RECORDS exist, if demoted / supported_claims >
ESCALATION_RATE, the next call for that purpose is routed to the strong tier instead, and an
`escalated_to_strong` event is appended alongside. This is a rolling-window file
(data/pipeline/routing_eval/provider_demotions.jsonl, gitignored under data/), NOT a policy
edit: an auto-escalation is logged evidence that shows up in every run summary; moving a
task between tiers in policy/model_routing.v1.yaml stays the eval's job
(scripts/eval_routing.py). Exactly 0.15 does not escalate; strictly above does."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

LOG_PATH = Path("data/pipeline/routing_eval/provider_demotions.jsonl")

ESCALATION_RATE = 0.15
MIN_RECORDS = 5
WINDOW = 20
ACTION_ESCALATED = "escalated_to_strong"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _path(path: Optional[Path]) -> Path:
    # Resolved at call time on purpose (a default-bound Path let tests touch real files once).
    return path if path is not None else LOG_PATH


def _append(record: dict, path: Optional[Path]) -> None:
    target = _path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def record(provider: str, model: str, purpose: str, supported_claims: int, demoted: int,
           path: Optional[Path] = None, now: Optional[str] = None) -> dict:
    entry = {"at": now or _now(), "provider": provider, "model": model, "purpose": purpose,
             "supported_claims": int(supported_claims), "demoted": int(demoted)}
    _append(entry, path)
    return entry


def record_escalation(provider: str, model: str, purpose: str, rate: float, n: int,
                      path: Optional[Path] = None, now: Optional[str] = None) -> dict:
    entry = {"at": now or _now(), "provider": provider, "model": model, "purpose": purpose,
             "action": ACTION_ESCALATED, "rate": round(rate, 4), "n": int(n)}
    _append(entry, path)
    return entry


def read_records(path: Optional[Path] = None) -> list[dict]:
    target = _path(path)
    if not target.exists():
        return []
    records = []
    for line in target.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a torn line never poisons the whole window
    return records


def window_stats(provider: str, path: Optional[Path] = None, window: int = WINDOW) -> dict:
    """{n, supported_claims, demoted, rate} over the provider's last `window` assessment
    records (escalation events excluded). `rate` is None when no supported claims exist."""
    rows = [r for r in read_records(path) if r.get("provider") == provider and "supported_claims" in r][-window:]
    claims = sum(int(r.get("supported_claims") or 0) for r in rows)
    demoted = sum(int(r.get("demoted") or 0) for r in rows)
    rate = (demoted / claims) if claims else None
    return {"provider": provider, "n": len(rows), "supported_claims": claims, "demoted": demoted, "rate": rate}


def should_escalate(provider: str, path: Optional[Path] = None) -> Optional[dict]:
    """The window stats when the rule fires, else None."""
    stats = window_stats(provider, path)
    if stats["n"] < MIN_RECORDS or stats["rate"] is None:
        return None
    return stats if stats["rate"] > ESCALATION_RATE else None


def rates_by_provider(path: Optional[Path] = None) -> list[dict]:
    providers = sorted({r.get("provider") for r in read_records(path) if r.get("provider") and "supported_claims" in r})
    return [window_stats(p, path) for p in providers]


def escalation_events(path: Optional[Path] = None, limit: int = 10) -> list[dict]:
    return [r for r in read_records(path) if r.get("action") == ACTION_ESCALATED][-limit:]
