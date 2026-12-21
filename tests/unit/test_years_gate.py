from app.pipeline.years_gate import (
    BAND_UNCLEAR_YEARS_GAP,
    BAND_UNCLEAR_YEARS_REQUIRED,
    INELIGIBLE_YEARS_THRESHOLD,
    classify_gate,
    compute_candidate_years,
    evaluate_years_gate,
)

# A made-up corpus in the persisted shape (data/approved_experience_
# facts.json): all dated facts are role="Solutions Engineer" -- a family-B (not family-A)
# core-role title as of taxonomy v3, 2020-2022. pm_titled_years (family A) is 0;
# engineer_titled_years (family B) is 2, under a strict, code-driven (not prose-asserted)
# accounting.
REAL_SHAPED_FACTS = [
    {"display_id": "EXP-001", "employer": "Initech", "role": "Solutions Engineer", "start_date": "2020", "end_date": "2022"},
    {"display_id": "EXP-002", "employer": "Initech", "role": "Solutions Engineer", "start_date": "2020", "end_date": "2022"},
    {"display_id": "EXP-006", "employer": "Initech", "role": "Solutions Engineer", "start_date": None, "end_date": None},
]

PM_TITLED_FACTS = [
    {"display_id": "EXP-101", "employer": "Acme", "role": "Associate Product Manager", "start_date": "2019", "end_date": "2022"},
]


def test_classify_gate_extracts_years_required():
    assert classify_gate("5+ years of experience with data structures") == {"years_required": 5, "counts_adjacent": False}


def test_classify_gate_detects_adjacent_wording():
    gate = classify_gate("3+ years of product management or closely related experience")
    assert gate["years_required"] == 3
    assert gate["counts_adjacent"] is True


def test_classify_gate_returns_none_when_no_years_pattern():
    assert classify_gate("Strong communication skills") is None


def test_compute_candidate_years_deduplicates_by_role_span_and_labels_by_family():
    result = compute_candidate_years(REAL_SHAPED_FACTS)
    assert result["pm_titled_years"] == 0.0
    assert result["engineer_titled_years"] == 2.0  # 2020-2022, counted once despite 2 dated facts + 1 undated
    assert result["adjacent_years"] == 0.0
    assert result["pm_titled_fact_ids"] == []
    assert set(result["engineer_titled_fact_ids"]) == {"EXP-001", "EXP-002"}  # EXP-006 excluded (no start_date)


def test_compute_candidate_years_merges_overlapping_spans_instead_of_summing():
    """Section B1 correction (2026-09-12, user-reported): two facts describing the SAME
    24-month span -- under different employer/statement text, not an identical tuple, so the
    old exact-tuple dedup would NOT have caught this -- must union to 2.0 years, never sum to
    4.0. Interval union, not per-fact summation, is what compute_candidate_years must do."""
    facts = [
        {"display_id": "EXP-201", "employer": "Initech", "role": "Solutions Engineer", "start_date": "2020", "end_date": "2022"},
        {"display_id": "EXP-202", "employer": "Initech Inc.", "role": "Solutions Engineer (Platform)", "start_date": "2020", "end_date": "2022"},
    ]
    result = compute_candidate_years(facts)
    assert result["engineer_titled_years"] == 2.0
    assert set(result["engineer_titled_fact_ids"]) == {"EXP-201", "EXP-202"}


def test_compute_candidate_years_unions_partially_overlapping_spans():
    """Two spans that only partially overlap (2019-2021 and 2020-2022) union to the real
    3-year total (2019-2022), not the naive 4-year sum of their individual lengths."""
    facts = [
        {"display_id": "EXP-301", "employer": "Acme", "role": "Solutions Engineer", "start_date": "2019", "end_date": "2021"},
        {"display_id": "EXP-302", "employer": "Acme", "role": "Solutions Engineer", "start_date": "2020", "end_date": "2022"},
    ]
    result = compute_candidate_years(facts)
    assert result["engineer_titled_years"] == 3.0


def test_compute_candidate_years_counts_a_pm_titled_role_separately():
    result = compute_candidate_years(PM_TITLED_FACTS)
    assert result["pm_titled_years"] == 3.0
    assert result["engineer_titled_years"] == 0.0
    assert result["adjacent_years"] == 0.0


def test_years_gate_2plus_passes_as_direct_family_b_evidence():
    """A family-B posting ('family="B"') treats the real corpus's "Solutions Engineer" years
    as DIRECT evidence, not merely adjacent -- taxonomy v3's whole point."""
    gate = classify_gate("2+ years of engineering experience")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years, family="B")
    assert result["passed"] is True
    assert result["evidence"] == "engineer_titled"
    assert result["fact_ids"] == ["EXP-001", "EXP-002"]


def test_years_gate_2plus_fails_as_family_a_posting_without_adjacent_wording():
    """The SAME real facts, evaluated against a family-A (PM) posting with no 'or related'
    wording, correctly find 0 direct PM-titled years -- family matters."""
    gate = classify_gate("2+ years of product management experience required")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years, family="A")
    assert result["passed"] is False
    assert result["evidence"] == "pm_titled"


def test_years_gate_2plus_passes_as_family_a_posting_with_adjacent_wording():
    gate = classify_gate("2+ years of product experience or related background")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years, family="A")
    assert result["passed"] is True
    assert result["evidence"] == "adjacent"
    assert result["fact_ids"] == ["EXP-001", "EXP-002"]


def test_years_gate_3plus_fails_without_adjacent_wording():
    """No 'or related/adjacent' wording -- only PM-titled years count, which is 0 for this
    candidate's real fact shape when evaluated against a family-A posting."""
    gate = classify_gate("3+ years of product management experience required")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years, family="A")
    assert result["passed"] is False
    assert result["evidence"] == "pm_titled"


def test_years_gate_3plus_passes_for_a_real_pm_titled_candidate():
    gate = classify_gate("3+ years of product management experience required")
    candidate_years = compute_candidate_years(PM_TITLED_FACTS)
    result = evaluate_years_gate(gate, candidate_years, family="A")
    assert result["passed"] is True
    assert result["evidence"] == "pm_titled"


def test_years_gate_5plus_is_ineligible_outright():
    assert INELIGIBLE_YEARS_THRESHOLD == 4
    gate = classify_gate("5+ years of experience working with data structures, taxonomy, or data governance")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years)
    assert result["passed"] is False
    assert "unmeetable" in result["reason"]


def test_years_gate_8plus_is_ineligible_outright():
    gate = classify_gate("8-10+ years of product management experience")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years)
    assert result["passed"] is False
    assert "unmeetable" in result["reason"]


def test_years_gate_never_asserts_a_number_without_fact_ids():
    """Every gate evaluation must carry the fact IDs it counted -- never a bare number."""
    gate = classify_gate("2+ years or related experience")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years, family="B")
    assert result["fact_ids"]
    assert all(fid.startswith("EXP-") for fid in result["fact_ids"])


def test_years_gate_3required_2computed_is_band_unclear_not_a_hard_fail():
    """Policy v2: a 3-year requirement with the candidate's
    effective computed years landing at exactly one year short is neither auto-rejected nor
    auto-passed -- it clears the hard gate (passed=True, so the posting still reaches a real
    assessment) but is flagged band_unclear=True so app.pipeline.stages._build_assessment can
    keep it out of a plain "eligible" status."""
    assert BAND_UNCLEAR_YEARS_REQUIRED == 3
    assert BAND_UNCLEAR_YEARS_GAP == 1
    gate = classify_gate("3+ years of experience in a customer-facing, technical role")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)  # engineer_titled_years == 2.0
    result = evaluate_years_gate(gate, candidate_years, family="B")
    assert result["passed"] is True
    assert result["band_unclear"] is True
    assert result["candidate_years"] == 2.0


def test_years_gate_3required_1computed_is_a_hard_fail_not_band_unclear():
    """The band_unclear exception is scoped to EXACTLY one year short of a 3-year
    requirement -- a two-year gap still hard-fails, same as before this policy existed."""
    one_year_facts = [
        {"display_id": "EXP-201", "employer": "Acme", "role": "Solutions Engineer", "start_date": "2021", "end_date": "2022"},
    ]
    gate = classify_gate("3+ years of experience in a customer-facing, technical role")
    candidate_years = compute_candidate_years(one_year_facts)
    result = evaluate_years_gate(gate, candidate_years, family="B")
    assert result["passed"] is False
    assert result["band_unclear"] is False


def test_years_gate_3required_3computed_via_adjacent_is_a_clean_pass_not_band_unclear():
    """Reaching exactly the requirement (not one short) through adjacent-wording credit is a
    real, clean pass -- band_unclear never fires when the candidate actually meets the bar."""
    facts_with_adjacent = REAL_SHAPED_FACTS + [
        {"display_id": "EXP-301", "employer": "Initech", "role": "Support Specialist (Intern)", "start_date": "2017", "end_date": "2018"},
    ]
    gate = classify_gate("3+ years of experience in a customer-facing role, or related")
    candidate_years = compute_candidate_years(facts_with_adjacent)
    result = evaluate_years_gate(gate, candidate_years, family="B")
    assert result["passed"] is True
    assert result["band_unclear"] is False
    assert result["candidate_years"] == 3.0


def test_years_gate_4plus_ineligible_outright_carries_band_unclear_false():
    """Every evaluate_years_gate return path -- ineligible-outright, band_unclear, and the
    ordinary pass/fail -- carries a band_unclear key, never an inconsistent dict shape."""
    gate = classify_gate("5+ years of experience")
    candidate_years = compute_candidate_years(REAL_SHAPED_FACTS)
    result = evaluate_years_gate(gate, candidate_years)
    assert result["band_unclear"] is False
