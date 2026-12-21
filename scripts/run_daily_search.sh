#!/bin/sh
# Invoked by launchd on a weekday schedule once Phase 3 wires up real sourcing and headless
# Claude calls (docs/runbook.md). Today it just runs the Phase 2 offline pipeline.
set -eu
cd "$(dirname "$0")/.."
. .venv/bin/activate
python -m app.orchestrator.run_once
