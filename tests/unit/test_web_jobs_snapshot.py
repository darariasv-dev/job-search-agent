"""Release 1 app surface: feed snapshot + flags (app.pipeline.search_cache), snapshot writing
and policy-default resolution in scripts.run_pipeline.run_search, the background refresh
job runner (app.web.jobs), and the Jobs.command launcher. Fully offline: discovery,
enrichment, annotation and subprocess.run are patched."""
import json
import time
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.pipeline import search_cache
from app.pipeline.records import SearchResult
from app.web import jobs

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


import pytest


@pytest.fixture(autouse=True)
def _isolate_jobs_db(tmp_path, monkeypatch):
    """No test in this module may touch the real data/pipeline/web_jobs.db, whatever path a
    call resolves to."""
    monkeypatch.setattr(jobs, "DEFAULT_PATH", tmp_path / "isolated_web_jobs.db")


def _row(url="https://job-boards.greenhouse.io/acme/jobs/1", **overrides):
    base = dict(
        employer="Acme", title="Solutions Engineer", family="B", band="open", provider="greenhouse",
        board_token="acme", metro="remote", workplace_type="remote", canonical_url=url,
        salary_min=90000, salary_max=120000, posted_at="2026-09-01T00:00:00+00:00", age_days=3,
        has_domain_signal=True, is_new=True, route="native_form", todos=["create account", "captcha"],
        description_text="We build agentic AI tools.",
    )
    base.update(overrides)
    return SearchResult(**base)


# --- snapshot -------------------------------------------------------------------------

def test_feed_snapshot_round_trips_rows_in_order_with_meta(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    rows = [_row(), _row(url="https://job-boards.greenhouse.io/acme/jobs/2", is_new=False, todos=[])]
    search_cache.save_feed_snapshot(conn, rows, {"run_at": "2026-09-13T00:00:00+00:00", "boards_total": 66, "boards_failed": []})
    loaded, meta = search_cache.load_feed_snapshot(conn)
    assert [r.canonical_url for r in loaded] == [r.canonical_url for r in rows]
    assert loaded[0].todos == ["create account", "captcha"]
    assert loaded[0].is_new is True and loaded[1].is_new is False
    assert loaded[0].salary_max == 120000
    assert meta == {"run_at": "2026-09-13T00:00:00+00:00", "boards_total": 66, "boards_failed": []}


def test_feed_snapshot_replaces_previous_rows_and_meta(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_feed_snapshot(conn, [_row(), _row(url="u2")], {"run_at": "a", "extra": 1})
    search_cache.save_feed_snapshot(conn, [_row(url="u3")], {"run_at": "b"})
    loaded, meta = search_cache.load_feed_snapshot(conn)
    assert [r.canonical_url for r in loaded] == ["u3"]
    assert meta == {"run_at": "b"}


def test_feed_snapshot_tolerates_unknown_and_missing_keys(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_feed_snapshot(conn, [_row()], {})
    stored = json.loads(conn.execute("SELECT row_json FROM feed_snapshot").fetchone()["row_json"])
    stored["some_future_field"] = 1
    del stored["todos"]
    conn.execute("UPDATE feed_snapshot SET row_json = ?", (json.dumps(stored),))
    conn.commit()
    loaded, _ = search_cache.load_feed_snapshot(conn)
    assert loaded[0].todos == []
    assert loaded[0].employer == "Acme"


def test_empty_snapshot_loads_as_empty(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    assert search_cache.load_feed_snapshot(conn) == ([], {})


def test_update_meta_keeps_rows(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.save_feed_snapshot(conn, [_row()], {"run_at": "a"})
    search_cache.update_feed_snapshot_meta(conn, {"last_new_only_run_at": "b"})
    loaded, meta = search_cache.load_feed_snapshot(conn)
    assert len(loaded) == 1
    assert meta == {"run_at": "a", "last_new_only_run_at": "b"}


def test_feed_flags_set_get_and_delete(tmp_path):
    conn = search_cache.get_connection(tmp_path / "state.db")
    search_cache.set_feed_flag(conn, "u1", "saved")
    search_cache.set_feed_flag(conn, "u2", "hidden")
    assert search_cache.get_feed_flags(conn) == {"u1": "saved", "u2": "hidden"}
    search_cache.set_feed_flag(conn, "u1", "hidden")
    search_cache.set_feed_flag(conn, "u2", None)
    assert search_cache.get_feed_flags(conn) == {"u1": "hidden"}


# --- run_search writes the snapshot ---------------------------------------------------

def _offline_search(monkeypatch, tmp_path, rows):
    """Everything run_search touches, patched to stay offline and inside tmp_path."""
    from scripts import run_pipeline as rp
    from app.pipeline import funnel, search_enrich, todos

    state = search_cache.get_connection(tmp_path / "state.db")
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: state)
    real_funnel = funnel.get_connection
    monkeypatch.setattr(funnel, "get_connection", lambda path=None: real_funnel(tmp_path / "funnel.db"))
    monkeypatch.setattr(rp, "SEARCH_OUTPUT_DIR", tmp_path / "search")
    monkeypatch.setattr(rp.candidate_profile, "load_profile_seed", lambda: {"state_of_residence": "North Carolina"})
    monkeypatch.setattr(rp.boards_registry, "load_board_specs", lambda: [("greenhouse", "acme")])
    monkeypatch.setattr(rp.boards_registry, "load_metro_map", lambda: {("greenhouse", "acme"): "remote"})
    monkeypatch.setattr(rp.boards_registry, "load_ai_native_map", lambda: {})
    from app.tools.job_boards import BoardFetchResult
    monkeypatch.setattr(rp.stages, "discover_live_multi_cached",
                        lambda specs, conn, ttl_hours=6: ([], {("greenhouse", "acme"): BoardFetchResult("ok", 200, [])}))
    calls = {}

    def fake_search_listings(refs, metro_map, ai_native_map, candidate_state, **kw):
        calls.update(kw)
        return list(rows)

    monkeypatch.setattr(rp.stages, "search_listings", fake_search_listings)
    monkeypatch.setattr(rp.stages, "local_coverage_report",
                        lambda *a, **k: {"metro_board_count": 0, "local_core": [], "local_with_adjacent": [],
                                         "top_titles": [["Nurse", 40], ["Driver", 12]]})
    monkeypatch.setattr(search_enrich, "enrich_search_results", lambda results, conn, **k: results)
    monkeypatch.setattr(todos, "annotate_search_results", lambda results, conn=None, **k: results)
    return rp, state, calls


def test_run_search_writes_the_feed_snapshot(tmp_path, monkeypatch):
    rp, state, _ = _offline_search(monkeypatch, tmp_path, [_row(is_new=False)])
    rp.run_search("both", "all", 45, None, False)
    loaded, meta = search_cache.load_feed_snapshot(state)
    assert [r.canonical_url for r in loaded] == ["https://job-boards.greenhouse.io/acme/jobs/1"]
    assert meta["boards_total"] == 1
    assert meta["boards_failed"] == []
    assert meta["new_count"] == 1  # first ever sighting in this tmp state db
    assert meta["args"] == {"family": "both", "metro": "all", "max_age_days": 45, "min_salary": None, "new_only": False}
    assert meta["local_top_titles"] == [["Nurse", 40], ["Driver", 12]]
    assert "run_at" in meta


def test_new_only_run_keeps_the_full_snapshot(tmp_path, monkeypatch):
    rp, state, _ = _offline_search(monkeypatch, tmp_path, [_row(), _row(url="u2")])
    rp.run_search("both", "all", 45, None, False)
    rp.run_search("both", "all", 45, None, True)  # everything already seen -> 0 rows shown
    loaded, meta = search_cache.load_feed_snapshot(state)
    assert len(loaded) == 2
    assert "last_new_only_run_at" in meta
    assert meta["args"]["new_only"] is False


def test_run_search_falls_back_to_saved_filters_then_defaults(tmp_path, monkeypatch):
    rp, _state, calls = _offline_search(monkeypatch, tmp_path, [])
    from app.tools import policy_files
    monkeypatch.setattr(policy_files, "load_search_filters",
                        lambda: {"family": "A", "metro": "remote", "max_age_days": 10, "min_salary": 80000}, raising=False)
    rp.run_search()  # nothing passed on the CLI
    assert calls["families"] == ("A",)
    assert calls["max_age_days"] == 10
    assert calls["min_salary"] == 80000
    rp.run_search(max_age_days=3)  # CLI wins over the saved rule
    assert calls["max_age_days"] == 3


def test_run_search_defaults_when_no_saved_filters_exist(tmp_path, monkeypatch):
    rp, _state, calls = _offline_search(monkeypatch, tmp_path, [])
    from app.tools import policy_files
    monkeypatch.setattr(policy_files, "load_search_filters", lambda: {}, raising=False)
    rp.run_search()
    assert calls["families"] == ("A", "B")
    assert calls["max_age_days"] == 45
    assert calls["min_salary"] is None


# --- job runner ----------------------------------------------------------------------

class _Proc:
    def __init__(self, code=0, out="Boards queried: 1\n71 matching listing(s)", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


def _wait_done(job_id, path, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = jobs.get_job(job_id, path)
        if job["status"] in (jobs.STATUS_DONE, jobs.STATUS_FAILED):
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_refresh_job_runs_the_search_command_and_records_log(tmp_path):
    path = tmp_path / "web_jobs.db"
    with patch("app.web.jobs.subprocess.run", return_value=_Proc()) as run_mock:
        job_id = jobs.start_refresh_job(path=path, command=["python", "scripts/run_pipeline.py", "search", "--family", "both"])
        job = _wait_done(job_id, path)
    assert job["status"] == jobs.STATUS_DONE
    assert "71 matching listing(s)" in job["log"]
    assert job["command"] == "python scripts/run_pipeline.py search --family both"
    assert run_mock.call_args.kwargs["cwd"] == str(jobs.REPO_ROOT)


def test_refresh_job_failure_is_recorded_not_swallowed(tmp_path):
    path = tmp_path / "web_jobs.db"
    with patch("app.web.jobs.subprocess.run", return_value=_Proc(code=2, out="", err="boom")):
        job = _wait_done(jobs.start_refresh_job(path=path, command=["x"]), path)
    assert job["status"] == jobs.STATUS_FAILED
    assert "boom" in job["log"]


def test_only_one_refresh_runs_at_a_time(tmp_path):
    path = tmp_path / "web_jobs.db"
    started = {"n": 0}

    def slow_run(*a, **k):
        started["n"] += 1
        time.sleep(0.3)
        return _Proc()

    with patch("app.web.jobs.subprocess.run", side_effect=slow_run):
        first = jobs.start_refresh_job(path=path, command=["x"])
        second = jobs.start_refresh_job(path=path, command=["x"])
        assert first == second
        _wait_done(first, path)
        third = jobs.start_refresh_job(path=path, command=["x"])
        _wait_done(third, path)
    assert third != first
    assert started["n"] == 2


def test_search_command_uses_saved_filters(monkeypatch):
    from app.tools import policy_files
    monkeypatch.setattr(policy_files, "load_search_filters",
                        lambda: {"family": "B", "metro": "dc", "max_age_days": 20, "min_salary": 80000}, raising=False)
    cmd = jobs._search_command()
    assert cmd[1:] == ["scripts/run_pipeline.py", "search", "--family", "B", "--metro", "dc",
                       "--max-age-days", "20", "--min-salary", "80000"]


# --- routes --------------------------------------------------------------------------

def _client(monkeypatch, tmp_path):
    app = FastAPI()
    app.include_router(jobs.router)
    # TestClient runs sync endpoints on a worker thread, so each call must open its own
    # sqlite connection (a shared one would trip the same-thread check).
    state_path = tmp_path / "state.db"
    monkeypatch.setattr(search_cache, "get_connection", lambda path=None: _real_state_conn(state_path))
    monkeypatch.setattr(jobs, "DEFAULT_PATH", tmp_path / "web_jobs.db")
    return TestClient(app), _real_state_conn(state_path)


_real_state_conn = search_cache.get_connection  # captured before any test monkeypatches it


def test_jobs_latest_without_snapshot(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    resp = client.get("/jobs/latest")
    assert resp.status_code == 200
    assert "No search yet" in resp.text


def test_jobs_latest_with_snapshot(monkeypatch, tmp_path):
    client, state = _client(monkeypatch, tmp_path)
    search_cache.save_feed_snapshot(state, [_row()], {
        "run_at": jobs._now(), "boards_total": 66, "boards_failed": ["workday x unavailable"], "new_count": 4,
    })
    resp = client.get("/jobs/latest")
    assert "66 boards" in resp.text
    assert "1 failed" in resp.text
    assert "just now" in resp.text
    assert "workday x unavailable" in resp.text


def test_post_refresh_renders_job_partial_and_polls_while_running(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(jobs, "running_job", lambda kind="refresh", path=None: None)
    with patch("app.web.jobs.subprocess.run", side_effect=lambda *a, **k: (time.sleep(0.3), _Proc())[1]), \
         patch("app.web.jobs._search_command", return_value=["x"]):
        resp = client.post("/jobs/refresh")
        assert resp.status_code == 200
        assert 'hx-trigger="every 2s"' in resp.text
        job_id = resp.text.split("/jobs/")[1].split('"')[0]
        job = _wait_done(job_id, jobs.DEFAULT_PATH)
    done = client.get(f"/jobs/{job_id}")
    assert done.headers.get("HX-Trigger") == "refresh-done"
    assert "hx-trigger" not in done.text
    assert client.get("/jobs/nope").status_code == 404


def test_humanize_age():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)
    assert jobs.humanize_age(None) == "never"
    assert jobs.humanize_age((now - timedelta(seconds=10)).isoformat(), now) == "just now"
    assert jobs.humanize_age((now - timedelta(minutes=5)).isoformat(), now) == "5m ago"
    assert jobs.humanize_age((now - timedelta(hours=2)).isoformat(), now) == "2h ago"
    assert jobs.humanize_age((now - timedelta(days=3)).isoformat(), now) == "3d ago"


# --- launcher ------------------------------------------------------------------------

def test_jobs_command_binds_loopback_only():
    text = (REPO_ROOT / "Jobs.command").read_text()
    assert "--host 127.0.0.1" in text
    assert "0.0.0.0" not in text
    assert "open http://127.0.0.1:8000/feed" in text or 'open "$URL"' in text
    import os, stat
    assert os.stat(REPO_ROOT / "Jobs.command").st_mode & stat.S_IXUSR
