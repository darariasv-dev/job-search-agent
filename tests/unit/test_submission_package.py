import json

import pytest

from app.tasks.models import new_id, now_iso
from app.tools import redaction
from app.workers import applications, submission


def _make_full_application(conn, resume_content="Tailored resume text", filled_fields=None, unresolved=None):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, requisition_id, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'Acme', 'Engineer', 'REQ-1', 'https://boards.greenhouse.io/acme/jobs/1', ?, ?, '{}', 'verified_ats')",
        (listing_id, new_id(), now_iso()),
    )
    app_id = new_id()
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, created_at, updated_at) VALUES (?, ?, 'prepared', ?, ?)",
        (app_id, listing_id, now_iso(), now_iso()),
    )
    conn.execute(
        "INSERT INTO resume_versions (id, listing_id, version_label, content, created_at) VALUES (?, ?, 'v1', ?, ?)",
        (new_id(), listing_id, resume_content, now_iso()),
    )
    fill_id = new_id()
    conn.execute(
        """
        INSERT INTO form_fill_records (
            id, application_id, listing_id, platform_domain, listing_source_confidence,
            mode, status, filled_fields, unresolved_fields, created_at
        ) VALUES (?, ?, ?, 'boards.greenhouse.io', 'verified_ats', 'supervised', 'approved', ?, ?, ?)
        """,
        (
            fill_id, app_id, listing_id,
            json.dumps(filled_fields or {"Email": "me@example.com"}),
            json.dumps(unresolved or []),
            now_iso(),
        ),
    )
    conn.execute(
        """
        INSERT INTO fit_assessments (
            id, listing_id, listing_content_hash, mandatory_requirements, preferred_requirements,
            experience_fit, work_arrangement_fit, schedule_fit, compensation_fit, bucket,
            open_questions, created_at
        ) VALUES (?, ?, 'h', '[]', '[]', '{}', '{}', '{}', '{}', 'application_ready', '[]', ?)
        """,
        (new_id(), listing_id, now_iso()),
    )
    conn.commit()
    return app_id, listing_id


def test_compute_package_hash_is_stable_for_same_content():
    d1 = submission._canonical_package_dict("E", "T", None, "url", "resume", None, [{"field_name": "a", "value": "1"}], [], [])
    d2 = submission._canonical_package_dict("E", "T", None, "url", "resume", None, [{"field_name": "a", "value": "1"}], [], [])
    assert submission.compute_package_hash(d1) == submission.compute_package_hash(d2)


def test_compute_package_hash_changes_when_answer_changes():
    d1 = submission._canonical_package_dict("E", "T", None, "url", "resume", None, [{"field_name": "a", "value": "1"}], [], [])
    d2 = submission._canonical_package_dict("E", "T", None, "url", "resume", None, [{"field_name": "a", "value": "2"}], [], [])
    assert submission.compute_package_hash(d1) != submission.compute_package_hash(d2)


def test_build_package_dict_pulls_resume_answers_and_fit(db_conn):
    app_id, listing_id = _make_full_application(db_conn)
    built = submission.build_package_dict(db_conn, app_id)
    assert built["canonical"]["employer"] == "Acme"
    assert built["canonical"]["resume_content"] == "Tailored resume text"
    assert built["canonical"]["answers"] == [{"field_name": "Email", "field_label": "Email", "value": "me@example.com"}]
    assert built["fit_summary"]["bucket"] == "application_ready"


def test_build_package_dict_separates_consents_from_unresolved(db_conn):
    unresolved = [
        {"field_name": "vet", "field_label": "Veteran Status", "reason_category": "needs_user_only", "question": "q"},
        {"field_name": "sal", "field_label": "Desired Salary", "reason_category": "needs_exact_user_answer", "question": "q"},
    ]
    app_id, listing_id = _make_full_application(db_conn, unresolved=unresolved)
    built = submission.build_package_dict(db_conn, app_id)
    assert built["canonical"]["consents"] == [{"question": "Veteran Status", "decision": None}]
    assert len(built["unresolved_items"]) == 1
    assert built["unresolved_items"][0]["field_label"] == "Desired Salary"


def test_build_and_present_package_transitions_prepared_to_awaiting_approval(db_conn):
    app_id, listing_id = _make_full_application(db_conn)
    package_id = submission.build_and_present_package(db_conn, app_id)
    app = applications.get_application(db_conn, app_id)
    assert app["status"] == "awaiting_approval"
    assert app["approved_package_id"] == package_id


def test_build_and_present_package_invalidates_existing_approval(db_conn):
    app_id, listing_id = _make_full_application(db_conn)
    first_package = submission.build_and_present_package(db_conn, app_id)
    applications.approve(db_conn, app_id, first_package)
    assert applications.get_application(db_conn, app_id)["status"] == "approved"

    second_package = submission.build_and_present_package(db_conn, app_id)
    app = applications.get_application(db_conn, app_id)
    assert app["status"] == "awaiting_approval"
    assert second_package != first_package


def test_build_and_present_package_creates_new_row_each_time_audit_trail(db_conn):
    app_id, listing_id = _make_full_application(db_conn)
    p1 = submission.build_and_present_package(db_conn, app_id)
    p2 = submission.build_and_present_package(db_conn, app_id)
    assert p1 != p2
    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM application_packages WHERE application_id = ?", (app_id,)
    ).fetchone()["c"]
    assert count == 2


def test_get_latest_package_returns_most_recent(db_conn):
    app_id, listing_id = _make_full_application(db_conn)
    submission.build_and_present_package(db_conn, app_id)
    p2 = submission.build_and_present_package(db_conn, app_id)
    latest = submission.get_latest_package(db_conn, app_id)
    assert latest["id"] == p2


def test_build_package_dict_blocks_on_confidentiality_denylist_hit(db_conn):
    """Mandatory, fail-closed, last-line gate: a poisoned answer value must never survive
    into a built review package, even though nothing upstream flagged it."""
    app_id, listing_id = _make_full_application(
        db_conn, filled_fields={"Notes": "Currently finishing a project under NDA"}
    )
    with pytest.raises(redaction.ConfidentialityDisclosureDetected):
        submission.build_package_dict(db_conn, app_id)


def test_build_and_present_package_blocks_on_confidentiality_denylist_hit(db_conn):
    app_id, listing_id = _make_full_application(db_conn, resume_content="I certify my stealth project shipped")
    with pytest.raises(redaction.ConfidentialityDisclosureDetected):
        submission.build_and_present_package(db_conn, app_id)
    count = db_conn.execute(
        "SELECT COUNT(*) AS c FROM application_packages WHERE application_id = ?", (app_id,)
    ).fetchone()["c"]
    assert count == 0
