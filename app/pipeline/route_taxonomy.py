"""Route-taxonomy classifier (Section C, 2026-09-12): given a listing's provider and
source-trust confidence, decides which funnel route an application takes toward submission --
"reuses the already-confirmed-present tailoring.py + submission.py + form_filler.py machinery
... rather than building a parallel one" (end-to-end-build-instruction v2, Phase C). This
module adds no new automation of its own; it only classifies which of the EXISTING routes
applies, so app/workers/form_filler.py and app/workers/submission.py always get an
unambiguous, code-derived answer instead of re-deriving "is this safe to automate against"
ad hoc at fill/submit time.

Funnel states themselves are NOT new -- application_records.status (draft/review/approved/
submitted/withdrawn, app/db/migrations/0001_init.sql) already covers that; this module is
purely the routing decision that determines HOW an application gets from draft to review.
"""
from __future__ import annotations

from typing import Optional

from app.workers import source_trust

ROUTE_PLAYWRIGHT_FORM_FILL = "playwright_form_fill"
ROUTE_MANUAL_ONLY = "manual_only"
ROUTE_UNSUPPORTED_PROVIDER = "unsupported_provider"
ROUTE_REQUIRES_ACCOUNT = "requires_account"

# Providers this project has a real, tested adapter for (app/tools/job_boards.py). A provider
# outside this set (e.g. "manual", or a future adapter not yet built) always routes to
# ROUTE_UNSUPPORTED_PROVIDER regardless of source-trust confidence -- automation support and
# source trust are independent questions, and both must clear before ROUTE_PLAYWRIGHT_FORM_FILL.
SUPPORTED_AUTOMATION_PROVIDERS = frozenset({"greenhouse", "lever", "ashby", "workday"})

# Section C item 3: platforms that structurally REQUIRE creating
# an applicant account before a form can even be filled, distinct from ROUTE_MANUAL_ONLY
# (which is about source trust, not the platform's own funnel design) and distinct from
# ROUTE_UNSUPPORTED_PROVIDER (which is about whether we have an adapter at all). "Workday" is
# the only one of these with a real adapter today (app/tools/job_boards.py's workday_* set),
# so it's the only value this ever actually fires on -- an unrecognized provider still falls
# through to ROUTE_UNSUPPORTED_PROVIDER first (see classify_route's ordering), so listing
# iCIMS/Taleo here doesn't imply either has an adapter; it documents them as the other two
# common account-gated platforms this taxonomy already has a name for, ready the day either
# gets a real adapter -- account creation is itself an approval-gated action
# (CLAUDE.md's create_account_or_accept_terms), never performed by this classifier.
ACCOUNT_REQUIRED_PROVIDERS = frozenset({"workday", "icims", "taleo"})


def classify_route(provider: str, source_confidence: str) -> tuple[str, str]:
    """Returns (route, reason). Never raises -- an unrecognized provider or confidence value
    routes to the most conservative option (ROUTE_UNSUPPORTED_PROVIDER / ROUTE_MANUAL_ONLY),
    never silently defaults to the automated route.

    Order matters: source-trust rejection always wins first (never automate against an
    unverified source, regardless of platform); then adapter support (no adapter means no
    automation path exists at all, so ROUTE_REQUIRES_ACCOUNT never fires for a provider we
    can't even fetch from); then source confidence again for a supported-but-unverified
    source; only THEN does account-gating apply, ahead of the default automated route."""
    if source_confidence == source_trust.SOURCE_REJECTED:
        return ROUTE_MANUAL_ONLY, "source-trust rejected this link -- never automate against an unverified/aggregator source"

    if provider not in SUPPORTED_AUTOMATION_PROVIDERS:
        return ROUTE_UNSUPPORTED_PROVIDER, f"provider {provider!r} has no tested adapter/automation support yet"

    if source_confidence != source_trust.SOURCE_VERIFIED_ATS:
        return (
            ROUTE_MANUAL_ONLY,
            f"source confidence is {source_confidence!r}, not verified_ats -- "
            "form_filler.py's graduated-trust counter never applies to non-verified sources "
            "regardless of provider, so this always stays a supervised/manual route",
        )

    if provider in ACCOUNT_REQUIRED_PROVIDERS:
        return (
            ROUTE_REQUIRES_ACCOUNT,
            f"{provider!r} structurally requires an applicant account before a form can be "
            "filled -- account creation is its own approval-gated action, never performed "
            "unattended; see batch_account_creation_actions for the batched user prompt",
        )

    return ROUTE_PLAYWRIGHT_FORM_FILL, f"verified_ats source on a supported provider ({provider!r}) -- standard Playwright form-fill route"


def classify_route_for_listing(listing: dict) -> tuple[str, str]:
    """Convenience wrapper: derives source_confidence from the listing's own application_link
    via source_trust.classify_source, so a caller holding a raw listing dict (or a
    ListingRef's own fields) doesn't have to call classify_source separately first."""
    confidence, _reason = source_trust.classify_source(listing.get("application_link") or listing.get("canonical_url") or "")
    return classify_route(listing.get("provider") or "", confidence)


# Release 1 (SEE, S1.4): the user-facing route label shown per search row. Distinct from the
# funnel routes above (which decide HOW the existing form_filler/submission machinery may
# act); these say what the USER is walking into when they click the official link.
SEARCH_ROUTE_NATIVE_FORM = "native_form"
SEARCH_ROUTE_REQUIRES_ACCOUNT = "requires_account"
SEARCH_ROUTE_EMAIL = "email"
SEARCH_ROUTE_REDIRECT = "redirect"
SEARCH_ROUTE_LOGIN_WALLED = "login_walled"

_PROVIDER_HOSTS = {
    "greenhouse": ("job-boards.greenhouse.io", "boards.greenhouse.io"),
    "lever": ("jobs.lever.co",),
    "ashby": ("jobs.ashbyhq.com",),
    "workday": (".myworkdayjobs.com",),
}


def _host_of(link: str) -> str:
    from urllib.parse import urlparse

    try:
        return (urlparse(link).hostname or "").lower()
    except ValueError:
        return ""


def _host_matches_provider(provider: str, link: str) -> bool:
    host = _host_of(link)
    if not host:
        return False
    for known in _PROVIDER_HOSTS.get(provider, ()):
        if known.startswith("."):
            if host.endswith(known):
                return True
        elif host == known:
            return True
    return False


def _recon_requires_login(recon_row: Optional[dict]) -> bool:
    if not recon_row:
        return False
    if recon_row.get("requires_account"):
        return True
    return "login" in (recon_row.get("blocked_reason") or "").lower()


def search_route_label(provider: str, application_link: str, recon_row: Optional[dict]) -> str:
    """One of native_form | requires_account | email | redirect | login_walled | "" (unknown).
    Never raises. Order: an email link is an email route regardless of provider; a real recon
    observation of a login wall wins over the provider's default; then the provider's own
    structure; a link whose host isn't the provider's ATS host is a redirect we can't see
    through; anything else is unknown (""), never guessed as a form."""
    link = application_link or ""
    if link.lower().startswith("mailto:"):
        return SEARCH_ROUTE_EMAIL
    provider = (provider or "").lower()
    if provider in _PROVIDER_HOSTS and not _host_matches_provider(provider, link):
        return SEARCH_ROUTE_REDIRECT
    if _recon_requires_login(recon_row):
        return SEARCH_ROUTE_REQUIRES_ACCOUNT if provider == "workday" else SEARCH_ROUTE_LOGIN_WALLED
    if provider == "workday":
        return SEARCH_ROUTE_REQUIRES_ACCOUNT
    if provider in ("greenhouse", "lever", "ashby"):
        return SEARCH_ROUTE_NATIVE_FORM
    return ""


def user_todos(route: str, recon_row: Optional[dict], clearance: str, citizenship: str) -> list[str]:
    """The user's own to-dos for one posting, in a fixed order so rows compare cleanly:
    account, clearance, citizenship, captcha, assessment/declaration. Only what the route or
    a real recon observation or the posting's own text says -- nothing inferred."""
    todos: list[str] = []
    if route in (SEARCH_ROUTE_REQUIRES_ACCOUNT, SEARCH_ROUTE_LOGIN_WALLED) or (recon_row and recon_row.get("requires_account")):
        todos.append("create account")
    if clearance == "must_hold":
        todos.append("clearance: must hold")
    elif clearance == "obtainable":
        todos.append("clearance: obtainable")
    if citizenship == "required":
        todos.append("citizenship required")
    if recon_row and recon_row.get("requires_captcha"):
        todos.append("captcha")
    if recon_row and recon_row.get("has_assessment_or_declaration"):
        todos.append("assessment/declaration")
    return todos


def batch_account_creation_actions(listings: list[dict]) -> list[dict]:
    """Section C item 3: one row per distinct (provider, employer)
    that ROUTE_REQUIRES_ACCOUNT applies to -- NEVER one prompt per listing. An employer with 5
    open Workday postings surfaces as ONE batched action ("create an account with Acme Corp"),
    not five, matching CLAUDE.md's create_account_or_accept_terms approval gate (which this
    function only prepares the batched prompt for -- it never creates an account itself, and
    account creation still requires its own explicit per-instance user approval when acted on).
    Sorted for stable, deterministic output."""
    grouped: dict[tuple[str, str], dict] = {}
    for listing in listings:
        route, reason = classify_route_for_listing(listing)
        if route != ROUTE_REQUIRES_ACCOUNT:
            continue
        provider = listing.get("provider") or ""
        employer = listing.get("employer") or "(unknown employer)"
        key = (provider, employer)
        if key not in grouped:
            grouped[key] = {"provider": provider, "employer": employer, "reason": reason, "listing_titles": []}
        grouped[key]["listing_titles"].append(listing.get("title") or "(untitled)")
    return [grouped[key] for key in sorted(grouped)]
