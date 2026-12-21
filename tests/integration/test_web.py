import os

from fastapi.testclient import TestClient


def test_dashboard_boots_with_empty_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    from app.web.main import app

    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert "agent-system" in response.text
    assert "No tasks yet" in response.text


def test_dashboard_shows_usage_accounting_when_calls_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    from app.accounting import ledger
    from app.db.connection import init_db
    from app.web.main import app

    conn = init_db()
    call_id = ledger.record_call_started(conn, None, "fit_assessment", model="claude-haiku-4-5-20251001", prompt_chars=500)
    ledger.record_call_finished(
        conn, call_id, success=True, response_chars=120,
        usage={"measured": True, "input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 0,
               "cache_creation_input_tokens": 0, "total_cost_usd": 0.001, "duration_api_ms": 500},
    )
    conn.close()

    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert "Usage accounting" in response.text
    assert "fit_assessment" in response.text
    assert "120 / 30" in response.text  # measured input/output tokens shown, not chars/4
    assert "1/1 calls measured" in response.text


def test_dashboard_shows_unavailable_for_estimated_only_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    from app.accounting import ledger
    from app.db.connection import init_db
    from app.web.main import app

    conn = init_db()
    call_id = ledger.record_call_started(conn, None, "fit_assessment", model="x", prompt_chars=500)
    ledger.record_call_finished(conn, call_id, success=True, response_chars=120, usage=None)
    conn.close()

    client = TestClient(app)
    response = client.get("/")
    assert "0/1 calls measured" in response.text
    assert "unavailable" in response.text  # never fabricates a measured figure


def test_healthz(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "agent.db"))
    from app.web.main import app

    client = TestClient(app)
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
