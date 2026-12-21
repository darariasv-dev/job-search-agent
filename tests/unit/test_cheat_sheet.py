"""The Resume Cheat Sheet, enforced: the four questions as code,
the draft-stage gate, translations, and the translator's own checks. Offline; fake model."""
import json

import pytest

from app.db.connection import init_db
from app.pipeline import cheat_sheet, stages, summary_draft, translate, translations
from app.pipeline.records import Assessment, OpenEvidence, RequirementAssessment
from app.workers.tailoring import TailoredBullet

POSTING = ("We are hiring a Solutions Engineer to deploy AI agents and automation for enterprise customers, "
           "run discovery workshops, and manage cross-functional stakeholders through onboarding.")
REQS = [
    {"text": "Hands-on experience deploying AI agents and automation", "kind": "must", "state": "supported", "fact_ids": ["EXP-001"]},
    {"text": "Managing cross-functional stakeholders", "kind": "must", "state": "supported", "fact_ids": ["EXP-002"]},
]
GOOD = "Deployed 12 AI agents that automated onboarding for 40 enterprise customers in 6 months."


def _check(text, **kw):
    return cheat_sheet.check_bullet(text, POSTING, kw.pop("reqs", [r["text"] for r in REQS]), **kw)


def test_a_bullet_that_passes_all_four_questions():
    c = _check(GOOD)
    assert c.passed and c.metrics and c.sounds_like_target and not c.jargon and not c.title_lean and not c.vague


def test_q1_private_acronym_fails_but_known_or_posting_acronyms_pass():
    assert "SKU" in _check("Deployed 12 AI agents across 3 SKU lines for enterprise customers.").jargon
    assert _check("Deployed 12 AI agents behind an API for enterprise customers.").jargon == []          # known
    assert cheat_sheet.check_bullet("Ran 4 CTP reviews for enterprise customers.", "Our CTP program ...", ["CTP program reviews"]).jargon == []  # in posting


def test_q1_a_slash_joined_acronym_is_known_when_its_parts_are():
    assert _check("Automated 12 CI/CD pipelines for enterprise customers deploying AI agents.").jargon == []
    assert _check("Automated 12 CI/XQ pipelines for enterprise customers deploying AI agents.").jargon == ["CI/XQ"]


def test_q1_internal_term_from_policy_fails_and_unknown_names_are_reported_not_failed():
    policy = {**cheat_sheet.DEFAULTS, "internal_terms": ["Kaizen"]}
    c = cheat_sheet.check_bullet("Ran 12 Kaizen events that cut cycle time 30% for enterprise customers.", POSTING, ["enterprise customers"], policy)
    assert "Kaizen" in c.jargon
    c2 = _check("Built the Orion dashboard used by 40 enterprise customers.")
    assert c2.unknown_names == ["Orion"] and "Q1" not in " ".join(c2.failures)


def test_q2_a_bullet_in_old_job_language_fails():
    c = _check("Closed 15 warehouse tickets per week.")
    assert c.sounds_like_target is False and any(f.startswith("Q2") for f in c.failures)
    assert _check("Closed 15 tickets per week.", reqs=[]).sounds_like_target is False  # falls back to posting vocabulary
    assert cheat_sheet.check_bullet("Closed 15 tickets per week.").sounds_like_target is None  # nothing to compare against


def test_q3_leaning_on_a_title_fails():
    assert _check("Served as Product Manager for 3 enterprise customers deploying AI agents.").title_lean == "Product Manager"
    assert _check("Solutions Engineer for 40 enterprise customers deploying AI agents.").title_lean == "Solutions Engineer"
    assert _check("Led 3 enterprise customers as the single Product Manager contact deploying AI agents.").title_lean == "Product Manager"
    assert _check(GOOD).title_lean is None


def test_q4_no_number_or_a_vague_word_fails_and_years_do_not_count():
    assert "Q4 specificity: no real number" in " ".join(_check("Deployed AI agents for enterprise customers.").failures)
    assert _check("Deployed AI agents for enterprise customers in 2024.").metrics == []
    c = _check("Improved AI agent automation for 40 enterprise customers.")
    assert c.vague == ["improved"] and not c.passed
    assert _check("Handled customer support for 40 enterprise customers deploying AI agents.").vague == ["handled"]
    assert _check("Cut onboarding time 30% for enterprise customers deploying AI agents.").passed
    assert _check("Deployed AI agents for enterprise customers weekly over 6 months.").metrics


def test_check_bullets_report_and_enforce():
    result = cheat_sheet.check_bullets(
        [{"bullet": GOOD, "fact_id": "EXP-001"}, {"bullet": "Supported stakeholders.", "fact_id": "EXP-002"}], POSTING, REQS)
    assert result["summary"] == {**result["summary"], "bullets": 2, "passed": 1, "failed": 1}
    assert result["summary"]["by_question"]["specificity"] == 1
    assert result["failures"][0].startswith("EXP-002: ")
    with pytest.raises(cheat_sheet.CheatSheetViolation):
        cheat_sheet.enforce(result)
    assert any("1/2 bullets pass" in line for line in cheat_sheet.format_report(result))


def test_skills_and_credential_facts_need_no_number_but_still_no_vague_words():
    facts = {"EXP-003": {"fact_type": "tool"}, "EXP-006": {"fact_type": "credential"}, "EXP-009": {"fact_type": "user_statement"}}
    result = cheat_sheet.check_bullets([
        {"bullet": "Proficient in Python for internal analysis tooling.", "fact_id": "EXP-003"},
        {"bullet": "B.S. in Economics.", "fact_id": "EXP-006"},
        {"bullet": "Consultative AI expertise with enterprise customers.", "fact_id": "EXP-009"},
    ], "", [], facts_by_id=facts)
    assert [r["passed"] for r in result["rows"]] == [True, True, False]
    assert "re-answering" in result["failures"][0]


def test_the_shipped_policy_loads_and_carries_the_four_rules():
    policy, content_hash = cheat_sheet.load_style_policy()
    assert policy["version"] == "v1" and content_hash and "Kaizen" not in policy["known_acronyms"]
    assert "improved" in policy["vague_words"] and "supported" in policy["vague_words"]
    assert all(k in cheat_sheet.RULES_TEXT for k in ("Kill the jargon", "where you're going", "don't lean on the title", "Specificity"))


# --- draft-stage gate ------------------------------------------------------------------------

def _open(_url):
    return OpenEvidence(checked_at="now", open_status="open")


def _assessment(reqs):
    return Assessment(employer="Acme", provider="greenhouse", board_token="acme", provider_job_id="1", source_url="u",
                      canonical_url="https://job-boards.greenhouse.io/acme/jobs/1", title="Solutions Engineer", location_raw=None,
                      retrieved_at="now", content_hash="h", description_text=POSTING,
                      requirements=[RequirementAssessment(**r) for r in reqs])


def test_draft_blocks_a_bullet_that_fails_the_cheat_sheet_and_passes_a_good_one(tmp_path):
    conn = init_db(tmp_path / "l.db")
    facts = {"EXP-001": {"display_id": "EXP-001", "statement": "Deployed AI agents for enterprise customers."}}
    pkg = stages.draft(conn, _assessment(REQS[:1]), facts, open_status_checker=_open)
    assert pkg.lint_result.startswith("BLOCKED:") and "resume cheat sheet" in pkg.lint_result and "jobs translate" in pkg.lint_result
    assert pkg.cheat_sheet["summary"]["failed"] == 1
    facts["EXP-001"]["statement"] = GOOD
    pkg = stages.draft(conn, _assessment(REQS[:1]), facts, open_status_checker=_open)
    assert pkg.lint_result == "passed" and pkg.cheat_sheet["summary"]["passed"] == 1


def test_draft_uses_an_approved_translation_and_still_lints_it_against_the_fact(tmp_path):
    conn = init_db(tmp_path / "l.db")
    link = "https://job-boards.greenhouse.io/acme/jobs/1"
    facts = {"EXP-001": {"display_id": "EXP-001", "statement": "Deployed 12 AI agents for 40 enterprise customers."}}
    translations.add("EXP-001", "Deployed 12 AI agents that automated onboarding for 40 enterprise customers in 6 months.", link=link, approved=False)
    pkg = stages.draft(conn, _assessment(REQS[:1]), facts, open_status_checker=_open)
    assert pkg.bullet_provenance[0].bullet == facts["EXP-001"]["statement"]  # unapproved -> not used
    translations.approve(link=link)
    pkg = stages.draft(conn, _assessment(REQS[:1]), facts, open_status_checker=_open)
    assert "onboarding" in pkg.bullet_provenance[0].bullet
    # "6 months" is not in the fact: the fabrication lint grounds the translation in the fact.
    assert pkg.lint_result.startswith("BLOCKED:") and "untraceable" in pkg.lint_result
    translations.add("EXP-001", "Deployed 12 AI agents that automated onboarding for 40 enterprise customers.", link=link, approved=True)
    pkg = stages.draft(conn, _assessment(REQS[:1]), facts, open_status_checker=_open)
    assert pkg.lint_result == "passed"


def test_translation_lookup_prefers_the_posting_specific_wording():
    translations.add("EXP-001", "default wording 1", link=None, approved=True)
    translations.add("EXP-001", "for this posting 1", link="L", approved=True)
    assert translations.get_for("EXP-001", "L") == "for this posting 1"
    assert translations.get_for("EXP-001", "other") == "default wording 1"
    assert translations.get_for("EXP-002", "L") is None
    assert translations.pending() == []


# --- summary sentences: same questions minus the number --------------------------------------

def test_summary_sentences_drop_jargon_and_vague_words_but_need_no_number(tmp_path):
    conn = init_db(tmp_path / "l.db")
    facts = {
        "EXP-001": {"display_id": "EXP-001", "fact_type": "outcome", "statement": "Deployed AI agents that automated onboarding for enterprise customers."},
        "EXP-002": {"display_id": "EXP-002", "fact_type": "outcome", "statement": "Supported cross-functional stakeholders during onboarding."},
    }
    reqs = [RequirementAssessment(**r) for r in REQS]
    draft = summary_draft.draft_summary(conn, facts, reqs, min_sentences=1, posting_text=POSTING)
    assert [s.fact_ids for s in draft.sentences] == [["EXP-001"]]
    assert draft.dropped and draft.dropped[0]["fact_id"] == "EXP-002" and "vague" in draft.dropped[0]["reason"]


# --- translator ------------------------------------------------------------------------------

FACTS = {
    "EXP-001": {"display_id": "EXP-001", "fact_type": "outcome", "statement": "Deployed 12 AI agents for 40 enterprise customers."},
    "EXP-002": {"display_id": "EXP-002", "fact_type": "outcome", "statement": "Ran weekly SKU reviews with stakeholders."},
    "EXP-003": {"display_id": "EXP-003", "fact_type": "outcome", "statement": "Cut onboarding time 30% across 5 regions."},
}


def _fake_call(answers):
    def call(conn, prompt, purpose, json_schema):
        assert purpose == "tailor_resume" and "Kill the jargon" in prompt and "EXP-001" in prompt
        return json.dumps({"bullets": [{"fact_id": k, "text": v} for k, v in answers.items()]})
    return call


def test_translate_accepts_only_candidates_that_pass_every_code_check(tmp_path):
    conn = init_db(tmp_path / "l.db")
    out = translate.translate_bullets(
        conn, FACTS, ["EXP-001", "EXP-002", "EXP-003"], "Solutions Engineer", "Acme", POSTING,
        REQS + [{"text": "Managing cross-functional stakeholders", "kind": "must", "state": "supported", "fact_ids": ["EXP-003"]}], "L",
        call=_fake_call({
            "EXP-001": "Deployed 12 AI agents that automated onboarding for 40 enterprise customers.",   # accepted
            "EXP-002": "Ran weekly SKU reviews with cross-functional stakeholders.",                   # jargon SKU -> rejected
            "EXP-003": "Cut onboarding time 30% across 5 regions and 200 stakeholders.",              # 200 invented -> rejected
        }),
    )
    assert [a["fact_id"] for a in out["accepted"]] == ["EXP-001"]
    reasons = {r["fact_id"]: " ".join(r["reasons"]) for r in out["rejected"]}
    assert "SKU" in reasons["EXP-002"] and "untraceable" in reasons["EXP-003"] and "200" in reasons["EXP-003"]
    assert translations.pending("L")[0]["fact_id"] == "EXP-001" and not translations.pending("L")[0]["approved"]


def test_translate_rejects_a_candidate_that_drops_a_source_number(tmp_path):
    conn = init_db(tmp_path / "l.db")
    reasons = translate.validate_candidate(conn, "EXP-001", "Deployed AI agents that automated onboarding for 40 enterprise customers.", FACTS, POSTING, REQS)
    assert any("dropped: ['12']" in r for r in reasons)


def test_old_llm_tailoring_path_rejects_bullets_that_fail_the_sheet(tmp_path):
    from unittest.mock import patch

    from app.workers import tailoring
    from app.workers.intake import ExperienceProfile

    conn = init_db(tmp_path / "l.db")
    profile = ExperienceProfile(resume_text="Deployed 12 AI agents for 40 enterprise customers.", state_of_residence="NC", max_office_days_per_week="4")
    listing = {"title": "Solutions Engineer", "employer": "Acme", "description_text": POSTING}
    raw = {"mandatory_requirements": ["Hands-on experience deploying AI agents and automation"], "preferred_requirements": []}
    good = json.dumps({"header_text": "h", "bullets": [{"text": "Deployed 12 AI agents for 40 enterprise customers.", "fact_ids": ["EXP-001"]}]})
    bad = json.dumps({"header_text": "h", "bullets": [{"text": "Helped deploy AI agents for enterprise customers.", "fact_ids": ["EXP-001"]}]})
    with patch("app.workers.tailoring.call_model", return_value=good) as m:
        tailoring.llm_tailor_resume(conn, profile, listing, raw, facts=[FACTS["EXP-001"]])
        assert "Kill the jargon" in m.call_args.args[1]
    with patch("app.workers.tailoring.call_model", return_value=bad), pytest.raises(cheat_sheet.CheatSheetViolation):
        tailoring.llm_tailor_resume(conn, profile, listing, raw, facts=[FACTS["EXP-001"]])


def test_known_acronym_passes_and_a_configured_internal_term_fails():
    policy, _ = cheat_sheet.load_style_policy()
    policy = {**policy, "internal_terms": ["ZEDBOT"]}
    assert "MCP" in policy["known_acronyms"]
    assert cheat_sheet.check_bullet("Built 3 MCP servers used by 400 engineers.", policy=policy).jargon == []
    assert "ZEDBOT" in cheat_sheet.check_bullet("Owned ZEDBOT roadmap for 9,000 staff.", policy=policy).jargon
