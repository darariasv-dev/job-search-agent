"""app.pipeline.do_not_apply: the user's do-not-apply employers are enforced in code at
search, screening/bridge (deterministic_filter) and submission. Offline; the list file is
redirected to tmp_path by conftest."""
from app.pipeline import do_not_apply, stages
from app.pipeline.records import ListingRef
from app.workers.intake import ExperienceProfile
from app.workers.sourcing import deterministic_filter


def test_matching_ignores_case_spacing_and_punctuation():
    do_not_apply.add("Example Bank", "already interviewing")
    for name in ("Example Bank", "examplebank", "EXAMPLE-BANK", " example  bank "):
        assert do_not_apply.blocked_reason(name)
    assert do_not_apply.blocked_reason("Example Bank Lab Partners") is None
    assert do_not_apply.blocked_reason(None) is None


def test_deterministic_filter_rejects_a_blocked_employer_before_anything_else():
    do_not_apply.add("Example Bank", "already interviewing")
    keep, reason = deterministic_filter(ExperienceProfile(state_of_residence="North Carolina"),
                                        {"employer": "examplebank", "arrangement": "remote", "remote_eligible_locations": ["any"]})
    assert keep is False and "do-not-apply" in reason


def test_search_never_lists_a_blocked_employer():
    do_not_apply.add("Example Bank", "already interviewing")
    ref = ListingRef(employer="examplebank", provider="workday", board_token="x", provider_job_id="1", source_url="u",
                     canonical_url="https://examplebank.wd12.myworkdayjobs.com/en-US/Capital_One/job/X/Product-Manager_R1",
                     title="Product Manager, Payments", location_raw="Remote", retrieved_at="now",
                     listing_metadata={"arrangement": "remote", "remote_eligible_locations": ["any"]})
    assert stages.search_listings([ref], {}, {}, "North Carolina", metros=None, max_age_days=45) == []


def test_submission_refuses_a_blocked_employer_even_when_approved(db_conn):
    from app.tasks.models import new_id, now_iso
    from app.workers import submission
    do_not_apply.add("Example Bank", "already interviewing")
    listing_id, app_id = new_id(), new_id()
    db_conn.execute("INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, raw_json) "
                    "VALUES (?, 'Example Bank', 'PM', 'https://x', ?, ?, '{}')", (listing_id, new_id(), now_iso()))
    db_conn.execute("INSERT INTO application_records (id, listing_id, status, created_at, updated_at) VALUES (?, ?, 'approved', ?, ?)",
                    (app_id, listing_id, now_iso(), now_iso()))
    db_conn.commit()
    out = submission.submit_application(db_conn, app_id)
    assert out["status"] == "blocked_do_not_apply"
