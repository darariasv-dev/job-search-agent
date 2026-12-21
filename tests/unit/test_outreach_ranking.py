import json

from app.tasks.models import new_id, now_iso
from app.workers import outreach_contacts, outreach_ranking

EMPLOYER = "Acme Corp (sample data — not a real employer)"


def _seed_listing(conn, employer=EMPLOYER, title="Backend Engineer", bucket="application_ready"):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, compensation_status, raw_json) "
        "VALUES (?, ?, ?, 'https://example.invalid/apply', ?, ?, 'unverified', '{}')",
        (listing_id, employer, title, new_id(), now_iso()),
    )
    conn.execute(
        "INSERT INTO fit_assessments (id, listing_id, listing_content_hash, mandatory_requirements, preferred_requirements, "
        "experience_fit, work_arrangement_fit, schedule_fit, compensation_fit, bucket, open_questions, created_at) "
        "VALUES (?, ?, 'h', ?, '[]', '{}', '{}', '{}', '{}', ?, '[]', ?)",
        (new_id(), listing_id, json.dumps([{"requirement": "python", "status": "supported", "evidence": "[EXP-001] Built backend services in Python."}]), bucket, now_iso()),
    )
    conn.commit()
    return listing_id


def _contact(name, category, employer=EMPLOYER, evidence="", verified_at="2026-09-01", confidence="confirmed", personally_known=False, do_not_contact=False):
    return {
        "name": name, "employer": employer, "category": category, "relationship_evidence": evidence,
        "employment_verified_at": verified_at, "employment_confidence": confidence,
        "personally_known": personally_known, "do_not_contact": do_not_contact,
    }


def _record_simulated_sent(conn, listing_id, contact_id):
    """Directly seeds a message + simulated_sent event, bypassing drafting/approval -- this
    test only needs the resulting DB state, not the full flow (covered elsewhere)."""
    message_id = new_id()
    conn.execute(
        "INSERT INTO outreach_messages (id, listing_id, contact_id, channel, draft_text, content_hash, status, created_at, updated_at) "
        "VALUES (?, ?, ?, 'email', 'x', 'h', 'simulated_sent', ?, ?)",
        (message_id, listing_id, contact_id, now_iso(), now_iso()),
    )
    conn.execute(
        "INSERT INTO outreach_events (id, message_id, event_type, event_at, is_simulated, created_at) "
        "VALUES (?, ?, 'simulated_sent', ?, 1, ?)",
        (new_id(), message_id, now_iso(), now_iso()),
    )
    conn.commit()


def test_strong_match_relevant_recruiter_is_selected(db_conn):
    listing_id = _seed_listing(db_conn)
    contacts = outreach_contacts.import_contacts(db_conn, listing_id, [
        _contact("Jordan Lee", "recruiter", evidence="Posted this exact requisition and is the listed point of contact.", personally_known=False),
    ])
    result = outreach_ranking.rank_contacts(db_conn, listing_id)
    assert result["selected_contact_id"] == contacts[0]["id"]
    assert "recruiter" in result["rationale"].lower()


def test_recruiter_right_company_wrong_function_loses_to_stronger_evidence(db_conn):
    listing_id = _seed_listing(db_conn)
    contacts = outreach_contacts.import_contacts(db_conn, listing_id, [
        _contact("Casey Recruiter", "recruiter", evidence="Works in recruiting."),  # generic, short
        _contact("Sam Teammate", "teammate", evidence="Pairs daily with the team building this exact service.", personally_known=True),
    ])
    result = outreach_ranking.rank_contacts(db_conn, listing_id)
    teammate_id = contacts[1]["id"]
    assert result["selected_contact_id"] == teammate_id
    recruiter_rejection = next(r for r in result["rejected"] if r["contact_id"] == contacts[0]["id"])
    assert "below confidence threshold" in recruiter_rejection["reason"]


def test_teammate_with_specific_context_outranks_weak_hiring_manager(db_conn):
    listing_id = _seed_listing(db_conn)
    contacts = outreach_contacts.import_contacts(db_conn, listing_id, [
        _contact("Pat Manager", "hiring_manager", evidence=""),  # no evidence at all
        _contact("Riley Teammate", "teammate", evidence="Sits on the exact team, mentioned in their own posts about this project.", personally_known=True),
    ])
    result = outreach_ranking.rank_contacts(db_conn, listing_id)
    assert result["selected_contact_id"] == contacts[1]["id"]


def test_stale_or_uncertain_employment_is_flagged_not_hard_excluded(db_conn):
    listing_id = _seed_listing(db_conn)
    contact = {
        "name": "Alex Uncertain", "employer": EMPLOYER, "category": "hiring_manager",
        "relationship_evidence": "Listed in an old directory as the manager for this team.",
        "employment_verified_at": "2025-01-01", "employment_confidence": "uncertain",
        "personally_known": False, "do_not_contact": False,
    }
    listing = dict(db_conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
    score = outreach_ranking.score_contact(contact | {"id": "x"}, listing, [])
    assert score.stale_flag is True
    assert score.excluded_reason is None  # never a hard exclusion by itself


def test_duplicate_contact_across_opportunities_is_excluded(db_conn):
    listing_a = _seed_listing(db_conn, title="Backend Engineer A")
    listing_b = _seed_listing(db_conn, title="Backend Engineer B")
    contact_a = outreach_contacts.import_contacts(db_conn, listing_a, [
        _contact("Jordan Lee", "recruiter", evidence="Posted this exact requisition and is the listed point of contact."),
    ])[0]
    _record_simulated_sent(db_conn, listing_a, contact_a["id"])

    contact_b = outreach_contacts.import_contacts(db_conn, listing_b, [
        _contact("Jordan Lee", "recruiter", evidence="Also listed as the recruiter for this second opening."),
    ])[0]
    result = outreach_ranking.rank_contacts(db_conn, listing_b)
    assert result["selected_contact_id"] is None
    rejection = next(r for r in result["rejected"] if r["contact_id"] == contact_b["id"])
    assert "already contacted" in rejection["reason"]
    assert listing_a in rejection["reason"]


def test_no_eligible_contact_returns_insufficient_evidence(db_conn):
    listing_id = _seed_listing(db_conn)
    outreach_contacts.import_contacts(db_conn, listing_id, [
        _contact("Wrong Employer", "recruiter", employer="Other Corp (sample data — not a real employer)", evidence="Strong evidence but wrong company."),
        _contact("Blocked Contact", "teammate", evidence="Strong evidence.", do_not_contact=True),
        _contact("Weak Recruiter", "recruiter", evidence=""),
    ])
    result = outreach_ranking.rank_contacts(db_conn, listing_id)
    assert result["selected_contact_id"] is None
    assert "insufficient evidence" in result["rationale"].lower()
    assert len(result["rejected"]) == 3
