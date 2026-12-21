"""Versioned scoring rubric (Section 2.3 / G2.2, pipeline harness build, 2026-09-12): gates
first -> must/preferred weights -> undocumented cap -> score. Every Assessment is stamped with
`scoring_policy_version` (app/pipeline/records.py) so a policy change is a cache-key input
(app/pipeline/stages.py's assess()), never a silent behavior change against a cached result.

The "undocumented cap" is the one rule the pre-existing app/workers/fit.py rubric never had:
an assessment with too many undocumented MANDATORY requirements is structurally less
trustworthy than the same raw percentage would suggest from mostly-supported requirements, so
it's capped to `needs_input` (ask the user, don't score) rather than reporting a number that
looks more confident than the evidence actually is.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from app.pipeline.records import GateResult, RequirementAssessment

STATUS_ELIGIBLE = "eligible"
STATUS_INELIGIBLE = "ineligible"
STATUS_NEEDS_INPUT = "needs_input"
STATUS_NEEDS_CLARIFICATION = "needs_clarification"
# Policy v2: a years-gate that landed on years_gate.py's
# "band_unclear" special case (years_required==3, candidate's effective computed years==2)
# clears the hard gate (so the posting still reaches real assessment) but must never be
# reported as a plain STATUS_ELIGIBLE on that gate's say-so alone -- app.pipeline.stages.
# _build_assessment overrides an otherwise-eligible result to this status when any gate was
# flagged band_unclear. Every STATUS_ELIGIBLE filter in this codebase (draft eligibility,
# shortlisting) already excludes anything not exactly STATUS_ELIGIBLE, so this status is
# structurally never auto-drafted -- it surfaces for the user to review, never silently
# treated as a pass.
STATUS_BAND_UNCLEAR = "band_unclear"
# Policy v3: all gates passed, score in
# [APPLY_WITH_GAPS_MIN_SCORE, eligible_score_threshold), and at most
# APPLY_WITH_GAPS_MAX_UNDOCUMENTED undocumented mandatory requirements -- shortlisted with the
# specific gaps listed, but the human decides whether to apply. 0.80+ remains the only
# auto-draft tier; this status is never auto-drafted (every draft filter requires exactly
# STATUS_ELIGIBLE, same structural guarantee STATUS_BAND_UNCLEAR already relies on).
STATUS_APPLY_WITH_GAPS = "apply_with_gaps"
APPLY_WITH_GAPS_MIN_SCORE = 0.60
APPLY_WITH_GAPS_MAX_UNDOCUMENTED = 2
# Policy v4 (2026-09-28, career-ops port): a fully evidenced assessment (at least one
# mandatory requirement, and ZERO undocumented requirements of any kind -- must or
# preferred) scoring below the policy's `skip_below_score` is a real weak fit,
# not missing information -- reported as "skip recommended" rather than "needs
# clarification", since no answer from the user can raise it. Never drafted unless the user
# records a per-listing override (app.pipeline.overrides.KIND_SKIP_RECOMMENDED). A policy
# without the key (v1-v3) never emits this status.
STATUS_SKIP_RECOMMENDED = "skip_recommended"

STATE_SUPPORTED = "supported"
STATE_UNDOCUMENTED = "undocumented"
STATE_CONFIRMED_ABSENT = "confirmed_absent"


def load_scoring_policy(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def _credit_for(req: RequirementAssessment, policy: dict, confidence_by_text: dict) -> float:
    if req.state != STATE_SUPPORTED:
        return policy["undocumented_credit"] if req.state == STATE_UNDOCUMENTED else policy["confirmed_absent_credit"]
    confidence = confidence_by_text.get(req.text)
    if confidence == "transferable":
        return policy["supported_transferable_credit"]
    return policy["supported_direct_credit"]


def score_assessment(
    gates: list[GateResult],
    requirements: list[RequirementAssessment],
    policy: dict,
    confidence_by_text: Optional[dict] = None,
) -> tuple[Optional[float], str, str]:
    """Returns (score_or_None, status, arithmetic_as_a_string). Gates run first: any failed
    gate is `ineligible` with score=None, full stop -- no weighting, no undocumented-cap
    check, nothing else matters once a hard gate fails. Only after every gate passes does the
    undocumented-mandatory-ratio cap and the weighted score apply."""
    confidence_by_text = confidence_by_text or {}
    failed_gates = [g for g in gates if not g.passed]
    if failed_gates:
        names = ", ".join(g.name for g in failed_gates)
        return None, STATUS_INELIGIBLE, f"ineligible -- failed gate(s): {names}"

    mandatory = [r for r in requirements if r.kind == "must"]
    preferred = [r for r in requirements if r.kind == "preferred"]

    undocumented_mandatory = [r for r in mandatory if r.state == STATE_UNDOCUMENTED]
    undocumented_count = len(undocumented_mandatory)
    ratio = (undocumented_count / len(mandatory)) if mandatory else 0.0
    # Policy v3: the ratio cap still blocks a genuinely under-evidenced assessment, but an
    # absolute count at or below APPLY_WITH_GAPS_MAX_UNDOCUMENTED is always let through to
    # real scoring regardless of ratio -- a short requirements list should never get capped
    # to needs_input purely because the list happens to be short. apply_with_gaps below can
    # never admit more than that same count either, so this exception can't smuggle a
    # genuinely under-evidenced result past the cap.
    if ratio > policy["undocumented_mandatory_ratio_cap"] and undocumented_count > APPLY_WITH_GAPS_MAX_UNDOCUMENTED:
        arithmetic = (
            f"undocumented mandatory ratio {ratio:.2f} exceeds cap "
            f"{policy['undocumented_mandatory_ratio_cap']:.2f} ({undocumented_count}/{len(mandatory)}), and "
            f"{undocumented_count} exceeds the apply_with_gaps allowance of {APPLY_WITH_GAPS_MAX_UNDOCUMENTED} "
            f"-- capped to needs_input, no score"
        )
        return None, STATUS_NEEDS_INPUT, arithmetic

    any_confirmed_absent_mandatory = any(r.state == STATE_CONFIRMED_ABSENT for r in mandatory)
    if any_confirmed_absent_mandatory:
        return None, STATUS_INELIGIBLE, "ineligible -- a mandatory requirement is confirmed_absent"

    total_weight = 0.0
    earned = 0.0
    lines = []
    for req in mandatory:
        credit = _credit_for(req, policy, confidence_by_text)
        total_weight += policy["mandatory_weight"]
        earned += credit * policy["mandatory_weight"]
        lines.append(f"[must] {req.text}: {req.state} -> {credit} x {policy['mandatory_weight']}")
    for req in preferred:
        credit = _credit_for(req, policy, confidence_by_text)
        total_weight += policy["preferred_weight"]
        earned += credit * policy["preferred_weight"]
        lines.append(f"[preferred] {req.text}: {req.state} -> {credit} x {policy['preferred_weight']}")

    score = (earned / total_weight) if total_weight else 0.0
    arithmetic = "; ".join(lines) + f" => {earned:.2f}/{total_weight:.2f} = {score:.4f}"

    if undocumented_count == 0 and score >= policy["eligible_score_threshold"]:
        status = STATUS_ELIGIBLE
    elif (
        APPLY_WITH_GAPS_MIN_SCORE <= score < policy["eligible_score_threshold"]
        and undocumented_count <= APPLY_WITH_GAPS_MAX_UNDOCUMENTED
    ):
        status = STATUS_APPLY_WITH_GAPS
        gap_texts = [r.text for r in undocumented_mandatory]
        arithmetic = f"{arithmetic} -- apply_with_gaps: {undocumented_count} undocumented must(s): {gap_texts}"
    elif (
        policy.get("skip_below_score") is not None
        and mandatory
        and not any(r.state == STATE_UNDOCUMENTED for r in requirements)
        and score < policy["skip_below_score"]
    ):
        status = STATUS_SKIP_RECOMMENDED
        arithmetic = f"{arithmetic} -- skip_recommended: fully evidenced, below {policy['skip_below_score']:.2f}"
    else:
        status = STATUS_NEEDS_CLARIFICATION

    return score, status, arithmetic
