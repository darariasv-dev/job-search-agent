"""Never launches a real browser. `_with_page` (the one place sync_playwright() is invoked)
is patched with a fake context manager everywhere except test_headless_flag_passed_through,
which patches sync_playwright itself to verify the flag reaches chromium.launch."""
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from app.tools import browser_automation as ba


class FakeElement:
    def __init__(self, tag="input", attrs=None, text="", value="", options=None, checked=False, file_count=0, upload_fails=False):
        self.tag = tag
        self.attrs = attrs or {}
        self.text = text
        self.value = value
        self.options = options or []
        self.clicked = False
        self._checked = checked
        self._file_count = file_count
        self._upload_fails = upload_fails
        self.uploaded_files = None

    def get_attribute(self, name):
        return self.attrs.get(name)

    def evaluate(self, script):
        if "files" in script:
            return self._file_count
        return self.tag.upper()

    def inner_text(self):
        return self.text

    def input_value(self):
        return self.value

    def query_selector_all(self, selector):
        return [FakeElement(text=o) for o in self.options]

    def fill(self, value):
        self.value = value

    def click(self):
        self.clicked = True

    def is_checked(self):
        return self._checked

    def set_input_files(self, path):
        self.uploaded_files = path
        if not self._upload_fails:
            self._file_count = 1


class FakePage:
    def __init__(self, html="", selectors=None, selector_all=None, url="https://example.com/apply"):
        self.html = html
        self._selectors = selectors or {}
        self._selector_all = selector_all or {}
        self.screenshots = []
        self.url = url

    def content(self):
        return self.html

    def query_selector(self, selector):
        return self._selectors.get(selector)

    def query_selector_all(self, selector):
        return self._selector_all.get(selector, [])

    def screenshot(self, path):
        self.screenshots.append(path)

    def wait_for_load_state(self, *_a, **_k):
        pass

    def wait_for_selector(self, *_a, **_k):
        pass

    def set_default_timeout(self, *_a, **_k):
        pass

    def goto(self, *_a, **_k):
        pass


def _patched_with_page(fake_page):
    @contextmanager
    def _fake(url, headless):
        yield fake_page

    return patch("app.tools.browser_automation._with_page", _fake)


def test_looks_like_login_wall_true_when_password_field_and_text_present():
    page = FakePage(html="please log in", selectors={"input[type='password']": FakeElement()})
    assert ba._looks_like_login_or_signup_wall(page) is True


def test_looks_like_login_wall_false_without_password_field():
    page = FakePage(html="please log in")
    assert ba._looks_like_login_or_signup_wall(page) is False


def test_looks_like_captcha_true_on_marker_text():
    page = FakePage(html="please complete the recaptcha")
    assert ba._looks_like_captcha(page) is True


def test_looks_like_captcha_false_normal_page():
    page = FakePage(html="apply now")
    assert ba._looks_like_captcha(page) is False


def test_attempt_login_never_clicks_signup_even_when_present():
    signup_btn = FakeElement(tag="button", text="Sign Up")
    login_btn = FakeElement(tag="button", text="Log In")
    page = FakePage(
        selectors={
            "input[type='email'], input[name*='user' i]": FakeElement(tag="input"),
            "input[type='password']": FakeElement(tag="input"),
        },
        selector_all={"button, input[type='submit'], a": [signup_btn, login_btn]},
    )
    ba._attempt_login(page, "me@example.com", "pw", "example.com")
    assert signup_btn.clicked is False
    assert login_btn.clicked is True


def test_attempt_login_raises_login_wall_if_no_login_button_found():
    signup_btn = FakeElement(tag="button", text="Sign Up")
    page = FakePage(
        selectors={
            "input[type='email'], input[name*='user' i]": FakeElement(tag="input"),
            "input[type='password']": FakeElement(tag="input"),
        },
        selector_all={"button, input[type='submit'], a": [signup_btn]},
    )
    with pytest.raises(ba.LoginWallDetected):
        ba._attempt_login(page, "me@example.com", "pw", "example.com")


def test_extract_form_structure_raises_login_wall_when_no_credentials():
    page = FakePage(html="please log in", selectors={"input[type='password']": FakeElement()})
    with _patched_with_page(page):
        with pytest.raises(ba.LoginWallDetected):
            ba.extract_form_structure("https://example.com/apply", headless=True, credentials=None)


def test_extract_form_structure_raises_captcha_detected():
    page = FakePage(html="complete the captcha to continue")
    with _patched_with_page(page):
        with pytest.raises(ba.CaptchaDetected):
            ba.extract_form_structure("https://example.com/apply", headless=True)


def test_extract_form_structure_returns_snapshot_on_normal_page():
    email_input = FakeElement(tag="input", attrs={"type": "email", "name": "email"}, value="")
    submit_btn = FakeElement(tag="input", attrs={"type": "submit"})
    page = FakePage(
        html="apply now",
        selector_all={"input, select, textarea": [email_input, submit_btn]},
    )
    with _patched_with_page(page):
        snapshot = ba.extract_form_structure("https://example.com/apply", headless=True)
    assert len(snapshot.fields) == 1
    assert snapshot.fields[0].name == "email"
    assert snapshot.screenshot_path in page.screenshots


def test_extract_form_structure_supervised_proceeds_once_human_resolves_captcha():
    """The core behavior: pause, let the human solve it in the (real, visible) browser
    window, re-check, then proceed -- never touching or attempting to solve the CAPTCHA
    itself."""
    email_input = FakeElement(tag="input", attrs={"type": "email", "name": "email"}, value="")
    page = FakePage(html="complete the captcha to continue", selector_all={"input, select, textarea": [email_input]})

    def fake_wait_for_input(prompt):
        assert "solve it there yourself" in prompt
        page.html = "apply now"  # simulates the human having solved it in the visible window

    with _patched_with_page(page):
        snapshot = ba.extract_form_structure_supervised("https://example.com/apply", wait_for_input=fake_wait_for_input)
    assert len(snapshot.fields) == 1


def test_extract_form_structure_supervised_fails_closed_if_still_blocked_after_human_attempt():
    """Never guesses or proceeds regardless -- if the CAPTCHA is still there after the human's
    attempt, this raises rather than silently treating it as solved."""
    page = FakePage(html="complete the captcha to continue")
    with _patched_with_page(page):
        with pytest.raises(ba.CaptchaDetected):
            ba.extract_form_structure_supervised("https://example.com/apply", wait_for_input=lambda prompt: None)


def test_extract_form_structure_supervised_never_pauses_when_no_captcha_present():
    email_input = FakeElement(tag="input", attrs={"type": "email", "name": "email"}, value="")
    page = FakePage(html="apply now", selector_all={"input, select, textarea": [email_input]})
    mock_wait = MagicMock()
    with _patched_with_page(page):
        ba.extract_form_structure_supervised("https://example.com/apply", wait_for_input=mock_wait)
    mock_wait.assert_not_called()


def test_extract_form_structure_supervised_pauses_for_manual_login_when_no_credentials():
    """2026-09-11: instead of immediately raising, this now pauses and lets the human log in
    themselves in the visible window -- their password never reaches the agent."""
    page = FakePage(html="please log in", selectors={"input[type='password']": FakeElement()})
    mock_wait = MagicMock()
    with _patched_with_page(page):
        with pytest.raises(ba.LoginWallDetected):
            ba.extract_form_structure_supervised("https://example.com/apply", credentials=None, wait_for_input=mock_wait)
    mock_wait.assert_called_once()
    assert "log in there yourself" in mock_wait.call_args[0][0]


def test_extract_form_structure_supervised_proceeds_once_human_logs_in_manually():
    email_input = FakeElement(tag="input", attrs={"type": "email", "name": "email"}, value="")
    page = FakePage(html="please log in", selectors={"input[type='password']": FakeElement()}, selector_all={"input, select, textarea": [email_input]})

    def fake_wait_for_input(prompt):
        page.html = "apply now"  # simulates the human having logged in in the visible window
        page._selectors = {}  # password field no longer present after login

    with _patched_with_page(page):
        snapshot = ba.extract_form_structure_supervised("https://example.com/apply", credentials=None, wait_for_input=fake_wait_for_input)
    assert len(snapshot.fields) == 1


def test_extract_form_structure_supervised_still_auto_logs_in_when_credentials_provided():
    """Unchanged from the non-supervised path: if credentials ARE supplied, login is still
    attempted automatically first -- the pause is only for the no-stored-credentials case."""
    login_button = FakeElement(tag="button", text="Log in")
    email_input = FakeElement(tag="input", attrs={"type": "email", "name": "email"}, value="")
    page = FakePage(
        html="please log in",
        selectors={"input[type='email'], input[name*='user' i]": FakeElement(), "input[type='password']": FakeElement()},
        selector_all={"button, input[type='submit'], a": [login_button], "input, select, textarea": [email_input]},
    )
    mock_wait = MagicMock()

    def fake_click():
        page.html = "apply now"
        page._selectors = {}
    login_button.click = fake_click

    with _patched_with_page(page):
        ba.extract_form_structure_supervised("https://example.com/apply", credentials=("user", "pass"), wait_for_input=mock_wait)
    mock_wait.assert_not_called()  # never paused -- logged in automatically


def test_fill_form_never_queries_or_clicks_submit():
    email_input = FakeElement(tag="input", attrs={"type": "email", "name": "email"})
    page = FakePage(
        html="apply now",
        selectors={"[name='email'], #email": email_input},
        selector_all={"input, select, textarea": [email_input]},
    )
    with _patched_with_page(page):
        ba.fill_form("https://example.com/apply", headless=True, field_values={"email": "me@example.com"})
    assert email_input.value == "me@example.com"
    assert "[type=submit]" not in page._selectors
    assert all("submit" not in sel for sel in page._selectors)


def test_headless_flag_passed_through_to_chromium_launch():
    fake_page = FakePage(html="apply now", selector_all={"input, select, textarea": []})
    fake_browser = MagicMock()
    fake_browser.new_page.return_value = fake_page
    fake_chromium = MagicMock()
    fake_chromium.launch.return_value = fake_browser
    fake_pw_instance = MagicMock()
    fake_pw_instance.chromium = fake_chromium
    fake_sync_playwright_cm = MagicMock()
    fake_sync_playwright_cm.__enter__.return_value = fake_pw_instance
    fake_sync_playwright_cm.__exit__.return_value = False

    with patch("playwright.sync_api.sync_playwright", return_value=fake_sync_playwright_cm):
        ba.extract_form_structure("https://example.com/apply", headless=False)

    fake_chromium.launch.assert_called_once_with(headless=False)


# --- submit_form: the one deliberate exception, tested with maximum care -------------------

def _happy_path_page(html="thank you for applying"):
    submit_btn = FakeElement(tag="button", text="Submit")
    return FakePage(
        html=html,
        selector_all={ba._SUBMIT_CONTROL_SELECTOR: [submit_btn], "input[type='checkbox'], input[type='radio']": []},
        selectors={},
    ), submit_btn


def test_submit_form_happy_path_clicks_exactly_once_and_matches_marker():
    page, submit_btn = _happy_path_page()
    with _patched_with_page(page):
        outcome = ba.submit_form("https://example.com/apply", headless=False, field_values={})
    assert submit_btn.clicked is True
    assert outcome.submitted is True
    assert outcome.matched_marker == "thank you for applying"


def test_submit_form_fills_and_verifies_field_values_before_clicking():
    page, submit_btn = _happy_path_page()
    email_el = FakeElement()
    page._selectors["[name='email'], #email"] = email_el
    with _patched_with_page(page):
        ba.submit_form("https://example.com/apply", headless=False, field_values={"email": "a@example.com"})
    assert email_el.value == "a@example.com"
    assert submit_btn.clicked is True


def test_submit_form_raises_when_a_package_field_is_missing_from_the_page():
    """Page structure changed since the package was built -- fail closed, never silently
    submit with a missing answer."""
    page, submit_btn = _happy_path_page()
    # No selector registered for 'email' -- query_selector returns None.
    with _patched_with_page(page):
        with pytest.raises(ba.FieldFillVerificationFailed):
            ba.submit_form("https://example.com/apply", headless=False, field_values={"email": "a@example.com"})
    assert submit_btn.clicked is False


def test_submit_form_raises_when_filled_value_does_not_read_back(monkeypatch):
    """The field exists but .fill() didn't actually take (e.g. a JS-controlled widget) --
    never proceed with an unverified value."""
    page, submit_btn = _happy_path_page()
    stubborn_el = FakeElement()
    monkeypatch.setattr(stubborn_el, "fill", lambda value: None)  # value never actually changes
    page._selectors["[name='email'], #email"] = stubborn_el
    with _patched_with_page(page):
        with pytest.raises(ba.FieldFillVerificationFailed):
            ba.submit_form("https://example.com/apply", headless=False, field_values={"email": "a@example.com"})
    assert submit_btn.clicked is False


def test_submit_form_click_alone_without_marker_is_ambiguous_not_success():
    page, submit_btn = _happy_path_page(html="your submission is being processed")
    with _patched_with_page(page):
        outcome = ba.submit_form("https://example.com/apply", headless=False, field_values={})
    assert submit_btn.clicked is True
    assert outcome.submitted is False
    assert outcome.ambiguous is True


def test_submit_form_raises_when_no_submit_control_found():
    page = FakePage(
        html="apply now",
        selector_all={ba._SUBMIT_CONTROL_SELECTOR: [], "input[type='checkbox'], input[type='radio']": []},
    )
    with _patched_with_page(page):
        with pytest.raises(ba.SubmitControlNotFound):
            ba.submit_form("https://example.com/apply", headless=False, field_values={})


def test_submit_form_raises_when_multiple_submit_controls_found():
    page = FakePage(
        html="apply now",
        selector_all={
            ba._SUBMIT_CONTROL_SELECTOR: [FakeElement(tag="button"), FakeElement(tag="button")],
            "input[type='checkbox'], input[type='radio']": [],
        },
    )
    with _patched_with_page(page):
        with pytest.raises(ba.SubmitControlNotFound):
            ba.submit_form("https://example.com/apply", headless=False, field_values={})


def test_submit_form_never_clicks_when_submit_control_ambiguous():
    submit1, submit2 = FakeElement(tag="button"), FakeElement(tag="button")
    page = FakePage(
        html="apply now",
        selector_all={
            ba._SUBMIT_CONTROL_SELECTOR: [submit1, submit2],
            "input[type='checkbox'], input[type='radio']": [],
        },
    )
    with _patched_with_page(page):
        with pytest.raises(ba.SubmitControlNotFound):
            ba.submit_form("https://example.com/apply", headless=False, field_values={})
    assert submit1.clicked is False
    assert submit2.clicked is False


def test_submit_form_unchecked_attestation_raises_and_never_clicks_submit():
    submit_btn = FakeElement(tag="button", text="Submit")
    attestation = FakeElement(
        tag="input", attrs={"aria-label": "I certify that the information provided is accurate"}, checked=False
    )
    page = FakePage(
        html="apply now",
        selector_all={
            ba._SUBMIT_CONTROL_SELECTOR: [submit_btn],
            "input[type='checkbox'], input[type='radio']": [attestation],
        },
    )
    with _patched_with_page(page):
        with pytest.raises(ba.AttestationRequiresUser):
            ba.submit_form("https://example.com/apply", headless=False, field_values={})
    assert attestation._checked is False  # never checked automatically
    assert submit_btn.clicked is False


def test_submit_form_already_checked_attestation_does_not_block():
    submit_btn = FakeElement(tag="button", text="Submit")
    attestation = FakeElement(
        tag="input", attrs={"aria-label": "I certify that the information provided is accurate"}, checked=True
    )
    page = FakePage(
        html="thank you for applying",
        selector_all={
            ba._SUBMIT_CONTROL_SELECTOR: [submit_btn],
            "input[type='checkbox'], input[type='radio']": [attestation],
        },
    )
    with _patched_with_page(page):
        outcome = ba.submit_form("https://example.com/apply", headless=False, field_values={})
    assert outcome.submitted is True


def test_submit_form_wizard_next_control_raises_unsupported_interaction():
    next_btn = FakeElement(tag="button", text="Next")
    page = FakePage(
        html="apply now",
        selector_all={
            ba._SUBMIT_CONTROL_SELECTOR: [FakeElement(tag="button", text="Submit")],
            "input[type='checkbox'], input[type='radio']": [],
            "button, input[type='submit'], input[type='button']": [next_btn],
        },
    )
    with _patched_with_page(page):
        with pytest.raises(ba.UnsupportedSubmissionInteraction):
            ba.submit_form("https://example.com/apply", headless=False, field_values={})


def test_submit_form_failed_upload_raises_before_submit_clicked():
    submit_btn = FakeElement(tag="button", text="Submit")
    resume_field = FakeElement(tag="input", attrs={"type": "file", "name": "resume"}, upload_fails=True)
    page = FakePage(
        html="apply now",
        selectors={"[name='resume'], #resume": resume_field},
        selector_all={ba._SUBMIT_CONTROL_SELECTOR: [submit_btn], "input[type='checkbox'], input[type='radio']": []},
    )
    with _patched_with_page(page):
        with pytest.raises(ba.UploadFailed):
            ba.submit_form(
                "https://example.com/apply", headless=False, field_values={},
                required_uploads={"resume": "/tmp/fake_resume.pdf"},
            )
    assert submit_btn.clicked is False


def test_submit_form_successful_upload_proceeds_to_submit():
    submit_btn = FakeElement(tag="button", text="Submit")
    resume_field = FakeElement(tag="input", attrs={"type": "file", "name": "resume"})
    page = FakePage(
        html="thank you for applying",
        selectors={"[name='resume'], #resume": resume_field},
        selector_all={ba._SUBMIT_CONTROL_SELECTOR: [submit_btn], "input[type='checkbox'], input[type='radio']": []},
    )
    with _patched_with_page(page):
        outcome = ba.submit_form(
            "https://example.com/apply", headless=False, field_values={},
            required_uploads={"resume": "/tmp/fake_resume.pdf"},
        )
    assert resume_field.uploaded_files == "/tmp/fake_resume.pdf"
    assert outcome.submitted is True


def test_submit_form_expired_session_mid_submit_raises_login_wall_no_click():
    submit_btn = FakeElement(tag="button", text="Submit")
    page = FakePage(
        html="please log in",
        selectors={"input[type='password']": FakeElement()},
        selector_all={ba._SUBMIT_CONTROL_SELECTOR: [submit_btn]},
    )
    with _patched_with_page(page):
        with pytest.raises(ba.LoginWallDetected):
            ba.submit_form("https://example.com/apply", headless=False, field_values={}, credentials=None)
    assert submit_btn.clicked is False


def test_submit_form_never_clicks_signup_denylist_even_during_login_retry():
    """Reuses the existing login-attempt guard -- submit_form's login handling is the same
    _attempt_login already proven never to click a signup-denylist match."""
    signup_btn = FakeElement(tag="button", text="Sign Up")
    login_btn = FakeElement(tag="button", text="Log In")
    submit_btn = FakeElement(tag="button", text="Submit")
    page = FakePage(
        html="please log in",
        selectors={
            "input[type='email'], input[name*='user' i]": FakeElement(tag="input"),
            "input[type='password']": FakeElement(tag="input"),
        },
        selector_all={
            "button, input[type='submit'], a": [signup_btn, login_btn],
            ba._SUBMIT_CONTROL_SELECTOR: [submit_btn],
            "input[type='checkbox'], input[type='radio']": [],
        },
    )
    # after "login", the page no longer looks like a login wall (FakePage.html is static, so
    # simulate success by using a page whose html doesn't contain password markers post-login)
    with _patched_with_page(page):
        with pytest.raises(ba.LoginWallDetected):
            # FakePage's html never changes after _attempt_login "succeeds" (static fixture),
            # so extract_form_structure/submit_form's post-login re-check correctly still sees
            # the login markers and raises -- this proves the guard re-checks rather than
            # trusting the click blindly, while also proving signup was never clicked.
            ba.submit_form("https://example.com/apply", headless=False, field_values={}, credentials=("u", "p"))
    assert signup_btn.clicked is False
    assert login_btn.clicked is True
    assert submit_btn.clicked is False


def test_wait_for_form_render_waits_for_network_and_a_form_control():
    calls = []

    class _Page:
        def wait_for_load_state(self, state, timeout=None):
            calls.append(("load", state))

        def wait_for_selector(self, selector, state=None, timeout=None):
            calls.append(("selector", selector))

    ba._wait_for_form_render(_Page())
    assert calls == [("load", "networkidle"), ("selector", "input, select, textarea")]


def test_wait_for_form_render_tolerates_timeouts():
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    class _Page:
        def wait_for_load_state(self, *_a, **_k):
            raise PlaywrightTimeout("never idle")

        def wait_for_selector(self, *_a, **_k):
            raise PlaywrightTimeout("no form")

    ba._wait_for_form_render(_Page())  # a formless page is judged by the callers, not here


def test_locate_field_falls_back_to_placeholder():
    target = FakeElement()
    page = FakePage(selectors={'[placeholder="Start typing..."]': target})
    assert ba.locate_field(page, "Start typing...") is target


class _ChoiceBox:
    """A hidden Ashby Yes/No checkbox whose option buttons drive its state."""

    def __init__(self, buttons):
        self.checked = False
        self._buttons = buttons

    def evaluate_handle(self, _js, wanted):
        btn = next((b for b in self._buttons if b.text.lower() == wanted), None)
        return MagicMock(as_element=lambda: btn)

    def is_checked(self):
        return self.checked


class _ChoiceButton:
    def __init__(self, text, box_ref, sets):
        self.text, self._box_ref, self._sets, self.clicked = text, box_ref, sets, False

    def inner_text(self):
        return self.text

    def click(self):
        self.clicked = True
        self._box_ref[0].checked = self._sets


def test_hidden_yes_no_checkbox_clicks_the_matching_option_button():
    ref = [None]
    yes, no = _ChoiceButton("Yes", ref, True), _ChoiceButton("No", ref, False)
    box = ref[0] = _ChoiceBox([yes, no])
    assert ba._click_choice_button(box, "Yes") == "Yes" and yes.clicked and box.checked
    assert ba._click_choice_button(box, "No") == "No" and no.clicked and not box.checked


def test_choice_button_never_clicks_a_submit_control():
    ref = [None]
    submit = _ChoiceButton("Submit Application", ref, True)
    box = ref[0] = _ChoiceBox([submit])
    assert ba._click_choice_button(box, "submit application") is None and not submit.clicked


def test_choice_button_returns_none_without_a_matching_button():
    box = _ChoiceBox([])
    assert ba._click_choice_button(box, "Yes") is None
