"""Search-time enrichment (2026-09-12): bounded, zero-model-call salary + AI-signal lookup for
the few dozen listings that SURVIVE `search`'s filters. Greenhouse and Workday list endpoints
carry no description at all, so at discovery time their salary is honestly "unknown" and the
domain-signal check can only see the title. Fetching per job for every discovered listing
(thousands) would be a crawl; fetching for the survivors (dozens) is one cheap plain-HTTP
call each, cached in app.pipeline.search_cache's job_detail_cache so a repeat search inside
the TTL never re-hits the board. Lever/Ashby survivors already carried their full text at
discovery and are never fetched here. A failed fetch leaves the row exactly as it was --
salary stays unknown, nothing is guessed.
"""
from __future__ import annotations

import sqlite3
from typing import Optional
from urllib.parse import urlparse

from app.pipeline import search_cache
from app.pipeline.records import SearchResult
from app.tools import job_boards, title_matching

DEFAULT_MAX_FETCHES = 100
DEFAULT_TTL_HOURS = 24

_ALREADY_FULL_TEXT_PROVIDERS = ("lever", "ashby")


def _workday_slug_and_external_path(board_token: str, canonical_url: str) -> Optional[tuple[str, str]]:
    """Inverts workday_jobs_to_listings' link construction: the link is
    https://<host>/en-US/<site><external_path>, and the board_token IS the slug
    <host>/<tenant>/<site>. Returns None when the URL doesn't have that shape."""
    try:
        _host, _tenant, site = job_boards._parse_workday_slug(board_token)
    except job_boards.InvalidWorkdaySlug:
        return None
    path = urlparse(canonical_url).path or ""
    prefix = f"/en-US/{site}"
    if not path.startswith(prefix):
        return None
    external_path = path[len(prefix):]
    return (board_token, external_path) if external_path else None


def _fetch_description(result: SearchResult) -> Optional[str]:
    """One bounded per-job fetch for a Greenhouse or Workday survivor; None on any failure or
    for a provider this module doesn't fetch for."""
    if result.provider == "greenhouse":
        parsed = job_boards.greenhouse_job_ref(result.canonical_url, result.board_token)
        if parsed is None:
            return None
        html = job_boards.fetch_greenhouse_job_description(*parsed)
        return job_boards.strip_html(html) if html else None
    if result.provider == "workday":
        parsed = _workday_slug_and_external_path(result.board_token or "", result.canonical_url)
        if parsed is None:
            return None
        html = job_boards.fetch_workday_job_description(*parsed)
        return job_boards.strip_html(html) if html else None
    return None


def enrich_search_results(
    results: list[SearchResult],
    cache_conn: sqlite3.Connection,
    max_fetches: int = DEFAULT_MAX_FETCHES,
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> list[SearchResult]:
    """Mutates each Greenhouse/Workday result in place with salary_min/salary_max from
    job_boards.extract_salary_range and an upgraded has_domain_signal (False -> True only,
    never downgraded) from the fetched description. At most max_fetches live fetches per
    call; cache hits don't count. Returns the same list."""
    live_fetches = 0
    for result in results:
        if result.provider in _ALREADY_FULL_TEXT_PROVIDERS:
            continue
        text = search_cache.get_cached_job_detail(cache_conn, result.canonical_url, ttl_hours=ttl_hours)
        if text is None:
            if live_fetches >= max_fetches:
                continue
            live_fetches += 1
            fetched = _fetch_description(result)
            if fetched is None:
                continue
            text = fetched
            search_cache.save_cached_job_detail(cache_conn, result.canonical_url, text)
        if not text:
            continue
        result.description_available = True
        result.description_text = text
        if result.salary_max is None:
            salary_min, salary_max = job_boards.extract_salary_range(text)
            if salary_min or salary_max:
                result.salary_min, result.salary_max = salary_min, salary_max
        if not result.has_domain_signal and title_matching.has_domain_signal(result.title, text[:600]):
            result.has_domain_signal = True
    return results
