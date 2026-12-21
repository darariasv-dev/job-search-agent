"""stages.discover_live_multi_cached: the `search` command's discovery path -- reuses a
per-board cached fetch under the TTL instead of always hitting the board live (offline test,
monkeypatches the underlying per-provider fetcher so no real network call happens)."""
from unittest.mock import patch

from app.pipeline import search_cache, stages
from app.tools.job_boards import BoardFetchResult


def test_cache_hit_skips_the_live_fetcher(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    call_count = {"n": 0}

    def fake_fetch(token):
        call_count["n"] += 1
        return BoardFetchResult(status="ok", http_status=200, listings=[
            {"employer": "Acme", "title": "Solutions Engineer", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
        ])

    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=fake_fetch):
        refs1, results1 = stages.discover_live_multi_cached([("greenhouse", "acme")], conn, ttl_hours=6)
        refs2, results2 = stages.discover_live_multi_cached([("greenhouse", "acme")], conn, ttl_hours=6)

    assert call_count["n"] == 1  # second call served entirely from cache
    assert len(refs1) == 1
    assert len(refs2) == 1


def test_stale_cache_triggers_a_real_refetch(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    call_count = {"n": 0}

    def fake_fetch(token):
        call_count["n"] += 1
        return BoardFetchResult(status="ok", http_status=200, listings=[
            {"employer": "Acme", "title": "Solutions Engineer", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
        ])

    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=fake_fetch):
        stages.discover_live_multi_cached([("greenhouse", "acme")], conn, ttl_hours=6)
        stages.discover_live_multi_cached([("greenhouse", "acme")], conn, ttl_hours=0)  # 0h TTL -> always stale

    assert call_count["n"] == 2


def test_a_transient_board_failure_is_never_cached(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    outcomes = iter([
        BoardFetchResult(status="unavailable", http_status=None, listings=[]),
        BoardFetchResult(status="ok", http_status=200, listings=[
            {"employer": "Acme", "title": "Solutions Engineer", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
        ]),
    ])

    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=lambda token: next(outcomes)):
        _, results1 = stages.discover_live_multi_cached([("greenhouse", "acme")], conn, ttl_hours=6)
        refs2, results2 = stages.discover_live_multi_cached([("greenhouse", "acme")], conn, ttl_hours=6)

    assert results1[("greenhouse", "acme")].status == "unavailable"
    assert results2[("greenhouse", "acme")].status == "ok"  # refetched, not served stale from cache
    assert len(refs2) == 1


def test_discover_calls_dedupe_listing_refs(tmp_path):
    """Release 1 / S1.6: the dedup call is part of discover -- this fails if it's removed."""
    conn = search_cache.get_connection(tmp_path / "state.db")
    fake = BoardFetchResult(status="ok", http_status=200, listings=[
        {"employer": "Acme", "title": "Solutions Engineer", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
        {"employer": "Acme", "title": "Solutions Engineer", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
    ])
    with patch("app.tools.job_boards.fetch_greenhouse_board_status", return_value=fake), \
         patch("app.pipeline.stages.dedup.dedupe_listing_refs", wraps=stages.dedup.dedupe_listing_refs) as dd:
        refs, _ = stages.discover_live_multi_cached([("greenhouse", "acme")], conn, ttl_hours=6)
    assert dd.call_count == 1
    assert len(refs) == 1  # the duplicate url was dropped


def test_discover_live_multi_also_dedupes():
    fake = BoardFetchResult(status="ok", http_status=200, listings=[
        {"employer": "Acme", "title": "Solutions Engineer", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
        {"employer": "Acme", "title": "Solutions Engineer", "application_link": "https://job-boards.greenhouse.io/acme/jobs/1"},
    ])
    with patch("app.tools.job_boards.fetch_greenhouse_board_status", return_value=fake):
        refs, _ = stages.discover_live_multi([("greenhouse", "acme")])
    assert len(refs) == 1


def test_fetch_order_rotates_between_runs(tmp_path):
    """Release 1 / S1.5: consecutive runs start from a different board."""
    conn = search_cache.get_connection(tmp_path / "state.db")
    order: list[str] = []

    def fake_fetch(token):
        order.append(token)
        return BoardFetchResult(status="ok", http_status=200, listings=[])

    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=fake_fetch):
        stages.discover_live_multi_cached([("greenhouse", "a"), ("greenhouse", "b")], conn, ttl_hours=0)
        stages.discover_live_multi_cached([("greenhouse", "a"), ("greenhouse", "b")], conn, ttl_hours=0)
    assert order[:2] == ["a", "b"]
    assert order[2:4] == ["b", "a"]


# --- Whole-fetch deadline per board (2026-09-28) ---

import threading

import pytest


def test_a_board_that_overruns_the_deadline_is_a_timeout_not_cached_and_the_rest_still_run(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BOARD_FETCH_DEADLINE_SECONDS", "0.2")
    conn = search_cache.get_connection(tmp_path / "state.db")
    release = threading.Event()

    def slow_fetch(token):
        release.wait(5)  # a trickling download; outlives the 0.2s deadline
        return BoardFetchResult(status="ok", http_status=200, listings=[])

    def fast_fetch(token):
        return BoardFetchResult(status="ok", http_status=200, listings=[
            {"employer": "Beta", "title": "Solutions Engineer", "application_link": "https://jobs.lever.co/beta/1"},
        ])

    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=slow_fetch), \
         patch("app.tools.job_boards.fetch_lever_board_status", side_effect=fast_fetch):
        refs, results = stages.discover_live_multi_cached([("greenhouse", "slow"), ("lever", "beta")], conn, ttl_hours=6)
    release.set()
    assert results[("greenhouse", "slow")].status == stages.BOARD_FETCH_STATUS_TIMEOUT
    assert results[("lever", "beta")].status == "ok"
    assert [r.employer for r in refs] == ["Beta"]
    assert search_cache.get_cached_board(conn, "greenhouse", "slow", ttl_hours=6) is None


def test_a_fetcher_exception_still_propagates_through_the_deadline_wrapper():
    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            stages.discover_live_multi([("greenhouse", "acme")])


def test_unknown_provider_is_skipped():
    refs, results = stages.discover_live_multi([("smartrecruiters", "acme")])
    assert refs == [] and results == {}


def test_a_timed_out_board_falls_back_to_its_last_good_listings_labelled_stale(tmp_path, monkeypatch):
    conn = search_cache.get_connection(tmp_path / "state.db")
    listing = {"employer": "Slow", "title": "Product Manager", "application_link": "https://job-boards.greenhouse.io/slow/jobs/1"}
    search_cache.save_cached_board(conn, "greenhouse", "slow", "ok", 200, [listing])
    conn.execute("UPDATE board_cache SET fetched_at = '2026-09-01T00:00:00+00:00'")  # older than the TTL
    conn.commit()
    monkeypatch.setenv("AGENT_BOARD_FETCH_DEADLINE_SECONDS", "0.2")
    release = threading.Event()
    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=lambda t: release.wait(5)):
        refs, results = stages.discover_live_multi_cached([("greenhouse", "slow")], conn, ttl_hours=6)
    release.set()
    assert results[("greenhouse", "slow")].status == "timeout; showing cached listings from 2026-09-01T00:00"
    assert [r.employer for r in refs] == ["Slow"]


def test_boards_are_fetched_concurrently_and_a_hung_board_frees_its_slot(tmp_path, monkeypatch):
    import time as _time
    monkeypatch.setenv("AGENT_BOARD_FETCH_CONCURRENCY", "1")
    monkeypatch.setenv("AGENT_BOARD_FETCH_DEADLINE_SECONDS", "0.2")
    conn = search_cache.get_connection(tmp_path / "state.db")
    release = threading.Event()

    def fetch(token):
        if token == "hung":
            release.wait(5)
        return BoardFetchResult(status="empty", http_status=200, listings=[])

    start = _time.monotonic()
    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=fetch):
        _, results = stages.discover_live_multi_cached([("greenhouse", "hung"), ("greenhouse", "fine")], conn, ttl_hours=6)
    release.set()
    # With one slot, "fine" could only run because the hung board's slot was freed at its deadline.
    assert results[("greenhouse", "hung")].status == stages.BOARD_FETCH_STATUS_TIMEOUT
    assert results[("greenhouse", "fine")].status == "empty"
    assert _time.monotonic() - start < 2


def test_concurrency_overlaps_slow_boards(tmp_path, monkeypatch):
    import time as _time
    monkeypatch.setenv("AGENT_BOARD_FETCH_CONCURRENCY", "4")
    conn = search_cache.get_connection(tmp_path / "state.db")

    def fetch(token):
        _time.sleep(0.3)
        return BoardFetchResult(status="empty", http_status=200, listings=[])

    start = _time.monotonic()
    with patch("app.tools.job_boards.fetch_greenhouse_board_status", side_effect=fetch):
        stages.discover_live_multi_cached([("greenhouse", f"b{i}") for i in range(4)], conn, ttl_hours=6)
    assert _time.monotonic() - start < 0.9  # ~0.3s in parallel, not 1.2s in series


def test_lever_gets_a_longer_default_deadline_and_the_env_overrides_all(monkeypatch):
    monkeypatch.delenv("AGENT_BOARD_FETCH_DEADLINE_SECONDS", raising=False)
    assert stages.board_fetch_deadline_seconds("lever") == 300
    assert stages.board_fetch_deadline_seconds("greenhouse") == stages.DEFAULT_BOARD_FETCH_DEADLINE_SECONDS
    monkeypatch.setenv("AGENT_BOARD_FETCH_DEADLINE_SECONDS", "42")
    assert stages.board_fetch_deadline_seconds("lever") == 42
