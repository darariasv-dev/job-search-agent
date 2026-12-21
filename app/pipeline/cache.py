"""Persistent assessment cache (Section B0.5, 2026-09-12). Composite key over every policy
input that could change an assessment's outcome, so a change to any ONE of them (taxonomy,
scoring policy, facts, confirmed gaps, prompt, routing config) invalidates only what it
should, never everything and never nothing.

Section F (2026-09-12): migrated onto harness_core.cache -- this module is now a thin,
project-specific wrapper that keeps its own FIXED 7-field named signature (every existing
call site's exact positional/keyword args, unchanged) while delegating the actual composite-
key computation and storage to harness_core's generic dict-of-named-hashes cache. The
resulting cache_key STRING VALUE changes from before this migration (harness_core.cache hashes
"name=value" pairs, not bare values) -- a deliberate, harmless break: this cache holds only
recomputable performance state, never anything that needs to survive a migration.

Its own small SQLite file under data/pipeline/cache/ -- never data/agent.db, matching this
project's hard personal-data boundary (this file holds hashes and assessment JSON, not raw
personal data, but it lives under the data/ directory's blanket gitignore regardless).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from harness_core import cache as harness_cache

DEFAULT_PATH = Path("data/pipeline/cache/assessments.db")


def get_connection(path: Path = DEFAULT_PATH) -> sqlite3.Connection:
    return harness_cache.get_connection(path)


def compute_cache_key(
    content_hash: str,
    facts_hash: str,
    confirmed_gaps_hash: str,
    taxonomy_hash: str,
    scoring_policy_version: str,
    prompt_hash: str = "",
    routing_hash: str = "",
    provider_hash: str = "",
) -> str:
    """`prompt_hash`/`routing_hash`/`provider_hash` default to empty strings for callers that
    predate them, so the key SHAPE (the ordered, named fields hashed together) never changes
    again once a caller starts passing them -- only the values do. `provider_hash` (router
    extension, 2026-09-13) identifies the EFFECTIVE provider+model that answered -- distinct
    from `routing_hash` (the policy file's content) because a runtime escalation can route a
    call to a different tier than the policy names."""
    return harness_cache.compute_cache_key({
        "content_hash": content_hash, "facts_hash": facts_hash,
        "confirmed_gaps_hash": confirmed_gaps_hash, "taxonomy_hash": taxonomy_hash,
        "scoring_policy_version": scoring_policy_version, "prompt_hash": prompt_hash,
        "routing_hash": routing_hash, "provider_hash": provider_hash,
    })


def get_cached_assessment(conn: sqlite3.Connection, cache_key: str) -> Optional[dict]:
    return harness_cache.get_cached(conn, cache_key)


def save_assessment(
    conn: sqlite3.Connection,
    cache_key: str,
    assessment_dict: dict,
    content_hash: str,
    facts_hash: str,
    confirmed_gaps_hash: str,
    taxonomy_hash: str,
    scoring_policy_version: str,
    prompt_hash: str = "",
    routing_hash: str = "",
    provider_hash: str = "",
) -> None:
    components = {
        "content_hash": content_hash, "facts_hash": facts_hash,
        "confirmed_gaps_hash": confirmed_gaps_hash, "taxonomy_hash": taxonomy_hash,
        "scoring_policy_version": scoring_policy_version, "prompt_hash": prompt_hash,
        "routing_hash": routing_hash, "provider_hash": provider_hash,
    }
    harness_cache.save_cached(conn, cache_key, components, assessment_dict)
