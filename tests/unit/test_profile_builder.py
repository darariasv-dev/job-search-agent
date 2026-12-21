from unittest.mock import patch

from app.workers import intake, profile_builder


def test_mock_extract_profile_draft_empty_resume():
    assert profile_builder.mock_extract_profile_draft("") == {"work_history": [], "education_history": []}


def test_mock_extract_profile_draft_wraps_resume_text():
    draft = profile_builder.mock_extract_profile_draft("python, sql, 5 years experience")
    assert len(draft["work_history"]) == 1
    assert draft["work_history"][0]["description"] == "python, sql, 5 years experience"
    assert draft["work_history"][0]["employer"] is None


def test_save_draft_inserts_unconfirmed_rows(db_conn):
    draft = {
        "work_history": [{"employer": "Acme", "job_title": "Engineer", "is_current": True}],
        "education_history": [{"institution": "State U", "is_current": False}],
    }
    result = profile_builder.save_draft(db_conn, draft)
    assert len(result["work_history_ids"]) == 1
    assert len(result["education_history_ids"]) == 1
    row = db_conn.execute(
        "SELECT * FROM work_history_entries WHERE id = ?", (result["work_history_ids"][0],)
    ).fetchone()
    assert row["confirmed"] == 0
    assert row["source"] == "draft_from_resume"
    assert row["employer"] == "Acme"


def test_build_or_reuse_draft_uses_mock_by_default(db_conn, monkeypatch):
    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    intake.save_answers(db_conn, {"resume_text": "python, sql, distributed systems"})
    with patch("app.workers.profile_builder.llm_extract_profile_draft") as mock_llm:
        profile_builder.build_or_reuse_draft(db_conn)
    mock_llm.assert_not_called()
    rows = db_conn.execute("SELECT COUNT(*) AS c FROM work_history_entries").fetchone()["c"]
    assert rows == 1


def test_build_or_reuse_draft_uses_live_when_flag_set(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    intake.save_answers(db_conn, {"resume_text": "python, sql"})
    fake_draft = {
        "work_history": [{"employer": "Acme", "job_title": "Engineer", "is_current": True}],
        "education_history": [],
    }
    with patch("app.workers.profile_builder.llm_extract_profile_draft", return_value=fake_draft) as mock_llm:
        profile_builder.build_or_reuse_draft(db_conn)
    mock_llm.assert_called_once()


def test_build_or_reuse_draft_requires_resume_text(db_conn):
    try:
        profile_builder.build_or_reuse_draft(db_conn)
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_confirm_work_entry_sets_confirmed_and_source(db_conn):
    draft = {"work_history": [{"employer": "Acme", "job_title": "Engineer", "is_current": True}], "education_history": []}
    result = profile_builder.save_draft(db_conn, draft)
    entry_id = result["work_history_ids"][0]
    profile_builder.confirm_work_entry(db_conn, entry_id, updates={"employer": "Acme Corp"})
    row = db_conn.execute("SELECT * FROM work_history_entries WHERE id = ?", (entry_id,)).fetchone()
    assert row["confirmed"] == 1
    assert row["source"] == "user_entered"
    assert row["employer"] == "Acme Corp"


def test_has_unconfirmed_entries_true_after_draft(db_conn):
    profile_builder.save_draft(db_conn, {"work_history": [{"employer": "Acme", "job_title": "Eng", "is_current": True}], "education_history": []})
    assert profile_builder.has_unconfirmed_entries(db_conn) is True


def test_has_unconfirmed_entries_false_once_confirmed(db_conn):
    result = profile_builder.save_draft(db_conn, {"work_history": [{"employer": "Acme", "job_title": "Eng", "is_current": True}], "education_history": []})
    profile_builder.confirm_work_entry(db_conn, result["work_history_ids"][0])
    assert profile_builder.has_unconfirmed_entries(db_conn) is False


def test_get_confirmed_profile_json_excludes_unconfirmed_entries(db_conn):
    result = profile_builder.save_draft(
        db_conn, {"work_history": [{"employer": "Acme", "job_title": "Eng", "is_current": True}], "education_history": []}
    )
    profile_json = profile_builder.get_confirmed_profile_json(db_conn)
    assert profile_json["work_history"] == []
    profile_builder.confirm_work_entry(db_conn, result["work_history_ids"][0])
    profile_json = profile_builder.get_confirmed_profile_json(db_conn)
    assert len(profile_json["work_history"]) == 1


def test_get_confirmed_profile_json_never_touches_private_preferences(db_conn):
    intake.save_answers(db_conn, {"confidential_note": "need Tue/Thu afternoons flexible"})
    profile_json = profile_builder.get_confirmed_profile_json(db_conn)
    serialized = str(profile_json)
    assert "Tue/Thu" not in serialized
    assert "unannounced" not in serialized.lower()


def test_save_identity_ignores_unknown_keys(db_conn):
    profile_builder.save_identity(db_conn, {"legal_first_name": "Ada", "not_a_real_column": "x"})
    identity = profile_builder.get_identity(db_conn)
    assert identity["legal_first_name"] == "Ada"


def test_missing_identity_fields_reports_required_subset(db_conn):
    missing = profile_builder.missing_identity_fields(db_conn)
    assert set(missing) == set(profile_builder.REQUIRED_IDENTITY_FIELDS)
    profile_builder.save_identity(db_conn, {
        "legal_first_name": "Ada", "legal_last_name": "Example",
        "email": "d@example.com", "phone": "555-1234",
    })
    assert profile_builder.missing_identity_fields(db_conn) == []
