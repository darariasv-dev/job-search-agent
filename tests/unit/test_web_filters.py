"""app.web.filters: the pure apply_filters rules and the /filters HTMX router (tested on a
small FastAPI app carrying only this router -- never the full app)."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.pipeline.records import SearchResult
from app.tools import policy_files
from app.web import filters as filters_module


def _row(**overrides) -> SearchResult:
    base = dict(
        employer="Acme", title="Solutions Engineer", family="B", band="open", provider="greenhouse",
        board_token="acme", metro="remote", workplace_type="remote",
        canonical_url="https://job-boards.greenhouse.io/acme/jobs/1",
        salary_min=None, salary_max=None, age_days=3, has_domain_signal=True,
        description_available=True, is_adjacent=False,
    )
    base.update(overrides)
    return SearchResult(**base)


def _defaults(**overrides) -> dict:
    f = dict(policy_files.SEARCH_FILTER_DEFAULTS)
    f.update(overrides)
    return f


def test_family_filter_treats_adjacent_as_family_b():
    rows = [_row(family="A", title="Product Manager"), _row(family="B"), _row(family="B", is_adjacent=True)]
    assert len(filters_module.apply_filters(rows, _defaults(family="B"))) == 2
    assert len(filters_module.apply_filters(rows, _defaults(family="A"))) == 1
    assert len(filters_module.apply_filters(rows, _defaults(family="both"))) == 3


def test_metro_filter_maps_dc_and_always_passes_remote_rows():
    rows = [
        _row(metro="washington", workplace_type="onsite"),
        _row(metro="raleigh", workplace_type="onsite"),
        _row(metro="raleigh", workplace_type="remote"),
        _row(metro="raleigh", workplace_type="remote_unclear"),
    ]
    kept = filters_module.apply_filters(rows, _defaults(metro="dc"))
    assert [r.metro for r in kept] == ["washington", "raleigh", "raleigh"]
    assert len(filters_module.apply_filters(rows, _defaults(metro="all"))) == 4


def test_remote_only():
    rows = [_row(workplace_type="remote"), _row(workplace_type="remote_unclear"), _row(workplace_type="hybrid")]
    assert len(filters_module.apply_filters(rows, _defaults(remote_only=True))) == 2


def test_min_salary_excludes_only_known_salaries_below_floor():
    rows = [_row(salary_max=70000), _row(salary_max=90000), _row(salary_max=None)]
    kept = filters_module.apply_filters(rows, _defaults(min_salary=80000))
    assert [r.salary_max for r in kept] == [90000, None]


def test_max_age_excludes_only_known_ages_above_limit():
    rows = [_row(age_days=50), _row(age_days=10), _row(age_days=None)]
    kept = filters_module.apply_filters(rows, _defaults(max_age_days=45))
    assert [r.age_days for r in kept] == [10, None]


def test_hide_no_signal_keeps_unknown_rows():
    rows = [
        _row(has_domain_signal=True),
        _row(has_domain_signal=False, description_available=True),   # real "no" -> hidden
        _row(has_domain_signal=False, description_available=False),  # "?" -> stays
    ]
    kept = filters_module.apply_filters(rows, _defaults(hide_no_signal=True))
    assert len(kept) == 2
    assert all(not (r.has_domain_signal is False and r.description_available) for r in kept)


def test_hide_adjacent():
    rows = [_row(), _row(is_adjacent=True)]
    assert len(filters_module.apply_filters(rows, _defaults(hide_adjacent=True))) == 1


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(policy_files, "SEARCH_FILTERS_POLICY_PATH", tmp_path / "search_filters.yaml")
    # The router's defaults were bound at import time; point both entry points at the tmp file.
    monkeypatch.setattr(
        filters_module.policy_files, "load_search_filters",
        lambda path=None: policy_files.normalize_search_filters(
            policy_files.load_yaml_policy(tmp_path / "search_filters.yaml")[0]
        ),
    )
    real_save = policy_files.save_search_filters
    monkeypatch.setattr(
        filters_module.policy_files, "save_search_filters",
        lambda f, path=None: real_save(f, tmp_path / "search_filters.yaml"),
    )
    app = FastAPI()
    app.include_router(filters_module.router)
    return TestClient(app)


def test_get_filter_bar_renders_current_values(tmp_path, monkeypatch):
    (tmp_path / "search_filters.yaml").write_text("version: v1\nfamily: B\nmetro: dc\nmin_salary: 80000\nhide_adjacent: true\n")
    client = _client(tmp_path, monkeypatch)
    resp = client.get("/filters")
    assert resp.status_code == 200
    html = resp.text
    assert 'hx-post="/filters"' in html
    assert '<option value="B" selected>' in html
    assert '<option value="dc" selected>' in html
    assert 'name="min_salary"' in html and 'value="80000"' in html
    assert 'name="hide_adjacent" value="1" checked' in html


def test_post_filters_saves_and_returns_hx_trigger(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    resp = client.post("/filters", data={
        "family": "A", "metro": "raleigh", "remote_only": "1", "min_salary": "90000",
        "max_age_days": "30", "hide_no_signal": "1",
    })
    assert resp.status_code == 204
    assert resp.headers["HX-Trigger"] == "filters-changed"
    saved = policy_files.load_search_filters(tmp_path / "search_filters.yaml")
    assert saved["family"] == "A"
    assert saved["metro"] == "raleigh"
    assert saved["remote_only"] is True
    assert saved["min_salary"] == 90000
    assert saved["max_age_days"] == 30
    assert saved["hide_no_signal"] is True
    assert saved["hide_adjacent"] is False  # unchecked checkbox -> absent -> False


def test_post_filters_with_bad_value_saves_nothing_and_returns_422(tmp_path, monkeypatch):
    (tmp_path / "search_filters.yaml").write_text("version: v1\nfamily: both\n")
    client = _client(tmp_path, monkeypatch)
    resp = client.post("/filters", data={"family": "Z", "metro": "all", "max_age_days": "45"})
    assert resp.status_code == 422
    assert "HX-Trigger" not in resp.headers
    assert 'role="alert"' in resp.text
    assert policy_files.load_search_filters(tmp_path / "search_filters.yaml")["family"] == "both"
