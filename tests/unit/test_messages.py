from app.tasks.models import Message, Task, list_messages


def test_message_idempotency_key_prevents_duplicate_insert(db_conn):
    task = Task(owner="user", goal="g", expected_deliverable="d", acceptance_criteria=["x"])
    task.insert(db_conn)

    m1 = Message(
        task_id=task.id,
        sender="coordinator",
        recipient="user",
        message_type="question",
        content="What's your target salary range?",
        idempotency_key="ask-salary-once",
    )
    m1.insert(db_conn)

    m2 = Message(
        task_id=task.id,
        sender="coordinator",
        recipient="user",
        message_type="question",
        content="What's your target salary range? (retry)",
        idempotency_key="ask-salary-once",
    )
    m2.insert(db_conn)

    messages = list_messages(db_conn, task.id)
    assert len(messages) == 1
    assert messages[0]["content"] == "What's your target salary range?"


def test_message_content_must_stay_a_short_summary():
    import pytest

    with pytest.raises(ValueError):
        Message(
            task_id="t1",
            sender="a",
            recipient="b",
            message_type="finding",
            content="x" * 3001,
        )
