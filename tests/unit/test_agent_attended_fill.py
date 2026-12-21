"""Agent-attended fill (user policy 2026-09-13): the agent fills in a visible browser with no
person at the keyboard while the machine is on and active. Pins: no stdin pause is ever
called; a CAPTCHA marker with no visible challenge proceeds to pending_review; a visible
challenge or a login wall without credentials blocks with the field inventory + screenshot
(handoff, never a bypass); an inactive machine never launches a browser; approved
agent-attended fills satisfy the first-submission gate but not unattended graduation."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from app.db.connection import init_db
from app.tools import browser_automation as ba
from app.tools import machine_state
from app.workers import applications, form_filler, recon, verification

LINK = "https://job-boards.greenhouse.io/acme/jobs/1"
GH = "<script src='https://www.google.com/recaptcha/api.js'></script><form>"


class El:
    def __init__(self, attrs=None, visible=False, height=0, tag="input"):
        self.attrs, self._visible, self._height, self.tag, self.value = attrs or {}, visible, height, tag, ""
    def get_attribute(self, n): return self.attrs.get(n)
    def evaluate(self, s): return self.tag.upper()
    def inner_text(self): return ""
    def input_value(self): return self.value
    def query_selector_all(self, s): return []
    def fill(self, v): self.value = v
    def is_visible(self): return self._visible
    def bounding_box(self): return {"height": self._height, "width": 300}


class Page:
    def __init__(self, html, fields=(), frames=()):
        self.html, self.fields, self.frames, self.screenshots = html, list(fields), list(frames), []
    def content(self): return self.html
    def query_selector(self, sel):
        if "password" in sel:
            return El() if "password" in self.html else None
        return next((f for f in self.fields if sel.startswith(f"[name='{f.attrs.get('name')}']")), None)
    def query_selector_all(self, sel):
        if sel.startswith("input"): return self.fields
        if "recaptcha" in sel: return self.frames
        return []
    def screenshot(self, path): self.screenshots.append(path)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    conn = init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, source_confidence) VALUES ('L1','Acme','SE',?, 'h','now','verified_ats')", (LINK,))
    conn.commit()
    app = applications.create_prepared_application(conn, "L1", "v1")
    monkeypatch.setattr(verification, "verify_listing", lambda url: verification.VerificationResult(status=verification.STATUS_VERIFIED_ACTIVE, evidence="ok", checked_at="now"))
    monkeypatch.setattr(verification, "record_verification", lambda *a, **k: None)
    monkeypatch.setattr(form_filler.profile_builder, "get_confirmed_profile_json", lambda c: {"identity": {"email": "ada@example.com"}})
    monkeypatch.setattr(form_filler, "classify_form_fields", lambda c, p, fields, task_id=None: [
        {"field_name": f.name, "field_label": f.label, "outcome": form_filler.FIELD_OUTCOME_AUTO_FILLED, "value": "ada@example.com", "reason": ""} for f in fields])
    monkeypatch.setattr(machine_state, "machine_is_awake", lambda: (True, "test"))
    monkeypatch.setattr("builtins.input", lambda *a, **k: pytest.fail("agent-attended must never read stdin"))
    return conn, app


def _patched(page):
    @contextmanager
    def _fake(url, headless):
        assert headless is False
        yield page
    return patch("app.tools.browser_automation._with_page", _fake)


def test_marker_without_visible_challenge_fills_and_records_pending_review(env):
    conn, app = env
    page = Page(GH, fields=[El({"name": "email", "type": "email"})], frames=[El(visible=True, height=60, tag="iframe")])
    with _patched(page):
        result = form_filler.fill_application(conn, app["id"], attended_by_agent=True)
    assert result["mode"] == form_filler.MODE_AGENT_ATTENDED and result["status"] == form_filler.STATUS_PENDING_REVIEW
    rec = form_filler.get_latest_form_fill_record(conn, app["id"])
    assert rec["filled_fields"] == {"email": "ada@example.com"} and rec["screenshot_path"]


def test_visible_challenge_blocks_with_inventory_and_screenshot(env):
    conn, app = env
    page = Page(GH, fields=[El({"name": "email", "type": "email"})], frames=[El(visible=True, height=480, tag="iframe")])
    with _patched(page):
        result = form_filler.fill_application(conn, app["id"], attended_by_agent=True)
    assert result["status"] == form_filler.STATUS_BLOCKED_CAPTCHA
    rec = form_filler.get_latest_form_fill_record(conn, app["id"])
    assert rec["unresolved_fields"][0]["field_name"] == "email" and rec["screenshot_path"] and rec["filled_fields"] == {}


def test_login_wall_without_credentials_blocks_immediately_in_agent_mode(env):
    conn, app = env
    page = Page("<form>Sign in <input type='password'></form>", fields=[El({"name": "email", "type": "email"})])
    with _patched(page):
        result = form_filler.fill_application(conn, app["id"], attended_by_agent=True)
    assert result["status"] == form_filler.STATUS_BLOCKED_LOGIN
    assert "no human present" in form_filler.get_latest_form_fill_record(conn, app["id"])["error"]


def test_inactive_machine_never_launches_a_browser(env, monkeypatch):
    conn, app = env
    monkeypatch.setattr(machine_state, "machine_is_awake", lambda: (False, "screen is locked"))
    with patch("app.tools.browser_automation._with_page", side_effect=AssertionError("browser must not launch")):
        result = form_filler.fill_application(conn, app["id"], attended_by_agent=True)
    assert result["status"] == form_filler.STATUS_FAILED and result["mode"] == form_filler.MODE_AGENT_ATTENDED
    assert "machine_not_active" in form_filler.get_latest_form_fill_record(conn, app["id"])["error"]


def test_supervised_path_is_unchanged_without_the_flag(env):
    conn, app = env
    page = Page("<form>", fields=[El({"name": "email", "type": "email"})])
    with _patched(page):
        result = form_filler.fill_application(conn, app["id"], wait_for_input=lambda p: None)
    assert result["mode"] == form_filler.MODE_SUPERVISED


def test_cli_flag_and_app_job_command():
    import scripts.run_pipeline as rp
    from app.web import jobs as web_jobs

    import subprocess
    import sys
    out = subprocess.run([sys.executable, "scripts/run_pipeline.py", "fill", "--help"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and "--agent" in out.stdout and "blocks and hands off" in out.stdout
    assert rp is not None
    cmd = web_jobs._fill_command(LINK)
    assert cmd[-3:] == ["fill", LINK, "--agent"] and "run_pipeline.py" in cmd[1]


def test_gate_counts_approved_agent_attended_fills_but_graduation_does_not(env):
    conn, app = env
    conn.execute("INSERT INTO form_fill_records (id, application_id, listing_id, platform_domain, listing_source_confidence, mode, status, filled_fields, unresolved_fields, created_at) "
                 "VALUES ('f1', ?, 'L1', 'd', 'verified_ats', 'agent_attended', 'pending_review', '{}', '[]', 'now')", (app["id"],))
    conn.commit()
    assert recon.first_submission_gate(conn, "Acme")["passed"] is False
    conn.execute("UPDATE form_fill_records SET status = 'approved' WHERE id = 'f1'")
    conn.commit()
    gate = recon.first_submission_gate(conn, "Acme")
    assert gate["passed"] is True and gate["reason"] == recon.GATE_PASSED_EMPLOYER_SUPERVISED_FILL
    assert recon.employer_supervised_fill_count(conn, "Acme") == 1  # alias kept
    with patch.dict("os.environ", {"AGENT_FORM_FILL_SUPERVISED_THRESHOLD": "1"}):
        assert form_filler.should_run_unattended(conn) is False  # agent-attended never graduates
