"""policy/search_filters.yaml loader/saver (Release 1 / app surface): the user's own Feed
rules -- defaults for a missing file, type coercion, choice validation, and a header comment
that survives a save."""
from pathlib import Path

import pytest

from app.tools import policy_files


def test_defaults_when_file_missing(tmp_path):
    filters = policy_files.load_search_filters(tmp_path / "missing.yaml")
    assert filters == {
        "version": "v1", "family": "both", "metro": "all", "remote_only": False,
        "min_salary": None, "max_age_days": 45, "hide_no_signal": False, "hide_adjacent": False,
    }


def test_missing_keys_take_defaults_and_types_are_coerced(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("version: v1\nfamily: A\nremote_only: 'true'\nmin_salary: '90000'\n")
    filters = policy_files.load_search_filters(p)
    assert filters["family"] == "A"
    assert filters["remote_only"] is True
    assert filters["min_salary"] == 90000
    assert filters["max_age_days"] == 45
    assert filters["metro"] == "all"


def test_bad_family_raises():
    with pytest.raises(ValueError):
        policy_files.normalize_search_filters({"family": "C"})


def test_bad_metro_and_negative_values_raise():
    with pytest.raises(ValueError):
        policy_files.normalize_search_filters({"metro": "boston"})
    with pytest.raises(ValueError):
        policy_files.normalize_search_filters({"max_age_days": -1})
    with pytest.raises(ValueError):
        policy_files.normalize_search_filters({"min_salary": "lots"})


def test_save_round_trips_and_preserves_header_comment(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("# These are the USER'S rules.\n# Second header line.\nversion: v1\nfamily: both\n")
    policy_files.save_search_filters(
        {"family": "B", "metro": "dc", "remote_only": True, "min_salary": 80000,
         "max_age_days": 30, "hide_no_signal": True, "hide_adjacent": False},
        p,
    )
    text = p.read_text()
    assert text.startswith("# These are the USER'S rules.\n# Second header line.\n")
    loaded = policy_files.load_search_filters(p)
    assert loaded["family"] == "B"
    assert loaded["metro"] == "dc"
    assert loaded["remote_only"] is True
    assert loaded["min_salary"] == 80000
    assert loaded["max_age_days"] == 30
    assert loaded["hide_no_signal"] is True
    assert loaded["hide_adjacent"] is False
    assert loaded["version"] == "v1"


def test_save_writes_only_known_keys(tmp_path):
    p = tmp_path / "f.yaml"
    policy_files.save_search_filters({"family": "A", "unknown_key": 1}, p)
    assert "unknown_key" not in p.read_text()


def test_real_policy_file_loads_clean():
    """The real file holds the USER'S current rules (the app saves their edits there), so
    this asserts it loads and validates -- never that it still equals the defaults."""
    filters = policy_files.load_search_filters(Path("policy/search_filters.yaml"))
    assert filters["family"] in policy_files.SEARCH_FILTER_FAMILY_CHOICES
    assert filters["metro"] in policy_files.SEARCH_FILTER_METRO_CHOICES
    assert isinstance(filters["max_age_days"], int) and filters["max_age_days"] > 0
    assert set(filters) >= set(policy_files.SEARCH_FILTER_DEFAULTS)
