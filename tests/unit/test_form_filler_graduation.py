from app.tasks.models import new_id, now_iso
from app.workers import form_filler, source_trust


def _insert_record(conn, mode, status, source_confidence):
    conn.execute(
        """
        INSERT INTO listings (
            id, employer, title, application_link, content_hash, created_at, raw_json, source_confidence
        ) VALUES (?, 'E', 'T', 'https://example.com', ?, ?, '{}', ?)
        """,
        (new_id(), new_id(), now_iso(), source_confidence),
    )
    listing_id = conn.execute("SELECT id FROM listings ORDER BY rowid DESC LIMIT 1").fetchone()["id"]
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, created_at, updated_at) VALUES (?, ?, 'prepared', ?, ?)",
        (new_id(), listing_id, now_iso(), now_iso()),
    )
    app_id = conn.execute("SELECT id FROM application_records ORDER BY rowid DESC LIMIT 1").fetchone()["id"]
    conn.execute(
        """
        INSERT INTO form_fill_records (
            id, application_id, listing_id, platform_domain, listing_source_confidence,
            mode, status, filled_fields, unresolved_fields, created_at
        ) VALUES (?, ?, ?, 'example.com', ?, ?, ?, '{}', '[]', ?)
        """,
        (new_id(), app_id, listing_id, source_confidence, mode, status, now_iso()),
    )
    conn.commit()


def test_should_run_unattended_false_below_threshold(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "3")
    for _ in range(2):
        _insert_record(db_conn, "supervised", "approved", source_trust.SOURCE_VERIFIED_ATS)
    assert form_filler.should_run_unattended(db_conn) is False


def test_should_run_unattended_true_at_threshold(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "3")
    for _ in range(3):
        _insert_record(db_conn, "supervised", "approved", source_trust.SOURCE_VERIFIED_ATS)
    assert form_filler.should_run_unattended(db_conn) is True


def test_unapproved_supervised_fills_never_count(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "2")
    for _ in range(5):
        _insert_record(db_conn, "supervised", "pending_review", source_trust.SOURCE_VERIFIED_ATS)
    assert form_filler.should_run_unattended(db_conn) is False


def test_employer_domain_unverified_never_counts_regardless_of_volume(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "2")
    for _ in range(50):
        _insert_record(db_conn, "supervised", "approved", source_trust.SOURCE_EMPLOYER_UNVERIFIED)
    assert form_filler.should_run_unattended(db_conn) is False


def test_unattended_mode_fills_never_count_toward_graduation(db_conn, monkeypatch):
    monkeypatch.setenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", "2")
    for _ in range(10):
        _insert_record(db_conn, "unattended", "approved", source_trust.SOURCE_VERIFIED_ATS)
    assert form_filler.should_run_unattended(db_conn) is False


def test_default_threshold_is_thirty(monkeypatch):
    monkeypatch.delenv("AGENT_FORM_FILL_SUPERVISED_THRESHOLD", raising=False)
    assert form_filler._supervised_threshold() == 30
