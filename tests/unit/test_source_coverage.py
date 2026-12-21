from pathlib import Path

from app.tools.source_coverage import (
    OUTCOME_BLOCKED,
    OUTCOME_NO_QUALIFYING_LISTING,
    OUTCOME_QUALIFYING_CANDIDATE_FOUND,
    coverage_summary,
    get_connection,
    record_poll_outcome,
    register_source,
    rotation_order,
)


def make_conn(tmp_path: Path):
    return get_connection(tmp_path / "source_coverage.db")


def test_register_source_is_idempotent(tmp_path):
    conn = make_conn(tmp_path)
    register_source(conn, "greenhouse", "acme", employer_name="Acme", role_family_match="ai_product_pm")
    register_source(conn, "greenhouse", "acme", employer_name="Acme", role_family_match="ai_product_pm")
    total = conn.execute("SELECT COUNT(*) AS c FROM source_coverage").fetchone()["c"]
    assert total == 1


def test_record_poll_outcome_updates_existing_row(tmp_path):
    conn = make_conn(tmp_path)
    register_source(conn, "greenhouse", "acme")
    record_poll_outcome(conn, "greenhouse", "acme", OUTCOME_QUALIFYING_CANDIDATE_FOUND, work_arrangement_seen="remote")
    row = conn.execute("SELECT * FROM source_coverage WHERE company_slug = 'acme'").fetchone()
    assert row["last_outcome"] == OUTCOME_QUALIFYING_CANDIDATE_FOUND
    assert row["times_polled"] == 1
    assert row["work_arrangement_seen"] == "remote"
    assert row["last_polled_at"] is not None


def test_rotation_order_prefers_never_polled_then_least_recently_polled(tmp_path):
    conn = make_conn(tmp_path)
    register_source(conn, "greenhouse", "polled-once")
    register_source(conn, "greenhouse", "never-polled")
    record_poll_outcome(conn, "greenhouse", "polled-once", OUTCOME_NO_QUALIFYING_LISTING)
    order = rotation_order(conn)
    slugs = [r["company_slug"] for r in order]
    assert slugs.index("never-polled") < slugs.index("polled-once")


def test_rotation_order_filters_by_role_family(tmp_path):
    conn = make_conn(tmp_path)
    register_source(conn, "greenhouse", "matches", role_family_match="ai_product_pm")
    register_source(conn, "greenhouse", "does-not-match", role_family_match="ai_infra_engineer")
    order = rotation_order(conn, role_family_filter=["ai_product_pm"])
    slugs = [r["company_slug"] for r in order]
    assert slugs == ["matches"]


def test_a_blocked_source_is_a_labeled_gap_not_a_silent_zero(tmp_path):
    conn = make_conn(tmp_path)
    register_source(conn, "linkedin_careers", "somecorp")
    record_poll_outcome(conn, "linkedin_careers", "somecorp", OUTCOME_BLOCKED)
    summary = coverage_summary(conn)
    assert summary["by_outcome"][OUTCOME_BLOCKED] == 1


def test_coverage_summary_breaks_down_by_platform_role_family_and_industry(tmp_path):
    conn = make_conn(tmp_path)
    register_source(conn, "greenhouse", "a", industry_guess="fintech", role_family_match="ai_product_pm")
    register_source(conn, "lever", "b", industry_guess="healthtech", role_family_match="ai_product_pm")
    summary = coverage_summary(conn)
    assert summary["total_sources"] == 2
    assert summary["by_platform"] == {"greenhouse": 1, "lever": 1}
    assert summary["by_role_family"] == {"ai_product_pm": 2}
    assert summary["by_industry"] == {"fintech": 1, "healthtech": 1}


def test_persists_across_connections(tmp_path):
    db_path = tmp_path / "source_coverage.db"
    conn1 = get_connection(db_path)
    register_source(conn1, "greenhouse", "acme")
    conn1.close()

    conn2 = get_connection(db_path)
    row = conn2.execute("SELECT * FROM source_coverage WHERE company_slug = 'acme'").fetchone()
    assert row is not None
