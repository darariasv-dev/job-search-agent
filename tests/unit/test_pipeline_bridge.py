"""Release 3 bridge (2026-09-13): the new pipeline's draft package becomes an old-path
application record through declared writers only, is idempotent, and refuses anything the
gates did not clear (band_unclear only with a recorded per-listing override). Offline."""
import hashlib
from pathlib import Path

from docx import Document

from app.db.connection import init_db
from app.pipeline import bridge, overrides, search_cache
from app.workers import applications
from app.workers.intake import ExperienceProfile

LINK = "https://job-boards.greenhouse.io/acme/jobs/123"
PROFILE = ExperienceProfile(resume_text="x", state_of_residence="CO", max_office_days_per_week="2")


def _docx(path: Path) -> Path:
    d = Document(); d.add_paragraph("SUMMARY"); d.add_paragraph("Owned delivery."); d.save(str(path)); return path


def _store(tmp_path, status, with_package=True):
    cache = search_cache.get_connection(tmp_path / "state.db")
    docx = _docx(tmp_path / "r.docx")
    result = {"canonical_url": LINK, "employer": "Acme", "title": "Solutions Engineer", "status": status, "score": 0.84,
              "gates": [{"name": "3+ years", "passed": True}],
              "requirements": [{"text": "AI agents", "kind": "must", "state": "supported", "fact_ids": ["EXP-003"]},
                               {"text": "CRM", "kind": "preferred", "state": "undocumented", "fact_ids": []}],
              "assessment": {"employer": "Acme", "title": "Solutions Engineer", "location_raw": "Remote", "provider_job_id": "123",
                             "listing_metadata": {"arrangement": "remote", "remote_eligible_locations": ["any"]}},
              "draft_package": ({"resume_path": str(docx), "resume_sha256": hashlib.sha256(docx.read_bytes()).hexdigest()} if with_package else None)}
    search_cache.save_assessment_result(cache, LINK, result)
    return cache


def test_bridge_creates_listing_fit_resume_and_prepared_application_once(tmp_path, monkeypatch):
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "ov.json")
    conn = init_db(tmp_path / "agent.db")
    cache = _store(tmp_path, "apply_with_gaps")
    out = bridge.bridge_package(conn, LINK, cache, PROFILE)
    assert out["status"] == bridge.STATUS_BRIDGED and out["override"] is None
    listing = conn.execute("SELECT * FROM listings WHERE application_link = ?", (LINK,)).fetchone()
    assert listing["employer"] == "Acme" and listing["source_confidence"] == "verified_ats"
    app = applications.get_application(conn, out["application_id"])
    assert app["status"] == applications.STATUS_PREPARED and app["resume_version"] == "v1"
    fit_row = conn.execute("SELECT * FROM fit_assessments WHERE listing_id = ?", (listing["id"],)).fetchone()
    assert fit_row["bucket"] == "application_ready"
    resume = conn.execute("SELECT content FROM resume_versions WHERE listing_id = ?", (listing["id"],)).fetchone()["content"]
    assert "sha256" in resume and "Owned delivery." in resume
    again = bridge.bridge_package(conn, LINK, cache, PROFILE)
    assert again["status"] == bridge.STATUS_ALREADY_BRIDGED and again["application_id"] == out["application_id"]
    assert conn.execute("SELECT COUNT(*) FROM application_records").fetchone()[0] == 1


def test_band_unclear_is_refused_without_an_override_and_bridged_with_one(tmp_path, monkeypatch):
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "ov.json")
    conn = init_db(tmp_path / "agent.db")
    cache = _store(tmp_path, "band_unclear")
    refused = bridge.bridge_package(conn, LINK, cache, PROFILE)
    assert refused["status"] == bridge.STATUS_REFUSED and "override" in refused["reason"]
    overrides.record(LINK, overrides.KIND_YEARS_GATE, reason="user: apply at 2 vs 3 years, this listing only")
    out = bridge.bridge_package(conn, LINK, cache, PROFILE)
    assert out["status"] == bridge.STATUS_BRIDGED and out["override"]["decided_by"] == "user"
    app = applications.get_application(conn, out["application_id"])
    assert "overridden by the user for this listing only" in app["next_action"]


def test_skip_recommended_needs_its_own_override_kind_to_bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "ov.json")
    conn = init_db(tmp_path / "agent.db")
    cache = _store(tmp_path, "skip_recommended")
    assert bridge.bridge_package(conn, LINK, cache, PROFILE)["status"] == bridge.STATUS_REFUSED
    # A years-gate override is a different decision and must not unlock a skip.
    overrides.record(LINK, overrides.KIND_YEARS_GATE, reason="unrelated")
    assert bridge.bridge_package(conn, LINK, cache, PROFILE)["status"] == bridge.STATUS_REFUSED
    overrides.record(LINK, overrides.KIND_SKIP_RECOMMENDED, reason="user: referral, pursue anyway")
    out = bridge.bridge_package(conn, LINK, cache, PROFILE)
    assert out["status"] == bridge.STATUS_BRIDGED and out["override"]["kind"] == overrides.KIND_SKIP_RECOMMENDED
    assert "skip recommendation overridden" in applications.get_application(conn, out["application_id"])["next_action"]


def test_ineligible_or_missing_or_changed_file_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "ov.json")
    conn = init_db(tmp_path / "agent.db")
    assert bridge.bridge_package(conn, LINK, _store(tmp_path, "ineligible"), PROFILE)["status"] == bridge.STATUS_REFUSED
    assert bridge.bridge_package(conn, LINK, _store(tmp_path, "eligible", with_package=False), PROFILE)["status"] == bridge.STATUS_REFUSED
    cache = _store(tmp_path, "eligible")
    Path(tmp_path / "r.docx").write_bytes(b"PK changed")  # file edited after the package was built
    out = bridge.bridge_package(conn, LINK, cache, PROFILE)
    assert out["status"] == bridge.STATUS_REFUSED and "changed since" in out["reason"]
    assert conn.execute("SELECT COUNT(*) FROM application_records").fetchone()[0] == 0


def test_overrides_are_per_listing_and_replace_in_place(tmp_path):
    p = tmp_path / "ov.json"
    overrides.record(LINK, overrides.KIND_YEARS_GATE, reason="first", path=p)
    overrides.record(LINK, overrides.KIND_YEARS_GATE, reason="second", path=p)
    assert len(overrides.load(p)) == 1 and overrides.get(LINK, overrides.KIND_YEARS_GATE, p)["reason"] == "second"
    assert overrides.has_years_gate_override("https://other/link", p) is False
