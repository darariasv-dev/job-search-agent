import json

import pytest

from app.tasks.models import new_id, now_iso
from app.tools import outreach_lint
from app.workers import experience_facts, outreach, outreach_contacts, outreach_drafting

EMPLOYER = "Acme Corp (sample data — not a real employer)"


def _seed_listing(conn, mandatory=None, preferred=None, bucket="application_ready", open_questions=None, salary_min=None, salary_max=None, remote_eligible=None):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status, raw_json, salary_min, salary_max, remote_eligible_locations) "
        "VALUES (?, ?, 'Backend Engineer', 'https://example.invalid/apply', ?, ?, ?, '{}', ?, ?, ?)",
        (listing_id, EMPLOYER, new_id(), now_iso(), "unverified" if salary_max is None else "confirmed", salary_min, salary_max, json.dumps(remote_eligible or [])),
    )
    conn.execute(
        "INSERT INTO fit_assessments (id, listing_id, listing_content_hash, mandatory_requirements, preferred_requirements, "
        "experience_fit, work_arrangement_fit, schedule_fit, compensation_fit, bucket, open_questions, created_at) "
        "VALUES (?, ?, 'h', ?, ?, '{}', '{}', '{}', '{}', ?, ?, ?)",
        (new_id(), listing_id, json.dumps(mandatory or []), json.dumps(preferred or []), bucket, json.dumps(open_questions or []), now_iso()),
    )
    conn.commit()
    return listing_id


def _approved_fact(conn, statement, tags=None):
    fact = experience_facts.create_fact(conn, "tool", statement, tags=tags or [])
    return experience_facts.approve_fact(conn, fact["id"])


def _contact(name="Jordan Lee", category="recruiter", evidence="Posted this exact requisition."):
    return {"name": name, "employer": EMPLOYER, "category": category, "relationship_evidence": evidence, "employment_verified_at": now_iso()[:10], "employment_confidence": "confirmed"}


def test_missing_but_not_confirmed_absent_qualification_produces_clarification_question(db_conn):
    listing_id = _seed_listing(db_conn, mandatory=[{"requirement": "kubernetes", "status": "undocumented", "evidence": None}])
    contact = outreach_contacts.import_contacts(db_conn, listing_id, [_contact()])[0]
    draft = outreach_drafting.draft_message(db_conn, listing_id, contact)
    assert draft.cited_fact_ids == []
    assert len(draft.clarification_questions) == 1
    assert "Could you tell me more" in draft.draft_text


def test_unknown_salary_or_remote_eligibility_is_not_asserted_as_fact(db_conn):
    listing_id = _seed_listing(db_conn, mandatory=[{"requirement": "python", "status": "supported", "evidence": "[EXP-001] Built things in Python."}], salary_min=None, salary_max=None, remote_eligible=[])
    _approved_fact(db_conn, "Built things in Python.")
    contact = outreach_contacts.import_contacts(db_conn, listing_id, [_contact()])[0]
    draft = outreach_drafting.draft_message(db_conn, listing_id, contact)
    assert "$" not in draft.draft_text
    assert "salary" not in draft.draft_text.lower()


def test_excluded_bucket_produces_no_draft_at_all(db_conn):
    listing_id = _seed_listing(db_conn, mandatory=[{"requirement": "clearance", "status": "undocumented", "evidence": None}], bucket="excluded")
    outreach_contacts.import_contacts(db_conn, listing_id, [_contact()])
    result = outreach.run_outreach_for_listing(db_conn, listing_id)
    assert result["selection"] is None
    assert result["message"] is None
    assert "excluded" in result["reason"].lower()


def test_private_context_is_caught_by_redaction(db_conn):
    db_conn.execute("INSERT OR IGNORE INTO private_preferences (id, updated_at) VALUES ('default', datetime('now'))")
    db_conn.execute("UPDATE private_preferences SET confidential_name = ? WHERE id = 'default'", ("Globex Holdings",))
    db_conn.commit()
    poisoned_draft = "Hi Jordan, I'm currently on a project with Globex Holdings and wanted to reach out."
    with pytest.raises(outreach_lint.OutreachFabricationDetected):
        outreach_lint.lint_outreach_draft(db_conn, poisoned_draft, [], {}, "Globex Holdings", requires_citation=False)


def test_grounding_text_allows_opportunitys_own_title_and_requirement_without_false_flag(db_conn):
    listing_id = _seed_listing(db_conn, mandatory=[{"requirement": "Kubernetes orchestration", "status": "supported", "evidence": "[EXP-001] Ran Kubernetes clusters in production."}])
    _approved_fact(db_conn, "Ran Kubernetes clusters in production.")
    contact = outreach_contacts.import_contacts(db_conn, listing_id, [_contact()])[0]
    # Must not raise -- the listing's own title ("Backend Engineer") and requirement text
    # ("Kubernetes orchestration") appear in the draft and must be recognized as grounded.
    draft = outreach_drafting.draft_message(db_conn, listing_id, contact)
    assert "Backend Engineer" in draft.draft_text
