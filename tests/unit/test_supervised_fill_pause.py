"""Caught live 2026-09-13 (Examplesoft, user's terminal): the human pause returned instantly and
the recheck could never pass on a Greenhouse form. Pins the fixes: (1) a real pause BLOCKS on
stdin until a line arrives, and stale buffered stdin is drained first; (2) EOF stdin fails
closed with a clear message instead of proceeding; (3) after the human confirms, only a
VISIBLE challenge blocks -- the always-present reCAPTCHA marker does not; (4) extraction
happens before the pause so a blocked result carries the field inventory and screenshot."""
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from app.tools import browser_automation as ba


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
    def __init__(self, html, fields=(), challenge_frames=()):
        self.html, self.fields, self.frames, self.screenshots = html, list(fields), list(challenge_frames), []
    def content(self): return self.html
    def query_selector(self, sel):
        return next((f for f in self.fields if sel.startswith(f"[name='{f.attrs.get('name')}']")), None)
    def query_selector_all(self, sel):
        if sel.startswith("input"): return self.fields
        if "recaptcha" in sel: return self.frames
        return []
    def screenshot(self, path): self.screenshots.append(path)


def _patched(page):
    @contextmanager
    def _fake(url, headless):
        yield page
    return patch("app.tools.browser_automation._with_page", _fake)


GH = "<script src='https://www.google.com/recaptcha/api.js'></script><form>"  # Greenhouse-style: marker always present


def test_marker_without_visible_challenge_proceeds_after_the_human_confirms(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    page = Page(GH, fields=[El({"name": "email", "type": "email"})], challenge_frames=[El(visible=True, height=60, tag="iframe")])  # badge only
    prompts = []
    with _patched(page):
        before, after = ba.extract_and_fill_supervised("https://job-boards.greenhouse.io/x/jobs/1", lambda s: {"email": "a@b.c"}, None,
                                                       wait_for_input=lambda p: prompts.append(p))
    assert len(prompts) == 1 and "marker detected" in prompts[0]
    assert after.fields[0].current_value == "a@b.c"


def test_visible_challenge_after_confirmation_fails_closed_with_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    page = Page(GH, fields=[El({"name": "email", "type": "email"})], challenge_frames=[El(visible=True, height=480, tag="iframe")])
    with _patched(page), pytest.raises(ba.CaptchaDetected, match="still visible") as exc_info:
        ba.extract_and_fill_supervised("https://x/apply", lambda s: {}, None, wait_for_input=lambda p: None)
    snap = exc_info.value.snapshot
    assert [f.name for f in snap.fields] == ["email"] and snap.screenshot_path  # extracted BEFORE the pause


def test_challenge_text_counts_as_visible_challenge():
    assert ba._visible_captcha_challenge(Page("<div>Please select all images with a bus</div>")) is True
    assert ba._visible_captcha_challenge(Page(GH)) is False


def test_eof_stdin_fails_closed_instead_of_proceeding(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    def eof(prompt):
        raise EOFError
    page = Page(GH, fields=[El({"name": "email", "type": "email"})])
    with _patched(page), pytest.raises(ba.CaptchaDetected, match="no interactive stdin"):
        ba.extract_and_fill_supervised("https://x/apply", lambda s: {}, None, wait_for_input=eof)


def test_blocked_record_carries_fields_and_screenshot(tmp_path, monkeypatch):
    from app.db.connection import init_db
    from app.workers import applications, form_filler
    conn = init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, source_confidence) VALUES ('L1','Acme','SE','https://x/apply','h','now','verified_ats')")
    conn.commit()
    app = applications.create_prepared_application(conn, "L1", "v1")
    snap = ba.FormSnapshot(url="https://x/apply", fields=[ba.FormField(name="email", label="Email", field_type="email")], screenshot_path=str(tmp_path / "s.png"))
    out = form_filler._save_blocked_record(conn, app["id"], {"id": "L1", "source_confidence": "verified_ats"}, "x", "supervised", "blocked_captcha", "challenge", snapshot=snap)
    rec = form_filler.get_latest_form_fill_record(conn, app["id"])
    assert out["unresolved_count"] == 1 and rec["screenshot_path"] == str(tmp_path / "s.png")
    assert rec["unresolved_fields"][0]["field_name"] == "email" and rec["unresolved_fields"][0]["reason_category"] == "blocked"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX stdin semantics")
def test_a_real_pause_blocks_until_a_line_arrives_and_stale_stdin_is_drained():
    """A child process runs the real pause on real stdin (a pipe). It must NOT return before we
    send a newline; a newline pre-loaded before the prompt must be drained, not consumed as
    the confirmation. (Drain applies to a TTY; on a pipe we assert the blocking itself.)"""
    code = (
        "import sys, pathlib; sys.path.insert(0, %r)\n"
        "from app.tools import browser_automation as ba\n"
        "class P:\n"
        "    def __init__(self): self.html='recaptcha'\n"
        "    def content(self): return self.html\n"
        "    def query_selector(self, s): return None\n"
        "    def query_selector_all(self, s): return []\n"
        "print('before-pause', flush=True)\n"
        "ba._ask_human(input, 'confirm: ', 'https://x')\n"
        "print('after-pause', flush=True)\n"
    ) % str(Path.cwd())
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "before-pause"
    time.sleep(1.5)
    assert proc.poll() is None, "the pause returned without any input -- it did not block"
    proc.stdin.write("\n"); proc.stdin.flush()
    out = proc.stdout.readline().strip()  # input() echoes the prompt on the same stdout line
    proc.wait(timeout=10)
    assert out.endswith("after-pause") and proc.returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX stdin semantics")
def test_pause_on_closed_stdin_fails_closed_in_a_real_process():
    code = (
        "import sys, pathlib; sys.path.insert(0, %r)\n"
        "from app.tools import browser_automation as ba\n"
        "try:\n"
        "    ba._ask_human(input, 'confirm: ', 'https://x')\n"
        "except ba.CaptchaDetected as e:\n"
        "    print('CLOSED:' + str(e), flush=True)\n"
    ) % str(Path.cwd())
    out = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert "CLOSED:no interactive stdin" in out.stdout
