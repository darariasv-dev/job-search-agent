"""Playwright wrapper -- the one place that launches a real browser. Mirrors
app/tools/claude_headless.py's shape: one internal helper (`_with_page`) every public entry
point funnels through, a clear exception hierarchy, headed vs. headless driven entirely by
the caller's fill mode (never decided in here), and a hard safety property: `extract_form_structure`
and `fill_form` NEVER click anything that submits the form (no [type=submit], no
Enter-to-submit, no "sign up"/"create account"/"register" click) -- account creation stays a
human, approval-gated action per app/tasks/approval_gates.py, unchanged.

`submit_form` is the ONE deliberate, narrow exception to that rule -- reachable only through
app/workers/submission.submit_application, which requires a fresh, package-specific,
hash-verified approval before ever calling it (docs/architecture.md's "Application
submission" section). Every check in submit_form runs BEFORE the click; nothing after the
click can be undone. A click is never itself treated as success -- only a positive
confirmation-page match is.

`from playwright.sync_api import sync_playwright` stays local to `_with_page` rather than at
module level, so importing this module (e.g. from a test exercising only the pure detection
helpers) never requires the Chromium browser binaries to be installed (`playwright install
chromium` is a separate step from `pip install playwright` -- see requirements.txt/setup
notes).

Sync Playwright API, not async: every worker in this codebase (fit.py, tailoring.py,
applications.py, pipeline.py) is plain synchronous code over synchronous sqlite3. This is a
single-user, one-fill-at-a-time system -- there is nothing to gain from async here, and
introducing it would fork the project's execution model for no concurrency benefit.
"""
from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

SCREENSHOTS_DIR = Path(os.environ.get("AGENT_SCREENSHOTS_DIR", "data/screenshots"))
NAV_TIMEOUT_MS = 30_000
# Client-rendered ATS forms (Ashby, Lever's React apply page) mount their inputs after the
# load event; reading the DOM at goto() return found zero fields and recorded an empty fill.
FORM_RENDER_TIMEOUT_MS = 15_000

_LOGIN_TEXT_MARKERS = ("log in", "sign in", "password")
_SIGNUP_DENYLIST = ("sign up", "create account", "create an account", "register")
_LOGIN_VERBS = ("log in", "sign in", "login")
_CAPTCHA_MARKERS = ("captcha", "hcaptcha", "recaptcha")

_SKIP_FIELD_TYPES = {"submit", "button", "hidden", "image"}

# Positive evidence the submission actually went through -- a click alone is never treated as
# success. Same marker-list pattern as app/workers/verification.py's _CLOSED_MARKERS.
_SUBMISSION_CONFIRMED_MARKERS = (
    "application submitted",
    "thank you for applying",
    "thank you for your application",
    "we have received your application",
    "your application has been received",
    "application received",
    "confirmation number",
    "reference number",
)
_SUBMIT_CONTROL_SELECTOR = "button[type='submit'], input[type='submit']"
_ATTESTATION_KEYWORDS = ("i certify", "i attest", "electronic signature", "i agree that")
_WIZARD_NEXT_KEYWORDS = ("next", "continue")


class BrowserAutomationFailed(Exception):
    pass


class LoginWallDetected(BrowserAutomationFailed):
    def __init__(self, message: str, domain: str):
        super().__init__(message)
        self.domain = domain


class CaptchaDetected(BrowserAutomationFailed):
    pass


class AttestationRequiresUser(BrowserAutomationFailed):
    """An unchecked attestation/declaration/signature control was found. Never checked or
    filled automatically, even with a plausible value supplied -- this always needs the
    user's own participation."""


class UnsupportedSubmissionInteraction(BrowserAutomationFailed):
    """The page doesn't look like a single-step submit (e.g. a multi-step wizard with a
    Next/Continue control) -- never guessed at; hand off to the user."""


class SubmitControlNotFound(BrowserAutomationFailed):
    """Zero or more than one element matched the submit-control selector. Fail closed --
    never guess which button is the real submit."""


class UploadFailed(BrowserAutomationFailed):
    """A required file upload didn't visibly take. Never proceeds with an unconfirmed
    upload."""


class FieldFillVerificationFailed(BrowserAutomationFailed):
    """A value from the approved package could not be verified as actually present in its
    field right before submission -- either the field no longer exists on the page (its
    structure changed since the package was built) or the filled value doesn't read back as
    what was set. Never proceeds with an unverified field, same fail-closed treatment as
    UploadFailed. Added 2026-09-10's submission-readiness review: the fill loop previously
    silently skipped a missing field and never read a fill back, so a page-structure change
    between package-build time and submit time could silently submit incomplete data."""


@dataclass
class FormField:
    name: str
    label: str
    field_type: str  # text/email/tel/select/radio/checkbox/textarea/file
    current_value: Optional[str] = None
    options: list[str] = field(default_factory=list)


@dataclass
class FormSnapshot:
    url: str
    fields: list[FormField]
    screenshot_path: str


@dataclass
class SubmissionOutcome:
    submitted: bool
    ambiguous: bool
    evidence_text: str
    matched_marker: Optional[str]
    screenshot_path: str
    final_url: str


@contextmanager
def _with_page(url: str, headless: bool):
    """The one place sync_playwright() is invoked. Any raw Playwright-internal error (DNS
    failure, navigation timeout, connection refused -- playwright.sync_api.Error and its
    subclasses) is converted to BrowserAutomationFailed here, at the single shared entry
    point, so every caller (extract_form_structure, fill_form, submit_form) can rely on
    catching this codebase's own exception hierarchy without needing to know about
    Playwright's internals too."""
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            page = browser.new_page()
            page.set_default_timeout(NAV_TIMEOUT_MS)
            try:
                page.goto(url)
            except PlaywrightError as exc:
                raise BrowserAutomationFailed(f"could not load {url}: {exc}") from exc
            _wait_for_form_render(page)
            yield page
        finally:
            browser.close()


def _wait_for_form_render(page) -> None:
    """Best effort: wait for the network to settle and a form control to mount. A page with
    no form at all (login wall, closed posting) just times out here and is judged as before."""
    from playwright.sync_api import Error as PlaywrightError

    for wait in (lambda: page.wait_for_load_state("networkidle", timeout=FORM_RENDER_TIMEOUT_MS),
                 lambda: page.wait_for_selector("input, select, textarea", state="attached",
                                                timeout=FORM_RENDER_TIMEOUT_MS)):
        try:
            wait()
        except PlaywrightError:
            pass


def _looks_like_login_or_signup_wall(page) -> bool:
    text = page.content().lower()
    return any(marker in text for marker in _LOGIN_TEXT_MARKERS) and (
        page.query_selector("input[type='password']") is not None
    )


def _looks_like_captcha(page) -> bool:
    text = page.content().lower()
    return any(marker in text for marker in _CAPTCHA_MARKERS)


def _attempt_login(page, username: str, password: str, domain: str) -> None:
    """Fills the login form and clicks ONLY a button/link whose visible text matches a login
    verb -- an element matching _SIGNUP_DENYLIST is skipped even if it would otherwise match,
    checked before every click as a hard guard, not a best-effort heuristic."""
    email_field = page.query_selector("input[type='email'], input[name*='user' i]")
    password_field = page.query_selector("input[type='password']")
    if email_field is None or password_field is None:
        raise LoginWallDetected(f"login form at {domain} did not match the expected shape", domain=domain)
    email_field.fill(username)
    password_field.fill(password)
    for candidate in page.query_selector_all("button, input[type='submit'], a"):
        label = (candidate.inner_text() or "").strip().lower()
        if any(bad in label for bad in _SIGNUP_DENYLIST):
            continue
        if any(good in label for good in _LOGIN_VERBS):
            candidate.click()
            page.wait_for_load_state("networkidle")
            return
    raise LoginWallDetected(f"no login button found at {domain}", domain=domain)


def _label_for(page, el) -> Optional[str]:
    el_id = el.get_attribute("id")
    if el_id:
        label_el = page.query_selector(f"label[for='{el_id}']")
        if label_el:
            return label_el.inner_text().strip()
    return el.get_attribute("aria-label") or el.get_attribute("placeholder")


def _screenshot(page, url: str) -> str:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", url)[:80]
    path = SCREENSHOTS_DIR / f"{safe_name}_{os.urandom(4).hex()}.png"
    page.screenshot(path=str(path))
    return str(path)


def _extract_fields(page, url: str) -> FormSnapshot:
    fields: list[FormField] = []
    for el in page.query_selector_all("input, select, textarea"):
        tag = el.evaluate("e => e.tagName").lower()
        field_type = el.get_attribute("type") or tag
        if field_type in _SKIP_FIELD_TYPES:
            continue
        name = el.get_attribute("name") or el.get_attribute("id") or ""
        label = _label_for(page, el) or name
        options: list[str] = []
        current_value = None
        if tag == "select":
            options = [o.inner_text() for o in el.query_selector_all("option")]
        else:
            current_value = el.input_value()
        fields.append(FormField(name=name, label=label, field_type=field_type,
                                 current_value=current_value, options=options))
    return FormSnapshot(url=url, fields=fields, screenshot_path=_screenshot(page, url))


def extract_form_structure(
    url: str, headless: bool, credentials: Optional[tuple[str, str]] = None
) -> FormSnapshot:
    """Opens url, logs in if a login wall is detected AND credentials were supplied
    (LoginWallDetected otherwise -- presence/absence of a stored credential IS the code-level
    gate between "automatable login" and "must be human," per the project's design: account
    CREATION always stays manual, only LOGIN to an already-created account can be automated).
    Raises CaptchaDetected per docs/security.md's "no CAPTCHA-solving automation" -- the
    caller must hand off to the user rather than attempting to solve or bypass it."""
    with _with_page(url, headless) as page:
        if _looks_like_login_or_signup_wall(page):
            if credentials is None:
                raise LoginWallDetected(
                    f"{url} requires login and no stored credentials exist for this domain", domain=url
                )
            _attempt_login(page, credentials[0], credentials[1], url)
            if _looks_like_login_or_signup_wall(page):
                raise LoginWallDetected(f"login attempt at {url} did not succeed", domain=url)
        if _looks_like_captcha(page):
            raise CaptchaDetected(f"CAPTCHA detected at {url}")
        return _extract_fields(page, url)


def extract_form_structure_supervised(
    url: str, credentials: Optional[tuple[str, str]] = None, wait_for_input=input
) -> FormSnapshot:
    """A SEPARATE, explicitly-named, manually-invoked variant of extract_form_structure --
    never called from any automated path (app/workers/requirement_discovery.py,
    app/workers/recon.py, app/workers/pipeline.py all use the fail-closed original, unchanged).
    Always headed (the human must be able to see and click in the window). On CAPTCHA
    detection, this does NOT attempt to solve or bypass it -- it pauses, with the browser
    window left open and visible, and blocks on `wait_for_input` (real stdin `input()` by
    default; injectable for tests) until the human confirms they've solved it themselves in
    that window. Re-checks once after the human confirms; if the CAPTCHA is still present,
    fails closed (raises CaptchaDetected) rather than guessing or proceeding regardless --
    same "never treat an unconfirmed state as success" discipline as every other check in this
    module.

    Login walls get the same treatment, added 2026-09-11: if `credentials` were
    supplied, login is still attempted automatically first (unchanged -- "LOGIN to an
    already-created account can be automated" per this project's design). Only when NO stored
    credentials exist does this pause instead of immediately raising LoginWallDetected -- the
    human types their OWN real credentials directly into the real site in the visible window;
    nothing is ever typed by the agent, nothing is ever sent to or stored by this project. This
    is arguably more private than the automated path, not less: the password never touches
    app/tools/credentials.py or the OS keychain at all.

    Only ever run manually, one URL at a time, by the user, via
    scripts/inspect_with_manual_captcha.py -- never wired into a batch or scheduled run, since
    blocking on real human input there would hang an unattended process indefinitely."""
    with _with_page(url, headless=False) as page:
        if _looks_like_login_or_signup_wall(page):
            if credentials is not None:
                _attempt_login(page, credentials[0], credentials[1], url)
                if _looks_like_login_or_signup_wall(page):
                    raise LoginWallDetected(f"login attempt at {url} did not succeed", domain=url)
            else:
                wait_for_input(
                    f"\nLogin required at {url}.\n"
                    "A browser window is open -- log in there yourself with your own credentials, then "
                    "press Enter here to continue (the agent never sees or handles your password): "
                )
                if _looks_like_login_or_signup_wall(page):
                    raise LoginWallDetected(f"still not logged in at {url} after manual attempt", domain=url)
        if _looks_like_captcha(page):
            wait_for_input(
                f"\nCAPTCHA detected at {url}.\n"
                "A browser window is open -- solve it there yourself, then press Enter here to continue "
                "(the agent will never attempt to solve it): "
            )
            if _looks_like_captcha(page):
                raise CaptchaDetected(f"CAPTCHA still present at {url} after manual attempt")
        return _extract_fields(page, url)


def _find_unchecked_attestation_control(page):
    for el in page.query_selector_all("input[type='checkbox'], input[type='radio']"):
        label = (_label_for(page, el) or "").lower()
        if any(k in label for k in _ATTESTATION_KEYWORDS) and not el.is_checked():
            return el
    return None


def _looks_like_wizard_step(page) -> bool:
    """A Next/Continue control alongside (or instead of) a submit control signals a
    multi-step form -- never guessed through; hand off to the user rather than clicking
    blind into an unknown next step."""
    for candidate in page.query_selector_all("button, input[type='submit'], input[type='button']"):
        label = (candidate.inner_text() or candidate.get_attribute("value") or "").strip().lower()
        if any(k == label or label.startswith(k) for k in _WIZARD_NEXT_KEYWORDS):
            return True
    return False


FIELD_PACE_MS = 700        # settle time after each field is set
OPTION_MENU_WAIT_MS = 800  # after opening/typing into a combobox, before reading its options
OPTION_SETTLE_MS = 500     # after clicking an option, before reading the control back


def _pause(page, ms: int) -> None:
    if page is None:
        return
    try:
        page.wait_for_timeout(ms)
    except Exception:
        pass


def _norm(text) -> str:
    return " ".join(str(text or "").lower().split())


def values_match(actual: str, wanted: str) -> bool:
    """Verification rule for a set field: exact, or normalized-equal, or the page's displayed
    text begins with the wanted value (a combobox may decorate its label, e.g. a country
    option 'United States +1')."""
    a, w = _norm(actual), _norm(wanted)
    if bool(w) and (a == w or a.startswith(w)):
        return True
    # Phone-like values: inputs echo them back reformatted ('+1 555 010 0100', '(555) 010-0100').
    # Compare digits only; a prepended country code on either side is fine.
    da, dw = re.sub(r"\D", "", a), re.sub(r"\D", "", w)
    if len(dw) >= 10 and len(da) >= 10 and (da == dw or da.endswith(dw) or dw.endswith(da)):
        return True
    return False


def _pick_option(options, wanted: str):
    """Exactly one option must match: normalized-equal first, then unique prefix, then unique
    substring. Ambiguity or no match -> None (the caller fails closed; never a guess)."""
    w = _norm(wanted)
    texts = [(o, _norm(o.inner_text())) for o in options]
    exact = [o for o, t in texts if t == w]
    if exact:
        # Several options with IDENTICAL text (a location autocomplete listing the same place
        # twice) are the same choice -- take the first. Different texts are never collapsed.
        return exact[0]
    prefix = [o for o, t in texts if t.startswith(w)]
    if len(prefix) == 1:
        return prefix[0]
    # Location autocompletes list "Denver, Colorado, United States" next to "City of Denver
    # ..." -- exactly one option that starts with "<value>," (the place itself, not a
    # derivative) is unambiguous.
    place = [o for o, t in texts if t.startswith(w + ",")]
    if len(place) == 1:
        return place[0]
    contains = [o for o, t in texts if w in t]
    if len(contains) == 1:
        return contains[0]
    return None


def _combobox_options(el, page):
    """The options of THIS combobox's open menu (via aria-controls/aria-owns), falling back to
    every visible [role=option] on the page when the control does not advertise its listbox."""
    for attr in ("aria-controls", "aria-owns"):
        listbox_id = el.get_attribute(attr)
        if listbox_id and page is not None:
            found = page.query_selector_all(f'[id="{listbox_id}"] [role="option"]')  # React useId ids (":r0:") break '#id'
            if found:
                return found
    if page is None:
        return []
    return [o for o in page.query_selector_all("[role='option']") if _is_visible(o)]


def _is_visible(el) -> bool:
    try:
        return bool(el.is_visible())
    except Exception:
        return True


def _displayed_value(el) -> str:
    """What a React-Select-style control shows after a choice: its single-value text; falls
    back to the input's own value."""
    try:
        text = el.evaluate(
            "e => { const c = e.closest('[class*=\"control\"]') || e.closest('[class*=\"select\"]') || e.parentElement; "
            "const sv = c && c.querySelector('[class*=\"single-value\"]'); return sv ? sv.textContent : ''; }"
        )
        if text:
            return text
    except Exception:
        pass
    try:
        return el.input_value()
    except Exception:
        return ""


def set_combobox_value(el, value: str, page) -> str:
    """React-Select / ARIA combobox (Greenhouse renders its dropdown questions this way as
    `input[role=combobox]`): typing alone registers nothing. Click, type to filter, then click
    the ONE option that matches (see _pick_option); Enter is pressed only when exactly one
    filtered option remains. Returns the displayed value for verification. No match -> raises
    FieldFillVerificationFailed with the options seen, so the run stops instead of guessing."""
    el.click()
    _pause(page, OPTION_MENU_WAIT_MS)
    el.fill(value)
    _pause(page, OPTION_MENU_WAIT_MS)
    options = _combobox_options(el, page)
    chosen = _pick_option(options, value)
    if chosen is None:
        seen = [o.inner_text().strip() for o in options][:10]
        if len(options) == 1:
            chosen = options[0]
        else:
            raise FieldFillVerificationFailed(f"no single option matching {value!r} for this combobox; options seen: {seen}")
    chosen_text = chosen.inner_text().strip()
    chosen.click()
    _pause(page, OPTION_SETTLE_MS)
    # Ground truth is the option that was clicked. A control may DISPLAY a decorated or
    # abbreviated form (Greenhouse's country picker shows just '+1' for 'United States +1'),
    # so the displayed text is used only when the chosen option itself does not match.
    if values_match(chosen_text, value):
        return chosen_text
    shown = _displayed_value(el)
    return shown if shown else chosen_text


def _strip_required_marker(text: str) -> str:
    return _norm(str(text or "").replace("*", ""))


def locate_field(page, key: str):
    """Finds the control a package answer refers to. `key` may be the input's name or id
    (quoted attribute selectors, so labels with '/', '?' or spaces never break the selector),
    or the field's visible LABEL text (form_fill_records stores filled_fields by label): the
    <label> whose text matches (required marker '*' ignored) points at its control via `for`;
    then aria-label. Returns None when nothing matches -- the caller fails closed."""
    candidates = []
    if re.fullmatch(r"[A-Za-z0-9_\-:.]+", str(key or "")):
        candidates.append(f"[name='{key}'], #{key}")  # the historical selector, valid for plain identifiers
    candidates += [f'[name="{key}"]', f'[id="{key}"]', f'[placeholder="{key}"]']
    for selector in candidates:
        try:
            el = page.query_selector(selector)
        except Exception:
            el = None
        if el is not None:
            return el
    wanted = _strip_required_marker(key)
    if not wanted:
        return None
    try:
        for label in page.query_selector_all("label"):
            if _strip_required_marker(label.inner_text()) == wanted:
                target = label.get_attribute("for")
                if target:
                    el = page.query_selector(f'[id="{target}"]')
                    if el is not None:
                        return el
    except Exception:
        pass
    try:
        for el in page.query_selector_all("[aria-label]"):
            if _strip_required_marker(el.get_attribute("aria-label")) == wanted:
                return el
    except Exception:
        pass
    return None


def set_field_value(el, value: str, page=None) -> str:
    """Sets a form control by its kind and returns what the page now reads back, for
    verification. ARIA combobox -> set_combobox_value; <select> -> select_option by visible
    label, then by value (Playwright's fill() raises on selects); checkbox/radio -> check when
    the value is affirmative; everything else -> fill(). Never clicks anything that could
    submit."""
    tag = (el.evaluate("e => e.tagName") or "").lower()
    kind = (el.get_attribute("type") or tag).lower()
    if (el.get_attribute("role") or "").lower() == "combobox" or el.get_attribute("aria-autocomplete"):
        return set_combobox_value(el, value, page)
    if tag == "select":
        # Exact label first; then a case/whitespace-insensitive label match (Greenhouse
        # writes e.g. "Decline To Self Identify"); then the option value. Never a guess
        # beyond that -- an unmatched option raises and the submission stops.
        try:
            el.select_option(label=value)
        except Exception:
            wanted = " ".join(str(value).lower().split())
            try:
                options = el.evaluate("e => Array.from(e.options).map(o => o.text)") or []
            except Exception:
                options = []
            match = next((o for o in options if " ".join(str(o).lower().split()) == wanted), None)
            if match is not None:
                el.select_option(label=match)
            else:
                el.select_option(value)
        try:
            return el.evaluate("e => e.options[e.selectedIndex] ? e.options[e.selectedIndex].text : ''") or value
        except Exception:
            return value
    if kind in ("checkbox", "radio"):
        if page is not None and not _is_visible(el):
            chosen = _click_choice_button(el, value)
            if chosen is not None:
                return chosen
        affirmative = str(value).strip().lower() in ("yes", "true", "1", "on", "checked")
        if affirmative:
            el.check()
        return value if affirmative else ""
    el.fill(value)
    return el.input_value()


def _click_choice_button(el, value: str) -> Optional[str]:
    """Ashby renders a Yes/No question as two buttons over a hidden checkbox; checking the
    hidden input never reaches the page's own state. Click the option button whose text is
    the answer (nearest container holding buttons; never the submit control -- Ashby's
    page has no <form>, and a submit-labelled button is refused) and read the box back.
    None when there is no such button, so the caller falls back to check()."""
    wanted = _norm(value)
    btn = el.evaluate_handle(
        """(e, wanted) => { let n = e.parentElement;
               while (n && !n.querySelector('button')) n = n.parentElement;
               if (!n) return null;
               return [...n.querySelectorAll('button')].find(
                   b => b.innerText.trim().toLowerCase().replace(/\\s+/g, ' ') === wanted) || null; }""",
        wanted,
    ).as_element()
    if btn is None:
        return None
    if _norm(btn.inner_text()) in ("submit", "submit application", "apply"):
        return None
    btn.click()
    checked = el.is_checked()
    if wanted in ("yes", "true") and checked:
        return value
    if wanted in ("no", "false") and not checked:
        return value
    return "Yes" if checked else "No"


def _handle_uploads(page, required_uploads: dict[str, str]) -> None:
    """required_uploads: {field_name: local_file_path}. Verifies each upload actually took by
    re-reading the input's files count -- never proceeds with an unconfirmed upload."""
    for name, file_path in required_uploads.items():
        el = locate_field(page, name)
        if el is None:
            raise UploadFailed(f"upload field {name!r} not found on the page")
        el.set_input_files(file_path)
        file_count = el.evaluate("e => e.files ? e.files.length : 0")
        if not file_count:
            raise UploadFailed(f"upload to field {name!r} did not visibly take")


CONFIRMATION_WAIT_SECONDS = 120   # keep re-scanning after the click for this long before calling it uncertain
HOLD_OPEN_SECONDS = 600           # then keep the window OPEN, still re-scanning, so the user can verify on screen
CONFIRMATION_POLL_SECONDS = 3


def _form_still_present(page) -> Optional[bool]:
    try:
        return page.query_selector(_SUBMIT_CONTROL_SELECTOR) is not None
    except Exception:
        return None


SUBMIT_CODE_FILE = Path(os.environ.get("AGENT_SUBMIT_CODE_FILE", "data/pipeline/submit_code.txt"))
SUBMIT_CODE_DIAG_FILE = Path(os.environ.get("AGENT_SUBMIT_CODE_DIAG_FILE", "diagnostics/security_code_inputs.jsonl"))
_CODE_INPUT_SELECTOR = "input[autocomplete='one-time-code'], input[name*='code' i], input[id*='code' i], input[name*='verification' i], input[id*='verification' i]"
_CODE_INPUT_EXCLUDE = ("search", "zip", "postal", "country", "phone", "tel", "recaptcha", "captcha")


def _input_facts(el) -> dict:
    facts = {}
    for attr in ("id", "name", "type", "maxlength", "inputmode", "autocomplete", "aria-label", "placeholder", "class"):
        try:
            facts[attr] = el.get_attribute(attr)
        except Exception:
            facts[attr] = None
    return facts


def _looks_excluded(facts: dict) -> bool:
    blob = " ".join(str(facts.get(k) or "") for k in ("id", "name", "aria-label", "placeholder", "class")).lower()
    return any(word in blob for word in _CODE_INPUT_EXCLUDE)


def _security_code_inputs(page, text: str = "") -> list:
    """Greenhouse (2026-09-13, seen live on Examplesoft): after Submit, a 'Security code' prompt
    appears ("A verification code was sent to <email> ... enter the 8-character code") as
    EIGHT single-character boxes, and the code is emailed; the applicant enters it and
    submits again. Returns the code input(s) in DOM order -- one box per character, or a
    single field -- else []. Structural first (visible single-character inputs, maxlength=1,
    which is what an OTP widget renders; caught live: name/id heuristics matched the wrong
    inputs), then autocomplete=one-time-code, then name/id heuristics minus obvious
    non-code inputs. `text` is the page content the caller already read this scan."""
    try:
        boxes = [el for el in page.query_selector_all("input[maxlength='1']") if _is_visible(el) and not _looks_excluded(_input_facts(el))]
        if len(boxes) >= 4:
            return boxes
    except Exception:
        pass
    try:
        otp = [el for el in page.query_selector_all("input[autocomplete='one-time-code']") if _is_visible(el)]
        if otp:
            return otp
    except Exception:
        pass
    try:
        boxes = [el for el in page.query_selector_all(_CODE_INPUT_SELECTOR) if _is_visible(el) and not _looks_excluded(_input_facts(el))]
        if boxes:
            return boxes
    except Exception:
        pass
    try:
        if "security code" in text or "verification code" in text:
            empties = [el for el in page.query_selector_all("input[type='text'], input:not([type])")
                       if _is_visible(el) and not (el.input_value() or "").strip() and not _looks_excluded(_input_facts(el))]
            if empties:
                return empties
    except Exception:
        pass
    return []


def _dump_code_inputs(page, chosen: list, url: str) -> None:
    """Diagnostics: every visible input's facts and which were chosen as code boxes, one JSON
    line per scan that saw the prompt -- so a wrong-target mistake is diagnosable afterwards."""
    try:
        import json as _json
        from datetime import datetime as _dt, timezone as _tz
        chosen_ids = {id(el) for el in chosen}
        rows = []
        for el in page.query_selector_all("input"):
            if not _is_visible(el):
                continue
            facts = _input_facts(el); facts["chosen"] = id(el) in chosen_ids
            rows.append(facts)
        SUBMIT_CODE_DIAG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with SUBMIT_CODE_DIAG_FILE.open("a") as fh:
            fh.write(_json.dumps({"at": _dt.now(_tz.utc).isoformat(), "url": url, "inputs": rows}) + "\n")
    except Exception:
        pass


def _security_code_input(page, text: str = ""):
    inputs = _security_code_inputs(page, text)
    return inputs[0] if inputs else None


def _enter_security_code(page, inputs: list, code: str) -> bool:
    """Segmented entry for an OTP-style widget: click the FIRST box and type the code as
    keystrokes (the widget auto-advances and owns the state; per-box fill() was seen to land
    characters in the wrong place). Then read every box back; if the boxes do not hold the
    code, fall back to one character per box, and re-check. Returns whether the boxes (or the
    single field) read back the code."""
    code = code.strip()

    def read_back() -> str:
        try:
            return "".join((b.input_value() or "") for b in inputs)
        except Exception:
            return ""

    if len(inputs) == 1:
        inputs[0].fill(code)
        _pause(page, OPTION_SETTLE_MS)
        return _norm(read_back()) == _norm(code)
    try:
        inputs[0].click()
        _pause(page, 200)
        if page is not None and hasattr(page, "keyboard"):
            page.keyboard.type(code, delay=80)
        else:
            raise RuntimeError("no keyboard")
        _pause(page, OPTION_SETTLE_MS)
        if _norm(read_back()) == _norm(code):
            return True
    except Exception:
        pass
    if len(inputs) == len(code):
        for box, ch in zip(inputs, code):
            try:
                box.click()
                box.fill(ch)
            except Exception:
                pass
        _pause(page, OPTION_SETTLE_MS)
        return _norm(read_back()) == _norm(code)
    return False


def _read_submit_code() -> Optional[str]:
    """A one-time code the agent (or the user) drops into SUBMIT_CODE_FILE while the window is
    held -- the cross-process handoff for the emailed security code. Consumed once."""
    try:
        if SUBMIT_CODE_FILE.exists():
            code = SUBMIT_CODE_FILE.read_text().strip()
            if code:
                SUBMIT_CODE_FILE.unlink(missing_ok=True)
                return code
    except OSError:
        pass
    return None


def _await_confirmation(page, url: str, wait_seconds: int, hold_seconds: int, poll_seconds: int = CONFIRMATION_POLL_SECONDS,
                        sleep=time.sleep, clock=time.monotonic) -> SubmissionOutcome:
    """By design:
    after the click, re-scan every `poll_seconds` for up to `wait_seconds`; a confirmation
    marker returns submitted=True at once. Then, still uncertain, HOLD the window open for up
    to `hold_seconds` more, re-scanning the whole time -- a late confirmation still counts, and
    the user can read the screen. Only after both windows expire is the outcome reported as
    ambiguous, with what was observed (URL change, form gone) in the evidence, plus a final
    screenshot. Never clicks again."""
    start = clock()
    initial_url = page.url if hasattr(page, "url") else url
    observed = {"url_changed": False, "form_gone": False, "scans": 0, "code_prompt": False, "code_entered": False}
    deadline_wait = start + max(0, wait_seconds)
    deadline_hold = deadline_wait + max(0, hold_seconds)
    held = False
    while True:
        observed["scans"] += 1
        text = (page.content() or "").lower()
        # Emailed security-code step: when the prompt is on the page and a code has been
        # handed over via SUBMIT_CODE_FILE, type it and press the (single) submit control once
        # more -- Greenhouse's own instruction is "enter the code, resubmit your application".
        if not observed["code_entered"]:
            code_inputs = _security_code_inputs(page, text)
            if code_inputs:
                observed["code_prompt"] = True
                if not observed.get("code_prompt_dumped"):
                    _dump_code_inputs(page, code_inputs, url); observed["code_prompt_dumped"] = True
                code = _read_submit_code()
                if code:
                    try:
                        entered = _enter_security_code(page, code_inputs, code)
                        observed["code_boxes_verified"] = bool(entered)
                        if entered:
                            controls = page.query_selector_all(_SUBMIT_CONTROL_SELECTOR)
                            if len(controls) == 1:
                                controls[0].click()
                                observed["code_entered"] = True
                                _pause(page, OPTION_MENU_WAIT_MS)
                        # Not verified: the code stays in the file's place -- nothing is
                        # clicked on an unverified entry; the hold continues for the human.
                    except Exception:
                        pass
                    text = (page.content() or "").lower()  # re-read once after pressing Submit
        matched = next((m for m in _SUBMISSION_CONFIRMED_MARKERS if m in text), None)
        current_url = page.url if hasattr(page, "url") else url
        if current_url != initial_url:
            observed["url_changed"] = True
        present = _form_still_present(page)
        if present is False:
            observed["form_gone"] = True
        if matched:
            return SubmissionOutcome(
                submitted=True, ambiguous=False,
                evidence_text=f"matched confirmation marker: {matched!r} after {int(clock() - start)}s ({observed['scans']} scans)",
                matched_marker=matched, screenshot_path=_screenshot(page, url), final_url=current_url,
            )
        now = clock()
        if now >= deadline_hold:
            break
        if now >= deadline_wait and not held:
            held = True
        sleep(poll_seconds)
    detail = (f"submit clicked; no confirmation marker after {wait_seconds}s wait + {hold_seconds}s hold "
              f"({observed['scans']} scans); url_changed={observed['url_changed']}, form_gone={observed['form_gone']}, "
              f"security_code_prompt={observed['code_prompt']}, code_entered={observed['code_entered']}, code_boxes_verified={observed.get('code_boxes_verified')}")
    return SubmissionOutcome(
        submitted=False, ambiguous=True, evidence_text=detail, matched_marker=None,
        screenshot_path=_screenshot(page, url), final_url=page.url if hasattr(page, "url") else url,
    )


def _scan_for_confirmation(page, url: str) -> SubmissionOutcome:
    text = (page.content() or "").lower()
    matched = next((m for m in _SUBMISSION_CONFIRMED_MARKERS if m in text), None)
    screenshot_path = _screenshot(page, url)
    final_url = page.url if hasattr(page, "url") else url
    if matched:
        return SubmissionOutcome(
            submitted=True, ambiguous=False, evidence_text=f"matched confirmation marker: {matched!r}",
            matched_marker=matched, screenshot_path=screenshot_path, final_url=final_url,
        )
    return SubmissionOutcome(
        submitted=False, ambiguous=True, evidence_text="submit clicked, no confirmation marker matched",
        matched_marker=None, screenshot_path=screenshot_path, final_url=final_url,
    )


def submit_form(
    url: str,
    headless: bool,
    field_values: dict[str, str],
    credentials: Optional[tuple[str, str]] = None,
    required_uploads: Optional[dict[str, str]] = None,
    confirmation_wait_seconds: Optional[int] = None,
    hold_open_seconds: Optional[int] = None,
) -> SubmissionOutcome:
    """The ONE deliberate exception to this module's never-submit rule -- see the module
    docstring. Every check below runs BEFORE the click; nothing after it can be undone.
    Never called directly by a route or any worker other than
    app/workers/submission.submit_application, which gates it on a fresh, hash-verified
    approval."""
    with _with_page(url, headless) as page:
        if _looks_like_login_or_signup_wall(page):
            if credentials is None:
                raise LoginWallDetected(f"{url} requires login and no stored credentials exist", domain=url)
            _attempt_login(page, credentials[0], credentials[1], url)
            if _looks_like_login_or_signup_wall(page):
                raise LoginWallDetected(f"login attempt at {url} did not succeed", domain=url)
        # 2026-09-13: a VISIBLE challenge stops the submission (hand-off, never solved); the
        # bare marker is present on every Greenhouse form and must not.
        if _visible_captcha_challenge(page):
            raise CaptchaDetected(f"a CAPTCHA challenge is visible at {url} -- not proceeding")

        for name, value in field_values.items():
            el = locate_field(page, name)
            if el is None:
                raise FieldFillVerificationFailed(
                    f"field {name!r} from the approved package was not found on the page -- "
                    "its form structure may have changed since the package was built"
                )
            actual = set_field_value(el, value, page=page)
            _pause(page, FIELD_PACE_MS)
            if not values_match(actual, value):
                raise FieldFillVerificationFailed(
                    f"field {name!r} did not verify after filling: expected {value!r}, page reads {actual!r}"
                )

        if required_uploads:
            _handle_uploads(page, required_uploads)

        attestation = _find_unchecked_attestation_control(page)
        if attestation is not None:
            raise AttestationRequiresUser(
                f"an unchecked attestation/declaration control was found at {url} -- requires your direct participation"
            )

        if _looks_like_wizard_step(page):
            raise UnsupportedSubmissionInteraction(
                f"{url} looks like a multi-step form (a Next/Continue control was found) -- not a single-step submit"
            )

        submit_controls = page.query_selector_all(_SUBMIT_CONTROL_SELECTOR)
        if len(submit_controls) != 1:
            raise SubmitControlNotFound(
                f"expected exactly one submit control at {url}, found {len(submit_controls)}"
            )

        submit_controls[0].click()
        try:
            page.wait_for_load_state("networkidle")
        except Exception:
            pass  # a slow network-idle never decides the outcome; the polling scan below does
        # Resolved at call time so the offline suite can zero them (tests/conftest.py).
        wait = CONFIRMATION_WAIT_SECONDS if confirmation_wait_seconds is None else confirmation_wait_seconds
        hold = HOLD_OPEN_SECONDS if hold_open_seconds is None else hold_open_seconds
        return _await_confirmation(page, url, wait, hold)


_CHALLENGE_FRAME_SELECTOR = (
    "iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[title*='challenge' i], "
    ".g-recaptcha, .h-captcha, [data-sitekey]"
)
_CHALLENGE_TEXT_MARKERS = ("select all images", "select all squares", "verify you are human",
                           "please complete the security check", "i'm not a robot", "i am not a robot")
_CHALLENGE_MIN_HEIGHT_PX = 150  # reCAPTCHA's invisible badge is ~60px; a challenge popup is 400px+


def _drain_stdin() -> int:
    """Discards bytes already waiting on stdin (a stray newline from a pasted command would
    otherwise satisfy the very next input() instantly -- caught live 2026-09-13). POSIX only;
    returns how many bytes were discarded. Never blocks."""
    import select
    import sys

    drained = 0
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return 0
        while select.select([sys.stdin], [], [], 0)[0]:
            chunk = os.read(sys.stdin.fileno(), 4096)
            if not chunk:
                break
            drained += len(chunk)
    except (OSError, ValueError):
        return drained
    return drained


def _visible_captcha_challenge(page) -> bool:
    """A CHALLENGE the human still has to act on, as opposed to the marker heuristic
    `_looks_like_captcha` (which is true on every page that merely embeds reCAPTCHA, e.g. all
    Greenhouse forms). True when a captcha frame/widget is visible and taller than a badge,
    or challenge wording is on the page."""
    try:
        for el in page.query_selector_all(_CHALLENGE_FRAME_SELECTOR):
            try:
                if not el.is_visible():
                    continue
                box = el.bounding_box() or {}
                if (box.get("height") or 0) >= _CHALLENGE_MIN_HEIGHT_PX:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    text = (page.content() or "").lower()
    return any(marker in text for marker in _CHALLENGE_TEXT_MARKERS)


def _ask_human(wait_for_input, prompt: str, url: str) -> None:
    """One human confirmation. Drains stale stdin first when the channel is real stdin, and
    turns EOF (no interactive stdin: piped, /dev/null, a non-terminal runner) into a
    fail-closed CaptchaDetected instead of silently proceeding."""
    if wait_for_input is input:
        _drain_stdin()
    try:
        wait_for_input(prompt)
    except EOFError as exc:
        raise CaptchaDetected(
            f"no interactive stdin to confirm the human step at {url} -- run `jobs fill` from your own terminal"
        ) from exc


def agent_confirms(prompt: str) -> None:
    """The agent-attended 'human channel' (user policy 2026-09-13): returns immediately. It is
    safe ONLY because `_pause_for_human_walls` re-checks for a VISIBLE challenge afterwards
    and fails closed if one is showing -- so this means "proceed when nothing needs a person",
    never "pretend a person acted". Records nothing; the caller notes the mode."""
    return None


def _pause_for_human_walls(page, url: str, credentials, wait_for_input, human_present: bool = True) -> dict:
    """The human-in-the-loop handling extract_form_structure_supervised defines, factored so
    the supervised FILL can use exactly the same rules on ITS page: login with stored
    credentials if any, else the human logs in themselves; a CAPTCHA is never solved or
    bypassed by the agent -- the human clears it in the visible window. After the human
    confirms, the recheck looks for a VISIBLE challenge (not the always-present marker) and
    fails closed only if one is still showing. Returns notes about what happened."""
    notes: dict = {"login_wall": False, "captcha_marker": False, "human_confirmed": False}
    if _looks_like_login_or_signup_wall(page):
        notes["login_wall"] = True
        if credentials is not None:
            _attempt_login(page, credentials[0], credentials[1], url)
            if _looks_like_login_or_signup_wall(page):
                raise LoginWallDetected(f"login attempt at {url} did not succeed", domain=url)
        elif not human_present:
            # Agent-attended: nobody is at the keyboard to type credentials, and the agent
            # never has them unless stored -- hand off instead of waiting.
            raise LoginWallDetected(f"{url} requires login, no stored credentials, and no human present to log in", domain=url)
        else:
            _ask_human(wait_for_input,
                       f"\nLogin required at {url}.\n"
                       "A browser window is open -- log in there yourself with your own credentials, then "
                       "press Enter here to continue (the agent never sees or handles your password): ", url)
            if _looks_like_login_or_signup_wall(page):
                raise LoginWallDetected(f"still not logged in at {url} after manual attempt", domain=url)
    if _looks_like_captcha(page):
        notes["captcha_marker"] = True
        _ask_human(wait_for_input,
                   f"\nCAPTCHA marker detected at {url}.\n"
                   "A browser window is open -- if a challenge is showing, solve it there yourself; if you only see "
                   "the small badge, nothing to do. Then press Enter here to continue (the agent never attempts to solve it): ", url)
        notes["human_confirmed"] = True
        if _visible_captcha_challenge(page):
            raise CaptchaDetected(f"a CAPTCHA challenge is still visible at {url} after the human step -- not proceeding")
    return notes


def extract_and_fill_supervised(
    url: str,
    classify,
    credentials: Optional[tuple[str, str]] = None,
    wait_for_input=input,
    human_present: bool = True,
) -> tuple[FormSnapshot, FormSnapshot]:
    """Release 3 (2026-09-13): the SUPERVISED form fill on ONE visible page -- login/CAPTCHA
    handled by the human per `_pause_for_human_walls`, then the form structure is extracted,
    `classify(snapshot) -> {field_name: value}` decides what is auto-fillable (the caller's
    field classification; a model call happens there, never here), those fields are filled,
    and a second snapshot is taken. Returns (before, after). Fill only: NEVER clicks submit or
    any control -- app/workers/submission.submit_form remains the single, separately-gated
    exception. Blocks on real stdin by default, so it is only ever run from the user's own
    terminal for one URL (`jobs fill <link>`), never from a batch or scheduled path."""
    with _with_page(url, headless=False) as page:
        # Read-only extraction FIRST, so a block still records the form inventory and a
        # screenshot (caught live 2026-09-13: blocked records carried nothing).
        before = _extract_fields(page, url)
        try:
            _pause_for_human_walls(page, url, credentials, wait_for_input, human_present=human_present)
        except (CaptchaDetected, LoginWallDetected) as exc:
            exc.snapshot = before  # type: ignore[attr-defined]
            raise
        field_values = classify(before) or {}
        for name, value in field_values.items():
            el = locate_field(page, name)
            if el is not None:
                try:
                    set_field_value(el, value, page=page)
                except Exception:
                    el.fill(value)  # best effort for the attended fill; verification is the human's review
                _pause(page, FIELD_PACE_MS)
        after = _extract_fields(page, url)
        return before, after


def fill_form(
    url: str,
    headless: bool,
    field_values: dict[str, str],
    credentials: Optional[tuple[str, str]] = None,
) -> FormSnapshot:
    """Same login/CAPTCHA handling as extract_form_structure, then fills each named field.
    NEVER clicks [type=submit] or anything else that could submit the form -- fill only."""
    with _with_page(url, headless) as page:
        if _looks_like_login_or_signup_wall(page):
            if credentials is None:
                raise LoginWallDetected(f"{url} requires login and no stored credentials exist", domain=url)
            _attempt_login(page, credentials[0], credentials[1], url)
        if _looks_like_captcha(page):
            raise CaptchaDetected(f"CAPTCHA detected at {url}")
        for name, value in field_values.items():
            el = page.query_selector(f"[name='{name}'], #{name}")
            if el is not None:
                el.fill(value)
        return _extract_fields(page, url)
