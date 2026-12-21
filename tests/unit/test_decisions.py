from app.tasks.decisions import log_decision
from app.tasks.models import Task


def _make_task(conn) -> str:
    task = Task(
        owner="user", goal="Test task", expected_deliverable="x",
        acceptance_criteria=["x"], priority=1,
    )
    task.insert(conn)
    return task.id


def test_log_decision_inserts_one_finding_message(db_conn):
    task_id = _make_task(db_conn)
    log_decision(
        db_conn, task_id, "sourcing_worker",
        action="Start job search", evidence="target_titles='Backend Engineer'",
        expected_deliverable="ranked shortlist",
    )
    rows = db_conn.execute("SELECT * FROM messages WHERE task_id = ?", (task_id,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["message_type"] == "finding"
    assert "Action: Start job search" in rows[0]["content"]
    assert "Evidence: target_titles='Backend Engineer'" in rows[0]["content"]
    assert "Expected deliverable: ranked shortlist" in rows[0]["content"]


def test_log_decision_includes_uncertainty_when_given(db_conn):
    task_id = _make_task(db_conn)
    log_decision(
        db_conn, task_id, "verification",
        action="Verify listing", evidence="HTTP 404, no closure marker found",
        expected_deliverable="confirmed active/closed status",
        uncertainty="inaccessible does not confirm closure",
    )
    row = db_conn.execute("SELECT content FROM messages WHERE task_id = ?", (task_id,)).fetchone()
    assert "Unresolved uncertainty: inaccessible does not confirm closure" in row["content"]


def test_log_decision_omits_uncertainty_line_when_not_given(db_conn):
    task_id = _make_task(db_conn)
    log_decision(db_conn, task_id, "sourcing_worker", action="A", evidence="B", expected_deliverable="C")
    row = db_conn.execute("SELECT content FROM messages WHERE task_id = ?", (task_id,)).fetchone()
    assert "Unresolved uncertainty" not in row["content"]


def test_log_decision_artifact_refs_round_trip(db_conn):
    import json

    task_id = _make_task(db_conn)
    log_decision(
        db_conn, task_id, "sourcing_worker", action="A", evidence="B", expected_deliverable="C",
        artifact_refs=["listing-123"],
    )
    row = db_conn.execute("SELECT artifact_refs FROM messages WHERE task_id = ?", (task_id,)).fetchone()
    assert json.loads(row["artifact_refs"]) == ["listing-123"]


def test_log_decision_idempotency_key_inserts_once(db_conn):
    task_id = _make_task(db_conn)
    log_decision(db_conn, task_id, "sourcing_worker", action="A", evidence="B", expected_deliverable="C", idempotency_key="dup-key")
    log_decision(db_conn, task_id, "sourcing_worker", action="A", evidence="B", expected_deliverable="C", idempotency_key="dup-key")
    rows = db_conn.execute("SELECT * FROM messages WHERE task_id = ?", (task_id,)).fetchall()
    assert len(rows) == 1
