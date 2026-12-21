import sqlite3
from pathlib import Path

import pytest

from app.db.connection import init_db


@pytest.fixture()
def db_conn(tmp_path: Path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "test.db")
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _isolate_persisted_policy_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The offline suite must never depend on this machine's real, gitignored data/ files
    (role_taxonomy.json, approved_experience_facts.json, source_coverage.db) -- otherwise a
    test's outcome silently depends on whatever this developer happens to have approved
    locally, rather than on the fixture it declares. Points every such default path at an
    empty tmp_path location for every test; a test that wants to exercise real persisted
    content still can via its own explicit monkeypatch/save_taxonomy call."""
    import app.pipeline.provider_demotions as provider_demotions_module
    import app.tools.experience_seed as experience_seed_module
    import app.tools.role_taxonomy as role_taxonomy_module
    import app.tools.source_coverage as source_coverage_module

    monkeypatch.setattr(provider_demotions_module, "LOG_PATH", tmp_path / "_unused_provider_demotions.jsonl")
    from app.pipeline import translations as translations_module
    monkeypatch.setattr(translations_module, "STORE_PATH", tmp_path / "_unused_bullet_translations.json")
    # The post-submit confirmation wait/hold (browser_automation._await_confirmation) sleeps
    # real seconds by design; the offline suite never waits -- one scan and out.
    import app.tools.browser_automation as browser_automation_module
    monkeypatch.setattr(browser_automation_module, "CONFIRMATION_WAIT_SECONDS", 0)
    monkeypatch.setattr(browser_automation_module, "HOLD_OPEN_SECONDS", 0)
    monkeypatch.setattr(role_taxonomy_module, "DEFAULT_PATH", tmp_path / "_unused_role_taxonomy.json")
    monkeypatch.setattr(experience_seed_module, "DEFAULT_PATH", tmp_path / "_unused_approved_experience_facts.json")
    monkeypatch.setattr(source_coverage_module, "DEFAULT_PATH", tmp_path / "_unused_source_coverage.db")
    from app.pipeline import do_not_apply as do_not_apply_module
    monkeypatch.setattr(do_not_apply_module, "PATH", tmp_path / "_unused_do_not_apply.json")
    from app.pipeline import onsite_areas as onsite_areas_module
    monkeypatch.setattr(onsite_areas_module, "PATH", tmp_path / "_unused_onsite_areas.json")
    # assess_listing's live pre-assess re-check (career-ops port, 2026-09-28) must never make
    # a real request offline; default to "open" so existing assess tests are unaffected. A
    # test of the re-check itself patches this seam again.
    from app.pipeline import commands as commands_module
    from app.pipeline.records import OpenEvidence
    monkeypatch.setattr(commands_module, "_pre_assess_liveness",
                        lambda url: OpenEvidence(form_present=True, http_status=200, final_url=url, open_status="open"))
    # Fixture listings carry fixed September 2026 posted_at dates; against the real clock
    # they age past the 45-day discovery max and get silently filtered out (42 failures on
    # 2026-10-29). Freeze verification's "now" near the fixtures' dates; tests of the age
    # rules themselves pass an explicit as_of and are unaffected.
    from datetime import datetime as _datetime, timezone as _timezone
    import app.workers.verification as verification_module

    class _FixtureEraDatetime(_datetime):
        @classmethod
        def now(cls, tz=None):
            return _datetime(2026, 9, 15, 12, 0, tzinfo=tz or _timezone.utc)

    monkeypatch.setattr(verification_module, "datetime", _FixtureEraDatetime)
