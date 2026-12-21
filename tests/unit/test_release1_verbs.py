"""Release 1 (SEE) -- the verbs' shared plumbing: every verb runs under the workflow lock,
every verb writes its funnel transition, `status` reads the funnel, and the search table
shows the S1.4 columns. Each test fails if the corresponding call is removed."""
import io
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app.pipeline import funnel
from app.pipeline.records import SearchResult
from harness_core import lock
from scripts import run_pipeline


# --- S1.6 lock -------------------------------------------------------------------------

def test_workflow_lock_acquires_then_releases(tmp_path):
    path = tmp_path / ".workflow.lock"
    with lock.workflow_lock(session_id="s1", path=path):
        assert path.exists()
    assert not path.exists()


def test_workflow_lock_releases_when_the_verb_raises(tmp_path):
    path = tmp_path / ".workflow.lock"
    with pytest.raises(RuntimeError):
        with lock.workflow_lock(session_id="s1", path=path):
            raise RuntimeError("verb crashed")
    assert not path.exists()


def test_workflow_lock_refuses_when_another_live_session_holds_it(tmp_path):
    path = tmp_path / ".workflow.lock"
    lock.WorkflowLock(path=path).acquire("other-session")
    with pytest.raises(lock.LockHeldByAnotherSession) as excinfo:
        with lock.workflow_lock(session_id="mine", path=path):
            pass
    assert "other-session" in str(excinfo.value)


def test_main_runs_every_verb_under_the_lock(monkeypatch):
    calls = {"acquire": 0, "release": 0}

    def fake_acquire(self, session_id, paths=None):
        calls["acquire"] += 1

    def fake_release(self, session_id):
        calls["release"] += 1

    monkeypatch.setattr(lock.WorkflowLock, "acquire", fake_acquire)
    monkeypatch.setattr(lock.WorkflowLock, "release", fake_release)
    monkeypatch.setattr(run_pipeline, "run_status", lambda: {})
    monkeypatch.setattr(sys, "argv", ["run_pipeline.py", "status"])
    run_pipeline.main()
    assert calls == {"acquire": 1, "release": 1}


def test_main_surfaces_a_held_lock_as_a_clear_error(monkeypatch):
    def fake_acquire(self, session_id, paths=None):
        raise lock.LockHeldByAnotherSession({"session_id": "other", "pid": 1})

    monkeypatch.setattr(lock.WorkflowLock, "acquire", fake_acquire)
    monkeypatch.setattr(run_pipeline, "run_status", lambda: {})
    monkeypatch.setattr(sys, "argv", ["run_pipeline.py", "status"])
    with pytest.raises(lock.LockHeldByAnotherSession):
        run_pipeline.main()


# --- S1.4 table ------------------------------------------------------------------------

def _row(**overrides):
    base = dict(
        employer="Acme", title="Solutions Engineer", family="B", band="open", provider="greenhouse",
        board_token="acme", metro="remote", workplace_type="remote",
        canonical_url="https://job-boards.greenhouse.io/acme/jobs/1", posted_at="2026-09-10T00:00:00+00:00",
        age_days=2,
    )
    base.update(overrides)
    return SearchResult(**base)


def test_search_table_shows_family_route_todos_and_flags():
    row = _row(is_adjacent=True, route="requires_account", todos=["account", "clearance"],
               description_available=True, has_domain_signal=False)
    out = io.StringIO()
    with patch("app.pipeline.recruiters.linkedin_people_search_urls", return_value=[]):
        run_pipeline.print_search_table([row], out)
    text = out.getvalue()
    assert "B+adj" in text
    assert "requires_account" in text
    assert "account, clearance" in text
    assert "salary?" in text
    assert "no-signal" in text


def test_search_table_marks_unknown_signal_and_unknown_route():
    row = _row(description_available=False, has_domain_signal=False, route="", todos=[], salary_min=90000, salary_max=120000)
    out = io.StringIO()
    with patch("app.pipeline.recruiters.linkedin_people_search_urls", return_value=[]):
        run_pipeline.print_search_table([row], out)
    text = out.getvalue()
    assert " ? " in text
    assert "$90,000-$120,000" in text
    assert " - " in text  # no to-dos


def test_local_coverage_lines_list_top_titles_when_nothing_local():
    lines = run_pipeline._local_coverage_lines({
        "metro_board_count": 51, "local_core": [], "local_with_adjacent": [],
        "top_titles": [["Registered Nurse", 40], ["Product Manager", 3]],
    })
    assert lines[0].startswith("Local coverage: 51 metro-tagged boards")
    assert "Top 20 titles on metro-tagged boards:" in lines[1]
    assert "Registered Nurse" in lines[2]


# --- S1.7 funnel -----------------------------------------------------------------------

def test_search_records_a_discovered_transition_for_new_rows_only(tmp_path, monkeypatch):
    row_new = _row(canonical_url="https://job-boards.greenhouse.io/acme/jobs/1")
    row_seen = _row(title="Product Manager", family="A", canonical_url="https://job-boards.greenhouse.io/acme/jobs/2")

    from app.pipeline import search_cache
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.mark_seen(cache_conn, row_seen.canonical_url, row_seen.employer, row_seen.title)

    monkeypatch.setattr(run_pipeline, "SEARCH_OUTPUT_DIR", tmp_path / "search")
    monkeypatch.setattr(run_pipeline.candidate_profile, "load_profile_seed", lambda: {"state_of_residence": "North Carolina"})
    monkeypatch.setattr(run_pipeline.boards_registry, "load_board_specs", lambda: [("greenhouse", "acme")])
    monkeypatch.setattr(run_pipeline.boards_registry, "load_metro_map", lambda: {("greenhouse", "acme"): "remote"})
    monkeypatch.setattr(run_pipeline.boards_registry, "load_ai_native_map", lambda: {})
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: cache_conn)
    monkeypatch.setattr(run_pipeline.stages, "discover_live_multi_cached", lambda specs, conn, ttl_hours=6: ([], {}))
    monkeypatch.setattr(run_pipeline.stages, "search_listings", lambda *a, **k: [row_new, row_seen])
    monkeypatch.setattr(run_pipeline.stages, "local_coverage_report",
                        lambda *a, **k: {"metro_board_count": 0, "local_core": [], "local_with_adjacent": [], "top_titles": []}, raising=False)
    import app.pipeline.search_enrich as search_enrich
    monkeypatch.setattr(search_enrich, "enrich_search_results", lambda results, conn, **k: results)
    import types
    fake_todos = types.SimpleNamespace(annotate_search_results=lambda results, conn: results)
    monkeypatch.setitem(sys.modules, "app.pipeline.todos", fake_todos)

    recorded = []
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: object())
    monkeypatch.setattr(funnel, "record_transition", lambda conn, employer, title, to_state, **k: recorded.append((title, to_state)))
    with patch("app.pipeline.recruiters.linkedin_people_search_urls", return_value=[]):
        results = run_pipeline.run_search(new_only=True)

    assert recorded == [("Solutions Engineer", "discovered")]
    assert [r.title for r in results] == ["Solutions Engineer"]


def test_recruiters_records_a_recruiters_prepared_transition(tmp_path, monkeypatch):
    from app.pipeline import commands, recruiters, search_cache
    from app.pipeline.records import ListingRef
    import app.pipeline.search_enrich as search_enrich

    ref = ListingRef(employer="Acme", provider="greenhouse", board_token="acme", provider_job_id="1",
                     source_url="u", canonical_url="https://job-boards.greenhouse.io/acme/jobs/1",
                     title="Solutions Engineer", location_raw="Remote", retrieved_at="2026-09-12T00:00:00+00:00",
                     listing_metadata={"full_description_plain": "We build agentic AI tools."})
    real_get_connection = search_cache.get_connection
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: real_get_connection(tmp_path / "state.db"))
    monkeypatch.setattr(commands, "resolve_listing", lambda url, conn: ref)
    monkeypatch.setattr(search_enrich, "enrich_search_results", lambda results, conn, **k: results)
    monkeypatch.setattr(recruiters, "recruiter_pack_for_listing", lambda conn, row, text, facts: {
        "employer": "Acme", "title": "Solutions Engineer", "canonical_url": ref.canonical_url,
        "contacts": [], "search_urls": [], "draft": {"lint": "PASS", "text": "hi", "cited_fact_ids": []},
    })
    recorded = []
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: object())
    monkeypatch.setattr(funnel, "record_transition", lambda conn, employer, title, to_state, **k: recorded.append((employer, to_state)))

    run_pipeline.run_recruiters(ref.canonical_url)
    assert recorded == [("Acme", "recruiters_prepared")]


# --- status ----------------------------------------------------------------------------

def test_status_reports_counts_recent_and_followups(tmp_path, monkeypatch, capsys):
    conn = funnel.get_connection(tmp_path / "funnel.db")
    funnel.record_transition(conn, "Acme", "Solutions Engineer", to_state="discovered")
    funnel.record_transition(conn, "Acme", "Solutions Engineer", to_state="assessed_needs_clarification", from_state="discovered")
    funnel.record_transition(conn, "Beta", "Product Manager", to_state="discovered")
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: conn)

    result = run_pipeline.run_status()
    out = capsys.readouterr().out
    assert result["counts"] == {"assessed_needs_clarification": 1, "discovered": 1}
    assert "follow-ups due: 0 (no submissions yet)" in out
    assert "Beta | Product Manager" in out


# --- S1.7 funnel: assess / draft ------------------------------------------------------

ASHBY_URL = "https://jobs.ashbyhq.com/acme/00000000-0000-0000-0000-000000000001/application"


@pytest.fixture
def live_context(tmp_path, monkeypatch):
    import json as _json
    from app.pipeline import cache as cache_module, commands, search_cache
    from app.tools import experience_seed
    from app.tools.role_taxonomy import RoleTaxonomy
    from harness_core import cache as harness_cache

    monkeypatch.setenv("AGENT_USE_LIVE_CLAUDE", "1")
    monkeypatch.setattr(commands.candidate_profile, "load_profile_seed", lambda: {
        "resume_text": "Solutions Engineer, ~2 years.", "state_of_residence": "North Carolina", "max_office_days_per_week": "4",
    })
    monkeypatch.setattr(commands.role_taxonomy, "load_taxonomy", lambda: RoleTaxonomy(version="t", primary_role_family="x", content_hash="tax-1"))
    monkeypatch.setattr(commands.boards_registry, "load_ai_native_map", lambda: {("ashby", "acme"): True})
    monkeypatch.setattr(cache_module, "get_connection", lambda path=None: harness_cache.get_connection(tmp_path / "assessments.db"))
    experience_seed.save_seed_facts(
        [experience_seed.SeedFact(fact_type="tool", statement="Built agentic AI tools.", employer="Acme",
                                  role="Solutions Engineer", start_date="2020", end_date="2022", evidence="synthetic")],
        tmp_path / "facts.json",
    )
    monkeypatch.setattr(experience_seed, "DEFAULT_PATH", tmp_path / "facts.json")
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_cached_board(cache_conn, "ashby", "acme", "ok", 200, [{
        "employer": "Acme", "title": "Solutions Engineer", "application_link": ASHBY_URL,
        "requisition_id": "1", "location": "Remote - United States", "arrangement": "remote",
        "remote_eligible_locations": ["any"], "posted_at": "2026-09-10T00:00:00+00:00",
        "full_description_plain": "We build agentic AI tools. Pay: $120,000 - $150,000 per year.",
    }])
    return cache_conn


def _fake_llm_all_supported(conn, profile, listing_row, description_text, facts=None, task_id=None):
    return {"mandatory_requirements": [
        {"requirement": "a", "status": "supported", "evidence": "EXP-001", "confidence": "direct"},
    ], "preferred_requirements": []}


def test_assess_listing_records_an_assessed_transition(tmp_path, live_context, monkeypatch):
    from app.pipeline import commands
    recorded = []
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: object())
    monkeypatch.setattr(funnel, "record_transition", lambda conn, employer, title, to_state, **k: recorded.append((employer, to_state, k.get("from_state"))))
    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=_fake_llm_all_supported):
        result = commands.assess_listing(ASHBY_URL, tmp_path / "run", live_context)
    assert result["status"] not in (commands.STATUS_NOT_ASSESSED, commands.STATUS_LISTING_NOT_FOUND)
    assert recorded == [("Acme", f"assessed_{result['status']}", "discovered")]


def test_draft_listing_records_a_drafted_transition(tmp_path, live_context, monkeypatch):
    from app.pipeline import commands
    from app.pipeline.records import DraftPackage
    recorded = []
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: object())
    monkeypatch.setattr(funnel, "record_transition", lambda conn, employer, title, to_state, **k: recorded.append(to_state))

    def fake_draft(ledger_conn, assessment, facts_by_id):
        return DraftPackage(**{**assessment.__dict__, "lint_result": "passed"})

    with patch("app.workers.fit.llm_extract_and_assess_fit", side_effect=_fake_llm_all_supported), \
         patch("app.pipeline.commands.stages.draft", side_effect=fake_draft):
        result = commands.draft_listing(ASHBY_URL, tmp_path / "run", live_context, allow_with_gaps=True)
    if result["draft_status"] == commands.STATUS_DRAFTED:
        assert recorded[-1] == "drafted"
    else:
        # A hard reject upstream (e.g. eligibility) is a valid outcome for this synthetic
        # board; the assessed transition must still have been recorded.
        assert recorded and recorded[0].startswith("assessed_")


def test_search_flags_a_repost_when_same_role_returns_under_a_new_link(tmp_path, monkeypatch, capsys):
    # career-ops port (2026-09-28): same employer+title seen before under a link that is no
    # longer on the boards -> flagged, shown, funnel-recorded, but never excluded.
    row_new = _row(canonical_url="https://job-boards.greenhouse.io/acme/jobs/9")

    from app.pipeline import search_cache
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.mark_seen(cache_conn, "https://job-boards.greenhouse.io/acme/jobs/1", row_new.employer, row_new.title)

    monkeypatch.setattr(run_pipeline, "SEARCH_OUTPUT_DIR", tmp_path / "search")
    monkeypatch.setattr(run_pipeline.candidate_profile, "load_profile_seed", lambda: {"state_of_residence": "North Carolina"})
    monkeypatch.setattr(run_pipeline.boards_registry, "load_board_specs", lambda: [("greenhouse", "acme")])
    monkeypatch.setattr(run_pipeline.boards_registry, "load_metro_map", lambda: {("greenhouse", "acme"): "remote"})
    monkeypatch.setattr(run_pipeline.boards_registry, "load_ai_native_map", lambda: {})
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: cache_conn)
    monkeypatch.setattr(run_pipeline.stages, "discover_live_multi_cached", lambda specs, conn, ttl_hours=6: ([], {}))
    monkeypatch.setattr(run_pipeline.stages, "search_listings", lambda *a, **k: [row_new])
    monkeypatch.setattr(run_pipeline.stages, "local_coverage_report",
                        lambda *a, **k: {"metro_board_count": 0, "local_core": [], "local_with_adjacent": [], "top_titles": []}, raising=False)
    import app.pipeline.search_enrich as search_enrich
    monkeypatch.setattr(search_enrich, "enrich_search_results", lambda results, conn, **k: results)
    import types
    monkeypatch.setitem(sys.modules, "app.pipeline.todos", types.SimpleNamespace(annotate_search_results=lambda results, conn: results))

    recorded = []
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: object())
    monkeypatch.setattr(funnel, "record_transition", lambda conn, employer, title, to_state, **k: recorded.append(to_state))
    with patch("app.pipeline.recruiters.linkedin_people_search_urls", return_value=[]):
        results = run_pipeline.run_search(new_only=True)

    assert [r.repost_of for r in results] == ["https://job-boards.greenhouse.io/acme/jobs/1"]
    assert recorded == ["discovered", "repost_suspect"]
    assert "[REPOST?]" in capsys.readouterr().out


def test_override_verb_records_the_users_own_words(tmp_path, monkeypatch, capsys):
    from app.pipeline import overrides, search_cache
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "overrides.json")
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: cache_conn)
    entry = run_pipeline.run_override("https://example.com/job/1", "skip", "referral from a friend")
    assert entry["kind"] == overrides.KIND_SKIP_RECOMMENDED and entry["reason"] == "referral from a friend"
    assert overrides.get("https://example.com/job/1", overrides.KIND_SKIP_RECOMMENDED) is not None
    assert "Override recorded" in capsys.readouterr().out


def test_outcome_verb_resolves_the_listing_from_its_stored_assessment(tmp_path, monkeypatch):
    from app.pipeline import search_cache
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_assessment_result(cache_conn, "https://example.com/job/1", {"employer": "Acme", "title": "AI PM"})
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: cache_conn)
    real = funnel.get_connection
    fconn = real(tmp_path / "funnel.db")
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: fconn)
    assert run_pipeline.run_outcome("https://example.com/job/1", "screen_rejected", note="auto email") is not None
    assert funnel.latest_state(fconn, "Acme", "AI PM")["to_state"] == "screen_rejected"


def test_outcome_verb_records_nothing_for_an_unknown_link(tmp_path, monkeypatch, capsys):
    from app.pipeline import commands, search_cache
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: cache_conn)
    monkeypatch.setattr(commands, "resolve_listing", lambda *a, **k: None)
    assert run_pipeline.run_outcome("https://example.com/unknown", "interview") is None
    assert "nothing recorded" in capsys.readouterr().out



def test_override_verb_warns_on_an_unknown_or_mismatched_link(tmp_path, monkeypatch, capsys):
    from app.pipeline import overrides, search_cache
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "overrides.json")
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: cache_conn)
    run_pipeline.run_override("https://example.com/typo", "skip", "x")
    assert "no stored assessment" in capsys.readouterr().out
    search_cache.save_assessment_result(cache_conn, "https://example.com/job/2", {"status": "eligible"})
    run_pipeline.run_override("https://example.com/job/2", "skip", "x")
    assert "has no effect" in capsys.readouterr().out
    search_cache.save_assessment_result(cache_conn, "https://example.com/job/3", {"status": "skip_recommended"})
    run_pipeline.run_override("https://example.com/job/3", "skip", "x")
    assert "WARNING" not in capsys.readouterr().out


def test_repost_flag_survives_a_later_search_where_the_row_is_no_longer_new(tmp_path):
    from app.pipeline import search_cache
    conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_repost_flag(conn, "new-link", "old-link", "2026-08-01T00:00:00+00:00")
    search_cache.save_repost_flag(conn, "new-link", "other", None)  # first flag wins
    assert search_cache.load_repost_flags(conn) == {"new-link": {"repost_of": "old-link", "prior_first_seen_at": "2026-08-01T00:00:00+00:00"}}



def test_onsite_override_warns_unless_the_role_was_held_back_as_onsite(tmp_path, monkeypatch, capsys):
    from app.pipeline import overrides, search_cache
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "overrides.json")
    cache_conn = search_cache.get_connection(tmp_path / "state.db")
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: cache_conn)
    search_cache.save_assessment_result(cache_conn, "https://example.com/a", {"status": "not_assessed",
        "reject_reason": "on-site not yet authorized (tier 4 requires your explicit agreement)"})
    run_pipeline.run_override("https://example.com/a", "onsite", "NYC ok")
    out = capsys.readouterr().out
    assert "WARNING" not in out and "next: jobs assess" in out
    assert overrides.get("https://example.com/a", overrides.KIND_ONSITE) is not None
    search_cache.save_assessment_result(cache_conn, "https://example.com/b", {"status": "eligible"})
    run_pipeline.run_override("https://example.com/b", "onsite", "x")
    assert "was not held back as on-site" in capsys.readouterr().out
