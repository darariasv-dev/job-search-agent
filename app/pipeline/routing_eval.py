"""Model-routing agreement study, D5 methodology:
"30-50 real inputs per cheap task from recorded fixtures, strong-tier reference pass,
spot-check files for the user, agreement persisted, >=0.90 / 0.75-0.90 / <0.75 rule applied
to the config." Replaces the earlier 1-posting toy eval (scripts/eval_routing.py's original
version) -- that was NOT sufficient evidence for a routing decision, and the checkpoint must
say routing is "unproven" until a real run like this one has completed and been persisted.

Methodology (disclosed, since a naive exact-string comparison of MODEL-GENERATED extracted
requirement text is too brittle -- confirmed by the earlier 1-posting eval, where cheap and
strong paraphrased the SAME real requirement differently and looked like a "disagreement"
under exact-set comparison): per-posting agreement is OUTCOME agreement, not verbatim-text
agreement -- the bucket decision matches, the mandatory-requirement count is within +/-1, and
the supported-ratio differs by <= 0.15. This measures "would the two tiers lead to the same
real decision" rather than "did they extract identical prose," which is the question that
actually matters for a routing decision.

Section F (2026-09-12): the dual-tier calling/resume/persist/decide/apply-to-policy machinery
is now harness_core.evals -- this module keeps only the project-specific adapter functions
(building this project's own prompts, summarizing this project's own output shape) that
harness_core has no reason to know about.

Router extension (2026-09-13): the same study runs for ANY candidate tier against the strong
reference (`tiers=("free", "strong")` for the local Ollama tier). `load_reference_outputs`
reuses the strong outputs already persisted by the 2026-09-12 study
(data/pipeline/routing_eval/<task>/spot_check_NNN.json["strong_output"]) so a candidate-tier
run spends zero strong-tier calls; results for a candidate tier live in
`<task>--<tier>/`. `apply_tier_result` records every measurement under
eval_status_by_tier and flips `tasks[task]` only on PROVEN and never for a pinned purpose.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Callable, Optional

from harness_core import evals as harness_evals

from app.pipeline import router
from app.workers import experience_facts, fit

FIXTURES_DIR = Path("tests/fixtures/routing_eval")
RESULTS_DIR = Path("data/pipeline/routing_eval")

# Re-exported for existing callers/tests -- see harness_core.evals for the real definitions.
AGREEMENT_PROVEN_THRESHOLD = harness_evals.AGREEMENT_PROVEN_THRESHOLD
AGREEMENT_BORDERLINE_THRESHOLD = harness_evals.AGREEMENT_BORDERLINE_THRESHOLD
DECISION_PROVEN = harness_evals.DECISION_PROVEN
DECISION_BORDERLINE = harness_evals.DECISION_BORDERLINE
DECISION_ESCALATED = harness_evals.DECISION_ESCALATED
decide_tier = harness_evals.decide_tier


def load_fixtures(fixtures_dir: Path = FIXTURES_DIR) -> list[dict]:
    return [
        json.loads(p.read_text())
        for p in sorted(fixtures_dir.glob("posting_*.json"))
    ]


def _heuristic_extract_requirements(description_text: str) -> tuple[list[str], list[str]]:
    """Same zero-model-call heuristic app.workers.fit.mock_extract_and_assess_fit uses for
    offline testing -- reused here (not reimplemented) so fit_assessment's eval input is
    built the exact same deterministic way the offline test suite already trusts."""
    mandatory: list[str] = []
    preferred: list[str] = []
    preferred_signals = ("preferred", "nice to have", "nice-to-have", "a plus", "bonus")
    mandatory_signals = ("required", "must have", "minimum", "years of", "years' experience")
    for raw_line in (description_text or "").splitlines():
        line = raw_line.strip("-•*\t ").strip()
        if not line or len(line) > 160:
            continue
        lower = line.lower()
        if any(s in lower for s in preferred_signals):
            preferred.append(line)
        elif any(s in lower for s in mandatory_signals):
            mandatory.append(line)
    return mandatory, preferred


def _listing_row(fixture: dict) -> dict:
    return {
        "title": fixture["title"], "employer": fixture["employer"],
        "arrangement": fixture.get("arrangement"), "location": fixture.get("location"),
        "core_hours": "unknown", "time_zone": "unknown", "travel_required": "unknown",
        "overtime_expected": "unknown", "on_call_required": "unknown",
        "salary_min": None, "salary_max": None,
    }


def _build_prompt(task: str, fixture: dict, profile, facts: list[dict]) -> tuple[str, dict]:
    """Returns (prompt_text, json_schema) for the given task and fixture."""
    listing_row = _listing_row(fixture)
    if task == "combined_extraction_and_fit_assessment":
        prompt = fit.COMBINED_ASSESSMENT_PROMPT_TEMPLATE.format(
            resume_text=profile.resume_text or "",
            facts_block=experience_facts.format_facts_for_prompt(facts or []),
            title=listing_row["title"], employer=listing_row["employer"],
            arrangement=listing_row["arrangement"], location=listing_row["location"],
            core_hours=listing_row["core_hours"], time_zone=listing_row["time_zone"],
            travel_required=listing_row["travel_required"], overtime_expected=listing_row["overtime_expected"],
            on_call_required=listing_row["on_call_required"],
            description=(fixture.get("description_text") or "")[:12000],
            target_salary_min=fit._target_salary_min(), target_salary_max=fit._target_salary_max(),
        )
        return prompt, fit.FIT_JSON_SCHEMA
    if task == "fit_assessment":
        mandatory, preferred = _heuristic_extract_requirements(fixture.get("description_text") or "")
        prompt = fit.FIT_ASSESSMENT_PROMPT_TEMPLATE.format(
            resume_text=profile.resume_text or "",
            facts_block=experience_facts.format_facts_for_prompt(facts or []),
            title=listing_row["title"], employer=listing_row["employer"],
            arrangement=listing_row["arrangement"], location=listing_row["location"],
            core_hours=listing_row["core_hours"], time_zone=listing_row["time_zone"],
            travel_required=listing_row["travel_required"], overtime_expected=listing_row["overtime_expected"],
            on_call_required=listing_row["on_call_required"],
            salary_min="not disclosed", salary_max="not disclosed",
            mandatory_requirements=json.dumps(mandatory), preferred_requirements=json.dumps(preferred),
            target_salary_min=fit._target_salary_min(), target_salary_max=fit._target_salary_max(),
        )
        return prompt, fit.FIT_JSON_SCHEMA
    raise ValueError(f"unknown routing-eval task {task!r}")


def _outcome_summary(raw: dict) -> dict:
    mandatory = raw.get("mandatory_requirements", [])
    supported = [r for r in mandatory if r.get("status") == "supported"]
    return {
        "bucket": raw.get("bucket"),
        "mandatory_count": len(mandatory),
        "supported_count": len(supported),
        "supported_ratio": (len(supported) / len(mandatory)) if mandatory else None,
    }


def _outcomes_agree(cheap: dict, strong: dict) -> bool:
    """Section D5's own disclosed methodology: OUTCOME agreement, not verbatim-text
    agreement (see module docstring for why -- confirmed necessary by the earlier 1-posting
    eval's false "disagreement" on paraphrased-but-identical extracted requirements)."""
    if cheap["bucket"] != strong["bucket"]:
        return False
    if abs(cheap["mandatory_count"] - strong["mandatory_count"]) > 1:
        return False
    cheap_ratio = cheap["supported_ratio"]
    strong_ratio = strong["supported_ratio"]
    if cheap_ratio is None or strong_ratio is None:
        return cheap_ratio == strong_ratio
    return abs(cheap_ratio - strong_ratio) <= 0.15


def _outputs_agree(cheap_raw: dict, strong_raw: dict) -> bool:
    """Adapts this project's own _outcomes_agree (which takes pre-summarized dicts) to the
    (raw_output_a, raw_output_b) -> bool shape harness_core.evals.run_agreement_eval expects."""
    return _outcomes_agree(_outcome_summary(cheap_raw), _outcome_summary(strong_raw))


def tier_dir_name(task: str, candidate_tier: str) -> str:
    """The 2026-09-12 cheap-vs-strong study lives in `<task>/`; any other candidate tier in
    `<task>--<tier>/` so the two never overwrite each other's spot-check files."""
    return task if candidate_tier == "cheap" else f"{task}--{candidate_tier}"


def load_reference_outputs(task: str, out_dir: Path = RESULTS_DIR, reference_tier: str = "strong") -> dict:
    """{fixture index: parsed reference output} from an earlier study's spot-check files --
    only indices whose file holds a real reference output (failed comparisons are skipped, so
    a candidate-tier run re-calls the reference for those if ever needed). Accepts both key
    spellings: `<tier>_output` (harness_core.evals) and `<tier>_raw` (the 2026-09-12 study,
    written by this module's pre-Section-F version)."""
    task_dir = out_dir / task
    outputs: dict = {}
    if not task_dir.exists():
        return outputs
    for path in sorted(task_dir.glob("spot_check_*.json")):
        try:
            record = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or "index" not in record:
            continue
        for key in (f"{reference_tier}_output", f"{reference_tier}_raw"):
            if isinstance(record.get(key), dict):
                outputs[int(record["index"])] = record[key]
                break
    return outputs


def run_task_eval(
    conn: sqlite3.Connection,
    task: str,
    fixtures: list[dict],
    profile,
    facts: list[dict],
    out_dir: Path,
    resume: bool = True,
    tiers: tuple[str, str] = ("cheap", "strong"),
    reference_outputs: Optional[dict] = None,
    providers: Optional[dict] = None,
    pinned_tiers: Optional[dict] = None,
    timeout_seconds: Optional[int] = None,
    on_fixture: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Thin adapter over harness_core.evals.run_agreement_eval: builds this project's own
    prompts/outcome-agreement for `task`, loads this project's own routing policy, and
    delegates the actual dual-tier calling/resume/persist/decide machinery. `providers` /
    `pinned_tiers` default to None (harness_core.router builds the CLI provider itself);
    scripts/eval_routing.py passes app.pipeline.router.build_providers() and PINNED_TIERS so
    a real run uses this project's restricted flags and pins."""
    routing_policy = router.load_routing_policy()

    def build_prompt(fixture: dict) -> tuple[str, dict]:
        return _build_prompt(task, fixture, profile, facts)

    return harness_evals.run_agreement_eval(
        conn, task, fixtures, routing_policy, build_prompt, _outputs_agree, out_dir,
        tiers=tiers, reuse_existing=resume, reference_outputs=reference_outputs,
        providers=providers, pinned_tiers=pinned_tiers, timeout_seconds=timeout_seconds,
        task_dir_name=tier_dir_name(task, tiers[0]), on_fixture=on_fixture,
    )


def apply_to_policy(summary: dict, policy_path: Path = router.DEFAULT_ROUTING_POLICY_PATH) -> None:
    """Writes the real evidence into policy/model_routing.v1.yaml itself (Section D5:
    "applied to the config") -- the cheap-vs-strong study's escalate-only rule."""
    current_policy = router.load_routing_policy(policy_path)
    harness_evals.apply_to_policy(summary, policy_path, current_policy)


def apply_tier_result(summary: dict, flip: bool = False, policy_path: Path = router.DEFAULT_ROUTING_POLICY_PATH) -> bool:
    """Candidate-tier study: always records eval_status_by_tier; flips tasks[task] only when
    `flip` is requested AND the decision is proven (>= 0.90) AND the task is not one of
    app.pipeline.router.EMPLOYER_FACING_STRONG. Returns whether a flip was written."""
    current_policy = router.load_routing_policy(policy_path)
    return harness_evals.apply_tier_result_to_policy(
        summary, policy_path, current_policy, flip=flip, pinned_purposes=router.EMPLOYER_FACING_STRONG,
    )
