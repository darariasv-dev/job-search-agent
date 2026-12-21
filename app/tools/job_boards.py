"""Deterministic, code-driven job discovery -- NOT delegated to an LLM's internal web-tool
loop. Built 2026-09-11 after the previous approach (app/tools/web_sourcing.py's
call_headless_web, an opaque `claude -p --tools WebSearch,WebFetch` agentic loop) spent ~10
minutes and 11,316 real output tokens on one call and returned zero usable listings, with no
way to see why.

Two real, live-verified building blocks (checked 2026-09-11, not assumed):
1. Greenhouse (`boards-api.greenhouse.io/v1/boards/<slug>/jobs`) and Lever
   (`api.lever.co/v0/postings/<slug>?mode=json`) publish PUBLIC, unauthenticated JSON APIs for
   exactly this purpose -- reliable, structured, zero Claude cost, zero bot-detection risk
   (these are intentionally public endpoints, not scraped HTML). This is this project's own
   long-stated preference ("public ATS JSON feed... reliable, structured, and preferred over
   scraping HTML" -- docs/security.md) made real in code instead of only requested in a prompt.
2. Discovering WHICH company slugs to poll still needs a real search step -- verified live
   that DuckDuckGo's lightweight HTML search (html.duckduckgo.com) returns real, current ATS
   job links immediately, BUT also verified live that it bot-detects ("anomaly" challenge)
   after only a handful of rapid automated queries. So this module treats search as a SCARCE,
   PACED resource (app/workers/board_sourcing.py caps and delays it) whose only job is to seed
   app/db's `known_company_boards` table ONCE per company -- every future poll of that company
   hits its own JSON API directly, never search again.

RemoteOK and similar aggregators were checked and deliberately NOT used: their own `apply_url`
points back to the aggregator's own site, not the real employer/ATS -- exactly the kind of
non-primary-source link docs/security.md's "Web sourcing constraints" already excludes.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from app.tools import policy_files

REQUEST_TIMEOUT_SECONDS = 15
_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


class SearchBlocked(Exception):
    """The search endpoint returned an anti-bot challenge page rather than results --
    distinct from a genuine zero-result search. Callers must back off, not retry
    immediately."""


@dataclass
class DiscoveredCompany:
    ats_platform: str
    company_slug: str


def search_company_slugs(query: str, ats_platform: str, site_domain: str, max_results: int = 10) -> list[DiscoveredCompany]:
    """One DuckDuckGo HTML search for `site:<site_domain> "<query>"`, extracting real company
    slugs from the returned links. Raises SearchBlocked if the anomaly/bot-challenge page is
    returned instead of results -- confirmed live 2026-09-11 that this happens after only a
    few rapid queries, so callers (app/workers/board_sourcing.py) must cap query count and
    pace with real delays, never loop tightly on this function."""
    resp = httpx.get(
        "https://html.duckduckgo.com/html/",
        params={"q": f'site:{site_domain} "{query}"'},
        headers={"User-Agent": _USER_AGENT},
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    resp.raise_for_status()
    body = resp.text
    if "anomaly.js" in body or "challenge-form" in body:
        raise SearchBlocked(f"DuckDuckGo returned a bot-detection challenge for query {query!r}")

    slugs: list[str] = []
    for match in re.finditer(r'class="result__a"[^>]*href="([^"]+)"', body):
        href = unquote(match.group(1))
        real_url = parse_qs(urlparse(href).query).get("uddg", [href])[0]
        parsed = urlparse(real_url)
        if site_domain not in parsed.netloc:
            continue
        path_parts = [p for p in parsed.path.split("/") if p]
        if not path_parts:
            continue
        slug = path_parts[0]
        if slug not in slugs:
            slugs.append(slug)
        if len(slugs) >= max_results:
            break
    return [DiscoveredCompany(ats_platform=ats_platform, company_slug=s) for s in slugs]


_BROAD_REMOTE_SCOPE_RE = re.compile(r"\b(us|u\.s\.|usa|united states|anywhere|global|worldwide)\b")

US_STATES = {
    "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california", "co": "colorado",
    "ct": "connecticut", "de": "delaware", "dc": "district of columbia", "fl": "florida", "ga": "georgia",
    "hi": "hawaii", "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa", "ks": "kansas",
    "ky": "kentucky", "la": "louisiana", "me": "maine", "md": "maryland", "ma": "massachusetts",
    "mi": "michigan", "mn": "minnesota", "ms": "mississippi", "mo": "missouri", "mt": "montana",
    "ne": "nebraska", "nv": "nevada", "nh": "new hampshire", "nj": "new jersey", "nm": "new mexico",
    "ny": "new york", "nc": "north carolina", "nd": "north dakota", "oh": "ohio", "ok": "oklahoma",
    "or": "oregon", "pa": "pennsylvania", "ri": "rhode island", "sc": "south carolina", "sd": "south dakota",
    "tn": "tennessee", "tx": "texas", "ut": "utah", "vt": "vermont", "va": "virginia", "wa": "washington",
    "wv": "west virginia", "wi": "wisconsin", "wy": "wyoming",
}


def state_eligible(resident_state: str, eligible_locations: list) -> bool:
    """True when the resident's state (code or full name, any case) appears in a remote
    posting's eligible list (codes or names). 2026-10-01: a plain string compare meant a
    "North Carolina" resident never matched a "nc" eligible list, so state-scoped remote
    roles in the user's own state were rejected."""
    resident = (resident_state or "").strip().lower()
    resident_names = {resident, US_STATES.get(resident, resident)}
    resident_names |= {code for code, name in US_STATES.items() if name == resident}
    for loc in eligible_locations or []:
        loc_l = str(loc).strip().lower()
        if loc_l in resident_names or US_STATES.get(loc_l) in resident_names or any(n and n in loc_l for n in resident_names if len(n) > 2):
            return True
    return False


# Work-from-home wording some ATSs use instead of "remote" (live 2026-10-01: Examplehealth "NC,
# Working at Home - North Carolina", "NY - Virtual - E", "Work From Home"). Deliberately NOT
# "home office" -- "Examplefoods Raleigh - Home Office" means a company office.
_WORK_FROM_HOME_RE = re.compile(r"working at home|work(?:ing)? from home|\bhome[- ]based\b|\bvirtual\b|telecommut")
_LEADING_STATE_RE = re.compile(r"^\s*([a-z]{2})\s*[,-]")

# Country-scope gate: explicit, disclosed country
# name markers -- never a guess from a city name alone (a bare "Bengaluru" with no country
# text proves nothing on its own; see detect_non_us_country's structured_country path for how
# Ashby's real address field covers that case instead). Word-boundary matched, so "uk" never
# matches inside another word (e.g. "duke"). Not exhaustive -- covers the countries that
# plausibly appear in a US-facing ATS location string; a country missing from this list is
# never wrongly asserted non-US, only never caught either (a false negative, not a false
# positive -- the safer failure direction for an ineligibility gate).
_NON_US_COUNTRY_MARKERS = (
    "united kingdom", "england", "scotland", "wales", "northern ireland", "uk",
    "india", "canada", "germany", "france", "ireland", "australia", "philippines",
    "poland", "mexico", "brazil", "singapore", "netherlands", "spain", "italy",
    "japan", "china", "south africa", "portugal", "ukraine", "romania", "colombia",
    "argentina", "vietnam", "pakistan", "bangladesh", "indonesia", "egypt", "nigeria",
    "kenya", "israel", "united arab emirates", "uae", "saudi arabia", "sweden",
    "norway", "denmark", "finland", "switzerland", "austria", "belgium",
    "new zealand", "malaysia", "thailand", "south korea", "czech republic",
    "hungary", "greece", "chile", "peru",
    # Broadened 2026-09-12 after building routing-eval fixtures surfaced real gaps (a
    # "example-staffing" posting explicitly titled "...in Tiraspol, Moldova" slipped through the
    # original list). Still not exhaustive (~195 countries exist); the same
    # never-a-false-positive guarantee applies to every addition here.
    "moldova", "serbia", "croatia", "slovenia", "slovakia", "bulgaria", "bosnia",
    "montenegro", "north macedonia", "albania", "kosovo", "lithuania", "latvia",
    "estonia", "belarus", "georgia", "armenia", "azerbaijan", "kazakhstan",
    "uzbekistan", "sri lanka", "nepal", "myanmar", "cambodia", "laos", "mongolia",
    "taiwan", "hong kong", "morocco", "tunisia", "algeria", "ghana", "ethiopia",
    "uganda", "tanzania", "zimbabwe", "zambia", "rwanda", "senegal", "ivory coast",
    "cameroon", "jordan", "lebanon", "kuwait", "qatar", "bahrain", "oman", "iraq",
    "turkey", "cyprus", "iceland", "luxembourg", "malta", "costa rica", "panama",
    "guatemala", "honduras", "el salvador", "nicaragua", "ecuador", "bolivia",
    "paraguay", "uruguay", "venezuela", "dominican republic", "jamaica", "trinidad",
    "fiji", "papua new guinea",
    # A few common local-language self-references seen in real postings (e.g. a German-
    # language title saying "Deutschland" rather than the English "Germany"). Not a general
    # solution to non-English titles/city-only locations with no country word at all (e.g.
    # "Barcelona", "Sofia", "Emilia-Romagna") -- that residual gap is real and accepted, per
    # this gate's own "never a false positive, sometimes a false negative" design.
    "deutschland", "españa", "italia",
    # Deliberately NOT listed: Puerto Rico, Guam, US Virgin Islands, and other US
    # territories -- these are the United States for work-eligibility purposes, and
    # including them here would be a false positive (wrongly rejecting a real US-eligible
    # listing), the one failure direction this gate must never produce.
)
_US_COUNTRY_MARKER_RE = re.compile(r"\b(us|u\.s\.|usa|united states)\b")
_NON_US_COUNTRY_RE = re.compile(r"\b(" + "|".join(re.escape(m) for m in _NON_US_COUNTRY_MARKERS) + r")\b")


# Major non-US cities that job boards name WITHOUT a country (confirmed live 2026-09-28:
# "Berlin Office", "Berlin; London; Munich; Paris; Stockholm; Tallinn",
# Wayve "London"). Only ever applied by detect_non_us_city below, whose rules keep the
# never-a-false-positive guarantee: a US twin town ("Dublin, CA", "Paris, TX") names its
# state, and a mixed list with any unrecognized city ("London; San Francisco") never counts.
_NON_US_CITIES = frozenset({
    "london", "berlin", "munich", "hamburg", "frankfurt", "cologne", "heidelberg", "freiburg",
    "paris", "lyon", "dublin", "amsterdam", "rotterdam", "brussels", "zurich", "geneva",
    "lausanne", "vienna", "stockholm", "copenhagen", "oslo", "helsinki", "tallinn", "riga",
    "vilnius", "warsaw", "krakow", "prague", "budapest", "bucharest", "sofia", "athens",
    "lisbon", "porto", "madrid", "barcelona", "valencia", "milan", "rome", "turin",
    "edinburgh", "manchester", "cambridge uk", "toronto", "vancouver", "montreal", "ottawa",
    "calgary", "waterloo", "bangalore", "bengaluru", "hyderabad", "pune", "mumbai", "chennai",
    "gurgaon", "gurugram", "noida", "new delhi", "delhi", "tokyo", "seoul", "sydney",
    "melbourne", "tel aviv", "dubai", "abu dhabi", "sao paulo", "são paulo", "mexico city",
    "buenos aires", "bogota", "bogotá", "ho chi minh city", "manila", "shanghai", "beijing",
    "shenzhen", "taipei",
    # Whole-segment non-US regions ("Solutions Engineer, EMEA" boards list just "EMEA").
    "emea", "apac", "europe", "latam", "asia", "asia pacific", "middle east",
})
_LOCATION_NOISE_RE = re.compile(r"\b(office|offices|hq|headquarters|hybrid|remote|on-?site|in-?office|area|metro|greater)\b")
_LOCATION_SPLIT_RE = re.compile(r"[;|/,()]| - | or | and ")


def detect_non_us_city(location_text: Optional[str]) -> Optional[str]:
    """The first foreign city when EVERY place named in the location text is a known major
    non-US city (e.g. "Berlin Office", "Berlin; London; Munich"); else None. Callers must
    apply it only when the text names no US state or US marker (stages.names_specific_us_place
    / _US_COUNTRY_MARKER_RE) -- any unrecognized or US place anywhere means None."""
    text = (location_text or "").lower()
    if not text.strip() or _US_COUNTRY_MARKER_RE.search(text):
        return None
    segments = [" ".join(_LOCATION_NOISE_RE.sub(" ", seg).split()) for seg in _LOCATION_SPLIT_RE.split(text)]
    segments = [seg for seg in segments if seg]
    if not segments or not all(seg in _NON_US_CITIES for seg in segments):
        return None
    return segments[0]


def detect_non_us_country(location_text: Optional[str], structured_country: Optional[str] = None) -> Optional[str]:
    """Returns the detected non-US country (as it appeared), or None -- NEVER infers US
    eligibility from the absence of a marker, only ever POSITIVELY flags a non-US country
    when one is explicitly present. `structured_country` (currently only Ashby's real
    `address.postalAddress.addressCountry` field -- structured data, not a free-text
    inference) takes precedence when given. Free-text scanning skips the non-US check
    entirely if a US marker is ALSO present in the same string (e.g. "Remote - US or UK")
    -- a dual-eligible listing must never be rejected just because it also lists another
    country."""
    if structured_country:
        normalized = structured_country.strip().lower()
        if normalized not in ("united states", "us", "usa", "u.s.", "u.s.a."):
            return structured_country
        return None
    text = (location_text or "").lower()
    if _US_COUNTRY_MARKER_RE.search(text):
        return None
    match = _NON_US_COUNTRY_RE.search(text)
    return match.group(0) if match else None


def _infer_arrangement(location_text: str) -> tuple[str, list[str]]:
    """Heuristic, disclosed as such: neither Greenhouse's nor Lever's base public API reliably
    publishes a remote/hybrid/on-site enum, only free-text location strings.

    Corrected 2026-09-12 (first pilot's second correction pass): this function previously
    inferred "hybrid" from a bare target-metro city name, and inferred unrestricted
    nationwide remote eligibility whenever the word "remote" appeared with no explicit
    scope -- both are exactly the "invent eligibility" failure mode the user's own standing
    instruction forbids. Neither guess is made anymore:

    - "remote" + an explicit state code ("Remote - NC") -> ("remote", [state]).
    - "remote" + explicit broad scope text ("Remote, US" / "Remote - Anywhere" /
      "Remote - Global") -> ("remote", ["any"]).
    - "remote" with NO explicit scope at all -> ("remote_unclear", []) -- never assumed
      nationwide; app/workers/sourcing.deterministic_filter keeps this as a candidate
      needing clarification rather than silently accepting or excluding it.
    - A target-metro city name with no "remote" mention -> ("hybrid_unclear", []) -- a city
      name alone proves nothing about on-site vs. hybrid; also routed to clarification, not
      auto-accepted as hybrid.
    - Anything else -> "on-site" (deterministic_filter's existing, deliberate default:
      on-site is never auto-authorized).
    """
    text = (location_text or "").lower()
    work_from_home = bool(_WORK_FROM_HOME_RE.search(text))
    if "remote" in text or work_from_home:
        # Broad-scope check first: "Remote - US" would otherwise match the two-letter state
        # pattern below as if "us" were a state abbreviation. A "...Area (US)" home-based
        # posting is scoped to that area, never read as nationwide.
        if _BROAD_REMOTE_SCOPE_RE.search(text) and " area" not in text:
            return "remote", ["any"]
        state_match = re.search(r"remote\s*[-,]\s*([a-z]{2})\b", text)
        if state_match and state_match.group(1) != "us":
            return "remote", [state_match.group(1)]
        lead = _LEADING_STATE_RE.match(text)
        if work_from_home and lead and lead.group(1) in US_STATES:
            return "remote", [lead.group(1)]
        return "remote_unclear", []
    if any(metro in text for metro in policy_files.load_target_metros()):
        return "hybrid_unclear", []
    return "on-site", []


def greenhouse_jobs_to_listings(jobs: list[dict], company_slug: str) -> list[dict]:
    """The raw-JSON -> listing-dict transform, split out of fetch_greenhouse_board (2026-09-12
    pipeline harness build) so an offline caller with a recorded `board.json` fixture (same
    shape as this endpoint's real response) gets byte-identical results to a live fetch --
    one transform, two data sources, never two parallel implementations."""
    listings = []
    for job in jobs:
        location_text = (job.get("location") or {}).get("name", "")
        arrangement, eligible = _infer_arrangement(location_text)
        # Greenhouse's own `updated_at` (ISO 8601) is the closest available proxy for
        # freshness on this endpoint -- it has no separate "first posted" field, and
        # `updated_at` only moves forward when the req is actually touched, so a long-idle
        # listing's age is still visible to verification.classify_freshness. Missing/malformed
        # -> None, never guessed (verification.py already treats an unknown age as "unknown,"
        # never "stale").
        posted_at = job.get("updated_at")
        listings.append({
            "employer": job.get("company_name") or company_slug,
            "title": job.get("title"),
            "application_link": job.get("absolute_url"),
            "requisition_id": str(job.get("requisition_id") or job.get("id") or ""),
            "location": location_text,
            "arrangement": arrangement,
            "remote_eligible_locations": eligible,
            "posted_at": posted_at,
            "source_note": f"Greenhouse public board API: boards-api.greenhouse.io/v1/boards/{company_slug}/jobs",
        })
    return listings


def fetch_greenhouse_board(company_slug: str) -> list[dict]:
    """GET boards-api.greenhouse.io/v1/boards/<slug>/jobs -- public, unauthenticated, no
    scraping. Returns raw listing dicts in the shape app/workers/sourcing.py's
    deterministic_filter already expects. Never raises for a company with zero postings or a
    slug that doesn't exist (Greenhouse 404s cleanly) -- returns [].

    NOTE (Section A1, 2026-09-12): this collapses "zero real postings" and "the request
    itself failed" into the same `[]` -- ambiguous for anything that needs to tell a
    genuinely empty board apart from an unreachable/invalid one (a preflight table, a
    per-board status report). Kept as-is for existing callers that only ever wanted the
    listing list; new callers needing the distinction should use
    fetch_greenhouse_board_status below instead of guessing from an empty list."""
    result = fetch_greenhouse_board_status(company_slug)
    return result.listings


@dataclass
class BoardFetchResult:
    status: str  # "ok" | "empty" | "unavailable" | "invalid_response"
    http_status: Optional[int]
    listings: list[dict]


def fetch_greenhouse_board_status(company_slug: str) -> BoardFetchResult:
    """Same request as fetch_greenhouse_board, but distinguishes a genuinely empty board
    (`http_status=200`, zero jobs -- status "empty") from a request that never reached
    Greenhouse (status "unavailable") from a 200 response whose body wasn't parseable JSON or
    had no `jobs` key (status "invalid_response") -- the exact ambiguity A1 found: a closed/
    withdrawn job's detail endpoint 404s with `{"status":404,"error":"Job not found"}`, and a
    board-level failure must never be silently reported the same way as "this employer simply
    isn't hiring right now."""
    try:
        resp = httpx.get(
            f"https://boards-api.greenhouse.io/v1/boards/{company_slug}/jobs",
            headers={"User-Agent": _USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except httpx.RequestError:
        return BoardFetchResult(status="unavailable", http_status=None, listings=[])
    if resp.status_code != 200:
        return BoardFetchResult(status="unavailable", http_status=resp.status_code, listings=[])
    try:
        body = resp.json()
        jobs = body["jobs"]
    except (ValueError, KeyError, TypeError):
        return BoardFetchResult(status="invalid_response", http_status=resp.status_code, listings=[])
    listings = greenhouse_jobs_to_listings(jobs, company_slug)
    return BoardFetchResult(status="ok" if listings else "empty", http_status=resp.status_code, listings=listings)


_GREENHOUSE_TYPE_MAP = {
    "input_text": "text",
    "input_file": "file",
    "textarea": "text",
    "multi_value_single_select": "select",
    "multi_value_multi_select": "select",
    "yes_no": "radio",
}


def parse_greenhouse_job_url(application_link: str) -> Optional[tuple[str, str]]:
    """Extracts (company_slug, job_id) from a Greenhouse job URL -- works for both the current
    `job-boards.greenhouse.io/<slug>/jobs/<id>` and the older `boards.greenhouse.io/<slug>/jobs/<id>`
    shape. Returns None if the URL doesn't match either pattern."""
    match = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", application_link or "")
    if not match:
        return None
    return match.group(1), match.group(2)


_GH_JID_RE = re.compile(r"[?&]gh_jid=(\d+)")


def greenhouse_job_ref(application_link: str, board_token: Optional[str] = None) -> Optional[tuple[str, str]]:
    """(company_slug, job_id) for a Greenhouse job, including one whose public link is the
    employer's OWN careers page carrying `?gh_jid=<id>` (confirmed live 2026-09-28: Cloudworks,
    Examplesync, Example Imaging) -- that link has no Greenhouse slug in it, so the board token the
    listing came from must be supplied. None if neither shape applies."""
    parsed = parse_greenhouse_job_url(application_link)
    if parsed:
        return parsed
    m = _GH_JID_RE.search(application_link or "")
    if m and board_token:
        return board_token, m.group(1)
    return None


def fetch_greenhouse_job_questions(company_slug: str, job_id: str) -> Optional[list[dict]]:
    """GET boards-api.greenhouse.io/v1/boards/<slug>/jobs/<id>?questions=true -- Greenhouse's
    OWN public API for the exact fields their embeddable application form renders. This is the
    reason a Playwright visit to the CAPTCHA-protected job-boards.greenhouse.io HTML page is
    unnecessary for Greenhouse listings: the form's full field/question structure (label,
    required, field type) is already public JSON, intentionally exposed by Greenhouse for
    embedding their own forms elsewhere. Confirmed live 2026-09-11. Returns None (not []) on
    any failure, distinct from a genuine zero-question job, so callers know to fall back to
    browser-based inspection rather than reporting a blank form."""
    try:
        resp = httpx.get(
            f"https://boards-api.greenhouse.io/v1/boards/{company_slug}/jobs/{job_id}",
            params={"questions": "true"},
            headers={"User-Agent": _USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except httpx.RequestError:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None

    questions = data.get("questions")
    if questions is None:
        return None

    fields = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        inner_fields = q.get("fields") or [{}]
        raw_type = (inner_fields[0] or {}).get("type", "text")
        field_name = (inner_fields[0] or {}).get("name") or (q.get("label") or "").lower().replace(" ", "_")
        fields.append({
            "name": field_name,
            "label": q.get("label"),
            "field_type": _GREENHOUSE_TYPE_MAP.get(raw_type, "text"),
            "required": bool(q.get("required")),
        })

    # demographic_questions (EEO/gender/ethnicity/veteran/disability data) has a DIFFERENT
    # shape entirely -- a dict wrapping its own `questions` list, each with `type` directly
    # on the question (not nested under `fields[0]`) and `answer_options` instead of `values`.
    # Confirmed live 2026-09-11 -- a flat "questions + demographic_questions" concatenation
    # (an earlier version of this function) crashed on this, since demographic_questions is a
    # dict, not a list. These are exactly the fields app/workers/form_filler.py's
    # needs_user_only classification exists to protect -- extracted here ONLY as labels for
    # requirement_discovery's pattern-recognition purposes, never a value.
    demographic = data.get("demographic_questions")
    demographic_questions = (demographic or {}).get("questions") if isinstance(demographic, dict) else None
    for q in demographic_questions or []:
        if not isinstance(q, dict):
            continue
        raw_type = q.get("type", "text")
        field_name = f"demographic_{q.get('id')}" if q.get("id") else (q.get("label") or "").lower().replace(" ", "_")
        fields.append({
            "name": field_name,
            "label": q.get("label"),
            "field_type": _GREENHOUSE_TYPE_MAP.get(raw_type, "text"),
            "required": bool(q.get("required")),
        })
    return fields


def fetch_greenhouse_job_raw(company_slug: str, job_id: str) -> Optional[dict]:
    """GET boards-api.greenhouse.io/v1/boards/<slug>/jobs/<id> (no `questions=true`) -- the
    full raw job-detail response (title/location/absolute_url/company_name/updated_at/content/
    etc.), split out (2026-09-12, Section A5) so app.workers.board_sourcing.manual_add_listing
    can feed it straight into greenhouse_jobs_to_listings -- one listing, from one real job
    URL, through the exact same transform/ingest path every other Greenhouse listing uses,
    rather than a bespoke one-off dict (the gap that let Brokerly enter the first pilot's report
    via prose, outside every check). Returns None on any failure."""
    try:
        resp = httpx.get(
            f"https://boards-api.greenhouse.io/v1/boards/{company_slug}/jobs/{job_id}",
            headers={"User-Agent": _USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except httpx.RequestError:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def fetch_greenhouse_job_description(company_slug: str, job_id: str) -> Optional[str]:
    """GET boards-api.greenhouse.io/v1/boards/<slug>/jobs/<id> (no `questions=true`) --
    Greenhouse's own public per-job endpoint also returns `content`, the full HTML job
    description, on the same public API `fetch_greenhouse_board`'s list endpoint doesn't
    include (that endpoint only returns title/location/url, not the description). This is
    what "retrieve the complete job description before calculating fit" actually requires for
    a Greenhouse listing -- confirmed live 2026-09-11 (a real job's `content` field, ~7.5KB of
    HTML). Returns None (not "") on any failure, distinct from a genuine empty description."""
    data = fetch_greenhouse_job_raw(company_slug, job_id)
    if data is None:
        return None
    content = data.get("content")
    return content if isinstance(content, str) and content else None


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_ENTITY_MAP = {
    "&amp;": "&", "&nbsp;": " ", "&lt;": "<", "&gt;": ">", "&#39;": "'", "&rsquo;": "'", "&quot;": '"',
    "&mdash;": "—", "&ndash;": "–", "&lsquo;": "'", "&ldquo;": '"', "&rdquo;": '"',
}


def strip_html(html_text: Optional[str]) -> str:
    """Ordinary-code HTML cleanup (Section 7, 2026-09-12: run before any model call, never
    inside one) -- a downstream extraction/assessment prompt reads plain text instead of
    Greenhouse's raw markup, which is smaller and has no tags to misinterpret as content."""
    if not html_text:
        return ""
    text = html_text
    for entity, replacement in _HTML_ENTITY_MAP.items():
        text = text.replace(entity, replacement)
    text = re.sub(r"</(p|div|li|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = _HTML_TAG_RE.sub("", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_SALARY_RANGE_RE = re.compile(
    r"\$\s?(\d{2,3}(?:,\d{3})?(?:[kK])?)\s*(?:-|to|–|—)\s*\$?\s?(\d{2,3}(?:,\d{3})?(?:[kK])?)"
)


def _parse_salary_token(token: str) -> Optional[int]:
    token = token.replace(",", "").strip()
    if token[-1:] in ("k", "K"):
        try:
            return int(float(token[:-1]) * 1000)
        except ValueError:
            return None
    try:
        return int(token)
    except ValueError:
        return None


def extract_salary_range(description_text: Optional[str]) -> tuple[Optional[int], Optional[int]]:
    """Deterministic extraction for an EXPLICITLY formatted "$X - $Y" (or "$X to $Y", "$XK-$YK")
    salary range only (Section 7, 2026-09-12: "salary extraction when explicitly formatted" is
    ordinary code, never a model call). Returns (None, None) for anything less explicit --
    a single figure, a non-dollar currency, "competitive salary" prose -- those stay
    unverified rather than guessed, same as before this function existed."""
    if not description_text:
        return None, None
    match = _SALARY_RANGE_RE.search(description_text)
    if not match:
        return None, None
    low = _parse_salary_token(match.group(1))
    high = _parse_salary_token(match.group(2))
    if low is None or high is None or low > high:
        return None, None
    if low < 20000 or high > 2_000_000:
        return None, None  # implausible as an annual salary range -- don't guess
    return low, high


def lever_postings_to_listings(postings: list[dict], company_slug: str) -> list[dict]:
    """The raw-JSON -> listing-dict transform, split out of fetch_lever_board (2026-09-12,
    same pattern as greenhouse_jobs_to_listings) so an offline fixture and a live fetch share
    one transform."""
    listings = []
    for posting in postings:
        categories = posting.get("categories") or {}
        location_text = categories.get("location") or ""
        workplace_type = (posting.get("workplaceType") or "").lower()
        if workplace_type in ("remote", "hybrid", "onsite", "on-site"):
            arrangement = "on-site" if workplace_type == "onsite" else workplace_type
            eligible: list[str] = []
        else:
            arrangement, eligible = _infer_arrangement(location_text)
        # Lever's list endpoint (unlike Greenhouse's) already includes a plain-text
        # description in the same response -- free domain-signal material for
        # title_matching.has_domain_signal, no extra per-job fetch needed (Section G1.1,
        # 2026-09-12).
        full_description = posting.get("descriptionPlain") or ""
        listings.append({
            # Lever's posting payload doesn't include a company display name -- the slug is
            # the only identifier available from this endpoint.
            "employer": company_slug,
            "title": posting.get("text"),
            "application_link": posting.get("applyUrl") or posting.get("hostedUrl"),
            "requisition_id": posting.get("id"),
            "location": location_text,
            "arrangement": arrangement,
            "remote_eligible_locations": eligible,
            "posted_at": _lever_created_at_to_iso_date(posting.get("createdAt")),
            "source_note": f"Lever public postings API: api.lever.co/v0/postings/{company_slug}",
            "description_snippet": full_description[:600],
            # Section C parity fix (2026-09-12): stages.fetch_live checks this key (added for
            # Ashby) to skip a second per-job fetch when the list endpoint already returned
            # the full text -- Lever's list endpoint does too, so this was a real gap: without
            # it, a live assess_live call against a Lever posting would have silently gotten
            # an empty description_text (parse_greenhouse_job_url returns None for a
            # jobs.lever.co URL, so fetch_live's Greenhouse-only fallback path never fires).
            "full_description_plain": full_description,
        })
    return listings


# Lever returns every posting WITH its full description; large boards are 6-9+ MB in one
# response, and on a slow link a single >15s stall killed the whole download (confirmed
# live 2026-09-28). Paging (limit/skip -- confirmed live) keeps each request small and lets a
# stalled page be retried on its own. Guards: a page that repeats ids already seen means
# `skip` was ignored -> stop; LEVER_MAX_PAGES bounds the loop; any page that still fails
# after retries fails the whole board (never a partial list reported as complete).
LEVER_PAGE_SIZE = 50
LEVER_MAX_PAGES = 200
LEVER_PAGE_RETRIES = 4
LEVER_RETRY_BACKOFF_SECONDS = 1.0


def _lever_posting_key(posting: dict) -> str:
    return str(posting.get("id") or posting.get("hostedUrl") or posting.get("applyUrl") or json.dumps(posting, sort_keys=True))


def fetch_lever_board_status(company_slug: str) -> BoardFetchResult:
    """Same status-distinguishing wrapper as fetch_greenhouse_board_status (Section A1/B0.4)
    -- "ok"/"empty"/"unavailable"/"invalid_response", never a bare ambiguous []. Paged."""
    postings: list = []
    seen: set = set()
    skip = 0
    http_status: Optional[int] = None
    for _page in range(LEVER_MAX_PAGES):
        resp = None
        for _attempt in range(LEVER_PAGE_RETRIES + 1):
            try:
                resp = httpx.get(
                    f"https://api.lever.co/v0/postings/{company_slug}",
                    params={"mode": "json", "limit": LEVER_PAGE_SIZE, "skip": skip},
                    headers={"User-Agent": _USER_AGENT},
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                break
            except httpx.RequestError:
                resp = None
                time.sleep(LEVER_RETRY_BACKOFF_SECONDS * (_attempt + 1))
        if resp is None:
            return BoardFetchResult(status="unavailable", http_status=None, listings=[])
        http_status = resp.status_code
        if resp.status_code != 200:
            return BoardFetchResult(status="unavailable", http_status=resp.status_code, listings=[])
        try:
            page = resp.json()
        except ValueError:
            return BoardFetchResult(status="invalid_response", http_status=resp.status_code, listings=[])
        if not isinstance(page, list):
            return BoardFetchResult(status="invalid_response", http_status=resp.status_code, listings=[])
        fresh = [p for p in page if _lever_posting_key(p) not in seen]
        if page and not fresh:
            break  # the API ignored `skip` and repeated a page -- stop, don't loop
        for p in fresh:
            seen.add(_lever_posting_key(p))
        postings.extend(fresh)
        if len(page) < LEVER_PAGE_SIZE:
            break
        skip += LEVER_PAGE_SIZE
    listings = lever_postings_to_listings(postings, company_slug)
    return BoardFetchResult(status="ok" if listings else "empty", http_status=http_status, listings=listings)


def fetch_lever_board(company_slug: str) -> list[dict]:
    """GET api.lever.co/v0/postings/<slug>?mode=json -- public, unauthenticated, no scraping.
    Never raises for an unknown slug or empty board -- returns []."""
    return fetch_lever_board_status(company_slug).listings


def ashby_jobs_to_listings(jobs: list[dict], company_slug: str) -> list[dict]:
    """The raw-JSON -> listing-dict transform for Ashby (Section B0.3, 2026-09-12), same
    pattern as greenhouse_jobs_to_listings/lever_postings_to_listings. Confirmed live
    2026-09-12 against a real board (Lawco AI): Ashby's list endpoint already includes a
    STRUCTURED `workplaceType` (Remote/Onsite/Hybrid) and `isRemote` boolean -- trusted
    directly rather than inferred from free-text location the way Greenhouse's bare "Remote"
    string has to be (this project's own remote_unclear caution was about inferring
    NATIONWIDE scope from an unstructured string; Ashby's own platform-level field declaring
    "Remote" is a stronger, structured signal, not a free-text guess). It also includes the
    full plain-text description in the SAME response (`descriptionPlain`) -- no separate
    per-job fetch needed, unlike Greenhouse."""
    listings = []
    for job in jobs:
        location_text = job.get("location") or ""
        workplace_type = (job.get("workplaceType") or "").lower()
        if workplace_type == "remote":
            arrangement, eligible = "remote", ["any"]
        elif workplace_type == "hybrid":
            arrangement, eligible = "hybrid", []
        elif workplace_type == "onsite":
            arrangement, eligible = "on-site", []
        else:
            arrangement, eligible = _infer_arrangement(location_text)
        full_description = job.get("descriptionPlain") or ""
        # Section E-prep (2026-09-12): Ashby's raw job includes a REAL structured country
        # (address.postalAddress.addressCountry) -- confirmed live against Lawco AI's
        # Bengaluru/India posting, where the free-text `location` was just "Bengaluru" with
        # no country word at all, so the country-scope gate (job_boards.detect_non_us_
        # country) would have missed it without this structured field.
        country = ((job.get("address") or {}).get("postalAddress") or {}).get("addressCountry")
        listings.append({
            # Ashby's list endpoint doesn't include a company display name either -- the
            # slug is the only identifier available, same as Lever.
            "employer": company_slug,
            "title": job.get("title"),
            "application_link": job.get("applyUrl") or job.get("jobUrl"),
            "requisition_id": job.get("id"),
            "location": location_text,
            "country": country,
            "arrangement": arrangement,
            "remote_eligible_locations": eligible,
            "posted_at": job.get("publishedAt"),
            "source_note": f"Ashby public posting API: api.ashbyhq.com/posting-api/job-board/{company_slug}",
            "description_snippet": full_description[:600],
            # Section B1: unlike Greenhouse (whose list endpoint has no description at all,
            # requiring a second per-job fetch), Ashby's list call already returns the FULL
            # plain-text description -- no extra request needed. Kept as a separate key (not
            # description_snippet, which stays bounded for the free Phase-A/B title/domain
            # check) so a real live assess_live never has to re-fetch per job.
            "full_description_plain": full_description,
        })
    return listings


def fetch_ashby_board_status(company_slug: str) -> BoardFetchResult:
    """GET api.ashbyhq.com/posting-api/job-board/<slug> -- public, unauthenticated, no auth
    required (confirmed live 2026-09-12). Same status-distinguishing wrapper as
    fetch_greenhouse_board_status/fetch_lever_board_status."""
    try:
        resp = httpx.get(
            f"https://api.ashbyhq.com/posting-api/job-board/{company_slug}",
            headers={"User-Agent": _USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except httpx.RequestError:
        return BoardFetchResult(status="unavailable", http_status=None, listings=[])
    if resp.status_code != 200:
        return BoardFetchResult(status="unavailable", http_status=resp.status_code, listings=[])
    try:
        data = resp.json()
        jobs = data["jobs"]
    except (ValueError, KeyError, TypeError):
        return BoardFetchResult(status="invalid_response", http_status=resp.status_code, listings=[])
    listings = ashby_jobs_to_listings(jobs, company_slug)
    return BoardFetchResult(status="ok" if listings else "empty", http_status=resp.status_code, listings=listings)


def fetch_ashby_board(company_slug: str) -> list[dict]:
    """GET api.ashbyhq.com/posting-api/job-board/<slug> -- public, unauthenticated. Never
    raises for an unknown slug or empty board -- returns []."""
    return fetch_ashby_board_status(company_slug).listings


class InvalidWorkdaySlug(ValueError):
    pass


def _parse_workday_slug(slug: str) -> tuple[str, str, str]:
    """Workday's public `wday/cxs` API needs THREE identifiers per board -- host (the
    tenant's specific `<tenant>.wd<N>.myworkdayjobs.com` subdomain, where N is NOT derivable
    from the tenant name and must never be guessed), tenant, and site (the job-posting site
    name within that tenant, e.g. "Careers" -- also not derivable, varies per employer) --
    unlike Greenhouse/Lever/Ashby's single-slug boards. Rather than changing
    discover_live_multi's (provider, token) shape project-wide for Workday alone, the token
    IS the composite "<host>/<tenant>/<site>" string (e.g.
    "learnco.wd1.myworkdayjobs.com/learnco/Careers") -- confirmed live 2026-09-12
    against exactly this host/tenant/site triple. Raises InvalidWorkdaySlug if the token
    doesn't split into exactly three parts, rather than silently misparsing."""
    parts = workday_search_text(slug)[0].split("/")
    if len(parts) != 3 or not all(parts):
        raise InvalidWorkdaySlug(
            f"expected a Workday slug shaped '<host>/<tenant>/<site>', got {slug!r}"
        )
    host, tenant, site = parts
    return host, tenant, site


def workday_search_text(slug: str) -> tuple[str, str]:
    """(base_slug, search_text). A registry token may end in "?q=<text>" (2026-10-01) so a
    very large Workday tenant (Example Bank: 1,382 "Product Manager" hits among thousands of
    postings) is read through Workday's own search instead of paged in full. "" = no search."""
    base, sep, query = (slug or "").partition("?q=")
    return base, (query.strip() if sep else "")


_WORKDAY_RELATIVE_DAYS_RE = re.compile(r"posted\s+(\d+)\s*(\+)?\s*days?\s+ago", re.IGNORECASE)


def workday_relative_age_days(text: Optional[str]) -> Optional[int]:
    """Workday's list endpoint only ever gives relative text ("Posted 10 Days Ago"), never an
    absolute date -- this returns an approximate age in days without back-computing a
    fabricated calendar date. "30+ Days Ago" means at-least 30; the caller treats the result
    as approximate. Unparseable -> None, never a guess."""
    if not text:
        return None
    lowered = text.strip().lower()
    if lowered in ("posted today", "today"):
        return 0
    if lowered in ("posted yesterday", "yesterday"):
        return 1
    match = _WORKDAY_RELATIVE_DAYS_RE.search(lowered)
    if match:
        days = int(match.group(1))
        # "30+ Days Ago" means MORE than 30 -- one past the stated floor, so a default
        # 30-day search window excludes it instead of admitting a months-old posting.
        if f"{days}+" in lowered:
            return days + 1
        return days
    return None


def workday_jobs_to_listings(job_postings: list[dict], tenant: str, site: str, host: str) -> list[dict]:
    """The raw-JSON -> listing-dict transform for Workday (Section C, 2026-09-12), same
    pattern as greenhouse_jobs_to_listings/lever_postings_to_listings/ashby_jobs_to_listings.
    Confirmed live against a real board (Learnco): the list endpoint's `postedOn` is
    RELATIVE text ("Posted 10 Days Ago"), never an absolute date -- posted_at is left None
    rather than back-computing a fabricated absolute date from relative text; the relative
    text itself is kept under a separate `posted_at_relative` key so it's never silently
    dropped. `externalPath` is relative to the tenant's own job-site base URL, not absolute
    like every other provider's link -- resolved here so every downstream ListingRef still
    carries one real, clickable `application_link`."""
    listings = []
    for job in job_postings:
        location_text = job.get("locationsText") or ""
        arrangement, eligible = _infer_arrangement(location_text)
        external_path = job.get("externalPath") or ""
        application_link = f"https://{host}/en-US/{site}{external_path}" if external_path else ""
        bullet_fields = job.get("bulletFields") or []
        requisition_id = bullet_fields[0] if bullet_fields else None
        listings.append({
            "employer": tenant,
            "title": job.get("title"),
            "application_link": application_link,
            "requisition_id": requisition_id,
            "location": location_text,
            "arrangement": arrangement,
            "remote_eligible_locations": eligible,
            "posted_at": None,
            "posted_at_relative": job.get("postedOn"),
            "age_days_approx": workday_relative_age_days(job.get("postedOn")),
            "source_note": f"Workday public cxs API: {host}/wday/cxs/{tenant}/{site}/jobs",
            "external_path": external_path,
        })
    return listings


# Workday's list endpoint returns at most 20 postings per request; reading only the first page
# silently missed most jobs on every Workday board (FTI Consulting: 20 of ~230). Paged now, up
# to WORKDAY_MAX_POSTINGS per board (2026-10-01).
WORKDAY_PAGE_SIZE = 20
DEFAULT_WORKDAY_MAX_POSTINGS = 500
WORKDAY_PAGE_RETRIES = 2


def workday_max_postings() -> int:
    return int(os.environ.get("AGENT_WORKDAY_MAX_POSTINGS", str(DEFAULT_WORKDAY_MAX_POSTINGS)))


def fetch_workday_board_status(slug: str) -> BoardFetchResult:
    """POST <host>/wday/cxs/<tenant>/<site>/jobs -- public, unauthenticated (confirmed live
    2026-09-12, unlike every other provider here this is a POST with a JSON search body, not
    a GET). `slug` is the composite "<host>/<tenant>/<site>" token (optionally "?q=<search>")
    -- see _parse_workday_slug's docstring for why Workday can't use a single-segment slug the
    way Greenhouse/Lever/Ashby do. Paged; a page that still fails after retries fails the
    whole board (never a partial list reported as complete)."""
    try:
        host, tenant, site = _parse_workday_slug(slug)
    except InvalidWorkdaySlug:
        return BoardFetchResult(status="invalid_response", http_status=None, listings=[])
    search_text = workday_search_text(slug)[1]
    job_postings: list = []
    http_status: Optional[int] = None
    offset = 0
    total: Optional[int] = None
    while offset < workday_max_postings():
        resp = None
        for _attempt in range(WORKDAY_PAGE_RETRIES + 1):
            try:
                resp = httpx.post(
                    f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                    json={"appliedFacets": {}, "limit": WORKDAY_PAGE_SIZE, "offset": offset, "searchText": search_text},
                    headers={"User-Agent": _USER_AGENT},
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                break
            except httpx.RequestError:
                resp = None
        if resp is None:
            return BoardFetchResult(status="unavailable", http_status=None, listings=[])
        http_status = resp.status_code
        if resp.status_code != 200:
            return BoardFetchResult(status="unavailable", http_status=resp.status_code, listings=[])
        try:
            data = resp.json()
            page = data["jobPostings"]
        except (ValueError, KeyError, TypeError):
            return BoardFetchResult(status="invalid_response", http_status=resp.status_code, listings=[])
        if offset == 0 and isinstance(data.get("total"), int):
            total = data["total"]
        job_postings.extend(page)
        offset += WORKDAY_PAGE_SIZE
        if len(page) < WORKDAY_PAGE_SIZE or (total is not None and offset >= total):
            break
    listings = workday_jobs_to_listings(job_postings, tenant, site, host)
    return BoardFetchResult(status="ok" if listings else "empty", http_status=http_status, listings=listings)


def fetch_workday_board(slug: str) -> list[dict]:
    """POST <host>/wday/cxs/<tenant>/<site>/jobs. Never raises for an unknown tenant/site or
    empty board -- returns []."""
    return fetch_workday_board_status(slug).listings


def fetch_workday_job_description(slug: str, external_path: str) -> Optional[str]:
    """GET <host>/wday/cxs/<tenant>/<site>/job<external_path> -- Workday's list endpoint
    (fetch_workday_board) carries no description, same gap as Greenhouse's, so a survivor's
    full description needs this one bounded per-job follow-up call (confirmed live
    2026-09-12: the job description lives at `jobPostingInfo.jobDescription`, HTML markup,
    same as Greenhouse's own per-job body). Returns None (never guesses/fabricates a
    description) on any failure -- unreachable host, non-200, unparseable JSON, or a response
    missing the expected key."""
    try:
        host, tenant, site = _parse_workday_slug(slug)
    except InvalidWorkdaySlug:
        return None
    try:
        resp = httpx.get(
            f"https://{host}/wday/cxs/{tenant}/{site}/job{external_path}",
            headers={"User-Agent": _USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except httpx.RequestError:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
        return data["jobPostingInfo"]["jobDescription"]
    except (ValueError, KeyError, TypeError):
        return None


def _lever_created_at_to_iso_date(created_at_ms) -> Optional[str]:
    """Lever's `createdAt` is epoch milliseconds -- converts to an ISO date string for
    verification.classify_freshness, or None on anything malformed (never raises, never
    guesses)."""
    if created_at_ms is None:
        return None
    try:
        return datetime.fromtimestamp(int(created_at_ms) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
