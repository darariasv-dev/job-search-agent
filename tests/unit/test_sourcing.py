import os

from app.tools.role_taxonomy import RoleTaxonomy, save_taxonomy
from app.workers.intake import ExperienceProfile
from app.workers.sourcing import deterministic_filter, ingest_listings


def make_profile(**overrides) -> ExperienceProfile:
    defaults = dict(state_of_residence="North Carolina", max_office_days_per_week="2")
    defaults.update(overrides)
    return ExperienceProfile(**defaults)


def test_on_site_always_excluded_without_the_users_per_role_agreement():
    listing = {"arrangement": "on-site", "salary_max": 100000}
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is False
    assert "on-site" in reason


def test_salary_below_floor_excluded(monkeypatch):
    monkeypatch.setenv("TARGET_SALARY_MIN_USD", "80000")
    listing = {"arrangement": "remote", "salary_max": 70000, "remote_eligible_locations": ["any"]}
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is False
    assert "below your target minimum" in reason


def test_remote_role_kept_when_state_eligible():
    listing = {"arrangement": "remote", "salary_max": 120000, "remote_eligible_locations": ["any"]}
    keep, _ = deterministic_filter(make_profile(), listing)
    assert keep is True


def test_remote_role_excluded_when_state_not_eligible():
    listing = {
        "arrangement": "remote",
        "salary_max": 120000,
        "remote_eligible_locations": ["California"],
    }
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is False
    assert "not eligible" in reason


def test_hybrid_outside_target_metro_excluded():
    listing = {"arrangement": "hybrid", "salary_max": 120000, "location": "Austin, TX", "office_days_per_week": 2}
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is False
    assert "outside your target metro" in reason


def test_hybrid_in_a_standing_onsite_area_is_kept_and_new_york_is_not(tmp_path, monkeypatch):
    from app.pipeline import onsite_areas

    monkeypatch.setattr(onsite_areas, "PATH", tmp_path / "areas.json")
    onsite_areas.save(["raleigh", "charlotte", "washington_dc", "new_jersey"])
    nj = {"arrangement": "hybrid", "salary_max": 120000, "location": "Jersey City, NJ", "office_days_per_week": 2}
    keep, reason = deterministic_filter(make_profile(), nj)
    assert keep is True, reason
    ny = {"arrangement": "hybrid", "salary_max": 120000, "location": "New York, NY", "office_days_per_week": 2}
    keep, reason = deterministic_filter(make_profile(), ny)
    assert keep is False
    assert "outside your target metro" in reason


def test_hybrid_too_many_office_days_excluded():
    listing = {
        "arrangement": "hybrid",
        "salary_max": 120000,
        "location": "Raleigh, NC",
        "office_days_per_week": 4,
    }
    keep, reason = deterministic_filter(make_profile(max_office_days_per_week="2"), listing)
    assert keep is False
    assert "more than your stated maximum" in reason


def test_listing_older_than_max_age_excluded(monkeypatch):
    monkeypatch.setenv("AGENT_LISTING_MAX_AGE_DAYS", "45")
    # Fixed date, not real-clock-relative: tests/conftest.py freezes verification's "now" at
    # 2026-09-15, so "real now - 100 days" stopped being old once the calendar passed ~Nov 4.
    old_posted_at = "2026-05-01"
    listing = {
        "arrangement": "remote", "salary_max": 120000, "remote_eligible_locations": ["any"],
        "posted_at": old_posted_at,
    }
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is False
    assert "max age" in reason


def test_listing_within_max_age_kept():
    from datetime import datetime, timedelta, timezone

    recent_posted_at = (datetime.now(timezone.utc) - timedelta(days=5)).date().isoformat()
    listing = {
        "arrangement": "remote", "salary_max": 120000, "remote_eligible_locations": ["any"],
        "posted_at": recent_posted_at,
    }
    keep, _ = deterministic_filter(make_profile(), listing)
    assert keep is True


def test_listing_with_missing_posted_at_never_excluded_on_freshness_alone():
    """Unknown age is never treated as stale age -- consistent with this codebase's
    "unresolved, never silently narrowed" posture for missing salary/eligibility data."""
    listing = {"arrangement": "remote", "salary_max": 120000, "remote_eligible_locations": ["any"]}
    keep, _ = deterministic_filter(make_profile(), listing)
    assert keep is True


def test_remote_unclear_arrangement_is_kept_not_excluded_or_silently_accepted():
    """Corrected 2026-09-12: a remote listing with no confirmed scope is neither excluded nor
    silently treated as nationwide-eligible -- it's kept as a clarification candidate."""
    listing = {"arrangement": "remote_unclear", "salary_max": 120000}
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is True
    assert "clarification" in reason


def test_hybrid_unclear_arrangement_is_kept_not_excluded_or_silently_accepted():
    listing = {"arrangement": "hybrid_unclear", "salary_max": 120000}
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is True
    assert "clarification" in reason


def test_excluded_title_family_is_rejected_before_arrangement_checks(tmp_path, monkeypatch):
    monkeypatch.setattr("app.workers.sourcing.role_taxonomy.DEFAULT_PATH", tmp_path / "role_taxonomy.json")
    taxonomy = RoleTaxonomy(
        version="test-v1",
        primary_role_family="AI Product Manager",
        excluded_role_families=[
            {"family": "AI Platform Engineer", "match_keywords": ["platform engineer"], "reason": "infra role"}
        ],
        approved=True,
        approved_at="2026-09-12T00:00:00Z",
    )
    save_taxonomy(taxonomy, tmp_path / "role_taxonomy.json")

    listing = {"title": "Senior AI Platform Engineer", "arrangement": "remote", "salary_max": 150000, "remote_eligible_locations": ["any"]}
    keep, reason = deterministic_filter(make_profile(), listing)
    assert keep is False
    assert "title family excluded" in reason


def test_unapproved_taxonomy_never_excludes_anything(tmp_path, monkeypatch):
    monkeypatch.setattr("app.workers.sourcing.role_taxonomy.DEFAULT_PATH", tmp_path / "role_taxonomy.json")
    taxonomy = RoleTaxonomy(
        version="test-v1",
        primary_role_family="AI Product Manager",
        excluded_role_families=[
            {"family": "AI Platform Engineer", "match_keywords": ["platform engineer"], "reason": "infra role"}
        ],
        approved=False,
    )
    save_taxonomy(taxonomy, tmp_path / "role_taxonomy.json")

    listing = {"title": "Senior AI Platform Engineer", "arrangement": "remote", "salary_max": 150000, "remote_eligible_locations": ["any"]}
    keep, _ = deterministic_filter(make_profile(), listing)
    assert keep is True


def test_missing_taxonomy_file_never_excludes_anything(tmp_path, monkeypatch):
    monkeypatch.setattr("app.workers.sourcing.role_taxonomy.DEFAULT_PATH", tmp_path / "does_not_exist.json")
    listing = {"title": "Senior AI Platform Engineer", "arrangement": "remote", "salary_max": 150000, "remote_eligible_locations": ["any"]}
    keep, _ = deterministic_filter(make_profile(), listing)
    assert keep is True


def test_ingest_is_idempotent_by_content_hash(db_conn):
    profile = make_profile()
    first = ingest_listings(db_conn, profile)
    second = ingest_listings(db_conn, profile)
    assert set(first["kept_listing_ids"]) == set(second["kept_listing_ids"])
    row_count = db_conn.execute("SELECT COUNT(*) AS c FROM listings").fetchone()["c"]
    assert row_count == len(first["kept_listing_ids"])



def test_on_site_kept_only_for_the_exact_role_the_user_agreed_to(tmp_path, monkeypatch):
    from app.pipeline import overrides
    monkeypatch.setattr(overrides, "OVERRIDES_PATH", tmp_path / "ov.json")
    agreed = {"arrangement": "on-site", "salary_max": 150000, "application_link": "https://example.com/job/1"}
    other = {**agreed, "application_link": "https://example.com/job/2"}
    overrides.record("https://example.com/job/1", overrides.KIND_ONSITE, "NYC is fine for this one")
    assert deterministic_filter(make_profile(), agreed)[0] is True
    keep, reason = deterministic_filter(make_profile(), other)
    assert keep is False and "--kind onsite" in reason
    # A different override kind never counts as on-site agreement.
    overrides.record("https://example.com/job/2", overrides.KIND_SKIP_RECOMMENDED, "x")
    assert deterministic_filter(make_profile(), other)[0] is False
