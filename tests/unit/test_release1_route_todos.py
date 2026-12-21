"""Release 1 (SEE, S1.4/S1.6): route labels, user to-dos, clearance/citizenship search
flags, the assess-path requirement hook, and the todos annotator. Offline; the recon lookup
runs against a tmp sqlite built from the real migration SQL, never data/agent.db."""
import sqlite3
from pathlib import Path

from app.pipeline import eligibility_gates, route_taxonomy, todos
from app.pipeline.records import SearchResult

import re as _re

# Only the requirement_discovery table from the real migration -- the rest of that file
# references tables this offline test never needs.
MIGRATION_SQL = _re.search(
    r"CREATE TABLE IF NOT EXISTS requirement_discovery \(.*?\);",
    Path("app/db/migrations/0006_agent_submission.sql").read_text(), _re.S,
).group(0)


def _row(provider="greenhouse", url="https://job-boards.greenhouse.io/acme/jobs/1", text=""):
    return SearchResult(
        employer="Acme", title="Solutions Engineer", family="B", band="open", provider=provider,
        board_token="acme", metro="remote", workplace_type="remote", canonical_url=url, description_text=text,
    )


# --- eligibility_gates -----------------------------------------------------------------

def test_classify_for_search_must_hold():
    flags = eligibility_gates.classify_for_search("Requires an active TS/SCI clearance. U.S. citizenship required.")
    assert flags == {"clearance": "must_hold", "citizenship": "required"}


def test_classify_for_search_obtainable_and_empty():
    assert eligibility_gates.classify_for_search("Must be able to obtain a security clearance.") == {"clearance": "obtainable", "citizenship": ""}
    assert eligibility_gates.classify_for_search("We build spreadsheets.") == {"clearance": "", "citizenship": ""}


def test_derive_requirements_yields_undocumented_items_for_must_hold_and_citizenship():
    items = eligibility_gates.derive_requirements(
        "Active DoD Top Secret/SCI clearance. U.S. citizenship required.", {"EXP-001": {"statement": "Built things.", "tags": []}},
    )
    assert [i["source"] for i in items] == ["clearance", "citizenship"]
    assert all(i["status"] == "undocumented" and i["evidence"] is None for i in items)
    assert items[0]["requirement"].startswith("Active security clearance (")
    assert items[1]["requirement"].startswith("U.S. citizenship (")


def test_derive_requirements_is_silent_when_a_fact_already_speaks_to_it():
    facts = {"EXP-009": {"statement": "Hold an active Secret clearance.", "tags": ["clearance"]},
             "EXP-010": {"statement": "U.S. citizen.", "tags": []}}
    assert eligibility_gates.derive_requirements("Active clearance required. Must be a U.S. citizen.", facts) == []


def test_derive_requirements_ignores_obtainable_clearance():
    assert eligibility_gates.derive_requirements("Able to obtain a security clearance.", {}) == []


# --- route_taxonomy.search_route_label ---------------------------------------------------

def test_route_email():
    assert route_taxonomy.search_route_label("greenhouse", "mailto:jobs@acme.com", None) == "email"


def test_route_native_form_for_greenhouse_lever_ashby():
    assert route_taxonomy.search_route_label("greenhouse", "https://job-boards.greenhouse.io/acme/jobs/1", None) == "native_form"
    assert route_taxonomy.search_route_label("lever", "https://jobs.lever.co/acme/abc/apply", None) == "native_form"
    assert route_taxonomy.search_route_label("ashby", "https://jobs.ashbyhq.com/acme/abc/application", None) == "native_form"


def test_route_workday_requires_account():
    assert route_taxonomy.search_route_label("workday", "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/x", None) == "requires_account"


def test_route_recon_login_wall_wins_over_provider_default():
    recon = {"requires_account": 1, "requires_captcha": 0, "has_assessment_or_declaration": 0, "blocked_reason": None}
    assert route_taxonomy.search_route_label("greenhouse", "https://job-boards.greenhouse.io/acme/jobs/1", recon) == "login_walled"
    assert route_taxonomy.search_route_label("workday", "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/x", recon) == "requires_account"
    blocked = {"requires_account": 0, "requires_captcha": 0, "has_assessment_or_declaration": 0, "blocked_reason": "login required: 401"}
    assert route_taxonomy.search_route_label("lever", "https://jobs.lever.co/acme/abc", blocked) == "login_walled"


def test_route_redirect_when_host_is_not_the_providers_ats():
    assert route_taxonomy.search_route_label("greenhouse", "https://careers.acme.com/apply/123", None) == "redirect"


def test_route_unknown_provider_is_blank():
    assert route_taxonomy.search_route_label("manual", "https://careers.acme.com/apply/123", None) == ""
    assert route_taxonomy.search_route_label("", "", None) == ""


# --- route_taxonomy.user_todos ------------------------------------------------------------

def test_user_todos_fixed_order_and_every_source():
    recon = {"requires_account": 1, "requires_captcha": 1, "has_assessment_or_declaration": 1, "blocked_reason": None}
    assert route_taxonomy.user_todos("native_form", recon, "must_hold", "required") == [
        "create account", "clearance: must hold", "citizenship required", "captcha", "assessment/declaration",
    ]


def test_user_todos_from_route_and_obtainable_clearance():
    assert route_taxonomy.user_todos("requires_account", None, "obtainable", "") == ["create account", "clearance: obtainable"]
    assert route_taxonomy.user_todos("login_walled", None, "", "") == ["create account"]
    assert route_taxonomy.user_todos("native_form", None, "", "") == []


# --- todos.annotate_search_results ---------------------------------------------------------

def test_annotate_without_agent_db_sets_route_and_flags(tmp_path):
    row = _row(text="Requires an active Secret clearance. Must be a U.S. citizen.")
    [out] = todos.annotate_search_results([row], None, agent_db_path=tmp_path / "missing.db")
    assert out.route == "native_form"
    assert out.clearance == "must_hold"
    assert out.citizenship == "required"
    assert out.todos == ["clearance: must hold", "citizenship required"]


def test_annotate_with_recon_row_adds_captcha_and_account(tmp_path):
    db = tmp_path / "agent.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE listings (id TEXT PRIMARY KEY)")
    conn.executescript(MIGRATION_SQL)
    url = "https://job-boards.greenhouse.io/acme/jobs/1"
    conn.execute(
        "INSERT INTO requirement_discovery (id, listing_id, application_link, listing_content_hash, submission_method_supported, "
        "requires_account, requires_captcha, has_assessment_or_declaration, discovered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("r1", "l1", url, "h", 1, 1, 1, 0, "2026-09-10T00:00:00+00:00"),
    )
    conn.commit(); conn.close()
    [out] = todos.annotate_search_results([_row(url=url)], None, agent_db_path=db)
    assert out.route == "login_walled"
    assert out.todos == ["create account", "captcha"]


def test_annotate_with_db_lacking_the_table_does_not_raise(tmp_path):
    db = tmp_path / "agent.db"
    sqlite3.connect(db).execute("CREATE TABLE other (x)").connection.close()
    [out] = todos.annotate_search_results([_row()], None, agent_db_path=db)
    assert out.route == "native_form"
    assert out.todos == []


def test_annotate_never_opens_the_real_agent_db_for_writing(tmp_path):
    """The annotator must read via a mode=ro URI; a read-only file must still work."""
    db = tmp_path / "agent.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE listings (id TEXT PRIMARY KEY)")
    conn.executescript(MIGRATION_SQL); conn.commit(); conn.close()
    db.chmod(0o444)
    [out] = todos.annotate_search_results([_row()], None, agent_db_path=db)
    assert out.route == "native_form"
