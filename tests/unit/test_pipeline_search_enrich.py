"""app.pipeline.search_enrich: bounded, zero-model-call salary/AI-signal enrichment for the
few dozen listings that survive `search`'s filters. Offline -- every fetcher is patched."""
from unittest.mock import patch

from app.pipeline import search_cache, search_enrich
from app.pipeline.records import SearchResult

GH_URL = "https://job-boards.greenhouse.io/examplesoft2/jobs/9200001"
WD_TOKEN = "examplecable.wd115.myworkdayjobs.com/examplecable/ExampleCable_Careers"
WD_URL = "https://examplecable.wd115.myworkdayjobs.com/en-US/ExampleCable_Careers/job/NY---New-York/Sr-Product-Manager_R000002"
SALARY_HTML = "<p>Great role.</p><p>Pay Range: $165,000 - $207,000</p><p>We build agentic AI.</p>"


def _result(provider="greenhouse", url=GH_URL, token="examplesoft2", title="Solutions Engineer", salary_max=None):
    return SearchResult(
        employer="Examplesoft", title=title, family="B", band="open", provider=provider,
        board_token=token, metro="remote", workplace_type="remote", canonical_url=url,
        salary_max=salary_max,
    )


def _conn(tmp_path):
    return search_cache.get_connection(tmp_path / "state.db")


def test_cache_miss_fetches_saves_and_populates_salary_and_signal(tmp_path):
    conn = _conn(tmp_path)
    r = _result()
    with patch("app.tools.job_boards.fetch_greenhouse_job_description", return_value=SALARY_HTML) as fetch:
        search_enrich.enrich_search_results([r], conn)
    fetch.assert_called_once_with("examplesoft2", "9200001")
    assert (r.salary_min, r.salary_max) == (165000, 207000)
    assert r.has_domain_signal is True
    assert search_cache.get_cached_job_detail(conn, GH_URL) is not None
    assert r.description_available is True
    assert r.description_text and "165,000" in r.description_text  # Release 1: text kept on the row for route/to-do annotation


def test_cache_hit_skips_the_fetcher(tmp_path):
    conn = _conn(tmp_path)
    search_cache.save_cached_job_detail(conn, GH_URL, "Pay Range: $100,000 - $120,000")
    r = _result()
    with patch("app.tools.job_boards.fetch_greenhouse_job_description") as fetch:
        search_enrich.enrich_search_results([r], conn)
    fetch.assert_not_called()
    assert r.salary_max == 120000


def test_max_fetches_is_honored(tmp_path):
    conn = _conn(tmp_path)
    results = [_result(url=f"https://job-boards.greenhouse.io/examplesoft2/jobs/{i}") for i in range(5)]
    with patch("app.tools.job_boards.fetch_greenhouse_job_description", return_value=SALARY_HTML) as fetch:
        search_enrich.enrich_search_results(results, conn, max_fetches=2)
    assert fetch.call_count == 2
    assert sum(1 for r in results if r.salary_max is not None) == 2


def test_failed_fetch_leaves_salary_none_and_caches_nothing(tmp_path):
    conn = _conn(tmp_path)
    r = _result()
    with patch("app.tools.job_boards.fetch_greenhouse_job_description", return_value=None):
        search_enrich.enrich_search_results([r], conn)
    assert r.salary_max is None
    assert r.has_domain_signal is False
    assert search_cache.get_cached_job_detail(conn, GH_URL) is None


def test_lever_and_ashby_rows_are_never_fetched(tmp_path):
    conn = _conn(tmp_path)
    rows = [
        _result(provider="lever", url="https://jobs.lever.co/acme/1/apply", token="acme"),
        _result(provider="ashby", url="https://jobs.ashbyhq.com/acme/1/application", token="acme"),
    ]
    with patch("app.tools.job_boards.fetch_greenhouse_job_description") as gh, \
         patch("app.tools.job_boards.fetch_workday_job_description") as wd:
        search_enrich.enrich_search_results(rows, conn)
    gh.assert_not_called()
    wd.assert_not_called()


def test_workday_row_is_fetched_with_slug_and_external_path(tmp_path):
    conn = _conn(tmp_path)
    r = _result(provider="workday", url=WD_URL, token=WD_TOKEN)
    with patch("app.tools.job_boards.fetch_workday_job_description", return_value=SALARY_HTML) as fetch:
        search_enrich.enrich_search_results([r], conn)
    fetch.assert_called_once_with(WD_TOKEN, "/job/NY---New-York/Sr-Product-Manager_R000002")
    assert r.salary_max == 207000


def test_existing_title_signal_is_never_downgraded(tmp_path):
    conn = _conn(tmp_path)
    r = _result(title="AI Solutions Engineer")
    r.has_domain_signal = True
    with patch("app.tools.job_boards.fetch_greenhouse_job_description", return_value="<p>Plain text, no pay range.</p>"):
        search_enrich.enrich_search_results([r], conn)
    assert r.has_domain_signal is True
    assert r.salary_max is None


def test_known_salary_is_not_refetched_for_salary_but_signal_can_still_upgrade(tmp_path):
    conn = _conn(tmp_path)
    r = _result(salary_max=150000)
    with patch("app.tools.job_boards.fetch_greenhouse_job_description", return_value="<p>Pay: $1 - $2. We ship LLM agents.</p>"):
        search_enrich.enrich_search_results([r], conn)
    assert r.salary_max == 150000
    assert r.has_domain_signal is True
