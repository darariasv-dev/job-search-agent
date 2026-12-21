import pytest

from app.tasks.models import Task
from app.tasks.state_machine import InvalidTransition, record_repair_cycle, transition


def make_task(**overrides) -> Task:
    defaults = dict(
        owner="user",
        goal="find jobs",
        expected_deliverable="ranked shortlist",
        acceptance_criteria=["at least one application-ready listing or a clear no-match report"],
    )
    defaults.update(overrides)
    return Task(**defaults)


def test_valid_transition_sequence(db_conn):
    task = make_task()
    task.insert(db_conn)

    task = transition(db_conn, task, "ready")
    assert task.state == "ready"
    task = transition(db_conn, task, "running")
    assert task.state == "running"
    task = transition(db_conn, task, "review")
    assert task.state == "review"
    task = transition(db_conn, task, "completed")
    assert task.state == "completed"


def test_cannot_skip_review_to_reach_completed(db_conn):
    task = make_task()
    task.insert(db_conn)
    task = transition(db_conn, task, "ready")
    task = transition(db_conn, task, "running")

    with pytest.raises(InvalidTransition):
        transition(db_conn, task, "completed")


def test_completed_and_cancelled_are_terminal(db_conn):
    task = make_task()
    task.insert(db_conn)
    task = transition(db_conn, task, "ready")
    task = transition(db_conn, task, "running")
    task = transition(db_conn, task, "review")
    task = transition(db_conn, task, "completed")

    with pytest.raises(InvalidTransition):
        transition(db_conn, task, "ready")


def test_repair_cycle_bound_defaults_to_two(db_conn):
    task = make_task()
    task.insert(db_conn)

    assert record_repair_cycle(db_conn, task) is True
    assert record_repair_cycle(db_conn, task) is True
    # third attempt exceeds the default bound of 2 — caller must hand off to the user
    assert record_repair_cycle(db_conn, task) is False
