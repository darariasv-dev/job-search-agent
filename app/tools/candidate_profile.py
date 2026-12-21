"""Persisted real candidate-profile seed (Section B1, 2026-09-12), same convention as
app.tools.experience_seed: grounded in a single read-only read of data/agent.db's
`experience_profile` table (never written here, never re-read on every run), so
scripts/run_pipeline.py's --live mode can build a real ExperienceProfile without opening
data/agent.db itself.

Lives at data/candidate_profile.json (blanket data/ gitignore -- personal career content,
same boundary as the resume/facts seed)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

DEFAULT_PATH = Path("data/candidate_profile.json")


def save_profile_seed(resume_text: str, state_of_residence: str, max_office_days_per_week: str, path: Path = DEFAULT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "resume_text": resume_text,
        "state_of_residence": state_of_residence,
        "max_office_days_per_week": max_office_days_per_week,
    }, indent=2))


def load_profile_seed(path: Path = DEFAULT_PATH) -> Optional[dict]:
    if not path.exists():
        return None
    return json.loads(path.read_text())
