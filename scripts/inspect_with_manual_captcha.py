"""CLI entry point: `python scripts/inspect_with_manual_captcha.py <application_link>`.

For the cases the automated recon pass (app/workers/recon.py) can't get past on its own: a
CAPTCHA-protected listing with no known API workaround (unlike Greenhouse -- see
app/tools/job_boards.py's fetch_greenhouse_job_questions), or a listing behind a login wall
with no stored credentials. Opens a REAL, VISIBLE browser window and waits for YOU to solve
the CAPTCHA or log in yourself, with your own credentials, typed directly into the real site
-- the agent never sees, attempts, or stores either (see
app/tools/browser_automation.py::extract_form_structure_supervised's docstring). Once
resolved, the form structure is extracted exactly as the automated path would, and saved into
the same requirement_discovery corpus.

Manual, one URL at a time, on purpose -- never wired into a batch or scheduled run, since
blocking on real human input there would hang an unattended process indefinitely.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.db.connection import init_db
from app.tools import browser_automation
from app.workers import credentials as credentials_worker, requirement_discovery, source_trust


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: python scripts/inspect_with_manual_captcha.py <application_link>")
        sys.exit(1)
    application_link = sys.argv[1]

    conn = init_db()
    try:
        listing_row = conn.execute(
            "SELECT * FROM listings WHERE application_link = ?", (application_link,)
        ).fetchone()
        if listing_row is None:
            print(f"No listing in the database has application_link {application_link!r} -- "
                  "source it first (e.g. via scripts/run_recon_batch.py) so there's a listing "
                  "row to attach this discovery to.")
            sys.exit(1)
        listing_row = dict(listing_row)

        host = source_trust.host_of(application_link) or "unknown"
        creds = credentials_worker.get_credentials_for_domain(conn, host)

        try:
            snapshot = browser_automation.extract_form_structure_supervised(application_link, credentials=creds)
        except browser_automation.CaptchaDetected as exc:
            print(f"Still blocked: {exc}. Nothing saved.")
            sys.exit(1)
        except browser_automation.LoginWallDetected as exc:
            print(f"Still not logged in after the manual attempt: {exc}. Nothing saved.")
            sys.exit(1)
        except browser_automation.BrowserAutomationFailed as exc:
            print(f"Failed: {exc}. Nothing saved.")
            sys.exit(1)

        labels_lower = " ".join((f.label or "").lower() for f in snapshot.fields)
        has_declaration = any(k in labels_lower for k in requirement_discovery._DECLARATION_KEYWORDS)
        has_assessment = any(k in labels_lower for k in requirement_discovery._ASSESSMENT_KEYWORDS)
        requirement_discovery.save_discovery(
            conn, listing_row["id"], application_link, listing_row["content_hash"],
            submission_method_supported=True,
            required_fields=snapshot.fields,
            requires_account=False,
            requires_captcha=False,  # the CAPTCHA blocked the automated path, not this manual one
            has_assessment_or_declaration=has_declaration or has_assessment,
            screenshot_path=snapshot.screenshot_path,
        )
    finally:
        conn.close()

    print(f"Solved and saved: {len(snapshot.fields)} fields captured for {application_link}")
    for f in snapshot.fields:
        print(f"  - {f.label} ({f.field_type})")


if __name__ == "__main__":
    main()
