"""Loads data/boards.yaml (Section B0.2/B0.3, 2026-09-12): the registry of known company
boards, each tagged `ai_native: true|false`. This is the ONLY place that tag is granted --
app.pipeline.stages.screen() reads it to waive the domain-signal check for an unqualified
core-role title (e.g. bare "Product Manager") at a known ai_native employer, since the
employer's entire product being AI/agentic is itself the domain signal a generic title lacks.
An employer not tagged `ai_native: true` here always needs a real domain word in the title or
description snippet, same as before this file existed."""
from __future__ import annotations

from pathlib import Path

import yaml

DEFAULT_PATH = Path("data/boards.yaml")


def load_ai_native_map(path: Path = DEFAULT_PATH) -> dict[tuple[str, str], bool]:
    """Returns {(provider, slug): ai_native}. Missing file or missing `boards` key -> {}
    (screen() then falls back to requiring a real domain signal everywhere, never granting
    trust by omission)."""
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    result: dict[tuple[str, str], bool] = {}
    for entry in data.get("boards") or []:
        provider = entry.get("provider")
        slug = entry.get("slug")
        if provider and slug:
            result[(provider, slug)] = bool(entry.get("ai_native", False))
    return result


def load_metro_map(path: Path = DEFAULT_PATH) -> dict[tuple[str, str], str]:
    """Returns {(provider, slug): metro}. Section C item 2 (2026-09-12): "remote" for the
    original B0/B1 remote-first sourcing set, or one of the target metros
    (raleigh/charlotte/washington, per policy/locations.yaml) for a board found via
    that metro's ATS-host-scoped search. Missing `metro` on an entry -> "unknown", never
    silently omitted from a per-metro count."""
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    result: dict[tuple[str, str], str] = {}
    for entry in data.get("boards") or []:
        provider = entry.get("provider")
        slug = entry.get("slug")
        if provider and slug:
            result[(provider, slug)] = entry.get("metro") or "unknown"
    return result


def load_board_specs(path: Path = DEFAULT_PATH) -> list[tuple[str, str]]:
    """Returns [(provider, slug), ...] for every registered board -- the shape
    app.pipeline.stages.discover_live_multi expects."""
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text()) or {}
    return [
        (entry["provider"], entry["slug"])
        for entry in (data.get("boards") or [])
        if entry.get("provider") and entry.get("slug")
    ]
