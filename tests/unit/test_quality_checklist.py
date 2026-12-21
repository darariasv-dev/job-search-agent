"""Draft-stage resume quality checklist (user spec 2026-09-13, section 7 tests). Deterministic,
offline, zero model calls. Uses synthetic documents and facts only."""
from pathlib import Path

from docx import Document

from app.pipeline import quality_checklist as qc
from app.pipeline.records import RequirementAssessment
from app.workers.tailoring import TailoredBullet

FACTS = {
    "EXP-001": {"statement": "Led delivery of an enterprise AI platform: 40+ workflows across 3 regions.", "role": "Solutions Engineer"},
    "EXP-002": {"statement": "Responsible for weekly reporting.", "role": "Solutions Engineer"},
    "EXP-003": {"statement": "Built LLM agents using Claude Code.", "role": "Solutions Engineer"},
}
REQS = [
    {"text": "Hands-on experience deploying AI agents and LLM workflows", "kind": "must", "state": "supported", "fact_ids": ["EXP-003"]},
    {"text": "Enterprise platform delivery at scale", "kind": "preferred", "state": "supported", "fact_ids": ["EXP-001"]},
    {"text": "Familiarity with contact center operations or CRM platforms", "kind": "must", "state": "undocumented", "fact_ids": []},
]


def _doc(path: Path, with_table=False, header_text="", extra_heading=None) -> Path:
    doc = Document()
    doc.add_paragraph("SUMMARY")
    doc.add_paragraph("Product manager who ships agentic AI.")
    doc.add_paragraph("PROFESSIONAL EXPERIENCE")
    doc.add_paragraph("Solutions Engineer\t2020 – 2022")
    doc.add_paragraph("• Built LLM agents using Claude Code.")
    doc.add_paragraph("• Led delivery of an enterprise AI platform: 40+ workflows across 3 regions.")
    if extra_heading:
        doc.add_paragraph(extra_heading)
    if with_table:
        t = doc.add_table(rows=1, cols=2)
        t.cell(0, 0).text = "Skills"
    if header_text:
        doc.sections[0].header.paragraphs[0].text = header_text
    doc.save(str(path))
    return path


def test_ats_table_in_body_fails_and_clean_doc_passes(tmp_path):
    base = _doc(tmp_path / "base.docx")
    clean = qc.ats_checks(_doc(tmp_path / "clean.docx"), base, "Apply via our site.")
    assert all(i["passed"] for i in clean if i["passed"] is not None)
    tabled = {i["rule"]: i for i in qc.ats_checks(_doc(tmp_path / "t.docx", with_table=True), base, "")}
    assert tabled["no tables holding content"]["passed"] is False
    headed = {i["rule"]: i for i in qc.ats_checks(_doc(tmp_path / "h.docx", header_text="555-0100 · me@example.com"), base, "")}
    assert headed["headers/footers carry no content"]["passed"] is False
    custom = {i["rule"]: i for i in qc.ats_checks(_doc(tmp_path / "c.docx", extra_heading="AWARDS AND HOBBIES"), base, "")}
    assert custom["section headers match the base resume"]["passed"] is False and "AWARDS AND HOBBIES" in custom["section headers match the base resume"]["detail"]
    pdf = {i["rule"]: i for i in qc.ats_checks(_doc(tmp_path / "p.docx"), base, "Please submit your resume as a PDF (PDF preferred).")}
    assert pdf["posting does not ask for PDF"]["passed"] is False


def test_ats_reports_missing_file_instead_of_crashing(tmp_path):
    items = qc.ats_checks(tmp_path / "nope.docx", None, "")
    assert items == [{"rule": "rendered .docx present", "passed": False, "detail": "no rendered file to check (render skipped or blocked)"}]


def test_must_with_absent_keywords_is_flagged_not_inserted(tmp_path):
    resume = "Built LLM agents using Claude Code. Led delivery of an enterprise AI platform."
    prov = [{"bullet": FACTS["EXP-003"]["statement"], "fact_id": "EXP-003"}, {"bullet": FACTS["EXP-001"]["statement"], "fact_id": "EXP-001"}]
    align = qc.keyword_alignment(REQS, prov, resume)
    by_req = {r["requirement"]: r for r in align["requirements"]}
    assert by_req["Hands-on experience deploying AI agents and LLM workflows"]["present"] is True
    crm = by_req["Familiarity with contact center operations or CRM platforms"]
    assert crm["present"] is False and "crm" in crm["missing"]
    assert align["musts_without_keywords"] == ["Familiarity with contact center operations or CRM platforms"]
    assert "crm" not in resume.lower()  # flagged, nothing inserted anywhere


def test_bullet_ordering_puts_must_supporting_bullet_first():
    reqs = [RequirementAssessment(text="AI agents", kind="must", state="supported", fact_ids=["EXP-003"]),
            RequirementAssessment(text="Enterprise scale", kind="preferred", state="supported", fact_ids=["EXP-001"])]
    bullets = [TailoredBullet(text=FACTS["EXP-001"]["statement"], fact_ids=["EXP-001"]),
               TailoredBullet(text=FACTS["EXP-003"]["statement"], fact_ids=["EXP-003"])]
    ordered = qc.order_bullets_must_first(bullets, reqs)
    assert [b.fact_ids[0] for b in ordered] == ["EXP-003", "EXP-001"]
    assert {b.text for b in ordered} == {b.text for b in bullets}  # reordered only, nothing added or changed
    prov_bad = [{"bullet": "x", "fact_id": "EXP-001"}, {"bullet": "y", "fact_id": "EXP-003"}]
    assert qc.keyword_alignment(REQS, prov_bad, "")["bullet_ordering"]["passed"] is False
    prov_good = list(reversed(prov_bad))
    assert qc.keyword_alignment(REQS, prov_good, "")["bullet_ordering"]["passed"] is True


def test_weak_opener_is_flagged_and_action_verbs_pass():
    prov = [{"bullet": FACTS["EXP-002"]["statement"], "fact_id": "EXP-002"}, {"bullet": FACTS["EXP-003"]["statement"], "fact_id": "EXP-003"}]
    craft = qc.bullet_craft(prov, FACTS, " ".join(b["bullet"] for b in prov))
    rows = {r["fact_id"]: r for r in craft["bullets"]}
    assert rows["EXP-002"]["weak_opener"] == "responsible for" and rows["EXP-002"]["action_verb"] is False
    assert rows["EXP-003"]["action_verb"] is True
    assert any("EXP-002" in f and "weak opener" in f for f in craft["flags"])
    assert not any("EXP-003" in f for f in craft["flags"])


def test_number_stripped_by_a_bad_edit_is_caught():
    edited = "Led delivery of an enterprise AI platform: many capabilities across regions."  # 40+ and 3 stripped
    prov = [{"bullet": edited, "fact_id": "EXP-001"}]
    craft = qc.bullet_craft(prov, FACTS, edited)
    row = craft["bullets"][0]
    assert row["numbers_in_source"] == ["40+", "3"]
    assert row["numbers_lost"] == ["40+", "3"]
    assert any("missing in the rendered text" in f for f in craft["flags"])
    intact = qc.bullet_craft([{"bullet": FACTS["EXP-001"]["statement"], "fact_id": "EXP-001"}], FACTS, FACTS["EXP-001"]["statement"])
    assert intact["bullets"][0]["numbers_lost"] == []


def test_overlong_bullet_is_flagged_for_trimming():
    long = "Led " + "very " * 60 + "long work."
    craft = qc.bullet_craft([{"bullet": long, "fact_id": "EXP-009"}], {}, long)
    assert craft["bullets"][0]["too_long"] is True and any("trim" in f for f in craft["flags"])


def test_company_signal_reports_found_terms_and_reflection_without_changing_anything():
    jd = "We are a fast-paced startup selling enterprise SaaS to regulated industries; compliance and governance matter."
    resume = "Owned governance and RBAC for an enterprise platform."
    facts = {"EXP-001": {"statement": "Owned governance and RBAC for an enterprise platform."}, "EXP-002": {"statement": "Shipped compliance reporting."}}
    sig = qc.company_signal(jd, resume, facts)
    by_term = {t["term"]: t for t in sig["terms"]}
    assert by_term["enterprise"]["status"] == "reflected in draft"
    assert by_term["compliance"]["status"] == "in approved facts but not in this draft"
    assert by_term["startup"]["status"] == "not in approved facts -- no action"
    assert sig["found"] >= 5 and sig["reflected"] >= 2


def test_run_checklist_assembles_all_sections_and_summary(tmp_path):
    base = _doc(tmp_path / "base.docx")
    draft = _doc(tmp_path / "draft.docx")
    prov = [{"bullet": FACTS["EXP-003"]["statement"], "fact_id": "EXP-003"}, {"bullet": FACTS["EXP-001"]["statement"], "fact_id": "EXP-001"}]
    out = qc.run_checklist(draft, base, REQS, prov, FACTS, "A fast-paced team deploying AI agents for enterprise customers.")
    assert set(out) == {"ats", "keyword_alignment", "company_signal", "bullet_craft", "summary"}
    s = out["summary"]
    assert s["ats_failed"] == [] and s["bullet_ordering_ok"] is True and s["musts_without_keywords"] == 1
    lines = qc.format_checklist(out)
    assert lines[0].startswith("quality checklist: ATS") and any("FLAG must with zero keyword presence" in l for l in lines)
