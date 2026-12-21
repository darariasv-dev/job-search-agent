"""Keeps scripts/demo_outreach.py itself covered by the regression suite so it can't
silently rot -- runs the same run_demo() the CLI script calls, against a fresh temp DB
(never data/agent.db), inside the same offline_guard the real script uses.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))

from app.tools.offline_guard import offline_guard
from demo_outreach import run_demo


def test_demo_runs_end_to_end_without_error(db_conn):
    with offline_guard():
        result = run_demo(db_conn)

    assert result["selection"]["selected_contact_id"] is not None
    assert result["message"] is not None
    assert result["blocked_before_approval"] is not None  # send-without-approval was blocked
    assert result["blocked_after_edit"] is not None       # send-with-stale-approval was blocked
    assert result["send_result"]["status"] == "sent"
    assert result["send_result"]["delivery"].simulated is True
    assert result["tracker_record"]["next_action"] == "schedule_followup_conversation"
    assert result["tracker_record"]["last_event_type"] == "response_positive"
