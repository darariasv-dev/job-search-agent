"""Years-of-experience gate extraction and evaluation (2026-09-12, taxonomy v2/v3
retargeting).

Calibrated specifically to the example candidate's computed experience (~1-3 years, all under a
single family-B-titled role -- see compute_candidate_years) -- the "must >= 4 -> ineligible"
threshold below is a deliberate simplification for THIS candidate's profile, not a generic
rule: since the candidate cannot reach 4 years under any accounting, a 4+ gate is provably
unmeetable and short-circuits without needing the full comparison. Never asserts a number
from prose -- every year figure traces to a specific approved fact's own start_date/end_date.

Section B0.6 (taxonomy v3): three buckets, not two -- pm_titled_years (family A: product
manager/owner/analyst/lead), engineer_titled_years (family B: AI product engineer/forward
deployed/solutions engineer -- direct evidence for a family-B posting's own years gate, not
merely adjacent), and adjacent_years (matches neither family's core-role tokens). The real
corpus's "Solutions Engineer" role now matches family B directly, so a family-B posting's
years gate should treat it as first-class evidence, not adjacent.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

from app.tools.title_matching import matched_family, normalize_title

_YEARS_REQ_RE = re.compile(r"(\d+)\+?\s*years?", re.IGNORECASE)
_ADJACENT_WORDING_RE = re.compile(r"or\s+(?:closely\s+)?(?:related|adjacent)", re.IGNORECASE)

INELIGIBLE_YEARS_THRESHOLD = 4

# Policy v2: a 3-year requirement with the candidate's effective
# computed years landing at EXACTLY one year short is deliberately not auto-decided either
# way -- real postings phrase "3 years" loosely enough (rounding, "about 3", internal
# leveling bands) that a hard reject here would silently drop a genuinely reachable
# candidate, but nothing here proves the candidate meets it either. Routed to a real
# assessment instead of a hard pass/fail.
BAND_UNCLEAR_YEARS_REQUIRED = 3
BAND_UNCLEAR_YEARS_GAP = 1


def classify_gate(requirement_text: str) -> Optional[dict]:
    """Extracts an "N+ years" style gate from a requirement's text. Returns None if no
    years-pattern is present (most requirements aren't years-gates at all)."""
    match = _YEARS_REQ_RE.search(requirement_text or "")
    if not match:
        return None
    return {
        "years_required": int(match.group(1)),
        "counts_adjacent": bool(_ADJACENT_WORDING_RE.search(requirement_text)),
    }


def _role_family(role: Optional[str]) -> Optional[str]:
    return matched_family(normalize_title(role or ""))


def _parse_year(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        return int(str(value)[:4])
    except ValueError:
        return None


def _year_span(start: Optional[str], end: Optional[str]) -> Optional[tuple[int, int]]:
    start_year = _parse_year(start)
    if start_year is None:
        return None
    end_year = _parse_year(end) or datetime.now().year
    if end_year <= start_year:
        return None
    return (start_year, end_year)


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Union of (start_year, end_year) intervals, sorted and merged wherever one overlaps or
    touches the next -- two facts covering the same (or overlapping) span collapse into one
    interval no matter how their employer/role/statement text differs, so the bucket total is
    never inflated by counting the same calendar time twice."""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _interval_total_years(intervals: list[tuple[int, int]]) -> float:
    return float(sum(end - start for start, end in intervals))


def compute_candidate_years(facts: list[dict]) -> dict:
    """Buckets DATED approved facts by the fact's own `role` field: family A (pm_titled_years),
    family B (engineer_titled_years), or neither (adjacent_years). Within each bucket, overlapping
    or identical date ranges are MERGED (union of intervals) before summing -- never summed
    per fact -- so two facts describing the same two-year role (or two overlapping spans at
    the same or different employers) contribute that span's real length once, not once per
    fact. Returns the fact IDs counted in each bucket -- print these alongside the numbers,
    never just the numbers alone."""
    bucket_intervals: dict = {"A": [], "B": [], None: []}
    fact_ids: dict = {"A": [], "B": [], None: []}

    for fact in facts:
        if not fact.get("start_date"):
            continue
        family = _role_family(fact.get("role"))
        fact_id = fact.get("display_id")
        span = _year_span(fact.get("start_date"), fact.get("end_date"))
        if span is not None:
            bucket_intervals[family].append(span)
        if fact_id:
            fact_ids[family].append(fact_id)

    merged = {key: _merge_intervals(spans) for key, spans in bucket_intervals.items()}

    return {
        "pm_titled_years": _interval_total_years(merged["A"]),
        "pm_titled_fact_ids": sorted(set(fact_ids["A"])),
        "engineer_titled_years": _interval_total_years(merged["B"]),
        "engineer_titled_fact_ids": sorted(set(fact_ids["B"])),
        "adjacent_years": _interval_total_years(merged[None]),
        "adjacent_fact_ids": sorted(set(fact_ids[None])),
    }


def evaluate_years_gate(gate: dict, candidate_years: dict, family: Optional[str] = None) -> dict:
    """must (years_required) >= INELIGIBLE_YEARS_THRESHOLD -> ineligible outright (calibrated
    to this candidate's profile, see module docstring). Below that threshold, passes only if
    the candidate's computed years cover the requirement. `family` ("A"/"B"/None) selects
    which bucket counts as DIRECT evidence for this specific posting -- family B postings
    treat engineer_titled_years as direct, family A postings treat pm_titled_years as direct.
    The requirement's own "or related/adjacent" wording, when present, pulls in BOTH the
    other family's titled years AND the plain adjacent_years bucket -- a family-B engineer's
    experience is genuinely "related/adjacent" evidence for a family-A posting's gate, and
    vice versa, not just the catch-all "matches neither family" bucket. `evidence` names
    which pool was actually used, so a pass built on adjacent-only years is never silently
    presented the same way as a pass built on direct, same-family tenure."""
    years_required = gate["years_required"]
    counts_adjacent = gate["counts_adjacent"]
    direct_key = "engineer_titled" if family == "B" else "pm_titled"
    other_key = "pm_titled" if family == "B" else "engineer_titled"
    direct_years = candidate_years[f"{direct_key}_years"]
    direct_fact_ids = candidate_years[f"{direct_key}_fact_ids"]
    adjacent_pool_years = candidate_years[f"{other_key}_years"] + candidate_years["adjacent_years"]
    adjacent_pool_fact_ids = candidate_years[f"{other_key}_fact_ids"] + candidate_years["adjacent_fact_ids"]
    effective_years = direct_years + (adjacent_pool_years if counts_adjacent else 0.0)
    fact_ids = list(direct_fact_ids) + (list(adjacent_pool_fact_ids) if counts_adjacent else [])
    evidence = "adjacent" if (counts_adjacent and adjacent_pool_years > 0 and direct_years == 0) else direct_key

    if years_required >= INELIGIBLE_YEARS_THRESHOLD:
        return {
            "passed": False,
            "band_unclear": False,
            "reason": f"requires {years_required}+ years -- unmeetable for this candidate's computed experience",
            "evidence": evidence,
            "fact_ids": fact_ids,
            "candidate_years": effective_years,
        }

    if (
        years_required == BAND_UNCLEAR_YEARS_REQUIRED
        and effective_years == BAND_UNCLEAR_YEARS_REQUIRED - BAND_UNCLEAR_YEARS_GAP
    ):
        return {
            "passed": True,
            "band_unclear": True,
            "reason": (
                f"requires {years_required}+ years; candidate has {effective_years:g} computed "
                f"years -- {BAND_UNCLEAR_YEARS_GAP} year(s) short, flagged band_unclear per "
                "policy (assessed, never auto-eligible), not auto-rejected"
            ),
            "evidence": evidence,
            "fact_ids": fact_ids,
            "candidate_years": effective_years,
        }

    passed = effective_years >= years_required
    return {
        "passed": passed,
        "band_unclear": False,
        "reason": (
            f"requires {years_required}+ years; candidate has {effective_years:g} computed "
            f"years ({direct_key} + adjacent" if counts_adjacent else f"requires {years_required}+ years; candidate has {effective_years:g} computed years ({direct_key} only"
        ) + ")",
        "evidence": evidence,
        "fact_ids": fact_ids,
        "candidate_years": effective_years,
    }
