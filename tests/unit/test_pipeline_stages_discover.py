from unittest.mock import patch

from app.pipeline import stages
from app.tools import job_boards


def test_discover_live_returns_refs_and_per_board_status():
    ok_result = job_boards.BoardFetchResult(
        status="ok", http_status=200,
        listings=[{
            "employer": "Acme", "title": "AI Product Manager",
            "application_link": "https://job-boards.greenhouse.io/acme/jobs/1",
            "arrangement": "remote", "remote_eligible_locations": ["any"],
        }],
    )
    unavailable_result = job_boards.BoardFetchResult(status="unavailable", http_status=404, listings=[])

    with patch.object(job_boards, "fetch_greenhouse_board_status", side_effect=[ok_result, unavailable_result]):
        refs, board_results = stages.discover_live(["acme", "gonecompany"])

    assert len(refs) == 1
    assert refs[0].employer == "Acme"
    assert board_results["acme"].status == "ok"
    assert board_results["gonecompany"].status == "unavailable"
    assert board_results["gonecompany"].listings == []


def test_discover_live_empty_board_yields_no_refs_but_is_reported_as_empty_not_unavailable():
    empty_result = job_boards.BoardFetchResult(status="empty", http_status=200, listings=[])
    with patch.object(job_boards, "fetch_greenhouse_board_status", return_value=empty_result):
        refs, board_results = stages.discover_live(["quietcompany"])
    assert refs == []
    assert board_results["quietcompany"].status == "empty"


def test_fetch_from_fixtures_uses_the_numeric_greenhouse_job_id_not_provider_job_id(tmp_path):
    """Regression test for a real bug caught 2026-09-12: fetch_from_fixtures looked up
    job_<provider_job_id>.json, but provider_job_id is the company's own requisition_id field
    (e.g. "Req-103337" for Sampledata), which can differ from the numeric Greenhouse job ID
    the URL and the real job-detail fixture filename actually use. Gridworks's requisition_id
    happened to equal its numeric job ID, masking the bug; Sampledata's doesn't."""
    import json
    from app.pipeline import stages
    from app.pipeline.records import ScreenedListing

    board_dir = tmp_path / "acme"
    board_dir.mkdir(parents=True)
    (board_dir / "job_999888.json").write_text(json.dumps({"content": "<p>Full real description text.</p>"}))

    listing = ScreenedListing(
        employer="Acme", provider="greenhouse", board_token="acme",
        provider_job_id="Req-12345",  # deliberately DIFFERENT from the numeric job id below
        source_url="u", canonical_url="https://job-boards.greenhouse.io/acme/jobs/999888",
        title="Associate Product Manager", location_raw=None, retrieved_at="now",
        screen_decision="pass",
    )
    fetched = stages.fetch_from_fixtures([listing], tmp_path)
    assert "Full real description text" in fetched[0].description_text
