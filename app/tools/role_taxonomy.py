"""Approved search-role taxonomy (Section 4, 2026-09-12 correction pass).

Replaces the flat, mixed `target_titles` list ("AI Product Engineer, AI Platform Engineer,
Technical Product Manager, Product Manager, Data Analyst") with one explicit taxonomy so
sourcing/fit code can tell "AI Platform Engineer" (an infra-engineering role -- NOT
equivalent to this profile's product-ownership experience) from "AI Platform Product
Manager" (a real match) instead of matching on shared keywords.

Persisted once, approved by the user, and reused across pilot runs -- not regenerated per
run. Lives at data/role_taxonomy.json (under the blanket data/ gitignore; this file holds
career-direction categories derived from the resume, not the resume text itself, but it
still travels with the rest of the personal-data boundary rather than being committed).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

DEFAULT_PATH = Path("data/role_taxonomy.json")

TAXONOMY_VERSION = "2026-09-12-v4"


@dataclass
class ExcludedRoleFamily:
    family: str
    match_keywords: list[str]
    reason: str


@dataclass
class RoleTaxonomy:
    version: str
    primary_role_family: str
    closely_related_titles: list[str] = field(default_factory=list)
    excluded_role_families: list[dict] = field(default_factory=list)
    seniority_boundary: str = ""
    required_product_ownership_signals: list[str] = field(default_factory=list)
    engineering_depth_warning: str = ""
    domain_depth_warning: str = ""
    # v2 (2026-09-12): documents the band assignments app.tools.title_matching.py actually
    # enforces (seniority_band()) -- kept here too so the taxonomy file is the readable
    # source of truth even though title_matching.py's own token lists are the real mechanism.
    seniority_band_open_examples: list[str] = field(default_factory=list)
    seniority_band_unclear_examples: list[str] = field(default_factory=list)
    # v3 (2026-09-12, taxonomy retargeting): a second target family. The real enforcement
    # mechanism is app.tools.title_matching.py's family-aware _FAMILY_B_* token lists and
    # seniority_band(title, family="B") -- these fields document the same policy for readers
    # of the taxonomy file, same "readable source of truth, not the live mechanism" role the
    # v2 fields above already play.
    family_b_name: str = ""
    family_b_open_examples: list[str] = field(default_factory=list)
    family_b_unclear_examples: list[str] = field(default_factory=list)
    family_b_closed_examples: list[str] = field(default_factory=list)
    seniority_band_closed_examples: list[str] = field(default_factory=list)
    # v4: documents the AI-signal-preferred-not-
    # required policy for family A/B core-role titles at this base-salary floor -- the real
    # enforcement mechanism is app.pipeline.stages.AI_SIGNAL_PREFERRED_SALARY_FLOOR /
    # _finish_fetch, same "readable source of truth, not the live mechanism" role every other
    # per-version field on this dataclass already plays. 0 means the policy doesn't apply
    # (pre-v4 taxonomies loaded from an older persisted file default here via the dataclass
    # default, never a guess).
    ai_signal_preferred_salary_floor: int = 0
    approved: bool = False
    approved_at: Optional[str] = None
    content_hash: str = ""


DEFAULT_TAXONOMY = RoleTaxonomy(
    version=TAXONOMY_VERSION,
    primary_role_family="AI Product Manager / Product Owner -- Agentic AI & Enterprise AI Platforms",
    # No internal commas (see save_taxonomy's guard below): target_titles is stored and
    # consumed EVERYWHERE ELSE in this codebase (board_sourcing._title_matches,
    # this pilot script's own discovery-query narrowing) as one flat comma-separated string,
    # so a title with its own internal comma silently splits into fragments -- caught live in
    # the second pilot (2026-09-12): "Technical Product Manager, AI" split into "technical
    # product manager" and a bare "ai", and that bare "ai" fragment matched almost any
    # AI-adjacent title (an "AI Sales Engineer" and an "AI Solutions Manager" posting both
    # entered the assessed set and consumed 2 of the pilot's real headless calls).
    closely_related_titles=[
        "AI Product Manager",
        "AI Platform Product Manager",
        "AI-Focused Technical Product Manager",
        "AI/ML Platform Product Manager",
        "Associate AI Product Manager",
        "Enterprise AI Tools Product Manager",
        "Developer AI Tools Product Manager",
    ],
    excluded_role_families=[
        {
            "family": "AI Platform Engineer (infra-engineering role)",
            "match_keywords": ["ai platform engineer", "platform engineer"],
            "reason": (
                "Distinct from 'AI Platform Product Manager' -- primary responsibility is building/"
                "operating the platform, not owning its product roadmap."
            ),
        },
        {
            "family": "Machine Learning Engineer / MLOps Engineer",
            "match_keywords": ["machine learning engineer", "ml engineer", "mlops engineer"],
            "reason": "No verified model-training or ML-infra-deployment ownership.",
        },
        {
            "family": "Data Scientist",
            "match_keywords": ["data scientist"],
            "reason": "No verified applied-statistics/modeling ownership as a primary function.",
        },
        {
            "family": "Data Analyst (as a primary target)",
            "match_keywords": ["data analyst"],
            "reason": "Not a primary target in this example taxonomy.",
        },
        {
            "family": "General Software / Backend Engineer",
            "match_keywords": ["software engineer", "backend engineer", "infrastructure engineer"],
            "reason": (
                "Mandatory requirements are typically years of production backend/infra engineering "
                "as the primary function."
            ),
        },
    ],
    seniority_boundary=(
        "EXAMPLE -- edit for your own level. Target band: Associate Product Manager / Product "
        "Manager I / unqualified Product Manager / Product Owner / Junior PM / Technical PM / "
        "Product Analyst / AI Product Analyst / APM program. Product Manager II is unclear. "
        "Senior, Staff, Principal, Lead, Head of, Director and VP titles are too senior."
    ),
    required_product_ownership_signals=[
        "roadmap/vision ownership for the product, not just a feature within someone else's roadmap",
        "cross-functional governance across Legal/InfoSec/Engineering or an equivalent multi-stakeholder set",
        "owned adoption/usage/resolution metrics reported to stakeholders",
        "multi-phase rollout across a real user population (not a single-team pilot)",
    ],
    engineering_depth_warning=(
        "Do not assess postings whose mandatory requirements are primarily about building or operating "
        "core infrastructure (e.g., 'design and scale distributed training infrastructure', 'own "
        "production Kubernetes clusters', 'N years of backend engineering') unless the profile "
        "independently and verifiably satisfies that requirement via an approved experience fact. "
    ),
    domain_depth_warning=(
        "EXAMPLE -- state the domains you have verified depth in. Do not assume unverified "
        "vertical depth (healthcare, government, capital markets, etc.) without an explicit "
        "approved experience fact."
    ),
    seniority_band_open_examples=[
        "Associate Product Manager", "Product Manager I", "Product Manager", "Product Owner",
        "Junior Product Manager", "Technical Product Manager", "Product Analyst",
        "AI Product Analyst", "APM program",
    ],
    seniority_band_unclear_examples=["Product Manager II"],
    seniority_band_closed_examples=[
        "Senior Product Manager", "Staff Product Manager", "Principal Product Manager",
        "Lead Product Manager", "Head of Product", "Director of Product", "VP of Product",
        "AVP/RVP/SVP", "Forward Deployed AI Product Manager",
    ],
    family_b_name="AI Product Engineer / Forward Deployed Engineer / Solutions Engineer",
    family_b_open_examples=[
        "AI Product Engineer", "Associate AI Product Engineer", "Forward Deployed Engineer",
        "Forward Deployed AI Engineer", "Solutions Engineer", "Solutions Engineer I",
        "Solutions Engineer II", "AI Solutions Engineer", "Applied AI Engineer",
        "AI Implementation Engineer",
    ],
    # Deliberately unclear, not closed: AI startups commonly title 2-3-year engineer/FDE/SE
    # roles "Senior" -- auto-closing on that word would wrongly exclude genuinely in-band
    # postings; the years gate (app/pipeline/years_gate.py) resolves it per-posting instead.
    family_b_unclear_examples=["Senior AI Product Engineer", "Solutions Engineer III"],
    family_b_closed_examples=[
        "Staff AI Product Engineer", "Principal Solutions Engineer", "Lead Forward Deployed Engineer",
        "Head of Forward Deployed Engineering", "Director, Solutions Engineering",
    ],
    ai_signal_preferred_salary_floor=80000,
    approved=False,
    approved_at=None,
)


def load_taxonomy(path: Optional[Path] = None) -> Optional[RoleTaxonomy]:
    path = path if path is not None else DEFAULT_PATH
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    return RoleTaxonomy(**data)


class InvalidTaxonomy(ValueError):
    pass


def save_taxonomy(taxonomy: RoleTaxonomy, path: Optional[Path] = None) -> None:
    """Raises InvalidTaxonomy if any closely_related_titles entry contains a comma.
    target_titles is stored and consumed elsewhere in this codebase as one flat
    comma-separated string (board_sourcing._title_matches splits on ","), so a title with its
    own internal comma silently fragments into pieces on the next split -- caught live in the
    second pilot (2026-09-12), see closely_related_titles' comment above for the incident."""
    offenders = [t for t in taxonomy.closely_related_titles if "," in t]
    if offenders:
        raise InvalidTaxonomy(
            f"closely_related_titles entries must not contain a comma (they are joined into "
            f"one flat comma-separated target_titles string elsewhere): {offenders!r}"
        )
    path = path if path is not None else DEFAULT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(taxonomy), indent=2))


def is_excluded_title(title: Optional[str], taxonomy: RoleTaxonomy) -> tuple[bool, Optional[str]]:
    """Deterministic, case-insensitive keyword check against the excluded-family list.

    This is a cheap early-exclusion signal only -- it is never used to positively confirm a
    match (a title not on the excluded list still has to clear the rest of the deterministic
    filter and, if it survives, the fit assessment)."""
    lowered = (title or "").lower()
    for excluded in taxonomy.excluded_role_families:
        for keyword in excluded.get("match_keywords", []):
            if keyword in lowered:
                return True, f"{excluded['family']}: {excluded['reason']}"
    return False, None
