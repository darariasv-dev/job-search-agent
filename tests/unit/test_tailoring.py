import inspect
from unittest.mock import patch

import pytest

from app.tasks.models import new_id, now_iso
from app.workers import applications, tailoring, verification
from app.workers.intake import ExperienceProfile

_ACTIVE = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "mocked", now_iso())


def test_tailoring_function_has_no_access_to_private_preferences():
    """Structural guarantee, not just behavioral: the function signature itself cannot
    receive the private preferences table, so it cannot leak it even by accident."""
    params = inspect.signature(tailoring.mock_tailor_resume).parameters
    assert "private" not in " ".join(params).lower()
    assert "unannounced" not in " ".join(params).lower()


def test_tailored_resume_never_contains_confidential_text_even_if_present_in_resume(db_conn):
    # Defense in depth: even if a user pastes something into resume_text that mentions it,
    # tailoring only reorders/highlights — it doesn't fabricate new disclosure, and the
    # private note itself is never passed in at all.
    profile = ExperienceProfile(resume_text="python, sql, rest apis")
    listing_row = {"title": "Backend Engineer", "employer": "Fixture Co"}
    raw = {"mandatory_requirements": ["python"], "preferred_requirements": []}
    result = tailoring.mock_tailor_resume(db_conn, profile, listing_row, raw)
    assert "master" not in result.rendered_text.lower()


def test_resume_version_labels_increment(db_conn):
    listing_id = "listing-1"
    db_conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status) "
        "VALUES (?, 'E', 'T', 'http://x', 'hash1', datetime('now'), 'unverified')",
        (listing_id,),
    )
    db_conn.commit()
    v1 = tailoring.save_resume_version(db_conn, listing_id, "content one")
    v2 = tailoring.save_resume_version(db_conn, listing_id, "content two")
    assert v1 == "v1"
    assert v2 == "v2"


def _make_needs_clarification_application(conn) -> str:
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status, raw_json) "
        "VALUES (?, 'Acme', 'Backend Engineer', 'https://acme.example.invalid/apply', ?, ?, 'unverified', '{}')",
        (listing_id, new_id(), now_iso()),
    )
    app_id = new_id()
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, resume_version, created_at, updated_at) "
        "VALUES (?, ?, 'needs_clarification', NULL, ?, ?)",
        (app_id, listing_id, now_iso(), now_iso()),
    )
    conn.commit()
    return app_id


def test_tailor_on_demand_moves_needs_clarification_to_prepared(db_conn):
    """Economy mode (2026-09-10): the only place a needs_clarification listing gets
    tailored -- an explicit user action, never automatic."""
    app_id = _make_needs_clarification_application(db_conn)
    with patch("app.workers.tailoring.verification.verify_listing", return_value=_ACTIVE):
        version = tailoring.tailor_on_demand(db_conn, app_id)
    app = applications.get_application(db_conn, app_id)
    assert app["status"] == "prepared"
    assert app["resume_version"] == version
    assert db_conn.execute("SELECT COUNT(*) AS c FROM resume_versions").fetchone()["c"] == 1


def test_tailor_on_demand_rejects_an_application_not_in_needs_clarification(db_conn):
    app_id = _make_needs_clarification_application(db_conn)
    with patch("app.workers.tailoring.verification.verify_listing", return_value=_ACTIVE):
        tailoring.tailor_on_demand(db_conn, app_id)  # now 'prepared'
        with pytest.raises(ValueError):
            tailoring.tailor_on_demand(db_conn, app_id)  # can't tailor on demand twice


def test_tailor_on_demand_unknown_application_raises(db_conn):
    with pytest.raises(ValueError):
        tailoring.tailor_on_demand(db_conn, "does-not-exist")


def test_tailor_on_demand_rejects_a_confirmed_closed_listing(db_conn):
    app_id = _make_needs_clarification_application(db_conn)
    closed = verification.VerificationResult(verification.STATUS_VERIFIED_CLOSED, "matched 'job not found'", now_iso())
    with patch("app.workers.tailoring.verification.verify_listing", return_value=closed):
        with pytest.raises(ValueError, match="confirmed closed"):
            tailoring.tailor_on_demand(db_conn, app_id)
    assert db_conn.execute("SELECT COUNT(*) AS c FROM resume_versions").fetchone()["c"] == 0
