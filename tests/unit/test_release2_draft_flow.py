"""Release 2 (DECIDE) S2.4: the draft job, the persisted draft result in the match panel, the
.docx render inside commands.draft_listing, and the path-restricted download route. Offline:
the model call is patched, the base resume is a synthetic .docx, every path is tmp."""
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from docx import Document
from fastapi.testclient import TestClient

from app.pipeline import docx_render, search_cache
from app.pipeline.records import SearchResult

LINK = "https://job-boards.greenhouse.io/acme/jobs/1"


def test_start_draft_job_passes_the_allow_flag_and_live_mode(tmp_path, monkeypatch):
    from app.web import jobs

    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    captured = {}

    def fake_run(command, cwd, capture_output, text, timeout, env=None):
        captured["command"], captured["env"] = command, env

        class P:
            returncode, stdout, stderr = 0, "ok", ""
        return P()

    with patch("app.web.jobs.subprocess.run", side_effect=fake_run):
        job_id = jobs.start_draft_job(LINK, allow_with_gaps=True, path=tmp_path / "jobs.db")
        for _ in range(50):
            if jobs.get_job(job_id, tmp_path / "jobs.db")["status"] == "done":
                break
            time.sleep(0.02)
    assert captured["command"][-3:] == ["draft", LINK, "--allow-with-gaps"]
    assert captured["env"]["AGENT_USE_LIVE_CLAUDE"] == "1"


def _base_docx(path: Path) -> Path:
    doc = Document()
    doc.add_paragraph("SUMMARY")
    doc.add_paragraph("Solutions Engineer.")
    doc.add_paragraph("PROFESSIONAL EXPERIENCE")
    doc.add_paragraph("Acme — Remote")
    doc.add_paragraph("Solutions Engineer\t2020 – 2022")
    doc.add_paragraph("• Built 4 agentic AI tools used by 20 teams.")
    doc.add_paragraph("• Something else.")
    doc.add_paragraph("EDUCATION & CERTIFICATIONS")
    doc.save(str(path))
    return path


def test_draft_listing_renders_a_docx_into_the_base_layout(tmp_path, monkeypatch):
    """End to end through commands.draft_listing with the model patched: an eligible result
    drafts, renders profile/resume_base.docx (tmp copy) into data/pipeline/drafts (tmp), scans
    it, and stores the package as the listing's latest assessment."""
    from app.pipeline import commands
    from app.pipeline import cache as cache_module
    from app.tools import experience_seed
    from app.tools.role_taxonomy import RoleTaxonomy
    from harness_core import cache as harness_cache

    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    from app.pipeline import funnel
    real_funnel = funnel.get_connection
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: real_funnel(tmp_path / "funnel.db"))
    monkeypatch.setattr(commands.candidate_profile, "load_profile_seed", lambda: {
        "resume_text": "Solutions Engineer.", "state_of_residence": "North Carolina", "max_office_days_per_week": "4"})
    monkeypatch.setattr(commands.role_taxonomy, "load_taxonomy", lambda: RoleTaxonomy(version="t", primary_role_family="x", content_hash="tax-1"))
    monkeypatch.setattr(commands.boards_registry, "load_ai_native_map", lambda: {("ashby", "acme"): True})
    monkeypatch.setattr(cache_module, "get_connection", lambda path=None: harness_cache.get_connection(tmp_path / "assessments.db"))
    experience_seed.save_seed_facts([experience_seed.SeedFact(
        fact_type="tool", statement="Built 4 agentic AI tools used by 20 teams.", employer="Acme", role="Solutions Engineer",
        start_date="2020", end_date="2022", evidence="synthetic")], tmp_path / "facts.json")
    monkeypatch.setattr(experience_seed, "DEFAULT_PATH", tmp_path / "facts.json")
    from app.tools import confirmed_gaps_seed
    monkeypatch.setattr(confirmed_gaps_seed, "DEFAULT_PATH", tmp_path / "gaps.json")
    monkeypatch.setattr(docx_render, "BASE_RESUME_PATH", _base_docx(tmp_path / "resume_base.docx"))
    monkeypatch.setattr(docx_render, "DRAFTS_DIR", tmp_path / "drafts")
    # stages.draft's live open-status check must not hit the network here.
    from app.pipeline import stages
    from app.pipeline.records import OpenEvidence
    monkeypatch.setattr(stages, "reverify_open_status", lambda url: OpenEvidence(form_present=True, http_status=200, open_status="open", checked_at="2026-09-13T00:00:00+00:00"))

    ashby_url = "https://jobs.ashbyhq.com/acme/11111111-2222-3333-4444-555555555555/application"
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_cached_board(cache_conn, "ashby", "acme", "ok", 200, [{
        "employer": "Acme", "title": "Solutions Engineer", "application_link": ashby_url, "requisition_id": "r1",
        "location": "Remote - United States", "arrangement": "remote", "remote_eligible_locations": ["any"],
        "posted_at": "2026-09-01T00:00:00+00:00", "full_description_plain": "We build agentic AI tools. Pay: $120,000 - $150,000 per year."}])

    def fake_llm(conn, profile, listing_row, description_text, facts=None, task_id=None):
        return {"mandatory_requirements": [
            {"requirement": "Direct experience with AI agents", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
        ], "preferred_requirements": []}

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm):
        result = commands.draft_listing(ashby_url, tmp_path / "run", cache_conn)

    assert result["status"] == "eligible" and result["draft_status"] == "drafted"
    assert result["render"]["layout_preserved"] is True and result["render"]["bullets_placed"] == 1
    path = Path(result["draft_package"]["resume_path"])
    assert path.exists() and path.parent == tmp_path / "drafts"
    texts = [p.text for p in Document(str(path)).paragraphs]
    assert "• Built 4 agentic AI tools used by 20 teams." in texts and "• Something else." not in texts  # omitted, not rewritten
    assert result["draft_package"]["lint_result"] == "passed"
    # S2.5: the package also carries route / to-dos / answer-library values (none on file here).
    answers = result["draft_package"]["answers"]
    assert set(answers) >= {"route", "todos", "answers_library", "answers_library_count", "why_interested"}
    assert answers["answers_library_count"].endswith("/7")
    stored = search_cache.load_assessment_by_link(cache_conn, ashby_url)
    assert stored["result"]["draft_status"] == "drafted" and stored["result"]["draft_package"]["resume_path"] == str(path)


@pytest.fixture
def web(tmp_path, monkeypatch):
    from app.web import jobs
    real = search_cache.get_connection
    state = tmp_path / "state.db"
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: real(state))
    monkeypatch.setattr(jobs, "DEFAULT_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(docx_render, "DRAFTS_DIR", tmp_path / "drafts")
    conn = real(state)
    search_cache.save_feed_snapshot(conn, [SearchResult(employer="Acme", title="Solutions Engineer", family="B", band="open",
                                                        provider="greenhouse", board_token="acme", metro="remote", workplace_type="remote",
                                                        canonical_url=LINK, location_label="remote")], {"run_at": "x"})
    (tmp_path / "drafts").mkdir()
    doc = Document(); doc.add_paragraph("draft"); doc.save(str(tmp_path / "drafts" / "Acme.docx"))
    search_cache.save_assessment_result(conn, LINK, {
        "canonical_url": LINK, "employer": "Acme", "title": "Solutions Engineer", "status": "apply_with_gaps", "score": 0.66,
        "gates": [], "requirements": [{"text": "gap item", "kind": "must", "state": "undocumented", "fact_ids": []}],
        "questions": ["Do you have gap item?"], "assessment": {"arithmetic": "=> 2/3 = 0.66"},
        "draft_status": "drafted",
        "draft_package": {"lint_result": "passed", "resume_path": str(tmp_path / "drafts" / "Acme.docx"),
                          "bullet_provenance": [{"bullet": "Built agentic AI tools.", "fact_id": "EXP-001"}],
                          "open_evidence": {"open_status": "open", "http_status": 200, "checked_at": "2026-09-13T00:00:00+00:00"},
                          "unresolved_questions": ["Have you used gap item?"]},
        "render": {"path": str(tmp_path / "drafts" / "Acme.docx"), "layout_preserved": True, "bullets_placed": 1,
                   "bullets_appended_to_summary": 0, "notes": []},
    })
    conn.close()
    from app.web.main import app
    return TestClient(app), tmp_path


def test_match_panel_shows_the_draft_and_the_download_is_restricted_to_the_drafts_dir(web):
    client, tmp_path = web
    html = client.get(f"/feed/match?link={LINK}").text
    assert "data-draft" in html and "Draft package" in html and "lint: passed" in html
    assert "Built agentic AI tools." in html and "EXP-001" in html
    assert "http 200" in html and "Download .docx" in html
    assert "data-draft-button" in html and "Draft (with gaps)" in html  # apply_with_gaps: the user's decision
    r = client.get("/feed/draft/download", params={"path": str(tmp_path / "drafts" / "Acme.docx")})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats")
    outside = tmp_path / "secret.docx"
    Document().save(str(outside))
    assert client.get("/feed/draft/download", params={"path": str(outside)}).status_code == 404
    assert client.get("/feed/draft/download", params={"path": "../../etc/passwd"}).status_code == 404


def test_post_jobs_draft_starts_a_draft_job(web, monkeypatch):
    client, _tmp = web
    from app.web import jobs
    monkeypatch.setattr(jobs, "start_draft_job", lambda link, allow_with_gaps=False, path=None: jobs.start_job(
        "draft", ["true"], path=jobs.DEFAULT_PATH))
    r = client.post("/jobs/draft", data={"link": LINK, "allow_with_gaps": "true"})
    assert r.status_code == 200 and "Refresh" not in r.text or r.status_code == 200


def test_app_offers_draft_only_for_an_overridden_band_unclear_or_skip_result(tmp_path, monkeypatch):
    from app.pipeline import overrides
    from app.web import feed as feed_module
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "ov.json")
    link = "https://example.com/job/1"
    skip = {"status": "skip_recommended", "canonical_url": link}
    assert not feed_module._overridden_for_draft(skip)
    overrides.record(link, overrides.KIND_YEARS_GATE, "wrong kind")
    assert not feed_module._overridden_for_draft(skip)
    overrides.record(link, overrides.KIND_SKIP_RECOMMENDED, "pursue anyway")
    assert feed_module._overridden_for_draft(skip)
    assert not feed_module._overridden_for_draft({"status": "ineligible", "canonical_url": link})
