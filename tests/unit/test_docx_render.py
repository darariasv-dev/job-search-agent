"""Release 2 (DECIDE) S2.4: render a draft into the user's resume .docx layout -- bullets
reordered/omitted under the matching role, titles/dates untouched, role-less user statements
appended to the summary, minimal fallback when the base is missing. Synthetic base document
built here with python-docx; the user's real resume is never read in tests."""
from datetime import datetime, timezone
from pathlib import Path

from docx import Document

from app.pipeline import docx_render

FACTS = {
    "EXP-001": {"display_id": "EXP-001", "employer": "Initech", "role": "Solutions Engineer",
                "statement": "Owned planning, roadmap, and launch of a customer AI assistant."},
    "EXP-003": {"display_id": "EXP-003", "employer": "Initech", "role": "Solutions Engineer",
                "statement": "Released scheduling workflows built with Claude Code."},
    "EXP-008": {"display_id": "EXP-008", "employer": "Initech", "role": "Support Specialist (Intern)",
                "statement": "Rebuilt inventory reporting pipelines."},
    "EXP-020": {"display_id": "EXP-020", "employer": None, "role": None,
                "statement": "I ran product walkthroughs for new customers"},
}


def _base_docx(path: Path) -> Path:
    doc = Document()
    doc.add_paragraph("ADA EXAMPLE")
    doc.add_paragraph("SUMMARY")
    doc.add_paragraph("Solutions Engineer releasing customer-facing assistants.")
    doc.add_paragraph("PROFESSIONAL EXPERIENCE")
    doc.add_paragraph("Initech — Denver, CO")
    doc.add_paragraph("Solutions Engineer\t2020 – 2022")
    doc.add_paragraph("• Owned planning, roadmap, and launch of a customer AI assistant.")
    doc.add_paragraph("• Designed a request routing layer.")
    doc.add_paragraph("• Released scheduling workflows built with Claude Code.")
    doc.add_paragraph("Initech — New York, NY")
    doc.add_paragraph("Support Specialist (Intern)\t2017 – 2018")
    doc.add_paragraph("• Rebuilt inventory reporting pipelines.")
    doc.add_paragraph("SELECTED PROJECTS")
    doc.add_paragraph("• Project Bluebird: six agents.")
    doc.add_paragraph("EDUCATION & CERTIFICATIONS")
    doc.add_paragraph("B.S., Economics — Example State University")
    doc.save(str(path))
    return path


def _texts(path: Path) -> list[str]:
    return [p.text for p in Document(str(path)).paragraphs]


def test_bullets_are_reordered_and_omitted_under_the_matching_role_and_dates_untouched(tmp_path):
    base = _base_docx(tmp_path / "resume_base.docx")
    provenance = [  # draft order: EXP-003 first, EXP-001 second; EXP-002 (orchestration) omitted
        {"bullet": FACTS["EXP-003"]["statement"], "fact_id": "EXP-003"},
        {"bullet": FACTS["EXP-001"]["statement"], "fact_id": "EXP-001"},
        {"bullet": FACTS["EXP-008"]["statement"], "fact_id": "EXP-008"},
    ]
    result = docx_render.render_draft_docx(base, provenance, FACTS, "Gridworks", "Commercial Solutions Engineer",
                                           out_dir=tmp_path / "drafts", now=datetime(2026, 9, 13, tzinfo=timezone.utc))
    assert result.layout_preserved and result.bullets_placed == 3
    assert result.path.name == "Gridworks_Commercial_Solutions_Engineer_20260913_0000.docx"
    texts = _texts(result.path)
    pp_idx = texts.index("Solutions Engineer\t2020 – 2022")
    assert texts[pp_idx + 1] == "• Released scheduling workflows built with Claude Code."
    assert texts[pp_idx + 2] == "• Owned planning, roadmap, and launch of a customer AI assistant."
    assert not any("orchestration" in t for t in texts)  # omitted, never rewritten
    assert texts[pp_idx + 3] == "Initech — New York, NY"  # the third slot was deleted
    assert "Support Specialist (Intern)\t2017 – 2018" in texts  # titles/dates untouched
    assert "• Project Bluebird: six agents." in texts  # other sections untouched
    assert result.roles_seen == ["solutions engineer", "support specialist (intern)"]


def test_roleless_user_statement_is_appended_to_the_summary_only(tmp_path):
    base = _base_docx(tmp_path / "resume_base.docx")
    provenance = [{"bullet": FACTS["EXP-001"]["statement"], "fact_id": "EXP-001"},
                  {"bullet": FACTS["EXP-020"]["statement"], "fact_id": "EXP-020"}]
    result = docx_render.render_draft_docx(base, provenance, FACTS, "Acme", "SE", out_dir=tmp_path / "drafts")
    texts = _texts(result.path)
    assert result.bullets_appended_to_summary == 1
    assert texts[2] == "Solutions Engineer releasing customer-facing assistants. I ran product walkthroughs for new customers."
    assert sum("ran product walkthroughs" in t for t in texts) == 1  # not also injected under a role


def test_missing_base_falls_back_to_a_minimal_document_and_says_so(tmp_path):
    result = docx_render.render_draft_docx(tmp_path / "nope.docx", [{"bullet": "x", "fact_id": "EXP-001"}], FACTS,
                                           "Acme", "SE", out_dir=tmp_path / "drafts")
    assert result.path.exists() and result.layout_preserved is False
    assert any("base resume not found" in n for n in result.notes)
    assert "x" in docx_render.rendered_text(result.path)


def test_unrecognized_layout_keeps_the_document_but_reports_no_roles(tmp_path):
    doc = Document(); doc.add_paragraph("Just a paragraph with no sections."); doc.save(str(tmp_path / "odd.docx"))
    result = docx_render.render_draft_docx(tmp_path / "odd.docx", [{"bullet": FACTS["EXP-001"]["statement"], "fact_id": "EXP-001"}],
                                           FACTS, "Acme", "SE", out_dir=tmp_path / "drafts")
    assert result.layout_preserved is False and result.bullets_placed == 0
    assert any("no PROFESSIONAL EXPERIENCE" in n for n in result.notes)


def test_profile_heading_is_treated_as_the_summary(tmp_path):
    doc = Document()
    doc.add_paragraph("PROFILE")
    doc.add_paragraph("Solutions engineer.")
    doc.add_paragraph("CORE CAPABILITIES")
    doc.add_paragraph("Roadmaps  |  Python")
    doc.add_paragraph("PROFESSIONAL EXPERIENCE")
    doc.add_paragraph("Initech — Denver, CO")
    doc.add_paragraph("Solutions Engineer\t2020 – 2022")
    doc.add_paragraph("• Owned planning, roadmap, and launch of a customer AI assistant.")
    doc.add_paragraph("SELECTED AI & AUTOMATION PROJECTS")
    doc.add_paragraph("• Project Bluebird: six agents.")
    base = tmp_path / "resume_base.docx"
    doc.save(str(base))
    provenance = [{"bullet": FACTS["EXP-001"]["statement"], "fact_id": "EXP-001"},
                  {"bullet": "Roleless sentence", "fact_id": "EXP-999"}]
    result = docx_render.render_draft_docx(base, provenance, FACTS, "Acme", "PM",
                                           out_dir=tmp_path / "drafts", now=datetime(2026, 11, 2, tzinfo=timezone.utc))
    texts = _texts(result.path)
    assert result.bullets_placed == 1 and result.bullets_appended_to_summary == 1
    assert texts[1] == "Solutions engineer. Roleless sentence."
    assert "• Project Bluebird: six agents." in texts
