"""Release 2 (DECIDE) S2.3: the seven answer-library fields -- typed normalization, saving
through answer_library.save_answer only, required-for-submission marking, and the `onboard`
verb's prompt loop (input() patched; a tmp db, never data/agent.db)."""
from pathlib import Path

import pytest

from app.db.connection import init_db
from app.pipeline import onboarding
from app.workers import answer_library


def _conn(tmp_path):
    return init_db(tmp_path / "pilot.db")


def test_seven_fields_with_four_required_for_submission():
    assert len(onboarding.FIELDS) == 7
    required = [f.meaning for f in onboarding.FIELDS if f.required_for_submission]
    assert required == [
        answer_library.QUESTION_MEANING_CURRENT_RESIDENCE,
        answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY,
        answer_library.QUESTION_MEANING_DESIRED_SALARY,
        answer_library.QUESTION_MEANING_EARLIEST_START_DATE,
    ]
    assert {f.meaning for f in onboarding.FIELDS} == set(answer_library.QUESTION_MEANINGS)


@pytest.mark.parametrize("raw,expected", [
    ("80000-120000", "80000-120000"),
    ("$80,000 - $120,000", "80000-120000"),
    ("80k-120k", "80000-120000"),
    ("prefer to discuss", "prefer to discuss"),
    ("Prefer To Discuss", "prefer to discuss"),
])
def test_salary_is_stored_as_a_range_or_prefer_to_discuss(raw, expected):
    assert onboarding.normalize(answer_library.QUESTION_MEANING_DESIRED_SALARY, raw) == expected


def test_salary_rejects_a_single_number_and_an_inverted_range():
    with pytest.raises(ValueError):
        onboarding.normalize(answer_library.QUESTION_MEANING_DESIRED_SALARY, "100000")
    with pytest.raises(ValueError):
        onboarding.normalize(answer_library.QUESTION_MEANING_DESIRED_SALARY, "120000-80000")


def test_start_date_is_a_date_or_immediately_available_with_no_reason():
    m = answer_library.QUESTION_MEANING_EARLIEST_START_DATE
    assert onboarding.normalize(m, "2026-10-01") == "2026-10-01"
    assert onboarding.normalize(m, "Immediately available") == "immediately available"
    with pytest.raises(ValueError):
        onboarding.normalize(m, "2026-10-01 because my lease ends")
    # planned move date never accepts the start-date-only phrase
    with pytest.raises(ValueError):
        onboarding.normalize(answer_library.QUESTION_MEANING_PLANNED_MOVE_DATE, "immediately available")


def test_current_residence_must_be_city_comma_state():
    """By design: a bare 'yes' must never be accepted again."""
    m = answer_library.QUESTION_MEANING_CURRENT_RESIDENCE
    assert onboarding.normalize(m, "Denver, CO") == "Denver, CO"
    assert onboarding.normalize(m, "Charlotte,NC") == "Charlotte,NC"
    for bad in ("yes", "Denver", "Denver CO", ", CO", "Denver,"):
        with pytest.raises(ValueError, match="City, ST"):
            onboarding.normalize(m, bad)
    with pytest.raises(ValueError):
        onboarding.normalize(answer_library.QUESTION_MEANING_PLANNED_RESIDENCE, "somewhere warm")


def test_work_location_availability_must_name_a_mode():
    m = answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY
    for ok in ("Remote", "hybrid", "On-site", "onsite", "Remote or Hybrid up to 3 days", "Open to on site in Denver"):
        assert onboarding.normalize(m, ok) == ok
    for bad in ("yes", "flexible", "anywhere", "4 days"):
        with pytest.raises(ValueError, match="Remote / Hybrid / On-site"):
            onboarding.normalize(m, bad)


def test_status_counts_only_valid_values_as_ready(tmp_path):
    from app.db.connection import init_db
    conn = init_db(tmp_path / "a.db")
    for meaning, raw in ((answer_library.QUESTION_MEANING_CURRENT_RESIDENCE, "Denver, CO"),
                         (answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY, "Remote or Hybrid up to 3 days"),
                         (answer_library.QUESTION_MEANING_DESIRED_SALARY, "80000-120000"),
                         (answer_library.QUESTION_MEANING_EARLIEST_START_DATE, "2026-10-15")):
        onboarding.save(conn, meaning, raw)
    assert onboarding.status(conn)["submission_ready"] is True
    # A value written around normalize (an older, looser save) is non-empty but invalid.
    answer_library.save_answer(conn, answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY, "yes", answer_library.SOURCE_USER_PROVIDED)
    s = onboarding.status(conn)
    assert s["submission_ready"] is False
    assert answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY in s["invalid"]
    assert answer_library.QUESTION_MEANING_WORK_LOCATION_AVAILABILITY in s["missing_required"]


def test_notice_period_is_whole_days():
    assert onboarding.normalize(answer_library.QUESTION_MEANING_NOTICE_PERIOD, "14") == "14"
    with pytest.raises(ValueError):
        onboarding.normalize(answer_library.QUESTION_MEANING_NOTICE_PERIOD, "two weeks")


def test_save_goes_through_answer_library_and_status_tracks_required(tmp_path):
    conn = _conn(tmp_path)
    assert onboarding.status(conn) == {"answered": 0, "total": 7, "submission_ready": False, "invalid": [],
                                       "missing_required": [f.meaning for f in onboarding.FIELDS if f.required_for_submission]}
    onboarding.save(conn, answer_library.QUESTION_MEANING_CURRENT_RESIDENCE, "Raleigh, NC")
    onboarding.save(conn, answer_library.QUESTION_MEANING_DESIRED_SALARY, "80k-120k")
    row = answer_library.get_approved_answer(conn, answer_library.QUESTION_MEANING_DESIRED_SALARY)
    assert row["answer_value"] == "80000-120000" and row["source"] == answer_library.SOURCE_USER_PROVIDED
    st = onboarding.status(conn)
    assert st["answered"] == 2 and not st["submission_ready"]
    assert answer_library.QUESTION_MEANING_CURRENT_RESIDENCE not in st["missing_required"]


def test_onboard_verb_prompts_each_field_once_and_keeps_current_on_enter(tmp_path):
    from scripts.run_pipeline import run_onboard

    conn = _conn(tmp_path)
    onboarding.save(conn, answer_library.QUESTION_MEANING_NOTICE_PERIOD, "14")
    answers = iter(["Raleigh, NC", "Remote or hybrid up to 3 days", "not a range", "80000-120000",
                    "2026-10-01", "", "", ""])
    result = run_onboard(input_fn=lambda _prompt: next(answers), conn=conn)
    assert result["answered"] == 5  # 4 new + the pre-existing notice period kept on Enter
    assert result["submission_ready"] is True
    assert answer_library.get_approved_answer(conn, answer_library.QUESTION_MEANING_NOTICE_PERIOD)["answer_value"] == "14"
