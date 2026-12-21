from pathlib import Path

from app.db.connection import init_db
from app.tools.experience_seed import (
    DEFAULT_SEED_FACTS,
    SeedFact,
    load_seed_facts,
    save_seed_facts,
    seed_pilot_facts,
)
from app.workers import experience_facts


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "facts.json"
    facts = [SeedFact(fact_type="tool", statement="Built X.", tags=["x"])]
    save_seed_facts(facts, path)
    loaded = load_seed_facts(path)
    assert loaded == facts


def test_load_returns_empty_list_when_not_yet_persisted(tmp_path):
    assert load_seed_facts(tmp_path / "missing.json") == []


def test_seed_pilot_facts_creates_already_approved_facts(tmp_path):
    conn = init_db(tmp_path / "pilot.db")
    created = seed_pilot_facts(conn, facts=[SeedFact(fact_type="outcome", statement="Improved X by 40%.")])
    assert len(created) == 1
    assert created[0]["approved"] == 1

    approved = experience_facts.get_approved_facts(conn)
    assert len(approved) == 1
    assert approved[0]["statement"] == "Improved X by 40%."


def test_seed_pilot_facts_defaults_to_persisted_seed_when_none_given(tmp_path, monkeypatch):
    seed_path = tmp_path / "facts.json"
    save_seed_facts([SeedFact(fact_type="tool", statement="Persisted seed statement.")], seed_path)
    monkeypatch.setattr("app.tools.experience_seed.DEFAULT_PATH", seed_path)

    conn = init_db(tmp_path / "pilot.db")
    created = seed_pilot_facts(conn)
    assert len(created) == 1
    assert created[0]["statement"] == "Persisted seed statement."


def test_no_facts_are_hardcoded_in_the_tracked_seed_module(tmp_path, monkeypatch):
    """Personal-data boundary (CLAUDE.md): real facts live only in the gitignored JSON file.
    The in-code default must stay empty, and with no file present seeding yields nothing --
    never a fallback copy of resume content from a git-tracked module."""
    assert DEFAULT_SEED_FACTS == []
    monkeypatch.setattr("app.tools.experience_seed.DEFAULT_PATH", tmp_path / "missing.json")
    conn = init_db(tmp_path / "pilot.db")
    assert seed_pilot_facts(conn) == []
