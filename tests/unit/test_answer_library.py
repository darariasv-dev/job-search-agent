import pytest

from app.workers import answer_library


def test_save_and_get_roundtrip(db_conn):
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_DESIRED_SALARY, "110000", answer_library.SOURCE_USER_PROVIDED
    )
    result = answer_library.get_approved_answer(db_conn, answer_library.QUESTION_MEANING_DESIRED_SALARY)
    assert result["answer_value"] == "110000"
    assert result["source"] == answer_library.SOURCE_USER_PROVIDED


def test_save_answer_rejects_unknown_meaning(db_conn):
    with pytest.raises(answer_library.UnknownQuestionMeaning):
        answer_library.save_answer(db_conn, "some_random_meaning_not_in_enum", "x", answer_library.SOURCE_USER_PROVIDED)


def test_new_save_supersedes_old_one(db_conn):
    first = answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_NOTICE_PERIOD, "14", answer_library.SOURCE_USER_PROVIDED
    )
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_NOTICE_PERIOD, "30", answer_library.SOURCE_USER_PROVIDED
    )
    current = answer_library.get_approved_answer(db_conn, answer_library.QUESTION_MEANING_NOTICE_PERIOD)
    assert current["answer_value"] == "30"
    old_row = db_conn.execute("SELECT superseded_by FROM approved_answers WHERE id = ?", (first,)).fetchone()
    assert old_row["superseded_by"] is not None
    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM approved_answers WHERE question_meaning = ?",
        (answer_library.QUESTION_MEANING_NOTICE_PERIOD,),
    ).fetchone()["c"]
    assert count == 2  # both rows preserved, never mutated in place


def test_expired_answer_is_excluded(db_conn):
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_EARLIEST_START_DATE, "2020-01-01",
        answer_library.SOURCE_USER_PROVIDED, expires_at="2020-06-01T00:00:00+00:00",
    )
    result = answer_library.get_approved_answer(db_conn, answer_library.QUESTION_MEANING_EARLIEST_START_DATE)
    assert result is None


def test_get_approved_answer_unknown_meaning_returns_none_not_raise(db_conn):
    assert answer_library.get_approved_answer(db_conn, "not_a_real_meaning") is None


def test_current_and_planned_residence_are_distinct_meanings(db_conn):
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_CURRENT_RESIDENCE, "Denver, CO", answer_library.SOURCE_APPLICATION_IDENTITY
    )
    answer_library.save_answer(
        db_conn, answer_library.QUESTION_MEANING_PLANNED_RESIDENCE, "Charlotte, NC", answer_library.SOURCE_USER_PROVIDED
    )
    current = answer_library.get_approved_answer(db_conn, answer_library.QUESTION_MEANING_CURRENT_RESIDENCE)
    planned = answer_library.get_approved_answer(db_conn, answer_library.QUESTION_MEANING_PLANNED_RESIDENCE)
    assert current["answer_value"] == "Denver, CO"
    assert planned["answer_value"] == "Charlotte, NC"
