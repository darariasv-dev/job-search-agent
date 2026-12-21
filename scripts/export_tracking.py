"""CLI entry point: `python scripts/export_tracking.py`.

Writes a fresh `.xlsx` snapshot of every application and its tailored resume to
data/tracking_export.xlsx -- NOT a web page, NOT a synced/merged document. The user owns and
edits their own copy in Excel afterward; this script just regenerates a current-state
snapshot each time it's run (no merge-preservation logic -- keep it simple, per the user's
own "I don't need an app" feedback, 2026-09-10).

data/ is gitignored (CLAUDE.md's personal-data boundary) -- this file, which contains real
resume content, never leaves the machine.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from app.db.connection import init_db
from app.pipeline import funnel as funnel_module

OUTPUT_PATH = Path(__file__).parent.parent / "data" / "tracking_export.xlsx"

APPLICATIONS_HEADERS = [
    "Employer", "Title", "Status", "Application Link", "Source Confidence",
    "Resume Version", "Submitted At", "Created At", "Next Action",
]
RESUMES_HEADERS = ["Employer", "Title", "Version Label", "Resume Content", "Created At"]
FUNNEL_HEADERS = ["Employer", "Title", "Current State", "Transitioned At", "Follow-up Due (>=10 business days)"]


def _autosize(ws, headers: list[str], min_width: int = 10, max_width: int = 60) -> None:
    for i, header in enumerate(headers, start=1):
        column = get_column_letter(i)
        longest = max([len(header)] + [len(str(c.value)) for c in ws[column] if c.value is not None])
        ws.column_dimensions[column].width = max(min_width, min(longest + 2, max_width))


def build_workbook(conn) -> Workbook:
    wb = Workbook()

    applications_ws = wb.active
    applications_ws.title = "Applications"
    applications_ws.append(APPLICATIONS_HEADERS)
    app_rows = conn.execute(
        """
        SELECT ar.status, l.employer, l.title, l.application_link, l.source_confidence,
               ar.resume_version, ar.submitted_at, ar.created_at, ar.next_action
        FROM application_records ar
        JOIN listings l ON l.id = ar.listing_id
        ORDER BY ar.created_at DESC
        """
    ).fetchall()
    for row in app_rows:
        applications_ws.append([
            row["employer"], row["title"], row["status"], row["application_link"],
            row["source_confidence"], row["resume_version"], row["submitted_at"],
            row["created_at"], row["next_action"],
        ])
    _autosize(applications_ws, APPLICATIONS_HEADERS)

    resumes_ws = wb.create_sheet("Resumes")
    resumes_ws.append(RESUMES_HEADERS)
    resume_rows = conn.execute(
        """
        SELECT l.employer, l.title, rv.version_label, rv.content, rv.created_at
        FROM resume_versions rv
        JOIN listings l ON l.id = rv.listing_id
        ORDER BY rv.created_at DESC
        """
    ).fetchall()
    for row in resume_rows:
        resumes_ws.append([row["employer"], row["title"], row["version_label"], row["content"], row["created_at"]])
    _autosize(resumes_ws, RESUMES_HEADERS, max_width=80)

    return wb


def add_funnel_sheet(wb: Workbook, funnel_conn) -> None:
    """Section C3: a per-listing CURRENT funnel state plus
    whether a follow-up is due -- read from app/pipeline/funnel.py's own store (never
    data/agent.db, a separate connection from build_workbook's). Additive: never touches the
    Applications/Resumes sheets build_workbook already produces, so existing exports/tests
    are unaffected whether or not this is called."""
    ws = wb.create_sheet("Funnel")
    ws.append(FUNNEL_HEADERS)
    for row in funnel_module.all_latest_states(funnel_conn):
        due = funnel_module.is_followup_due(funnel_conn, row["employer"], row["title"])
        ws.append([row["employer"], row["title"], row["to_state"], row["transitioned_at"], "YES" if due else ""])
    _autosize(ws, FUNNEL_HEADERS)


def main() -> None:
    conn = init_db()
    try:
        wb = build_workbook(conn)
        app_count = conn.execute("SELECT COUNT(*) AS c FROM application_records").fetchone()["c"]
        resume_count = conn.execute("SELECT COUNT(*) AS c FROM resume_versions").fetchone()["c"]
    finally:
        conn.close()

    funnel_conn = funnel_module.get_connection()
    try:
        add_funnel_sheet(wb, funnel_conn)
    finally:
        funnel_conn.close()

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUTPUT_PATH)
    print(f"Wrote {app_count} application(s) and {resume_count} resume version(s) to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
