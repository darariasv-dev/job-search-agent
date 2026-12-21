"""app.pipeline.search_cache: the `search` command's per-board fetch cache (TTL-based reuse)
and seen-listings tracker (NEW marking / --new-only)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.pipeline import search_cache


def _conn(tmp_path):
    return search_cache.get_connection(tmp_path / "state.db")


def test_fresh_cache_entry_is_reused():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        conn = _conn(Path(d))
        search_cache.save_cached_board(conn, "greenhouse", "acme", "ok", 200, [{"title": "x"}])
        cached = search_cache.get_cached_board(conn, "greenhouse", "acme", ttl_hours=6)
        assert cached is not None
        status, http_status, listings = cached
        assert status == "ok"
        assert http_status == 200
        assert listings == [{"title": "x"}]


def test_stale_cache_entry_returns_none():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        conn = _conn(Path(d))
        search_cache.save_cached_board(conn, "greenhouse", "acme", "ok", 200, [{"title": "x"}])
        # Backdate the fetched_at past the TTL.
        stale_time = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
        conn.execute("UPDATE board_cache SET fetched_at = ? WHERE provider = ? AND board_token = ?",
                     (stale_time, "greenhouse", "acme"))
        conn.commit()
        assert search_cache.get_cached_board(conn, "greenhouse", "acme", ttl_hours=6) is None


def test_missing_cache_entry_returns_none():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        conn = _conn(Path(d))
        assert search_cache.get_cached_board(conn, "greenhouse", "acme", ttl_hours=6) is None


def test_save_overwrites_the_same_board():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        conn = _conn(Path(d))
        search_cache.save_cached_board(conn, "greenhouse", "acme", "ok", 200, [{"title": "first"}])
        search_cache.save_cached_board(conn, "greenhouse", "acme", "ok", 200, [{"title": "second"}])
        _, _, listings = search_cache.get_cached_board(conn, "greenhouse", "acme", ttl_hours=6)
        assert listings == [{"title": "second"}]


def test_a_listing_is_new_until_marked_seen():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        conn = _conn(Path(d))
        url = "https://job-boards.greenhouse.io/acme/jobs/1"
        assert search_cache.is_new(conn, url) is True
        search_cache.mark_seen(conn, url, "Acme", "Solutions Engineer")
        assert search_cache.is_new(conn, url) is False


def test_marking_seen_twice_does_not_error_or_change_first_seen():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        conn = _conn(Path(d))
        url = "https://job-boards.greenhouse.io/acme/jobs/1"
        search_cache.mark_seen(conn, url, "Acme", "Solutions Engineer")
        row1 = conn.execute("SELECT first_seen_at FROM seen_listings WHERE canonical_url = ?", (url,)).fetchone()
        search_cache.mark_seen(conn, url, "Acme", "Solutions Engineer")
        row2 = conn.execute("SELECT first_seen_at FROM seen_listings WHERE canonical_url = ?", (url,)).fetchone()
        assert row1["first_seen_at"] == row2["first_seen_at"]


def test_next_board_offset_advances_and_wraps():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        conn = _conn(Path(d))
        assert search_cache.next_board_offset(conn, 3) == 0
        assert search_cache.next_board_offset(conn, 3) == 1
        assert search_cache.next_board_offset(conn, 3) == 2
        assert search_cache.next_board_offset(conn, 3) == 0
        assert search_cache.next_board_offset(conn, 0) == 0
