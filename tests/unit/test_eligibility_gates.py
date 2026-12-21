from app.pipeline import eligibility_gates


def test_classify_clearance_none_when_absent():
    assert eligibility_gates.classify_clearance_requirement("We build great software.") is None


def test_classify_clearance_active_clearance_is_hard_requirement():
    text = "Candidate must have an active Top Secret clearance to be considered."
    result = eligibility_gates.classify_clearance_requirement(text)
    assert result is not None
    assert result["must_currently_hold"] is True


def test_classify_clearance_must_currently_hold_phrasing():
    text = "You must currently hold a DoD security clearance."
    result = eligibility_gates.classify_clearance_requirement(text)
    assert result["must_currently_hold"] is True


def test_classify_clearance_eligible_to_obtain_is_soft_requirement():
    text = "Must be able to obtain a security clearance if required."
    result = eligibility_gates.classify_clearance_requirement(text)
    assert result is not None
    assert result["must_currently_hold"] is False


def test_classify_clearance_ts_sci_marker():
    result = eligibility_gates.classify_clearance_requirement("Active TS/SCI required.")
    assert result["must_currently_hold"] is True


def test_classify_citizenship_none_when_absent():
    assert eligibility_gates.classify_citizenship_requirement("Great benefits and PTO.") is None


def test_classify_citizenship_must_be_us_citizen():
    result = eligibility_gates.classify_citizenship_requirement("Applicants must be a US citizen.")
    assert result is not None
    assert "citizen" in result["matched_text"].lower()


def test_classify_citizenship_required_phrasing():
    result = eligibility_gates.classify_citizenship_requirement("US Citizenship is required for this role.")
    assert result is not None
