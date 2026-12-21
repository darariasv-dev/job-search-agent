from app.tools.browser_automation import FormField
from app.workers import answer_library, form_filler

PROFILE = {
    "application_identity": {
        "email": "me@example.com",
        "phone": "555-1234",
        "legal_first_name": "Ada",
        "legal_last_name": "Example",
    },
    "work_history": [],
    "education_history": [],
}


def _classify_one(label, field_type="text"):
    field = FormField(name="f1", label=label, field_type=field_type)
    return form_filler.mock_map_form_fields(PROFILE, [field])[0]


def test_email_field_auto_filled():
    result = _classify_one("Email address")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_AUTO_FILLED
    assert result["value"] == "me@example.com"


def test_phone_field_auto_filled():
    result = _classify_one("Phone number")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_AUTO_FILLED
    assert result["value"] == "555-1234"


def test_first_name_field_auto_filled():
    result = _classify_one("First Name")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_AUTO_FILLED
    assert result["value"] == "Ada"


def test_last_name_field_auto_filled():
    result = _classify_one("Last Name")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_AUTO_FILLED
    assert result["value"] == "Example"


def test_salary_field_needs_exact_answer():
    result = _classify_one("Desired Salary")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER
    assert result["value"] is None


def test_availability_field_needs_exact_answer():
    result = _classify_one("Availability / Start Date")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER


def test_veteran_status_needs_user_only():
    result = _classify_one("Veteran Status")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY
    assert result["value"] is None


def test_disability_status_needs_user_only():
    result = _classify_one("Disability Status")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY


def test_certification_checkbox_needs_user_only():
    result = _classify_one("I certify that the information provided is accurate")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY


def test_signature_field_needs_user_only():
    result = _classify_one("Signature")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY


def test_unrecognized_field_defaults_to_needs_user_only_fail_closed():
    result = _classify_one("Referral source")
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY
    assert result["value"] is None


def test_email_field_needs_user_only_when_identity_missing_email():
    profile = {"application_identity": {}, "work_history": [], "education_history": []}
    field = FormField(name="f1", label="Email address", field_type="text")
    result = form_filler.mock_map_form_fields(profile, [field])[0]
    assert result["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY


def test_apply_answer_library_downgrades_matching_meaning(db_conn):
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_DESIRED_SALARY, "115000", answer_library.SOURCE_USER_PROVIDED
    )
    mappings = [
        {
            "field_name": "salary", "field_label": "Desired Salary",
            "outcome": form_filler.FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER, "value": None,
            "reason": "requires your exact answer", "question_meaning": answer_library.QUESTION_MEANING_DESIRED_SALARY,
        }
    ]
    result = form_filler._apply_answer_library(db_conn, mappings)
    assert result[0]["outcome"] == form_filler.FIELD_OUTCOME_REUSED_APPROVED_ANSWER
    assert result[0]["value"] == "115000"


def test_apply_answer_library_leaves_expired_answer_as_needs_exact(db_conn):
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_EARLIEST_START_DATE, "2020-01-01",
        answer_library.SOURCE_USER_PROVIDED, expires_at="2020-06-01T00:00:00+00:00",
    )
    mappings = [
        {
            "field_name": "start", "field_label": "Start Date",
            "outcome": form_filler.FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER, "value": None,
            "reason": "requires your exact answer", "question_meaning": answer_library.QUESTION_MEANING_EARLIEST_START_DATE,
        }
    ]
    result = form_filler._apply_answer_library(db_conn, mappings)
    assert result[0]["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER
    assert result[0]["value"] is None


def test_apply_answer_library_null_meaning_never_triggers_lookup(db_conn):
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_DESIRED_SALARY, "115000", answer_library.SOURCE_USER_PROVIDED
    )
    mappings = [
        {
            "field_name": "other", "field_label": "Something Else",
            "outcome": form_filler.FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER, "value": None,
            "reason": "requires your exact answer", "question_meaning": None,
        }
    ]
    result = form_filler._apply_answer_library(db_conn, mappings)
    assert result[0]["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_EXACT_USER_ANSWER


def test_apply_answer_library_never_applies_to_needs_user_only(db_conn):
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_DESIRED_SALARY, "115000", answer_library.SOURCE_USER_PROVIDED
    )
    mappings = [
        {
            "field_name": "veteran", "field_label": "Veteran Status",
            "outcome": form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY, "value": None,
            "reason": "matches a legal/EEO keyword", "question_meaning": None,
        }
    ]
    result = form_filler._apply_answer_library(db_conn, mappings)
    assert result[0]["outcome"] == form_filler.FIELD_OUTCOME_NEEDS_USER_ONLY
