from unittest.mock import patch

from app.pipeline import facts_watch


def test_current_real_facts_hash_is_deterministic():
    h1 = facts_watch.current_real_facts_hash()
    h2 = facts_watch.current_real_facts_hash()
    assert h1 == h2
    assert h1


def test_check_and_get_status_first_run_records_baseline(tmp_path):
    path = tmp_path / "last_facts_hash.txt"
    assert not path.exists()
    status, current = facts_watch.check_and_get_status(path)
    assert status == "first_run"
    assert facts_watch.read_baseline(path) == current


def test_check_and_get_status_unchanged_when_hash_matches_baseline(tmp_path):
    path = tmp_path / "last_facts_hash.txt"
    facts_watch.check_and_get_status(path)  # establishes baseline
    status, _ = facts_watch.check_and_get_status(path)
    assert status == "unchanged"


def test_check_and_get_status_changed_when_hash_differs(tmp_path):
    path = tmp_path / "last_facts_hash.txt"
    facts_watch.record_baseline("stale-hash-from-a-prior-corpus", path)
    with patch.object(facts_watch, "current_real_facts_hash", return_value="a-new-hash"):
        status, current = facts_watch.check_and_get_status(path)
    assert status == "changed"
    assert current == "a-new-hash"


def test_record_baseline_then_read_round_trips(tmp_path):
    path = tmp_path / "nested" / "last_facts_hash.txt"
    facts_watch.record_baseline("abc123", path)
    assert facts_watch.read_baseline(path) == "abc123"
