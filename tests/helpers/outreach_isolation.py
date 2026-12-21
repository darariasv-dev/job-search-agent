"""Structural import guard for the outreach workflow MVP -- Layer 1 of the isolation design
(see app/tools/offline_guard.py for Layer 2, the runtime monkeypatch guard). Replicates the
exact pattern already proven in tests/unit/test_recon.py's
test_recon_module_never_imports_fit_tailoring_or_submission, factored so it isn't rewritten
once per outreach module.
"""
from __future__ import annotations

FORBIDDEN_IMPORT_NAMES = (
    "fit", "tailoring", "submission", "browser_automation", "claude_headless",
    "httpx", "requests", "playwright", "smtplib", "urllib",
)


def assert_module_isolated(module) -> None:
    """Only catches bare-name / `from X import Y`-style bindings landing in the module's own
    namespace -- exactly what a normal `from app.workers import X` import does, and exactly
    what this repo's outreach modules are written to avoid for every forbidden name."""
    module_globals = vars(module)
    for forbidden in FORBIDDEN_IMPORT_NAMES:
        assert forbidden not in module_globals, f"{module.__name__} must never import {forbidden!r}"
