"""CLI entry point: `python -m app.orchestrator.run_once`.

This is what scripts/run_daily_search.sh calls, and what a future launchd job invokes on
its weekday schedule (docs/runbook.md). Phase 2: no live Claude call happens here yet.
"""
from __future__ import annotations

import json

from app.db.connection import init_db
from app.workers.pipeline import run_once


def main() -> None:
    conn = init_db()
    try:
        summary = run_once(conn)
    finally:
        conn.close()
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
