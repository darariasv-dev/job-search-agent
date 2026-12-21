"""Section F (2026-09-12): migrated onto harness_core.failures -- the content here was
already 100% domain-agnostic (Section A5's own docstring anticipated this move), so this is a
straight re-export, not a rewrite. Kept as this project's own import path
(`app.pipeline.failures`) so existing call sites never had to change."""
from harness_core.failures import Budget, FailureClass, classify_headless_failure

__all__ = ["FailureClass", "classify_headless_failure", "Budget"]
