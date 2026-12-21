from app.db.connection import init_db
from app.pipeline import stages
from app.pipeline.records import Assessment, OpenEvidence, RequirementAssessment


def _open_stub(_url):
    """Section C4: draft() now re-verifies open status live by default -- these tests aren't
    testing that, so they stub it to "open" and stay focused on fabrication-lint blocking."""
    return OpenEvidence(checked_at="now", open_status="open")


def make_assessment(**overrides):
    defaults = dict(
        employer="Acme", provider="greenhouse", board_token="acme", provider_job_id="1",
        source_url="u", canonical_url="u", title="AI Product Manager", location_raw=None,
        retrieved_at="now", content_hash="hash1",
    )
    defaults.update(overrides)
    return Assessment(**defaults)


def test_draft_lint_blocks_denylist(tmp_path):
    """Section A5, named test: a fact whose statement carries a denylist term (here, the
    generic git-tracked "under nda" pattern -- app/db/migrations/0010_confidentiality_denylist.sql)
    must block the draft, never silently ship it."""
    facts_by_id = {
        "EXP-001": {"display_id": "EXP-001", "statement": "Led a project under NDA for a hardware maker."}
    }
    assessment = make_assessment(
        requirements=[RequirementAssessment(text="Hardware experience", kind="preferred", state="supported", fact_ids=["EXP-001"])]
    )
    conn = init_db(tmp_path / "lint.db")
    try:
        package = stages.draft(conn, assessment, facts_by_id, open_status_checker=_open_stub)
    finally:
        conn.close()

    assert package.lint_result.startswith("BLOCKED:")
    assert "under nda" in package.lint_result.lower()


def test_draft_lint_passes_for_a_clean_fact(tmp_path):
    facts_by_id = {
        "EXP-001": {"display_id": "EXP-001", "statement": "Released 3 AI content-generation features used by 40 customers."}
    }
    assessment = make_assessment(
        requirements=[RequirementAssessment(text="AI experience", kind="must", state="supported", fact_ids=["EXP-001"])]
    )
    conn = init_db(tmp_path / "lint.db")
    try:
        package = stages.draft(conn, assessment, facts_by_id, open_status_checker=_open_stub)
    finally:
        conn.close()
    assert package.lint_result == "passed"


def test_draft_blocks_on_a_closed_open_status_reverification(tmp_path):
    """Section C4: a closed open-status re-check must block the draft exactly like a
    fabrication-lint failure does -- never silently drafted."""
    facts_by_id = {
        "EXP-001": {"display_id": "EXP-001", "statement": "Released 3 AI content-generation features used by 40 customers."}
    }
    assessment = make_assessment(
        requirements=[RequirementAssessment(text="AI experience", kind="must", state="supported", fact_ids=["EXP-001"])]
    )

    def _closed_stub(_url):
        from app.pipeline.records import OpenEvidence
        return OpenEvidence(checked_at="now", http_status=404, final_url="u", open_status="closed")

    conn = init_db(tmp_path / "lint.db")
    try:
        package = stages.draft(conn, assessment, facts_by_id, open_status_checker=_closed_stub)
    finally:
        conn.close()

    assert package.lint_result.startswith("BLOCKED:")
    assert "closed" in package.lint_result.lower()
    assert package.open_evidence.open_status == "closed"


def test_draft_defaults_to_the_real_reverify_open_status_when_no_checker_given(tmp_path):
    """Proves draft() really does wire in stages.reverify_open_status by default (mocked at
    the httpx boundary here, never a real request) -- not just accepting the parameter."""
    from unittest.mock import MagicMock, patch

    facts_by_id = {
        "EXP-001": {"display_id": "EXP-001", "statement": "Released 3 AI content-generation features used by 40 customers."}
    }
    assessment = make_assessment(
        requirements=[RequirementAssessment(text="AI experience", kind="must", state="supported", fact_ids=["EXP-001"])]
    )
    fake_resp = MagicMock(status_code=200, url="u", history=[])
    conn = init_db(tmp_path / "lint.db")
    try:
        with patch("httpx.get", return_value=fake_resp):
            package = stages.draft(conn, assessment, facts_by_id)
    finally:
        conn.close()
    assert package.lint_result == "passed"
    assert package.open_evidence.open_status == "open"


def test_draft_skips_credential_statement_and_skills_facts_for_the_first_experience_fact(tmp_path):
    """2026-10-29: a requirement whose first cited fact was a degree, a skills list, or the
    user's self-description rendered that fact as an experience bullet and failed the cheat
    sheet. The draft now takes the first cited fact that is experience, or no bullet."""
    facts_by_id = {
        "EXP-013": {"display_id": "EXP-013", "fact_type": "credential", "statement": "B.S., Economics, Example State University"},
        "EXP-022": {"display_id": "EXP-022", "fact_type": "user_statement", "statement": "Customer-first outlook, at ease in planning"},
        "EXP-033": {"display_id": "EXP-033", "fact_type": "tool", "tags": ["skills", "tools"], "statement": "Core skills: Python; Jira"},
        "EXP-001": {"display_id": "EXP-001", "fact_type": "outcome", "statement": "Released 3 AI content-generation features used by 40 customers."},
    }
    assessment = make_assessment(requirements=[
        RequirementAssessment(text="Bachelor's degree", kind="must", state="supported", fact_ids=["EXP-013"]),
        RequirementAssessment(text="AI experience", kind="must", state="supported", fact_ids=["EXP-022", "EXP-033", "EXP-001"]),
    ])
    conn = init_db(tmp_path / "lint.db")
    try:
        package = stages.draft(conn, assessment, facts_by_id, open_status_checker=_open_stub)
    finally:
        conn.close()
    assert [b.fact_id for b in package.bullet_provenance] == ["EXP-001"]


def test_draft_skips_a_fact_the_user_omitted_for_this_posting(tmp_path):
    """2026-10-30: `jobs omit <fact> --link <url>` leaves that fact out of that posting's
    resume (a bullet with no real number to give); other postings still get it."""
    from app.pipeline import translations

    facts_by_id = {
        "EXP-027": {"display_id": "EXP-027", "fact_type": "responsibility", "statement": "Turned quarterly goals into a ranked feature list."},
        "EXP-001": {"display_id": "EXP-001", "fact_type": "outcome", "statement": "Released 3 AI content-generation features used by 40 customers."},
    }
    reqs = [RequirementAssessment(text="AI experience", kind="must", state="supported", fact_ids=["EXP-027", "EXP-001"])]
    translations.omit("EXP-027", "u")
    assert translations.get_for("EXP-027", "u") is None
    conn = init_db(tmp_path / "lint.db")
    try:
        here = stages.draft(conn, make_assessment(requirements=reqs), facts_by_id, open_status_checker=_open_stub)
        elsewhere = stages.draft(conn, make_assessment(requirements=reqs, canonical_url="other"), facts_by_id, open_status_checker=_open_stub)
    finally:
        conn.close()
    assert [b.fact_id for b in here.bullet_provenance] == ["EXP-001"]
    assert [b.fact_id for b in elsewhere.bullet_provenance] == ["EXP-027"]
