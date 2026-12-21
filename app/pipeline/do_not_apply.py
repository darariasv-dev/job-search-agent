"""Do-not-apply employer list (for example, a company you are already interviewing with). Personal context, so it lives in the gitignored
data/pipeline/do_not_apply.json -- never in git. Enforced in code at every point an
application could start or go out: search results (hidden), sourcing.deterministic_filter
(screen + the bridge's listing writer), and submission.submit_application (last line).

File shape: [{"employer": "Example Bank", "reason": "...", "added_at": "..."}]. Matching is a
normalized employer-name comparison (case, punctuation and spacing ignored), so a Workday
tenant id like "examplebank" matches "Example Bank"."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

PATH = Path("data/pipeline/do_not_apply.json")


def _norm(name: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def load(path: Optional[Path] = None) -> list[dict]:
    p = path or PATH
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def add(employer: str, reason: str, path: Optional[Path] = None) -> dict:
    entries = [e for e in load(path) if _norm(e.get("employer")) != _norm(employer)]
    entry = {"employer": employer, "reason": reason, "added_at": datetime.now(timezone.utc).isoformat()}
    entries.append(entry)
    p = path or PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entries, indent=2) + "\n")
    return entry


def blocked_reason(employer: Optional[str], path: Optional[Path] = None) -> Optional[str]:
    """The reason string if `employer` is on the list, else None."""
    key = _norm(employer)
    if not key:
        return None
    for e in load(path):
        if _norm(e.get("employer")) == key:
            return f"on your do-not-apply list ({e.get('employer')}: {e.get('reason') or 'no reason given'})"
    return None
