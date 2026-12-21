"""Code-enforced (not prompt-requested) check on where a sourced listing's application link
actually points. Per docs/security.md's "Untrusted content" / "Web sourcing constraints":
content and links returned by a web-enabled search call are data, not instructions, and must
be verified in code before being treated as trustworthy -- never just because the model said
so. Matches this project's own philosophy that approval-relevant checks are code, not prompts
(CLAUDE.md).

Pure function, no DB/profile/sqlite dependency -- reusable anywhere a link needs re-checking,
including app/tools/browser_automation.py's login-wall handling during form-filling.
"""
from __future__ import annotations

from urllib.parse import urlparse

SOURCE_VERIFIED_ATS = "verified_ats"
SOURCE_EMPLOYER_UNVERIFIED = "employer_domain_unverified"
SOURCE_REJECTED = "rejected_aggregator"

# Known applicant-tracking-system platforms named in docs/security.md's sourcing preference.
_ATS_DOMAINS = (
    "greenhouse.io",
    "lever.co",
    "myworkdayjobs.com",
    "workday.com",
    "icims.com",
    "smartrecruiters.com",
    "ashbyhq.com",
    "jobvite.com",
    "bamboohr.com",
)

# General job boards/aggregators -- never an acceptable application_link source, regardless
# of what the listing otherwise looks like. Includes the explicit LinkedIn ban from
# docs/security.md.
_AGGREGATOR_DENYLIST = (
    "linkedin.com",
    "indeed.com",
    "ziprecruiter.com",
    "glassdoor.com",
    "monster.com",
    "simplyhired.com",
    "careerbuilder.com",
    "dice.com",
    "wellfound.com",
    "angel.co",
)


def _host(application_link: str) -> str | None:
    if not application_link or not application_link.lower().startswith(("http://", "https://")):
        return None
    netloc = urlparse(application_link).netloc.lower()
    host = netloc.split("@")[-1].split(":")[0]
    return host or None


def _matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def host_of(url: str) -> str | None:
    """Public wrapper around the same host-extraction classify_source uses -- reused by
    app/tools/browser_automation.py (which domain hit a login wall) and
    app/workers/credentials.get_credentials_for_domain (site_credentials lookup), so both
    stay in lockstep with classify_source's own notion of "the domain" rather than each
    re-implementing URL parsing."""
    return _host(url)


def classify_source(application_link: str) -> tuple[str, str]:
    """Returns (tier, reason). Never raises -- an unparseable link is treated as rejected,
    since there's nothing to show the user as a possible official domain."""
    host = _host(application_link or "")
    if not host:
        return SOURCE_REJECTED, "application link is missing or not a valid http(s) URL"

    for domain in _AGGREGATOR_DENYLIST:
        if _matches(host, domain):
            return SOURCE_REJECTED, f"'{host}' is a known job board/aggregator, not an official source"

    for domain in _ATS_DOMAINS:
        if _matches(host, domain):
            return SOURCE_VERIFIED_ATS, f"'{host}' is a known applicant-tracking-system domain"

    return SOURCE_EMPLOYER_UNVERIFIED, (
        f"'{host}' is not on the known ATS allowlist or aggregator denylist -- treated as a "
        "possible official employer domain, but this can't be fully verified programmatically; "
        "review before proceeding"
    )
