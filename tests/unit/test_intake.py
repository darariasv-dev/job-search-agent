from app.workers import intake


def test_profile_incomplete_until_required_fields_answered(db_conn):
    assert intake.is_profile_complete(db_conn) is False
    missing_keys = {f["key"] for f in intake.missing_required_fields(db_conn)}
    assert "resume_text" in missing_keys
    assert "industries" not in missing_keys  # optional field, never "missing"


def test_save_answers_completes_profile_and_persists(db_conn):
    intake.save_answers(
        db_conn,
        {
            "resume_text": "python, sql, rest apis",
            "target_titles": "Backend Engineer",
            "seniority": "senior",
            "employment_type": "full-time",
            "state_of_residence": "North Carolina",
            "availability_hours": "standard hours",
            "work_authorization": "US citizen",
        },
    )
    assert intake.is_profile_complete(db_conn) is True
    profile = intake.get_profile(db_conn)
    assert profile.resume_text == "python, sql, rest apis"


def test_confidential_note_goes_to_private_table_only(db_conn):
    intake.save_answers(db_conn, {"confidential_note": "need Tue/Thu afternoons free"})
    profile = intake.get_profile(db_conn)
    assert not hasattr(profile, "confidential_note")
    assert intake.get_private_note(db_conn) == "need Tue/Thu afternoons free"


def test_save_answers_ignores_unknown_keys(db_conn):
    intake.save_answers(db_conn, {"not_a_real_field": "x"})
    # should not raise, and should not create a column error
    assert intake.is_profile_complete(db_conn) is False
