"""Stage-record contracts for the pipeline harness (2026-09-12).

Every stage in scripts/run_pipeline.py takes one of these and returns the next -- nothing
passes between stages as a loose dict or free-text prose. Each record type is additive over
the previous stage's (a ScreenedListing IS a ListingRef plus screening fields, etc.) so a
later stage always has the earlier stages' evidence in hand, not just its own output.

These are plain dataclasses, matching this project's existing convention (app/tasks/models.py,
app/tools/role_taxonomy.py, etc.) -- no pydantic dependency exists in this project and none is
being added for this.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ListingRef:
    """Identity is (provider, board_token, provider_job_id); canonical_url is the fallback
    identity when a provider job id isn't available (e.g. a manually-added listing whose
    provider can't be determined). Never construct one directly for a manually-added URL --
    go through app.workers.board_sourcing.manual_add_listing so it's canonicalized and
    deduplicated the same way every other source is."""
    employer: str
    provider: str  # "greenhouse" | "lever" | "ashby" | "workday" | "manual"
    board_token: Optional[str]
    provider_job_id: Optional[str]
    source_url: str
    canonical_url: str
    title: str
    location_raw: Optional[str]
    retrieved_at: str
    published_at: Optional[str] = None
    listing_metadata: dict = field(default_factory=dict)


@dataclass
class EligibilityInfo:
    scope: str = "unclear"  # e.g. "nationwide", "state-list", "unclear"
    include_states: list[str] = field(default_factory=list)
    exclude_states: list[str] = field(default_factory=list)
    status: str = "unresolved"  # "eligible" | "ineligible" | "unresolved"


@dataclass
class SalaryInfo:
    min: Optional[int] = None
    max: Optional[int] = None
    basis: Optional[str] = None  # "annual" | "hourly" | etc., when known
    confidence: str = "unresolved"  # "explicit" | "inferred" | "unresolved"


@dataclass
class ScreenedListing(ListingRef):
    matcher_score: float = 0.0
    matcher_reasons: list[str] = field(default_factory=list)
    workplace_type: str = "unclear"  # "remote" | "hybrid" | "onsite" | "remote_unclear" | "hybrid_unclear"
    eligibility: EligibilityInfo = field(default_factory=EligibilityInfo)
    salary: SalaryInfo = field(default_factory=SalaryInfo)
    screen_decision: str = "unresolved"  # "pass" | "reject" | "unresolved"
    reject_reason: Optional[str] = None
    # Section C4 (2026-09-12): app.workers.verification.classify_freshness's own
    # "fresh"/"evergreen_suspect"/"unknown_posted_date" (>120 days without a refreshed
    # posted_at) -- surfaced on every screened listing (not only rejects) so the preflight
    # table shows it for a listing that PASSED the 45-day discovery-age gate but is drifting
    # toward "always hiring, never actually closes" territory.
    freshness: str = "unknown_posted_date"


@dataclass
class OpenEvidence:
    form_present: bool = False
    close_date: Optional[str] = None
    checked_at: Optional[str] = None
    # Section C4 (2026-09-12): a live, uncached re-verification immediately before draft()
    # commits to a posting -- see app.pipeline.stages.reverify_open_status. Distinct from the
    # form_present proxy above (set once, at fetch time, from whether a description came
    # back -- never itself proof the posting is still open right now).
    http_status: Optional[int] = None
    final_url: Optional[str] = None
    redirect_chain: list = field(default_factory=list)
    open_status: Optional[str] = None  # "open" | "closed" | "unknown"


@dataclass
class FetchedJob(ScreenedListing):
    description_text: str = ""
    requirements_raw: list[str] = field(default_factory=list)
    content_hash: str = ""
    open_evidence: OpenEvidence = field(default_factory=OpenEvidence)
    # Policy v2: whether an AI/ML/agentic/LLM domain signal was
    # actually found in the title or description -- None only for a listing that never went
    # through the description-level check at all (screen() already resolved "pass"/"reject"
    # from the title alone). Drives shortlist ranking (AI-signal listings ranked first), not
    # the domain gate itself -- see app.pipeline.stages._finish_fetch's AI-signal-preferred
    # exception for family A/B postings at $80k+ base salary.
    has_domain_signal: Optional[bool] = None


@dataclass
class GateResult:
    name: str
    passed: bool
    evidence: str


@dataclass
class RequirementAssessment:
    text: str
    kind: str  # "must" | "preferred"
    state: str  # "supported" | "undocumented" | "confirmed_absent"
    fact_ids: list[str] = field(default_factory=list)


@dataclass
class UsageRecord:
    input: Optional[int] = None
    cache_creation: Optional[int] = None
    cache_read: Optional[int] = None
    output: Optional[int] = None


@dataclass
class Assessment(FetchedJob):
    scoring_policy_version: str = ""
    taxonomy_hash: str = ""
    facts_hash: str = ""
    gates: list[GateResult] = field(default_factory=list)
    requirements: list[RequirementAssessment] = field(default_factory=list)
    score: Optional[float] = None
    status: str = "needs_input"  # "eligible" | "ineligible" | "needs_input" | "needs_clarification"
    arithmetic: str = ""
    usage: UsageRecord = field(default_factory=UsageRecord)


@dataclass
class BulletProvenance:
    bullet: str
    fact_id: str


@dataclass
class DraftPackage(Assessment):
    resume_path: Optional[str] = None
    answers: dict = field(default_factory=dict)
    unresolved_questions: list[str] = field(default_factory=list)
    bullet_provenance: list[BulletProvenance] = field(default_factory=list)
    lint_result: Optional[str] = None
    cheat_sheet: Optional[dict] = None  # app.pipeline.cheat_sheet.check_bullets report (2026-09-14)


@dataclass
class SearchResult:
    """The `search` command's own output row -- deliberately NOT
    a ScreenedListing/FetchedJob: search applies its own broader, gate-free inclusion logic
    (any seniority band, no domain-signal requirement, salary/age as soft filters that never
    exclude on "unknown") and never touches assess/draft's cache, gates, or model calls."""
    employer: str
    title: str
    family: str  # "A" | "B"
    band: str  # "open" | "closed" | "unclear"
    provider: str
    board_token: str
    metro: str
    workplace_type: str
    canonical_url: str
    salary_min: Optional[int] = None
    salary_max: Optional[int] = None
    posted_at: Optional[str] = None
    age_days: Optional[int] = None
    has_domain_signal: bool = False
    is_ai_native: bool = False
    is_new: bool = False
    age_is_approximate: bool = False
    location_label: str = ""
    # False means no description text was ever obtained for this row (list endpoint had none
    # and the bounded enrichment fetch didn't succeed) -- so a "no" AI signal is unknown, not
    # a real no, and the table prints "?" instead.
    description_available: bool = False
    # Release 1 (SEE): the plain description text this row was evaluated against (from the
    # list endpoint for Lever/Ashby, from the bounded enrichment fetch otherwise) -- kept on
    # the row so route/to-do annotation can run without a second fetch. Never written to the
    # search markdown.
    description_text: str = ""
    # Release 1: title matched a family only via the adjacent-title list (S1.2), not a core
    # role token -- shown as `adjacent`; assess keeps its stricter core-only rule.
    is_adjacent: bool = False
    # Release 1 (S1.4): application route label -- "native_form" | "requires_account" |
    # "email" | "redirect" | "login_walled" | "" (unknown) -- and the user's own to-dos for
    # this posting (account, clearance, citizenship, captcha), each a short label.
    route: str = ""
    todos: list[str] = field(default_factory=list)
    # Release 1 (S1.6): deterministic clearance/citizenship read of the description --
    # "" (no marker), "must_hold" | "obtainable" for clearance, "required" for citizenship.
    clearance: str = ""
    citizenship: str = ""
    # 2026-09-28 (career-ops port): set only for a row first seen this run whose same
    # employer+title was seen before under a different link that has since left the boards --
    # app.pipeline.dedup.find_prior_posting. A signal shown to the user, never an exclusion.
    repost_of: str = ""
    repost_prior_first_seen_at: str = ""
