import pytest

from app.tools import fabrication_lint
from app.workers import experience_facts
from app.workers.tailoring import TailoredBullet, TailoredResume


def _approved_fact(conn, statement, tags=None):
    fact = experience_facts.create_fact(conn, "tool", statement, tags=tags or [])
    return experience_facts.approve_fact(conn, fact["id"])


def test_bullet_with_no_fact_ids_is_rejected(db_conn):
    tailored = TailoredResume(bullets=[TailoredBullet(text="Led a major initiative", fact_ids=[])], header_text="", rendered_text="")
    with pytest.raises(fabrication_lint.FabricationDetected) as exc_info:
        fabrication_lint.lint_tailored_resume(db_conn, {}, tailored)
    assert "cites no fact IDs" in str(exc_info.value)


def test_bullet_citing_unapproved_fact_is_rejected(db_conn):
    tailored = TailoredResume(bullets=[TailoredBullet(text="Built backend services", fact_ids=["EXP-999"])], header_text="", rendered_text="")
    with pytest.raises(fabrication_lint.FabricationDetected) as exc_info:
        fabrication_lint.lint_tailored_resume(db_conn, {}, tailored)
    assert "unknown or unapproved fact" in str(exc_info.value)


def test_bullet_with_untraceable_number_is_rejected(db_conn):
    fact = _approved_fact(db_conn, "Built backend services in Python.")
    facts_by_id = {fact["display_id"]: fact}
    tailored = TailoredResume(
        bullets=[TailoredBullet(text="Improved throughput by 300%", fact_ids=[fact["display_id"]])],
        header_text="", rendered_text="",
    )
    with pytest.raises(fabrication_lint.FabricationDetected) as exc_info:
        fabrication_lint.lint_tailored_resume(db_conn, facts_by_id, tailored)
    assert "untraceable claim" in str(exc_info.value)


def test_bullet_with_denylist_term_is_rejected(db_conn):
    fact = _approved_fact(db_conn, "Built an unannounced-features tracker in Python.")
    facts_by_id = {fact["display_id"]: fact}
    tailored = TailoredResume(
        bullets=[TailoredBullet(text="Built an unannounced tracker in Python", fact_ids=[fact["display_id"]])],
        header_text="", rendered_text="",
    )
    with pytest.raises(fabrication_lint.FabricationDetected) as exc_info:
        fabrication_lint.lint_tailored_resume(db_conn, facts_by_id, tailored)
    assert "confidentiality denylist" in str(exc_info.value)


def test_clean_fully_traceable_bullet_passes(db_conn):
    fact = _approved_fact(db_conn, "Built backend services in Python for five years.")
    facts_by_id = {fact["display_id"]: fact}
    tailored = TailoredResume(
        bullets=[TailoredBullet(text="Experience with Python", fact_ids=[fact["display_id"]])],
        header_text="", rendered_text="",
    )
    fabrication_lint.lint_tailored_resume(db_conn, facts_by_id, tailored)  # must not raise


def test_all_violations_collected_not_just_first(db_conn):
    tailored = TailoredResume(
        bullets=[
            TailoredBullet(text="First uncited bullet", fact_ids=[]),
            TailoredBullet(text="Second uncited bullet", fact_ids=[]),
        ],
        header_text="", rendered_text="",
    )
    with pytest.raises(fabrication_lint.FabricationDetected) as exc_info:
        fabrication_lint.lint_tailored_resume(db_conn, {}, tailored)
    assert len(exc_info.value.violations) == 2
