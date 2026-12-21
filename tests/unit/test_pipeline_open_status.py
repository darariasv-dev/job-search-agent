"""Section C4: open-status re-verification before draft().
"Open-status evidence = live uncached request with http_status/final_url/redirect_chain/
fetched_at; non-200 final or ?error=true redirect = closed." httpx is mocked everywhere here
-- this file must never make a real network request."""
from unittest.mock import MagicMock, patch

from app.pipeline import stages


def _fake_response(status_code=200, url="https://job-boards.greenhouse.io/acme/jobs/1", history=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.url = url
    resp.history = history or []
    return resp


def _fake_history_hop(url):
    hop = MagicMock()
    hop.url = url
    return hop


def test_reverify_open_status_open_on_a_clean_200():
    with patch("httpx.get", return_value=_fake_response(status_code=200)):
        evidence = stages.reverify_open_status("https://job-boards.greenhouse.io/acme/jobs/1")
    assert evidence.open_status == stages.OPEN_STATUS_OPEN
    assert evidence.http_status == 200
    assert evidence.final_url == "https://job-boards.greenhouse.io/acme/jobs/1"
    assert evidence.redirect_chain == ["https://job-boards.greenhouse.io/acme/jobs/1"]
    assert evidence.checked_at


def test_reverify_open_status_closed_on_non_200_final():
    with patch("httpx.get", return_value=_fake_response(status_code=404)):
        evidence = stages.reverify_open_status("https://job-boards.greenhouse.io/acme/jobs/1")
    assert evidence.open_status == stages.OPEN_STATUS_CLOSED
    assert evidence.http_status == 404


def test_reverify_open_status_closed_on_error_true_redirect():
    """The real Example Insurer incident this rule traces to: a 302 to the board index carrying
    "?error=true" -- the FINAL page is a normal HTTP 200 board-index page with no closure
    marker text at all, so only the redirect chain itself proves the job is gone."""
    hop = _fake_history_hop("https://job-boards.greenhouse.io/acme/jobs/999")
    final = _fake_response(
        status_code=200,
        url="https://job-boards.greenhouse.io/acme?error=true",
        history=[hop],
    )
    with patch("httpx.get", return_value=final):
        evidence = stages.reverify_open_status("https://job-boards.greenhouse.io/acme/jobs/999")
    assert evidence.open_status == stages.OPEN_STATUS_CLOSED
    assert evidence.http_status == 200  # the final page itself is a normal 200 -- the redirect chain is what condemns it
    assert evidence.redirect_chain == [
        "https://job-boards.greenhouse.io/acme/jobs/999",
        "https://job-boards.greenhouse.io/acme?error=true",
    ]


def test_reverify_open_status_unknown_on_network_failure():
    import httpx as httpx_module
    with patch("httpx.get", side_effect=httpx_module.RequestError("boom")):
        evidence = stages.reverify_open_status("https://job-boards.greenhouse.io/acme/jobs/1")
    assert evidence.open_status == stages.OPEN_STATUS_UNKNOWN
    assert evidence.http_status is None


def test_reverify_open_status_unknown_for_empty_url():
    evidence = stages.reverify_open_status("")
    assert evidence.open_status == stages.OPEN_STATUS_UNKNOWN
