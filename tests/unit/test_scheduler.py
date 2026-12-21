from app.orchestrator.scheduler import next_task
from app.tasks.models import Task
from app.tasks.state_machine import transition


def test_next_task_prefers_higher_priority(db_conn):
    low = Task(owner="u", goal="low", expected_deliverable="d", acceptance_criteria=["x"], priority=1)
    high = Task(owner="u", goal="high", expected_deliverable="d", acceptance_criteria=["x"], priority=5)
    low.insert(db_conn)
    high.insert(db_conn)
    transition(db_conn, low, "ready")
    transition(db_conn, high, "ready")

    chosen = next_task(db_conn)
    assert chosen.id == high.id


def test_next_task_skips_tasks_with_unmet_dependencies(db_conn):
    dep = Task(owner="u", goal="dependency", expected_deliverable="d", acceptance_criteria=["x"])
    dependent = Task(
        owner="u",
        goal="dependent",
        expected_deliverable="d",
        acceptance_criteria=["x"],
        priority=10,
        dependencies=[],
    )
    dep.insert(db_conn)
    dependent.dependencies = [dep.id]
    dependent.insert(db_conn)
    transition(db_conn, dependent, "ready")
    # dep is still "queued", not "completed" — dependent must not be chosen

    chosen = next_task(db_conn)
    assert chosen is None


def test_next_task_returns_none_when_nothing_ready(db_conn):
    assert next_task(db_conn) is None
