"""Release 3 supervised fill (2026-09-13): one visible page; the human clears a CAPTCHA or
login wall themselves (the agent never solves or bypasses one); extraction, classification
and filling happen on that same page; nothing is clicked. Never launches a real browser --
`_with_page` is patched exactly as tests/unit/test_browser_automation.py does."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from app.tools import browser_automation as ba


class FakeElement:
    def __init__(self, tag="input", attrs=None, value=""):
        self.tag, self.attrs, self.value = tag, attrs or {}, value

    def get_attribute(self, name): return self.attrs.get(name)
    def evaluate(self, script): return self.tag.upper()
    def inner_text(self): return ""
    def input_value(self): return self.value
    def query_selector_all(self, selector): return []
    def fill(self, value): self.value = value


class FakePage:
    def __init__(self, html, fields):
        self.html = html
        self.fields = fields
        self.screenshots = []

    def content(self): return self.html
    def query_selector(self, selector):
        for f in self.fields:
            if selector.startswith(f"[name='{f.attrs.get('name')}']"):
                return f
        return None
    def query_selector_all(self, selector): return list(self.fields) if selector.startswith("input") else []
    def screenshot(self, path): self.screenshots.append(path)


def _patched(page):
    @contextmanager
    def _fake(url, headless):
        assert headless is False  # supervised is always headed
        yield page
    return patch("app.tools.browser_automation._with_page", _fake)


def test_captcha_pauses_for_the_human_then_extracts_and_fills_on_the_same_page(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    first = FakeElement(attrs={"name": "first_name", "type": "text"})
    email = FakeElement(attrs={"name": "email", "type": "email"})
    page = FakePage("<div class='g-recaptcha'></div><form>", [first, email])
    prompts = []

    def human(prompt):
        prompts.append(prompt)
        page.html = "<form>"  # the human solved it in the window

    classify_calls = []
    def classify(snapshot):
        classify_calls.append([f.name for f in snapshot.fields])
        return {"first_name": "Ada", "email": "ada@example.com"}

    with _patched(page):
        before, after = ba.extract_and_fill_supervised("https://job-boards.greenhouse.io/x/jobs/1", classify, None, wait_for_input=human)
    assert len(prompts) == 1 and "never attempts to solve" in prompts[0]
    assert classify_calls == [["first_name", "email"]]
    assert first.value == "Ada" and email.value == "ada@example.com"
    assert [f.current_value for f in after.fields] == ["Ada", "ada@example.com"]
    assert len(page.screenshots) == 2  # before and after, same page


def test_captcha_challenge_still_visible_after_the_human_confirms_fails_closed(tmp_path, monkeypatch):
    """The recheck looks for a VISIBLE challenge (challenge wording here), not the marker --
    a bare 'captcha' script marker after confirmation is the Greenhouse badge case and proceeds."""
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    page = FakePage("<div>captcha: please select all images with a bus</div>", [])
    with _patched(page), pytest.raises(ba.CaptchaDetected, match="still visible"):
        ba.extract_and_fill_supervised("https://x/apply", lambda s: {}, None, wait_for_input=lambda p: None)


def test_no_wall_means_no_pause_and_nothing_is_clicked(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    f = FakeElement(attrs={"name": "phone", "type": "tel"})
    page = FakePage("<form>", [f])
    with _patched(page):
        ba.extract_and_fill_supervised("https://x/apply", lambda s: {"phone": "555"}, None, wait_for_input=lambda p: pytest.fail("no pause expected"))
    assert f.value == "555"


def test_form_filler_supervised_mode_uses_the_single_page_path(tmp_path, monkeypatch):
    """fill_application in supervised mode routes through extract_and_fill_supervised and
    records pending_review with the classified fields; unattended keeps the old two-call path."""
    from app.db.connection import init_db
    from app.workers import applications, form_filler, verification

    conn = init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, source_confidence) VALUES ('L1','Acme','SE','https://job-boards.greenhouse.io/acme/jobs/1','h','now','verified_ats')")
    conn.commit()
    app = applications.create_prepared_application(conn, "L1", "v1")
    monkeypatch.setattr(verification, "verify_listing", lambda url: verification.VerificationResult(status=verification.STATUS_VERIFIED_ACTIVE, evidence="ok", checked_at="now"))
    monkeypatch.setattr(verification, "record_verification", lambda *a, **k: None)
    monkeypatch.setattr(form_filler.profile_builder, "get_confirmed_profile_json", lambda c: {"identity": {"email": "ada@example.com"}})
    monkeypatch.setattr(form_filler, "classify_form_fields", lambda c, p, fields, task_id=None: [
        {"field_name": "email", "field_label": "Email", "outcome": form_filler.FIELD_OUTCOME_AUTO_FILLED, "value": "ada@example.com", "reason": ""}])
    seen = {}
    def fake_supervised(url, classify, creds, wait_for_input=None, human_present=True):
        assert human_present is True  # supervised = a person is at the keyboard
        seen["url"] = url
        snap = ba.FormSnapshot(url=url, fields=[ba.FormField(name="email", label="Email", field_type="email")], screenshot_path="s.png")
        values = classify(snap)
        seen["values"] = values
        return snap, ba.FormSnapshot(url=url, fields=[ba.FormField(name="email", label="Email", field_type="email", current_value=values["email"])], screenshot_path="s2.png")
    monkeypatch.setattr(ba, "extract_and_fill_supervised", fake_supervised)
    monkeypatch.setattr(ba, "extract_form_structure", lambda *a, **k: pytest.fail("two-call path must not run in supervised mode"))
    result = form_filler.fill_application(conn, app["id"], wait_for_input=lambda p: None)
    assert result["mode"] == form_filler.MODE_SUPERVISED and result["status"] == form_filler.STATUS_PENDING_REVIEW
    assert seen["values"] == {"email": "ada@example.com"}
    rec = form_filler.get_latest_form_fill_record(conn, app["id"])
    assert rec["status"] == "pending_review"
