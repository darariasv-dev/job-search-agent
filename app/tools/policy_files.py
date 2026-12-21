"""Loaders for this project's small, versioned YAML policy files under policy/ (Section C,
2026-09-12) -- policy/sources.yaml (known-aggregator-slug denylist) and
policy/locations.yaml (target metros). Same "versioned + content-hashed" convention as
role_taxonomy.json/scoring_policy.v1.json (Section 0.3): `load_yaml_policy` returns the
parsed data alongside a sha256 of the raw file text, so a caller that needs to fold a
policy's identity into a cache key (Section B0.5) always can, even though neither consumer
below does that yet (neither source-trust nor location/arrangement inference currently feeds
the assessment cache key -- only taxonomy/scoring policy do).

`app/tools/` (not `app/pipeline/`) so both the old worker path (app/workers/sourcing.py) and
the new pipeline path (app/pipeline/stages.py) can import this without any layering
back-reference from tools into pipeline.

Section F (2026-09-12): `load_yaml_policy` itself is a re-export of harness_core.policy's
generic version (it was already domain-agnostic) -- only the two project-specific loaders
below (known-aggregator-slugs, target-metros) stay here, since "which YAML key names a
project's own concepts" is exactly the kind of thing harness-core must never know about."""
from __future__ import annotations

from pathlib import Path

from harness_core.policy import load_yaml_policy, write_yaml_policy

SOURCES_POLICY_PATH = Path("policy/sources.yaml")
LOCATIONS_POLICY_PATH = Path("policy/locations.yaml")
SEARCH_FILTERS_POLICY_PATH = Path("policy/search_filters.yaml")

# Release 1 / app surface: the Feed's filter bar reads and writes these. They are the user's
# own rules (what the Feed shows), never facts about a job; the app labels every exclusion
# they cause as a rule. Unknown keys in the file are ignored; missing keys take these defaults.
SEARCH_FILTER_DEFAULTS: dict = {
    "version": "v1",
    "family": "both",
    "metro": "all",
    "remote_only": False,
    "min_salary": None,
    "max_age_days": 45,
    "hide_no_signal": False,
    "hide_adjacent": False,
}
SEARCH_FILTER_FAMILY_CHOICES = ("A", "B", "both")
SEARCH_FILTER_METRO_CHOICES = ("raleigh", "charlotte", "dc", "remote", "all")

__all__ = [
    "load_yaml_policy", "load_known_aggregator_slugs", "load_target_metros", "load_metro_localities",
    "load_search_filters", "save_search_filters",
    "SOURCES_POLICY_PATH", "LOCATIONS_POLICY_PATH", "SEARCH_FILTERS_POLICY_PATH",
    "SEARCH_FILTER_DEFAULTS", "SEARCH_FILTER_FAMILY_CHOICES", "SEARCH_FILTER_METRO_CHOICES",
]


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_optional_int(value, key: str):
    if value is None or value == "" or str(value).strip().lower() in ("none", "null"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"search filter {key!r} must be an integer or null, got {value!r}") from exc


def load_search_filters(path: Path = SEARCH_FILTERS_POLICY_PATH) -> dict:
    """The Feed's saved filter rules, with defaults for a missing file or any absent key,
    types coerced, and choice fields validated (ValueError on an unknown family/metro)."""
    data, _ = load_yaml_policy(path)
    return normalize_search_filters(data)


def normalize_search_filters(raw: dict) -> dict:
    """Pure: fills defaults, coerces types, validates choices. Shared by the loader and by the
    app's form handler so a form post and a file edit are held to exactly the same rules."""
    raw = raw or {}
    family = str(raw.get("family", SEARCH_FILTER_DEFAULTS["family"]) or SEARCH_FILTER_DEFAULTS["family"])
    if family not in SEARCH_FILTER_FAMILY_CHOICES:
        raise ValueError(f"search filter 'family' must be one of {SEARCH_FILTER_FAMILY_CHOICES}, got {family!r}")
    metro = str(raw.get("metro", SEARCH_FILTER_DEFAULTS["metro"]) or SEARCH_FILTER_DEFAULTS["metro"])
    if metro not in SEARCH_FILTER_METRO_CHOICES:
        raise ValueError(f"search filter 'metro' must be one of {SEARCH_FILTER_METRO_CHOICES}, got {metro!r}")
    max_age = _as_optional_int(raw.get("max_age_days", SEARCH_FILTER_DEFAULTS["max_age_days"]), "max_age_days")
    if max_age is None:
        max_age = SEARCH_FILTER_DEFAULTS["max_age_days"]
    if max_age < 0:
        raise ValueError(f"search filter 'max_age_days' must be >= 0, got {max_age}")
    min_salary = _as_optional_int(raw.get("min_salary", SEARCH_FILTER_DEFAULTS["min_salary"]), "min_salary")
    if min_salary is not None and min_salary < 0:
        raise ValueError(f"search filter 'min_salary' must be >= 0 or null, got {min_salary}")
    return {
        "version": str(raw.get("version") or SEARCH_FILTER_DEFAULTS["version"]),
        "family": family,
        "metro": metro,
        "remote_only": _as_bool(raw.get("remote_only", SEARCH_FILTER_DEFAULTS["remote_only"])),
        "min_salary": min_salary,
        "max_age_days": max_age,
        "hide_no_signal": _as_bool(raw.get("hide_no_signal", SEARCH_FILTER_DEFAULTS["hide_no_signal"])),
        "hide_adjacent": _as_bool(raw.get("hide_adjacent", SEARCH_FILTER_DEFAULTS["hide_adjacent"])),
    }


def save_search_filters(filters: dict, path: Path = SEARCH_FILTERS_POLICY_PATH) -> None:
    """Writes only the known keys (validated/coerced first), keeps `version`, and preserves the
    file's leading comment block via harness_core.policy.write_yaml_policy."""
    normalized = normalize_search_filters(filters)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_yaml_policy(path, normalized, preserve_header_comments=True)


def load_known_aggregator_slugs(path: Path = SOURCES_POLICY_PATH) -> frozenset[str]:
    data, _ = load_yaml_policy(path)
    return frozenset(data.get("known_aggregator_slugs") or [])


def load_target_metros(path: Path = LOCATIONS_POLICY_PATH) -> tuple[str, ...]:
    data, _ = load_yaml_policy(path)
    return tuple(data.get("target_metros") or [])


def load_metro_localities(path: Path = LOCATIONS_POLICY_PATH) -> dict[str, list[str]]:
    """Release 1 / S1.3: metro -> list of locality names a posting's own location may use."""
    data, _ = load_yaml_policy(path)
    raw = data.get("metro_localities") or {}
    return {str(metro): [str(x) for x in (names or [])] for metro, names in raw.items()}
