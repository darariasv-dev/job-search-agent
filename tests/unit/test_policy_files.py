from pathlib import Path

from app.tools import policy_files


def test_load_yaml_policy_missing_file_returns_empty(tmp_path):
    data, content_hash = policy_files.load_yaml_policy(tmp_path / "nonexistent.yaml")
    assert data == {}
    assert content_hash == ""


def test_load_yaml_policy_returns_data_and_stable_hash(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("version: v1\nfoo:\n  - bar\n")
    data1, hash1 = policy_files.load_yaml_policy(path)
    data2, hash2 = policy_files.load_yaml_policy(path)
    assert data1 == {"version": "v1", "foo": ["bar"]}
    assert hash1 == hash2
    assert hash1


def test_load_yaml_policy_hash_changes_with_content(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("a: 1\n")
    _, hash1 = policy_files.load_yaml_policy(path)
    path.write_text("a: 2\n")
    _, hash2 = policy_files.load_yaml_policy(path)
    assert hash1 != hash2


def test_load_known_aggregator_slugs_from_fixture(tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text("version: v1\nknown_aggregator_slugs:\n  - jobgether\n  - anotheragg\n")
    slugs = policy_files.load_known_aggregator_slugs(path)
    assert slugs == frozenset({"jobgether", "anotheragg"})


def test_load_known_aggregator_slugs_missing_file_is_empty(tmp_path):
    assert policy_files.load_known_aggregator_slugs(tmp_path / "missing.yaml") == frozenset()


def test_load_target_metros_from_fixture(tmp_path):
    path = tmp_path / "locations.yaml"
    path.write_text("version: v1\ntarget_metros:\n  - austin\n  - denver\n")
    metros = policy_files.load_target_metros(path)
    assert metros == ("austin", "denver")


def test_real_policy_files_load():
    assert "jobgether" in policy_files.load_known_aggregator_slugs()
    assert "raleigh" in policy_files.load_target_metros()
