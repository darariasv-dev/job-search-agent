"""Loads the pipeline harness's policy/profile fixtures (or, for taxonomy, the real persisted
one) into the shapes app/pipeline/stages.py and scoring.py need, plus the hash functions used
in the assessment cache key (Section 2.3 / G2.3: taxonomy_hash + scoring_policy_version, added
to the existing content_hash + facts_hash + confirmed_gaps_hash key)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml


def content_sha256(obj) -> str:
    """Stable hash of any JSON-serializable object -- sorted keys, so field order never
    changes the hash."""
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def load_experience_fixture(path: Path) -> tuple[dict, list[dict]]:
    """Returns (profile_dict, facts_list) from an experience.sample.yaml -- profile_dict has
    candidate_name/resume_text; facts_list is a list of dicts shaped like
    app.workers.experience_facts rows."""
    data = yaml.safe_load(Path(path).read_text())
    facts = data.get("facts", [])
    profile = {
        "candidate_name": data.get("candidate_name"),
        "resume_text": data.get("resume_text"),
        "state_of_residence": data.get("state_of_residence"),
        "max_office_days_per_week": data.get("max_office_days_per_week"),
    }
    return profile, facts


def facts_by_id_from_fixture(facts: list[dict]) -> dict:
    return {f["display_id"]: f for f in facts if f.get("approved")}


def facts_hash(facts: list[dict]) -> str:
    """Content hash of the approved facts: id AND statement. Ids alone (the pre-2026-09-13
    form) missed an amended statement under an unchanged id -- e.g. EXP-005 gaining the
    product names -- and would have served a cached assessment built on the old wording."""
    approved = sorted((f["display_id"], f.get("statement") or "") for f in facts if f.get("approved"))
    return content_sha256({"facts": [list(pair) for pair in approved]})


def load_confirmed_gaps_fixture(path: Path) -> list[dict]:
    return json.loads(Path(path).read_text())


def load_scoring_policy_fixture(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def load_taxonomy_fixture(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def taxonomy_hash(taxonomy_dict: dict) -> str:
    return content_sha256(taxonomy_dict)
