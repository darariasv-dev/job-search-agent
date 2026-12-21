import pytest

from app.tools import redaction


def test_scan_for_disclosure_finds_literal_term_case_insensitively():
    denylist = [("unannounced", False, "generic_pattern")]
    hits = redaction.scan_for_disclosure("Shipped an UNANNOUNCED product", denylist)
    assert len(hits) == 1
    assert hits[0].term == "unannounced"
    assert hits[0].category == "generic_pattern"


def test_scan_for_disclosure_finds_regex_project_code():
    denylist = [(r"[A-Z]{2,4}[- ]?\d{3,4}", True, "generic_pattern")]
    hits = redaction.scan_for_disclosure("Built stealth project CS-5510 this year", denylist)
    assert len(hits) == 1
    assert hits[0].category == "generic_pattern"


def test_regex_rows_match_case_sensitively_and_at_word_boundaries():
    """Rule after a real draft was blocked: 'across 40+' is not a
    project code. Literal terms stay case-insensitive (next test); regex rows match as written."""
    denylist = [(r"\b[A-Z]{2,4}[- ]?\d{3,4}", True, "generic_pattern")]
    clean = "Owned delivery across 40+ workflows; migrated to-100 targets; shipped ed 2026 release; slate-900"
    assert redaction.scan_for_disclosure(clean, denylist) == []
    assert redaction.scan_for_disclosure("Delivered CS-5510 and MBX 600 this term", denylist)
    assert redaction.scan_for_disclosure("delivered cs-5510 this term", denylist) == []
    assert redaction.scan_for_disclosure("prefixCS-5510", denylist) == []  # mid-word never counts


def test_literal_terms_stay_case_insensitive_after_the_regex_change():
    denylist = [("Globex", False, "confidential_name")]
    assert redaction.scan_for_disclosure("worked at GLOBEX and globex", denylist)


def test_seeded_project_code_row_is_word_anchored(db_conn):
    terms = {term for term, is_regex, _ in redaction.load_denylist(db_conn) if is_regex}
    assert r"\bPRJ[- ]?\d{3,4}" in terms
    assert redaction.scan_for_disclosure("across 40+ workflows", redaction.load_denylist(db_conn)) == []


def test_scan_for_disclosure_returns_empty_for_clean_text():
    denylist = [("unannounced", False, "generic_pattern"), (r"[A-Z]{2,4}[- ]?\d{3,4}", True, "generic_pattern")]
    assert redaction.scan_for_disclosure("Strong background in Python and SQL", denylist) == []


def test_scan_for_disclosure_handles_empty_text():
    assert redaction.scan_for_disclosure("", [("unannounced", False, "generic_pattern")]) == []


def test_scan_for_disclosure_finds_multiple_hits():
    denylist = [("unannounced", False, "generic_pattern")]
    hits = redaction.scan_for_disclosure("unannounced here and another unannounced mention", denylist)
    assert len(hits) == 2


def test_load_denylist_includes_seeded_generic_terms(db_conn):
    denylist = redaction.load_denylist(db_conn)
    terms = {t for t, _, _ in denylist}
    assert "unannounced" in terms
    assert "under nda" in terms


def test_load_denylist_skips_null_name_and_project(db_conn):
    denylist = redaction.load_denylist(db_conn)
    categories = {c for _, _, c in denylist}
    assert "confidential_name" not in categories
    assert "confidential_project" not in categories


def test_load_denylist_includes_name_and_project_when_set(db_conn):
    db_conn.execute(
        "INSERT OR IGNORE INTO private_preferences (id, updated_at) VALUES ('default', datetime('now'))"
    )
    db_conn.execute(
        "UPDATE private_preferences SET confidential_name = ?, confidential_project = ? WHERE id = 'default'",
        ("Globex Holdings", "Project Falcon"),
    )
    db_conn.commit()
    denylist = redaction.load_denylist(db_conn)
    terms_by_category = {c: t for t, _, c in denylist}
    assert terms_by_category["confidential_name"] == "Globex Holdings"
    assert terms_by_category["confidential_project"] == "Project Falcon"


def test_scan_and_raise_raises_with_all_hits(db_conn):
    db_conn.execute(
        "INSERT OR IGNORE INTO private_preferences (id, updated_at) VALUES ('default', datetime('now'))"
    )
    db_conn.execute(
        "UPDATE private_preferences SET confidential_name = ? WHERE id = 'default'", ("Globex Holdings",)
    )
    db_conn.commit()
    with pytest.raises(redaction.ConfidentialityDisclosureDetected) as exc_info:
        redaction.scan_and_raise(db_conn, "Worked with Globex Holdings on an unannounced product", "test artifact")
    assert len(exc_info.value.hits) >= 2


def test_scan_and_raise_does_not_raise_for_clean_text(db_conn):
    redaction.scan_and_raise(db_conn, "Five years building backend services in Python", "test artifact")
