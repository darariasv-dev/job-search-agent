"""docs/submission_policy.md (2026-09-13): supervised-first-fill-per-employer replaces the raw
recon count as the sole first-submission gate. Pins: a new employer with no approved
supervised fill is blocked; an approved supervised fill for the SAME employer passes; a
pending_review / rejected / blocked fill does not count; the corpus count still passes as a
secondary signal; the gate is skipped entirely once any submission was ever confirmed."""
import pytest

from app.db.connection import init_db
from app.workers import applications, recon, submission


def _listing(conn, lid, employer, link):
    conn.execute("INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, source_confidence) VALUES (?, ?, 'SE', ?, ?, 'now', 'verified_ats')",
                 (lid, employer, link, "h" + lid))
    conn.commit()


def _fill(conn, app_id, lid, mode, status):
    conn.execute("INSERT INTO form_fill_records (id, application_id, listing_id, platform_domain, listing_source_confidence, mode, status, filled_fields, unresolved_fields, created_at) "
                 "VALUES (?, ?, ?, 'job-boards.greenhouse.io', 'verified_ats', ?, ?, '{}', '[]', 'now')",
                 (f"f-{app_id}-{status}-{mode}", app_id, lid, mode, status))
    conn.commit()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_RECON_TARGET_COUNT", raising=False)
    conn = init_db(tmp_path / "a.db")
    _listing(conn, "L-talk", "Examplesoft", "https://job-boards.greenhouse.io/examplesoft2/jobs/1")
    _listing(conn, "L-acme", "Acme", "https://job-boards.greenhouse.io/acme/jobs/2")
    return conn


def test_new_employer_without_supervised_fill_is_blocked_with_evidence(db):
    gate = recon.first_submission_gate(db, "Examplesoft")
    assert gate["passed"] is False and gate["reason"] == recon.GATE_BLOCKED
    assert gate["employer_supervised_fills"] == 0 and gate["corpus_size"] == 0 and gate["required_corpus"] == 100
    assert "supervised fill" in gate["how_to_clear"]


def test_approved_supervised_fill_for_the_same_employer_passes_and_other_employer_stays_blocked(db):
    app = applications.create_prepared_application(db, "L-talk", "v1")
    _fill(db, app["id"], "L-talk", "supervised", "approved")
    assert recon.first_submission_gate(db, "Examplesoft")["reason"] == recon.GATE_PASSED_EMPLOYER_SUPERVISED_FILL
    assert recon.first_submission_gate(db, "examplesoft")["passed"] is True  # case-insensitive employer match
    assert recon.first_submission_gate(db, "Acme")["passed"] is False


def test_pending_rejected_blocked_or_unattended_fills_do_not_count(db):
    app = applications.create_prepared_application(db, "L-acme", "v1")
    for mode, status in (("supervised", "pending_review"), ("supervised", "rejected"), ("supervised", "blocked_captcha"), ("unattended", "approved")):
        _fill(db, app["id"], "L-acme", mode, status)
    assert recon.employer_supervised_fill_count(db, "Acme") == 0
    assert recon.first_submission_gate(db, "Acme")["passed"] is False


def test_corpus_count_remains_a_secondary_signal(db, monkeypatch):
    monkeypatch.setenv("AGENT_RECON_TARGET_COUNT", "2")
    assert recon.first_submission_gate(db, "Acme")["passed"] is False
    monkeypatch.setattr(recon, "corpus_size", lambda conn: 2)
    gate = recon.first_submission_gate(db, "Acme")
    assert gate["passed"] is True and gate["reason"] == recon.GATE_PASSED_CORPUS and gate["corpus_size"] == 2


def test_submit_application_reports_the_gate_and_builds_nothing_when_blocked(db, monkeypatch):
    app = applications.create_prepared_application(db, "L-talk", "v1")
    db.execute("UPDATE application_records SET status = 'approved' WHERE id = ?", (app["id"],))
    db.commit()
    monkeypatch.setattr(submission, "build_package_dict", lambda *a, **k: pytest.fail("nothing may be built while the gate blocks"))
    out = submission.submit_application(db, app["id"])
    assert out["status"] == recon.GATE_BLOCKED and out["employer"] == "Examplesoft" and out["employer_supervised_fills"] == 0


def test_gate_is_skipped_once_any_submission_was_ever_confirmed(db, monkeypatch):
    other = applications.create_prepared_application(db, "L-acme", "v1")
    db.execute("UPDATE application_records SET status = 'submitted_confirmed' WHERE id = ?", (other["id"],))
    db.commit()
    assert submission.any_submission_ever_confirmed(db) is True
    app = applications.create_prepared_application(db, "L-talk", "v1")
    db.execute("UPDATE application_records SET status = 'approved' WHERE id = ?", (app["id"],))
    db.commit()
    called = {}
    def fake_build(conn, application_id):
        called["built"] = True
        raise RuntimeError("stop here -- past the gate")
    monkeypatch.setattr(submission, "build_package_dict", fake_build)
    with pytest.raises(RuntimeError, match="past the gate"):
        submission.submit_application(db, app["id"])
    assert called["built"] is True
