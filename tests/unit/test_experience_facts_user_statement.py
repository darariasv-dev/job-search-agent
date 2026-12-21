"""Caught live 2026-09-13 (Examplesoft re-assess): app.pipeline.answers records an affirmed
answer as fact_type "user_statement", but experience_facts.create_fact only knew five types,
so seeding the facts file raised UnknownFactType and every later `assess` failed before its
model call. The type is now first-class end to end: create -> approved list -> prompt block."""
from app.db.connection import init_db
from app.pipeline import answers
from app.workers import experience_facts


def test_user_statement_is_a_recognized_fact_type_end_to_end(tmp_path):
    assert answers.FACT_TYPE_USER_STATEMENT in experience_facts.FACT_TYPES
    conn = init_db(tmp_path / "ledger.db")
    fact = experience_facts.create_fact(
        conn, answers.FACT_TYPE_USER_STATEMENT, "Customer-first outlook, at ease in planning conversations",
        evidence="user statement 2026-01-01 -- answers: Customer-first outlook", approved=True,
    )
    approved = experience_facts.get_approved_facts(conn)
    assert [f["id"] for f in approved] == [fact["id"]]
    block = experience_facts.format_facts_for_prompt(approved)
    assert "user_statement" in block and "Customer-first outlook" in block
