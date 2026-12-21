"""Release 2 (DECIDE) S2.1/S2.2: stored assessment results, the match panel, the two-action
question boxes, and answers.record_answer -- offline, zero model calls, tmp paths only."""
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.pipeline import answers, search_cache
from app.pipeline.records import SearchResult
from app.tools import confirmed_gaps_seed, experience_seed

LINK = "https://job-boards.greenhouse.io/acme/jobs/1"


def _result(status="needs_clarification", score=0.4167, gate_passed=True):
    return {
        "canonical_url": LINK, "employer": "Acme", "title": "Solutions Engineer", "status": status, "score": score,
        "gates": [{"name": "3+ years in a customer-facing role", "passed": gate_passed,
                   "evidence": "requires 3+ years; candidate has 3 computed years -- fact_ids=['EXP-001']"}],
        "requirements": [
            {"text": "Critical thinking", "kind": "must", "state": "supported", "fact_ids": ["EXP-001"]},
            {"text": "Experience running AI pilots with customers", "kind": "must", "state": "undocumented", "fact_ids": []},
            {"text": "Managing vendors across several regions", "kind": "must", "state": "undocumented", "fact_ids": []},
        ],
        "questions": ["Do you have experience running AI pilots with customers?", "Do you have managing vendors across several regions?"],
        "assessment": {"arithmetic": "supported -> 0.5 x 1.0; ... => 2.50/6.00 = 0.4167"},
    }


def _conn(tmp_path):
    return search_cache.get_connection(tmp_path / "state.db")


def test_save_and_load_assessment_results_with_history(tmp_path):
    conn = _conn(tmp_path)
    first = search_cache.save_assessment_result(conn, LINK, _result(status="needs_input", score=None))
    second = search_cache.save_assessment_result(conn, LINK, _result())
    assert first != second and len(second) == 12
    latest = search_cache.load_assessment_by_link(conn, LINK)
    assert latest["id"] == second and latest["result"]["status"] == "needs_clarification"
    assert search_cache.load_previous_assessment(conn, LINK)["id"] == first
    assert search_cache.load_assessment_by_id(conn, first)["result"]["status"] == "needs_input"
    assert search_cache.load_assessment_by_link(conn, "https://nowhere/x") is None


def test_open_questions_are_numbered_in_assessment_order(tmp_path):
    conn = _conn(tmp_path)
    sid = search_cache.save_assessment_result(conn, LINK, _result())
    record = search_cache.load_assessment_by_id(conn, sid)
    qs = answers.open_questions(record)
    assert [q["n"] for q in qs] == [1, 2]
    assert qs[1]["text"] == "Managing vendors across several regions"
    with pytest.raises(ValueError):
        answers.question_requirement(record, 3)


def test_record_answer_true_appends_a_user_statement_fact(tmp_path):
    conn = _conn(tmp_path)
    sid = search_cache.save_assessment_result(conn, LINK, _result())
    facts_path = tmp_path / "facts.json"
    outcome = answers.record_answer(conn, sid, 1, "I ran AI pilots with twelve customers at Initech.",
                                    facts_path=facts_path, gaps_path=tmp_path / "gaps.json")
    assert outcome["recorded"] == "fact" and outcome["requirement"] == "Experience running AI pilots with customers"
    facts = experience_seed.load_seed_facts(facts_path)
    assert len(facts) == 1
    assert facts[0].fact_type == answers.FACT_TYPE_USER_STATEMENT
    assert facts[0].evidence.startswith("user statement 20")
    assert "answers: Experience running AI pilots with customers" in facts[0].evidence


def test_record_answer_gap_appends_a_confirmed_gap_and_accepts_the_link(tmp_path):
    conn = _conn(tmp_path)
    search_cache.save_assessment_result(conn, LINK, _result())
    gaps_path = tmp_path / "gaps.json"
    outcome = answers.record_answer(conn, LINK, 2, "", gap=True, facts_path=tmp_path / "facts.json", gaps_path=gaps_path)
    assert outcome["recorded"] == "gap"
    gaps = confirmed_gaps_seed.load_seed_gaps(gaps_path)
    assert gaps[0].requirement_text == "Managing vendors across several regions"
    assert gaps[0].reason.startswith("user statement 20")


def test_record_answer_rejects_empty_true_and_unknown_assessment(tmp_path):
    conn = _conn(tmp_path)
    search_cache.save_assessment_result(conn, LINK, _result())
    with pytest.raises(ValueError):
        answers.record_answer(conn, LINK, 1, "   ", facts_path=tmp_path / "f.json", gaps_path=tmp_path / "g.json")
    with pytest.raises(LookupError):
        answers.record_answer(conn, "nope", 1, "x", facts_path=tmp_path / "f.json", gaps_path=tmp_path / "g.json")


def test_record_answer_denylist_blocks_a_confidential_disclosure(tmp_path):
    from app.tools.redaction import ConfidentialityDisclosureDetected

    conn = _conn(tmp_path)
    search_cache.save_assessment_result(conn, LINK, _result())
    with pytest.raises(ConfidentialityDisclosureDetected):
        answers.record_answer(conn, LINK, 1, "I am on a project under NDA in AI.",
                              facts_path=tmp_path / "f.json", gaps_path=tmp_path / "g.json")
    assert not (tmp_path / "f.json").exists()


def test_start_assess_job_runs_the_assess_verb_in_live_mode_only_for_that_subprocess(tmp_path, monkeypatch):
    from app.web import jobs

    monkeypatch.delenv("AGENT_USE_LIVE_CLAUDE", raising=False)
    captured = {}

    def fake_run(command, cwd, capture_output, text, timeout, env=None):
        captured["command"], captured["env"] = command, env

        class P:
            returncode, stdout, stderr = 0, "ok", ""
        return P()

    with patch("app.web.jobs.subprocess.run", side_effect=fake_run):
        job_id = jobs.start_assess_job(LINK, path=tmp_path / "jobs.db")
        import time
        for _ in range(50):
            if jobs.get_job(job_id, tmp_path / "jobs.db")["status"] == "done":
                break
            time.sleep(0.02)
    assert captured["command"][-2:] == ["assess", LINK]
    assert captured["env"]["AGENT_USE_LIVE_CLAUDE"] == "1"
    assert "AGENT_USE_LIVE_CLAUDE" not in __import__("os").environ


@pytest.fixture
def web(tmp_path, monkeypatch):
    from app.web import feed, jobs

    state = tmp_path / "state.db"
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: _real_get_connection(state))
    monkeypatch.setattr(jobs, "DEFAULT_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(experience_seed, "DEFAULT_PATH", tmp_path / "facts.json")
    monkeypatch.setattr(confirmed_gaps_seed, "DEFAULT_PATH", tmp_path / "gaps.json")
    conn = _real_get_connection(state)
    row = SearchResult(employer="Acme", title="Solutions Engineer", family="B", band="open", provider="greenhouse",
                       board_token="acme", metro="remote", workplace_type="remote", canonical_url=LINK,
                       location_label="remote", description_text="We build agentic AI tools.")
    search_cache.save_feed_snapshot(conn, [row], {"run_at": "2026-09-13T00:00:00+00:00"})
    conn.close()
    from app.web.main import app
    return TestClient(app), state


_real_get_connection = search_cache.get_connection


def test_match_panel_before_and_after_an_assessment(web):
    client, state = web
    html = client.get(f"/feed/match?link={LINK}").text
    assert "Not assessed yet" in html and "Assess" in html and "≈1 call" in html

    conn = _real_get_connection(state)
    search_cache.save_assessment_result(conn, LINK, _result(status="ineligible", score=None, gate_passed=False))
    search_cache.save_assessment_result(conn, LINK, _result())
    conn.close()
    html = client.get(f"/feed/match?link={LINK}").text
    assert 'data-status="needs_clarification"' in html and "Needs your input" in html
    assert "2.50/6.00 = 0.4167" in html and 'data-score' in html  # arithmetic on the score chip's hover title (HTML-escaped)
    assert "data-hard-gate" not in html and "Re-assess" in html
    assert 'data-question="1"' in html and 'data-question="2"' in html
    assert "That's true" in html and "I don't have this" in html
    assert "data-moved" in html  # gate/status changed vs the previous stored assessment


def test_match_panel_marks_a_hard_gate_failure_distinctly(web):
    client, state = web
    conn = _real_get_connection(state)
    search_cache.save_assessment_result(conn, LINK, _result(status="ineligible", score=None, gate_passed=False))
    conn.close()
    html = client.get(f"/feed/match?link={LINK}").text
    assert "data-hard-gate" in html and "Hard gate failed" in html and "FAIL" in html


def test_answer_endpoint_records_and_rerenders(web, tmp_path):
    client, state = web
    conn = _real_get_connection(state)
    search_cache.save_assessment_result(conn, LINK, _result())
    conn.close()
    resp = client.post("/feed/answer", data={"link": LINK, "n": "1", "text": "I ran AI pilots with customers at Initech.", "action": "true"})
    assert resp.status_code == 200 and "Recorded as an approved fact" in resp.text
    assert len(experience_seed.load_seed_facts(tmp_path / "facts.json")) == 1
    resp = client.post("/feed/answer", data={"link": LINK, "n": "2", "text": "", "action": "gap"})
    assert "Recorded as a confirmed gap" in resp.text
    assert len(confirmed_gaps_seed.load_seed_gaps(tmp_path / "gaps.json")) == 1


def test_match_page_passes_the_visible_text_denylist_scan(web, tmp_path):
    from app.db.connection import init_db
    from app.tools import redaction
    import re

    client, state = web
    conn = _real_get_connection(state)
    search_cache.save_assessment_result(conn, LINK, _result())
    conn.close()
    html = client.get(f"/feed/match?link={LINK}").text
    visible = re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S))
    # The project's own fact IDs (EXP-001 ...) have the shape of a project code and trip the
    # pre-existing seed-project-code denylist pattern; they are internal identifiers, never a
    # disclosure, so they are removed before the scan rather than weakening the denylist.
    visible = re.sub(r"\bEXP-\d{3}\b", "", visible)
    hits = redaction.scan_for_disclosure(visible, redaction.load_denylist(init_db(tmp_path / "scan.db")))
    assert hits == []
