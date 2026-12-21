import pytest

from app.workers import experience_facts


def test_create_fact_assigns_sequential_display_ids(db_conn):
    f1 = experience_facts.create_fact(db_conn, "tool", "Used Python daily.")
    f2 = experience_facts.create_fact(db_conn, "tool", "Used SQL daily.")
    assert f1["display_id"] == "EXP-001"
    assert f2["display_id"] == "EXP-002"


def test_create_fact_rejects_unknown_fact_type(db_conn):
    with pytest.raises(experience_facts.UnknownFactType):
        experience_facts.create_fact(db_conn, "bogus_type", "statement")


def test_new_fact_is_not_approved_by_default(db_conn):
    fact = experience_facts.create_fact(db_conn, "tool", "Used Python daily.")
    assert fact["approved"] == 0
    assert experience_facts.get_approved_facts(db_conn) == []


def test_approve_fact_makes_it_visible_to_get_approved_facts(db_conn):
    fact = experience_facts.create_fact(db_conn, "tool", "Used Python daily.")
    experience_facts.approve_fact(db_conn, fact["id"])
    approved = experience_facts.get_approved_facts(db_conn)
    assert len(approved) == 1
    assert approved[0]["display_id"] == fact["display_id"]


def test_supersede_fact_excludes_old_row_and_includes_new_one(db_conn):
    fact = experience_facts.create_fact(db_conn, "tool", "Used Python daily.", approved=True)
    new_fact = experience_facts.supersede_fact(db_conn, fact["id"], statement="Used Python and Go daily.")
    approved = experience_facts.get_approved_facts(db_conn)
    approved_ids = {f["id"] for f in approved}
    assert fact["id"] not in approved_ids
    assert new_fact["id"] in approved_ids
    assert new_fact["statement"] == "Used Python and Go daily."


def test_supersede_fact_unknown_id_raises(db_conn):
    with pytest.raises(ValueError):
        experience_facts.supersede_fact(db_conn, "does-not-exist", statement="x")


def test_format_facts_for_prompt_empty_list():
    assert "no structured facts" in experience_facts.format_facts_for_prompt([])


def test_format_facts_for_prompt_includes_display_id_and_statement(db_conn):
    fact = experience_facts.create_fact(db_conn, "tool", "Used Python daily.", employer="Acme", approved=True)
    block = experience_facts.format_facts_for_prompt([fact])
    assert fact["display_id"] in block
    assert "Used Python daily." in block
    assert "Acme" in block
