"""Release 2 (DECIDE): the Profile page (resume upload, seven answers with required markers,
facts approve/edit/strike, candidates) and the read-only Settings page -- TestClient on the
real app with every write path redirected to tmp; data/agent.db is never opened."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.connection import init_db
from app.pipeline import onboarding
from app.tools import experience_seed, redaction
from app.web import profile as profile_module
from app.workers import answer_library


@pytest.fixture
def client(tmp_path, monkeypatch):
    facts_path = tmp_path / "facts.json"
    experience_seed.save_seed_facts([
        experience_seed.SeedFact(fact_type="responsibility", statement="Built agentic AI tools.", employer="Acme",
                                 role="Solutions Engineer", start_date="2020", end_date="2022", evidence="Resume line 5"),
        experience_seed.SeedFact(fact_type="credential", statement="B.S. in something.", evidence="Resume, education"),
    ], facts_path)
    candidates_path = tmp_path / "candidates.json"
    experience_seed.save_seed_facts([experience_seed.SeedFact(fact_type="tool", statement="Candidate statement.", evidence="Resume line 9")], candidates_path)
    monkeypatch.setattr(experience_seed, "DEFAULT_PATH", facts_path)
    monkeypatch.setattr(profile_module, "CANDIDATES_PATH", candidates_path)
    monkeypatch.setattr(profile_module, "RESUME_PATH", tmp_path / "profile" / "resume_base.docx")
    db = tmp_path / "agent.db"
    monkeypatch.setattr(profile_module, "_agent_conn", lambda: init_db(db))
    from app.web.main import app
    return TestClient(app), tmp_path, db


def _visible(html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\bEXP-\d{3}\b", "", text)


def test_profile_marks_the_four_required_fields_and_lists_facts_and_candidates(client):
    c, tmp_path, _db = client
    html = c.get("/profile").text
    assert html.count('data-required="') == 4
    for m in (answer_library.QUESTION_MEANING_CURRENT_RESIDENCE, answer_library.QUESTION_MEANING_DESIRED_SALARY):
        assert f'data-required="{m}"' in html
    assert "0/7 answered" in html and "4 required still missing" in html
    assert 'data-fact="EXP-001"' in html and "Built agentic AI tools." in html
    assert "Candidate statement." in html and "Approve" in html
    assert "No resume on file yet" in html


def test_profile_answers_save_valid_values_and_explain_invalid_ones(client):
    c, _tmp, db = client
    r = c.post("/profile/answers", data={
        answer_library.QUESTION_MEANING_CURRENT_RESIDENCE: "Raleigh, NC",
        answer_library.QUESTION_MEANING_DESIRED_SALARY: "one hundred thousand",
    })
    assert r.status_code == 200
    assert "Saved 1 answer(s)" in r.text and "Please enter a range like 80000-120000" in r.text
    conn = init_db(db)
    assert answer_library.get_approved_answer(conn, answer_library.QUESTION_MEANING_CURRENT_RESIDENCE)["answer_value"] == "Raleigh, NC"
    assert onboarding.status(conn)["answered"] == 1


def test_resume_upload_accepts_only_a_real_docx(client):
    c, tmp_path, _db = client
    r = c.post("/profile/resume", files={"file": ("resume.pdf", b"%PDF-1.4 ...", "application/pdf")}, follow_redirects=False)
    assert r.status_code == 303 and "must+be+a+.docx" in r.headers["location"]
    assert not (tmp_path / "profile" / "resume_base.docx").exists()
    r = c.post("/profile/resume", files={"file": ("Sample_Resume_PM.docx", b"PK\x03\x04" + b"\0" * 64,
                                                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
               follow_redirects=False)
    assert r.status_code == 303 and "Resume+saved" in r.headers["location"]
    assert (tmp_path / "profile" / "resume_base.docx").read_bytes().startswith(b"PK\x03\x04")
    assert "On file:" in c.get("/profile").text


def test_facts_edit_strike_and_candidate_approve(client):
    c, tmp_path, _db = client
    facts_path = tmp_path / "facts.json"
    r = c.post("/profile/facts/edit", data={"index": "0", "statement": "Released four scheduling tools."}, follow_redirects=False)
    assert r.status_code == 303
    facts = experience_seed.load_seed_facts(facts_path)
    assert facts[0].statement == "Released four scheduling tools." and "edited by user" in facts[0].evidence
    c.post("/profile/candidates/approve", data={"index": "0"}, follow_redirects=False)
    facts = experience_seed.load_seed_facts(facts_path)
    assert len(facts) == 3 and facts[2].statement == "Candidate statement."
    assert experience_seed.load_seed_facts(tmp_path / "candidates.json") == []
    c.post("/profile/facts/strike", data={"index": "1"}, follow_redirects=False)
    facts = experience_seed.load_seed_facts(facts_path)
    assert [f.statement for f in facts] == ["Released four scheduling tools.", "Candidate statement."]


def test_fact_edit_refuses_a_confidential_disclosure(client):
    c, tmp_path, _db = client
    r = c.post("/profile/facts/edit", data={"index": "0", "statement": "Currently on a project under NDA."}, follow_redirects=False)
    assert "Not%20saved" in r.headers["location"]
    assert experience_seed.load_seed_facts(tmp_path / "facts.json")[0].statement == "Built agentic AI tools."


def test_settings_page_shows_rules_and_their_sources(client):
    c, _tmp, _db = client
    html = c.get("/settings").text
    assert "product manager" in html and "solutions engineer" in html and "implementation consultant" in html
    assert "raleigh" in html and "Chapel Hill" in html
    assert "combined_extraction_and_fit_assessment" in html and "claude -p" in html
    assert "policy/model_routing.v1.yaml" in html


def test_profile_and_settings_pass_the_visible_text_denylist_scan(client, tmp_path):
    c, _tmp, _db = client
    denylist = redaction.load_denylist(init_db(tmp_path / "scan.db"))
    for path in ("/profile", "/settings"):
        assert redaction.scan_for_disclosure(_visible(c.get(path).text), denylist) == [], path
