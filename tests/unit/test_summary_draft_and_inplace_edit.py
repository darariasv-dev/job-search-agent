"""Full auto-lift (user spec 2026-09-13): the SUMMARY is drafted from approved facts with the
bullets' own lint, sentence by sentence, and written into the .docx in place with layout kept.
Offline; synthetic facts; no model calls."""
from pathlib import Path

from docx import Document

from app.db.connection import init_db
from app.pipeline import docx_render, summary_draft
from app.pipeline.records import RequirementAssessment

FACTS = {
    "EXP-001": {"display_id": "EXP-001", "fact_type": "responsibility", "statement": "Owned rollout of a customer AI assistant: 40+ workflows, 52% adoption.", "role": "Solutions Engineer"},
    "EXP-002": {"display_id": "EXP-002", "fact_type": "responsibility", "statement": "Built review checks for MCP servers — QRX and WidgetScope — and listed one server in the Orbit catalog.", "role": "Solutions Engineer"},
    "EXP-003": {"display_id": "EXP-003", "fact_type": "responsibility", "statement": "Widget Partner Setup Kit: wrote an AI-assisted partner setup guide that reduced manual data entry.", "role": "Selected Project"},
    "EXP-004": {"display_id": "EXP-004", "fact_type": "user_statement", "statement": "Customer-first outlook, at ease in planning conversations.", "role": None},
    "EXP-005": {"display_id": "EXP-005", "fact_type": "credential", "statement": "Certifications: Example Cloud Practitioner (Example Academy).", "role": None},
}
REQS = [
    RequirementAssessment(text="AI governance", kind="must", state="supported", fact_ids=["EXP-002"]),
    RequirementAssessment(text="Customer-first outlook", kind="must", state="supported", fact_ids=["EXP-004"]),
    RequirementAssessment(text="Partner setup and data entry", kind="preferred", state="supported", fact_ids=["EXP-003"]),
]


def test_summary_uses_fact_statements_in_must_first_order_and_skips_user_statements(tmp_path):
    conn = init_db(tmp_path / "l.db")
    draft = summary_draft.draft_summary(conn, FACTS, REQS, anchor_fact_id="EXP-001", prefer=["EXP-005"], max_sentences=5)
    ids = [s.fact_ids for s in draft.sentences]
    # anchor, preferred; user_statement + credential excluded; the must (EXP-002) is DROPPED by
    # the Resume Cheat Sheet (2026-09-14): "QRX" is an internal acronym an outside recruiter
    # would have to look up -- the fix is a translation, never a softened rule. ("MCP" is a
    # known acronym since 2026-09-28: the user confirmed it is the open Model Context Protocol.)
    assert ids == [["EXP-001"], ["EXP-003"]]
    assert draft.sentences[0].text.startswith("Owned rollout of a customer AI assistant: 40+")  # a clause is not a label
    assert draft.sentences[1].text.startswith("Wrote an AI-assisted partner setup guide")  # project label stripped, words verbatim
    assert "Customer-first outlook" not in draft.text and "Certifications" not in draft.text
    assert [d["fact_id"] for d in draft.dropped] == ["EXP-002", None] and "QRX" in draft.dropped[0]["reason"] and "MCP" not in draft.dropped[0]["reason"]
    summary_draft.lint_whole(conn, FACTS, draft)  # the assembled paragraph clears the guard too
    trace = draft.trace()
    assert all(t["fact_ids"] for t in trace) and len(trace) == 2


def test_only_a_title_case_project_label_is_stripped_from_a_sentence():
    assert summary_draft._sentence_from_fact({"statement": "Widget Partner Setup Kit: wrote a setup guide."}) == "Wrote a setup guide."
    assert summary_draft._sentence_from_fact({"statement": "Owned delivery for an AI platform: 40+ workflows."}) == "Owned delivery for an AI platform: 40+ workflows."


def test_a_sentence_that_fails_the_guard_is_dropped_and_reported_not_softened(tmp_path):
    conn = init_db(tmp_path / "l.db")
    facts = dict(FACTS)
    # A fact whose statement smuggles a capitalized token the lint cannot trace to itself is
    # impossible (the statement IS the grounding), so simulate the failure path the way it
    # happens in practice: the cited id is not approved / unknown to facts_by_id.
    reqs = [RequirementAssessment(text="x", kind="must", state="supported", fact_ids=["EXP-404"])]
    draft = summary_draft.draft_summary(conn, facts, reqs, anchor_fact_id="EXP-001", max_sentences=5, min_sentences=1)
    assert [s.fact_ids for s in draft.sentences] == [["EXP-001"]]
    # Below the minimum, the shortfall is reported explicitly.
    short = summary_draft.draft_summary(conn, facts, [], anchor_fact_id="EXP-001", max_sentences=5, min_sentences=3)
    assert any("minimum is 3" in d["reason"] for d in short.dropped)


def _doc(path: Path) -> Path:
    doc = Document()
    doc.add_paragraph("SUMMARY")
    doc.add_paragraph("Old summary with requirement text copied over.")
    doc.add_paragraph("PROFESSIONAL EXPERIENCE")
    doc.add_paragraph("Solutions Engineer\t2020 – 2022")
    doc.add_paragraph("• Owned rollout of a customer AI assistant: 40+ workflows, 52% adoption, across 9,000+ staff worldwide.")
    doc.add_paragraph("• Built multi-agent workflows.")
    doc.save(str(path))
    return path


def test_apply_edits_in_place_rewrites_summary_and_one_bullet_keeping_prefix_and_layout(tmp_path):
    p = _doc(tmp_path / "d.docx")
    old = "Owned rollout of a customer AI assistant: 40+ workflows, 52% adoption, across 9,000+ staff worldwide."
    new = "Owned rollout of a customer AI assistant: 40+ workflows, 52% adoption, 9,000+ staff."
    res = docx_render.apply_edits_in_place(p, summary_text="New fact-traced summary.", bullet_replacements={old: new, "not there": "x"})
    assert res.summary_replaced is True and res.bullets_replaced == 1
    assert any("not found" in n for n in res.notes)
    texts = [x.text for x in Document(str(p)).paragraphs]
    assert texts[1] == "New fact-traced summary."
    assert texts[4] == f"• {new}" and texts[5] == "• Built multi-agent workflows."
    assert texts[3] == "Solutions Engineer\t2020 – 2022"  # role/date line untouched
    assert len(texts) == 6
