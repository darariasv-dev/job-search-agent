"""Single switch for whether workers call real headless Claude or use the Phase 2 mock.
Defaults to off so the test suite and any casual local run never spends real usage by
accident — real calls require deliberately setting this (docs/budget-policy.md)."""
import os


def use_live_claude() -> bool:
    return os.environ.get("AGENT_USE_LIVE_CLAUDE") == "1"
