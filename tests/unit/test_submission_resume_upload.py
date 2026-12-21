"""Release 3 submit readiness (2026-09-13): the approved package's resume FILE is attached at
submit (sha-verified, else fail before any click); selects are set via select_option; the
user's own answers to unresolved fields bind into the package. Offline; browser patched."""
import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest

from app.db.connection import init_db
from app.tasks.models import new_id, now_iso
from app.tools import browser_automation as ba
from app.workers import applications, form_filler, submission


def _docx(tmp_path):
    p = tmp_path / "r.docx"
    p.write_bytes(b"PK\x03\x04 fake docx bytes")
    return p, hashlib.sha256(p.read_bytes()).hexdigest()


def _app_with_fill(conn, tmp_path, header=True, upload_field="resume"):
    listing_id = new_id()
    conn.execute("INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, raw_json, source_confidence) VALUES (?, 'Acme', 'SE', 'https://job-boards.greenhouse.io/acme/jobs/1', ?, ?, '{}', 'verified_ats')",
                 (listing_id, new_id(), now_iso()))
    path, sha = _docx(tmp_path)
    content = (f"Rendered from {path} (sha256 {sha})\nassessment x\n\nOwned delivery." if header else "resume text")
    rv_id = new_id()
    conn.execute("INSERT INTO resume_versions (id, listing_id, version_label, content, created_at) VALUES (?, ?, 'v1', ?, ?)", (rv_id, listing_id, content, now_iso()))
    app = applications.create_prepared_application(conn, listing_id, "v1")
    unresolved = [{"field_name": upload_field, "field_label": "Attach", "reason_category": "needs_user_only", "question": "file"},
                  {"field_name": "question_1", "field_label": "Are you legally authorized to work in the country where this job is located?*", "reason_category": "needs_user_only", "question": "attestation"}]
    conn.execute("INSERT INTO form_fill_records (id, application_id, listing_id, platform_domain, listing_source_confidence, mode, status, filled_fields, unresolved_fields, created_at) VALUES (?, ?, ?, 'd', 'verified_ats', 'supervised', 'approved', ?, ?, ?)",
                 (new_id(), app["id"], listing_id, json.dumps({"First Name*": "Ada"}), json.dumps(unresolved), now_iso()))
    conn.commit()
    return app, listing_id, path, sha, rv_id


def test_resume_uploads_bound_from_header_and_upload_field(tmp_path):
    conn = init_db(tmp_path / "a.db")
    app, _, path, sha, rv_id = _app_with_fill(conn, tmp_path)
    current = {"resume_version_id": rv_id}
    assert submission.resume_uploads_for_package(conn, current, app["id"]) == {"resume": str(path)}


def test_text_only_resume_or_no_upload_field_gives_no_uploads(tmp_path):
    conn = init_db(tmp_path / "a.db")
    app, _, _, _, rv_id = _app_with_fill(conn, tmp_path, header=False)
    assert submission.resume_uploads_for_package(conn, {"resume_version_id": rv_id}, app["id"]) == {}
    conn2 = init_db(tmp_path / "b.db")
    app2, _, _, _, rv2 = _app_with_fill(conn2, tmp_path, upload_field="not_an_upload")
    assert submission.resume_uploads_for_package(conn2, {"resume_version_id": rv2}, app2["id"]) == {}


def test_changed_or_missing_resume_file_raises(tmp_path):
    conn = init_db(tmp_path / "a.db")
    app, _, path, _, rv_id = _app_with_fill(conn, tmp_path)
    path.write_bytes(b"PK edited")
    with pytest.raises(submission.ResumeFileMismatch, match="changed"):
        submission.resume_uploads_for_package(conn, {"resume_version_id": rv_id}, app["id"])
    path.unlink()
    with pytest.raises(submission.ResumeFileMismatch, match="missing"):
        submission.resume_uploads_for_package(conn, {"resume_version_id": rv_id}, app["id"])


def test_submit_passes_required_uploads_and_fails_closed_on_mismatch(tmp_path, monkeypatch):
    from app.workers import verification
    conn = init_db(tmp_path / "a.db")
    app, _, path, _, _ = _app_with_fill(conn, tmp_path)
    package_id = submission.build_and_present_package(conn, app["id"])
    applications.approve(conn, app["id"], package_id)
    active = verification.VerificationResult(verification.STATUS_VERIFIED_ACTIVE, "ok", now_iso())
    outcome = ba.SubmissionOutcome(submitted=True, ambiguous=False, evidence_text="thank you for applying", matched_marker="thank you for applying",
                                   screenshot_path="", final_url="https://job-boards.greenhouse.io/acme/jobs/1/confirmation")
    with patch("app.workers.submission.recon.corpus_size", return_value=100), \
         patch("app.workers.submission.verification.verify_listing", return_value=active), \
         patch("app.workers.submission.browser_automation.submit_form", return_value=outcome) as mock_submit:
        result = submission.submit_application(conn, app["id"])
    assert result["status"] == "submitted_confirmed"
    assert mock_submit.call_args.kwargs["required_uploads"] == {"resume": str(path)}

    # Second application whose file changed after approval: refused before any click.
    conn2 = init_db(tmp_path / "b.db")
    app2, _, path2, _, _ = _app_with_fill(conn2, tmp_path)
    pid2 = submission.build_and_present_package(conn2, app2["id"])
    applications.approve(conn2, app2["id"], pid2)
    path2.write_bytes(b"PK tampered")
    with patch("app.workers.submission.recon.corpus_size", return_value=100), \
         patch("app.workers.submission.verification.verify_listing", return_value=active), \
         patch("app.workers.submission.browser_automation.submit_form") as mock_submit2:
        result2 = submission.submit_application(conn2, app2["id"])
    assert result2["status"] == "submission_failed" and result2["reason"] == "resume_file_mismatch"
    mock_submit2.assert_not_called()


class _El:
    def __init__(self, tag="input", type_=None, options=(), value=""):
        self.tag, self.type_, self.options, self.value, self.checked = tag, type_, list(options), value, False
        self.selected = None
    def evaluate(self, script):
        if "tagName" in script: return self.tag.upper()
        if "selectedIndex" in script: return self.selected or ""
        return ""
    def get_attribute(self, n): return self.type_ if n == "type" else None
    def select_option(self, value=None, label=None):
        target = label or value
        if target not in self.options: raise ValueError("no such option")
        self.selected = target
    def check(self): self.checked = True
    def fill(self, v): self.value = v
    def input_value(self): return self.value


def test_set_field_value_handles_select_checkbox_and_text():
    sel = _El(tag="select", options=["Yes", "No"])
    assert ba.set_field_value(sel, "Yes") == "Yes" and sel.selected == "Yes"
    with pytest.raises(ValueError):
        ba.set_field_value(_El(tag="select", options=["Yes", "No"]), "Maybe")
    box = _El(type_="checkbox")
    assert ba.set_field_value(box, "yes") == "yes" and box.checked is True
    box2 = _El(type_="checkbox")
    assert ba.set_field_value(box2, "no") == "" and box2.checked is False
    txt = _El(type_="text")
    assert ba.set_field_value(txt, "Ada") == "Ada"


class _Opt:
    def __init__(self, text): self.text, self.clicked = text, False
    def inner_text(self): return self.text
    def click(self): self.clicked = True
    def is_visible(self): return True


class _Combo:
    def __init__(self, options, listbox="react-select-q-listbox"):
        self.options, self.listbox, self.typed, self.shown = [_Opt(o) for o in options], listbox, "", ""
    def get_attribute(self, n): return {"role": "combobox", "aria-controls": self.listbox, "type": "text"}.get(n)
    def evaluate(self, script):
        if "tagName" in script: return "INPUT"
        if "single-value" in script: return self.shown
        return ""
    def click(self): pass
    def fill(self, v): self.typed = v
    def input_value(self): return self.typed


class _Page:
    def __init__(self, combo): self.combo = combo
    def query_selector_all(self, sel):
        if sel.startswith(f'[id="{self.combo.listbox}"]'):
            w = ba._norm(self.combo.typed)
            return [o for o in self.combo.options if w in ba._norm(o.text)] or self.combo.options
        return []
    def wait_for_timeout(self, ms): pass


def test_combobox_picks_the_single_matching_option_and_verifies_display():
    combo = _Combo(["Yes", "No"])
    page = _Page(combo)
    def click_and_show(o=combo.options[0]):
        combo.shown = o.text
    combo.options[0].click = click_and_show
    assert ba.set_field_value(combo, "Yes", page=page) == "Yes"
    country = _Combo(["United States +1", "United Kingdom +44", "Uruguay +598"], "react-select-country-listbox")
    cpage = _Page(country)
    country.options[0].click = lambda: setattr(country, "shown", "United States +1")
    shown = ba.set_field_value(country, "United States", page=cpage)
    assert shown == "United States +1" and ba.values_match(shown, "United States")


def test_location_autocomplete_prefers_the_place_itself_over_derivatives():
    combo = _Combo(["Denver, Colorado, United States", "City of Denver Heights, Colorado, United States", "Denver Ridge, Colorado, United States"], "react-select-city-listbox")
    page = _Page(combo)
    combo.options[0].click = lambda: setattr(combo, "shown", "Denver, Colorado, United States")
    shown = ba.set_field_value(combo, "Denver", page=page)
    assert shown == "Denver, Colorado, United States" and ba.values_match(shown, "Denver")


def test_values_match_tolerates_phone_reformatting_only_for_phone_like_values():
    assert ba.values_match("+1 555 010 0100", "+15550100100")
    assert ba.values_match("(555) 010-0100", "+15550100100")
    assert ba.values_match("+15550100100", "5550100100")
    assert not ba.values_match("+1 555 010 0101", "+15550100100")
    assert not ba.values_match("Denver", "Denver, Colorado, United States")  # not a phone; prefix rule is one-directional
    assert ba.values_match("Denver, Colorado, United States", "Denver")


def test_duplicate_identical_options_are_one_choice():
    combo = _Combo(["Denver, Colorado, United States", "North Denver, Colorado, United States", "Denver, Colorado, United States"], "react-select-city-listbox")
    page = _Page(combo)
    combo.options[0].click = lambda: setattr(combo, "shown", "Denver, Colorado, United States")
    assert ba.set_field_value(combo, "Denver, Colorado, United States", page=page) == "Denver, Colorado, United States"


def test_combobox_with_no_single_match_fails_closed():
    combo = _Combo(["Male", "Female", "Decline To Self Identify"])
    with pytest.raises(ba.FieldFillVerificationFailed, match="no single option"):
        ba.set_field_value(combo, "Prefer not to say", page=_Page(combo))


class _LabelEl:
    def __init__(self, text=None, for_=None, attrs=None):
        self.text, self.for_, self.attrs = text, for_, attrs or {}
    def inner_text(self): return self.text or ""
    def get_attribute(self, n): return self.for_ if n == "for" else self.attrs.get(n)


class _LabelPage:
    def __init__(self, by_selector, labels):
        self.by_selector, self.labels = by_selector, labels
    def query_selector(self, sel):
        if "/" in sel and not sel.startswith("["):
            raise RuntimeError("unquoted selector reached the page")
        return self.by_selector.get(sel)
    def query_selector_all(self, sel):
        return self.labels if sel == "label" else []


def test_locate_field_resolves_name_id_and_label_text_with_quoted_selectors():
    hispanic = _LabelEl(attrs={"id": "hispanic_ethnicity"})
    first = _LabelEl(attrs={"id": "first_name"})
    page = _LabelPage(
        by_selector={'[name="first_name"]': first, '[id="first_name"]': first, '[id="hispanic_ethnicity"]': hispanic},
        labels=[_LabelEl("Are you Hispanic/Latino?", "hispanic_ethnicity"), _LabelEl("First Name*", "first_name")],
    )
    assert ba.locate_field(page, "first_name") is first                     # by name
    assert ba.locate_field(page, "Are you Hispanic/Latino?") is hispanic     # by label text, '/' safe
    assert ba.locate_field(page, "First Name*") is first                    # by label text incl. required marker
    assert ba.locate_field(page, "First Name") is first                     # marker ignored
    assert ba.locate_field(page, "Nonexistent") is None


def test_record_user_answers_moves_fields_and_rebinds_package(tmp_path):
    conn = init_db(tmp_path / "a.db")
    app, _, _, _, _ = _app_with_fill(conn, tmp_path)
    rec = form_filler.get_latest_form_fill_record(conn, app["id"])
    before = submission.compute_package_hash(submission.build_package_dict(conn, app["id"])["canonical"])
    out = form_filler.record_user_answers(conn, rec["id"], {"Are you legally authorized to work in the country where this job is located?*": "Yes", "nonexistent": "x"})
    assert out["applied"][0]["value"] == "Yes" and out["unknown"] == ["nonexistent"] and out["unresolved_left"] == 1
    rec2 = form_filler.get_form_fill_record(conn, rec["id"])
    assert rec2["filled_fields"]["Are you legally authorized to work in the country where this job is located?*"] == "Yes"
    after = submission.compute_package_hash(submission.build_package_dict(conn, app["id"])["canonical"])
    assert after != before  # the package content changed -> any earlier approval is stale by construction
