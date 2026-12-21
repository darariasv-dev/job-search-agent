"""Release 2: a screened-out listing (e.g. closed seniority band) persists a not_assessed
result with its reject reason, and the match panel says why -- instead of the misleading
"Not assessed yet". Offline; no model call is reached."""
from fastapi.testclient import TestClient

from app.pipeline import search_cache
from app.pipeline.records import SearchResult

LINK = "https://jobs.ashbyhq.com/acme/22222222-2222-3333-4444-555555555555/application"


def test_closed_band_listing_persists_not_assessed_with_reason(tmp_path, monkeypatch):
    from app.pipeline import commands
    from app.tools.role_taxonomy import RoleTaxonomy

    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    monkeypatch.setattr(commands.candidate_profile, "load_profile_seed", lambda: {
        "resume_text": "x", "state_of_residence": "North Carolina", "max_office_days_per_week": "4"})
    monkeypatch.setattr(commands.role_taxonomy, "load_taxonomy", lambda: RoleTaxonomy(version="t", primary_role_family="x", content_hash="t"))
    monkeypatch.setattr(commands.boards_registry, "load_ai_native_map", lambda: {})
    from app.tools import experience_seed
    monkeypatch.setattr(experience_seed, "DEFAULT_PATH", tmp_path / "facts.json")
    from app.tools import confirmed_gaps_seed
    monkeypatch.setattr(confirmed_gaps_seed, "DEFAULT_PATH", tmp_path / "gaps.json")
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_cached_board(cache_conn, "ashby", "acme", "ok", 200, [{
        "employer": "Acme", "title": "Senior Product Manager, Growth", "application_link": LINK, "requisition_id": "r2",
        "location": "Remote - United States", "arrangement": "remote", "remote_eligible_locations": ["any"],
        "posted_at": "2026-09-01T00:00:00+00:00", "full_description_plain": "AI products."}])

    result = commands.assess_listing(LINK, tmp_path / "run", cache_conn)
    assert result["status"] == commands.STATUS_NOT_ASSESSED
    assert "seniority band closed" in (result["reject_reason"] or "")
    stored = search_cache.load_assessment_by_link(cache_conn, LINK)
    assert stored is not None and stored["result"]["status"] == "not_assessed"


def test_match_panel_explains_a_not_assessed_result(tmp_path, monkeypatch):
    real = search_cache.get_connection
    state = tmp_path / "state.db"
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: real(state))
    conn = real(state)
    search_cache.save_feed_snapshot(conn, [SearchResult(employer="Acme", title="Senior Product Manager, Growth", family="A",
                                                        band="closed", provider="ashby", board_token="acme", metro="remote",
                                                        workplace_type="remote", canonical_url=LINK, location_label="remote")], {"run_at": "x"})
    search_cache.save_assessment_result(conn, LINK, {"canonical_url": LINK, "status": "not_assessed", "score": None,
                                                     "reject_reason": "seniority band closed for family A", "gates": [],
                                                     "requirements": [], "questions": []})
    conn.close()
    from app.web.main import app
    html = TestClient(app).get(f"/feed/match?link={LINK}").text
    assert "data-not-assessed" in html and "seniority band closed for family A" in html
    assert "0 calls spent" in html and "That's true" not in html
