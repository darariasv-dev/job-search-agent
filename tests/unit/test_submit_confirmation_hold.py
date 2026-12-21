"""By design: after the submit click, keep scanning for a confirmation and keep
the window open (still scanning) so the user can verify on screen; only after both windows
expire is the outcome 'uncertain'. Fake page + fake clock; no browser."""
from app.tools import browser_automation as ba


class Page:
    def __init__(self, contents, urls=None, submit_present=None):
        self._contents, self._urls, self._present = list(contents), list(urls or []), list(submit_present or [])
        self.i, self.screenshots, self.url = 0, [], "https://job-boards.greenhouse.io/x/jobs/1"

    def content(self):
        c = self._contents[min(self.i, len(self._contents) - 1)]
        if self._urls:
            self.url = self._urls[min(self.i, len(self._urls) - 1)]
        self.i += 1
        return c

    def query_selector(self, sel):
        if not self._present:
            return object()
        return object() if self._present[min(self.i - 1, len(self._present) - 1)] else None

    def screenshot(self, path): self.screenshots.append(path)


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t
    def sleep(self, s): self.t += s


def test_late_confirmation_within_the_wait_window_counts_as_submitted(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    clock = Clock()
    page = Page(["<form>spinner</form>", "<form>spinner</form>", "<div>Thank you for applying!</div>"])
    out = ba._await_confirmation(page, page.url, wait_seconds=120, hold_seconds=600, poll_seconds=3, sleep=clock.sleep, clock=clock)
    assert out.submitted is True and out.matched_marker == "thank you for applying" and clock.t == 6


def test_confirmation_during_the_hold_still_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    clock = Clock()
    page = Page(["<form>spinner</form>"] * 50 + ["Your application has been received."])
    out = ba._await_confirmation(page, page.url, wait_seconds=60, hold_seconds=600, poll_seconds=3, sleep=clock.sleep, clock=clock)
    assert out.submitted is True and clock.t > 60  # found after the wait window, inside the hold


def test_no_confirmation_after_wait_and_hold_is_uncertain_with_observations(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    clock = Clock()
    page = Page(["<form>spinner</form>"], urls=["https://job-boards.greenhouse.io/x/jobs/1", "https://job-boards.greenhouse.io/x/jobs/1/confirmation"], submit_present=[True, False])
    out = ba._await_confirmation(page, page.url, wait_seconds=6, hold_seconds=6, poll_seconds=3, sleep=clock.sleep, clock=clock)
    assert out.submitted is False and out.ambiguous is True
    assert "url_changed=True" in out.evidence_text and "form_gone=True" in out.evidence_text and "hold" in out.evidence_text
    assert clock.t >= 12 and len(page.screenshots) == 1


def test_submit_form_signature_accepts_wait_and_hold():
    import inspect
    params = inspect.signature(ba.submit_form).parameters
    assert "confirmation_wait_seconds" in params and "hold_open_seconds" in params
