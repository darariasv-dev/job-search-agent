import json
from pathlib import Path

from app.pipeline.records import GateResult, RequirementAssessment
from app.pipeline.scoring import (
    APPLY_WITH_GAPS_MAX_UNDOCUMENTED,
    STATUS_APPLY_WITH_GAPS,
    STATUS_ELIGIBLE,
    STATUS_INELIGIBLE,
    STATUS_NEEDS_CLARIFICATION,
    STATUS_NEEDS_INPUT,
    load_scoring_policy,
    score_assessment,
)

POLICY_PATH = Path("tests/fixtures/policy/scoring_policy.v1.json")


def load_policy() -> dict:
    return load_scoring_policy(POLICY_PATH)


def req(text, kind="must", state="supported"):
    return RequirementAssessment(text=text, kind=kind, state=state, fact_ids=["EXP-001"] if state == "supported" else [])


def test_load_scoring_policy_reads_the_fixture():
    policy = load_policy()
    assert policy["version"] == "v1"
    assert policy["eligible_score_threshold"] == 0.80


def test_gate_before_score():
    """A failed gate short-circuits everything else -- status is ineligible, score is None,
    regardless of how strong the requirements would otherwise look."""
    gates = [GateResult(name="8+ years product management", passed=False, evidence="resume shows 5 years")]
    requirements = [req("python") for _ in range(5)]
    score, status, arithmetic = score_assessment(gates, requirements, load_policy())
    assert score is None
    assert status == STATUS_INELIGIBLE
    assert "8+ years product management" in arithmetic


def test_undocumented_cap():
    """Policy v3 (2026-09-12): the ratio cap now only short-circuits to needs_input when the
    ABSOLUTE undocumented count also exceeds APPLY_WITH_GAPS_MAX_UNDOCUMENTED -- 3 undocumented
    here exceeds that allowance, so this is still a genuine no-score needs_input case."""
    assert APPLY_WITH_GAPS_MAX_UNDOCUMENTED == 2
    requirements = [
        req("a", state="supported"),
        req("b", state="undocumented"),
        req("c", state="undocumented"),
        req("d", state="undocumented"),
        req("e", state="supported"),
    ]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert score is None
    assert status == STATUS_NEEDS_INPUT
    assert "cap" in arithmetic


def test_ratio_cap_exceeded_but_undocumented_count_at_the_allowance_still_scores():
    """Policy v3: a SHORT requirements list should never be capped
    to needs_input purely because it's short -- 2 undocumented out of 5 (a 0.40 ratio,
    exceeding the 0.20 cap) is still let through to real scoring since the absolute count is
    at the apply_with_gaps allowance. The resulting score (0.6) and gap count (2) land it in
    apply_with_gaps, not needs_input."""
    requirements = [
        req("a", state="supported"),
        req("b", state="undocumented"),
        req("c", state="undocumented"),
        req("d", state="supported"),
        req("e", state="supported"),
    ]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert score == 0.6
    assert status == STATUS_APPLY_WITH_GAPS
    assert "apply_with_gaps" in arithmetic


def test_under_the_cap_still_scores():
    requirements = [req("a", state="supported")] * 9 + [req("b", state="undocumented")]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert score is not None
    assert status == STATUS_NEEDS_CLARIFICATION  # any undocumented -> needs_clarification, not silently ready


def test_all_supported_direct_reaches_eligible():
    requirements = [req(f"req-{i}", state="supported") for i in range(5)]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert score == 1.0
    assert status == STATUS_ELIGIBLE


def test_confirmed_absent_mandatory_is_ineligible_not_scored():
    requirements = [req("kubernetes", state="confirmed_absent"), req("python", state="supported")]
    score, status, _ = score_assessment([], requirements, load_policy())
    assert score is None
    assert status == STATUS_INELIGIBLE


def test_arithmetic_is_recorded():
    """Assessment.arithmetic must reproduce the score -- not just assert a number exists."""
    requirements = [req("a", state="supported"), req("b", kind="preferred", state="supported")]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert score == 1.0
    assert "1.00/1.40" in arithmetic or "1.0000" in arithmetic
    assert "=> " in arithmetic


def test_transferable_confidence_gets_half_credit():
    requirements = [req("kubernetes", state="supported")]
    score, _, arithmetic = score_assessment(
        [], requirements, load_policy(), confidence_by_text={"kubernetes": "transferable"}
    )
    assert score == 0.5


def test_apply_with_gaps_lists_the_specific_undocumented_musts():
    """Policy v3: all gates passed, score in [0.60, 0.80), and at
    most 2 undocumented musts -> apply_with_gaps, with the exact gap text recorded so the
    human can see what's missing, never just a status word."""
    requirements = [
        req("a", state="supported"), req("b", state="supported"), req("c", state="supported"),
        req("missing one", state="undocumented"),
        req("pref", kind="preferred", state="undocumented"),
    ]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert status == STATUS_APPLY_WITH_GAPS
    assert 0.60 <= score < 0.80
    assert "missing one" in arithmetic


def test_apply_with_gaps_never_fires_above_the_eligible_threshold():
    """A single undocumented must with a score that still clears 0.80 is NOT apply_with_gaps
    -- apply_with_gaps is strictly a sub-eligible tier, never a way to relax eligible itself."""
    requirements = [req(f"req-{i}", state="supported") for i in range(9)] + [req("one gap", state="undocumented")]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert score == 0.9
    assert status == STATUS_NEEDS_CLARIFICATION


def test_apply_with_gaps_never_fires_below_the_min_score():
    """Too many undocumented/low-credit requirements dragging score under 0.60 -- still
    needs_clarification, not apply_with_gaps, even with only 1 undocumented must."""
    requirements = [
        req("a", state="undocumented"),
        req("b", state="supported"),
    ]
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert score == 0.5
    assert status == STATUS_NEEDS_CLARIFICATION


def test_three_undocumented_musts_exceeds_the_apply_with_gaps_allowance():
    """3 undocumented musts is one too many for apply_with_gaps even when the ratio itself
    would otherwise be within the ratio cap for a long enough list."""
    requirements = (
        [req(f"req-{i}", state="supported") for i in range(12)]
        + [req("gap-1", state="undocumented"), req("gap-2", state="undocumented"), req("gap-3", state="undocumented")]
    )
    score, status, arithmetic = score_assessment([], requirements, load_policy())
    assert status == STATUS_NEEDS_CLARIFICATION
    assert score is not None  # ratio (3/15=0.20) is within cap, so this one still scores


# --- Policy v4: skip_recommended (career-ops port, 2026-09-28) ---

from app.pipeline.scoring import STATUS_SKIP_RECOMMENDED

V4_PATH = Path("policy/scoring_policy.v4.json")


def _transferable_must_plus_unsupported_preferred(n_preferred=3):
    # One transferable must (0.5 credit) + user-confirmed-absent preferreds: fully evidenced
    # (nothing undocumented), score 0.5 / (1 + 0.4 * n).
    reqs = [req("stakeholder management")] + [req(f"nice-to-have {i}", kind="preferred", state="confirmed_absent") for i in range(n_preferred)]
    return reqs, {"stakeholder management": "transferable"}


def test_v4_policy_is_v3_plus_skip_below_score():
    v3 = json.loads(Path("policy/scoring_policy.v3.json").read_text())
    v4 = load_scoring_policy(V4_PATH)
    assert v4["version"] == "v4" and v4["skip_below_score"] == 0.45
    assert {k: v for k, v in v4.items() if k not in ("version", "skip_below_score")} == {k: v for k, v in v3.items() if k != "version"}


def test_fully_evidenced_weak_fit_is_skip_recommended():
    reqs, conf = _transferable_must_plus_unsupported_preferred()
    score, status, arithmetic = score_assessment([], reqs, load_scoring_policy(V4_PATH), conf)
    assert score < 0.45
    assert status == STATUS_SKIP_RECOMMENDED
    assert "skip_recommended" in arithmetic


def test_low_score_with_an_undocumented_must_stays_needs_clarification():
    # Missing information could still raise the score -- ask, don't recommend skipping.
    reqs = [req("a"), req("b", state="undocumented"), req("c", state="undocumented")]
    score, status, _ = score_assessment([], reqs, load_scoring_policy(V4_PATH))
    assert score < 0.45
    assert status == STATUS_NEEDS_CLARIFICATION


def test_skip_boundary_is_strictly_below_the_threshold():
    reqs, conf = _transferable_must_plus_unsupported_preferred(n_preferred=0)  # score exactly 0.5
    policy = load_scoring_policy(V4_PATH)
    assert score_assessment([], reqs, {**policy, "skip_below_score": 0.5}, conf)[1] == STATUS_NEEDS_CLARIFICATION
    assert score_assessment([], reqs, {**policy, "skip_below_score": 0.51}, conf)[1] == STATUS_SKIP_RECOMMENDED


def test_policy_without_the_key_never_recommends_skip():
    reqs, conf = _transferable_must_plus_unsupported_preferred()
    assert score_assessment([], reqs, load_policy(), conf)[1] == STATUS_NEEDS_CLARIFICATION


def test_no_requirements_at_all_is_never_skip_recommended():
    # Nothing scored (e.g. every must was a years gate, or nothing was extracted) -> ask, don't skip.
    score, status, _ = score_assessment([], [], load_scoring_policy(V4_PATH))
    assert status != STATUS_SKIP_RECOMMENDED


def test_an_undocumented_preferred_blocks_skip_recommended():
    # More facts could still raise the score, so it isn't "fully evidenced".
    reqs = [req("stakeholder management")] + [req(f"p{i}", kind="preferred", state="undocumented") for i in range(3)]
    score, status, _ = score_assessment([], reqs, load_scoring_policy(V4_PATH), {"stakeholder management": "transferable"})
    assert score < 0.45 and status == STATUS_NEEDS_CLARIFICATION
