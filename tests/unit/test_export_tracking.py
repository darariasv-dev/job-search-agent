"""scripts/export_tracking.py -- run against a seeded temp DB, verified by reading the
generated workbook back with openpyxl. Never writes outside tmp_path."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))

from openpyxl import load_workbook, Workbook

from app.pipeline import funnel
from app.tasks.models import new_id, now_iso
from export_tracking import add_funnel_sheet, build_workbook


def _seed(conn):
    listing_id = new_id()
    conn.execute(
        "INSERT INTO listings (id, employer, title, application_link, content_hash, created_at, source_confidence) "
        "VALUES (?, 'Acme', 'Backend Engineer', 'https://boards.greenhouse.io/acme/jobs/1', ?, ?, 'verified_ats')",
        (listing_id, new_id(), now_iso()),
    )
    conn.execute(
        "INSERT INTO resume_versions (id, listing_id, version_label, content, created_at) "
        "VALUES (?, ?, 'v1', 'Experienced backend engineer...', ?)",
        (new_id(), listing_id, now_iso()),
    )
    conn.execute(
        "INSERT INTO application_records (id, listing_id, status, resume_version, next_action, created_at, updated_at) "
        "VALUES (?, ?, 'prepared', 'v1', 'Awaiting review.', ?, ?)",
        (new_id(), listing_id, now_iso(), now_iso()),
    )
    conn.commit()


def test_build_workbook_has_expected_sheets_and_rows(db_conn):
    _seed(db_conn)
    wb = build_workbook(db_conn)
    assert wb.sheetnames == ["Applications", "Resumes"]

    apps_ws = wb["Applications"]
    assert apps_ws.max_row == 2  # header + 1 application
    assert apps_ws.cell(row=2, column=1).value == "Acme"
    assert apps_ws.cell(row=2, column=2).value == "Backend Engineer"
    assert apps_ws.cell(row=2, column=3).value == "prepared"

    resumes_ws = wb["Resumes"]
    assert resumes_ws.max_row == 2  # header + 1 resume version
    assert resumes_ws.cell(row=2, column=3).value == "v1"
    assert "backend engineer" in resumes_ws.cell(row=2, column=4).value.lower()


def test_build_workbook_empty_db_has_headers_only(db_conn):
    wb = build_workbook(db_conn)
    assert wb["Applications"].max_row == 1
    assert wb["Resumes"].max_row == 1


def test_add_funnel_sheet_shows_current_state_and_followup_flag(tmp_path):
    """Section C3: the Funnel sheet is additive -- never changes
    build_workbook's own Applications/Resumes sheets -- and surfaces the follow-up-due flag
    read-only, from app/pipeline/funnel.py's own store."""
    funnel_conn = funnel.get_connection(tmp_path / "funnel.db")
    funnel.record_transition(funnel_conn, "Acme", "AI PM", to_state="submitted", transitioned_at="2026-01-01T00:00:00+00:00")
    funnel.record_transition(funnel_conn, "Beta", "Solutions Engineer", to_state="screened", transitioned_at="2026-09-10T00:00:00+00:00")

    wb = Workbook()
    add_funnel_sheet(wb, funnel_conn)

    ws = wb["Funnel"]
    assert ws.max_row == 3  # header + 2 listings
    rows = {ws.cell(row=r, column=1).value: ws.cell(row=r, column=5).value for r in (2, 3)}
    assert rows["Acme"] == "YES"  # submitted 2026-01-01, long past 10 business days
    assert rows["Beta"] == ""  # freshly screened, not submitted at all


def test_exported_workbook_round_trips_through_disk(db_conn, tmp_path):
    _seed(db_conn)
    wb = build_workbook(db_conn)
    out_path = tmp_path / "export.xlsx"
    wb.save(out_path)

    reloaded = load_workbook(out_path)
    assert reloaded["Applications"].cell(row=2, column=1).value == "Acme"
