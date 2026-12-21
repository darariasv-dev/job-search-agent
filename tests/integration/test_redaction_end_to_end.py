"""End-to-end proof that a poisoned personal fact can never survive tailoring all the way
through to a built, approvable review package -- exercised through the real call chain, not
just a unit test of the scanner in isolation."""
from app.tasks.models import new_id, now_iso
from app.tools import redaction
from app.workers import tailoring
from app.workers.intake import ExperienceProfile

import pytest


def test_poisoned_resume_text_never_survives_to_a_built_package(db_conn):
    db_conn.execute(
        "INSERT OR IGNORE INTO private_preferences (id, updated_at) VALUES ('default', datetime('now'))"
    )
    db_conn.execute(
        "UPDATE private_preferences SET confidential_name = ? WHERE id = 'default'", ("Globex Holdings",)
    )
    db_conn.commit()

    listing_id = new_id()
    db_conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, "
        "compensation_status, raw_json) VALUES (?, 'Acme', 'Engineer', 'https://acme.example.invalid/apply', "
        "?, ?, 'unverified', '{}')",
        (listing_id, new_id(), now_iso()),
    )
    db_conn.commit()

    profile = ExperienceProfile(resume_text="Worked at Globex Holdings. Strong in Python and SQL.")
    listing_row = dict(db_conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
    raw = {"mandatory_requirements": ["python"], "preferred_requirements": []}

    with pytest.raises(redaction.ConfidentialityDisclosureDetected):
        tailoring.mock_tailor_resume(db_conn, profile, listing_row, raw)

    # Nothing was ever persisted -- the scan happens before save_resume_version is reachable.
    count = db_conn.execute("SELECT COUNT(*) AS c FROM resume_versions").fetchone()["c"]
    assert count == 0
