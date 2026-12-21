from app.pipeline.dedup import cluster_by_employer_and_title, is_repost
from app.pipeline.records import FetchedJob, OpenEvidence


def make_job(employer="Acme", title="AI Product Manager", location_raw="Remote", provider_job_id="1", published_at=None, close_date=None):
    return FetchedJob(
        employer=employer, provider="greenhouse", board_token="acme", provider_job_id=provider_job_id,
        source_url=f"u{provider_job_id}", canonical_url=f"u{provider_job_id}", title=title,
        location_raw=location_raw, retrieved_at="now", published_at=published_at,
        content_hash=f"hash{provider_job_id}", open_evidence=OpenEvidence(close_date=close_date),
    )


def test_dedup_multi_location_collapses():
    jobs = [
        make_job(provider_job_id="1", location_raw="Raleigh, NC"),
        make_job(provider_job_id="2", location_raw="New York, NY"),
        make_job(provider_job_id="3", location_raw="Remote"),
    ]
    clusters = cluster_by_employer_and_title(jobs)
    assert len(clusters) == 1
    cluster = next(iter(clusters.values()))
    assert len(cluster) == 3
    locations = {j.location_raw for j in cluster}
    assert locations == {"Raleigh, NC", "New York, NY", "Remote"}


def test_dedup_different_titles_do_not_collapse():
    jobs = [make_job(title="AI Product Manager"), make_job(title="Senior AI Product Manager")]
    clusters = cluster_by_employer_and_title(jobs)
    assert len(clusters) == 2


def test_repost_flagged_when_closed_member_and_new_id_within_window():
    cluster = [
        make_job(provider_job_id="1", close_date="2026-06-01T00:00:00Z"),
        make_job(provider_job_id="2", published_at="2026-06-15T00:00:00Z"),
    ]
    assert is_repost(cluster) is True


def test_repost_not_flagged_when_new_id_outside_window():
    cluster = [
        make_job(provider_job_id="1", close_date="2026-01-01T00:00:00Z"),
        make_job(provider_job_id="2", published_at="2026-08-01T00:00:00Z"),  # >120 days later
    ]
    assert is_repost(cluster) is False


def test_repost_not_flagged_with_only_one_distinct_id():
    cluster = [make_job(provider_job_id="1", close_date="2026-06-01T00:00:00Z", location_raw="A"),
               make_job(provider_job_id="1", published_at="2026-06-05T00:00:00Z", location_raw="B")]
    assert is_repost(cluster) is False


def test_repost_not_flagged_when_nothing_is_closed():
    cluster = [make_job(provider_job_id="1"), make_job(provider_job_id="2", published_at="2026-06-15T00:00:00Z")]
    assert is_repost(cluster) is False


# Release 1 / S1.6: discover-time dedup over ListingRefs.
from app.pipeline.dedup import dedupe_listing_refs
from app.pipeline.records import ListingRef as _Ref


def _ref(url, title="Solutions Engineer", posted="2026-09-01T00:00:00+00:00", location="Remote", token="acme"):
    return _Ref(employer="Acme", provider="greenhouse", board_token=token, provider_job_id=None,
                source_url=url, canonical_url=url, title=title, location_raw=location,
                retrieved_at="2026-09-12T00:00:00+00:00", published_at=posted)


def test_dedupe_drops_exact_url_duplicates():
    kept, removed = dedupe_listing_refs([
        _ref("https://x/1"), _ref("https://x/1"), _ref("https://x/2", location="Austin, TX"),
    ])
    assert [r.canonical_url for r in kept] == ["https://x/1", "https://x/2"]
    assert removed == 1


def test_dedupe_drops_same_req_posted_twice_same_day_same_location():
    kept, removed = dedupe_listing_refs([_ref("https://x/1"), _ref("https://x/2")])
    assert len(kept) == 1 and removed == 1


def test_dedupe_keeps_same_title_in_a_different_location_or_date():
    kept, removed = dedupe_listing_refs([
        _ref("https://x/1", location="Remote"), _ref("https://x/2", location="New York, NY"),
        _ref("https://x/3", posted="2026-08-01T00:00:00+00:00"),
    ])
    assert len(kept) == 3 and removed == 0


# --- find_prior_posting: history-based repost signal for `search` (2026-09-28) ---

from datetime import datetime, timezone

from app.pipeline.dedup import find_prior_posting

_NOW = datetime(2026, 9, 28, tzinfo=timezone.utc)


def _seen(url, employer="Acme", title="AI Product Manager", first_seen_at="2026-08-01T00:00:00+00:00"):
    return {"canonical_url": url, "employer": employer, "title": title, "first_seen_at": first_seen_at}


def test_prior_posting_found_when_old_link_left_the_boards():
    prior = find_prior_posting("Acme", "AI Product Manager", "new", [_seen("old")], current_urls={"new"}, now=_NOW)
    assert prior is not None and prior["canonical_url"] == "old"


def test_prior_posting_matches_on_normalized_employer_and_title():
    rows = [_seen("old", employer="ACME", title="AI Product Manager!")]
    assert find_prior_posting("Acme", "ai product manager", "new", rows, {"new"}, now=_NOW) is not None


def test_no_repost_when_old_link_still_live_this_run():
    # Both links on the boards at once = concurrent/multi-location posting, not a repost.
    assert find_prior_posting("Acme", "AI Product Manager", "new", [_seen("old")], {"new", "old"}, now=_NOW) is None


def test_no_repost_for_the_same_link():
    assert find_prior_posting("Acme", "AI Product Manager", "same", [_seen("same")], {"same"}, now=_NOW) is None


def test_no_repost_for_a_different_title():
    rows = [_seen("old", title="Senior AI Product Manager")]
    assert find_prior_posting("Acme", "AI Product Manager", "new", rows, {"new"}, now=_NOW) is None


def test_no_repost_outside_the_window():
    rows = [_seen("old", first_seen_at="2026-03-01T00:00:00+00:00")]
    assert find_prior_posting("Acme", "AI Product Manager", "new", rows, {"new"}, now=_NOW) is None


def test_most_recent_prior_posting_wins_and_bad_dates_are_skipped():
    rows = [
        _seen("older", first_seen_at="2026-07-01T00:00:00+00:00"),
        _seen("newer", first_seen_at="2026-09-01T00:00:00"),  # naive timestamp -> treated as UTC
        _seen("garbage", first_seen_at="not-a-date"),
    ]
    prior = find_prior_posting("Acme", "AI Product Manager", "new", rows, {"new"}, now=_NOW)
    assert prior["canonical_url"] == "newer"
