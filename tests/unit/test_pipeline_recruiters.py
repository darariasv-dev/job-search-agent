"""app.pipeline.recruiters: named contacts a posting itself names (never inferred), hand-
openable LinkedIn search URLs (never requested), and a 3-sentence draft that passes the
same outreach lint as every other outreach draft."""
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from app.db.connection import init_db
from app.pipeline import recruiters
from app.tools.experience_seed import SeedFact, seed_pilot_facts
from app.workers import experience_facts

PLAIN_POSTING = (
    "We are looking for a Solutions Engineer to join us. You will work with customers on "
    "deployments. This is a remote role."
)
FRAUD_BOILERPLATE = (
    "Please be aware of fraudulent job postings and individuals impersonating Acme recruiters. "
    "If you need an accommodation due to a disability, please contact us at recruiting@acme.com."
)


def _conn():
    conn = init_db(Path(":memory:"))
    seed_pilot_facts(conn, [
        SeedFact(fact_type="responsibility", statement="Built scheduling workflows using Claude Code (subagents, hooks, MCP servers) for enterprise customers.",
                 employer="Initech", role="Solutions Engineer", start_date="2020", end_date="2022"),
        SeedFact(fact_type="outcome", statement="Cut ticket turnaround by 25% by adding usage tracking and a weekly team dashboard.",
                 employer="Initech", role="Solutions Engineer", start_date="2020", end_date="2022"),
    ])
    facts_by_id = {f["display_id"]: f for f in experience_facts.get_approved_facts(conn)}
    return conn, facts_by_id


@dataclass
class _Row:
    employer: str
    title: str
    canonical_url: str


def test_named_recruiter_and_personal_email_are_extracted_with_verbatim_evidence():
    text = (
        "About the role. Questions? Reach out to Jordan Lee, our recruiter, at jordan.lee@acme.com. "
        "The hiring manager is Priya Natarajan."
    )
    contacts = recruiters.extract_named_contacts(text)
    kinds = {(c["kind"], c["value"]) for c in contacts}
    assert ("recruiter", "Jordan Lee") in kinds
    assert ("hiring_manager", "Priya Natarajan") in kinds
    assert ("email", "jordan.lee@acme.com") in kinds
    for c in contacts:
        assert c["evidence"] in text


def test_generic_inbox_and_fraud_boilerplate_are_skipped():
    contacts = recruiters.extract_named_contacts(FRAUD_BOILERPLATE)
    assert contacts == []


def test_plain_posting_yields_no_contacts():
    assert recruiters.extract_named_contacts(PLAIN_POSTING) == []
    assert recruiters.extract_named_contacts("") == []


def test_team_names_are_extracted_without_leading_stopwords():
    text = "You will join the Forward Deployed Engineering team. Our Commercial Vertical is growing."
    contacts = recruiters.extract_named_contacts(text)
    teams = [c["value"] for c in contacts if c["kind"] == "team"]
    assert "Forward Deployed Engineering team" in teams
    assert "Commercial Vertical" in teams


def test_search_urls_are_encoded_and_make_no_requests():
    with patch("httpx.get", side_effect=AssertionError("no network allowed")):
        urls = recruiters.linkedin_people_search_urls("Examplesoft", "AI Rollout Advisor, Solutions Engineer", ["Commercial Vertical"])
    labels = [u["label"] for u in urls]
    assert labels[:3] == ["recruiter", "talent acquisition", "role peers"]
    assert any(u["label"].startswith("hiring manager") for u in urls)
    assert all(u["url"].startswith("https://www.linkedin.com/search/results/people/?keywords=") for u in urls)
    assert "Examplesoft%20recruiter" in urls[0]["url"]
    assert "solutions%20engineer" in urls[2]["url"]
    assert " " not in urls[3]["url"]


def test_draft_passes_lint_with_a_grounding_fact():
    conn, facts_by_id = _conn()
    fact = facts_by_id["EXP-001"]
    result = recruiters.draft_recruiter_message(
        conn, "Examplesoft", "AI Rollout Advisor, Solutions Engineer",
        "https://job-boards.greenhouse.io/examplesoft2/jobs/9200001", facts_by_id, fact,
    )
    assert result["lint"] == "PASS"
    assert result["cited_fact_ids"] == ["EXP-001"]
    assert fact["statement"] in result["text"]
    assert result["text"].count(". ") + result["text"].count("? ") >= 2
    assert result["retried_without_parenthetical"] is False


def test_draft_without_grounding_fact_asks_instead_of_claiming():
    conn, facts_by_id = _conn()
    result = recruiters.draft_recruiter_message(conn, "Acme", "Solutions Engineer", "https://x", facts_by_id, None)
    assert result["lint"] == "PASS"
    assert result["cited_fact_ids"] == []
    assert "welcome the chance" in result["text"]


def test_parenthetical_suffix_that_trips_the_denylist_is_retried_without_it():
    conn, facts_by_id = _conn()
    # The suffix matches the seeded project-code pattern \bPRJ[- ]?\d{3,4}.
    result = recruiters.draft_recruiter_message(
        conn, "zephyr.ai", "Product Manager, Growth (PRJ-1234)", "https://x", facts_by_id, facts_by_id["EXP-002"],
    )
    assert result["retried_without_parenthetical"] is True
    assert result["title_reference"] == "Product Manager, Growth"
    assert result["lint"] == "PASS"
    assert "(PRJ-1234)" not in result["text"]


def test_grounding_fact_selection_is_deterministic_overlap():
    _, facts_by_id = _conn()
    chosen = recruiters.select_grounding_fact(facts_by_id, "Analytics Dashboards Product Manager", "performance dashboards and instrumentation")
    assert chosen["display_id"] == "EXP-002"
    assert recruiters.select_grounding_fact({}, "x", "y") is None


def test_recruiter_pack_combines_everything_for_one_row():
    conn, facts_by_id = _conn()
    row = _Row("Examplesoft", "AI Rollout Advisor, Solutions Engineer", "https://job-boards.greenhouse.io/examplesoft2/jobs/9200001")
    pack = recruiters.recruiter_pack_for_listing(conn, row, "Build scheduling workflows with Claude Code for enterprise customers. Join the Solutions Engineering team.", facts_by_id)
    assert pack["contacts"] and pack["contacts"][0]["kind"] == "team"
    assert pack["grounding_fact_id"] == "EXP-001"
    assert pack["draft"]["lint"] == "PASS"
    assert any("Solutions Engineering team" in u["keywords"] for u in pack["search_urls"])
