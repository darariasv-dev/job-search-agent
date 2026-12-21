"""app.workers.knockouts: deterministic knock-out pre-scan on form-field mappings, and its
place in form_filler.fill_application (never fills a knock-out field). Offline; the browser,
verification and field mapper are patched at the function boundary."""
from unittest.mock import patch

import pytest

from app.tasks.models import new_id, now_iso
from app.tools import browser_automation
from app.workers import form_filler, knockouts, source_trust, verification


@pytest.mark.parametrize("label,category", [
    ("Will you now or in the future require visa sponsorship?", knockouts.CATEGORY_SPONSORSHIP),
    ("Are you legally authorized to work in the United States?", knockouts.CATEGORY_WORK_AUTHORIZATION),
    ("Do you have 5+ years of product management experience?", knockouts.CATEGORY_YEARS),
    ("How many years of experience do you have with Python?", knockouts.CATEGORY_YEARS),
    ("Do you have a Master's degree in Computer Science?", knockouts.CATEGORY_DEGREE),
    ("Are you able to work onsite 5 days per week in New York?", knockouts.CATEGORY_ONSITE),
    ("Are you willing to relocate to Austin, TX?", knockouts.CATEGORY_RELOCATION),
    ("Do you hold an active TS/SCI clearance?", knockouts.CATEGORY_CLEARANCE),
    ("Are you a U.S. citizen?", knockouts.CATEGORY_CITIZENSHIP),
    ("Highest level of education completed", knockouts.CATEGORY_DEGREE),
    ("Are you currently enrolled as a student?", knockouts.CATEGORY_DEGREE),
    ("Email", None),
    ("LinkedIn profile URL", None),
    ("Why do you want to work here?", None),
])
def test_detect_category(label, category):
    assert knockouts.detect_category(label) == category


def _profile(db_conn, work_authorization="Authorized to work in the US, no sponsorship required.", days="4", relocation="yes"):
    db_conn.execute(
        "INSERT INTO experience_profile (id, work_authorization, max_office_days_per_week, relocation_possible, updated_at) "
        "VALUES ('default', ?, ?, ?, ?)", (work_authorization, days, relocation, now_iso()))
    db_conn.commit()


def _m(label, outcome="auto_filled", value="Yes"):
    return {"field_name": label, "field_label": label, "outcome": outcome, "value": value, "reason": "model"}


def test_authorization_on_file_stays_auto_filled(db_conn):
    _profile(db_conn)
    out = knockouts.apply_knockout_prescan(db_conn, [_m("Will you require visa sponsorship?", value="No"),
                                                     _m("Are you authorized to work in the US?")])
    assert [m["outcome"] for m in out] == ["auto_filled", "auto_filled"]


def test_authorization_without_a_clear_answer_on_file_needs_review(db_conn):
    out = knockouts.apply_knockout_prescan(db_conn, [_m("Will you require visa sponsorship?", value="No")])
    assert out[0]["outcome"] == knockouts.FIELD_OUTCOME_KNOCKOUT_REVIEW and out[0]["value"] is None


def test_model_guesses_on_knockouts_are_pulled_back_for_review(db_conn):
    _profile(db_conn)
    out = knockouts.apply_knockout_prescan(db_conn, [
        _m("Do you have 5+ years of experience?"),
        _m("Are you able to work onsite 5 days per week?"),
        _m("Do you have a Master's degree?"),
        _m("Email", value="me@example.com"),
    ])
    assert [m["outcome"] for m in out[:3]] == [knockouts.FIELD_OUTCOME_KNOCKOUT_REVIEW] * 3
    assert all(m["value"] is None for m in out[:3])
    assert "5+ years" in out[0]["reason"]
    assert "at most 4 office days" in out[1]["reason"]
    assert "answer it yourself" in out[2]["reason"]
    assert out[3]["outcome"] == "auto_filled"


def test_eeo_and_attestation_fields_are_left_alone(db_conn):
    out = knockouts.apply_knockout_prescan(
        db_conn, [_m("Are you a protected veteran or U.S. citizen?", outcome="needs_user_only", value=None)],
        protected_keywords=form_filler._NEEDS_USER_ONLY_KEYWORDS)
    assert out[0]["outcome"] == "needs_user_only"


def test_a_mapper_answer_contradicting_the_profile_is_pulled_back(db_conn):
    _profile(db_conn)
    out = knockouts.apply_knockout_prescan(db_conn, [_m("Will you require visa sponsorship?", value="Yes"),
                                                     _m("Are you authorized to work in the US?", value="No"),
                                                     _m("Are you authorized to work in the US?", outcome="needs_exact_user_answer", value=None)])
    assert [m["outcome"] for m in out] == [knockouts.FIELD_OUTCOME_KNOCKOUT_REVIEW] * 3


def test_a_knockout_the_mock_left_as_user_only_becomes_a_review_item(db_conn):
    # Not EEO/legal: the fail-closed mock's "no confident match" default is upgraded so the
    # package lists it as an unresolved knock-out, not a consent.
    out = knockouts.apply_knockout_prescan(db_conn, [_m("Do you have 3+ years of experience?", outcome="needs_user_only", value=None)],
                                           protected_keywords=form_filler._NEEDS_USER_ONLY_KEYWORDS)
    assert out[0]["outcome"] == knockouts.FIELD_OUTCOME_KNOCKOUT_REVIEW


def test_fill_application_never_fills_a_knockout_field(db_conn):
    listing_id = new_id()
    db_conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'Acme', 'PM', 'https://boards.greenhouse.io/acme/jobs/1', ?, ?, '{}', ?)",
        (listing_id, new_id(), now_iso(), source_trust.SOURCE_VERIFIED_ATS))
    app_id = new_id()
    db_conn.execute("INSERT INTO application_records (id, listing_id, status, created_at, updated_at) VALUES (?, ?, 'prepared', ?, ?)",
                    (app_id, listing_id, now_iso(), now_iso()))
    db_conn.commit()
    snapshot = browser_automation.FormSnapshot(url="u", screenshot_path="x.png", fields=[
        browser_automation.FormField(name="email", label="Email", field_type="email"),
        browser_automation.FormField(name="yoe", label="Do you have 5+ years of experience?", field_type="select"),
    ])
    guessed = [_m("Email", value="me@example.com") | {"field_name": "email"},
               _m("Do you have 5+ years of experience?") | {"field_name": "yoe"}]
    active = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "HTTP 200", now_iso())
    with patch("app.workers.form_filler.verification.verify_listing", return_value=active), \
         patch("app.workers.form_filler.mock_map_form_fields", return_value=guessed), \
         patch("app.workers.form_filler.browser_automation.extract_form_structure", return_value=snapshot), \
         patch("app.workers.form_filler.browser_automation.fill_form", return_value=snapshot) as fill:
        result = form_filler.fill_application(db_conn, app_id)
    filled_values = fill.call_args[0][2]
    assert filled_values == {"email": "me@example.com"}
    assert result["unresolved_count"] == 1
    assert db_conn.execute("SELECT state FROM tasks WHERE goal LIKE ?", (f"%{app_id}%",)).fetchone()["state"] == "waiting_for_user"



@pytest.mark.parametrize("label,value", [
    ("Are you legally authorized to work in the United Kingdom?", "Yes"),   # not the US
    ("Are you eligible to work in Canada?", "Yes"),
    ("Are you authorized to work?", "Yes"),                                   # no country named
    ("Are you able to work in the US without requiring sponsorship?", "No"),  # inverted polarity
    ("Are you authorized to work in the US?", "I am not authorized"),         # hedged free text
    ("Will you require visa sponsorship?", "N/A"),
    ("Will you require visa sponsorship?", "I don't know"),
])
def test_authorization_answers_are_trusted_only_when_exact_and_plainly_phrased(db_conn, label, value):
    _profile(db_conn)
    out = knockouts.apply_knockout_prescan(db_conn, [_m(label, value=value)])
    assert out[0]["outcome"] == knockouts.FIELD_OUTCOME_KNOCKOUT_REVIEW and out[0]["value"] is None


@pytest.mark.parametrize("label", [
    "Do you certify that you have 5+ years of experience?",
    "Do you consent to relocate to our Austin office?",
    "Please attest you hold an active TS/SCI clearance",
])
def test_an_auto_filled_knockout_with_attestation_wording_is_never_filled(db_conn, label):
    out = knockouts.apply_knockout_prescan(db_conn, [_m(label)], protected_keywords=form_filler._NEEDS_USER_ONLY_KEYWORDS)
    assert out[0]["outcome"] == "needs_user_only" and out[0]["value"] is None


def test_an_auto_filled_education_answer_never_reaches_the_form(db_conn):
    out = knockouts.apply_knockout_prescan(db_conn, [_m("Highest level of education completed", value="Bachelor's degree")])
    assert out[0]["outcome"] == knockouts.FIELD_OUTCOME_KNOCKOUT_REVIEW and out[0]["value"] is None
