def test_migrations_apply_and_are_idempotent(db_conn):
    from app.db.connection import run_migrations

    # already applied by the fixture (init_db) — running again should apply nothing new
    newly_applied = run_migrations(db_conn)
    assert newly_applied == []

    tables = {
        row["name"]
        for row in db_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    for expected in ("tasks", "messages", "headless_calls", "listings", "fit_assessments", "application_records"):
        assert expected in tables
