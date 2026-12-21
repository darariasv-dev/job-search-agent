"""Pipeline stages (2026-09-12 harness build): discover -> screen -> fetch -> assess -> draft.

"No third pipeline": every stage wraps an EXISTING module -- title_matching, job_boards,
sourcing.deterministic_filter, app.pipeline.scoring, tailoring's TailoredResume/
fabrication_lint/redaction. Nothing here re-derives logic those modules already own. Each
function takes the previous stage's records and returns the next stage's; scripts/
run_pipeline.py is responsible for persisting each stage's output as JSONL, not these
functions themselves.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from app.pipeline.records import (
    Assessment,
    BulletProvenance,
    DraftPackage,
    EligibilityInfo,
    FetchedJob,
    GateResult,
    ListingRef,
    OpenEvidence,
    RequirementAssessment,
    SalaryInfo,
    ScreenedListing,
    SearchResult,
    UsageRecord,
)
from app.pipeline import cache as cache_module
from app.pipeline import dedup, eligibility_gates
from app.pipeline import scoring as scoring_module
from app.pipeline import years_gate as years_gate_module
from app.tasks.models import now_iso
from app.tools import job_boards, policy_files, redaction
from app.tools import title_matching
from app.tools.fabrication_lint import FabricationDetected, lint_tailored_resume
from app.workers import source_trust, sourcing, verification
from app.workers.intake import ExperienceProfile
from app.workers.tailoring import TailoredBullet, TailoredResume

# Section B0.4 (2026-09-12): app.workers.source_trust.classify_source is HOST-based (is the
# application link on a known ATS/employer domain?) -- it correctly rejects a raw
# indeed.com/linkedin.com link, but it does NOT catch a staffing/job-matching business that
# republishes third-party roles through its own, legitimately-hosted company slug on a real
# ATS. "jobgether" (confirmed live, 2026-09-12: 4,128 listings on its Lever board spanning
# wildly unrelated roles/countries -- AI engineers in India, engineering-plastics PMs,
# cardiac device roles, all under one "company") is exactly this: its links pass
# classify_source's host check cleanly (jobs.lever.co IS a verified ATS domain), so a
# host-based gate alone would still let it through. This is a separate, narrower problem
# (a known aggregator's own company slug) than what source_trust.py was built to solve, so
# it gets its own, explicit, small denylist rather than stretching classify_source's meaning.
#
# Section C (2026-09-12): the denylist itself now lives in the versioned, content-hashed
# policy/sources.yaml (previously a hardcoded frozenset here) -- a function, not a
# module-level constant, so a policy-file edit is picked up without a process restart.
def _known_aggregator_slugs() -> frozenset:
    return policy_files.load_known_aggregator_slugs()

# ---------------------------------------------------------------------------
# Discover
# ---------------------------------------------------------------------------


def discover_from_fixtures(fixtures_dir: Path, board_tokens: list[str]) -> list[ListingRef]:
    """Offline discover(): reads recorded board.json fixtures, zero network. Feeds the
    SAME job_boards.greenhouse_jobs_to_listings transform a live fetch would use, so offline
    and live discover() produce identical ListingRef shapes from the same raw JSON shape."""
    refs: list[ListingRef] = []
    for token in board_tokens:
        board_path = Path(fixtures_dir) / token / "board.json"
        if not board_path.exists():
            continue
        data = json.loads(board_path.read_text())
        raw_listings = job_boards.greenhouse_jobs_to_listings(data.get("jobs", []), token)
        refs.extend(_raw_listings_to_refs(raw_listings, token))
    return refs


def discover_live(board_tokens: list[str]) -> tuple[list[ListingRef], dict[str, "job_boards.BoardFetchResult"]]:
    """Live discover(): job_boards.fetch_greenhouse_board_status, the same real public API
    this project already uses everywhere else -- one request per board token. Returns
    (refs, board_results) so a caller (the preflight table, summary.json) can report each
    board's real status (Section A1: "ok"/"empty"/"unavailable"/"invalid_response") instead
    of silently treating every board the same way a bare listing list would.

    Greenhouse-only, kept for backward compatibility with existing callers/tests that pass a
    flat token list -- see discover_live_multi below for Lever/Ashby-inclusive discovery."""
    refs: list[ListingRef] = []
    board_results: dict[str, job_boards.BoardFetchResult] = {}
    for token in board_tokens:
        result = job_boards.fetch_greenhouse_board_status(token)
        board_results[token] = result
        refs.extend(_raw_listings_to_refs(result.listings, token, provider="greenhouse"))
    return refs, board_results


_PROVIDER_STATUS_FETCHERS = {
    "greenhouse": "fetch_greenhouse_board_status",
    "lever": "fetch_lever_board_status",
    "ashby": "fetch_ashby_board_status",
    "workday": "fetch_workday_board_status",
}

# Whole-fetch deadline per board (2026-09-28). httpx's timeout=15 is an INACTIVITY timeout:
# a large board that trickles bytes (confirmed live: one large Lever board, ~1 MB over a slow link)
# never trips it, and one such board stalled an entire `search` run indefinitely. Each board
# fetch now runs in a daemon thread joined with this deadline; an overrun is reported as
# status "timeout" (never cached, so the next run simply retries it) and discovery moves on.
# The daemon thread is abandoned, never waited on at exit.
BOARD_FETCH_STATUS_TIMEOUT = "timeout"
DEFAULT_BOARD_FETCH_DEADLINE_SECONDS = 90


# Lever's public API returns every posting WITH its full description in one response --
# measured live 2026-09-28 at 6-9+ MB for large boards at ~33 KB/s per
# connection on a slow network, i.e. 3-5 minutes. Boards download concurrently, so a
# longer Lever-only limit costs little wall time. AGENT_BOARD_FETCH_DEADLINE_SECONDS, when
# set, overrides every provider.
_PROVIDER_DEADLINE_SECONDS = {"lever": 300}


def board_fetch_deadline_seconds(provider: Optional[str] = None) -> float:
    env = os.environ.get("AGENT_BOARD_FETCH_DEADLINE_SECONDS")
    if env is not None:
        return float(env)
    return float(_PROVIDER_DEADLINE_SECONDS.get(provider or "", DEFAULT_BOARD_FETCH_DEADLINE_SECONDS))


def _fetch_board_with_deadline(provider: str, token: str, deadline: Optional[float] = None) -> Optional["job_boards.BoardFetchResult"]:
    """None for an unknown provider; otherwise the fetcher's own result, or a "timeout"
    result when it overran the deadline. An exception raised by the fetcher is re-raised
    here, exactly as a direct call would have."""
    fetcher_name = _PROVIDER_STATUS_FETCHERS.get(provider)
    if fetcher_name is None:
        return None
    fetcher = getattr(job_boards, fetcher_name)
    box: dict = {}

    def _run() -> None:
        try:
            box["result"] = fetcher(token)
        except BaseException as exc:  # re-raised in the calling thread below
            box["error"] = exc

    worker = threading.Thread(target=_run, name=f"board-fetch-{provider}-{token}", daemon=True)
    worker.start()
    worker.join(board_fetch_deadline_seconds(provider) if deadline is None else deadline)
    if worker.is_alive():
        return job_boards.BoardFetchResult(status=BOARD_FETCH_STATUS_TIMEOUT, http_status=None, listings=[])
    if "error" in box:
        raise box["error"]
    return box["result"]


def discover_live_multi(
    board_specs: list[tuple[str, str]]
) -> tuple[list[ListingRef], dict[tuple[str, str], "job_boards.BoardFetchResult"]]:
    """Section B0.4: multi-provider live discover(). `board_specs` is a list of
    (provider, company_slug) pairs -- lets one preflight/live run span Greenhouse AND Lever
    (and, once B0.3 lands, Ashby) instead of Greenhouse only. Same per-board status reporting
    as discover_live, keyed by (provider, slug) since the same slug can exist on more than
    one provider."""
    refs: list[ListingRef] = []
    board_results: dict[tuple[str, str], job_boards.BoardFetchResult] = {}
    for provider, token in board_specs:
        result = _fetch_board_with_deadline(provider, token)
        if result is None:
            continue
        board_results[(provider, token)] = result
        refs.extend(_raw_listings_to_refs(result.listings, token, provider=provider))
    refs, _removed = dedup.dedupe_listing_refs(refs)
    return refs, board_results


DEFAULT_BOARD_FETCH_CONCURRENCY = 6


def board_fetch_concurrency() -> int:
    return max(1, int(os.environ.get("AGENT_BOARD_FETCH_CONCURRENCY", str(DEFAULT_BOARD_FETCH_CONCURRENCY))))


def _fetch_boards_concurrently(specs: list[tuple[str, str]]) -> dict:
    """{(provider, token): BoardFetchResult | None (unknown provider)} for every spec, fetched
    on up to board_fetch_concurrency() daemon threads at once. Each board's deadline counts
    from when ITS fetch actually starts; an overrun is a "timeout" result and frees its slot
    immediately (the abandoned thread never gives the slot back a second time). A fetcher
    exception is re-raised here, as a direct call would."""
    slots = threading.Semaphore(board_fetch_concurrency())
    lock = threading.Lock()
    states: dict = {}
    results: dict = {}
    for provider, token in specs:
        fetcher_name = _PROVIDER_STATUS_FETCHERS.get(provider)
        if fetcher_name is None:
            results[(provider, token)] = None
            continue
        state = {"start": None, "timed_out": False, "done": False, "deadline": board_fetch_deadline_seconds(provider)}

        def _run(token=token, state=state, fetcher=getattr(job_boards, fetcher_name)) -> None:
            slots.acquire()
            with lock:
                state["start"] = time.monotonic()
            try:
                state["result"] = fetcher(token)
            except BaseException as exc:  # re-raised in the calling thread below
                state["error"] = exc
            finally:
                with lock:
                    state["done"] = True
                    if not state["timed_out"]:
                        slots.release()

        worker = threading.Thread(target=_run, name=f"board-fetch-{provider}-{token}", daemon=True)
        states[(provider, token)] = state
        worker.start()
    while True:
        pending = False
        with lock:
            now = time.monotonic()
            for state in states.values():
                if state["done"] or state["timed_out"]:
                    continue
                if state["start"] is not None and now - state["start"] > state["deadline"]:
                    state["timed_out"] = True
                    slots.release()
                    continue
                pending = True
        if not pending:
            break
        time.sleep(0.02)
    for key, state in states.items():
        if state["timed_out"]:
            results[key] = job_boards.BoardFetchResult(status=BOARD_FETCH_STATUS_TIMEOUT, http_status=None, listings=[])
        elif "error" in state:
            raise state["error"]
        else:
            results[key] = state["result"]
    return results


def discover_live_multi_cached(
    board_specs: list[tuple[str, str]], cache_conn: sqlite3.Connection, ttl_hours: int = 6,
) -> tuple[list[ListingRef], dict[tuple[str, str], "job_boards.BoardFetchResult"]]:
    """Same contract as discover_live_multi, but reuses a per-board cached fetch under
    ttl_hours old (app.pipeline.search_cache) instead of always hitting every board live --
    the `search` command's own discovery path, since a rapid
    repeat search shouldn't refetch all 66+ registered boards live every time. A cache MISS
    (stale or absent) always falls through to the exact same live fetcher discover_live_multi
    uses, and always updates the cache afterward -- never silently stale beyond ttl_hours.
    Release 1 / S1.5: the fetch ORDER rotates by a persisted cursor each run."""
    from app.pipeline import search_cache

    refs: list[ListingRef] = []
    board_results: dict[tuple[str, str], job_boards.BoardFetchResult] = {}
    offset = search_cache.next_board_offset(cache_conn, len(board_specs))
    rotated_specs = list(board_specs[offset:]) + list(board_specs[:offset])
    cached_by_spec = {spec: search_cache.get_cached_board(cache_conn, *spec, ttl_hours=ttl_hours) for spec in rotated_specs}
    # Every cache miss is fetched live, several boards at once (2026-09-28): one slow board
    # no longer serializes the whole run behind it.
    live = _fetch_boards_concurrently([spec for spec in rotated_specs if cached_by_spec[spec] is None])
    for provider, token in rotated_specs:
        cached = cached_by_spec[(provider, token)]
        if cached is not None:
            status, http_status, listings = cached
            result = job_boards.BoardFetchResult(status=status, http_status=http_status, listings=listings)
        else:
            result = live.get((provider, token))
            if result is None:
                continue
            # A transient failure is never cached -- otherwise one bad response would keep
            # the board reading FAILED (and its listings unresolvable) for the whole TTL.
            if result.status in ("ok", "empty"):
                search_cache.save_cached_board(cache_conn, provider, token, result.status, result.http_status, result.listings)
            else:
                # Labelled stale fallback: the board's last good listings, reported with their
                # age in the status (so it still reads under "Boards FAILED"), rather than the
                # board silently vanishing. Assess re-checks any posting live before spending.
                last_good = search_cache.get_last_good_board(cache_conn, provider, token)
                if last_good is not None:
                    fetched_at, listings = last_good
                    result = job_boards.BoardFetchResult(
                        status=f"{result.status}; showing cached listings from {fetched_at[:16]}",
                        http_status=result.http_status, listings=listings,
                    )
        board_results[(provider, token)] = result
        refs.extend(_raw_listings_to_refs(result.listings, token, provider=provider))
    refs, _removed = dedup.dedupe_listing_refs(refs)
    return refs, board_results


def search_listings(
    refs: list[ListingRef],
    metro_map: dict[tuple[str, str], str],
    ai_native_map: dict[tuple[str, str], bool],
    candidate_state: str,
    families: tuple[str, ...] = ("A", "B"),
    metros: Optional[set] = None,
    max_age_days: int = 45,
    min_salary: Optional[int] = None,
) -> list[SearchResult]:
    """The `search` command's own filter -- deliberately NOT
    screen(), which hard-rejects a closed-seniority-band title: search wants family A/B "any
    band" (open/unclear/closed all included, band reported as its own column), plus a
    broader remote-eligibility check than screen()'s own eligibility resolution (an
    ambiguous/unresolved remote listing is INCLUDED here, never excluded -- "never assert
    from absence" cuts the other way for a discovery tool than it does for a real-spend
    gate). Zero model calls, zero EXTRA network calls beyond whatever discover_live_multi(_
    cached) already fetched: salary is read only from a discovery-stage listing that already
    carries full text (Lever/Ashby's full_description_plain); Greenhouse/Workday's list
    endpoints carry no description at all, so their salary is correctly "unknown" here, never
    specially fetched for this command alone."""
    from app.pipeline import do_not_apply

    results: list[SearchResult] = []
    for ref in refs:
        if do_not_apply.blocked_reason(ref.employer):
            continue  # the user's do-not-apply list: never shown as a candidate
        raw = _listing_ref_to_filter_dict(ref)
        normalized = title_matching.normalize_title(ref.title)
        family, is_adjacent = title_matching.matched_family_or_adjacent(normalized, ref.title)
        if family is None or family not in families:
            continue

        non_us_country = (
            job_boards.detect_non_us_country(raw["location"], raw.get("country"))
            or job_boards.detect_non_us_country(ref.title)
            or (None if names_specific_us_place(raw["location"]) else job_boards.detect_non_us_city(raw["location"]))
        )
        if non_us_country:
            continue
        if names_non_east_territory(ref.title, raw["location"]):
            continue

        arrangement = raw["arrangement"] or "unclear"
        workplace_type = arrangement if arrangement in ("remote", "hybrid", "onsite", "remote_unclear", "hybrid_unclear") else "unclear"
        board_metro = metro_map.get((ref.provider, ref.board_token))
        own_metro = listing_metro(raw["location"])
        remote_like = workplace_type in ("remote", "remote_unclear")

        if metros is None:
            location_ok = True
        elif own_metro is not None:
            location_ok = own_metro in metros
        elif names_specific_us_place(raw["location"]):
            location_ok = False
        else:
            location_ok = board_metro in metros
        if not location_ok and remote_like:
            eligible_locations = raw["remote_eligible_locations"] or []
            if "any" in eligible_locations:
                location_ok = True
            elif workplace_type == "remote_unclear":
                location_ok = True
            elif candidate_state and job_boards.state_eligible(candidate_state, eligible_locations):
                location_ok = True
        if not location_ok:
            continue

        age_is_approximate = False
        age_days = verification.posting_age_days(raw["posted_at"])
        if age_days is None and ref.listing_metadata.get("age_days_approx") is not None:
            age_days = int(ref.listing_metadata["age_days_approx"])
            age_is_approximate = True
        if age_days is not None and age_days > max_age_days:
            continue

        description_text = ref.listing_metadata.get("full_description_plain") or ""
        salary_min = salary_max = None
        if description_text:
            salary_min, salary_max = job_boards.extract_salary_range(description_text)
        if min_salary is not None and salary_max is not None and salary_max < min_salary:
            continue

        band = title_matching.seniority_band(ref.title, family=family)
        has_signal = title_matching.has_domain_signal(ref.title, description_text[:600])
        is_ai_native = ai_native_map.get((ref.provider, ref.board_token), False)

        results.append(SearchResult(
            employer=ref.employer, title=ref.title, family=family, band=band,
            provider=ref.provider, board_token=ref.board_token,
            metro=own_metro or board_metro or "unknown",
            workplace_type=workplace_type, canonical_url=ref.canonical_url,
            salary_min=salary_min, salary_max=salary_max,
            posted_at=raw["posted_at"], age_days=age_days,
            has_domain_signal=has_signal, is_ai_native=is_ai_native,
            description_available=bool(description_text),
            age_is_approximate=age_is_approximate,
            location_label=_location_label(workplace_type, raw["location"], own_metro, board_metro),
            description_text=description_text,
            is_adjacent=is_adjacent,
        ))
    return results


def local_coverage_report(
    refs: list[ListingRef],
    metro_map: dict[tuple[str, str], str],
    ai_native_map: dict[tuple[str, str], bool],
    candidate_state: str,
) -> dict:
    """Release 1 / S1.3: what the metro-tagged boards actually post. Pure over refs already
    fetched -- no network. `local_core` / `local_with_adjacent` are SearchResults from the
    metro-tagged boards whose OWN location names a target locality (any age, no salary
    floor), under a core-only family match and under the adjacent-inclusive match
    respectively; `top_titles` are the 20 most frequent titles across ALL listings on those
    boards, so an empty local list still shows what the local market is posting."""
    from collections import Counter

    metro_boards = {key for key, metro in metro_map.items() if metro != "remote"}
    metro_refs = [r for r in refs if (r.provider, r.board_token) in metro_boards]
    own_metro_by_url = {r.canonical_url: listing_metro(r.location_raw) for r in metro_refs}

    all_rows = search_listings(metro_refs, metro_map, ai_native_map, candidate_state, max_age_days=10**6)
    local_with_adjacent = [r for r in all_rows if own_metro_by_url.get(r.canonical_url) is not None]
    local_core = [r for r in local_with_adjacent if not r.is_adjacent]
    top_titles = [[title, n] for title, n in Counter((r.title or "").strip() for r in metro_refs).most_common(20)]
    return {
        "metro_board_count": len(metro_boards),
        "local_core": local_core,
        "local_with_adjacent": local_with_adjacent,
        "top_titles": top_titles,
    }



def _locality_patterns() -> dict[str, list["re.Pattern"]]:
    """Release 1 / S1.3: compiled once per process from policy/locations.yaml's
    metro_localities. Every locality is matched as a whole word/phrase (so "York" never fires
    inside "New York" and "DC" never inside "DCA"); case-insensitive."""
    global _LOCALITY_PATTERNS
    if _LOCALITY_PATTERNS is None:
        compiled: dict[str, list] = {}
        for metro, names in policy_files.load_metro_localities().items():
            compiled[metro] = [
                re.compile(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", re.IGNORECASE) for name in names if name
            ]
        _LOCALITY_PATTERNS = compiled
    return _LOCALITY_PATTERNS


_LOCALITY_PATTERNS: Optional[dict] = None


# Locality names that also name somewhere else: when the excluding phrase is present the
# locality does not count ("York" inside "New York"; "Washington" as the state).
_LOCALITY_EXCLUSIONS = {
    "york": ("new york",),
    "washington": ("seattle", "washington state", "bellevue", "redmond", "tacoma", "spokane", ", wa"),
}


def listing_metro(location_raw: Optional[str]) -> Optional[str]:
    """Pure: the target metro a listing's OWN location text names (per
    policy/locations.yaml metro_localities), or None when it names no recognizable target
    locality -- a board-level metro tag is only ever a fallback for that None case, never an
    override of what the posting itself says."""
    text = location_raw or ""
    if not text.strip():
        return None
    lowered = text.lower()
    for metro, patterns in _locality_patterns().items():
        for pattern in patterns:
            match = pattern.search(text)
            if not match:
                continue
            exclusions = _LOCALITY_EXCLUSIONS.get(match.group(0).lower(), ())
            if any(ex in lowered for ex in exclusions):
                continue
            return metro
    return None


_US_STATE_CODE_RE = re.compile(
    r"(?<![A-Za-z])(A[LKZR]|C[AOT]|D[CE]|FL|GA|HI|I[DLNA]|K[SY]|LA|M[EDAINSOT]|N[EVHJMYC]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[TA]|W[AVIY])(?![A-Za-z])"
)
_US_STATE_NAMES = (
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
    "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico",
    "new york", "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
)


# Rule: East Coast only. A role scoped to another US sales territory
# ("Associate Solutions Engineer - Mixed Industries (West)", "Solutions Engineering Manager,
# Central") is out even when the listing itself says "Remote - United States".
_NON_EAST_TERRITORY_RE = re.compile(
    r"\b(west(ern)?|west coast|pacific|central|midwest|mountain|southwest|northwest|rockies)\b"
    r"(?!\s+(virginia|pennsylvania|new jersey|new york|florida|maryland))",
    re.IGNORECASE,
)


def names_non_east_territory(title: str, location_raw: Optional[str]) -> bool:
    """Pure: True when the title or location names a US territory other than the East
    Coast. Office addresses ("West End, NC", "Central Ave") don't count: only the
    title, and the location text when it pins no specific US place."""
    if _NON_EAST_TERRITORY_RE.search(title or ""):
        return True
    location = location_raw or ""
    return not names_specific_us_place(location) and bool(_NON_EAST_TERRITORY_RE.search(location))


def names_specific_us_place(location_raw: Optional[str]) -> bool:
    """Pure: True when the listing's own location text pins a real US state/city (a
    case-sensitive two-letter state code or a full state name), so a board-level metro tag
    must NOT be used as a stand-in for it. False for "Multiple Locations", blank, etc."""
    text = location_raw or ""
    if not text.strip():
        return False
    if _US_STATE_CODE_RE.search(text):
        return True
    lowered = text.lower()
    return any(name in lowered for name in _US_STATE_NAMES)


def _location_label(workplace_type: str, location_raw: Optional[str], own_metro: Optional[str], board_metro: Optional[str]) -> str:
    city = (location_raw or "").strip()
    if workplace_type == "remote":
        return "remote"
    if workplace_type == "remote_unclear":
        return "remote (unclear scope)"
    prefix = "hybrid" if workplace_type.startswith("hybrid") else "onsite"
    if own_metro is None and board_metro:
        return f"{prefix} - {city or 'unknown'} (board: {board_metro})"
    return f"{prefix} - {city or 'unknown'}"


def _raw_listings_to_refs(raw_listings: list[dict], token: str, provider: str = "greenhouse") -> list[ListingRef]:
    """Applies BOTH source-trust checks before a listing ever becomes a ListingRef: the known
    aggregator-slug denylist (see module-level comment) and app.workers.source_trust.
    classify_source's host-based check (rejects a raw job-board/aggregator domain, e.g. if an
    application_link somehow pointed at indeed.com/linkedin.com directly) -- the same
    code-enforced gate app.workers.sourcing._filter_and_upsert already applies to every other
    sourcing path in this project, now wired into the new pipeline too.

    `provider` defaults to "greenhouse" for backward compatibility with existing callers, but
    must be passed explicitly for any non-Greenhouse raw-listing source (Lever, Ashby) -- a
    real bug caught 2026-09-12: an earlier one-off exploratory use of this function against
    Lever data left every resulting ListingRef mislabeled provider="greenhouse"."""
    if token in _known_aggregator_slugs():
        return []
    refs = []
    for raw in raw_listings:
        application_link = raw.get("application_link") or ""
        confidence, _reason = source_trust.classify_source(application_link)
        if confidence == source_trust.SOURCE_REJECTED:
            continue
        refs.append(ListingRef(
            employer=raw.get("employer") or token,
            provider=provider,
            board_token=token,
            provider_job_id=raw.get("requisition_id") or None,
            source_url=raw.get("application_link") or "",
            canonical_url=raw.get("application_link") or "",
            title=raw.get("title") or "",
            location_raw=raw.get("location"),
            retrieved_at=now_iso(),
            published_at=raw.get("posted_at"),
            listing_metadata={
                "arrangement": raw.get("arrangement"),
                "remote_eligible_locations": raw.get("remote_eligible_locations"),
                "full_description_plain": raw.get("full_description_plain") or "",
                "country": raw.get("country"),
                # Derived at read time too, so a board cached before this key existed still
                # gets an age from its own relative text instead of reading "unknown" for
                # the rest of the cache TTL.
                "age_days_approx": (
                    raw.get("age_days_approx")
                    if raw.get("age_days_approx") is not None
                    else job_boards.workday_relative_age_days(raw.get("posted_at_relative") or "")
                ),
            },
        ))
    return refs


# ---------------------------------------------------------------------------
# Screen
# ---------------------------------------------------------------------------


def _listing_ref_to_filter_dict(ref: ListingRef) -> dict:
    return {
        "title": ref.title,
        "employer": ref.employer,
        "application_link": ref.canonical_url,
        "arrangement": ref.listing_metadata.get("arrangement"),
        "remote_eligible_locations": ref.listing_metadata.get("remote_eligible_locations") or [],
        "location": ref.location_raw,
        "office_days_per_week": ref.listing_metadata.get("office_days_per_week"),
        "salary_max": ref.listing_metadata.get("salary_max"),
        "posted_at": ref.published_at,
        "country": ref.listing_metadata.get("country"),
    }


def screen(
    refs: list[ListingRef],
    profile: ExperienceProfile,
    ai_native_map: Optional[dict[tuple[str, str], bool]] = None,
) -> list[ScreenedListing]:
    """Reuses title_matching's two-phase matcher (Section G1.1) for the title/domain check,
    and sourcing.deterministic_filter for arrangement/salary/freshness/taxonomy-exclusion --
    the exact same deterministic filter every other sourcing path in this project runs
    through. Salary rule is deterministic_filter's own (reject only below the floor; there is
    no ceiling-based rejection anywhere in that function -- confirmed by inspection, Section
    2.2 of the pipeline harness build).

    `ai_native_map` (Section B0.2, keyed (provider, board_token), from data/boards.yaml via
    boards_registry.load_ai_native_map) waives the domain-signal requirement for an
    unqualified core-role title at a KNOWN ai_native employer -- e.g. "Product Manager" at a
    registered ai_native employer passes without an AI/ML/agentic word in the title, since the
    employer's whole product being AI is itself the signal a generic title can't carry.
    Defaults to {} (no waivers) so every caller that doesn't pass one keeps requiring a real
    domain word, same as before this parameter existed."""
    ai_native_map = ai_native_map or {}
    screened = []
    for ref in refs:
        raw = _listing_ref_to_filter_dict(ref)

        title_ok, title_reason = title_matching.passes_title_and_seniority_filter(ref.title)
        has_title_domain_signal = title_matching.has_domain_signal(ref.title)
        is_ai_native_employer = ai_native_map.get((ref.provider, ref.board_token), False)
        domain_ok = has_title_domain_signal or is_ai_native_employer
        matcher_score = 1.0 if (title_ok and domain_ok) else (0.5 if title_ok else 0.0)
        if not title_ok:
            matcher_reasons = [title_reason]
        elif has_title_domain_signal:
            matcher_reasons = ["domain signal present in title"]
        elif is_ai_native_employer:
            matcher_reasons = ["registered ai_native employer -- domain check waived (data/boards.yaml)"]
        else:
            matcher_reasons = ["no domain signal in title -- needs description check"]

        arrangement = raw["arrangement"] or "unclear"
        workplace_type = arrangement if arrangement in ("remote", "hybrid", "onsite", "remote_unclear", "hybrid_unclear") else "unclear"

        # Country-scope gate: checked FIRST,
        # ahead of title/domain/deterministic_filter -- a non-US location makes a listing
        # ineligible regardless of everything else, zero model calls either way. Confirmed
        # live against the real "builderco | Forward Deployed Builder" UK posting. Also checks the
        # TITLE (not just location): a real gap found while building routing-eval fixtures
        # 2026-09-12 -- some employers (e.g. "example-staffing") embed the country in the title itself
        # ("Driver in Germany, Steinau an der Straße") rather than a location field carrying
        # any country word at all.
        non_us_country = (
            job_boards.detect_non_us_country(raw["location"], raw.get("country"))
            or job_boards.detect_non_us_country(ref.title)
            or (None if names_specific_us_place(raw["location"]) else job_boards.detect_non_us_city(raw["location"]))
        )

        # The user's per-role on-site agreement (app.pipeline.overrides.KIND_ONSITE) is the
        # only thing that makes an on-site posting eligible -- see sourcing.deterministic_filter.
        from app.pipeline import overrides as overrides_module
        from app.pipeline import onsite_areas as onsite_areas_module
        onsite_agreed = arrangement in ("on-site", "onsite") and (
            overrides_module.get(ref.canonical_url, overrides_module.KIND_ONSITE) is not None
            or onsite_areas_module.agreed_area_for(raw["location"]) is not None
        )
        eligibility = EligibilityInfo(
            scope="nationwide" if "any" in (raw["remote_eligible_locations"] or []) else "state-list",
            include_states=[s for s in (raw["remote_eligible_locations"] or []) if s != "any"],
            status="ineligible" if non_us_country else (
                "eligible" if arrangement in ("remote", "hybrid") or onsite_agreed
                else ("unresolved" if "unclear" in arrangement else "ineligible")
            ),
        )
        salary = SalaryInfo(max=raw["salary_max"], confidence="unresolved" if raw["salary_max"] is None else "explicit")
        freshness = verification.classify_freshness(raw["posted_at"])

        keep, reason = sourcing.deterministic_filter(profile, raw)
        if non_us_country:
            decision, reject_reason = "reject", f"non-US location ({non_us_country}) -- ineligible"
        elif not title_ok:
            decision, reject_reason = "reject", title_reason
        elif not keep:
            decision, reject_reason = "reject", reason
        elif not domain_ok:
            decision, reject_reason = "unresolved", "title passes core-role/seniority but needs a description-level domain-signal check"
        else:
            decision, reject_reason = "pass", None

        screened.append(ScreenedListing(
            **ref.__dict__,
            matcher_score=matcher_score,
            matcher_reasons=matcher_reasons,
            workplace_type=workplace_type,
            eligibility=eligibility,
            salary=salary,
            screen_decision=decision,
            reject_reason=reject_reason,
            freshness=freshness,
        ))
    return screened


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


def _content_hash(employer: str, title: str, description_text: str) -> str:
    stable = json.dumps({"employer": employer, "title": title, "description": description_text}, sort_keys=True)
    return hashlib.sha256(stable.encode()).hexdigest()


def fetch_from_fixtures(screened: list[ScreenedListing], fixtures_dir: Path) -> list[FetchedJob]:
    """Offline fetch(): reads a recorded job_<id>.json fixture per PASS/UNRESOLVED listing
    (never for a REJECTed one -- no point fetching a full description for something already
    excluded). Falls back to an empty description if no fixture was recorded for that job id
    (a Phase-A-survivor whose full description wasn't captured -- reported, not guessed).

    The fixture filename uses Greenhouse's own numeric job ID (parsed from canonical_url via
    job_boards.parse_greenhouse_job_url), NOT `provider_job_id` -- provider_job_id is the
    company's own requisition_id field, which for some companies (e.g. "Req-103337") differs
    from the numeric Greenhouse job ID the URL and the job-detail endpoint actually use. A
    real bug caught 2026-09-12: this function originally used provider_job_id directly, which
    happened to work for Gridworks (whose requisition_id coincidentally equals its numeric
    job ID) but silently produced an empty description for Sampledata (whose requisition_id
    does not) -- fetch_live below was never affected, since it already parsed the URL."""
    fetched = []
    for listing in screened:
        if listing.screen_decision == "reject":
            continue
        description_text = ""
        parsed = job_boards.parse_greenhouse_job_url(listing.canonical_url)
        if parsed:
            _, numeric_job_id = parsed
            job_path = Path(fixtures_dir) / (listing.board_token or "") / f"job_{numeric_job_id}.json"
            if job_path.exists():
                data = json.loads(job_path.read_text())
                description_text = job_boards.strip_html(data.get("content"))
        fetched.append(_finish_fetch(listing, description_text))
    return fetched


def fetch_live(screened: list[ScreenedListing]) -> list[FetchedJob]:
    """Live fetch(): for Greenhouse, job_boards.fetch_greenhouse_job_description (one bounded
    per-job call, since Greenhouse's list endpoint has no description at all). For Ashby (and
    any other provider whose list endpoint already returns the full description -- Lever's
    does too, though not yet threaded through the same way), uses the full text already
    captured at discover time (`listing_metadata["full_description_plain"]`) -- no second
    request needed, cheaper than Greenhouse's own path."""
    fetched = []
    for listing in screened:
        if listing.screen_decision == "reject":
            continue
        pre_fetched = listing.listing_metadata.get("full_description_plain") or ""
        if pre_fetched:
            fetched.append(_finish_fetch(listing, pre_fetched))
            continue
        description_text = ""
        # greenhouse_job_ref also handles a Greenhouse job whose public link is the
        # employer's own careers page (?gh_jid=), using the board it was discovered on.
        parsed = job_boards.greenhouse_job_ref(listing.canonical_url, listing.board_token if listing.provider == "greenhouse" else None)
        if parsed:
            raw_description = job_boards.fetch_greenhouse_job_description(*parsed)
            description_text = job_boards.strip_html(raw_description) if raw_description else ""
        fetched.append(_finish_fetch(listing, description_text))
    return fetched



# Policy v2: at this base-salary floor, AI/ML/agentic domain
# signal becomes a RANKING preference for family A/B core-role titles, not a hard gate -- a
# real "AI Product Engineer"/"Solutions Engineer"-shaped role at this compensation band is
# worth a real look even when the posting's own text never uses an AI/ML/agentic/llm word.
# Below this floor (or salary unresolved), domain signal remains a hard requirement,
# unchanged from policy v1.
AI_SIGNAL_PREFERRED_SALARY_FLOOR = 80000


def _finish_fetch(listing: ScreenedListing, description_text: str) -> FetchedJob:
    # Ordinary code, no model call (Section 7): a description-level domain-signal check for
    # any listing screen() left "unresolved" for lack of a title-level signal, and a
    # deterministic salary extraction if the screen stage didn't already have one. Salary is
    # resolved BEFORE the domain-signal decision below so the AI-signal-preferred exception
    # can use the final (possibly description-extracted) salary, not just whatever screen()
    # already had.
    screen_decision = listing.screen_decision
    reject_reason = listing.reject_reason

    salary = listing.salary
    if salary.max is None and description_text:
        salary_min, salary_max = job_boards.extract_salary_range(description_text)
        if salary_min or salary_max:
            salary = SalaryInfo(min=salary_min, max=salary_max, basis="annual", confidence="explicit")

    has_domain_signal: Optional[bool] = None
    if screen_decision == "unresolved":
        has_domain_signal = title_matching.has_domain_signal(listing.title, description_text[:600])
        if has_domain_signal:
            screen_decision, reject_reason = "pass", None
        else:
            family = title_matching.matched_family(title_matching.normalize_title(listing.title))
            if family in ("A", "B") and (salary.max or 0) >= AI_SIGNAL_PREFERRED_SALARY_FLOOR:
                screen_decision, reject_reason = "pass", None
            else:
                screen_decision, reject_reason = "reject", "no AI/ML/platform/agentic/enterprise/payments domain signal in title or description"

    return FetchedJob(
        **listing.__dict__ | {"screen_decision": screen_decision, "reject_reason": reject_reason, "salary": salary},
        description_text=description_text,
        content_hash=_content_hash(listing.employer, listing.title, description_text),
        open_evidence=OpenEvidence(form_present=bool(description_text), checked_at=now_iso()),
        has_domain_signal=has_domain_signal,
    )


# ---------------------------------------------------------------------------
# Assess
# ---------------------------------------------------------------------------


def _fact_ids_in_evidence(evidence: Optional[str]) -> list[str]:
    if not evidence:
        return []
    import re
    return re.findall(r"\bEXP-\d{3}\b", evidence)


def _assessment_from_dict(d: dict) -> Assessment:
    """Reconstructs an Assessment (with its nested dataclass fields) from a plain dict, e.g.
    one just read back out of app.pipeline.cache -- json round-tripping a dataclass loses the
    nested-object types, this restores them."""
    d = dict(d)
    d["eligibility"] = EligibilityInfo(**d["eligibility"])
    d["salary"] = SalaryInfo(**d["salary"])
    d["open_evidence"] = OpenEvidence(**d["open_evidence"])
    d["gates"] = [GateResult(**g) for g in d.get("gates", [])]
    d["requirements"] = [RequirementAssessment(**r) for r in d.get("requirements", [])]
    d["usage"] = UsageRecord(**d["usage"])
    return Assessment(**d)


def assess_from_mock(
    fetched_jobs: list[FetchedJob],
    mock_dir: Path,
    facts_by_id: dict,
    scoring_policy: dict,
    scoring_policy_version: str,
    taxonomy_hash: str,
    facts_hash: str,
    cache_conn: Optional[sqlite3.Connection] = None,
    confirmed_gaps_hash: str = "",
) -> tuple[list[Assessment], list[str]]:
    """Offline assess(): a canned assessment per content_hash (tests/fixtures/mock_model/
    assessments/<content_hash>.json), shaped exactly like a real llm_extract_and_assess_fit
    response, run through the SAME code-side fact-ID verification (Section G2.1), the
    code-derived years-gate (Section 2, taxonomy v2 -- never asserted from the model's own
    prose), and scoring (app.pipeline.scoring) a live assessment would use. Returns
    (assessments, demotion_log) -- the demotion log is the model's measured fabrication rate,
    reported, never hidden.

    Section B0.5: when `cache_conn` is given (app.pipeline.cache.get_connection()), looks up
    a composite-key cache entry before recomputing, and saves a freshly-computed one after --
    a cache hit costs zero "compute" work (no re-parsing the mock file, no re-scoring), which
    is exactly what proves the cache is real for the offline path; assess_live (once built)
    is where this actually saves a model call."""
    assessments = []
    demotions: list[str] = []
    for job in fetched_jobs:
        if job.screen_decision != "pass":
            continue

        cache_key = None
        if cache_conn is not None:
            cache_key = cache_module.compute_cache_key(
                job.content_hash, facts_hash, confirmed_gaps_hash, taxonomy_hash, scoring_policy_version
            )
            cached = cache_module.get_cached_assessment(cache_conn, cache_key)
            if cached is not None:
                assessments.append(_assessment_from_dict(cached))
                continue

        mock_path = Path(mock_dir) / f"{job.content_hash}.json"
        if not mock_path.exists():
            continue
        raw = json.loads(mock_path.read_text())
        assessment, job_demotions = _build_assessment(
            job, raw, facts_by_id, scoring_policy, scoring_policy_version, taxonomy_hash, facts_hash,
            usage=UsageRecord(),
        )
        demotions.extend(job_demotions)
        assessments.append(assessment)

        if cache_conn is not None:
            import dataclasses
            cache_module.save_assessment(
                cache_conn, cache_key, dataclasses.asdict(assessment), job.content_hash, facts_hash,
                confirmed_gaps_hash, taxonomy_hash, scoring_policy_version,
            )
    return assessments, demotions


def _apply_confirmed_gaps(conn: sqlite3.Connection, raw: dict) -> dict:
    """Release 2 fix (2026-09-13, caught live): fit.llm_extract_and_assess_fit -- the combined
    path assess_live calls -- returns the model's raw assessment WITHOUT the confirmed-gap
    override that fit.llm_assess_fit and assess_or_reuse_combined apply, so a gap the user
    confirmed never reached this path. Same rule as fit._apply_evidence_overrides: a
    requirement matching a user-recorded confirmed gap becomes confirmed_absent regardless of
    what the model said -- the ONLY way that state is ever reached, never a model inference."""
    from app.workers import confirmed_gaps as confirmed_gaps_module

    gaps = confirmed_gaps_module.get_confirmed_gaps(conn)
    if not gaps:
        return raw
    for key in ("mandatory_requirements", "preferred_requirements"):
        for item in raw.get(key, []) or []:
            text = item.get("requirement", "")
            gap = confirmed_gaps_module.matches_confirmed_gap(gaps, text) or _fuzzy_gap_match(gaps, text)
            if gap:
                item["status"] = "confirmed_absent"
                item["evidence"] = gap.get("reason") or "confirmed absent"
                item["confidence"] = None
    return raw


_GAP_NORMALIZE_RE = re.compile(r"[^a-z0-9 ]+")
_GAP_STOPWORDS = frozenset({"a", "an", "the", "of", "in", "and", "or", "to", "with", "for", "on", "at", "into", "during"})


def _normalize_gap_text(text: str) -> str:
    return _GAP_NORMALIZE_RE.sub(" ", (text or "").lower().replace("&", " and ").replace("/", " ")).strip()


def _fuzzy_gap_match(gaps: list[dict], requirement_text: str) -> Optional[dict]:
    """The model paraphrases requirement text between runs ("leveraging & positioning" vs
    "leveraging and positioning"), so an exact substring match misses a gap the user
    confirmed. Match on normalized text (case, punctuation, &/and) and, failing that, on
    content-word overlap of at least 0.8 -- never on a single shared word."""
    req_norm = _normalize_gap_text(requirement_text)
    if not req_norm:
        return None
    req_words = {w for w in req_norm.split() if w not in _GAP_STOPWORDS}
    for gap in gaps:
        gap_norm = _normalize_gap_text(gap["requirement_text"])
        if gap_norm and (gap_norm in req_norm or req_norm in gap_norm):
            return gap
        gap_words = {w for w in gap_norm.split() if w not in _GAP_STOPWORDS}
        if req_words and gap_words:
            overlap = len(req_words & gap_words) / max(len(req_words), len(gap_words))
            if overlap >= 0.8 and len(req_words & gap_words) >= 3:
                return gap
    return None


def _count_supported_claims(raw: dict) -> int:
    """How many requirements the model marked "supported" (years-gate items excluded, exactly
    as _build_assessment excludes them) -- the denominator of a provider's demotion rate
    (app.pipeline.provider_demotions)."""
    count = 0
    for key in ("mandatory_requirements", "preferred_requirements"):
        for item in raw.get(key, []) or []:
            if item.get("status") != "supported":
                continue
            if years_gate_module.classify_gate(item.get("requirement", "")) is not None:
                continue
            count += 1
    return count


def _build_assessment(
    job: FetchedJob, raw: dict, facts_by_id: dict, scoring_policy: dict,
    scoring_policy_version: str, taxonomy_hash: str, facts_hash: str, usage: UsageRecord,
) -> tuple[Assessment, list[str]]:
    """Shared by assess_from_mock and (a future) assess_live: applies any hand-authored gates
    from `raw["gates"]` PLUS a years-gate derived in code from each mandatory requirement's own
    text (Section 2, taxonomy v2 -- classify_gate/evaluate_years_gate, never a number asserted
    from the model's prose), then Section G2.1's fact-ID verification (any "supported"
    requirement with zero valid, approved fact-ID citations is demoted to "undocumented" in
    code, before scoring), then scores via app.pipeline.scoring against the given policy."""
    approved_fact_ids = set(facts_by_id.keys())
    demotions: list[str] = []
    requirements: list[RequirementAssessment] = []
    confidence_by_text: dict[str, str] = {}

    for kind, key in (("must", "mandatory_requirements"), ("preferred", "preferred_requirements")):
        for item in raw.get(key, []):
            # A years-gate requirement is handled entirely as a GateResult below (binary
            # pass/fail, code-derived from approved facts) -- excluded from the graded
            # requirements list so it's never ALSO counted as "undocumented" evidence against
            # the undocumented-mandatory-ratio cap. A real bug caught 2026-09-12: without this
            # exclusion, a single years-gate item on a short requirements list could push the
            # ratio over the cap on its own, blocking an otherwise-eligible candidate for a
            # reason unrelated to any real missing evidence.
            if years_gate_module.classify_gate(item["requirement"]) is not None:
                continue
            state = item.get("status", "undocumented")
            fact_ids = _fact_ids_in_evidence(item.get("evidence"))
            if state == "supported":
                valid_ids = [fid for fid in fact_ids if fid in approved_fact_ids]
                if not valid_ids:
                    demotions.append(
                        f"{job.title} @ {job.employer}: requirement {item['requirement']!r} marked supported "
                        f"with no valid approved fact ID -- demoted to undocumented"
                    )
                    state = "undocumented"
                    fact_ids = []
                else:
                    fact_ids = valid_ids
                    confidence_by_text[item["requirement"]] = item.get("confidence") or "direct"
            requirements.append(RequirementAssessment(text=item["requirement"], kind=kind, state=state, fact_ids=fact_ids))

    # Release 1 / S1.6: deterministic clearance/citizenship reads of the posting become
    # undocumented mandatory requirements (hence questions for the user), never a silent
    # reject and never an assumed pass -- skipped when the model already listed an
    # equivalent must.
    must_texts_lower = [r.text.lower() for r in requirements if r.kind == "must"]
    _derive = getattr(eligibility_gates, "derive_requirements", None)
    for derived in (_derive(job.description_text, facts_by_id) if _derive else []) or []:
        marker = "clearance" if derived.get("source") == "clearance" else "citizen"
        if any(marker in t for t in must_texts_lower):
            continue
        requirements.append(RequirementAssessment(text=derived["requirement"], kind="must", state=derived.get("status", "undocumented"), fact_ids=[]))
        must_texts_lower.append(derived["requirement"].lower())

    gates = [GateResult(**g) for g in raw.get("gates", [])]
    candidate_years = years_gate_module.compute_candidate_years(list(facts_by_id.values()))
    job_family = title_matching.matched_family(title_matching.normalize_title(job.title))
    any_band_unclear = False
    for item in raw.get("mandatory_requirements", []):
        derived_gate = years_gate_module.classify_gate(item["requirement"])
        if derived_gate is None:
            continue
        result = years_gate_module.evaluate_years_gate(derived_gate, candidate_years, family=job_family)
        any_band_unclear = any_band_unclear or bool(result.get("band_unclear"))
        gates.append(GateResult(
            name=item["requirement"],
            passed=result["passed"],
            evidence=f"{result['reason']} -- evidence={result['evidence']}, fact_ids={result['fact_ids']}",
        ))

    score, status, arithmetic = scoring_module.score_assessment(gates, requirements, scoring_policy, confidence_by_text)
    # Policy v2: a years-gate landing on the band_unclear special
    # case clears the hard gate above (so it isn't silently short-circuited to ineligible) but
    # must never surface as a plain "eligible" on that gate's say-so alone -- override here,
    # AFTER scoring, only when the gate result would otherwise have been reported eligible.
    # Any OTHER reason for ineligible/needs_input is left exactly as scored -- this override
    # only ever pulls a result back from "eligible," never re-decides a genuine reject.
    if any_band_unclear and status == scoring_module.STATUS_ELIGIBLE:
        status = scoring_module.STATUS_BAND_UNCLEAR
        arithmetic = f"{arithmetic} -- overridden from eligible to band_unclear (years-gate policy v2, flagged not auto-eligible)"

    assessment = Assessment(
        **job.__dict__,
        scoring_policy_version=scoring_policy_version,
        taxonomy_hash=taxonomy_hash,
        facts_hash=facts_hash,
        gates=gates,
        requirements=requirements,
        score=score,
        status=status,
        arithmetic=arithmetic,
        usage=usage,
    )
    return assessment, demotions


def assess_live(
    conn: sqlite3.Connection,
    fetched_jobs: list[FetchedJob],
    profile: ExperienceProfile,
    facts_by_id: dict,
    scoring_policy: dict,
    scoring_policy_version: str,
    taxonomy_hash: str,
    facts_hash: str,
    cache_conn: sqlite3.Connection,
    confirmed_gaps_hash: str = "",
    max_assessments: int = 2,
    report: Optional[dict] = None,
) -> tuple[list[Assessment], list[str], list[dict], list[dict]]:
    """Live assess() (Section B1, 2026-09-12): mirrors assess_from_mock's shape and gating
    exactly (same cache-first lookup, same code-side years-gate/fact-ID-verification/scoring
    in _build_assessment) but calls the real combined extraction+assessment prompt
    (app.workers.fit.llm_extract_and_assess_fit -- the SAME production call site
    app/workers/fit.py already uses, not a second model-calling path) instead of reading a
    canned mock file.

    `conn` is the ledger connection `llm_extract_and_assess_fit` logs the call to (per-call
    usage recorded in `headless_calls`, never data/agent.db for this pipeline -- callers pass
    a dedicated db, e.g. data/pipeline/ledger.db). `max_assessments` bounds the number of
    ACTUAL live calls made in one run (a cache hit doesn't count against it, per Section B0.5's
    whole point: a second run over the same inputs is free).

    Section D: the cache key now folds in the real prompt_hash (the exact combined-assessment
    prompt text llm_extract_and_assess_fit sends, via fit.COMBINED_ASSESSMENT_PROMPT_HASH) and
    routing_hash (policy/model_routing.v1.yaml's content hash, via router.routing_policy_hash)
    -- the two fields B0.5 reserved space for but left empty until this phase. Editing either
    the prompt or the routing policy now correctly invalidates exactly the cached assessments
    it should, never everything and never nothing.

    A call that raises HeadlessCallFailed (a real timeout, confirmed live 2026-09-12 against
    "builderco | Forward Deployed Builder" -- the CLI took >120s) is caught, classified via
    app.pipeline.failures.classify_headless_failure, and recorded in the returned
    `call_failures` list rather than crashing the whole run -- per this project's own "never
    retry automatically" rule (app.tools.claude_headless.call_headless's docstring), the
    failed candidate is simply skipped, not retried.

    Real gap caught 2026-09-12 (post-Phase-F verification pass): a listing can reach
    screen_decision "pass" (title + domain both confirmed) while its `eligibility.status`
    is STILL "unresolved" (e.g. workplace_type "remote_unclear" -- a bare "Remote" string
    with no explicit scope, never assumed nationwide) -- "pass" only ever meant the domain
    check resolved, never that eligibility did too, but this function was spending a real
    model call on such a listing anyway. Now skipped and reported in
    `skipped_unresolved_eligibility`, never silently dropped and never silently assessed.

    Router extension (2026-09-13): the cache key also carries `provider_hash` -- the
    EFFECTIVE provider+model for this purpose (app.pipeline.router.provider_hash_for), so an
    assessment cached from one backend is never reused for another. Before the first call,
    app.pipeline.provider_demotions.should_escalate is consulted for the routed provider: a
    demotion rate above 0.15 over its last window (>= 5 records) routes THIS run's calls to
    the strong tier via `tier_override`, and the event is logged. Every live assessment
    appends one {provider, model, supported_claims, demoted} record. `report`, when a dict is
    passed, receives `route`, `provider_escalation` (or None) and `provider_demotion_rates`
    for the caller's summary."""
    from app.pipeline import provider_demotions, router
    from app.pipeline.failures import classify_headless_failure
    from app.tools.claude_headless import HeadlessCallFailed
    from app.workers import fit

    purpose = "combined_extraction_and_fit_assessment"
    prompt_hash = fit.COMBINED_ASSESSMENT_PROMPT_HASH
    routing_hash = router.routing_policy_hash()

    policy_route = router.resolve_route(purpose)
    escalation = provider_demotions.should_escalate(policy_route.provider) if policy_route.tier != router.STRONG_TIER else None
    tier_override = router.STRONG_TIER if escalation else None
    route = router.resolve_route(purpose, tier_override=tier_override)
    provider_hash = route.provider_hash
    if escalation:
        provider_demotions.record_escalation(policy_route.provider, policy_route.model, purpose, escalation["rate"], escalation["n"])
    if report is not None:
        report["route"] = {"provider": route.provider, "model": route.model, "tier": route.tier}
        report["provider_escalation"] = (
            {**escalation, "from": {"provider": policy_route.provider, "model": policy_route.model, "tier": policy_route.tier},
             "to": {"provider": route.provider, "model": route.model, "tier": route.tier}}
            if escalation else None
        )

    assessments: list[Assessment] = []
    demotions: list[str] = []
    call_failures: list[dict] = []
    skipped_unresolved_eligibility: list[dict] = []
    live_calls_made = 0

    for job in fetched_jobs:
        if job.screen_decision != "pass":
            continue
        if job.eligibility.status != "eligible":
            skipped_unresolved_eligibility.append({
                "employer": job.employer, "title": job.title,
                "eligibility_status": job.eligibility.status,
                "workplace_type": job.workplace_type,
            })
            continue
        if live_calls_made >= max_assessments:
            break

        cache_key = cache_module.compute_cache_key(
            job.content_hash, facts_hash, confirmed_gaps_hash, taxonomy_hash, scoring_policy_version,
            prompt_hash=prompt_hash, routing_hash=routing_hash, provider_hash=provider_hash,
        )
        cached = cache_module.get_cached_assessment(cache_conn, cache_key)
        if cached is not None:
            assessments.append(_assessment_from_dict(cached))
            continue

        listing_row = {
            "title": job.title,
            "employer": job.employer,
            "arrangement": job.listing_metadata.get("arrangement"),
            "location": job.location_raw,
        }
        before_row = conn.execute(
            "SELECT id FROM headless_calls ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        # The kwarg is only added when escalating so the many tests that stub this function
        # with a fixed positional signature keep working unchanged.
        override_kwargs = {"tier_override": tier_override} if tier_override else {}
        try:
            raw = fit.llm_extract_and_assess_fit(
                conn, profile, listing_row, job.description_text, facts=list(facts_by_id.values()), **override_kwargs
            )
        except HeadlessCallFailed as exc:
            live_calls_made += 1
            call_failures.append({
                "employer": job.employer, "title": job.title,
                "failure_class": classify_headless_failure(exc).value, "error": str(exc),
            })
            continue
        live_calls_made += 1
        raw = _apply_confirmed_gaps(conn, raw)
        usage_row = conn.execute(
            "SELECT input_tokens, cache_creation_input_tokens, cache_read_input_tokens, output_tokens "
            "FROM headless_calls WHERE id != COALESCE(?, '') ORDER BY started_at DESC LIMIT 1",
            (before_row["id"] if before_row else None,),
        ).fetchone()
        usage = UsageRecord(
            input=usage_row["input_tokens"] if usage_row else None,
            cache_creation=usage_row["cache_creation_input_tokens"] if usage_row else None,
            cache_read=usage_row["cache_read_input_tokens"] if usage_row else None,
            output=usage_row["output_tokens"] if usage_row else None,
        )

        assessment, job_demotions = _build_assessment(
            job, raw, facts_by_id, scoring_policy, scoring_policy_version, taxonomy_hash, facts_hash,
            usage=usage,
        )
        demotions.extend(job_demotions)
        assessments.append(assessment)
        provider_demotions.record(
            route.provider, route.model, purpose,
            supported_claims=_count_supported_claims(raw), demoted=len(job_demotions),
        )

        import dataclasses
        cache_module.save_assessment(
            cache_conn, cache_key, dataclasses.asdict(assessment), job.content_hash, facts_hash,
            confirmed_gaps_hash, taxonomy_hash, scoring_policy_version,
            prompt_hash=prompt_hash, routing_hash=routing_hash, provider_hash=provider_hash,
        )

    if report is not None:
        report["provider_demotion_rates"] = provider_demotions.rates_by_provider()
    return assessments, demotions, call_failures, skipped_unresolved_eligibility


# ---------------------------------------------------------------------------
# Draft
# ---------------------------------------------------------------------------

OPEN_STATUS_OPEN = "open"
OPEN_STATUS_CLOSED = "closed"
OPEN_STATUS_UNKNOWN = "unknown"

# The exact real incident this rule traces to (end-to-end-build-instruction v2, section 0.3):
# A closed Greenhouse posting, confirmed live 2026-09-11/12, 302-redirected to the board
# INDEX with this marker in the target URL -- a page that itself returns HTTP 200 with no
# closure-marker text at all, so a body-text scan (app.workers.verification.verify_listing's
# own, older, different-purpose check) would have missed it entirely.
_ERROR_REDIRECT_MARKER = "error=true"


def reverify_open_status(url: str) -> OpenEvidence:
    """Section C4: a LIVE, UNCACHED re-check immediately before
    draft() commits to a posting. Section 0.3's own evidence rule: "Open-status evidence =
    live uncached request with http_status/final_url/redirect_chain/fetched_at; non-200 final
    or ?error=true redirect = closed." Deliberately narrower than verification.verify_listing
    (a different, older check for a different consumer, matching page body text against known
    closure phrases) -- this one is purely status code + redirect chain. Never raises -- a
    network failure is OPEN_STATUS_UNKNOWN, never asserted open OR closed either way.

    Section F (2026-09-12): migrated onto harness_core.evidence.check_open_status -- this
    function is now a thin wrapper mapping that generic result onto this project's own
    OpenEvidence shape (which additionally carries `form_present`/`close_date`, fields
    harness-core has no reason to know about)."""
    from harness_core.evidence import check_open_status

    generic = check_open_status(url, error_redirect_markers=(_ERROR_REDIRECT_MARKER,), timeout=15)
    return OpenEvidence(
        form_present=(generic.status == OPEN_STATUS_OPEN),
        checked_at=generic.checked_at,
        http_status=generic.http_status,
        final_url=generic.final_url,
        redirect_chain=generic.redirect_chain,
        open_status=generic.status,
    )


_NON_BULLET_FACT_TYPES = {"credential", "user_statement"}


def _is_bullet_fact(fact: Optional[dict]) -> bool:
    """Missing fact_type (a stored package's provenance-only facts) stays eligible."""
    if not fact:
        return False
    if fact.get("fact_type") in _NON_BULLET_FACT_TYPES:
        return False
    tags = fact.get("tags")
    if tags is None and fact.get("tags_json"):
        try:
            tags = json.loads(fact["tags_json"])
        except (TypeError, ValueError):
            tags = []
    return "skills" not in (tags or [])


def draft(
    conn: sqlite3.Connection,
    assessment: Assessment,
    facts_by_id: dict,
    open_status_checker: Optional[Callable[[str], OpenEvidence]] = None,
) -> DraftPackage:
    """Runs only for one eligible assessment with score >= the policy's eligible threshold
    and zero unresolved must-items (callers decide which assessment qualifies -- this
    function drafts whichever single Assessment it's given). Reuses
    app.workers.tailoring.TailoredResume + app.tools.fabrication_lint.lint_tailored_resume
    exactly as the existing application path does -- no separate lint logic. Both a
    fabrication-lint failure AND a closed open-status re-verification (Section C4) block the
    package the same way: resume_path/answers stay populated for inspection, but lint_result
    carries every failure reason and the caller must not treat this as approved.

    `open_status_checker` defaults to the real, live `reverify_open_status` -- an --offline
    caller (scripts/run_pipeline.py's run_offline, and every offline test) MUST pass an
    explicit stub here instead, to keep --offline's "zero network" guarantee visible at the
    call site rather than hidden inside this function."""
    checker = open_status_checker or reverify_open_status
    open_evidence = checker(assessment.canonical_url)

    bullets = []
    seen_fact_ids: set[str] = set()
    for req in assessment.requirements:
        if req.state != "supported" or not req.fact_ids:
            continue
        # The first cited fact that is experience. A degree, a skills list, or the user's own
        # self-description can support a requirement but is never an experience bullet (it
        # rendered as one, e.g. "B.S., ..." and "Customer-first outlook ...", and failed the cheat
        # sheet, 2026-10-29); those already live in the base resume's own sections.
        # Facts the user chose to omit for this posting (`jobs omit`) are skipped the same way.
        from app.pipeline import translations
        fact_id = next((f for f in req.fact_ids if _is_bullet_fact(facts_by_id.get(f))
                        and not translations.is_omitted(f, assessment.canonical_url)), None)
        if fact_id is None:
            continue
        if fact_id in seen_fact_ids:
            continue  # multiple requirements can cite the same fact -- one bullet per fact, not per requirement
        fact = facts_by_id.get(fact_id)
        if fact:
            seen_fact_ids.add(fact_id)
            # Cheat sheet (2026-09-14): an APPROVED translation of this fact -- toward this
            # posting, else the default -- replaces the verbatim statement. The lint below
            # still grounds it in the fact, so wording can change but claims cannot.
            from app.pipeline import translations
            text = translations.get_for(fact_id, assessment.canonical_url) or fact["statement"]
            bullets.append(TailoredBullet(text=text, fact_ids=[fact_id]))
    # Quality checklist (user spec 2026-09-13), the one allowed adjustment: bullets whose
    # fact supports a `must` on this posting come before bullets supporting only a
    # `preferred` or nothing. Stable sort -- no content changes, no new bullets.
    from app.pipeline import quality_checklist
    bullets = quality_checklist.order_bullets_must_first(bullets, assessment.requirements)

    tailored = TailoredResume(
        bullets=bullets,
        header_text=f"Candidate profile for {assessment.title} @ {assessment.employer}",
        rendered_text="\n".join(f"- {b.text}" for b in bullets),
    )

    block_reasons = []
    if open_evidence.open_status == OPEN_STATUS_CLOSED:
        block_reasons.append(
            f"open-status re-verification found this posting closed "
            f"(http_status={open_evidence.http_status}, final_url={open_evidence.final_url})"
        )
    try:
        lint_tailored_resume(conn, facts_by_id, tailored)
    except FabricationDetected as exc:
        block_reasons.append(str(exc))
    # The Resume Cheat Sheet: four questions on every bullet,
    # strictly. Any failing bullet blocks the package; the fix is `jobs translate <link>`
    # (a strong-tier rewrite that must pass the same check), never a relaxed rule.
    from app.pipeline import cheat_sheet
    sheet = cheat_sheet.check_bullets(
        [{"bullet": b.text, "fact_id": b.fact_ids[0]} for b in bullets],
        assessment.description_text or "", assessment.requirements, facts_by_id=facts_by_id,
    )
    if sheet["failures"]:
        block_reasons.append(
            f"resume cheat sheet: {sheet['summary']['failed']} of {sheet['summary']['bullets']} bullet(s) fail -- "
            + "; ".join(sheet["failures"][:6]) + (" ..." if len(sheet["failures"]) > 6 else "")
            + " (run `jobs translate <link>` to rewrite them toward this posting)"
        )
    lint_result = "passed" if not block_reasons else "BLOCKED: " + "; ".join(block_reasons)

    unresolved_questions = [
        f"Have you used {req.text}? If so, where/what did you do?"
        for req in assessment.requirements
        if req.kind == "must" and req.state == "undocumented"
    ]
    answers = {"why_interested": f"Drafted from {len(bullets)} approved fact(s); see resume for detail."}
    bullet_provenance = [BulletProvenance(bullet=b.text, fact_id=b.fact_ids[0]) for b in bullets]

    assessment_fields = dict(assessment.__dict__)
    assessment_fields["open_evidence"] = open_evidence
    return DraftPackage(
        **assessment_fields,
        resume_path=None,  # caller (scripts/run_pipeline.py) writes the file and fills this in
        answers=answers,
        unresolved_questions=unresolved_questions,
        bullet_provenance=bullet_provenance,
        lint_result=lint_result,
        cheat_sheet=sheet,
    )
