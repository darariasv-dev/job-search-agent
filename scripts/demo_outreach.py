#!/usr/bin/env python3
"""Local, offline, no-network/no-model/no-browser demonstration of the outreach workflow MVP.

Run: python scripts/demo_outreach.py

Everything here is fictional/simulated data (see the "(sample data...)"/"(fictional...)"
labels on every name) in a throwaway temp database -- data/agent.db is never opened. The
entire run happens inside app.tools.offline_guard.offline_guard(), which actively raises if
any code path attempts a real network call, a real model invocation, a real browser launch,
or a real credential read.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.db.connection import init_db
from app.tasks import approval_gates
from app.tools.offline_guard import offline_guard
from app.workers import (
    experience_facts,
    fit,
    intake,
    outreach,
    outreach_contacts,
    outreach_drafting,
    outreach_messages,
    outreach_response,
    sourcing,
)


def _seed(conn) -> str:
    intake.save_answers(
        conn,
        {
            "resume_text": "Experienced backend engineer skilled in python, sql, rest apis, "
            "distributed systems, and remote team collaboration.",
            "target_titles": "Backend Engineer",
            "seniority": "senior",
            "employment_type": "full-time",
            "state_of_residence": "North Carolina",
            "max_office_days_per_week": "2",
            "availability_hours": "standard business hours, flexible",
            "work_authorization": "US citizen, no sponsorship needed",
        },
    )
    profile = intake.get_profile(conn)
    ingest_result = sourcing.ingest_listings(conn, profile)
    listing_id = ingest_result["kept_listing_ids"][0]
    listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())
    raw = sourcing.get_listing_raw_requirements(conn, listing_id)

    for tag, statement in [
        ("python", "Built backend services in Python for five years."),
        ("sql", "Wrote and optimized SQL queries against production databases."),
        ("rest apis", "Designed and maintained REST APIs for internal and external clients."),
    ]:
        fact = experience_facts.create_fact(conn, "tool", statement, tags=[tag])
        experience_facts.approve_fact(conn, fact["id"])

    facts = experience_facts.get_approved_facts(conn)
    assessment = fit.mock_assess_fit(profile, listing, raw, facts=facts)
    fit.save_assessment(conn, listing_id, listing["content_hash"], assessment)

    outreach_contacts.import_contacts(conn, listing_id, outreach_contacts.load_candidate_contacts()["FIX-001"])
    return listing_id


def run_demo(conn, as_of=None) -> dict:
    """Pure(ish) driver -- returns every intermediate result so a test can assert on the
    actual data, not just eyeball printed text. Printing happens in main() below."""
    listing_id = _seed(conn)
    listing = dict(conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone())

    outcome = outreach.run_outreach_for_listing(conn, listing_id)
    selection = outcome["selection"]
    message = outcome["message"]

    blocked_before_approval = None
    try:
        outreach_response.simulate_send(conn, message["id"], as_of=as_of)
    except approval_gates.ApprovalRequired as exc:
        blocked_before_approval = str(exc)

    approval_id = outreach_messages.approve_message(conn, message["id"])

    edited_draft = outreach_drafting.DraftResult(
        channel=message["channel"], draft_text=message["draft_text"] + "\n\nP.S. Happy to share more detail if useful.",
        cited_fact_ids=json.loads(message["cited_fact_ids_json"]),
    )
    edited_message = outreach_messages.build_message_record(conn, listing_id, message["contact_id"], edited_draft)

    blocked_after_edit = None
    try:
        outreach_response.simulate_send(conn, edited_message["id"], as_of=as_of)
    except approval_gates.ApprovalRequired as exc:
        blocked_after_edit = str(exc)

    outreach_messages.approve_message(conn, edited_message["id"])
    send_result = outreach_response.simulate_send(conn, edited_message["id"], as_of=as_of)
    outreach_response.record_reply(conn, edited_message["id"], "positive", as_of=as_of)
    tracker_record = outreach_response.latest_status(conn, edited_message["id"])

    return {
        "listing": listing,
        "selection": selection,
        "message": message,
        "blocked_before_approval": blocked_before_approval,
        "approval_id": approval_id,
        "edited_message": edited_message,
        "blocked_after_edit": blocked_after_edit,
        "send_result": send_result,
        "tracker_record": tracker_record,
    }


def _print_result(result: dict) -> None:
    listing = result["listing"]
    selection = result["selection"]
    message = result["message"]

    print("=== Outreach Demo (all data is fixture/simulated -- nothing here is a real person, employer, or message) ===\n")
    print(f"Opportunity: {listing['title']} @ {listing['employer']}")
    print()
    print(f"Selected contact rationale: {selection['rationale']}")
    if selection["purpose"]:
        print(f"Purpose: {selection['purpose']}")
    print()
    print("Rejected candidates:")
    for r in selection["rejected"]:
        print(f"  - {r['name']} ({r['category']}): {r['reason']}")
    print()
    print(f"Draft message (channel: {message['channel']}):")
    print('  """')
    for line in message["draft_text"].splitlines():
        print(f"  {line}")
    print('  """')
    print()
    print("--- Attempting to send WITHOUT approval ---")
    print(f"  Blocked: {result['blocked_before_approval']}")
    print()
    print("--- Approving exact draft, then editing it ---")
    print(f"  Approved ({result['approval_id']}).")
    print("  Draft edited.")
    print(f"  Attempting send with the STALE approval -> Blocked: {result['blocked_after_edit']}")
    print()
    print("--- Re-approving the edited draft and sending ---")
    print(f"  {result['send_result']['delivery'].label}")
    print()
    print("--- Simulated response: positive ---")
    print(f"  Tracker record: {result['tracker_record']}")
    print()
    print("=== Demo complete. offline_guard was active throughout; no network, model, or browser call occurred. ===")


def main() -> None:
    temp_dir = Path(tempfile.mkdtemp(prefix="outreach_demo_"))
    db_path = temp_dir / "outreach_demo.db"
    print(f"(using a disposable temp database at {db_path} -- data/agent.db is never touched)\n")

    with offline_guard():
        conn = init_db(db_path)
        try:
            result = run_demo(conn)
        finally:
            conn.close()

    _print_result(result)


if __name__ == "__main__":
    main()
