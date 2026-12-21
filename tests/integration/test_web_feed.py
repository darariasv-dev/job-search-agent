"""Feed screen (Release 1 app surface): renders the persisted search snapshot as cards, a
detail pane with route + to-dos, hide/save flags, keyboard JS, a denylist scan of every
rendered page, and a <300 ms render budget. The snapshot itself is owned by
app.pipeline.search_cache (sibling module); these tests inject rows through app.web.feed's
seams so they don't depend on the persistence layer's timing."""
import time

import pytest
from fastapi.testclient import TestClient

from app.db.connection import init_db
from app.pipeline.records import SearchResult
from app.tools import redaction
from app.web import feed


def _row(i=0, **kw):
    base = dict(
        employer=f"Acme{i}", title=f"Solutions Engineer {i}", family="B", band="open",
        provider="greenhouse", board_token="acme", metro="remote", workplace_type="remote",
        canonical_url=f"https://job-boards.greenhouse.io/acme/jobs/{1000 + i}",
        salary_min=90000, salary_max=120000, posted_at="2026-09-10T00:00:00+00:00", age_days=2,
        has_domain_signal=True, is_new=(i == 0), location_label="remote", description_available=True,
        description_text="We build agentic AI tooling for enterprise teams.", route="native_form",
        todos=["clearance: obtainable"],
    )
    base.update(kw)
    return SearchResult(**base)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    rows = [_row(0), _row(1, is_adjacent=True, route="requires_account", todos=["create account"])]
    meta = {"run_at": "2026-09-13T03:00:00+00:00", "boards_total": 66, "boards_failed": [], "new_count": 1,
            "local_top_titles": [["Registered Nurse", 40], ["Delivery Driver", 12]]}
    monkeypatch.setattr(feed, "_snapshot", lambda conn: (list(rows), dict(meta)))
    monkeypatch.setattr(feed, "_state_conn", lambda: _DummyConn())
    flags = {}
    monkeypatch.setattr(feed, "_flags", lambda conn: dict(flags))
    monkeypatch.setattr(feed, "_set_flag", lambda conn, url, flag: flags.pop(url, None) if flag is None else flags.__setitem__(url, flag))
    monkeypatch.setattr(feed, "_load_filters", lambda: {})
    monkeypatch.setattr(feed, "_apply_filters", lambda rows_, filters_: rows_)
    from app.web.main import app
    return TestClient(app)


class _DummyConn:
    def close(self):
        pass


def test_feed_renders_snapshot_rows_with_chips_and_new_badge(client):
    r = client.get("/feed")
    assert r.status_code == 200
    html = r.text
    assert "Acme0" in html and "Solutions Engineer 0" in html
    assert "NEW" in html
    assert "B+adj" in html  # adjacent chip on row 1
    assert "Apply on site" in html and "Needs account" in html
    assert "$90,000-$120,000" in html
    assert 'hx-get="/filters"' in html and 'hx-post="/jobs/refresh"' in html
    assert 'hx-get="/jobs/latest"' in html


def test_feed_local_empty_state_lists_top_titles_when_nothing_is_local(client):
    html = client.get("/feed").text
    assert "No posting resolves to Raleigh/Charlotte/DC" in html
    assert "Registered Nurse" in html


def test_posting_pane_shows_link_route_and_todos(client):
    link = "https://job-boards.greenhouse.io/acme/jobs/1001"
    r = client.get("/feed/posting", params={"link": link})
    assert r.status_code == 200
    assert f'href="{link}"' in r.text
    assert "Needs account" in r.text
    assert "create account" in r.text
    assert "agentic AI tooling" in r.text
    # Release 2: Assess lives in the match panel, loaded into #match on open.
    assert 'id="match"' in r.text and "/feed/match?link=" in r.text
    assert 'disabled title="Release 2 (S2.4)">Draft' in r.text


def test_posting_pane_404_for_unknown_link(client):
    r = client.get("/feed/posting", params={"link": "https://job-boards.greenhouse.io/acme/jobs/9"})
    assert r.status_code == 404


def test_hide_removes_the_row_and_save_adds_a_badge(client):
    link0 = "https://job-boards.greenhouse.io/acme/jobs/1000"
    r = client.post("/feed/hide", data={"link": link0})
    assert r.status_code == 200
    assert "Acme0" not in r.text and "Acme1" in r.text
    r = client.post("/feed/save", data={"link": "https://job-boards.greenhouse.io/acme/jobs/1001"})
    assert "Saved" in r.text


def test_keyboard_js_is_served(client):
    r = client.get("/static/feed.js")
    assert r.status_code == 200
    assert "'j'" in r.text and "'k'" in r.text and "'o'" in r.text


def _visible_text(html: str) -> str:
    """What a reader sees: script/style blocks and tag markup removed. The denylist's generic
    project-code pattern matches Tailwind class names like
    "slate-900" inside attributes, which no user ever reads -- scanning raw markup would fail
    on CSS, not on a disclosure."""
    import re

    from app.tools import job_boards

    stripped = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", html, flags=re.DOTALL | re.IGNORECASE)
    return job_boards.strip_html(stripped)


def test_every_feed_page_passes_the_denylist_scan(client, tmp_path):
    conn = init_db(tmp_path / "scan.db")
    denylist = redaction.load_denylist(conn)
    pages = [
        client.get("/feed").text,
        client.get("/feed/rows").text,
        client.get("/feed/posting", params={"link": "https://job-boards.greenhouse.io/acme/jobs/1000"}).text,
    ]
    for html in pages:
        hits = redaction.scan_for_disclosure(_visible_text(html), denylist)
        assert hits == [], [h.context for h in hits]


def test_feed_renders_100_rows_under_300ms(client, monkeypatch):
    rows = [_row(i) for i in range(100)]
    monkeypatch.setattr(feed, "_snapshot", lambda conn: (list(rows), {"run_at": "2026-09-13T03:00:00+00:00"}))
    client.get("/feed")  # warm template cache
    t0 = time.perf_counter()
    r = client.get("/feed")
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert r.status_code == 200
    assert "Acme99" in r.text
    assert elapsed_ms < 300, f"/feed took {elapsed_ms:.0f} ms"


def test_feed_degrades_to_empty_when_snapshot_helper_is_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    from app.pipeline import search_cache
    monkeypatch.setattr(feed, "_state_conn", lambda: search_cache.get_connection(tmp_path / "state.db"))
    monkeypatch.delattr(search_cache, "load_feed_snapshot", raising=False)
    monkeypatch.setattr(feed, "_load_filters", lambda: {})
    from app.web.main import app
    r = TestClient(app).get("/feed")
    assert r.status_code == 200
    assert "No postings in the snapshot yet" in r.text


def test_possible_repost_chip_renders_on_card_and_posting_pane(client, monkeypatch):
    # career-ops port (2026-09-28): a flagged row shows the chip; an unflagged one doesn't.
    flagged = _row(0, repost_of="https://job-boards.greenhouse.io/acme/jobs/1", repost_prior_first_seen_at="2026-08-02T00:00:00+00:00")
    plain = _row(1)
    monkeypatch.setattr(feed, "_snapshot", lambda conn: ([flagged, plain], {"run_at": "x", "boards_total": 1, "boards_failed": []}))
    html = client.get("/feed").text
    assert html.count("Possible repost") == 1
    assert "first seen 2026-08-02" in html
    pane = client.get("/feed/posting", params={"link": flagged.canonical_url}).text
    assert "Possible repost" in pane
    assert "Possible repost" not in client.get("/feed/posting", params={"link": plain.canonical_url}).text
