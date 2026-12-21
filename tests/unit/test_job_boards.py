"""app/tools/job_boards.py -- deterministic, code-driven job discovery. httpx is mocked at
the function boundary everywhere; this file must never make a real network request."""
from unittest.mock import MagicMock, patch

import pytest

from app.tools import job_boards

_REAL_SHAPED_DDG_HTML = """
<html><body>
<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fboards.greenhouse.io%2Fbotworks%2Fjobs%2F123&amp;rut=abc">Botworks - PM</a>
<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fboards.greenhouse.io%2Fdialco%2Fjobs%2F456&amp;rut=def">Dialco - PM</a>
<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fother-domain.example.com%2Fnotarelevantlink&amp;rut=xyz">Unrelated</a>
</body></html>
"""

_ANOMALY_HTML = """
<html><body>
<form id="challenge-form" action="//duckduckgo.com/anomaly.js?sv=html&cc=botnet"></form>
</body></html>
"""


def _fake_response(text, status_code=200):
    resp = MagicMock()
    resp.text = text
    resp.status_code = status_code
    resp.raise_for_status = MagicMock()
    return resp


def test_search_company_slugs_extracts_real_company_slugs():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_response(_REAL_SHAPED_DDG_HTML)):
        results = job_boards.search_company_slugs("Product Manager", "greenhouse", "greenhouse.io")
    slugs = [r.company_slug for r in results]
    assert "botworks" in slugs
    assert "dialco" in slugs
    assert "other-domain.example.com" not in [r.company_slug for r in results]  # not the target domain


def test_search_company_slugs_dedupes_and_caps_at_max_results():
    html = "".join(
        f'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fboards.greenhouse.io%2Fcompany{i}%2Fjobs%2F1">x</a>'
        for i in range(20)
    )
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_response(f"<html><body>{html}</body></html>")):
        results = job_boards.search_company_slugs("Engineer", "greenhouse", "greenhouse.io", max_results=5)
    assert len(results) == 5


def test_search_company_slugs_raises_search_blocked_on_anomaly_page():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_response(_ANOMALY_HTML)):
        with pytest.raises(job_boards.SearchBlocked):
            job_boards.search_company_slugs("Product Manager", "greenhouse", "greenhouse.io")


def test_infer_arrangement_remote_with_state():
    arrangement, eligible = job_boards._infer_arrangement("Remote - NC")
    assert arrangement == "remote"
    assert eligible == ["nc"]


def test_infer_arrangement_remote_with_broad_scope():
    arrangement, eligible = job_boards._infer_arrangement("Remote - US")
    assert arrangement == "remote"
    assert eligible == ["any"]
    arrangement2, eligible2 = job_boards._infer_arrangement("Remote - Anywhere")
    assert arrangement2 == "remote"
    assert eligible2 == ["any"]


def test_infer_arrangement_remote_without_scope_is_unclear_not_nationwide():
    """Corrected 2026-09-12: a bare 'remote' with no explicit state or broad-scope text must
    never be assumed nationwide -- that was the exact bug the pilot exposed."""
    arrangement, eligible = job_boards._infer_arrangement("Remote")
    assert arrangement == "remote_unclear"
    assert eligible == []


def test_infer_arrangement_target_metro_is_unclear_not_hybrid():
    """Corrected 2026-09-12: a bare city name must never be assumed hybrid -- a target-metro
    city alone doesn't prove on-site vs. hybrid."""
    arrangement, eligible = job_boards._infer_arrangement("Raleigh, NC")
    assert arrangement == "hybrid_unclear"


def test_infer_arrangement_other_city_defaults_on_site():
    arrangement, eligible = job_boards._infer_arrangement("Austin, TX")
    assert arrangement == "on-site"


def _fake_json_response(payload, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json = MagicMock(return_value=payload)
    return resp


def test_fetch_greenhouse_board_normalizes_real_shaped_response():
    payload = {
        "jobs": [
            {
                "title": "Product Manager", "company_name": "Botworks",
                "absolute_url": "https://job-boards.greenhouse.io/botworks/jobs/123",
                "location": {"name": "Remote - NC"}, "requisition_id": "REQ-1", "id": 123,
            }
        ]
    }
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_greenhouse_board("botworks")
    assert len(listings) == 1
    assert listings[0]["employer"] == "Botworks"
    assert listings[0]["title"] == "Product Manager"
    assert listings[0]["application_link"] == "https://job-boards.greenhouse.io/botworks/jobs/123"
    assert listings[0]["arrangement"] == "remote"


def test_fetch_greenhouse_board_extracts_posted_at_from_updated_at():
    payload = {
        "jobs": [
            {
                "title": "Product Manager", "company_name": "Botworks",
                "absolute_url": "https://job-boards.greenhouse.io/botworks/jobs/123",
                "location": {"name": "Remote - NC"}, "requisition_id": "REQ-1", "id": 123,
                "updated_at": "2026-08-01T12:00:00.000Z",
            }
        ]
    }
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_greenhouse_board("botworks")
    assert listings[0]["posted_at"] == "2026-08-01T12:00:00.000Z"


def test_fetch_greenhouse_board_posted_at_none_when_missing():
    payload = {"jobs": [{"title": "PM", "absolute_url": "https://x", "location": {}, "id": 1}]}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_greenhouse_board("botworks")
    assert listings[0]["posted_at"] is None


def test_fetch_greenhouse_board_returns_empty_on_404():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({}, status_code=404)):
        assert job_boards.fetch_greenhouse_board("does-not-exist") == []


def test_fetch_greenhouse_board_returns_empty_on_request_error():
    import httpx as real_httpx
    with patch("app.tools.job_boards.httpx.get", side_effect=real_httpx.RequestError("boom")):
        assert job_boards.fetch_greenhouse_board("x") == []


def test_fetch_lever_board_normalizes_real_shaped_response():
    payload = [
        {
            "text": "Backend Engineer", "applyUrl": "https://jobs.lever.co/acme/456/apply",
            "hostedUrl": "https://jobs.lever.co/acme/456", "id": "456",
            "categories": {"location": "Raleigh, NC"}, "workplaceType": "hybrid",
        }
    ]
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_lever_board("acme")
    assert len(listings) == 1
    assert listings[0]["employer"] == "acme"
    assert listings[0]["title"] == "Backend Engineer"
    assert listings[0]["arrangement"] == "hybrid"


def test_fetch_lever_board_extracts_posted_at_from_created_at_epoch_ms():
    payload = [
        {
            "text": "Backend Engineer", "applyUrl": "https://jobs.lever.co/acme/456/apply",
            "hostedUrl": "https://jobs.lever.co/acme/456", "id": "456",
            "categories": {"location": "Raleigh, NC"}, "workplaceType": "hybrid",
            "createdAt": 1785600000000,  # 2026-08-01T00:00:00Z
        }
    ]
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_lever_board("acme")
    assert listings[0]["posted_at"] == "2026-08-01"


def test_fetch_lever_board_posted_at_none_when_missing_or_malformed():
    payload = [{"text": "T", "applyUrl": "https://x", "categories": {}}]
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_lever_board("acme")
    assert listings[0]["posted_at"] is None

    payload_bad = [{"text": "T", "applyUrl": "https://x", "categories": {}, "createdAt": "not-a-number"}]
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload_bad)):
        listings = job_boards.fetch_lever_board("acme")
    assert listings[0]["posted_at"] is None


def test_lever_jobs_to_listings_carries_the_full_description_for_fetch_live_parity():
    """Section C parity fix (2026-09-12): Lever's list endpoint already returns the full
    plain-text description, same as Ashby's -- stages.fetch_live needs full_description_plain
    populated so a live Lever assessment never silently gets an empty description_text (the
    Greenhouse-only per-job fallback fetch doesn't understand a jobs.lever.co URL)."""
    payload = [{
        "text": "Backend Engineer", "applyUrl": "https://jobs.lever.co/acme/456/apply",
        "categories": {"location": "Raleigh, NC"}, "workplaceType": "hybrid",
        "descriptionPlain": "A" * 900,
    }]
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_lever_board("acme")
    assert listings[0]["full_description_plain"] == "A" * 900
    assert listings[0]["description_snippet"] == "A" * 600


def test_fetch_greenhouse_job_description_returns_content_field():
    payload = {"content": "<div><h3>About Us</h3><p>We build things.</p></div>", "title": "Engineer"}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        content = job_boards.fetch_greenhouse_job_description("acme", "123")
    assert content == "<div><h3>About Us</h3><p>We build things.</p></div>"


def test_fetch_greenhouse_job_description_none_on_missing_content():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({"title": "Engineer"})):
        assert job_boards.fetch_greenhouse_job_description("acme", "123") is None


def test_fetch_greenhouse_job_description_none_on_404():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({}, status_code=404)):
        assert job_boards.fetch_greenhouse_job_description("acme", "123") is None


def test_fetch_greenhouse_job_description_none_on_request_error():
    import httpx as real_httpx
    with patch("app.tools.job_boards.httpx.get", side_effect=real_httpx.RequestError("boom")):
        assert job_boards.fetch_greenhouse_job_description("acme", "123") is None


def test_fetch_greenhouse_job_questions_handles_dict_shaped_demographic_questions():
    """Regression for a real 2026-09-11 crash: demographic_questions (EEO/gender/ethnicity
    data) is a DICT wrapping its own questions list, not a flat list like `questions` --
    concatenating them directly raised TypeError. These fields are extracted as labels only,
    for pattern-recognition purposes, never a value -- same as any other needs_user_only
    field discovered via Playwright."""
    payload = {
        "questions": [{"label": "Email", "required": True, "fields": [{"name": "email", "type": "input_text"}]}],
        "demographic_questions": {
            "header": "Demographic Questions",
            "questions": [
                {"id": 123, "label": "I identify my gender as:", "required": True, "type": "multi_value_single_select"},
            ],
        },
    }
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        fields = job_boards.fetch_greenhouse_job_questions("acme", "1")
    assert len(fields) == 2
    assert fields[1]["label"] == "I identify my gender as:"
    assert fields[1]["field_type"] == "select"


def test_fetch_greenhouse_job_questions_handles_missing_demographic_questions():
    payload = {"questions": [{"label": "Email", "required": True, "fields": [{"name": "email", "type": "input_text"}]}]}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        fields = job_boards.fetch_greenhouse_job_questions("acme", "1")
    assert len(fields) == 1


def test_fetch_greenhouse_job_questions_returns_none_on_404():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({}, status_code=404)):
        assert job_boards.fetch_greenhouse_job_questions("acme", "1") is None


def test_parse_greenhouse_job_url_extracts_slug_and_id():
    assert job_boards.parse_greenhouse_job_url("https://job-boards.greenhouse.io/botworks/jobs/123") == ("botworks", "123")
    assert job_boards.parse_greenhouse_job_url("https://boards.greenhouse.io/acme/jobs/456") == ("acme", "456")
    assert job_boards.parse_greenhouse_job_url("https://jobs.lever.co/acme/456") is None


def test_fetch_lever_board_returns_empty_when_company_not_found():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({"ok": False, "error": "Document not found"})):
        assert job_boards.fetch_lever_board("nonexistent") == []


def test_strip_html_converts_block_tags_to_newlines_and_removes_markup():
    html = "<p>About the role</p><ul><li>5+ years Python</li><li>AWS &amp; GCP</li></ul>"
    text = job_boards.strip_html(html)
    assert "<" not in text
    assert "About the role" in text
    assert "5+ years Python" in text
    assert "AWS & GCP" in text


def test_strip_html_handles_empty_input():
    assert job_boards.strip_html(None) == ""
    assert job_boards.strip_html("") == ""


def test_extract_salary_range_parses_explicit_dollar_range():
    assert job_boards.extract_salary_range("Salary: $100,000 - $120,000 per year") == (100000, 120000)


def test_extract_salary_range_parses_k_shorthand():
    assert job_boards.extract_salary_range("Compensation: $100K-$120K") == (100000, 120000)


def test_extract_salary_range_returns_none_for_vague_prose():
    assert job_boards.extract_salary_range("We offer a competitive salary and great benefits") == (None, None)


def test_extract_salary_range_returns_none_for_a_single_figure():
    assert job_boards.extract_salary_range("This role pays $120,000 annually") == (None, None)


def test_extract_salary_range_rejects_implausible_range():
    assert job_boards.extract_salary_range("Call $5 - $10 for details") == (None, None)


def test_extract_salary_range_returns_none_for_empty_input():
    assert job_boards.extract_salary_range(None) == (None, None)
    assert job_boards.extract_salary_range("") == (None, None)


def test_strip_html_decodes_mdash_and_ndash():
    """Regression test for a real bug caught 2026-09-12 against a live Gridworks posting:
    '$201,250&mdash;$238,750 USD' left as literal '&mdash;' text broke salary extraction,
    since neither the salary regex's dash alternatives nor a literal ampersand-entity matched."""
    assert job_boards.strip_html("$201,250&mdash;$238,750 USD") == "$201,250—$238,750 USD"
    assert job_boards.strip_html("2020&ndash;2024") == "2020–2024"


def test_extract_salary_range_handles_a_real_posting_with_mdash_entity():
    html = "<p>US Base Salary Pay Range</p><p>$201,250&mdash;$238,750 USD</p>"
    text = job_boards.strip_html(html)
    assert job_boards.extract_salary_range(text) == (201250, 238750)


def test_fetch_greenhouse_board_status_ok_with_listings():
    payload = {"jobs": [{"title": "Product Manager", "company_name": "Botworks", "absolute_url": "u", "location": {"name": "Remote"}, "id": 1}]}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        result = job_boards.fetch_greenhouse_board_status("botworks")
    assert result.status == "ok"
    assert result.http_status == 200
    assert len(result.listings) == 1


def test_fetch_greenhouse_board_status_empty_when_zero_jobs():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({"jobs": []})):
        result = job_boards.fetch_greenhouse_board_status("quietcompany")
    assert result.status == "empty"
    assert result.http_status == 200
    assert result.listings == []


def test_fetch_greenhouse_board_status_unavailable_on_non_200():
    """Section A1 (2026-09-12): a non-200 must never be reported the same way as a genuinely
    empty board -- this is the exact ambiguity that made a closed/withdrawn job indistinguishable
    from a real 'nothing posted right now' state."""
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({}, status_code=404)):
        result = job_boards.fetch_greenhouse_board_status("gonecompany")
    assert result.status == "unavailable"
    assert result.http_status == 404
    assert result.listings == []


def test_fetch_greenhouse_board_status_unavailable_on_request_error():
    import httpx as httpx_module
    with patch("app.tools.job_boards.httpx.get", side_effect=httpx_module.RequestError("boom")):
        result = job_boards.fetch_greenhouse_board_status("unreachable")
    assert result.status == "unavailable"
    assert result.http_status is None


def test_fetch_greenhouse_board_status_invalid_response_when_no_jobs_key():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({"not_jobs": []})):
        result = job_boards.fetch_greenhouse_board_status("weirdcompany")
    assert result.status == "invalid_response"


def test_fetch_greenhouse_board_still_returns_plain_list_for_existing_callers():
    payload = {"jobs": [{"title": "Product Manager", "company_name": "Botworks", "absolute_url": "u", "location": {"name": "Remote"}, "id": 1}]}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_greenhouse_board("botworks")
    assert isinstance(listings, list)
    assert len(listings) == 1


def test_fetch_lever_board_status_ok_with_listings():
    payload = [{"text": "Backend Engineer", "applyUrl": "https://jobs.lever.co/acme/1", "id": "1", "categories": {}}]
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        result = job_boards.fetch_lever_board_status("acme")
    assert result.status == "ok"
    assert len(result.listings) == 1


def test_fetch_lever_board_status_empty_when_zero_postings():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response([])):
        result = job_boards.fetch_lever_board_status("quietcompany")
    assert result.status == "empty"


def test_fetch_lever_board_status_unavailable_on_non_200():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({}, status_code=404)):
        result = job_boards.fetch_lever_board_status("gonecompany")
    assert result.status == "unavailable"
    assert result.http_status == 404


def test_fetch_lever_board_status_invalid_response_when_not_a_list():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({"ok": False, "error": "Document not found"})):
        result = job_boards.fetch_lever_board_status("nonexistent")
    assert result.status == "invalid_response"


def test_fetch_lever_board_still_returns_plain_list_for_existing_callers():
    payload = [{"text": "Backend Engineer", "applyUrl": "https://jobs.lever.co/acme/1", "id": "1", "categories": {}}]
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_lever_board("acme")
    assert isinstance(listings, list)
    assert len(listings) == 1


# Real shape confirmed live 2026-09-12 against api.ashbyhq.com/posting-api/job-board/lawco.
_REAL_ASHBY_JOB = {
    "id": "00000000-0000-4000-8000-000000000001",
    "title": "Associate Product Manager (AI)",
    "department": "Product",
    "employmentType": "FullTime",
    "location": "Bengaluru",
    "publishedAt": "2026-03-11T12:01:16.293+00:00",
    "isListed": True,
    "isRemote": False,
    "workplaceType": "Onsite",
    "jobUrl": "https://jobs.ashbyhq.com/lawco/00000000-0000-4000-8000-000000000001",
    "applyUrl": "https://jobs.ashbyhq.com/lawco/00000000-0000-4000-8000-000000000001/application",
    "descriptionPlain": "We are looking for an Associate Product Manager to join our AI team.",
}


def test_ashby_jobs_to_listings_normalizes_real_shaped_response():
    listings = job_boards.ashby_jobs_to_listings([_REAL_ASHBY_JOB], "lawco")
    assert len(listings) == 1
    listing = listings[0]
    assert listing["employer"] == "lawco"
    assert listing["title"] == "Associate Product Manager (AI)"
    assert listing["application_link"] == _REAL_ASHBY_JOB["applyUrl"]
    assert listing["requisition_id"] == _REAL_ASHBY_JOB["id"]
    assert listing["arrangement"] == "on-site"
    assert listing["remote_eligible_locations"] == []
    assert listing["posted_at"] == _REAL_ASHBY_JOB["publishedAt"]
    assert "Associate Product Manager" in listing["description_snippet"]


def test_ashby_jobs_to_listings_uses_structured_remote_field():
    remote_job = dict(_REAL_ASHBY_JOB, workplaceType="Remote", isRemote=True, location="Remote - US")
    listings = job_boards.ashby_jobs_to_listings([remote_job], "lawco")
    assert listings[0]["arrangement"] == "remote"
    assert listings[0]["remote_eligible_locations"] == ["any"]


def test_fetch_ashby_board_status_ok_with_listings():
    payload = {"jobs": [_REAL_ASHBY_JOB]}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        result = job_boards.fetch_ashby_board_status("lawco")
    assert result.status == "ok"
    assert result.http_status == 200
    assert len(result.listings) == 1


def test_fetch_ashby_board_status_empty_when_zero_jobs():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({"jobs": []})):
        result = job_boards.fetch_ashby_board_status("quietcompany")
    assert result.status == "empty"


def test_fetch_ashby_board_status_unavailable_on_non_200():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({}, status_code=404)):
        result = job_boards.fetch_ashby_board_status("gonecompany")
    assert result.status == "unavailable"
    assert result.http_status == 404


def test_fetch_ashby_board_status_unavailable_on_request_error():
    import httpx as httpx_module
    with patch("app.tools.job_boards.httpx.get", side_effect=httpx_module.RequestError("boom")):
        result = job_boards.fetch_ashby_board_status("unreachable")
    assert result.status == "unavailable"
    assert result.http_status is None


def test_fetch_ashby_board_status_invalid_response_when_no_jobs_key():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({"not_jobs": []})):
        result = job_boards.fetch_ashby_board_status("weirdcompany")
    assert result.status == "invalid_response"


def test_fetch_ashby_board_still_returns_plain_list_for_existing_callers():
    payload = {"jobs": [_REAL_ASHBY_JOB]}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_ashby_board("lawco")
    assert isinstance(listings, list)
    assert len(listings) == 1


# Real shape confirmed live 2026-09-12 against
# learnco.wd1.myworkdayjobs.com/wday/cxs/learnco/Careers/jobs.
_REAL_WORKDAY_JOB = {
    "title": "Principal Solutions Portfolio Lead, AI",
    "externalPath": "/job/Remote---USA/Principal-Solutions-Lead--AI_R0000001",
    "locationsText": "Remote - USA",
    "postedOn": "Posted 16 Days Ago",
    "bulletFields": ["R0000001"],
}
_WORKDAY_SLUG = "learnco.wd1.myworkdayjobs.com/learnco/Careers"


def test_parse_workday_slug_splits_host_tenant_site():
    host, tenant, site = job_boards._parse_workday_slug(_WORKDAY_SLUG)
    assert host == "learnco.wd1.myworkdayjobs.com"
    assert tenant == "learnco"
    assert site == "Careers"


def test_parse_workday_slug_rejects_a_malformed_slug():
    with pytest.raises(job_boards.InvalidWorkdaySlug):
        job_boards._parse_workday_slug("just-one-segment")


def test_workday_jobs_to_listings_normalizes_real_shaped_response():
    listings = job_boards.workday_jobs_to_listings([_REAL_WORKDAY_JOB], "learnco", "Careers", "learnco.wd1.myworkdayjobs.com")
    assert len(listings) == 1
    listing = listings[0]
    assert listing["employer"] == "learnco"
    assert listing["title"] == "Principal Solutions Portfolio Lead, AI"
    assert listing["application_link"] == (
        "https://learnco.wd1.myworkdayjobs.com/en-US/Careers"
        "/job/Remote---USA/Principal-Solutions-Lead--AI_R0000001"
    )
    assert listing["requisition_id"] == "R0000001"
    assert listing["arrangement"] == "remote"
    assert listing["remote_eligible_locations"] == ["any"]
    assert listing["posted_at"] is None
    assert listing["posted_at_relative"] == "Posted 16 Days Ago"


def test_fetch_workday_board_status_ok_with_listings():
    payload = {"total": 1, "jobPostings": [_REAL_WORKDAY_JOB]}
    with patch("app.tools.job_boards.httpx.post", return_value=_fake_json_response(payload)):
        result = job_boards.fetch_workday_board_status(_WORKDAY_SLUG)
    assert result.status == "ok"
    assert result.http_status == 200
    assert len(result.listings) == 1


def test_fetch_workday_board_status_empty_when_zero_postings():
    payload = {"total": 0, "jobPostings": []}
    with patch("app.tools.job_boards.httpx.post", return_value=_fake_json_response(payload)):
        result = job_boards.fetch_workday_board_status(_WORKDAY_SLUG)
    assert result.status == "empty"


def test_fetch_workday_board_status_unavailable_on_non_200():
    with patch("app.tools.job_boards.httpx.post", return_value=_fake_json_response({}, status_code=404)):
        result = job_boards.fetch_workday_board_status(_WORKDAY_SLUG)
    assert result.status == "unavailable"
    assert result.http_status == 404


def test_fetch_workday_board_status_unavailable_on_request_error():
    import httpx as httpx_module
    with patch("app.tools.job_boards.httpx.post", side_effect=httpx_module.RequestError("boom")):
        result = job_boards.fetch_workday_board_status(_WORKDAY_SLUG)
    assert result.status == "unavailable"
    assert result.http_status is None


def test_fetch_workday_board_status_invalid_response_when_no_jobpostings_key():
    with patch("app.tools.job_boards.httpx.post", return_value=_fake_json_response({"not_jobpostings": []})):
        result = job_boards.fetch_workday_board_status(_WORKDAY_SLUG)
    assert result.status == "invalid_response"


def test_fetch_workday_board_status_invalid_response_on_malformed_slug():
    result = job_boards.fetch_workday_board_status("just-one-segment")
    assert result.status == "invalid_response"


def test_fetch_workday_board_still_returns_plain_list_for_existing_callers():
    payload = {"total": 1, "jobPostings": [_REAL_WORKDAY_JOB]}
    with patch("app.tools.job_boards.httpx.post", return_value=_fake_json_response(payload)):
        listings = job_boards.fetch_workday_board(_WORKDAY_SLUG)
    assert isinstance(listings, list)
    assert len(listings) == 1


def test_fetch_workday_job_description_returns_the_description_html():
    payload = {"jobPostingInfo": {"jobDescription": "<p>Real job description text.</p>"}}
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response(payload)):
        description = job_boards.fetch_workday_job_description(_WORKDAY_SLUG, _REAL_WORKDAY_JOB["externalPath"])
    assert description == "<p>Real job description text.</p>"


def test_fetch_workday_job_description_returns_none_on_failure():
    with patch("app.tools.job_boards.httpx.get", return_value=_fake_json_response({}, status_code=404)):
        description = job_boards.fetch_workday_job_description(_WORKDAY_SLUG, "/job/whatever")
    assert description is None


# Country-scope gate.
def test_detect_non_us_country_catches_the_real_ema_uk_posting():
    """The real regression case: "United Kingdom (Remote)" -- confirmed live 2026-09-12."""
    assert job_boards.detect_non_us_country("United Kingdom (Remote)") == "united kingdom"


def test_detect_non_us_country_none_for_a_us_location():
    assert job_boards.detect_non_us_country("Remote - United States") is None
    assert job_boards.detect_non_us_country("Denver, CO") is None


def test_detect_non_us_country_none_when_us_marker_also_present():
    """A dual-eligible listing ("Remote - US or UK") must never be rejected just because it
    also lists another country -- a US-based candidate can still apply."""
    assert job_boards.detect_non_us_country("Remote - US or UK") is None


def test_detect_non_us_country_uk_marker_does_not_match_inside_another_word():
    assert job_boards.detect_non_us_country("Duke University, NC") is None


def test_detect_non_us_country_structured_country_takes_precedence():
    """Confirmed live 2026-09-12: Ashby's Lawco AI posting had free-text location
    "Bengaluru" (no country word at all) but a real structured addressCountry of "India"."""
    assert job_boards.detect_non_us_country("Bengaluru", structured_country="India") == "India"


def test_detect_non_us_country_structured_us_returns_none():
    assert job_boards.detect_non_us_country("Anywhere", structured_country="United States") is None


def test_detect_non_us_country_none_for_empty_location():
    assert job_boards.detect_non_us_country("") is None
    assert job_boards.detect_non_us_country(None) is None


def test_ashby_jobs_to_listings_carries_structured_country():
    job_with_country = dict(_REAL_ASHBY_JOB, location="Bengaluru",
                            address={"postalAddress": {"addressCountry": "India", "addressLocality": "Bengaluru"}})
    listings = job_boards.ashby_jobs_to_listings([job_with_country], "lawco")
    assert listings[0]["country"] == "India"


def test_ashby_jobs_to_listings_country_none_when_no_address():
    listings = job_boards.ashby_jobs_to_listings([_REAL_ASHBY_JOB], "lawco")
    assert listings[0]["country"] is None


def test_workday_relative_age_days_parses_real_relative_text():
    assert job_boards.workday_relative_age_days("Posted Today") == 0
    assert job_boards.workday_relative_age_days("Posted Yesterday") == 1
    assert job_boards.workday_relative_age_days("Posted 10 Days Ago") == 10
    assert job_boards.workday_relative_age_days("Posted 1 Day Ago") == 1
    # "30+" means MORE than 30 -- returned as 31 so the default 30-day search window
    # excludes it instead of letting a months-old posting through as "~30d ago".
    assert job_boards.workday_relative_age_days("Posted 30+ Days Ago") == 31


def test_workday_relative_age_days_never_guesses():
    assert job_boards.workday_relative_age_days(None) is None
    assert job_boards.workday_relative_age_days("") is None
    assert job_boards.workday_relative_age_days("Open until filled") is None


def test_workday_jobs_to_listings_carries_age_days_approx_but_no_calendar_date():
    postings = [{"title": "Product Manager", "locationsText": "Raleigh, NC", "externalPath": "/job/x", "postedOn": "Posted 3 Days Ago"}]
    [listing] = job_boards.workday_jobs_to_listings(postings, "acme", "Careers", "acme.wd1.myworkdayjobs.com")
    assert listing["posted_at"] is None
    assert listing["posted_at_relative"] == "Posted 3 Days Ago"
    assert listing["age_days_approx"] == 3


# --- Greenhouse jobs linked from the employer's own careers site (2026-09-28) ---

def test_greenhouse_job_ref_reads_gh_jid_from_an_employer_careers_link():
    from app.tools.job_boards import greenhouse_job_ref
    link = "https://cloudworks.com/careers/job?4000000001&board=cloudworks&gh_jid=4000000001"
    assert greenhouse_job_ref(link, "cloudworks") == ("cloudworks", "4000000001")
    assert greenhouse_job_ref(link) is None  # no board token -> can't know the slug
    assert greenhouse_job_ref("https://job-boards.greenhouse.io/acme/jobs/123", "ignored") == ("acme", "123")
    assert greenhouse_job_ref("https://example.com/careers/42", "acme") is None


import pytest as _pytest


@_pytest.mark.parametrize("location,expected", [
    ("Berlin Office", "berlin"),
    ("Berlin; London; Munich; Paris; Stockholm; Tallinn", "berlin"),
    ("Hybrid - Stockholm", "stockholm"),
    ("EMEA", "emea"),
    # never a false positive: US twin towns name their state, mixed lists, US markers, unknown places
    ("Dublin, CA", None), ("Paris, TX", None), ("London; San Francisco", None),
    ("Remote - US", None), ("New York Office", None), ("San Francisco, CA", None), ("", None), (None, None),
])
def test_detect_non_us_city_is_conservative(location, expected):
    from app.tools.job_boards import detect_non_us_city
    assert detect_non_us_city(location) == expected


# --- Lever paging (2026-09-28) ---

import httpx as real_httpx

def _lever_page(start, n):
    return [{"text": f"Role {i}", "applyUrl": f"https://jobs.lever.co/acme/{i}/apply",
             "hostedUrl": f"https://jobs.lever.co/acme/{i}", "id": str(i), "categories": {}} for i in range(start, start + n)]


def test_lever_pages_with_limit_and_skip_until_a_short_page():
    size = job_boards.LEVER_PAGE_SIZE
    pages = {0: _lever_page(0, size), size: _lever_page(size, size), 2 * size: _lever_page(2 * size, 3)}
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append(params["skip"])
        return _fake_json_response(pages[params["skip"]])

    with patch("app.tools.job_boards.httpx.get", side_effect=fake_get):
        result = job_boards.fetch_lever_board_status("acme")
    assert result.status == "ok" and len(result.listings) == 2 * size + 3
    assert calls == [0, size, 2 * size]


def test_lever_stops_if_the_api_ignores_skip():
    size = job_boards.LEVER_PAGE_SIZE
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append(params["skip"])
        return _fake_json_response(_lever_page(0, size))  # same full page every time

    with patch("app.tools.job_boards.httpx.get", side_effect=fake_get):
        result = job_boards.fetch_lever_board_status("acme")
    assert len(result.listings) == size and calls == [0, size]


def test_lever_retries_a_stalled_page_then_fails_the_whole_board(monkeypatch):
    monkeypatch.setattr(job_boards, "LEVER_RETRY_BACKOFF_SECONDS", 0)
    size = job_boards.LEVER_PAGE_SIZE
    attempts = {"n": 0}

    def flaky(url, params=None, **kw):
        attempts["n"] += 1
        if params["skip"] == 0 and attempts["n"] == 1:
            raise real_httpx.ReadTimeout("stall")
        if params["skip"] == 0:
            return _fake_json_response(_lever_page(0, size))
        raise real_httpx.ReadTimeout("stall")  # page 2 never recovers

    with patch("app.tools.job_boards.httpx.get", side_effect=flaky):
        result = job_boards.fetch_lever_board_status("acme")
    # page 1 recovered on retry; page 2 exhausted its retries -> the board fails, no partial list
    assert result.status == "unavailable" and result.listings == []
    assert attempts["n"] == 2 + 1 + job_boards.LEVER_PAGE_RETRIES


# --- Workday paging + search-scoped tokens (2026-10-01) ---

def _wd_page(start, n, total):
    return {"total": total, "jobPostings": [{"title": f"Role {i}", "externalPath": f"/job/X/Role_{i}", "locationsText": "McLean, VA",
                                             "bulletFields": [f"R{i}"], "postedOn": "Posted Today"} for i in range(start, start + n)]}


def test_workday_pages_until_total_and_passes_search_text():
    calls = []

    def fake_post(url, json=None, **kw):
        calls.append((json["offset"], json["searchText"]))
        off = json["offset"]
        return _fake_json_response(_wd_page(off, min(20, 45 - off), 45))

    with patch("app.tools.job_boards.httpx.post", side_effect=fake_post):
        result = job_boards.fetch_workday_board_status("acme.wd1.myworkdayjobs.com/acme/Careers?q=Product Manager")
    assert result.status == "ok" and len(result.listings) == 45
    assert calls == [(0, "Product Manager"), (20, "Product Manager"), (40, "Product Manager")]
    assert result.listings[0]["application_link"].startswith("https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/")


def test_workday_respects_the_max_postings_cap(monkeypatch):
    monkeypatch.setenv("AGENT_WORKDAY_MAX_POSTINGS", "40")
    with patch("app.tools.job_boards.httpx.post", side_effect=lambda url, json=None, **kw: _fake_json_response(_wd_page(json["offset"], 20, 1000))):
        result = job_boards.fetch_workday_board_status("acme.wd1.myworkdayjobs.com/acme/Careers")
    assert len(result.listings) == 40


def test_workday_search_suffix_never_breaks_slug_parsing():
    assert job_boards._parse_workday_slug("acme.wd1.myworkdayjobs.com/acme/Careers?q=Product Manager") == ("acme.wd1.myworkdayjobs.com", "acme", "Careers")
    assert job_boards.workday_search_text("a/b/c") == ("a/b/c", "")


# --- Work-from-home locations and state matching (2026-10-01) ---

@_pytest.mark.parametrize("location,expected", [
    ("NC, Working at Home - North Carolina", ("remote", ["nc"])),
    ("NY - Virtual - E", ("remote", ["ny"])),
    ("Work From Home", ("remote_unclear", [])),
    ("Home-based - Seattle Area (US)", ("remote_unclear", [])),
    ("Examplefoods Raleigh-Home Office", ("hybrid_unclear", [])),  # a company office, not remote
    ("Remote - US", ("remote", ["any"])),
    ("Remote - NC", ("remote", ["nc"])),
])
def test_infer_arrangement_reads_work_from_home_wording(location, expected):
    assert job_boards._infer_arrangement(location) == expected


def test_state_eligible_matches_codes_and_names():
    assert job_boards.state_eligible("North Carolina", ["nc"])
    assert job_boards.state_eligible("NC", ["North Carolina"])
    assert job_boards.state_eligible("north carolina", ["Remote - North Carolina"])
    assert not job_boards.state_eligible("North Carolina", ["ny", "nj"])
    assert not job_boards.state_eligible("", ["nc"])
