"""app.pipeline.commands: `assess <link>` / `draft <link>` on ONE listing chosen from the
search table -- full gates via stages, one model call at most, never a fill. Offline: the
model call is patched at app.workers.fit.llm_extract_and_assess_fit (same pattern as
tests/unit/test_pipeline_stages_assess_live.py) and the listing comes from a prepopulated
search_cache board_cache, so nothing here touches the network or data/agent.db."""
import json
from unittest.mock import patch

import pytest

from app.pipeline import cache as cache_module
from app.pipeline import commands, search_cache
from app.pipeline.scoring import STATUS_APPLY_WITH_GAPS
from app.tools.role_taxonomy import RoleTaxonomy

ASHBY_URL = "https://jobs.ashbyhq.com/acme/11111111-2222-3333-4444-555555555555/application"


def test_parse_listing_url_all_four_providers():
    assert commands.parse_listing_url("https://job-boards.greenhouse.io/examplesoft2/jobs/9200001") == ("greenhouse", "examplesoft2")
    assert commands.parse_listing_url("https://jobs.lever.co/droneco/ad1ca43e-93d8/apply") == ("lever", "droneco")
    assert commands.parse_listing_url(ASHBY_URL) == ("ashby", "acme")
    assert commands.parse_listing_url(
        "https://examplecable.wd115.myworkdayjobs.com/en-US/ExampleCable_Careers/job/NY/Sr-Product-Manager_R000002"
    ) == ("workday", "examplecable.wd115.myworkdayjobs.com/examplecable/ExampleCable_Careers")
    assert commands.parse_listing_url("https://example.com/jobs/1") is None


def _seed_board(cache_conn, description="We build agentic AI tools. Pay: $120,000 - $150,000 per year."):
    search_cache.save_cached_board(cache_conn, "ashby", "acme", "ok", 200, [{
        "employer": "Acme", "title": "Solutions Engineer", "application_link": ASHBY_URL,
        "requisition_id": "r1", "location": "Remote - United States", "arrangement": "remote",
        "remote_eligible_locations": ["any"], "posted_at": "2026-09-01T00:00:00+00:00",
        "full_description_plain": description,
    }])


def test_resolve_listing_from_prepopulated_board_cache(tmp_path):
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    _seed_board(cache_conn)
    ref = commands.resolve_listing(ASHBY_URL, cache_conn, fetch_if_uncached=False)
    assert ref is not None
    assert (ref.provider, ref.board_token, ref.title) == ("ashby", "acme", "Solutions Engineer")
    assert commands.resolve_listing("https://jobs.ashbyhq.com/acme/other/application", cache_conn, fetch_if_uncached=False) is None


def test_assess_listing_refuses_without_live_flag(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    result = commands.assess_listing(ASHBY_URL, tmp_path / "run", cache_conn)
    assert result["status"] == commands.STATUS_REFUSED_NO_LIVE_CLAUDE
    assert result["questions"] == []


@pytest.fixture
def live_context(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    # Release 1 / S1.7: assess/draft now write funnel transitions -- keep the test's rows out
    # of the real data/pipeline/funnel.db.
    from app.pipeline import funnel
    real_funnel_connection = funnel.get_connection
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: real_funnel_connection(tmp_path / "funnel.db"))
    monkeypatch.setattr(commands.candidate_profile, "load_profile_seed", lambda: {
        "resume_text": "Solutions Engineer, ~2 years.", "state_of_residence": "North Carolina", "max_office_days_per_week": "4",
    })
    monkeypatch.setattr(commands.role_taxonomy, "load_taxonomy", lambda: RoleTaxonomy(version="t", primary_role_family="x", content_hash="tax-1"))
    monkeypatch.setattr(commands.boards_registry, "load_ai_native_map", lambda: {("ashby", "acme"): True})
    from harness_core import cache as harness_cache
    monkeypatch.setattr(cache_module, "get_connection", lambda path=None: harness_cache.get_connection(tmp_path / "assessments.db"))
    # Synthetic facts only -- the seed module has no in-code fallback (personal-data
    # boundary), so the one fact the fake model cites as EXP-001 must come from a tmp file.
    from app.tools import experience_seed
    experience_seed.save_seed_facts(
        [experience_seed.SeedFact(fact_type="tool", statement="Built agentic AI tools.", employer="Acme",
                                  role="Solutions Engineer", start_date="2020", end_date="2022",
                                  evidence="synthetic test fixture")],
        tmp_path / "facts.json",
    )
    monkeypatch.setattr(experience_seed, "DEFAULT_PATH", tmp_path / "facts.json")
    # The real data/confirmed_gaps.json holds the user's gaps; never let a test read it.
    from app.tools import confirmed_gaps_seed
    monkeypatch.setattr(confirmed_gaps_seed, "DEFAULT_PATH", tmp_path / "gaps.json")
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    _seed_board(cache_conn)
    return cache_conn


def _raw(mandatory):
    return {"mandatory_requirements": mandatory, "preferred_requirements": []}


def test_assess_listing_returns_undocumented_musts_as_questions(tmp_path, live_context):
    def fake_llm(conn, profile, listing_row, description_text, facts=None, task_id=None):
        return _raw([
            {"requirement": "Direct experience with AI agents and LLMs", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
            {"requirement": "Experience managing vendors across several regions", "status": "undocumented"},
        ])

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm):
        result = commands.assess_listing(ASHBY_URL, tmp_path / "run", live_context)

    assert result["employer"] == "Acme"
    assert result["status"] not in (commands.STATUS_REFUSED_NO_LIVE_CLAUDE, commands.STATUS_LISTING_NOT_FOUND, commands.STATUS_NOT_ASSESSED)
    assert result["questions"] == ["Do you have experience managing vendors across several regions?"]
    assert (tmp_path / "run" / "assessments.jsonl").exists()


def test_draft_listing_does_not_draft_apply_with_gaps_unless_allowed(tmp_path, live_context):
    # 3 supported + 1 undocumented must + 1 undocumented preferred -> score 0.6, apply_with_gaps.
    def fake_llm(conn, profile, listing_row, description_text, facts=None, task_id=None):
        return _raw([
            {"requirement": "a", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
            {"requirement": "b", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
            {"requirement": "c", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
            {"requirement": "Proven track record selling", "status": "undocumented"},
        ]) | {"preferred_requirements": [{"requirement": "pref", "status": "undocumented"}]}

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm), \
         patch("app.pipeline.commands.stages.draft") as draft_mock:
        result = commands.draft_listing(ASHBY_URL, tmp_path / "run", live_context)

    assert result["status"] == STATUS_APPLY_WITH_GAPS
    assert result["draft_status"] == commands.STATUS_DRAFT_REQUIRES_USER_DECISION
    assert result["gaps"] == ["Proven track record selling"]
    assert result["draft_package"] is None
    draft_mock.assert_not_called()


def test_commands_module_never_imports_fill_or_submission_code():
    import_lines = [l for l in open(commands.__file__).read().splitlines() if l.startswith(("import ", "from "))]
    for banned in ("form_filler", "submission", "browser_automation"):
        assert not any(banned in l for l in import_lines), banned


# --- Liveness before assess (career-ops port, 2026-09-28) ---

from app.pipeline.records import OpenEvidence


def test_assess_listing_stops_before_any_model_call_when_posting_closed(tmp_path, live_context, monkeypatch):
    monkeypatch.setattr(commands, "_pre_assess_liveness", lambda url: OpenEvidence(
        http_status=404, final_url=url, open_status="closed"))
    with patch("app.workers.fit.llm_extract_and_assess_fit") as llm, \
         patch("app.pipeline.commands.stages.fetch_live") as fetch:
        result = commands.assess_listing(ASHBY_URL, tmp_path / "run", live_context)
    assert result["status"] == commands.STATUS_NOT_ASSESSED
    assert result["open_status"] == "closed"
    assert "closed on live re-check" in result["reject_reason"]
    llm.assert_not_called()
    fetch.assert_not_called()


def test_assess_listing_proceeds_with_a_warning_when_liveness_unknown(tmp_path, live_context, monkeypatch):
    monkeypatch.setattr(commands, "_pre_assess_liveness", lambda url: OpenEvidence(open_status="unknown"))

    def fake_llm(conn, profile, listing_row, description_text, facts=None, task_id=None):
        return _raw([{"requirement": "Direct experience with AI agents and LLMs", "status": "supported",
                      "evidence": "EXP-001", "confidence": "direct"}])

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=fake_llm) as llm:
        result = commands.assess_listing(ASHBY_URL, tmp_path / "run", live_context)
    llm.assert_called_once()
    assert result["status"] != commands.STATUS_NOT_ASSESSED
    assert any("could not confirm" in w for w in result["warnings"])


def test_stale_posting_is_rejected_by_screen_before_the_liveness_request(tmp_path, live_context, monkeypatch):
    from app.workers import verification
    monkeypatch.setattr(verification, "max_posting_age_days", lambda: 1)
    calls = []
    monkeypatch.setattr(commands, "_pre_assess_liveness", lambda url: calls.append(url))
    result = commands.assess_listing(ASHBY_URL, tmp_path / "run", live_context)
    assert result["status"] == commands.STATUS_NOT_ASSESSED
    assert calls == []


# --- skip_recommended (scoring policy v4, career-ops port, 2026-09-28) ---

def _weak_fit_llm(conn, profile, listing_row, description_text, facts=None, task_id=None):
    # One transferable must, nothing undocumented -> score 0.50, fully evidenced.
    return _raw([{"requirement": "a", "status": "supported", "evidence": "EXP-001", "confidence": "transferable"}])


@pytest.fixture
def skip_at_060(tmp_path, monkeypatch):
    # The real v4 policy with the skip line raised to 0.60, so a 0.50 fully evidenced fit is a skip.
    import json as _json
    policy = _json.loads(commands.SCORING_POLICY_PATH.read_text()) | {"skip_below_score": 0.60}
    path = tmp_path / "policy.json"
    path.write_text(_json.dumps(policy))
    monkeypatch.setattr(commands, "SCORING_POLICY_PATH", path)


def test_draft_listing_never_drafts_skip_recommended_without_an_override(tmp_path, live_context, monkeypatch, skip_at_060):
    from app.pipeline import overrides
    from app.pipeline.scoring import STATUS_SKIP_RECOMMENDED
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "overrides.json")
    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=_weak_fit_llm), \
         patch("app.pipeline.commands.stages.draft") as draft_mock:
        result = commands.draft_listing(ASHBY_URL, tmp_path / "run", live_context)
    assert result["status"] == STATUS_SKIP_RECOMMENDED
    assert result["draft_status"] == commands.STATUS_NOT_DRAFTABLE
    draft_mock.assert_not_called()


def test_draft_listing_drafts_skip_recommended_with_the_users_override(tmp_path, live_context, monkeypatch, skip_at_060):
    from app.pipeline import overrides
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "overrides.json")
    overrides.record(ASHBY_URL, overrides.KIND_SKIP_RECOMMENDED, "I know the hiring manager")

    class Reached(Exception):
        pass

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=_weak_fit_llm), \
         patch("app.pipeline.commands.stages.draft", side_effect=Reached):
        with pytest.raises(Reached):
            commands.draft_listing(ASHBY_URL, tmp_path / "run", live_context)



@pytest.mark.parametrize("http_status,final_url,expected", [
    (404, "u", "closed"), (410, "u", "closed"),
    (200, "https://job-boards.greenhouse.io/acme?error=true", "closed"),
    (403, "u", "unknown"), (429, "u", "unknown"), (503, "u", "unknown"),
])
def test_only_404_410_or_the_error_redirect_prove_closure_before_assess(http_status, final_url, expected):
    ev = OpenEvidence(http_status=http_status, final_url=final_url, redirect_chain=[final_url], open_status="closed")
    assert commands._classify_pre_assess_evidence(ev).open_status == expected


def test_a_closed_recheck_never_buries_a_submission_in_the_funnel(tmp_path, live_context, monkeypatch):
    from app.pipeline import funnel
    conn = funnel.get_connection()
    funnel.record_transition(conn, "Acme", "Solutions Engineer", to_state="submitted")
    monkeypatch.setattr(commands, "_pre_assess_liveness", lambda url: OpenEvidence(http_status=404, final_url=url, open_status="closed"))
    commands.assess_listing(ASHBY_URL, tmp_path / "run", live_context)
    assert funnel.latest_state(conn, "Acme", "Solutions Engineer")["to_state"] == "submitted"


def test_resolve_listing_finds_an_employer_careers_link_in_the_cached_boards(tmp_path):
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    link = "https://cloudworks.com/careers/job?4000000001&board=cloudworks&gh_jid=4000000001"
    search_cache.save_cached_board(cache_conn, "greenhouse", "cloudworks", "ok", 200, [{
        "employer": "Cloudworks", "title": "Product Manager, Finance", "application_link": link,
        "requisition_id": "1007", "location": "Newark, NJ / New York, NY",
    }])
    ref = commands.resolve_listing(link, cache_conn, fetch_if_uncached=False)
    assert (ref.provider, ref.board_token, ref.title) == ("greenhouse", "cloudworks", "Product Manager, Finance")
    assert commands.resolve_listing("https://cloudworks.com/careers/job?1&gh_jid=1", cache_conn, fetch_if_uncached=False) is None


def test_fetch_live_fetches_the_description_for_an_employer_careers_link():
    from app.pipeline import stages
    from app.pipeline.records import ScreenedListing
    listing = ScreenedListing(
        employer="Cloudworks", provider="greenhouse", board_token="cloudworks", provider_job_id="1007",
        source_url="x", canonical_url="https://cloudworks.com/careers/job?4000000001&gh_jid=4000000001",
        title="Product Manager, Finance", location_raw="New York, NY", retrieved_at="now", screen_decision="pass",
    )
    with patch("app.tools.job_boards.fetch_greenhouse_job_description", return_value="<p>Own the finance roadmap.</p>") as fetch:
        fetched = stages.fetch_live([listing])
    fetch.assert_called_once_with("cloudworks", "4000000001")
    assert "finance roadmap" in fetched[0].description_text
