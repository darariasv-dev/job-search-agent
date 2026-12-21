import pytest

from app.tools import candidate_profile


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "candidate_profile.json"
    candidate_profile.save_profile_seed("resume text", "North Carolina", "4", path=path)
    loaded = candidate_profile.load_profile_seed(path)
    assert loaded == {"resume_text": "resume text", "state_of_residence": "North Carolina", "max_office_days_per_week": "4"}


def test_missing_file_returns_none(tmp_path):
    assert candidate_profile.load_profile_seed(tmp_path / "nonexistent.json") is None


def test_real_seed_file_loads():
    # data/candidate_profile.json is real personal data (resume text, state of
    # residence) -- this project's own CLAUDE.md forbids it in git, so it
    # legitimately does not exist on a clean checkout (blueprint G-05's CI).
    # This smoke-tests this machine's own local seed when present; it must not
    # fail CI just because CI, correctly, never has personal data.
    if not candidate_profile.DEFAULT_PATH.exists():
        pytest.skip("no local data/candidate_profile.json on this checkout (expected in CI)")
    loaded = candidate_profile.load_profile_seed()
    assert loaded is not None
    assert loaded["state_of_residence"]
    assert loaded["resume_text"]
