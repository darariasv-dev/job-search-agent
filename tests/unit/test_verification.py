"""Never makes a real HTTP request -- httpx.get is patched in every test here."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx

from app.workers import verification


def _fake_response(status_code, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    return resp


def test_200_with_no_closure_marker_is_verified_active():
    with patch("app.workers.verification.httpx.get", return_value=_fake_response(200, "Apply now for this role")):
        result = verification.verify_listing("https://example.com/apply")
    assert result.status == verification.STATUS_VERIFIED_ACTIVE


def test_404_with_no_closure_marker_is_inaccessible_not_closed():
    """Regression guard for the exact bug confirmed live 2026-09-10: a bare 404 must never be
    treated as proof of closure."""
    with patch("app.workers.verification.httpx.get", return_value=_fake_response(404, "")):
        result = verification.verify_listing("https://example.com/apply")
    assert result.status == verification.STATUS_INACCESSIBLE


def test_404_with_closure_marker_is_verified_closed():
    with patch(
        "app.workers.verification.httpx.get",
        return_value=_fake_response(404, "Sorry, we couldn't find anything here."),
    ):
        result = verification.verify_listing("https://jobs.lever.co/acme/xyz")
    assert result.status == verification.STATUS_VERIFIED_CLOSED
    assert "we couldn't find anything here" in result.evidence


def test_200_with_closure_marker_is_verified_closed():
    """Closure can show up as a 200-status "sorry, this role is closed" page too -- status
    code alone is never sufficient in either direction."""
    with patch(
        "app.workers.verification.httpx.get",
        return_value=_fake_response(200, "This position has been filled. Thank you for your interest."),
    ):
        result = verification.verify_listing("https://boards.greenhouse.io/acme/jobs/1")
    assert result.status == verification.STATUS_VERIFIED_CLOSED


def test_request_error_is_inaccessible_never_raises():
    with patch("app.workers.verification.httpx.get", side_effect=httpx.RequestError("timeout")):
        result = verification.verify_listing("https://example.com/apply")
    assert result.status == verification.STATUS_INACCESSIBLE


def test_record_verification_persists_and_is_idempotent(db_conn):
    from app.tasks.models import new_id, now_iso

    listing_id = new_id()
    db_conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, raw_json, source_confidence) "
        "VALUES (?, 'E', 'T', 'https://example.com', ?, ?, '{}', 'verified_ats')",
        (listing_id, new_id(), now_iso()),
    )
    db_conn.commit()

    result1 = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "HTTP 200", now_iso())
    verification.record_verification(db_conn, listing_id, result1)
    result2 = verification.VerificationResult(verification.STATUS_VERIFIED_CLOSED, "HTTP 404, matched X", now_iso())
    verification.record_verification(db_conn, listing_id, result2)

    row = db_conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
    assert row["last_verified_status"] == verification.STATUS_VERIFIED_CLOSED
    count = db_conn.execute("SELECT COUNT(*) AS c FROM listings").fetchone()["c"]
    assert count == 1


_NOW = datetime(2026, 9, 11, tzinfo=timezone.utc)


def test_posting_age_days_none_for_missing_posted_at():
    assert verification.posting_age_days(None, as_of=_NOW) is None


def test_posting_age_days_none_for_unparseable_posted_at():
    assert verification.posting_age_days("not-a-date", as_of=_NOW) is None


def test_posting_age_days_computes_correctly():
    posted_at = (_NOW - timedelta(days=10)).date().isoformat()
    assert verification.posting_age_days(posted_at, as_of=_NOW) == 10


def test_is_too_old_for_discovery_false_for_missing_posted_at():
    assert verification.is_too_old_for_discovery(None, as_of=_NOW) is False


def test_is_too_old_for_discovery_false_within_max_age():
    posted_at = (_NOW - timedelta(days=44)).date().isoformat()
    assert verification.is_too_old_for_discovery(posted_at, as_of=_NOW) is False


def test_is_too_old_for_discovery_true_beyond_max_age():
    posted_at = (_NOW - timedelta(days=46)).date().isoformat()
    assert verification.is_too_old_for_discovery(posted_at, as_of=_NOW) is True


def test_is_too_old_for_discovery_respects_env_override(monkeypatch):
    monkeypatch.setenv("AGENT_LISTING_MAX_AGE_DAYS", "10")
    posted_at = (_NOW - timedelta(days=11)).date().isoformat()
    assert verification.is_too_old_for_discovery(posted_at, as_of=_NOW) is True
    posted_at_fresh = (_NOW - timedelta(days=5)).date().isoformat()
    assert verification.is_too_old_for_discovery(posted_at_fresh, as_of=_NOW) is False


def test_classify_freshness_unknown_for_missing_posted_at():
    assert verification.classify_freshness(None, as_of=_NOW) == verification.FRESHNESS_UNKNOWN_POSTED_DATE


def test_classify_freshness_fresh_within_evergreen_threshold():
    posted_at = (_NOW - timedelta(days=100)).date().isoformat()
    assert verification.classify_freshness(posted_at, as_of=_NOW) == verification.FRESHNESS_FRESH


def test_classify_freshness_evergreen_suspect_beyond_threshold():
    posted_at = (_NOW - timedelta(days=121)).date().isoformat()
    assert verification.classify_freshness(posted_at, as_of=_NOW) == verification.FRESHNESS_EVERGREEN_SUSPECT
