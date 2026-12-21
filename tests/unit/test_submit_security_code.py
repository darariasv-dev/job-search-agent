"""Greenhouse's emailed security-code step (seen live 2026-09-13): while the post-submit window
is held open, a code handed over via SUBMIT_CODE_FILE is typed into the code field and Submit
is pressed once more; a confirmation then counts. Without a code, the hold just reports that
the prompt was seen. Fake page + fake clock; no browser."""
from app.tools import browser_automation as ba


class Ctl:
    def __init__(self): self.clicks = 0
    def click(self): self.clicks += 1


class CodeInput:
    def __init__(self, maxlength="1"): self.value, self.maxlength, self.focused = "", maxlength, False
    def is_visible(self): return True
    def input_value(self): return self.value
    def fill(self, v): self.value = v
    def click(self): self.focused = True
    def get_attribute(self, n): return {"maxlength": self.maxlength, "id": "security-code-box"}.get(n)


class Keyboard:
    """Types into the focused box, auto-advancing like an OTP widget."""
    def __init__(self, boxes): self.boxes = boxes
    def type(self, text, delay=0):
        idx = next((i for i, b in enumerate(self.boxes) if b.focused), 0)
        for ch in text:
            if idx < len(self.boxes):
                self.boxes[idx].value = ch; idx += 1


class Page:
    """Shows the security-code prompt until the code is entered and Submit pressed; then the
    confirmation page."""
    def __init__(self):
        self.code = CodeInput(); self.submit = Ctl(); self.screenshots = []
        self.url = "https://job-boards.greenhouse.io/x/jobs/1"; self.confirmed = False
    def content(self):
        if self.confirmed:
            return "<div>Thank you for applying to Examplesoft</div>"
        return "<form>Enter the security code we emailed you <input id='security_code'></form>"
    def query_selector_all(self, sel):
        if sel.startswith("input[maxlength"): return getattr(self, "boxes", [])
        if sel.startswith("input[autocomplete"): return [self.code] if not getattr(self, "boxes", None) else []
        if sel == ba._SUBMIT_CONTROL_SELECTOR: return [self.submit]
        if sel == "input": return getattr(self, "boxes", None) or [self.code]
        return []
    def query_selector(self, sel):
        return self.submit if sel == ba._SUBMIT_CONTROL_SELECTOR else None
    def screenshot(self, path): self.screenshots.append(path)
    def wait_for_timeout(self, ms): pass


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t
    def sleep(self, s): self.t += s


def test_code_from_the_handoff_file_is_typed_and_submit_pressed_once_more(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    code_file = tmp_path / "submit_code.txt"
    monkeypatch.setattr(ba, "SUBMIT_CODE_FILE", code_file)
    page = Page(); clock = Clock()
    original_click = page.submit.click
    def click_then_confirm():
        original_click(); page.confirmed = True
    page.submit.click = click_then_confirm
    # First scans: prompt visible, no code yet. Then the code is handed over.
    def sleep_and_drop_code(s):
        clock.sleep(s)
        if clock.t >= 6 and not code_file.exists() and page.submit.clicks == 0:
            code_file.write_text("ab12cd34\n")
    out = ba._await_confirmation(page, page.url, wait_seconds=60, hold_seconds=600, poll_seconds=3, sleep=sleep_and_drop_code, clock=clock)
    assert out.submitted is True and page.code.value == "ab12cd34" and page.submit.clicks == 1
    assert not code_file.exists()  # consumed once


def test_eight_box_code_is_spread_one_character_per_box(tmp_path, monkeypatch):
    """The live Greenhouse prompt: 'enter the 8-character code' as eight single-character inputs."""
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    code_file = tmp_path / "submit_code.txt"; code_file.write_text("ab12cd34\n")
    monkeypatch.setattr(ba, "SUBMIT_CODE_FILE", code_file)
    boxes = [CodeInput() for _ in range(8)]
    page = Page(); page.boxes = boxes; page.keyboard = Keyboard(boxes)
    original_click = page.submit.click
    def click_then_confirm():
        original_click(); page.confirmed = True
    page.submit.click = click_then_confirm
    clock = Clock()
    out = ba._await_confirmation(page, page.url, wait_seconds=30, hold_seconds=60, poll_seconds=3, sleep=clock.sleep, clock=clock)
    assert out.submitted is True and [b.value for b in boxes] == list("ab12cd34") and page.submit.clicks == 1
    assert boxes[0].focused  # entered by keystrokes into the first box, not per-box fill


def test_without_a_code_the_hold_reports_the_prompt_and_never_clicks(tmp_path, monkeypatch):
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    monkeypatch.setattr(ba, "SUBMIT_CODE_FILE", tmp_path / "absent.txt")
    page = Page(); clock = Clock()
    out = ba._await_confirmation(page, page.url, wait_seconds=6, hold_seconds=6, poll_seconds=3, sleep=clock.sleep, clock=clock)
    assert out.submitted is False and "security_code_prompt=True" in out.evidence_text and "code_entered=False" in out.evidence_text
    assert page.submit.clicks == 0


def test_unverified_code_entry_never_presses_submit(tmp_path, monkeypatch):
    """If the boxes do not read the code back (wrong targets), nothing is clicked and the hold
    continues for the human -- caught live 2026-09-13 ('you put it in the wrong place')."""
    monkeypatch.setattr(ba, "SCREENSHOTS_DIR", tmp_path)
    monkeypatch.setattr(ba, "SUBMIT_CODE_DIAG_FILE", tmp_path / "diag.jsonl")
    code_file = tmp_path / "submit_code.txt"; code_file.write_text("ef56gh78\n")
    monkeypatch.setattr(ba, "SUBMIT_CODE_FILE", code_file)
    class DeadBox(CodeInput):
        def fill(self, v): pass  # swallows input: nothing ever reads back
    boxes = [DeadBox() for _ in range(8)]
    page = Page(); page.boxes = boxes
    class DeadKeyboard:
        def type(self, text, delay=0): pass
    page.keyboard = DeadKeyboard()
    clock = Clock()
    out = ba._await_confirmation(page, page.url, wait_seconds=6, hold_seconds=6, poll_seconds=3, sleep=clock.sleep, clock=clock)
    assert out.submitted is False and page.submit.clicks == 0
    assert "code_boxes_verified=False" in out.evidence_text
    assert (tmp_path / "diag.jsonl").exists()  # the prompt's inputs were dumped for diagnosis


def test_structural_box_selection_ignores_search_and_phone_inputs():
    boxes = [CodeInput() for _ in range(8)]
    decoys = [CodeInput(maxlength=None), CodeInput(maxlength=None)]
    decoys[0].get_attribute = lambda n: {"id": "iti-0__search-input", "maxlength": None}.get(n)
    decoys[1].get_attribute = lambda n: {"name": "postal_code", "maxlength": None}.get(n)
    class P:
        def query_selector_all(self, sel):
            if sel.startswith("input[maxlength"): return boxes
            if sel.startswith("input[autocomplete"): return []
            if "code" in sel: return decoys + boxes
            return []
    assert ba._security_code_inputs(P(), "") == boxes
