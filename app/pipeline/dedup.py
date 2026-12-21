"""Content-based clustering for the SAME req posted across multiple locations, and repost
detection (A5, 2026-09-12). Deliberately a simple normalize(employer)+normalize(title) key,
not a real simhash on description_text -- noted as a simplification, not silently claimed as
more than it is (the original spec's own "simhash(description_text)" language is more than
this pass needs; a genuine text-similarity signal is future work if false-merges/false-splits
turn up in practice).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from app.pipeline.records import FetchedJob, ListingRef

DEFAULT_REPOST_WINDOW_DAYS = 120


def dedupe_listing_refs(refs: list[ListingRef]) -> tuple[list[ListingRef], int]:
    """Release 1 / S1.6: called at the end of every discover(). Drops (a) exact canonical_url
    duplicates and (b) within one (provider, board_token, cluster_key) the same req posted
    twice -- identical published_at date AND location_raw as an already-kept ref. Order
    preserving, first occurrence kept. Returns (kept, removed_count)."""
    kept: list[ListingRef] = []
    seen_urls: set[str] = set()
    seen_reqs: set[tuple] = set()
    removed = 0
    for ref in refs:
        url = ref.canonical_url or ""
        if url and url in seen_urls:
            removed += 1
            continue
        req_key = (
            ref.provider, ref.board_token, cluster_key(ref.employer, ref.title),
            (ref.published_at or "")[:10], (ref.location_raw or "").strip().lower(),
        )
        if req_key in seen_reqs:
            removed += 1
            continue
        if url:
            seen_urls.add(url)
        seen_reqs.add(req_key)
        kept.append(ref)
    return kept, removed

_PUNCTUATION_RE = re.compile(r"[^\w\s]")


def normalize_for_clustering(text: Optional[str]) -> str:
    text = (text or "").lower()
    text = _PUNCTUATION_RE.sub(" ", text)
    return " ".join(text.split())


def cluster_key(employer: str, title: str) -> str:
    return f"{normalize_for_clustering(employer)}::{normalize_for_clustering(title)}"


def cluster_by_employer_and_title(fetched_jobs: list[FetchedJob]) -> dict[str, list[FetchedJob]]:
    """Groups FetchedJobs whose employer+title normalize to the same key -- e.g. the same req
    posted once per location. Order-preserving within each cluster."""
    clusters: dict[str, list[FetchedJob]] = {}
    for job in fetched_jobs:
        key = cluster_key(job.employer, job.title)
        clusters.setdefault(key, []).append(job)
    return clusters


def _parse_date(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_repost(cluster: list[FetchedJob], max_days: int = DEFAULT_REPOST_WINDOW_DAYS) -> bool:
    """True if the cluster contains at least 2 distinct provider job IDs, one of which is
    closed (open_evidence.close_date set), and another member's published_at falls within
    `max_days` of that closure -- the "closed cluster member + a new ID within 120 days"
    signal from A5."""
    distinct_ids = {job.provider_job_id for job in cluster}
    if len(distinct_ids) < 2:
        return False

    closed_dates = [d for d in (_parse_date(j.open_evidence.close_date) for j in cluster) if d is not None]
    if not closed_dates:
        return False

    published_dates = [d for d in (_parse_date(j.published_at) for j in cluster) if d is not None]
    for closed_date in closed_dates:
        for published_date in published_dates:
            delta_days = (published_date - closed_date).days
            if 0 <= delta_days <= max_days:
                return True
    return False


def find_prior_posting(
    employer: str,
    title: str,
    canonical_url: str,
    seen_rows: list[dict],
    current_urls: set[str],
    now: Optional[datetime] = None,
    max_days: int = DEFAULT_REPOST_WINDOW_DAYS,
) -> Optional[dict]:
    """History-based repost signal for the `search` command (2026-09-28, ported idea from
    career-ops's detect-reposts): a listing first seen THIS run whose employer+title cluster
    key matches an earlier-seen listing under a DIFFERENT link that is no longer on the
    boards this run, first seen within `max_days`. That is "the old posting disappeared and
    the same role came back under a new ID" -- a signal worth showing, never proof, so the
    caller flags it and never excludes on it.

    `seen_rows` are search_cache.seen_listing_rows() dicts (canonical_url, employer, title,
    first_seen_at); `current_urls` is every canonical_url discovered this run across ALL
    boards (not just the rows that passed search filters), so a prior link still being live
    anywhere means "multi-location/concurrent posting", not a repost. Returns the most
    recent matching prior row, or None. is_repost() above is the older, close_date-based
    check for a FetchedJob cluster; it needs closure evidence that search never has."""
    now = now or datetime.now(timezone.utc)
    key = cluster_key(employer, title)
    best: Optional[dict] = None
    best_seen: Optional[datetime] = None
    for row in seen_rows:
        prior_url = row.get("canonical_url") or ""
        if not prior_url or prior_url == canonical_url or prior_url in current_urls:
            continue
        if cluster_key(row.get("employer") or "", row.get("title") or "") != key:
            continue
        seen_at = _parse_date(row.get("first_seen_at"))
        if seen_at is None:
            continue
        if seen_at.tzinfo is None:
            seen_at = seen_at.replace(tzinfo=timezone.utc)
        if not (0 <= (now - seen_at).days <= max_days):
            continue
        if best_seen is None or seen_at > best_seen:
            best, best_seen = row, seen_at
    return best
