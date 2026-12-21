"""facts_hash covers statements, not only ids (2026-09-13): an amended statement under an
unchanged id must invalidate cached assessments and trip the facts_watch baseline."""
from app.pipeline import loaders

F = [{"display_id": "EXP-001", "statement": "Built X.", "approved": True},
     {"display_id": "EXP-002", "statement": "Owned Y.", "approved": True},
     {"display_id": "EXP-003", "statement": "Draft only.", "approved": False}]


def test_hash_is_order_independent_and_ignores_unapproved():
    a = loaders.facts_hash(F)
    assert a == loaders.facts_hash(list(reversed(F)))
    assert a == loaders.facts_hash([f for f in F if f["approved"]])


def test_amending_a_statement_under_the_same_id_changes_the_hash():
    a = loaders.facts_hash(F)
    amended = [dict(F[0], statement="Built X — with QRX and WidgetScope."), F[1], F[2]]
    assert loaders.facts_hash(amended) != a


def test_adding_an_approved_fact_changes_the_hash():
    assert loaders.facts_hash(F + [{"display_id": "EXP-004", "statement": "New.", "approved": True}]) != loaders.facts_hash(F)
